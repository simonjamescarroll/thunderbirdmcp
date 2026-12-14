"""Invitation parsing and iMIP replies use synthetic, partly hostile mail."""

from __future__ import annotations

import datetime as dt
import mailbox
import os
import tempfile
import time
import unittest
from email import policy as email_policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from thunderbird_mcp import calendars, ics, index, invitations, messages, outgoing, policy, providers
from test_accounts import account_prefs

OUTLOOK_ZONE = [
    "BEGIN:VTIMEZONE", "TZID:W. Europe Standard Time",
    "BEGIN:STANDARD", "DTSTART:16010101T030000", "TZOFFSETFROM:+0200", "TZOFFSETTO:+0100",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10", "END:STANDARD",
    "BEGIN:DAYLIGHT", "DTSTART:16010101T020000", "TZOFFSETFROM:+0100", "TZOFFSETTO:+0200",
    "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3", "END:DAYLIGHT", "END:VTIMEZONE"]


# Every five minutes of every day: a yearly rule a naive VTIMEZONE check accepts.
HOSTILE_RULE = ("RRULE:FREQ=YEARLY;BYMONTH=" + ",".join(map(str, range(1, 13))) + ";BYMONTHDAY="
                + ",".join(map(str, range(1, 29))) + ";BYHOUR=" + ",".join(map(str, range(24)))
                + ";BYMINUTE=" + ",".join(map(str, range(0, 60, 5))))
HOSTILE_ZONE = [HOSTILE_RULE if line.startswith("RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=10") else line
                for line in OUTLOOK_ZONE]


def costly_zone(rule, blocks=100, year="0001"):
    """The second review's shapes: many blocks, year-0001 onsets, broad yearly rules."""
    lines = ["BEGIN:VTIMEZONE", "TZID:W. Europe Standard Time"]
    for index in range(blocks):
        kind = "STANDARD" if index % 2 else "DAYLIGHT"
        lines += [f"BEGIN:{kind}", f"DTSTART:{year}{index % 12 + 1:02d}01T020000", "TZOFFSETFROM:+0100",
                  "TZOFFSETTO:+0200", f"RRULE:{rule}", f"END:{kind}"]
    return lines + ["END:VTIMEZONE"]


COSTLY_ZONES = [costly_zone("FREQ=YEARLY;BYMONTHDAY=1,2,3,4,5,6,7"), costly_zone("FREQ=YEARLY;BYDAY=SU"),
                costly_zone("FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=1,2,3,4,5,6,7"),
                costly_zone("FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU"), HOSTILE_ZONE]


def zone_events(count):
    events = []
    for index in range(count):
        events += ["BEGIN:VEVENT", "UID:synthetic-uid-1@example.test", f"RECURRENCE-ID:202604{index % 28 + 1:02d}T070000Z",
                   "DTSTAMP:20260301T120000Z", f"DTSTART;TZID=W. Europe Standard Time:202604{index % 28 + 1:02d}T090000",
                   f"DTEND;TZID=W. Europe Standard Time:202604{index % 28 + 1:02d}T100000",
                   "SUMMARY:Series", "ORGANIZER:mailto:boss@example.test",
                   "ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:work@example.test", "END:VEVENT"]
    return events


def calendar_text(method="REQUEST", attendee="work@example.test", organizer='ORGANIZER;CN="Boss, The":mailto:boss@example.test',
                  extra=(), events=None, zone=OUTLOOK_ZONE):
    event = ["BEGIN:VEVENT", "UID:synthetic-uid-1@example.test", "SEQUENCE:2", "DTSTAMP:20260301T120000Z",
             "DTSTART;TZID=W. Europe Standard Time:20260330T090000",
             "DTEND;TZID=W. Europe Standard Time:20260330T100000",
             "SUMMARY:Budget review\\, Q2\\; final\\nround", "LOCATION:Room 4", organizer,
             f"ATTENDEE;CN=Work;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:{attendee}",
             "ATTENDEE;PARTSTAT=ACCEPTED:mailto:other@example.test",
             "ATTACH:https://attacker.example.test/payload", *extra, "END:VEVENT"]
    return "\r\n".join(["BEGIN:VCALENDAR", "PRODID:-//Synthetic//EN", "VERSION:2.0", f"METHOD:{method}",
                        *zone, *(events or event), "END:VCALENDAR", ""])


