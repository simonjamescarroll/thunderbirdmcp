"""What the index takes from Thunderbird's own listing of an IMAP folder: which
messages are deleted, read or starred, and which exist without a body.

The captured pairs are described in test_summary; the others are written
here, a mail file the way Thunderbird stores one and a summary to go with it.
"""

import calendar
import json
import os
import re
import sqlite3
import time
from email.utils import parsedate
from pathlib import Path
from unittest.mock import patch

import numpy as np

from thunderbird_mcp import cli, freshness, index, messages, search, server, summary
from test_state import StateFixture
from test_summary import FIXTURES, HAS_RE, OFFLINE, READ, STARRED, summary_text

FOLDER = "imap.example.test-1/Listed"
WRITTEN = "Mon Dec 21 08:31:33 2026"  # Thunderbird's time of writing, in a "From " line.


def stored(number, *, mid=None, body=None, written=WRITTEN):
    """One message as Thunderbird stores it in an IMAP account's mbox: no state in the file."""
    mid = f"generated-{number}@example.test" if mid is None else mid
    return (f"From - {written}\nX-Mozilla-Status: 0001\nX-Mozilla-Status2: 00000000\n"
            f"From: Sender {number} <sender{number}@example.test>\nTo: Reader <reader@example.test>\n"
            f"Subject: Generated message {number}\nDate: Mon, 21 Dec 2026 08:00:00 +0000\n"
            + (f"Message-ID: <{mid}>\n" if mid else "")
            + f"\n{body or f'Generated body {number} wombat.'}\n\n").encode()


def offsets(mail: bytes) -> list[int]:
    return [match.start(1) for match in re.finditer(rb"(?:\A|\n)(From - )", mail)]


def listed(mail: bytes, keep=None, **changes) -> list[dict]:
    """Summary rows for the messages of ``mail``, numbered from 1: all, or those in ``keep``.

    ``changes`` maps "m<number>" to fields that differ, as in m2={"flags": 0, "token": None}.
    """
    rows = []
    for number, offset in enumerate(offsets(mail), 1):
        if keep is not None and number not in keep:
            continue
        end = mail.index(b"\n\n", offset)
        mid = re.search(rb"(?m)^Message-ID: <([^>]+)>", mail[offset:end])
        subject = re.search(rb"(?m)^Subject: (.*)$", mail[offset:end])[1].decode()
        rows.append({"key": number, "flags": OFFLINE, "token": offset, "subject": subject,
                     "message_id": mid[1].decode() if mid else "md5:made-up", "sender": f"Sender {number} <sender{number}@example.test>",
                     "recipients": "Reader <reader@example.test>", **changes.get(f"m{number}", {})})
    return rows


