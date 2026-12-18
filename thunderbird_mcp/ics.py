"""Bounded iCalendar (RFC 5545) parsing and serialization for untrusted text.

Invitations come from arbitrary senders, and Thunderbird's calendar store keeps
property lines copied from them. Size, line, nesting and VTIMEZONE-rule limits
bound the work any input can cause. Nothing here fetches URLs or follows ATTACH
references; values are returned as data only.
"""

from __future__ import annotations

import bisect
import datetime as dt
import functools
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_CHARS = 1024 * 1024
MAX_LINES = 20_000
MAX_LINE_CHARS = 16_384
MAX_DEPTH = 8
MAX_ZONE_CHARS = 32_768
# Full-history tzdata zones (libical/vzic) reach 30 blocks and 55 RDATEs per
# block; Outlook, Google and Apple send 1-8 blocks.
MAX_ZONE_BLOCKS = 32
MAX_ZONE_RDATES = 64
MAX_ZONE_TRANSITIONS = 4000
# Transitions are precomputed for these years; earlier onsets (Outlook writes
# 1601) count from 1900 and the last offset holds after 2200.
ZONE_YEARS = (1900, 2200)
_WEEKDAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")

_NAME = re.compile(r"[A-Za-z0-9-]+")
_PARAM = re.compile(r"([A-Za-z0-9-]+)=")
_UNQUOTED = re.compile(r'[^";:,]*')
_DATE_TIME = re.compile(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)")
_DURATION = re.compile(r"([+-])?P(?:(\d+)W|(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?)")
_UTC_NAMES = {"UTC", "Z", "GMT", "ETC/UTC", "ETC/GMT"}
# IANA names have at most three components (America/Argentina/Buenos_Aires).
# Longer or odd keys make zoneinfo import one module per component, which can
# exhaust the recursion limit; tzdata's non-zone files are not TZIDs.
_IANA_NAME = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2}")
_NOT_ZONES = {"localtime", "posixrules", "Factory"}


@dataclass
class Property:
    name: str
    params: dict[str, str]
    value: str
    line: str


@dataclass
class Component:
    name: str
    properties: list[Property] = field(default_factory=list)
    components: list[Component] = field(default_factory=list)

    def get(self, name: str) -> Property | None:
        return next((prop for prop in self.properties if prop.name == name), None)

    def get_all(self, name: str) -> list[Property]:
        return [prop for prop in self.properties if prop.name == name]

    def children(self, name: str) -> list[Component]:
        return [item for item in self.components if item.name == name]


def _caret_decode(value: str) -> str:
    # RFC 6868 parameter encoding.
    return re.sub(r"\^([n^'])", lambda m: {"n": "\n", "^": "^", "'": '"'}[m[1]], value)


def parse_line(line: str) -> Property:
    """Parse one unfolded content line; parameter values may be quoted."""
    if len(line) > MAX_LINE_CHARS:
        raise ValueError("iCalendar line exceeds the length limit")
    match = _NAME.match(line)
    if not match:
        raise ValueError("Invalid iCalendar content line")
    name, index, params = match[0].upper(), match.end(), {}
    while index < len(line) and line[index] == ";":
        match = _PARAM.match(line, index + 1)
        if not match:
            raise ValueError("Invalid iCalendar parameter")
        key, index, values = match[1].upper(), match.end(), []
        while True:
            if index < len(line) and line[index] == '"':
                end = line.find('"', index + 1)
                if end < 0:
                    raise ValueError("Unterminated iCalendar parameter quote")
                values.append(line[index + 1:end])
                index = end + 1
            else:
                match = _UNQUOTED.match(line, index)
                values.append(match[0])
                index = match.end()
            if index < len(line) and line[index] == ",":
                index += 1
                continue
            break
        params.setdefault(key, ",".join(_caret_decode(value) for value in values))
    if index >= len(line) or line[index] != ":":
        raise ValueError("Invalid iCalendar content line")
    return Property(name, params, line[index + 1:], line)


def _lines(text: str) -> list[str]:
    if len(text) > MAX_CHARS:
        raise ValueError("iCalendar data exceeds the size limit")
    lines: list[str] = []
    for raw in re.split(r"\r\n|\n|\r", text):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
            if len(lines[-1]) > MAX_LINE_CHARS:
                raise ValueError("iCalendar line exceeds the length limit")
        elif raw.strip():
            lines.append(raw)
            if len(lines) > MAX_LINES:
                raise ValueError("iCalendar data exceeds the line limit")
    return lines