def invitation(text=None, method="REQUEST", sender="Boss <boss@example.test>", **kwargs):
    text = text if text is not None else calendar_text(method, **kwargs)
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "Work <work@example.test>"
    msg["Subject"] = "Invitation: Budget review"
    msg["Message-ID"] = "<invite@example.test>"
    msg["Date"] = "Mon, 02 Mar 2026 10:00:00 +0000"
    msg.set_content("You are invited.")
    msg.add_alternative(text, subtype="calendar", params={"method": method})
    # Thunderbird and Google repeat the same object as an attachment.
    msg.add_attachment(text.encode(), maintype="application", subtype="ics", filename="invite.ics")
    return msg.as_bytes()


class InvitationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
        patcher = patch.dict(os.environ, {**environment, "TB_PROFILE": str(root),
                                          "TB_OUTBOX_DB": str(root / "outbox.sqlite"),
                                          "TB_OPERATIONS_DB": str(root / "operations.sqlite")}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        prefs = patch.object(outgoing, "_prefs", return_value=account_prefs())
        prefs.start()
        self.addCleanup(prefs.stop)

    def source(self, raw):
        return patch.object(outgoing, "original_source", return_value=("account1", raw))

    def prefs(self, prefs):
        replaced = patch.object(outgoing, "_prefs", return_value=prefs)
        replaced.start()
        self.addCleanup(replaced.stop)

    def reply(self, raw=None, response="accept", **kwargs):
        with self.source(raw or invitation()):
            return invitations.draft_invitation_reply("<invite@example.test>", response, **kwargs)

    def test_invitation_fields_timezone_and_own_partstat(self):
        with self.source(invitation()):
            result = invitations.get_invitation("<invite@example.test>")
        self.assertEqual((result["method"], result["event_count"], result["warnings"]), ("REQUEST", 1, []))
        event = result["events"][0]
        self.assertEqual((event["uid"], event["sequence"]), ("synthetic-uid-1@example.test", 2))
        self.assertEqual(event["summary"], "Budget review, Q2; final round")
        self.assertEqual(event["start"]["value"], "2026-03-30T09:00:00+02:00")
        self.assertTrue(event["start"]["timezone_resolved"])
        self.assertEqual(event["organizer"]["name"], "Boss, The")
        self.assertEqual((result["from"], result["sender"]), ("Boss <boss@example.test>", None))
        self.assertEqual([(item["email"], item["partstat"], item["account_id"]) for item in event["my_attendees"]],
                         [("work@example.test", "NEEDS-ACTION", "account1")])
        self.assertNotIn("attacker.example.test", str(result))

    def test_reply_mime_structure_and_icalendar_content(self):
        draft = self.reply(comment="Yes, see you; bring\nslides")
        self.assertEqual(draft["to"], ['"Boss, The" <boss@example.test>'])
        self.assertEqual(draft["subject"], "Accepted: Budget review, Q2; final round")
        self.assertEqual((draft["in_reply_to"], draft["status"]), ("<invite@example.test>", "prepared"))
        self.assertIn("does not change your own Thunderbird calendar", draft["note"])
        with outgoing._db() as conn:
            raw = bytes(conn.execute("SELECT message FROM drafts WHERE id=?", (draft["draft_id"],)).fetchone()[0])
        self.assertIn(b"Content-Type: text/calendar; method=REPLY; charset=UTF-8\r\n", raw)
        msg = BytesParser(policy=email_policy.default).parsebytes(raw)
        self.assertEqual([part.get_content_type() for part in msg.walk()],
                         ["multipart/mixed", "multipart/alternative", "text/plain", "text/calendar", "application/ics"])
        parts = list(msg.walk())
        self.assertEqual(parts[4].get_filename(), "invite.ics")
        self.assertEqual(parts[3].get_payload(decode=True), parts[4].get_payload(decode=True))
        text = parts[3].get_payload(decode=True).decode()
        self.assertEqual(text, draft["calendar"])
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split("\r\n")))
        event = ics.parse(text)[0].children("VEVENT")[0]
        self.assertEqual(ics.parse(text)[0].get("METHOD").value, "REPLY")
        self.assertEqual(event.get("UID").value, "synthetic-uid-1@example.test")
        self.assertEqual(event.get("SEQUENCE").value, "2")
        self.assertEqual(event.get("DTSTART").value, "20260330T070000Z")
        self.assertRegex(event.get("DTSTAMP").value, r"^\d{8}T\d{6}Z$")
        self.assertEqual(ics.address(event.get("ORGANIZER")), "boss@example.test")
        self.assertEqual(event.get("ORGANIZER").params["CN"], "Boss, The")
        attendees = event.get_all("ATTENDEE")
        self.assertEqual([(ics.address(item), item.params["PARTSTAT"]) for item in attendees],
                         [("work@example.test", "ACCEPTED")])
        self.assertEqual(ics.unescape_text(event.get("COMMENT").value), "Yes, see you; bring\nslides")
        self.assertIn("COMMENT:Yes\\, see you\\; bring\\nslides", text.replace("\r\n ", ""))
        self.assertIsNone(event.get("ATTACH"))

    def test_single_occurrence_reply_keeps_recurrence_id_and_range(self):
        raw = invitation(extra=["RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=W. Europe Standard Time:20260330T090000"])
        event = ics.parse(self.reply(raw, "tentative")["calendar"])[0].children("VEVENT")[0]
        self.assertEqual(event.get("RECURRENCE-ID").value, "20260330T070000Z")
        self.assertEqual(event.get("RECURRENCE-ID").params, {"RANGE": "THISANDFUTURE"})
        self.assertEqual(event.get("ATTENDEE").params["PARTSTAT"], "TENTATIVE")

    def test_reply_time_forms(self):
        floating = calendar_text().replace("DTSTART;TZID=W. Europe Standard Time:", "DTSTART:").replace(
            "DTEND;TZID=W. Europe Standard Time:", "DTEND:")
        event = ics.parse(self.reply(invitation(floating))["calendar"])[0].children("VEVENT")[0]
        self.assertEqual((event.get("DTSTART").value, event.get("DTSTART").params), ("20260330T090000", {}))
        all_day = calendar_text().replace("DTSTART;TZID=W. Europe Standard Time:20260330T090000", "DTSTART;VALUE=DATE:20260330")
        all_day = all_day.replace("DTEND;TZID=W. Europe Standard Time:20260330T100000", "DTEND;VALUE=DATE:20260331")
        event = ics.parse(self.reply(invitation(all_day))["calendar"])[0].children("VEVENT")[0]
        self.assertEqual((event.get("DTSTART").value, event.get("DTSTART").params), ("20260330", {"VALUE": "DATE"}))
        with self.assertRaisesRegex(ValueError, "no usable definition"):
            self.reply(invitation(zone=[]))

    def test_costly_timezones_are_bounded_end_to_end(self):
        for zone in COSTLY_ZONES:
            raw = invitation(calendar_text(events=zone_events(50), zone=zone))
            began = time.monotonic()
            with self.subTest(rule=zone[6]), self.source(raw):
                result = invitations.get_invitation("<invite@example.test>")
                with self.assertRaisesRegex(ValueError, "no usable definition"):
                    invitations.draft_invitation_reply("<invite@example.test>", "accept")
                self.assertLess(time.monotonic() - began, 2)
                self.assertEqual(len(result["events"]), 50)
                self.assertFalse(result["events"][0]["start"]["timezone_resolved"])
                self.assertIsNone(calendars._zone("\r\n".join(zone)))

    def test_real_zone_shapes_stay_fast_and_correct_across_dst(self):
        reference = ZoneInfo("Europe/Berlin")
        # Outlook's 1601 onset, the same rules from year 0001, and vzic's BYMONTHDAY+BYDAY form.
        shapes = [OUTLOOK_ZONE, [line.replace("16010101", "00010101") for line in OUTLOOK_ZONE],
                  [line.replace("BYDAY=-1SU;BYMONTH=3", "BYMONTH=3;BYMONTHDAY=25,26,27,28,29,30,31;BYDAY=SU")
                   .replace("BYDAY=-1SU;BYMONTH=10", "BYMONTH=10;BYMONTHDAY=25,26,27,28,29,30,31;BYDAY=SU")
                   for line in OUTLOOK_ZONE]]
        # Every half hour of 2026, and every wall time with both folds (spring gap, autumn overlap).
        moments = [dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=30 * step)
                   for step in range(365 * 48)]

        def offsets(zone):
            return [(moment.astimezone(zone).utcoffset(),
                     *(moment.replace(tzinfo=zone, fold=fold).utcoffset() for fold in (0, 1)))
                    for moment in moments]

        expected = offsets(reference)
        for shape in shapes:
            ics.defined_zone.cache_clear()
            # Only our zone is timed: the dateutil tzical this replaced took ~30s here, ours ~0.15s.
            began = time.monotonic()
            actual = offsets(ics.defined_zone("\r\n".join(shape)))
            elapsed = time.monotonic() - began
            mismatches = [(moment, got, want) for moment, got, want in zip(moments, actual, expected) if got != want]
            with self.subTest(shape=shape[6]):
                self.assertEqual(len(mismatches), 0, mismatches[:1])
                self.assertLess(elapsed, 2)
        with self.source(invitation()):
            event = invitations.get_invitation("<invite@example.test>")["events"][0]
        self.assertEqual((event["start"]["value"], event["start"]["timezone_resolved"]),
                         ("2026-03-30T09:00:00+02:00", True))

    def test_deep_or_odd_tzids_are_bounded_and_never_raise(self):
        deep = "a/" * 400 + "Berlin"
        began = time.monotonic()
        with self.source(invitation(calendar_text(zone=[]).replace("TZID=W. Europe Standard Time", "TZID=" + deep))):
            result = invitations.get_invitation("<invite@example.test>")
            with self.assertRaisesRegex(ValueError, "no usable definition"):
                invitations.draft_invitation_reply("<invite@example.test>", "accept")
        self.assertFalse(result["events"][0]["start"]["timezone_resolved"])
        for index in range(50):
            ics.named_zone(f"b{index}/" * 240 + "x")
        nested = "\r\n".join(["BEGIN:VTIMEZONE", "TZID:Custom", "BEGIN:STANDARD", "DTSTART:19700101T000000",
                               "RDATE;TZID=" + deep + ":19800101T000000", "TZOFFSETFROM:+0100", "TZOFFSETTO:+0100",
                               "END:STANDARD", "END:VTIMEZONE"])
        ics.defined_zone(nested)
        self.assertLess(time.monotonic() - began, 2)
        resolved = {name: getattr(ics.named_zone(name), "key", ics.named_zone(name)) for name in (
            "/citadel.org/20261107_1/Europe/Berlin", "America/Argentina/Buenos_Aires", "right/Europe/Berlin",
            "localtime", "posixrules", "Factory", deep)}
        self.assertEqual(resolved, {"/citadel.org/20261107_1/Europe/Berlin": "Europe/Berlin",
                                    "America/Argentina/Buenos_Aires": "America/Argentina/Buenos_Aires",
                                    "right/Europe/Berlin": "Europe/Berlin", "localtime": None,
                                    "posixrules": None, "Factory": None, deep: None})
        self.assertIsNone(ics.iana_zone("right/Europe/Berlin"))

    def test_reading_the_original_is_authorized_against_its_own_account(self):
        # The guarded path, with a real two-account index.
        for number in (1, 2):
            folder = self.root / "ImapMail" / f"imap.example.test-{number}"
            folder.mkdir(parents=True)
            box = mailbox.mbox(folder / "INBOX")
            box.add(invitation(calendar_text().replace("synthetic-uid-1", f"account-{number}")).replace(
                b"<invite@example.test>", f"<invite-{number}@example.test>".encode()))
            box.flush()
            box.close()
            (folder / "INBOX.msf").touch()
        database = self.root / "index.sqlite"
        index.reindex(db_path=database, profile=self.root)
        from thunderbird_mcp import server
        with patch.dict(os.environ, {"TB_MAIL_INDEX_DB": str(database), "TB_MCP_ACCOUNTS": "account1"}):
            self.assertEqual(server.draft_invitation_reply("<invite-1@example.test>", "accept")["status"], "prepared")
            for call in (lambda: server.draft_invitation_reply("<invite-2@example.test>", "accept", account="account1"),
                         lambda: server.draft_forward("<invite-2@example.test>", ["x@example.test"], account="account1")):
                with self.assertRaises(PermissionError):
                    call()
        # original_source itself, even if row-level scoping were bypassed.
        with policy.context(policy.Policy(accounts={"account1"})), \
                patch.object(outgoing._index, "connect"), patch.object(messages, "_source_bytes", return_value=b""), \
                patch.object(messages, "_resolve", return_value={"folder": "imap.example.test-2/INBOX"}):
            with self.assertRaises(policy.PolicyError):
                outgoing.original_source("42", "account1", "draft_forward")

    def test_known_iana_tzid_wins_over_an_embedded_definition(self):
        bogus = "\r\n".join(["BEGIN:VTIMEZONE", "TZID:Europe/Berlin", "BEGIN:STANDARD", "DTSTART:19700101T000000",
                              "TZOFFSETFROM:+0500", "TZOFFSETTO:+0500", "END:STANDARD", "END:VTIMEZONE"])
        resolved = ics.zone("Europe/Berlin", {"Europe/Berlin": bogus})
        self.assertEqual(dt.datetime(2026, 7, 1, tzinfo=resolved).utcoffset(), dt.timedelta(hours=2))
        self.assertEqual(dt.datetime(2026, 7, 1, tzinfo=ics.defined_zone(bogus)).utcoffset(), dt.timedelta(hours=5))

    def test_organizer_that_is_not_from_or_sender_needs_acknowledgement(self):
        raw = invitation(organizer="ORGANIZER;CN=Boss:mailto:attacker@evil.example")
        with self.source(raw):
            result = invitations.get_invitation("<invite@example.test>")
        self.assertIn("attacker@evil.example is neither the mail's From nor its Sender", result["warnings"][0])
        with self.assertRaisesRegex(ValueError, "allow_organizer_mismatch"):
            self.reply(raw)
        draft = self.reply(raw, allow_organizer_mismatch=True)
        self.assertEqual(draft["to"], ["Boss <attacker@evil.example>"])
        self.assertIn("neither the mail's From", draft["warnings"][0])
        self.assertEqual(draft["invitation"]["from"], "Boss <boss@example.test>")
        # A list or delegate that names the organizer in Sender is accepted.
        msg = BytesParser(policy=email_policy.default).parsebytes(raw)
        msg["Sender"] = "attacker@evil.example"
        self.assertNotIn("warnings", self.reply(msg.as_bytes()))

    def test_identity_parameter_and_several_matching_identities(self):
        prefs = account_prefs()
        prefs.update({"mail.account.account1.identities": "id1,id3", "mail.identity.id3.useremail": "alias@example.test",
                      "mail.identity.id3.smtpServer": "smtp1"})
        self.prefs(prefs)
        raw = invitation(extra=["ATTENDEE;PARTSTAT=NEEDS-ACTION:mailto:alias@example.test"])
        with self.assertRaisesRegex(ValueError, "Several of this account's identities"):
            self.reply(raw)
        draft = self.reply(raw, identity="alias@example.test")
        self.assertEqual(draft["from"], "alias@example.test")
        event = ics.parse(draft["calendar"])[0].children("VEVENT")[0]
        self.assertEqual([ics.address(item) for item in event.get_all("ATTENDEE")], ["alias@example.test"])
        self.assertEqual(self.reply(invitation(attendee="alias@example.test"))["from"], "alias@example.test")
        with self.assertRaisesRegex(ValueError, "not an attendee"):
            self.reply(invitation(), identity="alias@example.test")

    def test_non_ascii_reply_folds_by_octets_and_round_trips(self):
        summary = "Revisión presupuestaria " + "ä" * 40 + " 😀" * 20
        comment = "Sí, asistiré — " + "ü" * 60
        raw = invitation(calendar_text().replace("SUMMARY:Budget review\\, Q2\\; final\\nround", "SUMMARY:" + summary))
        draft = self.reply(raw, comment=comment)
        with outgoing._db() as conn:
            message = bytes(conn.execute("SELECT message FROM drafts WHERE id=?", (draft["draft_id"],)).fetchone()[0])
        part = [item for item in BytesParser(policy=email_policy.default).parsebytes(message).walk()
                if item.get_content_type() == "text/calendar"][0]
        self.assertEqual(part["Content-Transfer-Encoding"], "8bit")
        data = part.get_payload(decode=True)
        self.assertTrue(all(len(line) <= 75 for line in data.split(b"\r\n")))
        event = ics.parse(data.decode())[0].children("VEVENT")[0]
        self.assertEqual(ics.unescape_text(event.get("SUMMARY").value), summary)
        self.assertEqual(ics.unescape_text(event.get("COMMENT").value), comment)

    def test_refusals(self):
        cases = [
            (invitation(method="CANCEL"), "METHOD:REQUEST"),
            (invitation(method="REPLY"), "METHOD:REQUEST"),
            (invitation(attendee="stranger@example.test"), "None of this account's identities"),
            (invitation(organizer="ORGANIZER:mailto:work@example.test"), "You are the organizer"),
            (invitation(organizer="ORGANIZER:mailto:boss@example.test?bcc=victim@example.test"), "mailto: ORGANIZER"),
        ]
        for raw, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.reply(raw)
        with self.assertRaisesRegex(ValueError, "response"):
            self.reply(response="maybe")
        with self.assertRaisesRegex(ValueError, "comment"):
            self.reply(comment="x" * 2001)
        with outgoing._db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0], 0)

    def test_several_different_calendar_objects_are_refused(self):
        for changed in (calendar_text().replace("SEQUENCE:2", "SEQUENCE:3"),
                        # Same UID/SEQUENCE but another organizer must not be dropped as a duplicate.
                        calendar_text(organizer="ORGANIZER:mailto:other-org@example.test")):
            msg = BytesParser(policy=email_policy.default).parsebytes(invitation())
            msg.add_attachment(changed.encode(), maintype="application", subtype="ics", filename="other.ics")
            with self.subTest(changed=changed[-300:]):
                with self.source(msg.as_bytes()):
                    self.assertIn("2 different calendar objects",
                                  invitations.get_invitation("<invite@example.test>")["warnings"][0])
                with self.assertRaisesRegex(ValueError, "several different calendar objects"):
                    self.reply(msg.as_bytes())

    def test_conflicting_mime_method_on_an_identical_copy_is_refused(self):
        text = calendar_text()
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = ("boss@example.test", "work@example.test",
                                                                      "Invitation", "<invite@example.test>")
        msg.set_content("You are invited.")
        msg.add_attachment(text.encode(), maintype="application", subtype="ics", filename="invite.ics")
        msg.add_attachment(text.encode(), maintype="text", subtype="calendar", params={"method": "CANCEL"})
        with self.source(msg.as_bytes()):
            result = invitations.get_invitation("<invite@example.test>")
        self.assertEqual(result["mime_methods"], ["CANCEL"])
        self.assertIn("contradicts", result["warnings"][0])
        with self.assertRaisesRegex(ValueError, "contradicts"):
            self.reply(msg.as_bytes())

    def test_hostile_organizer_name_cannot_inject_headers(self):
        raw = invitation(organizer='ORGANIZER;CN="Boss^nBcc: victim@example.test":mailto:boss@example.test')
        draft = self.reply(raw)
        self.assertEqual(draft["to"], ['"Boss Bcc: victim@example.test" <boss@example.test>'])
        self.assertEqual(draft["bcc"], [])
        with outgoing._db() as conn:
            row = conn.execute("SELECT message,envelope FROM drafts WHERE id=?", (draft["draft_id"],)).fetchone()
        self.assertEqual(row["envelope"], '["boss@example.test"]')
        self.assertNotIn(b"\nBcc:", bytes(row["message"]))

    def test_malformed_oversized_and_deep_calendars_are_bounded(self):
        unterminated = calendar_text().replace("END:VCALENDAR", "")
        oversized = calendar_text(extra=["DESCRIPTION:" + "x" * 2000] * 600)
        deep = "\r\n".join(["BEGIN:VCALENDAR"] + ["BEGIN:X"] * 20 + ["END:X"] * 20 + ["END:VCALENDAR"])
        for text, message in ((unterminated, "Unterminated"), (oversized, "1 MiB"), (deep, "nested too deeply")):
            with self.subTest(message=message), self.source(invitation(text)):
                with self.assertRaisesRegex(LookupError, message):
                    invitations.get_invitation("<invite@example.test>")
        with self.assertRaisesRegex(ValueError, "line limit"):
            ics.parse("\r\n".join(["BEGIN:VCALENDAR"] + ["X-A:1"] * (ics.MAX_LINES + 1) + ["END:VCALENDAR"]))
        self.assertIsNone(ics.defined_zone("\r\n".join(OUTLOOK_ZONE).replace("FREQ=YEARLY;INTERVAL=1;BYDAY=-1SU;BYMONTH=3",
                                                                               "FREQ=SECONDLY")))

    def test_text_and_parameter_escaping_round_trips(self):
        value = 'Line one\nComma, semi; back\\slash'
        line = ics.content_line("SUMMARY", ics.escape_text(value), {"CN": 'Quote " colon: caret ^'})
        parsed = ics.parse_line(line.replace("\r\n ", "").rstrip("\r\n"))
        self.assertEqual(ics.unescape_text(parsed.value), value)
        self.assertEqual(parsed.params["CN"], 'Quote " colon: caret ^')

    def test_reply_drafts_refuse_edits_and_handoffs(self):
        draft = self.reply()
        for changes in ({"body": "Accepted with thanks."}, {"to": ["someone@example.test"]}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "cannot be edited"):
                outgoing.edit_draft(draft["draft_id"], 1, changes)
        with self.assertRaisesRegex(ValueError, "not handed to Thunderbird Drafts"):
            outgoing.save_draft_to_thunderbird(draft["draft_id"], revision=1)
        with patch.object(providers, "config", return_value={"account_id": "account1"}):
            with self.assertRaisesRegex(ValueError, "not handed to provider Drafts"):
                providers.save_local_draft(draft["draft_id"], "gmail", 1)
        current = outgoing.get_draft(draft["draft_id"])
        self.assertEqual((current["status"], current["revision"], current["calendar"]), ("prepared", 1, draft["calendar"]))
        self.assertNotIn("calendar", outgoing.list_drafts()["drafts"][0])
        discarded = outgoing.discard_draft(draft["draft_id"], 1)
        self.assertEqual(discarded["status"], "discarded")


if __name__ == "__main__":
    unittest.main()
