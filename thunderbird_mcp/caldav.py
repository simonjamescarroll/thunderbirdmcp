"""Create, edit and delete events on CalDAV calendars that Thunderbird already syncs.

The collection URL and username come only from Thunderbird's calendar registry,
never from tool arguments: the request carries a stored password, so an
argument-controlled URL would let injected text send it to any host. Requests
use HTTPS with certificate verification (plain HTTP only to a loopback IP),
never follow redirects, and read bounded responses.

Creation is a stateless two-step: a call without confirm returns the exact
iCalendar text and a UID; repeating the call with that UID and confirm=True
rebuilds the same bytes and PUTs them to ``<collection>/<uid>.ics``. The UID is
the DTSTAMP plus a SHA-256 digest of everything that determines the written
bytes and target, so a confirm whose arguments differ from the preview's is
refused, and a retried or concurrent confirm can only rewrite identical bytes.
This guarantees that what is written is exactly what a preview returned. It is
not a defence against a model acting on injected instructions, which can call
preview and confirm itself; the MCP client's tool approval and the policy
profile are that defence.

Invitation delivery is server-specific (RFC 6638). SOGo, for example, mails
invitations on PUT only when SOGoAppointmentSendEMailNotifications is enabled,
honours SCHEDULE-AGENT only on ORGANIZER, never writes SCHEDULE-STATUS, and
ignores ``If-None-Match: *`` on PUT; hence the existence check before the PUT.

Edits and deletions follow the same two steps, but the preview reads the event
from the server and the digest binds its path, ETag and new text. The write
carries ``If-Match`` with the ETag just read. SOGo answers a mismatched
``If-Match`` on PUT with 412 but does not evaluate it on DELETE.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import ssl
from email.utils import parseaddr
from urllib.parse import quote, unquote, urlsplit

import keyring

from . import calendars
from . import ics
from . import outgoing

KEYRING_SERVICE = "thunderbird-mcp"
MAX_RESPONSE = 1024 * 1024
MAX_ATTENDEES = 100
MAX_TITLE = 500
# The escaped DESCRIPTION line must stay within the parser's line limit, so that
# anything written here can be read back, edited and deleted.
MAX_DESCRIPTION = ics.MAX_LINE_CHARS - len("DESCRIPTION:")
_UID = re.compile(r"([0-9]{8}T[0-9]{6}Z)-([0-9a-f]{32})")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# Extended ISO 8601 only: no week dates, basic format or fractional seconds.
_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?(Z|z|[+-][0-9]{2}:[0-9]{2})?")
YEARS = (1900, 9998)
UID_LIFETIME = dt.timedelta(hours=24)
# Edit and delete digests are not consumed; a short life limits replays, e.g. of a
# deletion after the same bytes were restored at the same path.
CHANGE_LIFETIME = dt.timedelta(minutes=15)
UID_CLOCK_SKEW = dt.timedelta(minutes=5)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
SYNC_NOTE = ("The event appears in Thunderbird, and therefore in list_events, only after Thunderbird's "
             "next sync of this calendar.")
STATUS_MEANING = {"1.0": "pending", "1.1": "sent, delivery unknown", "1.2": "delivered"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class CalDAVError(RuntimeError):
    """A CalDAV request failed; the message never contains credentials or server text."""


def _entry(calendar_id: str, prefs: dict) -> dict:
    """The registry entry and the account its invitation identity belongs to."""
    if not isinstance(calendar_id, str) or not calendar_id or len(calendar_id) > 200:
        raise ValueError("calendar_id must be a calendar ID from list_calendars")
    calendar = next((item for item in calendars._registry(prefs) if item["id"] == calendar_id), None)
    if calendar is None:
        raise LookupError("Unknown calendar ID; use list_calendars")
    # None: Thunderbird's default identity or none; the caller then names the account.
    calendar["account_id"] = calendars._owner(calendar, prefs)
    return calendar


def _endpoint(calendar: dict, prefs: dict) -> dict:
    """Validate that the calendar is a writable CalDAV collection with a safe URL."""
    def pref(name):
        return prefs.get(f"calendar.registry.{calendar['id']}.{name}")
    if calendar["type"] != "caldav":
        raise ValueError(f"Only CalDAV calendars can be written; this calendar is of type {calendar['type']!r}")
    if calendar["read_only"] or calendar["disabled"]:
        raise ValueError("This calendar is read-only or disabled in Thunderbird")
    uri, username = pref("uri"), pref("username")
    if not isinstance(uri, str) or _CONTROL.search(uri) or " " in uri:
        raise ValueError("The calendar has no usable URL in Thunderbird's registry")
    parts = urlsplit(uri)
    try:
        port = parts.port
    except ValueError:
        raise ValueError("The calendar URL in Thunderbird's registry has an invalid port") from None
    host = parts.hostname or ""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise ValueError("The calendar URL must use HTTPS; plain HTTP is allowed only to a loopback address")
    if not host or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("The calendar URL must be a plain collection URL without credentials, query or fragment")
    if not isinstance(username, str) or not username or ":" in username or _CONTROL.search(username):
        raise ValueError("The calendar has no usable username in Thunderbird's registry")
    path = parts.path if parts.path.endswith("/") else parts.path + "/"
    return {"id": calendar["id"], "name": calendar["name"], "scheme": parts.scheme, "host": host,
            "port": port or (443 if parts.scheme == "https" else 80), "path": path, "username": username,
            "force_email_scheduling": pref("forceEmailScheduling") is True}


def _credential_key(target: dict) -> str:
    # Bound to the server origin and user: a changed registry URL finds no password.
    binding = ["caldav", target["scheme"], target["host"].lower(), target["port"], target["username"]]
    return "caldav:" + hashlib.sha256(json.dumps(binding, separators=(",", ":")).encode()).hexdigest()


def _password_command(calendar_id: str) -> str:
    return f"tbmail password-set --protocol caldav --calendar {shlex.quote(calendar_id)}"


def _password(target: dict) -> str:
    try:
        value = keyring.get_password(KEYRING_SERVICE, _credential_key(target))
    except Exception as exc:
        raise RuntimeError(f"Cannot access the system keyring ({type(exc).__name__})") from None
    if not value:
        raise RuntimeError("No CalDAV password is stored for this calendar's server; run: "
                           + _password_command(target["id"]))
    return value


def store_password(calendar_id: str, secret: str) -> dict:
    """Store the CalDAV password; call only from a terminal prompt or private stdin."""
    prefs = outgoing._prefs()
    target = _endpoint(_entry(calendar_id, prefs), prefs)
    if not isinstance(secret, str) or not secret or len(secret) > 65536 or any(char in secret for char in "\r\n\x00"):
        raise ValueError("Password must be nonempty text without CR, LF, or NUL characters")
    try:
        keyring.set_password(KEYRING_SERVICE, _credential_key(target), secret)
    except Exception as exc:
        raise RuntimeError(f"Cannot store the CalDAV password in the keyring ({type(exc).__name__})") from None
    return {"stored": True, "protocol": "caldav", "calendar_id": target["id"], "host": target["host"],
            "credential_available": True}


def _moment(value: str, name: str, zone: dt.tzinfo) -> dt.datetime:
    if not _DATE_TIME.fullmatch(value):
        raise ValueError(f"{name} must be an ISO date (all-day) or a date-time like 2026-12-01T10:00")
    try:
        moment = dt.datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    except ValueError:
        raise ValueError(f"{name} must be a valid ISO date-time") from None
    if moment.tzinfo is not None:
        return moment
    aware = moment.replace(tzinfo=zone)
    if aware.astimezone(dt.timezone.utc).astimezone(zone).replace(tzinfo=None) != moment:
        raise ValueError(f"{name} does not exist in that timezone (daylight-saving gap)")
    if moment.replace(fold=1, tzinfo=zone).utcoffset() != aware.utcoffset():
        raise ValueError(f"{name} is ambiguous in that timezone (daylight-saving overlap); give a UTC offset")
    return aware


def _years(*values) -> None:
    # Outside this range date arithmetic overflows and strftime stops zero-padding years.
    if not all(YEARS[0] <= value.year <= YEARS[1] for value in values):
        raise ValueError(f"start and end must lie between the years {YEARS[0]} and {YEARS[1]}")


def _times(start: str, end: str, zone: dt.tzinfo):
    """Return (dtstart, dtend, all_day); all-day ends become exclusive dates."""
    for value, name in ((start, "start"), (end, "end")):
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError(f"{name} must be an ISO date or date-time")
    start, end = start.strip(), end.strip()
    if _DATE.fullmatch(start) and _DATE.fullmatch(end):
        try:
            first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
        except ValueError:
            raise ValueError("start and end must be valid dates") from None
        if last < first:
            raise ValueError("end must not be before start")
        _years(first, last)
        last += dt.timedelta(days=1)
    elif _DATE.fullmatch(start) or _DATE.fullmatch(end):
        raise ValueError("Give both start and end as dates (all-day) or both as date-times")
    else:
        first, last = _moment(start, "start", zone), _moment(end, "end", zone)
        if last <= first:
            raise ValueError("end must be after start")
        _years(first, last)
    return first, last, isinstance(first, dt.date) and not isinstance(first, dt.datetime)


def _text(value, name: str, limit: int, *, multiline: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"{name} must be text of at most {limit} characters")
    if not multiline and _CONTROL.search(value):
        raise ValueError(f"{name} must be a single line without control characters")
    if limit == MAX_DESCRIPTION and len(ics.escape_text(value)) > limit:
        raise ValueError(f"{name} is too long once escaped for iCalendar (at most {limit} characters, counting "
                         "each newline, comma, semicolon and backslash twice)")
    return value.strip() if not multiline else value


def _calendar_text(event: dict, *, method: str | None, client_scheduling: bool) -> str:
    """Serialize the event; the stored copy has no METHOD (RFC 4791 4.1)."""
    agent = {"SCHEDULE-AGENT": "CLIENT"} if client_scheduling else {}
    dates = {"VALUE": "DATE"} if event["all_day"] else {}
    lines = ["BEGIN:VCALENDAR\r\n", "VERSION:2.0\r\n", "PRODID:-//thunderbird-mcp//create_event//EN\r\n",
             *([f"METHOD:{method}\r\n"] if method else []), "BEGIN:VEVENT\r\n",
             ics.content_line("UID", event["uid"]), ics.content_line("DTSTAMP", event["stamp"]),
             ics.content_line("SEQUENCE", "0"),
             ics.content_line("DTSTART", ics.format_value(event["start"]), dates),
             ics.content_line("DTEND", ics.format_value(event["end"]), dates),
             ics.content_line("SUMMARY", ics.escape_text(event["title"]))]
    if event["location"]:
        lines.append(ics.content_line("LOCATION", ics.escape_text(event["location"])))
    if event["description"]:
        lines.append(ics.content_line("DESCRIPTION", ics.escape_text(event["description"])))
    if event["attendees"]:
        # SOGo reads SCHEDULE-AGENT from ORGANIZER, RFC 6638 servers from each ATTENDEE.
        organizer = event["organizer"]
        lines.append(ics.content_line("ORGANIZER", "mailto:" + organizer["email"],
                                      {**({"CN": organizer["name"]} if organizer["name"] else {}), **agent}))
        for person in event["attendees"]:
            lines.append(ics.content_line("ATTENDEE", "mailto:" + person["email"], {
                **({"CN": person["name"]} if person["name"] else {}), "ROLE": "REQ-PARTICIPANT",
                "PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE", **agent}))
    lines += ["STATUS:CONFIRMED\r\n", "TRANSP:OPAQUE\r\n", "END:VEVENT\r\n", "END:VCALENDAR\r\n"]
    return "".join(lines)


def _when(event: dict) -> str:
    if event["all_day"]:
        last = event["end"] - dt.timedelta(days=1)
        return f"{event['start'].isoformat()} (all day)" if last == event["start"] \
            else f"{event['start'].isoformat()} to {last.isoformat()} (all day)"
    zone = event["zone"]
    start, end = (event["start"].astimezone(zone), event["end"].astimezone(zone)) if zone else (event["start"], event["end"])
    label = event["zone_name"] or start.strftime("UTC%z")
    end_text = end.strftime("%H:%M") if end.date() == start.date() else end.strftime("%Y-%m-%d %H:%M")
    return f"{start:%Y-%m-%d %H:%M} to {end_text} ({label})"


def _invitation_mail(event: dict) -> tuple[str, str]:
    organizer = event["organizer"]
    lines = [f"{organizer['name'] or organizer['email']} invites you to: {event['title']}", "",
             f"When: {_when(event)}"]
    if event["location"]:
        lines.append(f"Where: {event['location']}")
    if event["description"]:
        lines += ["", event["description"]]
    return f"Invitation: {event['title']}", "\n".join(lines) + "\n"


def _request(target: dict, password: str, timeout: float, method: str, body: bytes | None = None,
             headers: dict | None = None, *, resource: str | None = None,
             uncertain: str | None = None) -> tuple[int, bytes | None, str | None]:
    """One request, by default to target["resource"]; returns (status, body or None when too large, ETag)."""
    if target["scheme"] == "https":
        connection = http.client.HTTPSConnection(target["host"], target["port"], timeout=timeout,
                                                 context=ssl.create_default_context())
    else:
        connection = http.client.HTTPConnection(target["host"], target["port"], timeout=timeout)
    token = base64.b64encode(f"{target['username']}:{password}".encode()).decode()
    try:
        try:
            connection.connect()
        except (OSError, http.client.HTTPException) as exc:
            raise CalDAVError(f"Could not connect to the calendar server ({type(exc).__name__}); nothing was sent") from None
        try:
            connection.request(method, resource or target["resource"], body=body, headers={
                "Authorization": "Basic " + token, "User-Agent": "thunderbird-mcp", **(headers or {})})
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE + 1)
        except (OSError, http.client.HTTPException) as exc:
            if method in ("PUT", "DELETE"):
                raise CalDAVError(f"The connection failed during the write ({type(exc).__name__}); " + (
                    uncertain or "the event may or may not exist now. Do not retry blindly: repeat the confirmed "
                    "call with the same uid, which reports an existing event instead of writing it again.")) from None
            raise CalDAVError(f"The calendar server did not answer ({type(exc).__name__})") from None
    finally:
        connection.close()
    return response.status, (data if len(data) <= MAX_RESPONSE else None), response.getheader("ETag")


def _failure(status: int, action: str, calendar_id: str, hint: str = (
        "The event was probably not created; repeating the confirmed call with the same uid reports it if it "
        "was.")) -> CalDAVError:
    if status == 401:
        return CalDAVError(f"The calendar server rejected the stored credentials while {action}; nothing was "
                           f"written. Store the correct password with: {_password_command(calendar_id)}")
    if status == 403:
        return CalDAVError(f"The calendar server forbade {action} (HTTP 403); nothing was written")
    if 300 <= status < 400:
        return CalDAVError(f"The calendar server redirected while {action} (HTTP {status}); redirects are not "
                           "followed. Check the calendar URL in Thunderbird.")
    if status >= 500:
        return CalDAVError(f"The calendar server failed while {action} (HTTP {status}). {hint}")
    return CalDAVError(f"The calendar server refused {action} (HTTP {status})")


def _scheduling(data: bytes | None, uid: str) -> list[dict] | None:
    """SCHEDULE-STATUS per attendee in the server's stored copy, or None if unreadable."""
    if data is None:
        return None
    try:
        roots = ics.parse(data.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    events = [event for root in roots if root.name == "VCALENDAR" for event in root.children("VEVENT")
              if _uid(event) == uid]
    if not events:
        return None
    result = []
    for prop in events[0].get_all("ATTENDEE")[:MAX_ATTENDEES]:
        status = prop.params.get("SCHEDULE-STATUS")
        code = status.split(";", 1)[0].strip()[:20] if status else None
        result.append({"email": ics.address(prop), "schedule_status": code,
                       "meaning": None if code is None else STATUS_MEANING.get(code, "failed" if code[:1] in "35" else "other")})
    return result


def _attendees(attendees) -> tuple[list[str], list[dict]]:
    if attendees is not None and isinstance(attendees, list) and len(attendees) > MAX_ATTENDEES:
        raise ValueError(f"At most {MAX_ATTENDEES} attendees are supported")
    shown, addresses = outgoing._addresses(attendees, "Attendee")
    for address in addresses:
        # The calendar reader's own rule, so a quoted local part cannot yield an invalid mailto: URI.
        if ics.address(ics.Property("ATTENDEE", {}, "mailto:" + address, "")) is None:
            raise ValueError("Each attendee must be a plain address without a quoted local part")
    return shown, [{"email": address, "name": parseaddr(display)[0] or None}
                   for display, address in zip(shown, addresses)]


def _digest(target: dict, event: dict, invite_by_mail: bool) -> str:
    """Bind the uid to the target and every input of the written and mailed bytes."""
    canonical = [target["id"], target["scheme"], target["host"].lower(), target["port"], target["path"],
                 event["stamp"], ics.format_value(event["start"]), ics.format_value(event["end"]), event["all_day"],
                 event["zone_name"], event["title"], event["location"], event["description"],
                 # Exactly the values written, so a confirm can only reproduce the previewed bytes.
                 [[person["email"], person["name"]] for person in event["attendees"]],
                 event["organizer"] and [event["organizer"]["email"], event["organizer"]["name"]],
                 invite_by_mail]
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()[:32]


def _timeout(account: str | None) -> float:
    if account is not None:
        return outgoing.account_config(account)["timeout"]
    value = float(os.environ.get("TB_NETWORK_TIMEOUT", "15"))
    if not 0 < value <= 60:
        raise ValueError("TB_NETWORK_TIMEOUT must be greater than 0 and at most 60 seconds")
    return value


def _writable(calendar_id: str, account: str | None, tool: str) -> tuple[dict, dict, str | None]:
    """The calendar, prefs and resolved account, once calendar-write is permitted for them."""
    from . import policy as access
    prefs = outgoing._prefs()
    calendar = _entry(calendar_id, prefs)
    selected = calendar["account_id"]
    if selected is None:
        # Thunderbird's default identity is not recorded per calendar, so no account owns this one.
        if access.current().accounts is not None:
            raise access.PolicyError("Under an account allowlist, only calendars whose invitation identity "
                                     "belongs to a permitted account can be written")
        if account is not None:
            selected = outgoing._account_id(account, prefs)
    access.require("calendar-write", tool=tool, account=selected)
    if calendar["account_id"] is not None and account is not None \
            and outgoing._account_id(account, prefs) != selected:
        raise ValueError("That calendar belongs to another account")
    return calendar, prefs, selected


def _may_notify(tool: str, account: str | None, refusal: str) -> None:
    """A scheduling server may email other people, or change their same-server calendars, on a
    write. That is a send in effect, so a send tool must itself be permitted: the profile check
    alone always passes, since calendar-write exists only in full."""
    from . import policy as access
    access.require("send", tool=tool, account=account)
    if not access.allowed("send_draft", "send"):
        raise access.PolicyError(refusal)


def _stamp(token, name: str, tool: str, lifetime: dt.timedelta = UID_LIFETIME) -> str:
    """The DTSTAMP a preview token was issued at, if the token is well formed and current."""
    match = _UID.fullmatch(token) if isinstance(token, str) else None
    try:
        issued = dt.datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc) if match else None
    except ValueError:
        issued = None
    if issued is None:
        raise ValueError(f"{name} must be the value returned by the preview call")
    # An old confirm replayed later could undo or repeat changes made since.
    if not -UID_CLOCK_SKEW <= _now() - issued <= lifetime:
        label = f"{lifetime // dt.timedelta(hours=1)} hours" if lifetime >= dt.timedelta(hours=1) \
            else f"{lifetime // dt.timedelta(minutes=1)} minutes"
        raise ValueError(f"This {name} is more than {label} old or from the future; call {tool} without "
                         f"confirm and {name} to preview again")
    return match[1]


