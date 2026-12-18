"""Calendar reads use synthetic Thunderbird stores; no real profile is opened."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from thunderbird_mcp import calendars, policy, server
from test_accounts import account_prefs

BERLIN = ZoneInfo("Europe/Berlin")
SCHEMA = """
CREATE TABLE cal_events (cal_id TEXT, id TEXT, time_created INTEGER, last_modified INTEGER, title TEXT,
  priority INTEGER, privacy TEXT, ical_status TEXT, flags INTEGER, event_start INTEGER, event_end INTEGER,
  event_stamp INTEGER, event_start_tz TEXT, event_end_tz TEXT, recurrence_id INTEGER, recurrence_id_tz TEXT,
  alarm_last_ack INTEGER, offline_journal INTEGER);
CREATE TABLE cal_recurrence (item_id TEXT, cal_id TEXT, icalString TEXT);
CREATE TABLE cal_attendees (item_id TEXT, recurrence_id INTEGER, recurrence_id_tz TEXT, cal_id TEXT, icalString TEXT);
CREATE TABLE cal_properties (item_id TEXT, key TEXT, value BLOB, recurrence_id INTEGER, recurrence_id_tz TEXT, cal_id TEXT);
CREATE TABLE cal_todos (cal_id TEXT, id TEXT, time_created INTEGER, last_modified INTEGER, title TEXT, priority INTEGER,
  privacy TEXT, ical_status TEXT, flags INTEGER, todo_entry INTEGER, todo_due INTEGER, todo_completed INTEGER,
  todo_complete INTEGER, todo_entry_tz TEXT, todo_due_tz TEXT, todo_completed_tz TEXT, recurrence_id INTEGER,
  recurrence_id_tz TEXT, alarm_last_ack INTEGER, todo_stamp INTEGER, offline_journal INTEGER);