def parse(text: str) -> list[Component]:
    """Return top-level components, rejecting malformed nesting."""
    roots: list[Component] = []
    stack: list[Component] = []
    for line in _lines(text):
        prop = parse_line(line)
        if prop.name == "BEGIN":
            component = Component(prop.value.strip().upper())
            (stack[-1].components if stack else roots).append(component)
            stack.append(component)
            if len(stack) > MAX_DEPTH:
                raise ValueError("iCalendar components are nested too deeply")
        elif prop.name == "END":
            if not stack or stack[-1].name != prop.value.strip().upper():
                raise ValueError("Malformed iCalendar component nesting")
            stack.pop()
        elif stack:
            stack[-1].properties.append(prop)
    if stack:
        raise ValueError("Unterminated iCalendar component")
    return roots


def serialize(component: Component, folded: bool = False) -> str:
    """Reproduce a parsed component from its original lines, unfolded unless folded."""
    lines = [fold(prop.line)[:-2] if folded else prop.line for prop in component.properties]
    return "\r\n".join([f"BEGIN:{component.name}", *lines,
                        *(serialize(child, folded).rstrip("\r\n") for child in component.components),
                        f"END:{component.name}"]) + "\r\n"


def unescape_text(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], value)


def escape_text(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(char for char in value if char == "\n" or ord(char) >= 32 and ord(char) != 127)
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def param_value(value: str) -> str:
    value = "".join(char for char in value if char == "\n" or ord(char) >= 32 and ord(char) != 127)
    value = value.replace("^", "^^").replace("\n", "^n").replace('"', "^'")
    return f'"{value}"' if re.search(r"[;:,]", value) else value


def content_line(name: str, value: str, params: dict[str, str] | None = None) -> str:
    """Build one folded line; callers escape TEXT values with escape_text."""
    return fold(name + "".join(f";{key}={param_value(item)}" for key, item in (params or {}).items())
                + ":" + value)


def fold(line: str) -> str:
    """Fold one unfolded content line at 75 octets without splitting a character."""
    out, size = [""], 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            out.append(" ")
            size = 1
        out[-1] += char
        size += width
    return "\r\n".join(out) + "\r\n"


def address(prop: Property | None) -> str | None:
    """Return the mail address of a mailto: calendar user, or None."""
    if prop is None:
        return None
    value = prop.value.strip()
    if value[:7].lower() != "mailto:":
        return None
    # Only a plain addr-spec: no mailto: query, list or display-name syntax.
    value = value[7:].strip()
    return value if re.fullmatch(r"[^\s@<>()\[\],;:\"?]+@[^\s@<>()\[\],;:\"?]+", value) else None


def duration(value: str) -> dt.timedelta:
    match = _DURATION.fullmatch(value.strip().upper())
    if not match or value.strip().upper() in {"P", "PT", "+P", "-P"}:
        raise ValueError("Invalid iCalendar duration")
    weeks, days, hours, minutes, seconds = (int(item or 0) for item in match.groups()[1:])
    result = dt.timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -result if match[1] == "-" else result


def iana_zone(name: str) -> dt.tzinfo | None:
    """Resolve exactly one IANA zone name, or None."""
    if (not isinstance(name, str) or len(name) > 64 or not _IANA_NAME.fullmatch(name) or name in _NOT_ZONES
            or name.split("/", 1)[0] in {"right", "posix"}):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


@functools.lru_cache(maxsize=256)
def named_zone(tzid: str) -> dt.tzinfo | None:
    """Resolve an IANA zone, including prefixed IDs like /mozilla.org/x/Europe/Berlin.

    Only the last three components of a prefixed TZID are tried.
    """
    if tzid.strip().upper() in _UTC_NAMES:
        return dt.timezone.utc
    parts = [part for part in tzid.strip().split("/") if part][-3:]
    return next((zone for zone in (iana_zone("/".join(parts[index:])) for index in range(len(parts))) if zone), None)


class _DefinedZone(dt.tzinfo):
    """A VTIMEZONE as a sorted list of UTC transitions; each lookup is a bisection."""

    def __init__(self, name: str, initial: dt.timedelta, transitions: list[tuple]):
        self._name, self._initial = name, initial
        self._utc = [moment for moment, _, _ in transitions]
        # Like zoneinfo, a wall time in a spring gap or autumn overlap takes the
        # pre-transition offset with fold=0 and the post-transition one with fold=1.
        self._first = [moment + max(before, after) for moment, before, after in transitions]
        self._second = [moment + min(before, after) for moment, before, after in transitions]
        self._after = [after for _, _, after in transitions]

    def _offset(self, bounds: list, moment: dt.datetime) -> dt.timedelta:
        index = bisect.bisect_right(bounds, moment.replace(tzinfo=None))
        return self._after[index - 1] if index else self._initial

    def utcoffset(self, moment):
        return self._initial if moment is None else self._offset(self._second if moment.fold else self._first, moment)

    def dst(self, moment):
        return None

    def tzname(self, moment):
        return self._name

    def fromutc(self, moment):
        index = bisect.bisect_right(self._utc, moment.replace(tzinfo=None))
        local = moment + (self._after[index - 1] if index else self._initial)
        return local.replace(fold=1) if index and local.replace(tzinfo=None) < self._first[index - 1] else local

    def __repr__(self):
        return f"<VTIMEZONE {self._name!r}>"


def _offset(value: str) -> dt.timedelta:
    match = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", value.strip())
    if not match:
        raise ValueError("Invalid UTC offset")
    seconds = int(match[2]) * 3600 + int(match[3]) * 60 + int(match[4] or 0)
    if seconds >= 86400:
        raise ValueError("Invalid UTC offset")
    return dt.timedelta(seconds=-seconds if match[1] == "-" else seconds)


def _rule_days(parts: dict, start: dt.date) -> callable:
    """Days of a year for the yearly shapes real VTIMEZONEs use, else ValueError.

    Accepted: no BY parts (DTSTART's date); BYMONTH + one ordinal BYDAY;
    BYMONTH + up to 7 BYMONTHDAY, optionally one plain BYDAY; or up to 7
    BYYEARDAY with one plain BYDAY. Each yields at most 7 days a year.
    """
    if parts.get("FREQ") != "YEARLY" or parts.get("INTERVAL", "1") != "1" or "COUNT" in parts:
        raise ValueError("Unsupported VTIMEZONE rule")
    by = {key for key in parts if key.startswith("BY")}
    day = re.fullmatch(r"([+-]?[1-5])?(MO|TU|WE|TH|FR|SA|SU)", parts.get("BYDAY", "MO"))
    numbers = [int(item) for item in parts.get("BYMONTHDAY", parts.get("BYYEARDAY", "1")).split(",")]
    if not day or len(numbers) > 7:
        raise ValueError("Unsupported VTIMEZONE rule")
    weekday = _WEEKDAY_CODES.index(day[2])
    month = int(parts.get("BYMONTH", "1"))

    def valid(year, month_, number):
        try:
            return dt.date(year, month_, number)
        except ValueError:
            return None

    if not by:
        return lambda year: [item for item in [valid(year, start.month, start.day)] if item]
    if by == {"BYMONTH", "BYDAY"} and day[1]:
        def nth(year):
            ordinal = int(day[1])
            first = dt.date(year, month, 1)
            last = dt.date(year + month // 12, month % 12 + 1, 1) - dt.timedelta(days=1)
            if ordinal > 0:
                found = first + dt.timedelta(days=(weekday - first.weekday()) % 7 + 7 * (ordinal - 1))
            else:
                found = last - dt.timedelta(days=(last.weekday() - weekday) % 7 + 7 * (-ordinal - 1))
            return [found] if found.month == month else []
        return nth
    if by in ({"BYMONTH", "BYMONTHDAY"}, {"BYMONTH", "BYMONTHDAY", "BYDAY"}) and not day[1]:
        return lambda year: [item for item in (valid(year, month, number) for number in numbers)
                             if item and ("BYDAY" not in by or item.weekday() == weekday)]
    if by == {"BYYEARDAY", "BYDAY"} and not day[1]:
        def yeardays(year):
            length = 366 if dt.date(year, 12, 31).timetuple().tm_yday == 366 else 365
            dates = [dt.date(year, 1, 1) + dt.timedelta(days=(number if number > 0 else length + number + 1) - 1)
                     for number in numbers if 1 <= abs(number) <= length]
            return [item for item in dates if item.year == year and item.weekday() == weekday]
        return yeardays
    raise ValueError("Unsupported VTIMEZONE rule")


@functools.lru_cache(maxsize=64)
def defined_zone(text: str) -> dt.tzinfo | None:
    """Build a zone from one VTIMEZONE whose rules have the shape of real DST.

    Transitions are computed once, directly, for a bounded span of years, so no
    definition can make an offset lookup expensive. Anything else is rejected
    (None: the zone counts as unresolved).
    """
    if len(text) > MAX_ZONE_CHARS:
        return None
    try:
        components = parse(text)
        if len(components) != 1 or components[0].name != "VTIMEZONE":
            return None
        children = components[0].components
        if not children or len(children) > MAX_ZONE_BLOCKS or any(
                child.name not in {"STANDARD", "DAYLIGHT"} or child.components for child in children):
            return None
        floor, ceiling = dt.datetime(ZONE_YEARS[0], 1, 1), dt.datetime(ZONE_YEARS[1], 12, 31)
        transitions = []
        for child in children:
            before, after = _offset(child.get("TZOFFSETFROM").value), _offset(child.get("TZOFFSETTO").value)
            onset, _ = parse_value(child.get("DTSTART").value, {})
            if not isinstance(onset, dt.datetime) or onset.tzinfo is not None:
                return None
            moments = [max(onset, floor)]
            rdates = [value for prop in child.get_all("RDATE") for value in parse_values(prop)]
            rules = child.get_all("RRULE")
            if len(rdates) > MAX_ZONE_RDATES or len(rules) > 1:
                return None
            for value in rdates:
                value = value if isinstance(value, dt.datetime) else dt.datetime.combine(value, onset.time())
                moments.append(value.astimezone(dt.timezone.utc).replace(tzinfo=None) + before
                               if value.tzinfo else value)
            if rules:
                parts = dict(item.split("=", 1) for item in rules[0].value.strip().upper().split(";"))
                days = _rule_days(parts, onset.date())
                until = ceiling
                if "UNTIL" in parts:
                    limit, _ = parse_value(parts["UNTIL"], {})
                    limit = limit if isinstance(limit, dt.datetime) else dt.datetime.combine(limit, dt.time.max)
                    until = min(until, limit.replace(tzinfo=None) + before if limit.tzinfo else limit)
                for year in range(max(onset.year, ZONE_YEARS[0]), until.year + 1):
                    moments += [moment for moment in (dt.datetime.combine(item, onset.time()) for item in days(year))
                                if onset <= moment <= until]
                    if len(transitions) + len(moments) > MAX_ZONE_TRANSITIONS:
                        return None
            transitions += [(moment - before, before, after) for moment in moments if floor <= moment <= ceiling]
            if len(transitions) > MAX_ZONE_TRANSITIONS:
                return None
        transitions.sort(key=lambda item: item[0])
        tzid = components[0].get("TZID")
        initial = transitions[0][1] if transitions else _offset(children[0].get("TZOFFSETTO").value)
        return _DefinedZone(tzid.value.strip() if tzid else "VTIMEZONE", initial, transitions)
    except (ValueError, AttributeError, OverflowError):
        return None


def zone(tzid: str, definitions: dict[str, str] | None = None) -> dt.tzinfo | None:
    """Resolve a TZID: a known IANA name first (as Thunderbird's timezone service
    does), then an accompanying VTIMEZONE definition."""
    definition = (definitions or {}).get(tzid)
    return named_zone(tzid) or (defined_zone(definition) if definition else None)


def parse_value(text: str, params: dict[str, str], definitions: dict[str, str] | None = None
                ) -> tuple[dt.date | dt.datetime, str | None]:
    """Parse DATE/DATE-TIME text.

    Returns (date, None), (naive floating datetime, None), (aware datetime,
    tzid), or (naive datetime, tzid) when that TZID cannot be resolved.
    """
    text = text.strip().split("/", 1)[0]  # RDATE PERIOD values start at their first instant.
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", text):
        if not re.fullmatch(r"\d{8}", text):
            raise ValueError("Invalid iCalendar date")
        return dt.date(int(text[:4]), int(text[4:6]), int(text[6:])), None
    match = _DATE_TIME.fullmatch(text)
    if not match:
        raise ValueError("Invalid iCalendar date-time")
    value = dt.datetime(*(int(item) for item in match.groups()[:6]))
    if match[7]:
        return value.replace(tzinfo=dt.timezone.utc), "UTC"
    tzid = params.get("TZID")
    if not tzid:
        return value, None
    resolved = zone(tzid, definitions)
    return (value.replace(tzinfo=resolved) if resolved else value), tzid


def parse_values(prop: Property, definitions: dict[str, str] | None = None) -> list:
    """Parse comma-separated RDATE/EXDATE values."""
    return [parse_value(item, prop.params, definitions)[0] for item in prop.value.split(",") if item.strip()]


def format_value(value: dt.date | dt.datetime) -> str:
    """Serialize as DATE, floating DATE-TIME or UTC DATE-TIME."""
    if not isinstance(value, dt.datetime):
        return value.strftime("%Y%m%d")
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return value.strftime("%Y%m%dT%H%M%S")