class ListingFixture(StateFixture):
    def place(self, capture=None, *, mail=None, text=None, mail_capture=None, settled=True, copied=False,
              folder="Listed"):
        """Write an IMAP folder's mail file and summary: a captured pair, or ``mail`` and ``text``.

        ``mail_capture`` names another capture's mail file. The mail file gets
        the time of its last message, as when Thunderbird alone wrote it,
        unless ``copied``; the summary is the newer of the two if ``settled``.
        Either part may be left out: the file there stays as it is.
        """
        path = self.profile / "ImapMail" / "imap.example.test-1" / folder
        if mail is None and (capture or mail_capture) and mail_capture is not False:
            mail = (FIXTURES / f"{mail_capture or capture}.mail").read_bytes()
        if mail is not None:
            path.write_bytes(mail)
        last = path.read_bytes()
        written = calendar.timegm(parsedate(last[offsets(last)[-1] + 7:].split(b"\n", 1)[0].decode()))
        os.utime(path, (written + (86400 if copied else 1),) * 2)
        target = summary.summary_path(path)
        if text is None and capture:
            text = (FIXTURES / f"{capture}.summary").read_bytes()
        if text is not None:
            target.write_bytes(text)
        # Each summary written gets a time of its own: two of one size are told apart by it.
        self.clock = getattr(self, "clock", 0) + 1
        moment = path.stat().st_mtime + (60 + self.clock if settled else -60 - self.clock)
        os.utime(target, (moment, moment))
        return path

    def messages(self, folder=FOLDER):
        return [row for row in self.rows() if row["folder"] == folder]

    def bodies(self, folder=FOLDER):
        return [row for row in self.messages(folder) if row["body_truncated"] != index.BODY_NOT_DOWNLOADED]

    def entries(self, folder=FOLDER):
        return [row for row in self.messages(folder) if row["body_truncated"] == index.BODY_NOT_DOWNLOADED]

    def record(self, folder=FOLDER):
        conn = index.connect(self.db, read_only=True)
        try:
            row = conn.execute("SELECT * FROM folder_listing WHERE folder=?", (folder,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def audit(self, folder=FOLDER):
        from thunderbird_mcp import status
        conn = index.connect(self.db, read_only=True)
        try:
            return status.folder_audits(conn).get(folder)
        finally:
            conn.close()

    def subjects(self, rows):
        return sorted(row["subject"] for row in rows)


def numbers(rows):
    """The numbers of the captured messages in ``rows`` ("synthetic-007@example.test" is 7)."""
    return sorted(int(re.search(r"synthetic-(\d+)@", row["message_id"])[1]) for row in rows)


class CapturedFolderTests(ListingFixture):
    def test_downloaded_mail_is_indexed_and_the_rest_listed_by_its_headers(self):
        self.place("first_sync")
        stats = self.refresh()
        self.assertEqual(len(self.bodies()), 33)
        self.assertEqual(numbers(self.entries()), [11, 12, 13, 14, 15, 31, 32])
        entry = next(row for row in self.entries() if "synthetic-011@" in row["message_id"])
        self.assertEqual((entry["subject"], entry["sender"], entry["to_header"], entry["cc"], entry["body"]),
                         ("Synthetic message 011 about topic-4", "Sender 11 <sender11@example.test>",
                          "Reader <reader@example.test>", "Copy 11 <copy11@example.test>", ""))
        self.assertEqual((entry["date_ts"], entry["source_offset"], entry["attachment_count"]), (1780039600, None, 0))
        self.assertEqual(entry["stable_key"], "mid:<synthetic-011@example.test>")
        self.assertEqual(self.record() | {"indexed_at": None, "summary_mtime": None, "mtime": None},
                         {"folder": FOLDER, "summary_size": 28343, "summary_mtime": None, "size": 21180,
                          "mtime": None, "indexed_at": None, "listed": 40, "header_only": 7, "unsettled": 0,
                          "left_out": 0, "kind": None})
        self.assertEqual(stats.listings[FOLDER], {"listed": 40, "header_only": 7, "unsettled": 0, "hidden": 0})
        self.assertEqual(self.audit(), {"in_file": 33})

    def test_read_and_starred_state_is_thunderbirds(self):
        self.place("first_sync")
        self.refresh()
        state = {number: (row["unread"], row["starred"])
                 for row in self.messages() for number in numbers([row])}
        # Every copy in the file says "read": the summary knows better, also for mail without a body.
        self.assertEqual((state[1], state[2], state[3], state[5]), ((0, 0), (1, 0), (1, 1), (0, 0)))
        self.assertEqual((state[14], state[15]), ((1, 0), (0, 0)))

    def test_encoded_subject_of_an_entry_is_read_and_a_reply_keeps_its_prefix(self):
        mail = stored(1) + stored(2)
        self.place(mail=mail, text=summary_text([
            *listed(mail),
            {"key": 3, "flags": 0, "message_id": "three@example.test",
             "subject": "=?UTF-8?B?UmV1bmnDs24gc2ludMOpdGljYSBjb24gw7EgeSDigqw=?=",
             "sender": "=?UTF-8?Q?Jos=C3=A9?= <jose@example.test>"},
            {"key": 4, "flags": HAS_RE, "message_id": "four@example.test", "subject": "Budget"}]))
        self.refresh()
        entries = {row["message_id"]: row for row in self.entries()}
        self.assertEqual(entries["<three@example.test>"]["subject"], "Reunión sintética con ñ y €")
        self.assertEqual(entries["<three@example.test>"]["sender"], "José <jose@example.test>")
        self.assertEqual(entries["<four@example.test>"]["subject"], "Re: Budget")
        conn = index.connect(self.db, read_only=True)
        try:
            found = conn.execute("SELECT rowid FROM emails_fts WHERE emails_fts MATCH 'sintetica'").fetchall()
        finally:
            conn.close()
        self.assertEqual([row[0] for row in found], [entries["<three@example.test>"]["id"]])

    def test_mail_removed_in_thunderbird_leaves_the_index_without_a_parse(self):
        self.place("first_sync")
        self.refresh()
        before = {row["message_id"]: row["id"] for row in self.messages()}
        self.place("expunged", mail_capture=False)
        with patch.object(index, "_iter_messages", side_effect=AssertionError("parsed the mail file")):
            stats = self.refresh()
        self.assertEqual((stats.folders_indexed, stats.messages_added), (0, 0))
        self.assertEqual(stats.listings[FOLDER], {"listed": 33, "header_only": 6, "unsettled": 0, "hidden": 6})
        gone = {2, 5, 12, 20, 21, 33, 40}
        self.assertEqual(numbers(self.bodies()), sorted(set(range(1, 41)) - gone - {11, 13, 14, 15, 31, 32}))
        self.assertEqual(numbers(self.entries()), [11, 13, 14, 15, 31, 32])
        # Those that stay keep their ids.
        self.assertEqual({row["message_id"]: row["id"] for row in self.messages()},
                         {mid: row_id for mid, row_id in before.items()
                          if int(re.search(r"-(\d+)@", mid)[1]) not in gone})
        self.assertEqual(self.audit(), {"in_file": 33, "skipped": {"deleted": 6}})
        self.assertEqual(self.refresh().listings, {})

    def test_a_parse_does_not_index_what_thunderbird_removed(self):
        self.place("expunged", mail_capture="first_sync")
        stats = self.refresh()
        self.assertEqual((len(self.bodies()), len(self.entries())), (27, 6))
        self.assertEqual((stats.audits[FOLDER].found, stats.audits[FOLDER].skipped), (33, {"deleted": 6}))

    def test_removed_mail_and_new_mail_together(self):
        for search_time in (False, True):
            with self.subTest(search_time=search_time):
                self.db.unlink(missing_ok=True)
                self.place("expunged", mail_capture="first_sync")
                self.refresh()
                before = {row["message_id"]: row["id"] for row in self.bodies()}
                self.place("deleted_and_new")
                stats = self.refresh(deadline=time.monotonic() + 30) if search_time else self.refresh()
                self.assertEqual(stats.unrefreshed, [])
                self.assertEqual(numbers(self.bodies()),
                                 sorted(set(range(1, 44)) - {2, 5, 6, 7, 11, 12, 13, 14, 15, 20, 21, 31, 32, 33, 40}))
                self.assertEqual(numbers(self.entries()), [11, 14, 15, 31, 32])
                self.assertEqual(self.record()["listed"], 33)
                # A search indexes only the mail that was appended; the rest keeps its rows.
                self.assertEqual(stats.messages_added, 3 + search_time if search_time else 28)
                after = {row["message_id"]: row["id"] for row in self.bodies()}
                self.assertEqual({mid: after[mid] for mid in before if mid in after},
                                 {mid: row_id for mid, row_id in before.items() if mid in after})
                state = {number: (row["unread"], row["starred"])
                         for row in self.messages() for number in numbers([row])}
                self.assertEqual((state[9], state[10], state[14], state[41], state[42]),
                                 ((0, 0), (0, 1), (1, 1), (0, 0), (1, 0)))

    def test_compaction_changes_no_message(self):
        self.place("deleted_and_new")
        self.refresh()
        before = {row["message_id"]: (row["id"], row["unread"], row["starred"]) for row in self.messages()}
        self.assertEqual(self.audit(), {"in_file": 36, "skipped": {"deleted": 8}})
        self.place("compacted")
        self.refresh()
        self.assertEqual({row["message_id"]: (row["id"], row["unread"], row["starred"]) for row in self.messages()},
                         before)
        self.assertEqual(self.audit(), {"in_file": 28})
        self.assertEqual((self.record()["listed"], self.record()["header_only"]), (33, 5))

    def test_mail_moved_into_a_folder_by_thunderbird(self):
        # Thunderbird's Trash after three deletions: it copied the two messages it had, and lists the third.
        self.place("trash")
        stats = self.refresh()
        # Its summary carries the folder's Trash flag: what has no body there gets no entry.
        self.assertEqual((numbers(self.bodies()), numbers(self.entries())), ([6, 7], []))
        self.assertEqual({key: self.record()[key] for key in ("listed", "header_only", "unsettled", "left_out", "kind")},
                         {"listed": 3, "header_only": 0, "unsettled": 0, "left_out": 1, "kind": "trash"})
        self.assertEqual(stats.listings[FOLDER] | {"hidden": 0},
                         {"listed": 3, "header_only": 0, "unsettled": 0, "hidden": 0, "left_out": 1, "kind": "trash"})

    def test_a_summary_of_another_state_of_the_file_is_not_trusted(self):
        # Thunderbird compacted the folder; the summary beside it is the one from before.
        self.place("deleted_and_new", mail_capture="compacted")
        stats = self.refresh()
        self.assertEqual((len(self.bodies()), len(self.entries())), (28, 0))
        self.assertEqual(stats.listings, {})
        self.assertIsNone(self.record()["listed"])
        self.assertTrue(all(row["unread"] is None for row in self.bodies()))


class DoubtTests(ListingFixture):
    """Whatever the summary cannot prove leaves the folder indexed as it would be without one."""

    def lagging(self, count=300, **placing):
        # Thunderbird held 30,000 downloaded messages in memory when this summary of 3 was on disk.
        mail = b"".join(stored(number, mid=f"synthetic-{number}@example.test") for number in range(1000, 1000 + count))
        return self.place("lagging", mail=mail, **placing)

    def assert_untouched(self, count):
        self.assertEqual((len(self.bodies()), len(self.entries())), (count, 0))
        self.assertTrue(all(row["unread"] is None and row["starred"] is None for row in self.bodies()))

    def test_a_summary_far_behind_the_mail_file_hides_nothing(self):
        self.lagging(settled=False)
        stats = self.refresh()
        self.assert_untouched(300)
        # It lists three messages without a body whose bodies are in the file: no second entry for those.
        self.assertEqual(stats.listings[FOLDER], {"listed": 3, "header_only": 0, "unsettled": 300, "hidden": 0})
        self.assertEqual(self.audit(), {"in_file": 300})

    def test_a_copied_profile_whose_file_times_say_nothing_hides_nothing(self):
        # Copied without its file times, the summary can look like the newer file.
        self.lagging(settled=True, copied=True)
        self.refresh()
        self.assert_untouched(300)
        self.assertEqual(self.record()["unsettled"], 300)

    def test_mail_after_the_last_listed_message_stays_until_the_summary_is_the_newer_file(self):
        mail = stored(1) + stored(2) + stored(3) + stored(4)
        for placing, hidden in (({"settled": False}, {2}), ({"settled": True, "copied": True}, {2}),
                                ({"settled": True}, {2, 4})):
            with self.subTest(**placing):
                self.db.unlink(missing_ok=True)
                # Thunderbird lists 1 and 3. Message 2 lies before a listed one and is gone for certain;
                # message 4 was deleted, or arrived after the summary was written.
                self.place(mail=mail, text=summary_text(listed(mail, keep={1, 3})), **placing)
                self.refresh()
                self.assertEqual(self.subjects(self.bodies()),
                                 [f"Generated message {number}" for number in sorted({1, 2, 3, 4} - hidden)])
                self.assertEqual(self.record()["unsettled"], 2 - len(hidden))

    def test_a_transaction_thunderbird_is_still_writing_settles_nothing(self):
        mail = stored(1) + stored(2) + stored(3)
        lists_two = summary_text(listed(mail, keep={1, 2}))
        # The transaction that adds message 3 to the list, as far as Thunderbird has written it.
        adding = (b"\n@$${2{@\n{1:^80 {(k^96:c)(s=9)} [3(^88=81)(^86=6a000000)(^83=generated-3@example.test)"
                  b"(^81=Generated message 3)(^BE=%d)]}\n[1:^9F(^A1=3)]\n" % offsets(mail)[2])
        self.place(mail=mail, text=lists_two + adding)
        stats = self.refresh()
        # The file has the time of that write, and lists what it listed before: message 3 is not deleted.
        self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 2, 3)])
        self.assertEqual(stats.listings[FOLDER]["unsettled"], 1)
        self.place(text=lists_two + adding + b"@$$}2}@\n")
        stats = self.refresh()
        self.assertEqual((stats.listings[FOLDER]["unsettled"], stats.listings[FOLDER]["listed"]), (0, 3))
        self.assertEqual([(row["unread"], row["starred"]) for row in self.bodies()], [(1, 0), (1, 0), (0, 0)])

    def test_mail_left_out_by_one_listing_comes_back_when_the_next_one_lists_it(self):
        mail = stored(1) + stored(2) + stored(3)
        for search_time in (False, True):
            with self.subTest(search_time=search_time):
                self.db.unlink(missing_ok=True)
                # By every sign the last message is deleted: a finished summary, newer than the mail.
                self.place(mail=mail, text=summary_text(listed(mail, keep={1, 2})))
                self.refresh()
                self.assertEqual(len(self.bodies()), 2)
                # And yet the next summary lists it, while the mail file has not changed.
                self.place(text=summary_text(listed(mail)))
                stats = self.refresh(deadline=time.monotonic() + 30) if search_time else self.refresh()
                self.assertEqual(stats.unrefreshed, [])
                self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 2, 3)])
                self.assertEqual((self.record()["listed"], self.record()["unsettled"]), (3, 0))
                # A full refresh completes what a search left (attachment text), and then there is nothing to do.
                self.assertEqual(self.refresh().folders_indexed, int(search_time))
                self.assertEqual((self.refresh().folders_indexed, len(self.bodies())), (0, 3))

    def test_a_listed_message_the_parser_cannot_read_does_not_have_the_folder_parsed_again_and_again(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text(listed(mail)))
        real = index.parse_message

        def parse(message, **location):
            if "Generated message 2" in str(message["subject"]):
                raise ValueError("unreadable")
            return real(message, **location)
        with patch.object(index, "parse_message", parse):
            self.refresh()
            self.assertEqual(self.audit(), {"in_file": 3, "skipped": {"unparseable": 1},
                                            "skipped_at": self.audit()["skipped_at"]})
            self.place(text=summary_text(listed(mail, m1={"flags": OFFLINE | READ})))
            with patch.object(index, "_iter_messages", side_effect=AssertionError("parsed the mail file")):
                stats = self.refresh()
        self.assertEqual((list(stats.listings), [row["unread"] for row in self.bodies()]), ([FOLDER], [0, 1]))

    def test_a_summary_thunderbird_made_anew_does_not_take_the_bodies_away(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text(listed(mail, keep={1, 2})))
        self.refresh()
        before = {row["message_id"]: row["id"] for row in self.bodies()}
        # After a repair, or a deleted summary, Thunderbird lists every message afresh and has lost
        # track of what it had downloaded: no places, a newer file. Message 3 was deleted before.
        again = [{**row, "flags": READ, "token": None} for row in listed(mail, keep={1, 2})]
        for search_time in (True, False):
            self.place(text=summary_text(again))
            stats = self.refresh(deadline=time.monotonic() + 30) if search_time else self.refresh(full=True)
            self.assertEqual({row["message_id"]: row["id"] for row in self.bodies()}, before)
            self.assertEqual(self.entries(), [])
            self.assertEqual(stats.listings[FOLDER], {"listed": 2, "header_only": 0, "unsettled": 2, "hidden": 0})

    def test_a_place_no_file_can_have_makes_the_summary_unusable_and_nothing_else(self):
        mail = stored(1) + stored(2)
        self.place(mail=mail, text=summary_text(listed(mail, m2={"token": 10 ** 25})))
        self.refresh()
        self.assert_untouched(2)
        self.assertIsNone(self.record()["listed"])

    def test_an_emptied_folder(self):
        mail = stored(1) + stored(2)
        self.place(mail=mail, text=summary_text([]), settled=False)
        self.refresh()
        self.assertEqual((len(self.bodies()), self.record()["listed"], self.record()["unsettled"]), (2, 0, 2))
        # Written after the mail, the summary says that nothing is left.
        self.place(text=summary_text([]))
        self.refresh()
        self.assertEqual((self.messages(), self.record()["unsettled"]), ([], 0))
        self.assertEqual(self.audit(), {"in_file": 2, "skipped": {"deleted": 2}})

    def test_a_message_that_took_long_to_arrive_does_not_vouch_for_the_file_time(self):
        mail = stored(1) + stored(2)
        path = self.place(mail=mail, text=summary_text(listed(mail, keep={1})))
        os.utime(path, (path.stat().st_mtime + index.LAST_WRITE_SECONDS + 1,) * 2)
        self.refresh()
        self.assertEqual(len(self.bodies()), 2)

    def test_the_file_time_is_held_against_the_last_from_line_in_utc_and_in_local_time(self):
        path = self.place(mail=stored(1) + stored(2, written="Mon Dec 21 09:00:00 2026"), text=b"")
        # Thunderbird 128 and later write the time in UTC, 115 wrote local time.
        written = parsedate("Mon Dec 21 09:00:00 2026")
        utc, local = calendar.timegm(written), time.mktime(written)
        for moment, expected in ((utc, True), (utc + index.LAST_WRITE_SECONDS, True), (local + 1, True),
                                 (utc + index.LAST_WRITE_SECONDS + 1, False), (utc + 86400, False),
                                 (utc - 86400, False)):
            self.assertIs(index._written_last(path, moment), expected, moment - utc)
        path.write_bytes(stored(1) + b"From nobody at any time\n\nA line.\n")
        self.assertFalse(index._written_last(path, utc))
        path.write_bytes(b"no mail here")
        self.assertFalse(index._written_last(path, utc))
        self.assertFalse(index._written_last(path.with_name("Absent"), utc))

    def test_summaries_that_cannot_be_used(self):
        mail = stored(1) + stored(2) + stored(3)
        good = summary_text(listed(mail, keep={1, 3}))
        unusable = {
            "empty": b"", "garbage": os.urandom(2048), "cut short": good[:len(good) * 2 // 3],
            "cut inside its last row": good[:-9],
            "counts one message more than it lists": summary_text(listed(mail, keep={1, 3}), count=3),
            "never filled": (FIXTURES / "never_opened.summary").read_bytes(),
            "a place that is no message": summary_text(listed(mail, keep={1, 3}, m3={"token": offsets(mail)[2] + 1})),
            "a place past the end": summary_text(listed(mail, keep={1, 3}, m3={"token": len(mail) + 50})),
            "another message at that place": summary_text(
                listed(mail, keep={1, 3}, m3={"message_id": "generated-2@example.test"})),
        }
        for name, text in unusable.items():
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                self.place(mail=mail, text=text)
                stats = self.refresh()
                self.assert_untouched(3)
                self.assertEqual(stats.listings, {})
                self.assertEqual((self.record()["listed"], self.record()["header_only"]), (None, 0))
                # Looked at once: not again until the summary changes.
                self.assertEqual(self.refresh().folders_skipped, 3)
                self.place(text=good)
                self.refresh()
                self.assertEqual(self.subjects(self.bodies()), ["Generated message 1", "Generated message 3"])

    def test_a_summary_that_stops_being_usable_leaves_the_folder_as_it_was(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text([*listed(mail, keep={1, 3}), {"key": 9, "flags": 0, "subject": "Later",
                                                                             "message_id": "later@example.test"}]))
        self.refresh()
        before = self.messages()
        self.assertEqual((len(self.bodies()), len(self.entries())), (2, 1))
        self.place(text=b"// not what it was")
        self.refresh()
        self.assertEqual(self.messages(), before)
        self.assertEqual((self.record()["listed"], self.record()["header_only"]), (None, 1))

    def test_a_message_without_a_message_id_is_found_by_the_id_thunderbird_made_up(self):
        mail = stored(1, mid="") + stored(2) + stored(3, mid="")
        self.place(mail=mail, text=summary_text(listed(mail, keep={1, 3})))
        self.refresh()
        self.assertEqual(self.subjects(self.bodies()), ["Generated message 1", "Generated message 3"])

    def test_copies_with_one_message_id(self):
        mail = stored(1, mid="same@example.test") + stored(2, mid="same@example.test") + stored(3)
        # The first copy was deleted in Thunderbird, the second is listed, and a third is on the server only.
        self.place(mail=mail, text=summary_text([
            *listed(mail, keep={2, 3}), {"key": 7, "flags": 0, "message_id": "same@example.test", "subject": "Copy"},
            {"key": 8, "flags": 0, "message_id": "twice@example.test", "subject": "Twice"},
            {"key": 9, "flags": STARRED, "message_id": "twice@example.test", "subject": "Twice"}]))
        self.refresh()
        self.assertEqual(self.subjects(self.bodies()), ["Generated message 2", "Generated message 3"])
        # No entry without a body beside a copy that has one; two for the two that have none.
        self.assertEqual(self.subjects(self.entries()), ["Twice", "Twice"])
        self.assertEqual(sorted(row["starred"] for row in self.entries()), [0, 1])
        ids = sorted(row["id"] for row in self.entries())
        self.place(text=summary_text([*listed(mail, keep={2, 3}),
                                      {"key": 9, "flags": 0, "message_id": "twice@example.test", "subject": "Twice"}]))
        self.refresh()
        self.assertEqual([row["id"] for row in self.entries()], ids[:1])


def bare(number, **storing) -> bytes:
    """A message as Thunderbird before 128 copied one into a folder offline: no "From " line."""
    return stored(number, **storing).split(b"\n", 1)[1]


class PlaceTests(ListingFixture):
    """A listed message whose body is not where the summary says."""

    def both_ways(self, mail, text, check):
        """Index ``mail`` with ``text``, by a parse and by the listing alone after a parse; ``check`` each way."""
        for parsed in (True, False):
            with self.subTest(parsed=parsed):
                self.db.unlink(missing_ok=True)
                self.place(mail=mail, text=text if parsed else summary_text(listed(mail)))
                if not parsed:
                    self.refresh()
                    self.place(text=text)
                check(self.refresh())

    def test_a_body_thunderbird_no_longer_has_is_listed_by_its_headers_and_the_rest_of_the_list_holds(self):
        mail = stored(1) + stored(2) + stored(3) + stored(4)
        # Its place, kept from another state of the file, now lies inside message 3; 2 was deleted.
        lost = {"key": 9, "flags": OFFLINE | READ, "token": offsets(mail)[2] + 40, "message_id": "lost@example.test",
                "subject": "Lost body"}

        def check(stats):
            self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 3, 4)])
            self.assertEqual([(row["subject"], row["unread"]) for row in self.entries()], [("Lost body", 0)])
            self.assertEqual(stats.listings[FOLDER] | {"hidden": None},
                             {"listed": 4, "header_only": 1, "unsettled": 0, "hidden": None})
            self.assertEqual(self.audit()["skipped"], {"deleted": 1})
        self.both_ways(mail, summary_text([*listed(mail, keep={1, 3, 4}), lost]), check)

    def test_a_copy_of_a_message_whose_place_is_wrong_stays_wherever_it_lies(self):
        mail = stored(1) + stored(2) + stored(3) + stored(4)

        def check(stats):
            # 3 lies before a listed message and is deleted; 2 is listed, though not where the summary says.
            self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 2, 4)])
            self.assertEqual(self.entries(), [])
        self.both_ways(mail, summary_text(listed(mail, keep={1, 2, 4}, m2={"token": offsets(mail)[3] + 40})), check)

    def test_a_copy_without_an_id_the_index_can_read_stays_while_a_message_is_awaited(self):
        # Thunderbird keeps "odd@example.test" for a header without angle brackets; the index reads no id there.
        odd = stored(2, mid="odd@example.test").replace(b"<odd@example.test>", b"odd@example.test")
        mail = stored(1) + odd + stored(3, mid="") + stored(4)
        kept = lambda stats: self.assertEqual(len(self.bodies()), 4)
        self.both_ways(mail, summary_text(listed(mail, keep={1, 4}) + [
            {"key": 9, "flags": OFFLINE, "token": offsets(mail)[3] + 40, "message_id": "odd@example.test"}]), kept)
        self.both_ways(mail, summary_text(listed(mail, keep={1, 4}) + [
            {"key": 9, "flags": 0, "message_id": "md5:made-up"}]), kept)
        # Nothing awaited: both are deleted like any other.
        self.both_ways(mail, summary_text(listed(mail, keep={1, 4})), lambda stats: self.assertEqual(
            self.subjects(self.bodies()), ["Generated message 1", "Generated message 4"]))

    def test_a_message_whose_place_is_right_and_its_id_read_otherwise_stays(self):
        # Two Message-ID headers: Thunderbird may keep the second, where this index reads the first.
        twice = stored(2).replace(b"Message-ID: <generated-2@example.test>\n",
                                  b"Message-ID: <first-2@example.test>\nMessage-ID: <second-2@example.test>\n")
        mail = stored(1) + twice + stored(3) + stored(4)
        text = summary_text(listed(mail, keep={1, 2, 4}, m2={"message_id": "second-2@example.test"}))

        def check(stats):
            self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 2, 4)])
        self.both_ways(mail, text, check)

    def test_a_summary_with_a_wrong_place_is_not_taken_for_the_newer_file(self):
        mail = stored(1) + stored(2) + stored(3)
        lost = {"key": 9, "flags": OFFLINE, "token": offsets(mail)[0] + 40, "message_id": "lost@example.test"}

        def check(stats):
            # 3 was deleted, or arrived after the summary: only a summary of this very file could tell.
            self.assertEqual(len(self.bodies()), 3)
            self.assertEqual(stats.listings[FOLDER]["unsettled"], 1)
        self.both_ways(mail, summary_text([*listed(mail, keep={1, 2}), lost]), check)

    def test_the_rest_of_a_message_after_a_from_line_in_its_text_stays(self):
        # Thunderbird before 128 left such a line unescaped: the parser takes it for a message of its own.
        quoted = stored(2, body="Forwarded below.\n\nFrom the desk of the editor:\n\nThe platypus is back.")
        mail = stored(1) + quoted + stored(3) + stored(4)
        pieces = offsets(mail)
        self.assertEqual(len(pieces), 4)  # The line of text does not begin with "From - ".
        text = summary_text(listed(mail, keep={1, 2, 4}))

        def check(stats):
            self.assertEqual(len(self.bodies()), 4)
            self.assertTrue(any("platypus" in row["body"] for row in self.bodies()))
            self.assertNotIn("Generated message 3", self.subjects(self.bodies()))
        self.both_ways(mail, text, check)

    def test_a_summary_with_as_many_wrong_places_as_right_ones_is_not_used(self):
        mail = stored(1) + stored(2) + stored(3) + stored(4)
        wrong = {"token": offsets(mail)[0] + 40}
        for changes, used in (({"m2": wrong}, True), ({"m2": wrong, "m3": wrong}, False)):
            with self.subTest(wrong=len(changes)):
                self.db.unlink(missing_ok=True)
                self.place(mail=mail, text=summary_text(listed(mail, **changes)))
                stats = self.refresh()
                self.assertEqual(FOLDER in stats.listings, used)
                self.assertEqual(len(self.bodies()), 4)

    def test_mail_copied_in_without_from_lines_is_listed_by_its_headers(self):
        # Thunderbird 115 moved 1 and 2 into this folder offline; 3 to 5 came later, and 4 was deleted.
        mail = bare(1) + bare(2) + stored(3) + stored(4) + stored(5)
        copied = [{"key": 10 + number, "flags": OFFLINE | READ, "token": token, "subject": f"Generated message {number}",
                   "message_id": f"generated-{number}@example.test"}
                  for number, token in ((1, 0), (2, len(bare(1))))]

        def check(stats):
            self.assertEqual(self.subjects(self.bodies()), ["Generated message 3", "Generated message 5"])
            self.assertEqual(self.subjects(self.entries()), ["Generated message 1", "Generated message 2"])
            self.assertEqual(stats.listings[FOLDER]["unsettled"], 0)
        # Numbered by their "From " lines, 3 and 5 are the first and third.
        self.both_ways(mail, summary_text([*copied, *listed(mail, keep={1, 3})]), check)