CREATE TABLE cal_metadata (cal_id TEXT, item_id TEXT, value BLOB);
"""


def prtime(value):
    """Thunderbird PRTime; floating and all-day values store wall time as if UTC."""
    if not isinstance(value, dt.datetime):
        value = dt.datetime.combine(value, dt.time())
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return int((value - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)) / dt.timedelta(microseconds=1))


def tz_name(value):
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        return "floating"
    return "UTC" if value.tzinfo is dt.timezone.utc else value.tzinfo.key


def event(cal_id, uid, title, start, end, *, flags=0, rid=None, journal=None, status=None):
    if not isinstance(start, dt.datetime):
        flags |= calendars.ALL_DAY
    return {"cal_id": cal_id, "id": uid, "title": title, "flags": flags, "event_start": prtime(start),
            "event_end": prtime(end), "event_start_tz": tz_name(start), "event_end_tz": tz_name(end),
            "recurrence_id": prtime(rid) if rid else None, "recurrence_id_tz": tz_name(rid) if rid else None,
            "offline_journal": journal, "ical_status": status, "last_modified": prtime(dt.datetime(2026, 1, 1))}


def task(cal_id, uid, title, *, due=None, entry=None, completed=None, percent=None, status=None, priority=None,
         flags=0, journal=None, rid=None):
    if due is not None and not isinstance(due, dt.datetime):
        flags |= calendars.ALL_DAY
    row = {"cal_id": cal_id, "id": uid, "title": title, "flags": flags, "ical_status": status, "priority": priority,
           "todo_complete": percent, "offline_journal": journal, "recurrence_id": prtime(rid) if rid else None}
    for column, value in (("todo_due", due), ("todo_entry", entry), ("todo_completed", completed)):
        if value is not None:
            row[column], row[column + "_tz"] = prtime(value), tz_name(value)
    return row


def write_store(path: Path, events=(), recurrence=(), attendees=(), properties=(), tasks=(), metadata=()):
    """Leave the data only in an uncheckpointed WAL without -shm, as a closed Thunderbird can."""
    staging = path.with_name("staging-" + path.name)
    conn = sqlite3.connect(staging)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(SCHEMA)
    for row in events:
        conn.execute(f"INSERT INTO cal_events ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
    conn.executemany("INSERT INTO cal_recurrence (cal_id,item_id,icalString) VALUES (?,?,?)", recurrence)
    conn.executemany("INSERT INTO cal_attendees (cal_id,item_id,recurrence_id,icalString) VALUES (?,?,?,?)", attendees)
    conn.executemany("INSERT INTO cal_properties (cal_id,item_id,recurrence_id,key,value) VALUES (?,?,?,?,?)", properties)
    for row in tasks:
        conn.execute(f"INSERT INTO cal_todos ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
    conn.executemany("INSERT INTO cal_metadata (cal_id,item_id,value) VALUES (?,?,?)", metadata)
    conn.commit()
    shutil.copyfile(staging, path)
    shutil.copyfile(str(staging) + "-wal", str(path) + "-wal")
    conn.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(staging) + suffix).unlink(missing_ok=True)


def calendar_prefs():
    prefs = account_prefs()
    for cal_id, name, kind, extra in (
            ("cal-local", "Work", "storage", {"imip.identity.key": "id1"}),
            ("cal-net", "Team", "caldav", {"cache.enabled": True, "imip.identity.key": "id2"}),
            ("cal-off", "Old", "storage", {"disabled": True, "imip.identity.key": "id1"}),
            ("cal-nokey", "Holidays", "ics", {"readOnly": True})):
        prefs.update({f"calendar.registry.{cal_id}.{key}": value
                      for key, value in {"name": name, "type": kind, **extra}.items()})
    prefs["calendar.timezone.local"] = "Europe/Berlin"
    return prefs


def write_prefs(profile: Path, prefs: dict):
    (profile / "prefs.js").write_text("\n".join(
        f"user_pref({json.dumps(key)}, {json.dumps(value)});" for key, value in prefs.items()))


def build_profile(profile: Path):
    data = profile / "calendar-data"
    data.mkdir(parents=True)
    write_prefs(profile, calendar_prefs())
    standup_rid = dt.datetime(2026, 3, 23, 9, tzinfo=BERLIN)
    write_store(data / "local.sqlite", events=[
        event("cal-local", "standup", "Standup", dt.datetime(2026, 3, 16, 9, tzinfo=BERLIN),
              dt.datetime(2026, 3, 16, 9, 30, tzinfo=BERLIN), flags=calendars.RECURRING | 2 | 4),
        event("cal-local", "standup", "Moved standup", dt.datetime(2026, 3, 24, 14, tzinfo=BERLIN),
              dt.datetime(2026, 3, 24, 14, 30, tzinfo=BERLIN), rid=standup_rid, flags=4),
        event("cal-local", "overnight", "Overnight", dt.datetime(2026, 3, 15, 21, tzinfo=dt.timezone.utc),
              dt.datetime(2026, 3, 15, 23, 30, tzinfo=dt.timezone.utc)),
        event("cal-local", "before", "Ends at range start", dt.datetime(2026, 3, 15, 22, tzinfo=dt.timezone.utc),
              dt.datetime(2026, 3, 15, 23, tzinfo=dt.timezone.utc)),
        event("cal-local", "holiday", "Holiday", dt.date(2026, 3, 28), dt.date(2026, 3, 29)),
        event("cal-local", "dentist", "Dentist", dt.datetime(2026, 4, 1, 10), dt.datetime(2026, 4, 1, 11)),
        event("cal-local", "deleted", "Deleted offline", dt.datetime(2026, 3, 17, 9, tzinfo=BERLIN),
              dt.datetime(2026, 3, 17, 10, tzinfo=BERLIN), journal=4),
        event("cal-local", "deleted-series", "Deleted series", dt.datetime(2026, 3, 17, 9, tzinfo=BERLIN),
              dt.datetime(2026, 3, 17, 10, tzinfo=BERLIN), flags=calendars.RECURRING, journal=4),
        event("cal-local", "conference", "Conference", dt.date(2026, 4, 10), dt.date(2026, 4, 11),
              flags=calendars.RECURRING),
        event("cal-off", "disabled", "Disabled calendar event", dt.datetime(2026, 3, 18, 9, tzinfo=BERLIN),
              dt.datetime(2026, 3, 18, 10, tzinfo=BERLIN)),
    ], recurrence=[
        ("cal-local", "standup", "RRULE:FREQ=WEEKLY;COUNT=6"),
        ("cal-local", "standup", "EXDATE;TZID=Europe/Berlin:20260406T090000"),
        ("cal-local", "deleted-series", "RRULE:FREQ=DAILY"),
        ("cal-local", "conference", "RRULE:FREQ=DAILY;COUNT=3"),
        ("cal-local", "conference", "EXDATE;VALUE=DATE:20260411"),
    ], attendees=[
        ("cal-local", "standup", None, "ORGANIZER;CN=Boss:mailto:boss@example.test"),
        ("cal-local", "standup", None, "ATTENDEE;CN=Work;PARTSTAT=ACCEPTED;ROLE=REQ-PARTICIPANT:mailto:work@example.test"),
        ("cal-local", "standup", None, "ATTENDEE;PARTSTAT=TENTATIVE:mailto:other@example.test"),
    ], properties=[
        ("cal-local", "standup", None, "DESCRIPTION", "Weekly sync; bring notes"),
        ("cal-local", "standup", None, "LOCATION", "Room 1"),
        ("cal-local", "standup", prtime(standup_rid), "LOCATION", "Room 2"),
    ])
    write_store(data / "cache.sqlite", events=[
        event("cal-net", "team", "Team planning", dt.datetime(2026, 3, 20, 13, tzinfo=dt.timezone.utc),
              dt.datetime(2026, 3, 20, 14, tzinfo=dt.timezone.utc)),
    ])


def write_tasks(profile: Path):
    utc = dt.timezone.utc
    write_store(profile / "calendar-data" / "local.sqlite", tasks=[
        task("cal-local", "report", "Write report", due=dt.datetime(2026, 3, 20, 17, tzinfo=BERLIN),
             entry=dt.datetime(2026, 3, 16, 9, tzinfo=BERLIN), priority=1),
        task("cal-local", "taxes", "Taxes", due=dt.date(2026, 4, 30)),
        task("cal-local", "someday", "Someday"),
        task("cal-local", "half", "Half done", due=dt.datetime(2026, 3, 18, 12)),
        task("cal-local", "done", "Done by date", due=dt.datetime(2026, 3, 17, 12, tzinfo=utc),
             completed=dt.datetime(2026, 3, 17, 10, tzinfo=utc)),
        task("cal-local", "status", "Done by status", status="COMPLETED"),
        task("cal-local", "legacy", "Done by legacy column", percent=100),
        task("cal-local", "gone", "Deleted offline", journal=4),
        task("cal-local", "weekly", "Water plants", due=dt.datetime(2026, 3, 19, 8, tzinfo=BERLIN),
             flags=calendars.RECURRING),
        task("cal-local", "weekly", "Moved occurrence", due=dt.datetime(2026, 3, 27, 8, tzinfo=BERLIN),
             rid=dt.datetime(2026, 3, 26, 8, tzinfo=BERLIN)),
        task("cal-off", "hidden", "Disabled calendar task"),
        {**task("cal-local", "broken", "Broken"), "todo_due": 2 ** 62, "todo_due_tz": "UTC"},
    ], properties=[
        ("cal-local", "half", None, "PERCENT-COMPLETE", 50),
        ("cal-local", "report", None, "PERCENT-COMPLETE", 0),
    ])


class CalendarTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name) / "profile"
        build_profile(self.profile)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
        patcher = patch.dict(os.environ, {**environment, "TB_PROFILE": str(self.profile)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def events(self, **kwargs):
        arguments = {"start": "2026-03-16", "end": "2026-04-19", "timezone": "Europe/Berlin", **kwargs}
        return server.list_events(**arguments)

    def test_list_calendars_reads_wal_without_touching_the_profile(self):
        before = sorted(path.name for path in (self.profile / "calendar-data").iterdir())
        result = server.list_calendars()
        self.assertEqual(sorted(path.name for path in (self.profile / "calendar-data").iterdir()), before)
        self.assertNotIn("local.sqlite-shm", before)
        found = {item["id"]: item for item in result["calendars"]}
        # Series count once; offline-deleted rows are not live events.
        self.assertEqual(found["cal-local"]["event_count"], 6)
        self.assertEqual(found["cal-net"]["event_count"], 1)
        self.assertTrue(found["cal-off"]["disabled"])
        self.assertFalse(found["cal-nokey"]["available"])
        self.assertTrue(found["cal-nokey"]["read_only"])
        self.assertIsNotNone(found["cal-local"]["store_modified"])
        self.assertIn("whole store file", result["note"])
        self.assertEqual(found["cal-local"]["account_id"], "account1")
        self.assertIn("not the calendar server", result["source"])

    def test_recurrence_exdate_exception_boundary_all_day_and_dst(self):
        result = self.events()
        shown = [(item["title"], item["start"]) for item in result["events"]]
        self.assertEqual(shown, [
            ("Overnight", "2026-03-15T22:00:00+01:00"),
            ("Standup", "2026-03-16T09:00:00+01:00"),
            ("Team planning", "2026-03-20T14:00:00+01:00"),
            ("Moved standup", "2026-03-24T14:00:00+01:00"),
            ("Holiday", "2026-03-28"),
            ("Standup", "2026-03-30T09:00:00+02:00"),
            ("Dentist", "2026-04-01T10:00:00+02:00"),
            ("Conference", "2026-04-10"),
            ("Conference", "2026-04-12"),
            ("Standup", "2026-04-13T09:00:00+02:00"),
        ])
        holiday = next(item for item in result["events"] if item["title"] == "Holiday")
        self.assertEqual((holiday["end"], holiday["all_day"]), ("2026-03-29", True))
        moved = next(item for item in result["events"] if item["title"] == "Moved standup")
        self.assertEqual((moved["recurrence_id"], moved["location"], moved["modified_occurrence"]),
                         ("2026-03-23T08:00:00+00:00", "Room 2", True))
        self.assertEqual(result["skipped_calendars"][0]["id"], "cal-off")
        self.assertEqual(result["incomplete"], [])
        utc = self.events(timezone="UTC", start="2026-03-30", end="2026-03-30", calendars=["cal-local"])
        self.assertEqual([item["start"] for item in utc["events"]], ["2026-03-30T07:00:00+00:00"])

    def test_query_limit_and_range_bounds(self):
        result = self.events(query="BRING NOTES", limit=2)
        self.assertEqual((result["count"], result["total"], result["truncated"]), (2, 3, True))
        with self.assertRaisesRegex(ValueError, "366 days"):
            self.events(start="2026-01-01", end="2027-06-01")
        with self.assertRaisesRegex(ValueError, "Unknown calendar"):
            self.events(calendars=["missing"])

    def test_get_event_occurrence_details_and_removed_occurrence(self):
        listed = self.events(start="2026-03-30", end="2026-03-30")["events"][0]
        detail = server.get_event(listed["calendar_id"], listed["event_id"], listed["recurrence_id"],
                                  timezone="Europe/Berlin", max_description_chars=6)
        self.assertEqual(detail["start"], "2026-03-30T09:00:00+02:00")
        self.assertEqual((detail["description"], detail["description_truncated"]), ("Weekly", True))
        self.assertEqual(detail["organizer"]["email"], "boss@example.test")
        self.assertEqual([(person["email"], person["partstat"]) for person in detail["attendees"]],
                         [("work@example.test", "ACCEPTED"), ("other@example.test", "TENTATIVE")])
        self.assertEqual(detail["recurrence"]["rules"], ["FREQ=WEEKLY;COUNT=6"])
        self.assertEqual(detail["recurrence"]["exdate_count"], 1)
        moved = server.get_event("cal-local", "standup", "2026-03-23T08:00:00+00:00", timezone="Europe/Berlin")
        self.assertEqual((moved["title"], moved["location"]), ("Moved standup", "Room 2"))
        with self.assertRaisesRegex(LookupError, "removed"):
            server.get_event("cal-local", "standup", "2026-04-06T07:00:00+00:00")
        with self.assertRaises(LookupError):
            server.get_event("cal-local", "deleted")

    def test_missing_calendar_data_reports_cleanly(self):
        shutil.rmtree(self.profile / "calendar-data")
        result = server.list_calendars()
        self.assertTrue(all(not item["available"] for item in result["calendars"]))
        self.assertIn("calendar-data", result["calendars"][0]["reason"])
        with self.assertRaisesRegex(LookupError, "No calendar store could be read"):
            self.events()

    def test_damaged_store_is_reported_and_its_private_copy_removed(self):
        for suffix in ("", "-wal"):
            Path(str(self.profile / "calendar-data" / "local.sqlite") + suffix).unlink()
        (self.profile / "calendar-data" / "local.sqlite").write_bytes(b"not a database" * 100)
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, "tempdir", scratch):
            with self.assertRaisesRegex(LookupError, "unsupported or damaged"):
                server.get_event("cal-local", "standup")
            self.assertEqual(list(Path(scratch).iterdir()), [])

    def test_oversized_store_is_refused_before_copying(self):
        with patch.object(calendars, "MAX_STORE_BYTES", 1024):
            with self.assertRaisesRegex(LookupError, "read limit"):
                server.get_event("cal-local", "standup")

    def test_costly_stored_timezones_are_bounded(self):
        from test_invitations import COSTLY_ZONES
        rows, rules = [], []
        for index, zone in enumerate(COSTLY_ZONES):
            text = "\r\n".join(zone) + "\r\n"
            for number in range(10):
                row = event("cal-local", f"z{index}-{number}", "Zoned", dt.datetime(2026, 3, 17, 9), dt.datetime(2026, 3, 17, 10),
                            flags=calendars.RECURRING if number == 0 else 0)
                row["event_start_tz"] = row["event_end_tz"] = text
                rows.append(row)
            rules.append(("cal-local", f"z{index}-0", "RRULE:FREQ=DAILY;COUNT=5"))
        write_store(self.profile / "calendar-data" / "local.sqlite", events=rows, recurrence=rules)
        began = time.monotonic()
        result = self.events(start="2026-03-16", end="2026-03-22", timezone="UTC", calendars=["cal-local"])
        detail = server.get_event("cal-local", "z0-1")
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(result["total"], len(COSTLY_ZONES) * 14)
        self.assertEqual(len(result["incomplete"]), len(COSTLY_ZONES))
        self.assertIn("timezone unknown", result["incomplete"][0]["reason"])
        self.assertEqual(detail["event_timezone"], "W. Europe Standard Time")

    def test_one_unreadable_event_or_zone_never_fails_the_call(self):
        deep = "a/" * 400 + "Berlin"
        bad_zone = event("cal-local", "deep", "Deep zone", dt.datetime(2026, 3, 17, 9), dt.datetime(2026, 3, 17, 10))
        bad_zone["event_start_tz"] = bad_zone["event_end_tz"] = (
            "BEGIN:VTIMEZONE\r\nTZID:%s\r\nBEGIN:STANDARD\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:+0100\r\n"
            "TZOFFSETTO:+0100\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n" % deep)
        named = event("cal-local", "named", "Deep name", dt.datetime(2026, 3, 17, 11), dt.datetime(2026, 3, 17, 12))
        named["event_start_tz"] = named["event_end_tz"] = deep
        corrupt = event("cal-local", "corrupt", "Corrupt", dt.datetime(2026, 3, 17, 9), dt.datetime(2026, 3, 17, 10))
        corrupt["event_end"] = 2 ** 62
        normal = event("cal-local", "ok", "Normal", dt.datetime(2026, 3, 17, 9, tzinfo=BERLIN),
                       dt.datetime(2026, 3, 17, 10, tzinfo=BERLIN))
        write_store(self.profile / "calendar-data" / "local.sqlite", events=[bad_zone, named, corrupt, normal])
        result = self.events(start="2026-03-16", end="2026-03-20", calendars=["cal-local"])
        self.assertEqual([item["title"] for item in result["events"]], ["Normal", "Deep zone", "Deep name"])
        self.assertEqual(result["incomplete"], [{"calendar_id": "cal-local", "event_id": "corrupt",
                                                 "reason": "the stored event data could not be read"}])
        with self.assertRaisesRegex(ValueError, "IANA zone name"):
            self.events(timezone=deep)
        with self.assertRaisesRegex(ValueError, "could not be read"):
            server.get_event("cal-local", "corrupt")

    def test_call_time_limit_reports_unexpanded_series(self):
        with patch.object(calendars, "CALL_SECONDS", -1):
            result = self.events()
        self.assertEqual({item["event_id"] for item in result["incomplete"]}, {"standup", "conference"})
        self.assertIn("time limit", result["incomplete"][0]["reason"])

    def test_account_allowlist_uses_explicit_invitation_identity_and_fails_closed(self):
        with policy.context(policy.Policy(accounts={"account1"})):
            self.assertEqual({item["id"] for item in server.list_calendars()["calendars"]}, {"cal-local", "cal-off"})
            self.assertNotIn("Team planning", json.dumps(self.events()))
            with self.assertRaises(LookupError):
                server.get_event("cal-net", "team")
        with policy.context(policy.Policy(accounts={"account1", "account2"})):
            with self.assertRaises(policy.PolicyError):
                server.list_calendars()
            self.assertEqual([item["id"] for item in server.list_calendars(account="account2")["calendars"]], ["cal-net"])
        # A calendar without an explicit identity key is never attributed to an account.
        with policy.context(policy.Policy(accounts={"account2"})):
            self.assertNotIn("cal-nokey", json.dumps(server.list_calendars()))

    def test_list_tasks_states_due_range_and_fields(self):
        write_tasks(self.profile)
        result = server.list_tasks(timezone="Europe/Berlin")
        self.assertEqual([item["task_id"] for item in result["tasks"]], ["half", "weekly", "report", "taxes", "someday"])
        report = result["tasks"][2]
        self.assertEqual({key: report[key] for key in ("title", "start", "due", "completed", "percent_complete",
                                                       "priority", "all_day", "calendar_id")},
                         {"title": "Write report", "start": "2026-03-16T09:00:00+01:00",
                          "due": "2026-03-20T17:00:00+01:00", "completed": False, "percent_complete": 0,
                          "priority": 1, "all_day": False, "calendar_id": "cal-local"})
        self.assertEqual((result["tasks"][0]["percent_complete"], result["tasks"][0]["due"]),
                         (50, "2026-03-18T12:00:00+01:00"))
        self.assertEqual((result["tasks"][3]["due"], result["tasks"][3]["all_day"]), ("2026-04-30", True))
        self.assertTrue(result["tasks"][1]["recurring"])
        self.assertIsNone(result["tasks"][4]["due"])
        self.assertEqual(result["skipped_calendars"][0]["id"], "cal-off")
        self.assertEqual(result["incomplete"], [{"calendar_id": "cal-local", "task_id": "broken",
                                                 "reason": "the stored task data could not be read"}])
        done = server.list_tasks(state="completed", timezone="UTC")
        self.assertEqual([item["task_id"] for item in done["tasks"]], ["done", "legacy", "status"])
        self.assertEqual(done["tasks"][0]["completed_at"], "2026-03-17T10:00:00+00:00")
        self.assertEqual(server.list_tasks(state="all")["total"], 8)
        ranged = server.list_tasks(due_start="2026-03-18", due_end="2026-03-19", timezone="Europe/Berlin")
        self.assertEqual([item["task_id"] for item in ranged["tasks"]], ["half", "weekly"])
        self.assertEqual([item["task_id"] for item in server.list_tasks(due_start="2026-04-01")["tasks"]], ["taxes"])
        limited = server.list_tasks(limit=2)
        self.assertEqual((limited["count"], limited["total"], limited["truncated"]), (2, 5, True))
        self.assertEqual(server.list_tasks(calendars=["cal-net"])["tasks"], [])
        for arguments, message in (({"state": "pending"}, "state"), ({"calendars": ["missing"]}, "Unknown calendar"),
                                   ({"due_start": "2026-03-19", "due_end": "2026-03-18"}, "after"),
                                   ({"due_start": "next week"}, "ISO"), ({"limit": 0}, "limit")):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(ValueError, message):
                server.list_tasks(**arguments)

    def test_list_tasks_follows_account_scope_and_read_policy(self):
        write_tasks(self.profile)
        with policy.context(policy.Policy(accounts={"account2"})):
            self.assertEqual([item["id"] for item in server.list_tasks()["calendars"]], ["cal-net"])
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"):
            self.assertGreater(server.list_tasks()["count"], 0)
        with patch.dict(os.environ, TB_MCP_TOOLS="list_events"), self.assertRaises(policy.PolicyError):
            server.list_tasks()
        self.assertEqual(policy.TOOL_CAPABILITIES["list_tasks"], "read")
        self.assertIn("list_tasks", policy.TOOLSETS["calendar"])
        self.assertNotIn("list_tasks", policy.TOOLSETS["core"])

    def test_read_only_profile_and_tool_allowlist(self):
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"):
            self.assertGreater(self.events()["count"], 0)
            with self.assertRaises(policy.PolicyError):
                server.draft_invitation_reply("<synthetic@example.test>", "accept")
        with patch.dict(os.environ, TB_MCP_TOOLS="list_events"):
            self.events()
            with self.assertRaises(policy.PolicyError):
                server.list_calendars()
        self.assertEqual({policy.TOOL_CAPABILITIES[name] for name in ("list_calendars", "list_events", "get_event",
                                                                     "get_invitation")}, {"read"})
        self.assertEqual(policy.TOOL_CAPABILITIES["draft_invitation_reply"], "draft")

    def test_uncached_calendar_says_whether_it_is_a_local_file_or_a_network_one(self):
        def reason(uri):
            write_prefs(self.profile, {**calendar_prefs(), "calendar.registry.cal-nokey.uri": uri})
            found = {item["id"]: item for item in server.list_calendars()["calendars"]}["cal-nokey"]
            self.assertFalse(found["available"])
            return found["reason"]
        self.assertIn("from its .ics file", reason("file:///home/user/holidays.ics"))
        self.assertNotIn("network", reason("file:///home/user/holidays.ics"))
        self.assertIn("network calendar", reason("https://calendar.example.test/holidays.ics"))


UTC = dt.timezone.utc
WINDOW = (dt.datetime(2026, 4, 9, tzinfo=UTC), dt.datetime(2026, 4, 14, tzinfo=UTC))


def expand(start, end, rules, zone=UTC, window=WINDOW):
    master = {"start": start, "end": end, "timezone_resolved": True, "recurrence_id": None,
              "stored_recurrence_id": None}
    found, problem = calendars._series(master, rules, [], *window, zone)
    return [item["start"].isoformat() for item in found], problem


class RecurrenceTests(unittest.TestCase):
    def test_exdate_matching_follows_thunderbird_and_ignores_display_zone(self):
        # calculateDates removes by getRidKey: a DATE-TIME EXDATE never equals an
        # all-day (DATE) occurrence, and zoned/floating values never match each other.
        cases = [
            ((dt.date(2026, 4, 10), dt.date(2026, 4, 11)), "EXDATE;TZID=Europe/Berlin:20260411T000000", 3),
            ((dt.date(2026, 4, 10), dt.date(2026, 4, 11)), "EXDATE:20260411T000000Z", 3),
            ((dt.date(2026, 4, 10), dt.date(2026, 4, 11)), "EXDATE;VALUE=DATE:20260411", 2),
            ((dt.datetime(2026, 4, 10, 9), dt.datetime(2026, 4, 10, 10)), "EXDATE;TZID=Europe/Berlin:20260411T090000", 3),
            ((dt.datetime(2026, 4, 10, 9), dt.datetime(2026, 4, 10, 10)), "EXDATE:20260411T090000", 2),
            ((dt.datetime(2026, 4, 10, 9, tzinfo=BERLIN), dt.datetime(2026, 4, 10, 10, tzinfo=BERLIN)),
             "EXDATE:20260411T070000Z", 2),
        ]
        for (start, end), exdate, expected in cases:
            results = {zone: expand(start, end, ["RRULE:FREQ=DAILY;COUNT=3", exdate], ZoneInfo(zone))[0]
                       for zone in ("Europe/Berlin", "UTC", "Asia/Tokyo", "America/New_York")}
            with self.subTest(exdate=exdate, start=start):
                self.assertEqual(len(set(map(tuple, results.values()))), 1)
                self.assertEqual(len(results["UTC"]), expected)

    def test_rules_thunderbird_does_not_expand_are_reported(self):
        start, end = dt.datetime(2026, 4, 10, 9, tzinfo=UTC), dt.datetime(2026, 4, 10, 10, tzinfo=UTC)
        for rule in ("RRULE:FREQ=SOMETIMES", "RRULE:FREQ=SECONDLY", "RRULE:FREQ=DAILY;COUNT=40000",
                     "RRULE:FREQ=HOURLY;BYMINUTE=" + ",".join(map(str, range(60)))):
            with self.subTest(rule=rule):
                found, problem = expand(start, end, [rule])
                self.assertEqual(found, ["2026-04-10T09:00:00+00:00"])
                self.assertIn("Thunderbird does not expand", problem)
        self.assertEqual(expand(start, end, ["EXDATE:garbage"])[1], "recurrence rule could not be expanded")

    def test_rule_that_never_matches_is_fast_and_empty(self):
        from dateutil import rrule
        for rule in ("RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", "RRULE:FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=30",
                     "RRULE:FREQ=WEEKLY;BYMONTH=4;BYMONTHDAY=31"):
            with self.subTest(rule=rule), patch.object(rrule, "rrulestr", wraps=rrule.rrulestr) as parsed:
                self.assertEqual(expand(dt.datetime(2026, 1, 1, 9, tzinfo=UTC),
                                        dt.datetime(2026, 1, 1, 10, tzinfo=UTC), [rule]), ([], None))
                # Fast means dateutil runs the yearly probe and never the rule itself.
                # A time bound cannot tell the two apart: the probe on a slow runner
                # takes longer than the full search on a fast machine.
                self.assertEqual([call.args[0].split(";")[0] for call in parsed.call_args_list], ["FREQ=YEARLY"])

    def test_long_running_hourly_series_starts_near_the_range(self):
        found, problem = expand(dt.datetime(2010, 1, 1, 9, 30, tzinfo=UTC), dt.datetime(2010, 1, 1, 10, tzinfo=UTC),
                                ["RRULE:FREQ=HOURLY;INTERVAL=5"],
                                window=(dt.datetime(2026, 4, 10, tzinfo=UTC), dt.datetime(2026, 4, 11, tzinfo=UTC)))
        self.assertIsNone(problem)
        from dateutil import rrule
        # Skipping whole intervals must give exactly what iterating from DTSTART gives.
        reference = rrule.rrulestr("FREQ=HOURLY;INTERVAL=5", dtstart=dt.datetime(2010, 1, 1, 9, 30, tzinfo=UTC))
        expected = [item.isoformat() for item in reference.between(dt.datetime(2026, 4, 10, tzinfo=UTC),
                                                                     dt.datetime(2026, 4, 11, tzinfo=UTC), inc=True)]
        self.assertEqual([value for value in found if "2026-04-10T" in value], expected)
        self.assertEqual(len(expected), 5)

    def test_rule_time_limit_is_reported(self):
        with patch.object(calendars, "RULE_SECONDS", -1):
            _, problem = expand(dt.datetime(2026, 4, 10, 9, tzinfo=UTC), dt.datetime(2026, 4, 10, 10, tzinfo=UTC),
                                ["RRULE:FREQ=DAILY"])
        self.assertEqual(problem, "expansion stopped at its time or size limit")

    def test_until_in_utc_bounds_a_zoned_series(self):
        found, problem = expand(dt.datetime(2026, 3, 27, 9, tzinfo=BERLIN), dt.datetime(2026, 3, 27, 10, tzinfo=BERLIN),
                                ["RRULE:FREQ=DAILY;UNTIL=20260329T070000Z"], BERLIN,
                                (dt.datetime(2026, 3, 1, tzinfo=UTC), dt.datetime(2026, 4, 1, tzinfo=UTC)))
        self.assertIsNone(problem)
        self.assertEqual(found, ["2026-03-27T09:00:00+01:00", "2026-03-28T09:00:00+01:00", "2026-03-29T09:00:00+02:00"])


if __name__ == "__main__":
    unittest.main()
