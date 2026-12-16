"""CalDAV event creation against a fake loopback server; no real profile, keyring or server."""

from __future__ import annotations

import base64
import email
import email.policy
import hashlib
import html
import http.server
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import caldav, cli, ics, outgoing, policy, server
from test_accounts import account_prefs

PASSWORD = "s3cret-Pa55"
COLLECTION = "/dav/user/Calendar/personal/"


def etag_of(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:16] + '"'


class FakeCalDAV(http.server.ThreadingHTTPServer):
    """Stores PUT bodies by path and honours If-Match like RFC 9110; tests override statuses,
    delays and readback text, and before(method) runs ahead of each request."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests, self.resources, self.status, self.delay, self.readback = [], {}, {}, 0, None
        self.location = self.before = self.report_hrefs = self.report_body = None
        self.ignore_if_match = set()  # Methods for which If-Match is ignored, as SOGo does on DELETE.
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # Timeout tests close the connection before the fake answers.

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self, status: int, body: bytes = b"", etag: str | None = None):
        self.send_response(status)
        if self.server.location and 300 <= status < 400:
            self.send_header("Location", self.server.location)
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                     "body": body})
        if self.server.delay:
            time.sleep(self.server.delay)
        if self.server.before:
            self.server.before(self.command)
        status = self.server.status.get(self.command)
        if status is not None:
            return self._answer(status, b"server detail " + PASSWORD.encode())
        stored = self.server.resources.get(self.path)
        match = self.headers.get("If-Match")
        if match is not None and self.command not in self.server.ignore_if_match \
                and (stored is None or match != etag_of(stored)):
            return self._answer(412)
        if self.command == "REPORT":
            if self.server.report_body is not None:
                return self._answer(207, self.server.report_body)
            uid = html.unescape(re.search(rb"<C:text-match[^>]*>([^<]*)<", body)[1].decode())
            hrefs = self.server.report_hrefs if self.server.report_hrefs is not None else [
                path for path, item in self.server.resources.items()
                if path.startswith(self.path) and uid in ics.unescape_text(item.decode())]
            answer = "".join(f"<D:response><D:href>{href}</D:href><D:propstat><D:prop><D:getetag>x</D:getetag>"
                             "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
                             for href in hrefs)
            return self._answer(207, f'<D:multistatus xmlns:D="DAV:">{answer}</D:multistatus>'.encode())
        if self.command == "DELETE":
            return self._answer(204 if self.server.resources.pop(self.path, None) is not None else 404)
        if self.command == "PUT":
            self.server.resources[self.path] = body
            return self._answer(201 if stored is None else 204, etag=etag_of(body))
        if stored is not None:
            return self._answer(200, self.server.readback or stored, etag_of(stored))
        return self._answer(404)

    do_GET = do_PUT = do_DELETE = do_REPORT = _handle


def caldav_prefs(origin: str) -> dict:
    prefs = account_prefs()
    prefs["mail.identity.id1.fullName"] = "Work, Person"
    prefs["calendar.timezone.local"] = "Europe/Berlin"
    for cal_id, values in (
            ("cal-dav", {"type": "caldav", "uri": origin + COLLECTION, "username": "user", "imip.identity.key": "id1"}),
            ("cal-ro", {"type": "caldav", "uri": origin + COLLECTION, "username": "user", "readOnly": True,
                        "imip.identity.key": "id1"}),
            ("cal-off", {"type": "caldav", "uri": origin + COLLECTION, "username": "user", "disabled": True,
                         "imip.identity.key": "id1"}),
            ("cal-local", {"type": "storage", "uri": "moz-storage-calendar://", "imip.identity.key": "id1"}),
            ("cal-ics", {"type": "ics", "uri": origin + "/feed.ics", "username": "user", "imip.identity.key": "id1"}),
            ("cal-nokey", {"type": "caldav", "uri": origin + COLLECTION, "username": "user"}),
            ("cal-plain", {"type": "caldav", "uri": "http://calendar.example.test/dav/", "username": "user",
                           "imip.identity.key": "id1"}),
            ("cal-tls", {"type": "caldav", "uri": "https://calendar.example.test/dav/", "username": "user",
                         "imip.identity.key": "id1"}),
            ("cal-userinfo", {"type": "caldav", "uri": "https://user:pw@calendar.example.test/dav/",
                              "username": "user", "imip.identity.key": "id1"}),
            ("cal-two", {"type": "caldav", "uri": origin + "/dav/other/", "username": "other",
                         "imip.identity.key": "id2"})):
        prefs.update({f"calendar.registry.{cal_id}.{key}": value for key, value in {"name": cal_id, **values}.items()})
    return prefs


def unfold(text: str) -> str:
    return text.replace("\r\n ", "")


EVENT = {"calendar_id": "cal-dav", "title": "Planning", "start": "2026-12-01T10:00", "end": "2026-12-01T11:00",
         "attendees": ["Ann Example <ann@example.test>", "bob@example.test"]}


class FakeServerCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeCalDAV()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        # An empty synthetic profile: the write tools look for Thunderbird's cached item paths there.
        (self.root / "profile").mkdir()
        environment = patch.dict(os.environ, {"TB_OUTBOX_DB": str(self.root / "outbox.sqlite"),
                                              "TB_PROFILE": str(self.root / "profile"),
                                              "TB_ACCOUNT_ACCOUNT1_NETWORK_TIMEOUT": "2"}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.prefs = caldav_prefs(self.server.origin)
        prefs = patch.object(outgoing, "_prefs", side_effect=lambda: self.prefs)
        prefs.start()
        self.addCleanup(prefs.stop)
        self.secrets = {}
        for name, fake in (("get_password", lambda service, user: self.secrets.get((service, user))),
                           ("set_password", lambda service, user, value: self.secrets.__setitem__((service, user), value))):
            started = patch.object(caldav.keyring, name, side_effect=fake)
            started.start()
            self.addCleanup(started.stop)
        smtp = patch.object(outgoing, "smtp_session", side_effect=AssertionError("no mail may be sent"))
        smtp.start()
        self.addCleanup(smtp.stop)
        caldav.store_password("cal-dav", PASSWORD)


class CalDAVTests(FakeServerCase):
    def confirm(self, preview, **changes):
        return server.create_event(**{**EVENT, **changes, "uid": preview["uid"], "confirm": True})

    def assertClean(self, text):
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(base64.b64encode(f"user:{PASSWORD}".encode()).decode(), text)

    def test_preview_makes_no_request_and_shows_exact_text(self):
        preview = server.create_event(**EVENT)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(preview["status"], "preview")
        self.assertFalse(preview["written"])
        self.assertTrue(preview["credential_available"])
        self.assertEqual(preview["calendar"], {"id": "cal-dav", "name": "cal-dav", "host": "127.0.0.1",
                                               "account_id": "account1"})
        self.assertEqual(preview["organizer"], {"email": "work@example.test", "name": "Work, Person"})
        self.assertEqual([person["email"] for person in preview["attendees"]], ["ann@example.test", "bob@example.test"])
        text = unfold(preview["icalendar"])
        self.assertIn("DTSTART:20261201T090000Z\r\n", text)
        self.assertIn("DTEND:20261201T100000Z\r\n", text)
        self.assertIn('ORGANIZER;CN="Work, Person":mailto:work@example.test\r\n', text)
        self.assertIn("ATTENDEE;CN=Ann Example;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:"
                      "mailto:ann@example.test\r\n", text)
        self.assertTrue(all(len(line.encode()) <= 75 for line in preview["icalendar"].split("\r\n")))
        self.assertNotIn("METHOD", text)
        self.assertNotIn("SCHEDULE-AGENT", text)
        self.assertIn(f"UID:{preview['uid']}\r\n", text)
        self.assertIn(f"DTSTAMP:{preview['uid'][:16]}\r\n", text)
        self.assertEqual(preview["start"], "2026-12-01T10:00:00+01:00")
        self.assertIn("next sync", preview["note"])
        self.assertClean(json.dumps(preview))

    def test_confirm_puts_exact_preview_bytes_with_auth_and_create_only_header(self):
        preview = server.create_event(**EVENT)
        result = self.confirm(preview)
        self.assertEqual(result["status"], "created")
        self.assertTrue(result["written"])
        self.assertEqual([request["method"] for request in self.server.requests], ["GET", "PUT", "GET"])
        put = self.server.requests[1]
        self.assertEqual(put["path"], f"{COLLECTION}{preview['uid']}.ics")
        self.assertEqual(put["body"], preview["icalendar"].encode())
        self.assertEqual(put["headers"]["If-None-Match"], "*")
        self.assertEqual(put["headers"]["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(put["headers"]["Authorization"], "Basic " + base64.b64encode(f"user:{PASSWORD}".encode()).decode())
        self.assertEqual(result["server_scheduling"], [{"email": "ann@example.test", "schedule_status": None, "meaning": None},
                                                       {"email": "bob@example.test", "schedule_status": None, "meaning": None}])
        self.assertTrue(result["invitation_delivery"].startswith("Unknown"))
        self.assertNotIn("invitation_draft", result)
        self.assertIn("next sync", result["note"])
        self.assertClean(json.dumps(result))

    def test_server_reported_schedule_status_is_relayed(self):
        preview = server.create_event(**EVENT)
        self.server.readback = unfold(preview["icalendar"]).replace(
            "RSVP=TRUE:mailto:ann", "RSVP=TRUE;SCHEDULE-STATUS=1.2:mailto:ann").replace(
            "RSVP=TRUE:mailto:bob", 'RSVP=TRUE;SCHEDULE-STATUS="3.7;Invalid user":mailto:bob').encode()
        result = self.confirm(preview)
        self.assertEqual([(item["schedule_status"], item["meaning"]) for item in result["server_scheduling"]],
                         [("1.2", "delivered"), ("3.7", "failed")])
        self.assertIn("reported", result["invitation_delivery"])

    def test_retried_confirm_reports_existing_event_without_writing(self):
        preview = server.create_event(**EVENT)
        self.confirm(preview)
        self.server.requests.clear()
        again = self.confirm(preview)
        self.assertEqual(again["status"], "already_exists")
        self.assertFalse(again["written"])
        self.assertEqual([request["method"] for request in self.server.requests], ["GET"])

    def test_precondition_failure_means_already_exists(self):
        preview = server.create_event(**EVENT)
        self.server.status["PUT"] = 412
        result = self.confirm(preview)
        self.assertEqual(result["status"], "already_exists")
        self.assertFalse(result["written"])

    def test_http_failures_are_clean_errors(self):
        preview = server.create_event(**EVENT)
        for method, status, expected in (("GET", 401, "tbmail password-set --protocol caldav --calendar cal-dav"),
                                         ("PUT", 401, "rejected the stored credentials"), ("PUT", 403, "HTTP 403"),
                                         ("PUT", 500, "HTTP 500"), ("PUT", 503, "probably not created"),
                                         ("PUT", 409, "refused")):
            with self.subTest(method=method, status=status):
                self.server.status = {method: status}
                with self.assertRaises(caldav.CalDAVError) as raised:
                    self.confirm(preview)
                self.assertIn(expected, str(raised.exception))
                self.assertClean(str(raised.exception))
                self.assertNotIn("server detail", str(raised.exception))

    def test_timeout_during_write_is_reported_as_ambiguous(self):
        os.environ["TB_ACCOUNT_ACCOUNT1_NETWORK_TIMEOUT"] = "0.3"
        preview = server.create_event(**EVENT)
        self.server.delay = 1
        with self.assertRaises(caldav.CalDAVError) as raised:
            self.confirm(preview)
        self.assertIn("did not answer", str(raised.exception))
        self.server.delay = 0
        original = caldav._request

        def slow_put(target, password, timeout, method, *args, **kwargs):
            self.server.delay = 1 if method == "PUT" else 0
            return original(target, password, timeout, method, *args, **kwargs)
        with patch.object(caldav, "_request", side_effect=slow_put), self.assertRaises(caldav.CalDAVError) as raised:
            self.confirm(preview)
        self.assertIn("may or may not exist", str(raised.exception))
        self.assertClean(str(raised.exception))

    def test_redirect_to_another_origin_is_not_followed(self):
        other = FakeCalDAV()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.server.location = other.origin + COLLECTION
        self.server.status["GET"] = 302
        preview = server.create_event(**EVENT)
        with self.assertRaisesRegex(caldav.CalDAVError, "redirects are not followed"):
            self.confirm(preview)
        self.server.status = {"PUT": 307}
        with self.assertRaisesRegex(caldav.CalDAVError, "redirects are not followed"):
            self.confirm(preview)
        self.assertEqual(other.requests, [])

    def test_plain_http_off_loopback_and_userinfo_urls_are_refused(self):
        for calendar in ("cal-plain", "cal-userinfo"):
            with self.subTest(calendar=calendar), patch("http.client.HTTPConnection") as plain, \
                    patch("http.client.HTTPSConnection") as tls:
                with self.assertRaises(ValueError):
                    server.create_event(**{**EVENT, "calendar_id": calendar})
                plain.assert_not_called()
                tls.assert_not_called()

    def test_https_verifies_certificates(self):
        self.secrets.update({(caldav.KEYRING_SERVICE, caldav._credential_key(
            caldav._endpoint(caldav._entry("cal-tls", self.prefs), self.prefs))): PASSWORD})
        preview = server.create_event(**{**EVENT, "calendar_id": "cal-tls"})
        with patch("http.client.HTTPSConnection") as tls:
            tls.return_value.connect.side_effect = OSError("refused")
            with self.assertRaisesRegex(caldav.CalDAVError, "nothing was sent"):
                server.create_event(**{**EVENT, "calendar_id": "cal-tls", "uid": preview["uid"], "confirm": True})
        args, kwargs = tls.call_args
        self.assertEqual(args, ("calendar.example.test", 443))
        self.assertTrue(kwargs["context"].check_hostname)
        self.assertEqual(kwargs["context"].verify_mode, caldav.ssl.CERT_REQUIRED)

    def test_unwritable_calendars_are_refused(self):
        for calendar, message in (("cal-ro", "read-only or disabled"), ("cal-off", "read-only or disabled"),
                                  ("cal-local", "type 'storage'"), ("cal-ics", "type 'ics'"),
                                  ("missing", "Unknown calendar")):
            with self.subTest(calendar=calendar), self.assertRaisesRegex((ValueError, LookupError), message):
                server.create_event(**{**EVENT, "calendar_id": calendar})
        self.assertEqual(self.server.requests, [])

    def test_arguments_cannot_choose_the_target(self):
        self.assertFalse({"url", "uri", "host", "server", "username", "password"}
                         & set(server.create_event.__wrapped__.__code__.co_varnames))
        for changes in ({"calendar_id": self.server.origin + COLLECTION}, {"calendar_id": "../cal-dav"},
                        {"uid": "../../other"}, {"uid": "20261201T000000Z-" + "0" * 31 + "/"}):
            with self.subTest(changes=changes), self.assertRaises((ValueError, LookupError)):
                server.create_event(**{**EVENT, **changes, "confirm": "uid" in changes})
        preview = server.create_event(**{**EVENT, "title": "/../../evil.ics?x=1#y", "location": "http://evil.test/"})
        self.confirm(preview, title="/../../evil.ics?x=1#y", location="http://evil.test/")
        self.assertEqual({request["path"] for request in self.server.requests}, {f"{COLLECTION}{preview['uid']}.ics"})

    def test_missing_credential_names_exact_command(self):
        self.secrets.clear()
        preview = server.create_event(**EVENT)
        self.assertFalse(preview["credential_available"])
        command = "tbmail password-set --protocol caldav --calendar cal-dav"
        self.assertIn(command, preview["credential_error"])
        with self.assertRaisesRegex(RuntimeError, command):
            self.confirm(preview)
        self.assertEqual(self.server.requests, [])

    def test_account_environment_password_is_not_sent_to_other_hosts(self):
        other = FakeCalDAV()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        self.prefs.update({f"calendar.registry.cal-third.{key}": value for key, value in {
            "name": "third", "type": "caldav", "uri": other.origin + "/shared/", "username": "user",
            "imip.identity.key": "id1"}.items()})
        os.environ["TB_ACCOUNT_ACCOUNT1_CALDAV_PASSWORD"] = "env-secret"
        preview = server.create_event(**{**EVENT, "calendar_id": "cal-third"})
        self.assertFalse(preview["credential_available"])
        with self.assertRaisesRegex(RuntimeError, "--calendar cal-third"):
            server.create_event(**{**EVENT, "calendar_id": "cal-third"}, uid=preview["uid"], confirm=True)
        self.assertEqual(other.requests, [])

    def test_password_is_bound_to_registry_origin(self):
        preview = server.create_event(**EVENT)
        self.prefs["calendar.registry.cal-dav.uri"] = "http://127.0.0.2:1" + COLLECTION
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.confirm(preview)
        moved = server.create_event(**EVENT)
        self.assertFalse(moved["credential_available"])
        with self.assertRaisesRegex(RuntimeError, "No CalDAV password"):
            self.confirm(moved)

    def test_policy_profiles_tools_and_accounts(self):
        for environment, message in (({"TB_MCP_PROFILE": "read-only"}, "does not permit calendar-write"),
                                     ({"TB_MCP_PROFILE": "draft-only"}, "does not permit calendar-write"),
                                     ({"TB_MCP_TOOLS": "list_events"}, "TB_MCP_TOOLS"),
                                     ({"TB_MCP_ACCOUNTS": "account2"}, "permitted, resolved account")):
            with self.subTest(environment=environment), patch.dict(os.environ, environment), \
                    self.assertRaisesRegex(policy.PolicyError, message):
                server.create_event(**EVENT)
        self.assertIn("calendar-write", policy.PROFILES["full"])
        self.assertEqual(policy.TOOL_CAPABILITIES["create_event"], "calendar-write")
        with patch.dict(os.environ, {"TB_MCP_ACCOUNTS": "account1", "TB_MCP_TOOLS": "create_event,send_draft"}):
            self.assertEqual(server.create_event(**EVENT)["status"], "preview")
        # Attendees may be notified by the server, so they also need the send capability.
        with patch.dict(policy.PROFILES, {"calendar-only": frozenset({"read", "calendar-write"})}), \
                patch.dict(os.environ, {"TB_MCP_PROFILE": "calendar-only"}):
            with self.assertRaisesRegex(policy.PolicyError, "does not permit send"):
                server.create_event(**EVENT)
            self.assertEqual(server.create_event(**{**EVENT, "attendees": None})["status"], "preview")
        with self.assertRaisesRegex(ValueError, "another account|does not belong"):
            server.create_event(**EVENT, account="account2")
        self.assertEqual(self.server.requests, [])

    def test_attendee_and_organizer_validation(self):
        for attendees, message in ((["not an address"], "Attendee"), (["a@example.test, b@example.test"], "Attendee"),
                                   (["work@example.test"], "organizer"), ("ann@example.test", "list")):
            with self.subTest(attendees=attendees), self.assertRaisesRegex(ValueError, message):
                server.create_event(**{**EVENT, "attendees": attendees})
        with self.assertRaisesRegex(ValueError, "at least one attendee"):
            server.create_event(**{**EVENT, "attendees": None, "invite_by_mail": True})
        solo = server.create_event(**{**EVENT, "attendees": None})
        self.assertNotIn("ORGANIZER", solo["icalendar"])

    def test_hostile_text_is_escaped(self):
        for title in ("Line\r\nATTENDEE:mailto:evil@example.test", "Tab\there"):
            with self.subTest(title=title), self.assertRaisesRegex(ValueError, "single line"):
                server.create_event(**{**EVENT, "title": title})
        preview = server.create_event(**{**EVENT, "title": "Plan; drop, \\ all", "location": 'Room "A"; B, C',
                                         "description": "one\r\nEND:VEVENT\r\nBEGIN:VEVENT\nUID:x",
                                         "attendees": ['"Eve: \\"Boss\\"; x" <eve@example.test>']})
        text = unfold(preview["icalendar"])
        self.assertIn("SUMMARY:Plan\\; drop\\, \\\\ all\r\n", text)
        self.assertIn('LOCATION:Room "A"\\; B\\, C\r\n', text)
        self.assertIn("DESCRIPTION:one\\nEND:VEVENT\\nBEGIN:VEVENT\\nUID:x\r\n", text)
        self.assertIn("ATTENDEE;CN=\"Eve: ^'Boss^'; x\";", text)
        self.assertEqual(text.count("\r\nBEGIN:VEVENT\r\n"), 1)
        from thunderbird_mcp import ics
        event = ics.parse(text)[0].children("VEVENT")[0]
        self.assertEqual(ics.unescape_text(event.get("SUMMARY").value), "Plan; drop, \\ all")
        self.assertEqual(event.get("ATTENDEE").params["CN"], 'Eve: "Boss"; x')

    def test_all_day_and_timezones(self):
        cases = (({"start": "2026-12-01", "end": "2026-12-03"}, ("DTSTART;VALUE=DATE:20261201", "DTEND;VALUE=DATE:20261204")),
                 ({"start": "2026-12-01", "end": "2026-12-01"}, ("DTSTART;VALUE=DATE:20261201", "DTEND;VALUE=DATE:20261202")),
                 ({"start": "2026-07-01T10:00", "end": "2026-07-01T11:30"}, ("DTSTART:20260701T080000Z", "DTEND:20260701T093000Z")),
                 ({"start": "2026-07-01T10:00", "end": "2026-07-01T11:00", "timezone": "America/New_York"},
                  ("DTSTART:20260701T140000Z", "DTEND:20260701T150000Z")),
                 ({"start": "2026-07-01T10:00+05:30", "end": "2026-07-01T11:00Z"}, ("DTSTART:20260701T043000Z", "DTEND:20260701T110000Z")))
        for changes, expected in cases:
            with self.subTest(changes=changes):
                text = unfold(server.create_event(**{**EVENT, **changes})["icalendar"])
                for line in expected:
                    self.assertIn(line + "\r\n", text)
        for changes, message in (({"start": "2026-03-29T02:30", "end": "2026-03-29T04:00"}, "does not exist"),
                                 ({"start": "2026-10-25T02:30", "end": "2026-10-25T04:00"}, "ambiguous"),
                                 ({"start": "2026-12-02", "end": "2026-12-01"}, "before start"),
                                 ({"start": "2026-12-01T10:00", "end": "2026-12-01T10:00"}, "after start"),
                                 ({"start": "2026-12-01", "end": "2026-12-01T10:00"}, "both"),
                                 ({"timezone": "Mars/Base"}, "IANA")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                server.create_event(**{**EVENT, **changes})
        del self.prefs["calendar.timezone.local"]
        self.assertEqual(server.create_event(**EVENT)["timezone"], "system local time")

    def test_malformed_times_are_refused_cleanly(self):
        for start, end in (("2026-12-01T10:00", "2026-12-01T10:00:00.5"), ("2026-12-01T10:00:00.123456", "2026-12-01T11:00"),
                           ("2026-W49-2", "2026-W49-3"), ("20261201T100000", "20261201T110000"),
                           ("２０２６-12-01", "2026-12-02"), ("2026-12-01T１0:00", "2026-12-01T11:00"),
                           ("9999-12-31", "9999-12-31"), ("0001-01-01T00:00Z", "0001-01-01T01:00Z"),
                           ("2026-02-30", "2026-03-01")):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                server.create_event(**{**EVENT, "start": start, "end": end})
        self.assertEqual(self.server.requests, [])

    def test_invite_by_mail_prepares_request_draft_and_never_sends(self):
        request = {**EVENT, "invite_by_mail": True, "location": "Room 1"}
        preview = server.create_event(**request)
        self.assertIn('ORGANIZER;CN="Work, Person";SCHEDULE-AGENT=CLIENT:mailto:work@example.test', unfold(preview["icalendar"]))
        self.assertEqual(unfold(preview["icalendar"]).count("SCHEDULE-AGENT=CLIENT"), 3)
        self.assertNotIn("invitation_draft", preview)
        self.assertFalse(os.path.exists(os.environ["TB_OUTBOX_DB"]))
        result = server.create_event(**request, uid=preview["uid"], confirm=True)
        self.assertEqual(result["status"], "created")
        self.assertEqual(self.server.requests[1]["body"], preview["icalendar"].encode())
        self.assertIn("SCHEDULE-AGENT=CLIENT", result["invitation_delivery"])
        draft = result["invitation_draft"]
        self.assertEqual(draft["status"], "prepared")
        self.assertEqual(draft["subject"], "Invitation: Planning")
        self.assertEqual(draft["to"], ["Ann Example <ann@example.test>", "bob@example.test"])
        self.assertIn("nothing has been sent", result["note"])
        conn = sqlite3.connect(os.environ["TB_OUTBOX_DB"])
        raw = conn.execute("SELECT message FROM drafts WHERE id=?", (draft["draft_id"],)).fetchone()[0]
        conn.close()
        message = email.message_from_bytes(raw, policy=email.policy.default)
        self.assertEqual(message["From"], '"Work, Person" <work@example.test>')
        parts = {part.get_content_type(): part for part in message.walk()}
        self.assertEqual(parts["text/calendar"].get_param("method"), "REQUEST")
        self.assertIn("When: 2026-12-01 10:00 to 11:00 (Europe/Berlin)", parts["text/plain"].get_content())
        mailed = parts["text/calendar"].get_content()
        self.assertIn("METHOD:REQUEST\r\n", mailed)
        self.assertNotIn("SCHEDULE-AGENT", mailed)
        self.assertEqual(unfold(mailed).replace("METHOD:REQUEST\r\n", ""),
                         unfold(preview["icalendar"]).replace(";SCHEDULE-AGENT=CLIENT", ""))
        self.assertEqual(parts["application/ics"].get_filename(), "invite.ics")
        again = server.create_event(**request, uid=preview["uid"], confirm=True)
        self.assertEqual(again["status"], "already_exists")
        self.assertEqual(again["invitation_draft"]["draft_id"], draft["draft_id"])

    def test_confirm_is_bound_to_the_previewed_arguments(self):
        self.assertTrue(server.create_event(**EVENT)["warning"].startswith("This event has attendees"))
        forged = "20261201T000000Z-" + "ab" * 16
        for changes in ({"uid": forged}, {"title": "Totally different"}, {"attendees": ["mallory@example.test"]},
                        {"start": "2026-12-01T10:30"}, {"timezone": "UTC"}, {"invite_by_mail": True},
                        {"description": "x"}, {"calendar_id": "cal-two"}):
            preview = server.create_event(**EVENT)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "preview|does not match"):
                server.create_event(**{**EVENT, "uid": preview["uid"], **changes, "confirm": True})
        for uid in ("２０２６１２０１T１２００００Z-" + "ab" * 16, "99999999T999999Z-" + "ab" * 16,
                    "20261201T000000Z-" + "AB" * 16, None):
            with self.subTest(uid=uid), self.assertRaisesRegex(ValueError, "uid"):
                server.create_event(**EVENT, uid=uid, confirm=True)
        preview = server.create_event(**EVENT)
        self.assertEqual(server.create_event(**EVENT, uid=preview["uid"])["icalendar"], preview["icalendar"])
        self.prefs["mail.identity.id1.fullName"] = "Renamed"
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.confirm(preview)
        self.assertEqual(self.server.requests, [])

    def test_concurrent_identical_confirms_write_identical_bytes(self):
        preview = server.create_event(**EVENT)
        self.server.delay = 0.3
        barrier, results = threading.Barrier(2), []

        def confirm():
            barrier.wait()
            results.append(self.confirm(preview)["status"])
        threads = [threading.Thread(target=confirm) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ["created", "replaced"])
        puts = [request["body"] for request in self.server.requests if request["method"] == "PUT"]
        self.assertEqual(puts, [preview["icalendar"].encode()] * 2)

    def test_put_answered_200_or_204_is_reported_as_replaced(self):
        preview = server.create_event(**EVENT)
        for status in (200, 204):
            with self.subTest(status=status):
                self.server.status = {"PUT": status}
                result = self.confirm(preview)
                self.assertEqual((result["status"], result["written"]), ("replaced", True))
                self.assertIn("replaced an existing resource", result["note"])

    def test_attendees_need_a_permitted_send_tool(self):
        for name, scope in (("environment", patch.dict(os.environ, {"TB_MCP_TOOLS": "create_event"})),
                            ("request", policy.context(policy.Policy(tools=frozenset({"create_event"}))))):
            with self.subTest(scope=name), scope:
                preview = None
                for extra in ({}, {"invite_by_mail": True}):
                    with self.assertRaisesRegex(policy.PolicyError, "send_draft"):
                        server.create_event(**EVENT, **extra)
                with self.assertRaisesRegex(policy.PolicyError, "send_draft"):
                    server.create_event(**EVENT, uid="20261201T000000Z-" + "ab" * 16, confirm=True)
                self.assertEqual(self.server.requests, [])
                solo = {**EVENT, "attendees": None}
                preview = server.create_event(**solo)
                self.assertEqual(server.create_event(**solo, uid=preview["uid"], confirm=True)["status"], "created")
                self.server.resources.clear()
                self.server.requests.clear()
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "create_event,send_draft"}):
            preview = server.create_event(**EVENT)
            self.assertEqual(self.confirm(preview)["status"], "created")

    def test_address_case_is_part_of_the_binding(self):
        preview = server.create_event(**EVENT)
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.confirm(preview, attendees=["Ann Example <ANN@EXAMPLE.TEST>", "bob@example.test"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.confirm(preview, attendees=["bob@example.test", "Ann Example <ann@example.test>"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.confirm(preview, attendees=["Ann <ann@example.test>", "bob@example.test"])
        self.assertEqual(self.server.requests, [])
        self.confirm(preview, title="  Planning ")
        self.assertEqual(self.server.requests[1]["body"], preview["icalendar"].encode())

    def test_uid_expires_after_a_day_and_rejects_future_stamps(self):
        preview = server.create_event(**EVENT)
        issued = caldav.dt.datetime.strptime(preview["uid"][:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=caldav.dt.timezone.utc)
        for offset, accepted in ((caldav.dt.timedelta(hours=25), False), (-caldav.dt.timedelta(minutes=10), False),
                                 (caldav.dt.timedelta(hours=23), True)):
            with self.subTest(offset=offset), patch.object(caldav, "_now", return_value=issued + offset):
                if accepted:
                    self.assertEqual(self.confirm(preview)["status"], "created")
                else:
                    with self.assertRaisesRegex(ValueError, "24 hours old or from the future"):
                        self.confirm(preview)
                    self.assertEqual(self.server.requests, [])

    def test_overlong_timezone_is_refused_cleanly(self):
        with self.assertRaisesRegex(ValueError, "IANA"):
            server.create_event(**{**EVENT, "timezone": "a/" * 300 + "x"})

    def test_quoted_local_part_attendee_is_refused(self):
        for attendee in ('"local part"@example.test', 'Name <"a;b"@example.test>'):
            with self.subTest(attendee=attendee), self.assertRaisesRegex(ValueError, "quoted local part"):
                server.create_event(**{**EVENT, "attendees": [attendee]})

    def test_unmapped_calendar_without_attendees_needs_no_identity(self):
        caldav.store_password("cal-nokey", PASSWORD)
        request = {**EVENT, "calendar_id": "cal-nokey", "attendees": None}
        preview = server.create_event(**request)
        self.assertIsNone(preview["organizer"])
        self.assertIsNone(preview["calendar"]["account_id"])
        self.assertNotIn("ORGANIZER", preview["icalendar"])
        self.assertNotIn("warning", preview)
        result = server.create_event(**request, uid=preview["uid"], confirm=True)
        self.assertEqual(result["status"], "created")
        self.assertEqual(self.server.requests[1]["body"], preview["icalendar"].encode())

    def test_unmapped_calendar_with_attendees_needs_explicit_account(self):
        caldav.store_password("cal-nokey", PASSWORD)
        request = {**EVENT, "calendar_id": "cal-nokey"}
        with self.assertRaisesRegex(ValueError, "pass account"):
            server.create_event(**request)
        for account, organizer in (("account2", "personal@example.test"), ("work@example.test", "work@example.test")):
            with self.subTest(account=account):
                preview = server.create_event(**request, account=account)
                self.assertEqual(preview["organizer"]["email"], organizer)
                self.assertIn(f"ORGANIZER:mailto:{organizer}" if account == "account2" else organizer,
                              unfold(preview["icalendar"]))
        preview = server.create_event(**request, account="account2", invite_by_mail=True)
        result = server.create_event(**request, account="account2", invite_by_mail=True, uid=preview["uid"], confirm=True)
        self.assertEqual(result["calendar"]["account_id"], "account2")
        conn = sqlite3.connect(os.environ["TB_OUTBOX_DB"])
        raw = conn.execute("SELECT message FROM drafts WHERE id=?", (result["invitation_draft"]["draft_id"],)).fetchone()[0]
        conn.close()
        self.assertEqual(email.message_from_bytes(raw, policy=email.policy.default)["From"], "personal@example.test")
        with self.assertRaisesRegex(ValueError, "does not match"):
            server.create_event(**request, account="account1", invite_by_mail=True, uid=preview["uid"], confirm=True)

    def test_unmapped_calendar_is_refused_under_an_account_allowlist(self):
        caldav.store_password("cal-nokey", PASSWORD)
        for environment, extra in (({"TB_MCP_ACCOUNTS": "account1"}, {"attendees": None}),
                                   ({"TB_MCP_ACCOUNTS": "account1"}, {"account": "account1"}),
                                   ({"TB_MCP_ACCOUNTS": "account1,account2"}, {"account": "account1"})):
            with self.subTest(environment=environment, extra=extra), patch.dict(os.environ, environment), \
                    self.assertRaises(policy.PolicyError):
                server.create_event(**{**EVENT, "calendar_id": "cal-nokey", **extra})
        self.assertEqual(self.server.requests, [])

    def test_invite_by_mail_requires_draft_capability_before_any_effect(self):
        with patch.object(policy, "require", wraps=policy.require) as require:
            server.create_event(**{**EVENT, "invite_by_mail": True})
        self.assertIn("draft", [call.args[0] for call in require.call_args_list])

    def test_cli_stores_caldav_password(self):
        self.secrets.clear()
        with patch.object(sys, "stdin", io.StringIO("typed-secret\n")):
            result = cli.dispatch(cli.parser().parse_args(["password-set", "--protocol", "caldav", "--calendar", "cal-dav", "--stdin"]))
        self.assertEqual(result, {"stored": True, "protocol": "caldav", "calendar_id": "cal-dav", "host": "127.0.0.1",
                                  "credential_available": True})
        self.assertEqual(list(self.secrets.values()), ["typed-secret"])
        self.assertTrue(next(iter(self.secrets))[1].startswith("caldav:"))
        with patch.object(sys, "stdin", io.StringIO("unmapped-secret\n")):
            self.assertTrue(cli.dispatch(cli.parser().parse_args(
                ["password-set", "--protocol", "caldav", "--calendar", "cal-nokey", "--stdin"]))["stored"])
        for argv in (["password-set", "--protocol", "caldav"], ["password-set", "--calendar", "cal-dav"],
                     ["password-set", "--protocol", "caldav", "--calendar", "cal-ro"]):
            with self.subTest(argv=argv), patch.object(sys, "stdin", io.StringIO("x\n")), self.assertRaises(ValueError):
                cli.dispatch(cli.parser().parse_args([*argv, "--stdin"]))


UID1 = "ev-1@example.test"
EVENT_PATH = COLLECTION + "server-name.ics"
BERLIN_ZONE = ("BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nX-LIC-LOCATION:Europe/Berlin\r\n"
               "BEGIN:DAYLIGHT\r\nTZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nTZNAME:CEST\r\n"
               "DTSTART:19700329T020000\r\nRRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\nEND:DAYLIGHT\r\n"
               "BEGIN:STANDARD\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nTZNAME:CET\r\n"
               "DTSTART:19701025T030000\r\nRRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\nEND:STANDARD\r\n"
               "END:VTIMEZONE\r\n")
ALARM = "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nDESCRIPTION:Reminder\r\nEND:VALARM\r\n"
STORED = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Example//Server//EN\r\n" + BERLIN_ZONE +
          "BEGIN:VEVENT\r\nUID:" + UID1 + "\r\nDTSTAMP:20261101T080000Z\r\nSEQUENCE:2\r\n"
          "DTSTART;TZID=Europe/Berlin:20261201T100000\r\nDTEND;TZID=Europe/Berlin:20261201T110000\r\n"
          "SUMMARY:Planning\r\nLOCATION:Room 1\r\nX-VENDOR-FLAG;X-PARAM=keep:some value\r\n" + ALARM +
          "END:VEVENT\r\nEND:VCALENDAR\r\n")
PEOPLE = STORED.replace("SUMMARY:Planning\r\n", "SUMMARY:Planning\r\nORGANIZER:mailto:work@example.test\r\n"
                        "ATTENDEE;PARTSTAT=ACCEPTED:mailto:work@example.test\r\n"
                        "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:ann@example.test\r\n")
SERIES = STORED.replace("SUMMARY:Planning\r\n", "RRULE:FREQ=WEEKLY;COUNT=4\r\nSUMMARY:Planning\r\n").replace(
    "END:VCALENDAR", "BEGIN:VEVENT\r\nUID:" + UID1 + "\r\nRECURRENCE-ID;TZID=Europe/Berlin:20261208T100000\r\n"
    "DTSTAMP:20261101T080000Z\r\nDTSTART;TZID=Europe/Berlin:20261208T120000\r\n"
    "DTEND;TZID=Europe/Berlin:20261208T130000\r\nSUMMARY:Moved\r\nEND:VEVENT\r\nEND:VCALENDAR")


class EventCase(FakeServerCase):
    """update_event and delete_event against the loopback fake; nothing reaches a real server."""

    def setUp(self):
        super().setUp()
        self.server.resources[EVENT_PATH] = STORED.encode()

    def update(self, **arguments):
        return server.update_event(**{"calendar_id": "cal-dav", "event_id": UID1, **arguments})

    def delete(self, **arguments):
        return server.delete_event(**{"calendar_id": "cal-dav", "event_id": UID1, **arguments})

    def methods(self):
        return [request["method"] for request in self.server.requests]

    def writes(self):
        return [request for request in self.server.requests if request["method"] in ("PUT", "DELETE")]

    def cache_metadata(self, value):
        from test_calendars import write_store
        (self.root / "profile" / "calendar-data").mkdir(exist_ok=True)
        write_store(self.root / "profile" / "calendar-data" / "cache.sqlite", metadata=[("cal-dav", UID1, value)])

    def assertClean(self, text):
        self.assertNotIn(PASSWORD, text)


class EventChangeTests(EventCase):

    def test_previews_read_but_never_write(self):
        preview = self.update(title="Review")
        self.assertEqual((preview["status"], preview["written"]), ("preview", False))
        self.assertRegex(preview["digest"], r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}$")
        self.assertEqual(preview["current"]["title"], "Planning")
        self.assertEqual(preview["href"], EVENT_PATH)
        removal = self.delete()
        self.assertEqual((removal["status"], removal["event"]["title"]), ("preview", "Planning"))
        self.assertEqual(self.methods(), ["REPORT", "GET", "REPORT", "GET"])
        self.assertEqual(self.server.resources, {EVENT_PATH: STORED.encode()})
        self.assertClean(json.dumps([preview, removal]))

    def test_edit_changes_only_the_requested_properties(self):
        arguments = {"title": "Review; v2", "start": "2026-12-02T09:00", "end": "2026-12-02T10:30", "location": ""}
        preview = self.update(**arguments)
        self.server.requests.clear()
        result = self.update(**arguments, digest=preview["digest"], confirm=True)
        self.assertEqual((result["status"], result["written"]), ("updated", True))
        [put] = self.writes()
        self.assertEqual((put["method"], put["path"]), ("PUT", EVENT_PATH))
        self.assertEqual(put["headers"]["If-Match"], etag_of(STORED.encode()))
        self.assertEqual(put["body"], preview["icalendar"].encode())
        self.assertTrue(all(len(line.encode()) <= 75 for line in preview["icalendar"].split("\r\n")))
        text, stamp = unfold(put["body"].decode()), preview["digest"][:16]
        for kept in ("PRODID:-//Example//Server//EN\r\n", BERLIN_ZONE, ALARM, f"UID:{UID1}\r\n",
                     "X-VENDOR-FLAG;X-PARAM=keep:some value\r\n"):
            self.assertIn(kept, text)
        for changed in ("SUMMARY:Review\\; v2\r\n", "DTSTART:20261202T080000Z\r\n", "DTEND:20261202T093000Z\r\n",
                        "SEQUENCE:3\r\n", f"DTSTAMP:{stamp}\r\n", f"LAST-MODIFIED:{stamp}\r\n"):
            self.assertIn(changed, text)
        for gone in ("\r\nLOCATION", "SEQUENCE:2", "20261101T080000Z", "TZID=Europe/Berlin:2026"):
            self.assertNotIn(gone, text)
        self.assertEqual(self.server.resources[EVENT_PATH], put["body"])
        self.assertTrue(result["notification_delivery"].startswith("No other people"))

    def test_digest_must_match_the_previewed_arguments(self):
        preview = self.update(title="Review")
        forged = preview["digest"][:17] + "0" * 32
        for arguments in ({"title": "Other"}, {"title": "Review", "location": "Room 2"},
                          {"title": "Review", "digest": forged}, {"title": "Review", "digest": None}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, "digest"):
                self.update(**{"digest": preview["digest"], **arguments, "confirm": True})
        with self.assertRaisesRegex(ValueError, "digest"):
            self.delete(digest=preview["digest"], confirm=True)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.server.resources[EVENT_PATH], STORED.encode())

    def test_change_on_the_server_after_the_preview_is_refused(self):
        preview = self.update(title="Review")
        changed = STORED.replace("Room 1", "Room 9").encode()
        self.server.resources[EVENT_PATH] = changed
        with self.assertRaisesRegex(ValueError, "changed on the server"):
            self.update(title="Review", digest=preview["digest"], confirm=True)
        self.assertEqual((self.writes(), self.server.resources[EVENT_PATH]), ([], changed))

    def test_concurrent_change_is_a_412_conflict_and_nothing_is_overwritten(self):
        concurrent = STORED.replace("Room 1", "Room 9").encode()

        def race(method):
            if method in ("PUT", "DELETE"):
                self.server.resources[EVENT_PATH] = concurrent
        for call in (lambda **extra: self.update(title="Review", **extra), self.delete):
            with self.subTest(call=call):
                self.server.resources[EVENT_PATH], self.server.before = STORED.encode(), None
                preview = call()
                self.server.before = race
                result = call(digest=preview["digest"], confirm=True)
                self.assertEqual((result["status"], result["written"]), ("conflict", False))
                self.assertIn("nothing was overwritten", result["note"])
                self.assertEqual(self.server.resources[EVENT_PATH], concurrent)
                self.assertEqual(self.writes()[-1]["headers"]["If-Match"], etag_of(STORED.encode()))

    def test_event_missing_on_the_server_is_reported(self):
        self.server.resources.clear()
        for call in (lambda: self.update(title="Review"), self.delete):
            with self.subTest(call=call), self.assertRaisesRegex(LookupError, "not found on the calendar server"):
                call()
        self.assertEqual(self.methods(), ["REPORT", "REPORT"])
        # Search results outside the collection or on another origin are never requested.
        self.server.resources[EVENT_PATH] = STORED.encode()
        self.server.report_hrefs = ["/dav/user/Calendar/other/x.ics", COLLECTION + "../../x.ics",
                                    "http://evil.test" + EVENT_PATH]
        self.server.requests.clear()
        with self.assertRaises(LookupError):
            self.delete()
        self.assertEqual(self.methods(), ["REPORT"])

    def test_thunderbird_cached_href_is_used_and_a_stale_one_falls_back_to_search(self):
        self.cache_metadata(f'"old-etag"\x1a{EVENT_PATH}\x1afalse')
        preview = self.update(title="Review")
        self.assertEqual(self.methods(), ["GET"])
        self.assertFalse(preview["thunderbird_copy_current"])
        for path in (COLLECTION + "moved away.ics", "/dav/user/Calendar/other/x.ics"):
            with self.subTest(path=path):
                self.cache_metadata(f'{etag_of(STORED.encode())}\x1a{path}\x1afalse')
                self.server.requests.clear()
                self.assertEqual(self.delete()["href"], EVENT_PATH)
                expected = ["GET", "REPORT", "GET"] if "moved" in path else ["REPORT", "GET"]
                self.assertEqual(self.methods(), expected)
        self.assertEqual(self.server.requests[0]["path"], COLLECTION)
        self.cache_metadata(f'{etag_of(STORED.encode())}\x1a{COLLECTION}moved away.ics\x1afalse')
        self.server.requests.clear()
        self.delete()
        self.assertEqual(self.server.requests[0]["path"], COLLECTION + "moved%20away.ics")

    def test_recurring_events_can_only_be_deleted_as_a_whole_series(self):
        self.server.resources[EVENT_PATH] = SERIES.encode()
        with self.assertRaisesRegex(ValueError, "recurs"):
            self.update(title="Review")
        self.server.requests.clear()
        for call in (lambda: self.update(title="Review", recurrence_id="2026-12-08T09:00:00+00:00"),
                     lambda: self.delete(recurrence_id="2026-12-08T09:00:00+00:00")):
            with self.subTest(call=call), self.assertRaisesRegex(ValueError, "single occurrence"):
                call()
        self.assertEqual(self.server.requests, [])
        preview = self.delete()
        self.assertIn("whole recurring series, including 1 modified", preview["series"])
        self.assertTrue(preview["event"]["recurring"])
        result = self.delete(digest=preview["digest"], confirm=True)
        self.assertEqual((result["status"], result["written"]), ("deleted", True))
        [removal] = self.writes()
        self.assertEqual((removal["path"], removal["headers"]["If-Match"]), (EVENT_PATH, etag_of(SERIES.encode())))
        self.assertEqual(self.server.resources, {})

    def test_events_with_other_people_need_a_permitted_send_tool(self):
        self.server.resources[EVENT_PATH] = PEOPLE.encode()
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "update_event,delete_event"}):
            for call in (lambda: self.update(title="Review"), self.delete):
                with self.subTest(call=call), self.assertRaisesRegex(policy.PolicyError, "send_draft"):
                    call()
        self.assertEqual(self.writes(), [])
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "update_event,delete_event,send_draft"}):
            preview = self.update(title="Review")
            self.assertIn("ann@example.test", preview["warning"])
            self.assertNotIn("work@example.test", preview["warning"])
            result = self.update(title="Review", digest=preview["digest"], confirm=True)
        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["notification_delivery"].startswith("Unknown"))
        self.assertIn("ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:ann@example.test", unfold(self.writes()[0]["body"].decode()))
        with self.assertRaisesRegex(ValueError, "attendee list"):
            self.update(attendees=["eve@example.test"])

    def test_profiles_without_calendar_write_cannot_change_events(self):
        for environment, message in (({"TB_MCP_PROFILE": "read-only"}, "does not permit calendar-write"),
                                     ({"TB_MCP_PROFILE": "draft-only"}, "does not permit calendar-write"),
                                     ({"TB_MCP_TOOLS": "create_event,send_draft"}, "TB_MCP_TOOLS"),
                                     ({"TB_MCP_ACCOUNTS": "account2"}, "permitted, resolved account")):
            for call in (lambda: self.update(title="Review"), self.delete):
                with self.subTest(environment=environment, call=call), patch.dict(os.environ, environment), \
                        self.assertRaisesRegex(policy.PolicyError, message):
                    call()
        self.assertEqual(self.server.requests, [])

    def test_write_tools_live_only_in_the_calendar_toolset(self):
        import asyncio
        for name in ("update_event", "delete_event"):
            self.assertEqual(policy.TOOL_CAPABILITIES[name], "calendar-write")
            self.assertIn(name, policy.TOOLSETS["calendar"])
            self.assertNotIn(name, policy.TOOLSETS["core"])
        with patch.dict(os.environ, {"TB_MCP_PROFILE": "full", "TB_MCP_TOOLSETS": "core,calendar"}):
            tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
        self.assertTrue(tools["delete_event"].annotations.destructiveHint)
        self.assertNotIn("url", tools["update_event"].inputSchema["properties"])
        with patch.dict(os.environ, {"TB_MCP_PROFILE": "full", "TB_MCP_TOOLSETS": "core"}):
            self.assertFalse({"update_event", "delete_event", "list_tasks"}
                             & {tool.name for tool in asyncio.run(server.mcp.list_tools())})

    def test_failures_are_clean_and_need_the_stored_credential(self):
        self.secrets.clear()
        with self.assertRaisesRegex(RuntimeError, "tbmail password-set --protocol caldav --calendar cal-dav"):
            self.update(title="Review")
        self.assertEqual(self.server.requests, [])
        caldav.store_password("cal-dav", PASSWORD)
        preview = self.update(title="Review")
        for method, status, expected in (("PUT", 500, "probably not made"), ("PUT", 403, "HTTP 403"),
                                         ("GET", 401, "rejected the stored credentials")):
            with self.subTest(method=method, status=status):
                self.server.status = {method: status}
                with self.assertRaises(caldav.CalDAVError) as raised:
                    self.update(title="Review", digest=preview["digest"], confirm=True)
                self.assertIn(expected, str(raised.exception))
                self.assertClean(str(raised.exception))
        self.assertEqual(self.server.resources[EVENT_PATH], STORED.encode())


class ReviewRegressionTests(EventCase):
    """Regressions for review findings on update_event and delete_event."""

    def put_event(self, text, path=EVENT_PATH):
        self.server.resources[path] = text.encode()
        return text.encode()

    def test_uids_are_compared_unescaped_and_exactly(self):
        # Thunderbird's item ID is the UID's TEXT value (ical.js), which list_events returns.
        wrong, right = COLLECTION + "a.ics", COLLECTION + "b.ics"
        cases = ((r"a\,b", r"UID:a\,b", r"UID:a\\\,b"), ("a,b", r"UID:a\\\,b", r"UID:a\,b"),
                 ("x;Y", r"UID:x\;y", r"UID:x\;Y"), (r"p\q", r"UID:p\q", r"UID:p\\q"))
        for event_id, decoy, target in cases:
            with self.subTest(event_id=event_id):
                self.server.resources = {wrong: STORED.replace(f"UID:{UID1}", decoy).encode(),
                                         right: STORED.replace(f"UID:{UID1}", target).encode()}
                self.server.report_hrefs = [wrong, right]
                self.assertEqual(self.delete(event_id=event_id)["href"], right)
        self.server.report_hrefs = [wrong]
        with self.assertRaisesRegex(LookupError, "not found"):
            self.delete(event_id="x;y")

    def test_another_of_the_users_addresses_counts_as_another_person(self):
        self.put_event(STORED.replace("SUMMARY:Planning\r\n", "SUMMARY:Planning\r\nORGANIZER:mailto:work@example.test\r\n"
                                      "ATTENDEE:mailto:personal@example.test\r\n"))
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "update_event,delete_event"}):
            for call in (lambda: self.update(title="Review"), self.delete):
                with self.subTest(call=call), self.assertRaisesRegex(policy.PolicyError, "send_draft"):
                    call()
        preview = self.update(title="Review")
        self.assertIn("personal@example.test", preview["warning"])
        self.assertNotIn("work@example.test", preview["warning"])

    def test_invitations_organized_by_someone_else_cannot_be_edited(self):
        invitation = self.put_event(STORED.replace("SUMMARY:Planning\r\n", "SUMMARY:Planning\r\n"
                                                   "ORGANIZER:mailto:boss@example.test\r\n"
                                                   "ATTENDEE;PARTSTAT=ACCEPTED:mailto:work@example.test\r\n"))
        with self.assertRaisesRegex(ValueError, "organized by boss@example.test"):
            self.update(title="Review")
        preview = self.delete()
        self.assertIn("decline", preview["warning"])
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.server.resources[EVENT_PATH], invitation)
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "delete_event"}), \
                self.assertRaisesRegex(policy.PolicyError, "send_draft"):
            self.delete()

    def test_change_digests_expire_after_15_minutes(self):
        for call in (lambda **extra: self.update(title="Review", **extra), self.delete):
            with self.subTest(call=call):
                preview = call()
                self.assertEqual(preview["digest_expires_minutes"], 15)
                issued = caldav.dt.datetime.strptime(preview["digest"][:16], "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=caldav.dt.timezone.utc)
                with patch.object(caldav, "_now", return_value=issued + caldav.dt.timedelta(minutes=16)), \
                        self.assertRaisesRegex(ValueError, "more than 15 minutes old"):
                    call(digest=preview["digest"], confirm=True)
                self.assertEqual(self.writes(), [])
                with patch.object(caldav, "_now", return_value=issued + caldav.dt.timedelta(minutes=14)):
                    self.assertTrue(call(digest=preview["digest"], confirm=True)["written"])
                self.server.resources[EVENT_PATH] = STORED.encode()
                self.server.requests.clear()

    def test_entity_expanding_search_answers_are_refused(self):
        self.server.resources.clear()
        self.server.report_body = (b'<?xml version="1.0"?><!DOCTYPE m [<!ENTITY a "aaaaaaaaaa">'
                                   b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
                                   b'<D:multistatus xmlns:D="DAV:"><D:response><D:href>&b;</D:href>'
                                   b'</D:response></D:multistatus>')
        with self.assertRaisesRegex(caldav.CalDAVError, "search answer could not be read; nothing was changed"):
            self.delete()
        self.assertEqual(self.methods(), ["REPORT"])

    def test_the_longest_description_create_event_writes_can_be_edited_and_deleted(self):
        longest, too_long = "," * (caldav.MAX_DESCRIPTION // 2), "," * (caldav.MAX_DESCRIPTION // 2 + 1)
        request = {**EVENT, "attendees": None, "description": longest}
        preview = server.create_event(**request)
        self.assertEqual(server.create_event(**request, uid=preview["uid"], confirm=True)["status"], "created")
        uid = preview["uid"]
        for description in (longest, "edited"):
            edit = self.update(event_id=uid, description=description)
            self.assertEqual(self.update(event_id=uid, description=description, digest=edit["digest"],
                                         confirm=True)["status"], "updated")
        removal = self.delete(event_id=uid)
        self.assertEqual(self.delete(event_id=uid, digest=removal["digest"], confirm=True)["status"], "deleted")
        for call in (lambda: server.create_event(**{**request, "description": too_long}),
                     lambda: self.update(description=too_long)):
            with self.subTest(call=call), self.assertRaisesRegex(ValueError, "too long once escaped"):
                call()
        self.put_event(STORED.replace("Room 1", "R" * ics.MAX_LINE_CHARS))
        with self.assertRaisesRegex(caldav.CalDAVError, r"cannot be parsed \(iCalendar line exceeds the length limit\)"):
            self.delete()

    def test_delete_result_does_not_claim_protection_the_server_may_not_give(self):
        self.server.ignore_if_match = {"DELETE"}
        preview = self.delete()
        self.assertIn("depends on the server honouring If-Match", preview["note"])
        self.server.before = lambda method: method == "DELETE" and self.server.resources.__setitem__(
            EVENT_PATH, STORED.replace("Room 1", "Room 9").encode())
        result = self.delete(digest=preview["digest"], confirm=True)
        # The client cannot tell a server that ignored If-Match; the result must not claim otherwise.
        self.assertEqual(result["status"], "deleted")
        self.assertIn("depends on the server honouring If-Match", result["note"])
        self.assertEqual(self.writes()[-1]["headers"]["If-Match"], etag_of(STORED.encode()))


class CalDAVProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_event_through_mcp(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        fake = FakeCalDAV()
        self.addCleanup(fake.server_close)
        self.addCleanup(fake.shutdown)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "profile"
            profile.mkdir()
            (profile / "prefs.js").write_text("\n".join(
                f"user_pref({json.dumps(key)}, {json.dumps(value)});" for key, value in caldav_prefs(fake.origin).items()))
            # The server subprocess reads the CalDAV password from this in-memory keyring backend.
            (root / "fake_keyring.py").write_text(
                "import keyring.backend\n"
                "class Keyring(keyring.backend.KeyringBackend):\n"
                "    priority = 1\n"
                "    def get_password(self, service, username):\n"
                f"        return {PASSWORD!r} if username.startswith('caldav:') else None\n"
                "    def set_password(self, service, username, password):\n"
                "        raise NotImplementedError\n"
                "    def delete_password(self, service, username):\n"
                "        raise NotImplementedError\n")
            base = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            base.update(TB_PROFILE=str(profile), TB_MAIL_INDEX_DB=str(root / "mail.sqlite"),
                        TB_OUTBOX_DB=str(root / "outbox.sqlite"), PYTHON_KEYRING_BACKEND="fake_keyring.Keyring",
                        TB_MCP_PROFILE="full", TB_MCP_TOOLSETS="core,calendar",
                        PYTHONPATH=os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")])))

            async def run(environment):
                parameters = StdioServerParameters(command=sys.executable, args=["-m", "thunderbird_mcp.server"],
                                                   env=environment, cwd=str(Path(__file__).resolve().parents[1]))
                async with stdio_client(parameters) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                        if "create_event" not in tools:
                            return None, None
                        self.assertFalse(tools["create_event"].annotations.readOnlyHint)
                        self.assertNotIn("url", tools["create_event"].inputSchema["properties"])
                        preview = await session.call_tool("create_event", EVENT)
                        self.assertFalse(preview.isError, preview.content)
                        preview = preview.structuredContent or json.loads(preview.content[0].text)
                        self.assertEqual(fake.requests, [])
                        created = await session.call_tool("create_event", {**EVENT, "uid": preview["uid"], "confirm": True})
                        self.assertFalse(created.isError, created.content)
                        return preview, created.structuredContent or json.loads(created.content[0].text)

            preview, created = await run(base)
            self.assertEqual(created["status"], "created")
            self.assertEqual(fake.requests[1]["body"], preview["icalendar"].encode())
            self.assertNotIn(PASSWORD, json.dumps(created))
            fake.requests.clear()
            self.assertEqual(await run({**base, "TB_MCP_PROFILE": "draft-only"}), (None, None))
            self.assertEqual(fake.requests, [])


if __name__ == "__main__":
    unittest.main()