# nsMsgFolderFlags of a Thunderbird IMAP Trash, junk folder and inbox, as their summaries keep them.
TRASH, JUNK, INBOX = 0x82114, 0x40082014, 0x8083014


class TrashAndJunkTests(ListingFixture):
    """Thunderbird's trash and junk folders: what has no body in the file gets no entry."""

    def folder(self, flags, name="Listed"):
        """A folder whose file holds 1 to 3, 2 deleted in Thunderbird, and that lists two messages with no body."""
        mail = stored(1) + stored(2) + stored(3)
        on_server = [{"key": 10 + number, "flags": STARRED, "message_id": f"server-{number}@example.test",
                      "subject": f"On the server {number}"} for number in (1, 2)]
        self.place(mail=mail, folder=name, text=summary_text(
            [*listed(mail, keep={1, 3}, m3={"flags": OFFLINE | READ}), *on_server], flags=flags))
        return f"imap.example.test-1/{name}"

    def test_a_trash_or_junk_folder_indexes_its_mail_with_a_body_and_nothing_else(self):
        for flags, kind in ((TRASH, "trash"), (JUNK, "junk")):
            with self.subTest(kind):
                self.db.unlink(missing_ok=True)
                name = self.folder(flags)
                stats = self.refresh()
                self.assertEqual(self.subjects(self.bodies(name)), ["Generated message 1", "Generated message 3"])
                self.assertEqual(self.entries(name), [])
                self.assertEqual([(row["unread"], row["starred"]) for row in self.bodies(name)], [(1, 0), (0, 0)])
                self.assertEqual(stats.listings[name], {"listed": 4, "header_only": 0, "unsettled": 0, "hidden": 0,
                                                        "left_out": 2, "kind": kind})
                self.assertEqual(self.audit(name), {"in_file": 3, "skipped": {"deleted": 1}})

    def test_any_other_folder_still_lists_mail_by_its_headers(self):
        for flags in (INBOX, None):
            with self.subTest(flags=flags):
                self.db.unlink(missing_ok=True)
                name = self.folder(flags)
                self.refresh()
                self.assertEqual(self.subjects(self.entries(name)), ["On the server 1", "On the server 2"])
                self.assertEqual((self.record(name)["left_out"], self.record(name)["kind"]), (0, None))

    def test_a_summary_without_the_folders_flags_takes_them_from_thunderbirds_folder_cache(self):
        for name, flags, entries in (("Listed", JUNK, 0), ("Spam", INBOX, 2)):
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                folder = self.folder(None, name)
                path = self.profile / "ImapMail" / "imap.example.test-1" / name
                (self.profile / "folderCache.json").write_text(json.dumps({str(path) + ".msf": {"flags": flags}}))
                self.refresh()
                self.assertEqual((len(self.bodies(folder)), len(self.entries(folder))), (2, entries))

    def test_without_the_folders_flags_the_usual_names_stand_in(self):
        for name in ("Trash", "Deleted Items", "Spam", "Junk"):
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                folder = self.folder(None, name)
                self.refresh()
                self.assertEqual((len(self.bodies(folder)), self.entries(folder)), (2, []))
        # The flags say otherwise: a folder called Spam that Thunderbird does not take for junk.
        folder = self.folder(INBOX, "Spam")
        self.refresh()
        self.assertEqual(len(self.entries(folder)), 2)

    def test_entries_an_earlier_version_made_there_are_removed(self):
        name = self.folder(TRASH)
        with patch.object(index, "_left_out", return_value=None):
            self.refresh()
        self.assertEqual(len(self.entries(name)), 2)
        # Its record has no count of mail left out: the folder is due though nothing changed.
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE folder_listing SET left_out=NULL")
        conn.commit()
        conn.close()
        with patch.object(index, "_iter_messages", side_effect=AssertionError("parsed the mail file")):
            stats = self.refresh()
        self.assertEqual((self.entries(name), len(self.bodies(name))), ([], 2))
        self.assertEqual((stats.listings[name]["hidden"], stats.listings[name]["left_out"]), (0, 2))
        self.assertEqual(self.refresh().listings, {})

    def test_an_index_from_before_the_rule_gets_it(self):
        name = self.folder(TRASH)
        with patch.object(index, "_left_out", return_value=None):
            self.refresh()
        conn = sqlite3.connect(self.db)
        conn.executescript("ALTER TABLE folder_listing DROP COLUMN left_out; ALTER TABLE folder_listing DROP COLUMN kind;")
        conn.close()
        self.refresh()
        self.assertEqual((self.entries(name), self.record(name)["kind"]), ([], "trash"))

    def test_the_folder_report_says_why_listed_mail_is_not_indexed(self):
        name = self.folder(JUNK, "Spam")
        self.refresh()
        args = cli.parser().parse_args(["folders"])
        with patch.object(server, "_background_builds", False):
            shown = cli.render(cli.dispatch(args), args).splitlines()
        at = shown.index(f"{name}: 2 indexed of 3 in the file · Thunderbird lists 4")
        self.assertEqual(shown[at + 1:at + 3], [
            "  1 not indexed: deleted in Thunderbird, in the file until the folder is compacted",
            "  2 listed and not indexed: a junk folder is not indexed by headers"])
        self.assertTrue(any(line.startswith("Mail in a trash or junk folder is indexed only if") for line in shown))
        listing = server.list_folders()["folders"]
        self.assertEqual(next(folder for folder in listing if folder["folder"] == name)["listing"],
                         {"listed": 4, "header_only": 0, "unsettled": 0, "left_out": 2, "kind": "junk"})