def create_event(calendar_id: str, title: str, start: str, end: str, timezone: str | None = None,
                 location: str | None = None, description: str | None = None,
                 attendees: list[str] | None = None, invite_by_mail: bool = False,
                 uid: str | None = None, confirm: bool = False, account: str | None = None) -> dict:
    from . import policy as access
    if not isinstance(confirm, bool) or not isinstance(invite_by_mail, bool):
        raise ValueError("confirm and invite_by_mail must be true or false")
    # Deeply nested zone paths make ZoneInfo recurse until RecursionError.
    if timezone is not None and (not isinstance(timezone, str) or len(timezone) > 64):
        raise ValueError("timezone must be an IANA zone name such as Europe/Berlin")
    shown, people = _attendees(attendees)
    if invite_by_mail and not people:
        raise ValueError("invite_by_mail needs at least one attendee")
    calendar, prefs, selected = _writable(calendar_id, account, "create_event")
    if selected is None and people:
        raise ValueError("This calendar has no invitation identity of its own; pass account to choose "
                         "the mail account whose identity organizes the meeting")
    if people:
        _may_notify("create_event", selected, "Events with attendees can notify them, so they need send_draft to "
                    "be permitted as well; without it create_event writes only events without attendees")
    if invite_by_mail:
        access.require("draft", tool="create_event", account=selected)
    target = _endpoint(calendar, prefs)
    organizer = None
    if people:
        config = outgoing.account_config(selected, identity=calendar["identity_key"]
                                         if calendar["account_id"] is not None else None)
        if not config["from_email"]:
            raise ValueError("The organizer's mail identity has no email address")
        organizer = {"email": config["from_email"], "name": parseaddr(config["from"])[0] or None,
                     "identity_id": config["identity_id"]}
        if any(person["email"].casefold() == organizer["email"].casefold() for person in people):
            raise ValueError("attendees must not include the organizer's own address")

    title = _text(title, "title", MAX_TITLE)
    if not title:
        raise ValueError("title must not be empty")
    location = _text(location, "location", MAX_TITLE)
    description = _text(description, "description", MAX_DESCRIPTION, multiline=True)
    zone, zone_name = calendars._display_zone(timezone, prefs)
    first, last, all_day = _times(start, end, zone)
    if uid is None:
        if confirm:
            raise ValueError("confirm=True needs the uid returned by the preview call")
        stamp = _now().strftime("%Y%m%dT%H%M%SZ")
    else:
        stamp = _stamp(uid, "uid", "create_event")
    event = {"stamp": stamp, "title": title, "location": location or None, "description": description or None,
             "start": first, "end": last, "all_day": all_day, "zone": zone, "zone_name": zone_name,
             "attendees": people, "organizer": organizer and {key: organizer[key] for key in ("email", "name")}}
    event["uid"] = f"{stamp}-{_digest(target, event, invite_by_mail)}"
    if uid is not None and uid != event["uid"]:
        raise ValueError("uid does not match these arguments; call create_event without confirm and uid to "
                         "preview the event again")
    uid = event["uid"]
    stored = _calendar_text(event, method=None, client_scheduling=invite_by_mail)
    target["resource"] = target["path"] + uid + ".ics"
    shown_time = (lambda value: value.isoformat()) if all_day else (lambda value: value.astimezone(zone).isoformat())
    result = {"uid": uid, "calendar": {"id": target["id"], "name": target["name"], "host": target["host"],
                                        "account_id": selected},
              "organizer": event["organizer"], "attendees": people, "title": title,
              "start": shown_time(first), "end": shown_time(last), "all_day": all_day, "timezone": zone_name,
              "invite_by_mail": invite_by_mail, "icalendar": stored}
    if people and not invite_by_mail:
        result["warning"] = ("This event has attendees: writing it may make the calendar server email them "
                             "immediately. Confirm only if the user wants these people notified.")
    if target["force_email_scheduling"]:
        result["thunderbird_setting"] = ("Thunderbird is set to send invitations for this calendar by email "
                                         "rather than rely on the server; consider invite_by_mail=true.")
    if not confirm:
        try:
            _password(target)
            credential = {"credential_available": True}
        except RuntimeError as exc:
            credential = {"credential_available": False, "credential_error": str(exc)}
        return {"status": "preview", "written": False, **result, **credential,
                "next_step": "After the user approves this exact event, call create_event again with the same "
                             f"arguments plus uid={uid!r} and confirm=true. Nothing has been written.",
                "note": "Times are stored in UTC. " + SYNC_NOTE}

    secret = _password(target)
    timeout = _timeout(selected)
    status, existing, _ = _request(target, secret, timeout, "GET")
    if status == 200:
        outcome = "already_exists"
    elif status == 404:
        status, _, _ = _request(target, secret, timeout, "PUT", stored.encode(), {
            "Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
        if status == 201:
            outcome = "created"
        elif status in (200, 204):
            # RFC 9110: 200/204 answer a PUT that replaced an existing resource, e.g. a concurrent
            # confirm on a server that ignores If-None-Match. Its uid makes the bytes identical.
            outcome = "replaced"
        elif status == 412:
            outcome, existing = "already_exists", None
        else:
            raise _failure(status, "creating the event", target["id"])
    else:
        raise _failure(status, "checking whether the event exists", target["id"])

    if outcome != "already_exists" or existing is None:
        try:
            status, existing, _ = _request(target, secret, timeout, "GET")
            existing = existing if status == 200 else None
        except CalDAVError:
            existing = None
    people_status = _scheduling(existing, uid)
    reported = [item for item in people_status or [] if item["schedule_status"]]
    if invite_by_mail:
        delivery = ("The server was asked not to send invitations (SCHEDULE-AGENT=CLIENT); whether it honours "
                    "that is server-specific. Attendees are invited only when the user sends the draft below "
                    "with send_draft.")
    elif reported:
        delivery = "The server reported a scheduling status per attendee (schedule_status)."
    elif people:
        delivery = ("Unknown: the server reported no SCHEDULE-STATUS, so whether it emailed the attendees is "
                    "not known. Ask the attendees, or check the server's configuration.")
    else:
        delivery = "No attendees; no invitation is involved."
    response = {"status": outcome, "written": outcome != "already_exists", **result,
                "server_scheduling": people_status, "invitation_delivery": delivery}
    response["note"] = {
        "created": "The event was written to the calendar server. ",
        "replaced": ("The server reports it replaced an existing resource for this uid, which holds the same "
                     "content (for example from a concurrent confirm); edits made to that copy since are lost. "),
        "already_exists": ("An event with this uid, and therefore this content as first written, already exists "
                           "on the server; nothing was written. "),
    }[outcome] + SYNC_NOTE
    if invite_by_mail:
        subject, body = _invitation_mail(event)
        try:
            draft = outgoing.prepare_draft(shown, subject, body, account=selected, identity=organizer["identity_id"],
                                           idempotency_key=f"create_event:{uid}",
                                           calendar=_calendar_text(event, method="REQUEST", client_scheduling=False))
        except Exception as exc:
            response["invitation_draft"] = None
            response["invitation_draft_error"] = (f"The event exists but the invitation draft could not be "
                                                  f"prepared ({type(exc).__name__}: {exc})")
        else:
            response["invitation_draft"] = {key: draft.get(key) for key in ("draft_id", "status", "revision",
                                                                            "to", "subject")}
            response["note"] += (" The invitation mail is a draft only: nothing has been sent. Send it with "
                                 "send_draft when the user asks.")
    return response


# RFC 3986 pchar characters that stay literal in a request path.
_PATH_SAFE = "/:@!$&'()*+,;=-._~"
_DAV = "{DAV:}"
DELETE_NOTE = ("The deletion is sent with If-Match, but whether that guards against a change made after the "
               "event was read depends on the server honouring If-Match on DELETE; SOGo, for one, does not. ")
CHANGE_NOTE = ("Only the requested properties were changed; every other property, alarm and timezone of the "
               "server's copy is kept. Times are written in UTC, as create_event writes them. ")


def _resource_path(target: dict, decoded: str) -> str | None:
    """Encode a decoded server path, or None unless it names a resource inside the collection.

    Only the path is ever taken from the store or the server; the origin stays the registry's,
    so a hostile href cannot send the stored password elsewhere.
    """
    collection = re.sub(r"/+", "/", unquote(target["path"]))
    decoded = re.sub(r"/+", "/", decoded)
    if (_CONTROL.search(decoded) or not decoded.startswith(collection)
            or decoded == collection or {".", ".."} & set(decoded.split("/"))):
        return None
    return quote(decoded, safe=_PATH_SAFE)


def _cached_location(calendar: dict, uid: str) -> tuple[str, str | None] | None:
    """(decoded path, ETag) that Thunderbird's offline cache recorded for this item.

    CalDavCalendar.setMetaData stores "etag\\x1Apath\\x1AisInboxItem" in cal_metadata for
    cached calendars, updated only at sync: the path locates the item, the ETag may be stale.
    """
    try:
        with calendars._store("cache") as (conn, _):
            row = conn.execute("SELECT value FROM cal_metadata WHERE cal_id=? AND item_id=?",
                               (calendar["id"], uid)).fetchone()
    except calendars.CalendarUnavailable:
        return None
    value = row[0] if row else None
    value = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    parts = value.split("\x1a") if isinstance(value, str) else []
    if len(parts) != 3 or not parts[1]:
        return None
    return parts[1], parts[0] or None


def _search(target: dict, secret: str, timeout: float, uid: str) -> list[str]:
    """Resource paths a calendar-query REPORT finds for the UID (text-match is a substring match)."""
    from xml.etree.ElementTree import ParseError
    from xml.sax.saxutils import escape
    from defusedxml import DefusedXmlException
    from defusedxml.ElementTree import fromstring
    query = ('<?xml version="1.0" encoding="utf-8"?>'
             '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
             '<D:prop><D:getetag/></D:prop><C:filter><C:comp-filter name="VCALENDAR">'
             '<C:comp-filter name="VEVENT"><C:prop-filter name="UID">'
             f'<C:text-match collation="i;octet">{escape(uid)}</C:text-match>'
             '</C:prop-filter></C:comp-filter></C:comp-filter></C:filter></C:calendar-query>')
    status, data, _ = _request(target, secret, timeout, "REPORT", query.encode(), {
        "Depth": "1", "Content-Type": "application/xml; charset=utf-8"}, resource=target["path"])
    if status != 207:
        raise _failure(status, "searching the calendar for the event", target["id"], "Nothing was changed.")
    try:
        root = fromstring(data or b"")
    except (ParseError, DefusedXmlException):
        raise CalDAVError("The calendar server's search answer could not be read; nothing was changed") from None
    paths = []
    for response in root.iter(_DAV + "response"):
        href = (response.findtext(_DAV + "href") or "").strip()
        parts = urlsplit(href)
        if parts.scheme or parts.netloc:
            try:
                origin = (parts.scheme, (parts.hostname or "").lower(), parts.port)
            except ValueError:
                continue
            if origin[:2] != (target["scheme"], target["host"].lower()) or origin[2] not in (None, target["port"]):
                continue
        path = _resource_path(target, unquote(parts.path)) if not (parts.query or parts.fragment) else None
        if path and path not in paths:
            paths.append(path)
    return paths[:10]


def _uid(component: ics.Component) -> str | None:
    """The UID as Thunderbird stores it as the item ID: a TEXT value, unescaped."""
    prop = component.get("UID")
    return ics.unescape_text(prop.value.strip()) if prop else None


def _object(data: bytes | None, uid: str) -> ics.Component | None:
    """The VCALENDAR if it holds this UID's events, None if it holds another UID."""
    if data is None:
        raise CalDAVError("The event on the server exceeds the 1 MiB read limit; nothing was changed")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise CalDAVError("The event on the server is not valid UTF-8; nothing was changed") from None
    try:
        roots = ics.parse(text)
    except ValueError as exc:
        # ics errors are fixed texts such as "iCalendar line exceeds the length limit".
        raise CalDAVError(f"The event on the server cannot be parsed ({exc}); nothing was changed") from None
    if len(roots) != 1 or roots[0].name != "VCALENDAR":
        raise CalDAVError("The server's resource is not one iCalendar object; nothing was changed")
    items = [child for child in roots[0].components if child.name != "VTIMEZONE"]
    uids = {_uid(item) for item in items}
    if uid not in uids:
        return None
    if uids != {uid} or any(item.name != "VEVENT" for item in items):
        raise CalDAVError("The server's resource holds more than this event; nothing was changed")
    return roots[0]


def _locate(target: dict, calendar: dict, secret: str, timeout: float, uid: str) -> dict:
    """Find the event's resource: Thunderbird's cached path first, then a UID search.

    The ETag used for If-Match always comes from a fresh GET, never from the cache.
    """
    cached = _cached_location(calendar, uid)
    tried = []
    for source in ("cache", "search"):
        paths = ([_resource_path(target, cached[0])] if cached else []) if source == "cache" \
            else _search(target, secret, timeout, uid)
        for path in paths:
            if not path or path in tried:
                continue
            tried.append(path)
            status, data, etag = _request(target, secret, timeout, "GET", resource=path)
            if status == 404:
                continue
            if status != 200:
                raise _failure(status, "reading the event", target["id"], "Nothing was changed.")
            root = _object(data, uid)
            if root is None:
                continue
            if not etag:
                raise CalDAVError("The calendar server sent no ETag for the event, so it cannot be changed "
                                  "safely; nothing was changed")
            return {"path": path, "etag": etag, "body": data, "root": root, "found_by": source,
                    "thunderbird_copy_current": None if not cached or not cached[1] else cached[1] == etag}
    raise LookupError("The event was not found on the calendar server (it may have been deleted or moved "
                      "since Thunderbird's last sync); nothing was changed")


def _own_address(calendar: dict, selected: str | None) -> str | None:
    """The address create_event would organize with: the calendar's identity, else the selected account's."""
    if selected is None:
        return None
    return outgoing.account_config(selected, identity=calendar["identity_key"]
                                   if calendar["account_id"] is not None else None)["from_email"] or None


def _summary(root: ics.Component, own: str | None) -> dict:
    events = root.children("VEVENT")
    master = next((item for item in events if not item.get("RECURRENCE-ID")), events[0])

    def text(name):
        prop = master.get(name)
        return ics.unescape_text(prop.value) if prop else None
    def person(prop):
        return ics.address(prop) or prop.value.strip()
    mine = own.casefold() if own else None
    people = {person(prop) for item in events for prop in item.get_all("ATTENDEE") + item.get_all("ORGANIZER")}
    organizer = master.get("ORGANIZER")
    return {"title": text("SUMMARY"), "start": master.get("DTSTART") and master.get("DTSTART").value,
            "end": master.get("DTEND") and master.get("DTEND").value, "location": text("LOCATION"),
            "recurring": len(events) > 1 or any(item.get(name) for item in events
                                                for name in ("RRULE", "RDATE", "RECURRENCE-ID")),
            "modified_occurrences": sum(1 for item in events if item.get("RECURRENCE-ID")),
            "foreign_organizer": person(organizer) if organizer and person(organizer).casefold() != mine else None,
            "other_people": sorted(item for item in people if item.casefold() != mine)[:MAX_ATTENDEES]}


def _line(name: str, value: str, params: dict | None = None) -> ics.Property:
    return ics.parse_line(ics.content_line(name, value, params).replace("\r\n ", "")[:-2])


def _edited(root: ics.Component, stamp: str, changes: dict) -> str:
    """Replace only the changed properties; RFC 5545 needs a new DTSTAMP, LAST-MODIFIED and SEQUENCE."""
    event = root.children("VEVENT")[0]
    sequence = event.get("SEQUENCE")
    try:
        number = int(sequence.value.strip()) + 1 if sequence else 1
    except ValueError:
        number = 1
    replaced = {"DTSTAMP": [_line("DTSTAMP", stamp)], "LAST-MODIFIED": [_line("LAST-MODIFIED", stamp)],
                "SEQUENCE": [_line("SEQUENCE", str(number))]}
    for name, key in (("SUMMARY", "title"), ("LOCATION", "location"), ("DESCRIPTION", "description")):
        if changes.get(key) is not None:
            replaced[name] = [_line(name, ics.escape_text(changes[key]))] if changes[key] else []
    if changes.get("start") is not None:
        dates = {"VALUE": "DATE"} if changes["all_day"] else {}
        replaced.update(DTSTART=[_line("DTSTART", ics.format_value(changes["start"]), dates)],
                        DTEND=[_line("DTEND", ics.format_value(changes["end"]), dates)], DURATION=[])
    properties, done = [], set()
    for prop in event.properties:
        if prop.name not in replaced:
            properties.append(prop)
        elif prop.name not in done:
            properties.extend(replaced[prop.name])
            done.add(prop.name)
    for name, lines in replaced.items():
        if name not in done:
            properties.extend(lines)
    event.properties = properties
    return ics.serialize(root, folded=True)


def _change_digest(target: dict, path: str, etag: str, action: str, stamp: str, text: str | None) -> str:
    canonical = [target["id"], target["scheme"], target["host"].lower(), target["port"], target["path"], path, etag,
                 action, stamp, text]
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()[:32]


def _authorized(tool: str, calendar_id: str, event_id: str, recurrence_id, account: str | None) -> tuple:
    """(calendar, prefs, account, target) once the arguments are valid and calendar-write is permitted."""
    if not isinstance(event_id, str) or not event_id or len(event_id) > 1000 or _CONTROL.search(event_id):
        raise ValueError("event_id must be an event ID from list_events")
    if recurrence_id is not None:
        raise ValueError(f"{tool} changes a whole event; editing or deleting a single occurrence is not "
                         "supported. Omit recurrence_id.")
    calendar, prefs, selected = _writable(calendar_id, account, tool)
    return calendar, prefs, selected, _endpoint(calendar, prefs)


def _read(target: dict, calendar: dict, selected: str | None, event_id: str) -> tuple:
    """(secret, timeout, found): the event as the server has it now."""
    secret, timeout = _password(target), _timeout(selected)
    found = _locate(target, calendar, secret, timeout, event_id)
    found["summary"] = _summary(found["root"], _own_address(calendar, selected))
    return secret, timeout, found


def _notification_check(tool: str, selected: str | None, found: dict, effect: str) -> dict:
    people = found["summary"]["other_people"]
    if not people:
        return {}
    _may_notify(tool, selected, f"This event involves other people, and {effect} can make the calendar server "
                f"email them, so {tool} needs send_draft to be permitted as well")
    return {"warning": f"This event involves other people ({', '.join(people)}); {effect} may make the calendar "
                       "server email them immediately. Confirm only if the user wants that."}


def _confirmed(digest, tool: str, expected: str, stamp: str) -> None:
    if digest != f"{stamp}-{expected}":
        raise ValueError("digest does not match: the arguments differ from the preview's, or the event changed on "
                         f"the server since the preview. Nothing was changed; call {tool} without confirm and "
                         "digest to preview the current event again.")


def _conflict(found: dict, action: str) -> dict:
    return {"status": "conflict", "written": False, "href": found["path"],
            "note": f"The event changed on the calendar server after it was read (HTTP 412 on the conditional "
                    f"{action}), so nothing was overwritten. Preview again to see the current event."}


def _delivery(people: list[str], scheduling: list[dict] | None) -> str:
    if not people:
        return "No other people are involved; nothing is delivered."
    if any(item["schedule_status"] for item in scheduling or []):
        return "The server reported a scheduling status per attendee (server_scheduling)."
    return ("Unknown: the server reported nothing about notifying the other people, so whether it emailed them "
            "is not known.")


def update_event(calendar_id: str, event_id: str, title: str | None = None, start: str | None = None,
                 end: str | None = None, timezone: str | None = None, location: str | None = None,
                 description: str | None = None, attendees: list[str] | None = None,
                 recurrence_id: str | None = None, digest: str | None = None, confirm: bool = False,
                 account: str | None = None) -> dict:
    if not isinstance(confirm, bool):
        raise ValueError("confirm must be true or false")
    if attendees is not None:
        raise ValueError("Changing the attendee list is not supported; update_event keeps the attendees as they are")
    if timezone is not None and (not isinstance(timezone, str) or len(timezone) > 64):
        raise ValueError("timezone must be an IANA zone name such as Europe/Berlin")
    if (start is None) != (end is None) or (timezone is not None and start is None):
        raise ValueError("Give start and end together to change the time; timezone applies only to them")
    changes = {"title": _text(title, "title", MAX_TITLE), "location": _text(location, "location", MAX_TITLE),
               "description": _text(description, "description", MAX_DESCRIPTION, multiline=True)}
    if title is not None and not changes["title"]:
        raise ValueError("title must not be empty")
    if start is None and all(value is None for value in changes.values()):
        raise ValueError("Nothing to change: give title, start and end, location or description")
    calendar, prefs, selected, target = _authorized("update_event", calendar_id, event_id, recurrence_id, account)
    if start is not None:
        changes["start"], changes["end"], changes["all_day"] = _times(
            start, end, calendars._display_zone(timezone, prefs)[0])
    stamp = _stamp(digest, "digest", "update_event", CHANGE_LIFETIME) if confirm else _now().strftime("%Y%m%dT%H%M%SZ")
    secret, timeout, found = _read(target, calendar, selected, event_id)
    summary = found["summary"]
    if summary["recurring"]:
        raise ValueError("This event recurs; editing a recurring series or one of its occurrences is not "
                         "supported. Edit it in Thunderbird.")
    if summary["foreign_organizer"]:
        # RFC 5546: only the organizer revises an event and its SEQUENCE.
        raise ValueError(f"This event is organized by {summary['foreign_organizer']}, not by this calendar's "
                         "identity; only the organizer can change it. Edit or answer it in Thunderbird.")
    extra = _notification_check("update_event", selected, found, "changing it")
    text = _edited(found["root"], stamp, changes)
    expected = _change_digest(target, found["path"], found["etag"], "update", stamp, text)
    result = {"calendar": {"id": target["id"], "name": target["name"], "host": target["host"], "account_id": selected},
              "event_id": event_id, "href": found["path"], "current": {key: summary[key] for key in (
                  "title", "start", "end", "location")},
              "changes": {key: value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else value
                          for key, value in changes.items() if value is not None},
              "thunderbird_copy_current": found["thunderbird_copy_current"], "icalendar": text, **extra}
    if not confirm:
        return {"status": "preview", "written": False, "digest": f"{stamp}-{expected}", **result,
                "digest_expires_minutes": CHANGE_LIFETIME // dt.timedelta(minutes=1),
                "next_step": "After the user approves this change, call update_event again with the same arguments "
                             "plus this digest and confirm=true within 15 minutes. Nothing has been changed.",
                "note": CHANGE_NOTE + SYNC_NOTE}
    _confirmed(digest, "update_event", expected, stamp)
    status, _, _ = _request(target, secret, timeout, "PUT", text.encode(), {
        "Content-Type": "text/calendar; charset=utf-8", "If-Match": found["etag"]}, resource=found["path"],
        uncertain="the change may or may not have been made. Do not retry blindly: preview again, which shows "
                  "the event as the server now has it.")
    if status == 412:
        return {**_conflict(found, "write"), "calendar": result["calendar"], "event_id": event_id}
    if status == 404:
        raise LookupError("The event was deleted on the server after it was read; nothing was written")
    if status not in (200, 201, 204):
        raise _failure(status, "updating the event", target["id"], "The change was probably not made; preview "
                       "again to see the server's current event.")
    scheduling = None
    if summary["other_people"]:
        try:
            status, data, _ = _request(target, secret, timeout, "GET", resource=found["path"])
            scheduling = _scheduling(data if status == 200 else None, event_id)
        except CalDAVError:
            pass
    return {"status": "updated", "written": True, **result, "server_scheduling": scheduling,
            "notification_delivery": _delivery(summary["other_people"], scheduling),
            "note": "The change was written to the calendar server. " + CHANGE_NOTE + SYNC_NOTE}


def delete_event(calendar_id: str, event_id: str, recurrence_id: str | None = None, digest: str | None = None,
                 confirm: bool = False, account: str | None = None) -> dict:
    if not isinstance(confirm, bool):
        raise ValueError("confirm must be true or false")
    calendar, prefs, selected, target = _authorized("delete_event", calendar_id, event_id, recurrence_id, account)
    stamp = _stamp(digest, "digest", "delete_event", CHANGE_LIFETIME) if confirm else _now().strftime("%Y%m%dT%H%M%SZ")
    secret, timeout, found = _read(target, calendar, selected, event_id)
    summary = found["summary"]
    extra = _notification_check("delete_event", selected, found, "deleting it")
    if summary["foreign_organizer"]:
        extra["warning"] += (f" It is an invitation from {summary['foreign_organizer']}: deleting it can make the "
                             "server send the organizer a decline.")
    if summary["recurring"]:
        extra["series"] = (f"This deletes the whole recurring series, including "
                           f"{summary['modified_occurrences']} modified occurrence(s).")
    expected = _change_digest(target, found["path"], found["etag"], "delete", stamp, None)
    result = {"calendar": {"id": target["id"], "name": target["name"], "host": target["host"], "account_id": selected},
              "event_id": event_id, "href": found["path"], "event": {key: summary[key] for key in (
                  "title", "start", "end", "location", "recurring")},
              "thunderbird_copy_current": found["thunderbird_copy_current"], **extra}
    if not confirm:
        return {"status": "preview", "written": False, "digest": f"{stamp}-{expected}", **result,
                "digest_expires_minutes": CHANGE_LIFETIME // dt.timedelta(minutes=1),
                "next_step": "After the user approves deleting this event, call delete_event again with the same "
                             "arguments plus this digest and confirm=true within 15 minutes. Nothing has been "
                             "deleted.",
                "note": DELETE_NOTE + "Thunderbird shows a deletion only after its next sync of this calendar."}
    _confirmed(digest, "delete_event", expected, stamp)
    status, _, _ = _request(target, secret, timeout, "DELETE", headers={"If-Match": found["etag"]},
                            resource=found["path"], uncertain="the event may or may not have been deleted. Preview "
                            "again: a deleted event is reported as not found.")
    if status == 412:
        return {**_conflict(found, "delete"), "calendar": result["calendar"], "event_id": event_id}
    if status == 404:
        return {"status": "already_deleted", "written": False, **result,
                "note": "The event was already gone from the server; nothing was deleted."}
    if status not in (200, 202, 204):
        raise _failure(status, "deleting the event", target["id"], "The event was probably not deleted; preview "
                       "again to check.")
    return {"status": "deleted", "written": True, **result,
            "notification_delivery": _delivery(summary["other_people"], None),
            "note": "The calendar server accepted the deletion. " + DELETE_NOTE + "Thunderbird shows the deletion "
                    "after its next sync of this calendar."}
