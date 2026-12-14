"""Create single events on CalDAV calendars that Thunderbird already syncs.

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
from urllib.parse import urlsplit

import keyring

from . import calendars
from . import ics
from . import outgoing

KEYRING_SERVICE = "thunderbird-mcp"
MAX_RESPONSE = 1024 * 1024
MAX_ATTENDEES = 100
MAX_TITLE = 500
MAX_DESCRIPTION = 20_000
_UID = re.compile(r"([0-9]{8}T[0-9]{6}Z)-([0-9a-f]{32})")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# Extended ISO 8601 only: no week dates, basic format or fractional seconds.
_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?(Z|z|[+-][0-9]{2}:[0-9]{2})?")
YEARS = (1900, 9998)
UID_LIFETIME = dt.timedelta(hours=24)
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
             headers: dict | None = None) -> tuple[int, bytes | None]:
    """One request to the event resource; returns (status, body or None when too large)."""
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
            connection.request(method, target["resource"], body=body, headers={
                "Authorization": "Basic " + token, "User-Agent": "thunderbird-mcp", **(headers or {})})
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE + 1)
        except (OSError, http.client.HTTPException) as exc:
            if method == "PUT":
                raise CalDAVError(f"The connection failed during the write ({type(exc).__name__}); the event may or "
                                  "may not exist now. Do not retry blindly: repeat the confirmed call with the same uid, "
                                  "which reports an existing event instead of writing it again.") from None
            raise CalDAVError(f"The calendar server did not answer ({type(exc).__name__})") from None
    finally:
        connection.close()
    return response.status, (data if len(data) <= MAX_RESPONSE else None)


def _failure(status: int, action: str, calendar_id: str) -> CalDAVError:
    if status == 401:
        return CalDAVError(f"The calendar server rejected the stored credentials while {action}; nothing was "
                           f"written. Store the correct password with: {_password_command(calendar_id)}")
    if status == 403:
        return CalDAVError(f"The calendar server forbade {action} (HTTP 403); nothing was written")
    if 300 <= status < 400:
        return CalDAVError(f"The calendar server redirected while {action} (HTTP {status}); redirects are not "
                           "followed. Check the calendar URL in Thunderbird.")
    if status >= 500:
        return CalDAVError(f"The calendar server failed while {action} (HTTP {status}). The event was probably not "
                           "created; repeating the confirmed call with the same uid reports it if it was.")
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
              if event.get("UID") and event.get("UID").value.strip() == uid]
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
        elif people:
            raise ValueError("This calendar has no invitation identity of its own; pass account to choose "
                             "the mail account whose identity organizes the meeting")
    access.require("calendar-write", tool="create_event", account=selected)
    if calendar["account_id"] is not None and account is not None \
            and outgoing._account_id(account, prefs) != selected:
        raise ValueError("That calendar belongs to another account")
    if people:
        # A scheduling server may email attendees, or place the event in same-server attendees'
        # calendars, on the PUT. That is a send in effect, so a send tool must itself be permitted:
        # the profile check alone always passes, since calendar-write exists only in full.
        access.require("send", tool="create_event", account=selected)
        if not access.allowed("send_draft", "send"):
            raise access.PolicyError("Events with attendees can notify them, so they need send_draft to be "
                                     "permitted as well; without it create_event writes only events without "
                                     "attendees")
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
        match = _UID.fullmatch(uid) if isinstance(uid, str) else None
        try:
            issued = dt.datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc) if match else None
        except ValueError:
            match = None
        if match is None:
            raise ValueError("uid must be the value returned by the preview call")
        # An old confirm replayed after the event was deleted would recreate it and may re-invite.
        if not -UID_CLOCK_SKEW <= _now() - issued <= UID_LIFETIME:
            raise ValueError("This uid is more than 24 hours old or from the future; call create_event without "
                             "confirm and uid to preview the event again")
        stamp = match[1]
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
    status, existing = _request(target, secret, timeout, "GET")
    if status == 200:
        outcome = "already_exists"
    elif status == 404:
        status, _ = _request(target, secret, timeout, "PUT", stored.encode(), {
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
            status, existing = _request(target, secret, timeout, "GET")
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