class EntryTests(ListingFixture):
    def test_an_entry_becomes_the_message_when_its_body_arrives(self):
        mail = stored(1) + stored(2)
        later = {"key": 3, "flags": 0, "message_id": "generated-3@example.test", "subject": "Generated message 3",
                 "sender": "Sender 3 <sender3@example.test>"}
        for search_time in (False, True):
            with self.subTest(search_time=search_time):
                self.db.unlink(missing_ok=True)
                self.place(mail=mail, text=summary_text([*listed(mail), later]))
                self.refresh()
                (entry,) = self.entries()
                self.assertEqual((entry["body"], entry["subject"]), ("", "Generated message 3"))
                grown = mail + stored(3, written="Mon Dec 21 09:00:00 2026")
                self.place(mail=grown, text=summary_text(listed(grown, m3={"flags": OFFLINE | READ | STARRED})))
                self.refresh(deadline=time.monotonic() + 30) if search_time else self.refresh()
                self.assertEqual(self.entries(), [])
                third = next(row for row in self.bodies() if row["subject"] == "Generated message 3")
                self.assertEqual((third["id"], third["body"].strip(), third["body_truncated"]),
                                 (entry["id"], "Generated body 3 wombat.", 0))
                self.assertEqual((third["unread"], third["starred"]), (0, 1))
                self.assertEqual(len(self.messages()), 3)

    def test_a_body_that_arrived_before_the_summary_says_so_is_not_listed_twice(self):
        mail = stored(1) + stored(2)
        later = {"key": 3, "flags": 0, "message_id": "generated-3@example.test", "subject": "Generated message 3"}
        self.place(mail=mail, text=summary_text([*listed(mail), later]))
        self.refresh()
        (entry,) = self.entries()
        # The body is in the file; the summary is the one from before.
        self.place(mail=mail + stored(3, written="Mon Dec 21 09:00:00 2026"), settled=False)
        self.refresh()
        self.assertEqual((len(self.bodies()), self.entries()), (3, []))
        third = next(row for row in self.bodies() if row["subject"] == "Generated message 3")
        self.assertEqual((third["id"], third["unread"]), (entry["id"], None))
        self.assertEqual(self.record()["unsettled"], 1)

    def test_an_entry_goes_when_thunderbird_no_longer_lists_the_message(self):
        mail = stored(1)
        self.place(mail=mail, text=summary_text([*listed(mail), {"key": 5, "flags": 0, "subject": "Elsewhere",
                                                                 "message_id": "elsewhere@example.test"}]))
        self.refresh()
        self.assertEqual(len(self.entries()), 1)
        self.place(text=summary_text(listed(mail)))
        stats = self.refresh()
        self.assertEqual((self.entries(), stats.listings[FOLDER]["header_only"]), ([], 0))

    def test_entries_are_not_made_again_by_every_refresh(self):
        self.place("first_sync")
        self.refresh()
        before = {row["id"]: row for row in self.messages()}
        conn = sqlite3.connect(self.db)
        revision = conn.execute("SELECT value FROM index_meta WHERE key='revision'").fetchone()[0]
        conn.close()
        # Thunderbird writes its summary again without a change to any message.
        text = (FIXTURES / "first_sync.summary").read_bytes()
        self.place(text=text + b"\n@$${99{@\n@$$}99}@\n")
        self.assertEqual(self.refresh().listings[FOLDER]["hidden"], 0)
        self.assertEqual({row["id"]: row for row in self.messages()}, before)
        conn = sqlite3.connect(self.db)
        self.assertEqual(conn.execute("SELECT value FROM index_meta WHERE key='revision'").fetchone()[0], revision)
        conn.close()

    def test_a_full_rebuild_without_a_usable_summary_drops_entries(self):
        mail = stored(1)
        self.place(mail=mail, text=summary_text([*listed(mail), {"key": 5, "flags": 0, "subject": "Elsewhere"}]))
        self.refresh()
        self.place(text=b"")
        self.refresh()
        self.assertEqual(len(self.entries()), 1)
        self.refresh(full=True)
        self.assertEqual((len(self.bodies()), self.entries()), (1, []))


class RefreshTests(ListingFixture):
    def test_a_flag_change_is_picked_up_without_a_parse(self):
        mail = stored(1) + stored(2)
        self.place(mail=mail, text=summary_text(listed(mail)))
        self.refresh()
        self.assertEqual([(row["unread"], row["starred"]) for row in self.bodies()], [(1, 0), (1, 0)])
        self.place(text=summary_text(listed(mail, m1={"flags": OFFLINE | READ}, m2={"flags": OFFLINE | STARRED})))
        with patch.object(index, "_iter_messages", side_effect=AssertionError("parsed the mail file")):
            stats = self.refresh()
        self.assertEqual([(row["unread"], row["starred"]) for row in self.bodies()], [(0, 0), (1, 1)])
        self.assertEqual((stats.folders_indexed, stats.state_refreshed, list(stats.listings)), (0, 0, [FOLDER]))

    def test_a_search_applies_a_summary_that_changed_since(self):
        self.place("first_sync")
        self.refresh()
        self.assertTrue(freshness.check(folder="Listed")["current"])
        self.place("expunged", mail_capture=False)
        with patch.object(index, "_iter_messages", side_effect=AssertionError("parsed the mail file")):
            outcome = freshness.check(folder="Listed")
        self.assertEqual((outcome["current"], outcome.get("refreshed")), (True, 1))
        self.assertEqual(len(self.bodies()), 27)
        again = freshness.check(folder="Listed")
        self.assertEqual((again["current"], "refreshed" in again), (True, False))

    def test_a_summary_too_large_for_a_search_waits_and_new_mail_is_indexed_all_the_same(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text(listed(mail)))
        self.refresh()
        grown = mail + stored(4, written="Mon Dec 21 09:00:00 2026")
        self.place(mail=grown, text=summary_text(listed(grown, keep={1, 3, 4})))
        with patch.object(index, "SEARCH_SUMMARY_BYTES_PER_SECOND", 1):
            stats = self.refresh(deadline=time.monotonic() + 30)
            self.assertEqual((stats.too_large, stats.unrefreshed, stats.listings), ([FOLDER], [], {}))
            self.assertEqual(len(self.bodies()), 4)
            outcome = freshness.check(folder="Listed")
            self.assertEqual(outcome["stale"], {"count": 1, "folders": [FOLDER], "reason": "needs_background_refresh"})
            # With nothing to parse the pass that is left is the summary alone, and it waits as well.
            stats = self.refresh(deadline=time.monotonic() + 30)
            self.assertEqual((stats.too_large, stats.unrefreshed), ([FOLDER], [FOLDER]))
        self.refresh()
        self.assertEqual(self.subjects(self.bodies()), [f"Generated message {number}" for number in (1, 3, 4)])

    def test_new_mail_is_found_by_a_search_after_the_last_messages_were_hidden(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text(listed(mail)))
        self.refresh()
        # The last two are deleted: the message a tail refresh started from is gone.
        self.place(text=summary_text(listed(mail, keep={1})))
        self.refresh(deadline=time.monotonic() + 30)
        self.assertEqual(self.subjects(self.bodies()), ["Generated message 1"])
        grown = mail + stored(4, written="Mon Dec 21 09:00:00 2026")
        self.place(mail=grown, text=summary_text(listed(grown, keep={1, 4})))
        with patch.object(index, "SEARCH_PARSE_BYTES_PER_SECOND", 0):  # Nothing but a tail refresh fits.
            stats = self.refresh(deadline=time.monotonic() + 30)
        self.assertEqual((stats.unrefreshed, stats.too_large), ([], []))
        self.assertEqual(self.subjects(self.bodies()), ["Generated message 1", "Generated message 4"])

    def test_a_folder_of_another_kind_of_account_is_left_alone(self):
        local = self.profile / "Mail" / "Local Folders" / "Saved"
        mail = local.read_bytes()
        # Even a summary that lists nothing and is the newer file.
        summary.summary_path(local).write_bytes(summary_text([]))
        os.utime(summary.summary_path(local), (local.stat().st_mtime + 60,) * 2)
        stats = self.refresh()
        self.assertEqual(len(self.messages("Local Folders/Saved")), 4)
        self.assertEqual((stats.listings, self.record("Local Folders/Saved")), ({}, None))
        self.assertEqual(mail, local.read_bytes())
        folders = {folder.name: folder for folder in index.discover_folders(self.profile)}
        self.assertIsNone(folders["Local Folders/Saved"].summary)
        self.assertIsNotNone(folders["imap.example.test-1/INBOX"].summary)

    def test_an_index_of_the_version_before_takes_the_listing_on(self):
        self.place("expunged", mail_capture="first_sync")
        with patch.object(index, "folder_listing", return_value=None):
            self.refresh()
        conn = sqlite3.connect(self.db)
        # As 0.7.2 left it: every message of the file, no record of a listing, no index for one.
        conn.executescript("DROP TABLE folder_listing; DROP INDEX idx_emails_listing;")
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 6)
        ids = dict(conn.execute("SELECT message_id, id FROM emails WHERE folder=?", (FOLDER,)))
        conn.close()
        self.assertEqual(len(ids), 33)
        outcome = freshness.check(folder="Listed")
        self.assertEqual((outcome["current"], outcome["refreshed"]), (True, 1))
        self.assertEqual((len(self.bodies()), len(self.entries())), (27, 6))
        self.assertTrue(all(ids[row["message_id"]] == row["id"] for row in self.bodies()))

    def test_a_folder_parsed_again_by_the_version_before_gets_its_listing_back(self):
        self.place("expunged", mail_capture="first_sync")
        self.refresh()
        # What 0.7.2 does on `reindex --full`: every message of the file, state unknown, entries gone.
        with patch.object(index, "folder_listing", return_value=None), \
                patch.object(index, "_record_listing"), patch.object(index, "time", wraps=time) as clock:
            clock.time.return_value = time.time() + 5
            self.refresh(full=True)
        self.assertEqual((len(self.bodies()), len(self.entries())), (33, 0))
        self.refresh()
        self.assertEqual((len(self.bodies()), len(self.entries())), (27, 6))


class ToolTests(ListingFixture):
    """What the tools make of state from the listing and of entries without a body."""

    def test_search_by_state_covers_imap_folders_that_have_a_listing(self):
        self.place("first_sync")
        self.refresh()
        result = self.find(starred=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<both@example.test>", "<starred@example.test>",
                                              "<synthetic-003@example.test>"])
        self.assertEqual([(row["unread"], row["starred"]) for row in result["results"]
                          if "synthetic" in row["message_id"]], [(True, True)])
        state = result["diagnostics"]["state"]
        # The fixture's other IMAP folder has an empty summary: it alone is left out, and named as a part.
        self.assertTrue(state["notice"].startswith("Not searched: 1 folder(s) of account1. "), state["notice"])
        self.assertIn("search_live_email(starred=True)", state["notice"])
        self.assertEqual((state["excluded_accounts"], state["excluded_messages"], state["searched_messages"]),
                         (["account1"], 2, 44))
        scoped = self.find(unread=True, folder="Listed", deduplicate_threads=False, limit=100)
        self.assertNotIn("notice", scoped)
        self.assertNotIn("error", scoped)
        # 40 listed, nine of them read; mail without a body is found by its state as well.
        self.assertEqual(scoped["count"], 31)
        self.assertIn("<synthetic-014@example.test>", self.found(scoped))
        args = cli.parser().parse_args(["search", "--starred", "--keyword", "--folder", "Listed"])
        self.assertTrue(cli.render(cli.dispatch(args), args).startswith("1 matches"))

    def test_a_summary_change_alone_reaches_a_search_by_state(self):
        mail = stored(1) + stored(2)
        self.place(mail=mail, text=summary_text(listed(mail)))
        self.refresh()
        self.assertEqual(self.find(starred=True, folder="Listed")["count"], 0)
        self.place(text=summary_text(listed(mail, m2={"flags": OFFLINE | STARRED})))
        result = self.find(starred=True, folder="Listed")
        self.assertEqual(self.found(result), ["<generated-2@example.test>"])
        self.assertTrue(result["freshness"]["current"])

    def test_mail_not_in_the_summary_yet_is_left_out_of_a_search_by_state_and_counted(self):
        mail = stored(1) + stored(2) + stored(3)
        self.place(mail=mail, text=summary_text(listed(mail, keep={1})), settled=False)
        self.refresh()
        result = self.find(unread=True, folder="Listed", deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<generated-1@example.test>"])
        state = result["diagnostics"]["state"]
        self.assertEqual((state["searched_messages"], state["unknown_messages"]), (1, 2))
        self.assertIn("2 are in IMAP folders and not in Thunderbird's own list of them", state["note"])
        # Without the filter all three are found, as ever.
        self.assertEqual(self.find("wombat", folder="Listed", deduplicate_threads=False)["count"], 3)

    def test_mail_without_a_body_is_found_by_its_headers_and_says_so(self):
        self.place("first_sync")
        self.refresh()
        result = self.find("synthetic 011", folder="Listed")
        (row,) = result["results"]
        # The snippet shows where the words were found: in the subject, since there is no body.
        self.assertEqual((row["subject"], row["from"], row["date"], row["snippet"]),
                         ("Synthetic message 011 about topic-4", "Sender 11 <sender11@example.test>", "2026-05-29",
                          "»Synthetic« message »011« about topic-4"))
        self.assertIs(row["body_downloaded"], False)
        self.assertEqual(self.found(self.find(sender="sender12@example.test")), ["<synthetic-012@example.test>"])
        self.assertEqual(self.found(self.find(recipient="copy13@example.test")), ["<synthetic-013@example.test>"])
        # Messages 28 to 40 are of that day; 31 and 32 have no body.
        of_the_day = self.find(folder="Listed", since="2026-05-30", until="2026-05-30", limit=100)
        self.assertEqual((of_the_day["count"], sum(row.get("body_downloaded") is False for row in of_the_day["results"])),
                         (13, 2))
        # A message with its body does not carry the mark, and words of a body find no entry without one.
        self.assertNotIn("body_downloaded", self.find("synthetic 010", folder="Listed")["results"][0])
        self.assertEqual(self.found(self.find('"body-token-011"')), [])
        args = cli.parser().parse_args(["search", "synthetic", "011", "--keyword", "--folder", "Listed"])
        rendered = cli.render(cli.dispatch(args), args)
        self.assertIn("\n  Headers only: Thunderbird has not downloaded this message's body\n", rendered)
        self.assertEqual(rendered.count("Headers only"), 1)

    def test_reading_mail_without_a_body_says_what_is_missing(self):
        self.place("first_sync")
        self.refresh()
        entry = next(row for row in self.entries() if "synthetic-011@" in row["message_id"])
        message = server.get_email(id=entry["id"])
        self.assertEqual((message["body"], message["body_truncated"], message["body_downloaded"]), ("", False, False))
        self.assertIn("has not downloaded its body", message["notice"])
        self.assertEqual((message["subject"], message["to"], message["cc"]),
                         ("Synthetic message 011 about topic-4", "Reader <reader@example.test>",
                          "Copy 11 <copy11@example.test>"))
        args = cli.parser().parse_args(["read", str(entry["id"])])
        rendered = cli.render(cli.dispatch(args), args)
        self.assertIn("[Thunderbird lists this message but has not downloaded its body", rendered)
        self.assertNotIn("Body truncated", rendered)
        # The summary keeps no Reply-To: a reply could go to the wrong address.
        with self.assertRaisesRegex(ValueError, "reply headers are unavailable"):
            server.draft_reply(reference=message["reference"], body="Thanks")
        for read in (lambda: messages.export_email(entry["id"], self.root / "out.eml"),
                     lambda: messages.list_attachments(entry["id"])):
            with self.assertRaisesRegex(LookupError, "has not downloaded its body"):
                read()
        self.assertFalse((self.root / "out.eml").exists())
        thread = server.get_thread(reference=message["reference"], include_bodies=True)["messages"]
        self.assertEqual([(item["body"], item["body_truncated"], item["body_downloaded"]) for item in thread],
                         [("", False, False)])
        # A message with its body reads as before.
        whole = server.get_email(id=self.bodies()[0]["id"])
        self.assertNotIn("body_downloaded", whole)
        self.assertNotIn("notice", whole)

    def test_a_copy_with_its_body_stands_for_the_message(self):
        mail = stored(1)
        entry = {"key": 3, "flags": 0, "message_id": "generated-3@example.test", "subject": "Generated message 3",
                 "sender": "Sender 3 <sender3@example.test>"}
        self.place(mail=mail, text=summary_text([*listed(mail), entry]))
        self.refresh()
        # Indexed after the entry, so with a higher id: the same message, with its body, in another folder.
        other = stored(3)
        self.place(mail=other, text=summary_text([{**listed(other)[0], "key": 3}]), folder="Archive")
        self.refresh()
        self.assertEqual(len(self.entries()), 1)
        reference = "thunderbird://message/mid%3A%3Cgenerated-3%40example.test%3E"
        message = server.get_email(reference=reference)
        self.assertEqual((message["folder"], message["body"].strip()),
                         ("imap.example.test-1/Archive", "Generated body 3 wombat."))
        self.assertEqual(message["copies"], ["imap.example.test-1/Archive", FOLDER])
        (row,) = self.find('"generated message 3"')["results"]
        self.assertEqual(row["folder_path"], "imap.example.test-1/Archive")
        self.assertNotIn("body_downloaded", row)
        (item,) = server.get_thread(reference=reference)["messages"]
        self.assertNotIn("body_downloaded", item)
        self.assertEqual(messages.export_email(reference, self.root / "out.eml")["reference"], reference)

        embedded = {}

        class Model:
            def embed(self, documents, batch_size=64):
                embedded.update(dict.fromkeys(documents))
                return [np.array([1, 0], dtype=np.float32) for _ in documents]
        with patch.object(search, "_embedder", return_value=Model()):
            search.embed_missing(progress=None, db_path=self.db)
            self.assertEqual(len([doc for doc in embedded if "Generated message 3" in doc]), 1)
            self.assertTrue(any("Generated body 3 wombat" in doc for doc in embedded))
            # Nothing is left to do, also not for the entry that has no body.
            self.assertEqual(search.embed_missing(progress=None, db_path=self.db), 0)


class ReportTests(ListingFixture):
    """What `tbmail folders`, `tbmail reindex`, list_folders and the status say of such a folder."""

    LISTED = FOLDER
    INBOX = "imap.example.test-1/INBOX"

    def setUp(self):
        super().setUp()
        # The shape of the report that started this: 42 messages in the file, 8 of them deleted in
        # Thunderbird, and 9 more that Thunderbird lists and has not downloaded.
        self.mail = b"".join(stored(number) for number in range(1, 43))
        self.deleted = {2, 5, 8, 13, 21, 30, 34, 40}
        self.on_server = [{"key": 100 + number, "flags": 0, "message_id": f"server-{number}@example.test",
                           "subject": f"On the server {number}"} for number in range(9)]
        self.place(mail=self.mail, text=self.summary())
        # Thunderbird's own counts, which is all there is to go by for the folder without a usable list.
        cache = {str(self.profile / "ImapMail/imap.example.test-1" / name) + ".msf": {"totalMsgs": count}
                 for name, count in (("Listed", 43), ("INBOX", 3))}
        (self.profile / "folderCache.json").write_text(json.dumps(cache), encoding="utf-8")
        os.utime(self.profile / "folderCache.json", (time.time() + 3600,) * 2)

    def summary(self, deleted=None):
        return summary_text([*listed(self.mail, keep=set(range(1, 43)) - (deleted or self.deleted)), *self.on_server])

    def shown(self, command):
        args = cli.parser().parse_args([command])
        with patch.object(server, "_background_builds", False):
            return cli.render(cli.dispatch(args), args).splitlines()

    def test_folders_say_what_is_deleted_and_what_has_no_body(self):
        self.refresh()
        shown = self.shown("folders")
        self.assertEqual(shown[0], "3 folders, 49 messages indexed (9 of them by headers only)")
        at = shown.index(f"{self.LISTED}: 34 indexed of 42 in the file · 9 more listed by headers only "
                         "(body not downloaded) · Thunderbird lists 43")
        self.assertEqual(shown[at + 1],
                         "  8 not indexed: deleted in Thunderbird, in the file until the folder is compacted")
        # Not the net figure, which hid eight deletions behind "1 more".
        self.assertFalse(any("more:" in line or "fewer:" in line for line in shown[at:at + 2]))
        # The folder whose summary cannot be read is reported as before, from Thunderbird's count alone.
        self.assertIn(f"{self.INBOX}: 2 indexed of 2 in the file · Thunderbird lists 3 "
                      "(1 more: not downloaded for offline use)", shown)
        self.assertEqual(sum(line.startswith("Mail listed by headers only is on the server") for line in shown), 1)
        self.assertFalse(any("does not account for" in line for line in shown))
        entry = next(row for row in server.list_folders()["folders"] if row["folder"] == self.LISTED)
        self.assertEqual({key: entry.get(key) for key in ("messages", "in_file", "skipped", "listing", "thunderbird",
                                                           "cause")},
                         {"messages": 43, "in_file": 42, "skipped": {"deleted": 8}, "thunderbird": None, "cause": None,
                          "listing": {"listed": 43, "header_only": 9, "unsettled": 0}})

    def test_reindex_reports_a_folder_it_parsed_and_one_whose_list_alone_changed(self):
        shown = self.shown("reindex")
        self.assertIn(f"{self.LISTED}: 34 indexed of 42 in the file · 9 more listed by headers only "
                      "(body not downloaded) · Thunderbird lists 43", shown)
        self.assertNotIn("applied without a parse", shown[0])
        # Two more are deleted in Thunderbird and one of the nine is downloaded elsewhere and gone.
        self.on_server.pop()
        self.place(text=self.summary(self.deleted | {3, 4}))
        shown = self.shown("reindex")
        self.assertRegex(shown[0], r"^Parsed 0 folder\(s\) \(0 messages\) in .*; 2 unchanged; "
                                   r"Thunderbird's list of messages applied without a parse in 1$")
        at = shown.index(f"{self.LISTED}: 32 indexed of 42 in the file · 8 more listed by headers only "
                         "(body not downloaded) · Thunderbird lists 40")
        self.assertEqual(shown[at + 1], "  10 not indexed: deleted in Thunderbird, in the file until the folder is "
                                        "compacted (2 of them left the index now)")
        with patch.object(server, "_background_builds", False):
            self.assertNotIn("folders", server.reindex())

    def test_mail_the_list_does_not_account_for_is_said_to_be_so(self):
        # A summary older than the mail file: the last two messages may be new, or deleted.
        self.place(text=summary_text(listed(self.mail, keep=set(range(1, 41)))), settled=False)
        self.refresh()
        shown = self.shown("folders")
        at = shown.index(f"{self.LISTED}: 42 indexed of 42 in the file · Thunderbird lists 40")
        self.assertEqual(shown[at + 1], "  2 indexed that Thunderbird's list does not account for")
        self.assertEqual(sum(line.startswith("Mail that Thunderbird's list does not account for") for line in shown), 1)

    def test_status_counts_what_the_lists_hid_and_what_has_no_body(self):
        self.refresh()
        report = server.mail_status()["index"]
        self.assertEqual(report["thunderbird_listing"], {"folders": 1, "header_only": 9, "unsettled": 0, "left_out": 0})
        self.assertEqual(report["skipped_messages"]["deleted"], 8)
        # Compared by count are only the folders that have no list to go by.
        self.assertEqual(report["thunderbird_counts"]["folders_compared"], 1)
        self.assertEqual([entry["folder"] for entry in report["thunderbird_counts"]["largest_differences"]],
                         [self.INBOX])
        self.assertEqual(report["bodies_truncated"], 0)

    def test_a_search_is_not_told_of_deleted_mail_that_is_no_longer_indexed(self):
        self.refresh()
        result = self.find("wombat", folder="Listed")
        self.assertEqual(result["count"], 20)
        self.assertNotIn("uncompacted", result["diagnostics"])


if __name__ == "__main__":
    import unittest
    unittest.main()
