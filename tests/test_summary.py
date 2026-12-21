"""Thunderbird's folder summaries: what the reader takes from them and what it refuses.

The files in tests/fixtures/summary were written by Thunderbird 140 for a
scratch profile against a throwaway local IMAP server that held generated
mail only: ``<name>.summary`` is a folder's .msf and ``<name>.mail`` its mbox.
"""

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import summary

FIXTURES = Path(__file__).parent / "fixtures" / "summary"
READ, STARRED, HAS_RE, OFFLINE = 0x1, 0x4, 0x10, 0x80

_HEAD = (b'// <!-- <mdb:mork:z v="1.4"/> -->\n< <(a=c)> // (f=iso-8859-1)\n'
         b"  (80=ns:msg:db:row:scope:msgs:all)(81=subject)(82=sender)(83=message-id)(84=references)\n"
         b"  (85=recipients)(86=date)(88=flags)(8C=ccList)(96=ns:msg:db:table:kind:msgs)(9C=msgOffset)\n"
         b"  (9F=ns:msg:db:row:scope:dbfolderinfo:all)(A0=ns:msg:db:table:kind:dbfolderinfo)(A1=numMsgs)\n"
         b"  (BE=storeToken)>\n")
_COLUMNS = {"subject": b"81", "sender": b"82", "message_id": b"83", "references": b"84", "recipients": b"85",
            "cc": b"8C"}


def _value(text: str) -> bytes:
    return b"".join(b"\\" + bytes([byte]) if byte in b"\\)$" else bytes([byte]) if 32 <= byte < 127
                    else b"$%02X" % byte for byte in text.encode())


def summary_text(messages, count=None, legacy=False, flags=None) -> bytes:
    """A small summary in Thunderbird's format that lists ``messages``, each a dict of Listed fields.

    ``count`` is the message count the folder's own row gives, the true one
    by default; ``legacy`` gives a body's place the way summaries from before
    Thunderbird 115 do; ``flags`` are the folder's own, which the row then
    gives as well.
    """
    rows = []
    for message in messages:
        cells = b"(^88=%x)(^86=%x)" % (message.get("flags", 0), message.get("date_ts", 0x6a000000))
        for name, column in _COLUMNS.items():
            if name in message:
                cells += b"(^" + column + b"=" + _value(message[name]) + b")"
        if message.get("token") is not None:
            cells += b"(^9C=%x)" % message["token"] if legacy else b"(^BE=%d)" % message["token"]
        rows.append(b"  [%X%s]\n" % (message["key"], cells))
    return (_HEAD + b"{1:^80 {(k^96:c)(s=9)} \n" + b"".join(rows) + b"}\n"
            + b"{1:^9F {(k^A0:c)(s=9)} \n  [1(^A1=%x)%s]}\n" % (len(rows) if count is None else count,
                                                               b"" if flags is None else b"(flags=%x)" % flags))


class SummaryFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.mail = self.directory / "INBOX"
        with summary._cache_lock:
            summary._cache.clear()

    def place(self, name=None, text=None):
        """Put a captured summary, or ``text``, beside the folder's mail file and read it."""
        target = summary.summary_path(self.mail)
        target.write_bytes((FIXTURES / f"{name}.summary").read_bytes() if text is None else text)
        # Two summaries written within one tick of the file system's clock can have one size and time.
        self.written = getattr(self, "written", 1_790_000_000) + 1
        os.utime(target, (self.written, self.written))
        return summary.folder_listing(self.mail)


class CapturedSummaryTests(SummaryFixture):
    def test_fixtures_hold_generated_mail_only(self):
        for path in sorted(FIXTURES.iterdir()):
            data = path.read_bytes()
            domains = set(re.findall(rb"@([A-Za-z0-9.-]+\.[A-Za-z]+)", data))
            # mozilla.org is in the name of one of Thunderbird's own columns.
            self.assertLessEqual(domains, {b"example.test", b"mozilla.org"}, path.name)
            self.assertNotIn(b"/home/", data, path.name)

    def test_lists_each_message_with_its_place_in_the_mail_file(self):
        listing = self.place("first_sync")
        mail = (FIXTURES / "first_sync.mail").read_bytes()
        self.assertEqual(len(listing.messages), 40)
        placed = [message for message in listing.messages if message.token is not None]
        self.assertEqual(len(placed), 33)
        for message in placed:
            self.assertTrue(mail.startswith(b"From ", message.token))
            headers = mail[message.token:mail.index(b"\r\n\r\n", message.token)]
            self.assertIn(b"Message-ID: <" + message.message_id.encode() + b">", headers)
        # The seven large messages were left on the server: listed, no body in the file.
        self.assertEqual([message.key for message in listing.messages if message.token is None],
                         [11, 12, 13, 14, 15, 31, 32])
        self.assertEqual((listing.size, listing.mtime), (28343, self.written))

    def test_headers_and_flags_are_those_thunderbird_shows(self):
        listed = {message.key: message for message in self.place("first_sync").messages}
        first = listed[1]
        self.assertEqual((first.sender, first.recipients, first.cc, first.message_id),
                         ("Sender 1 <sender1@example.test>", "Reader <reader@example.test>",
                          "Copy 1 <copy1@example.test>", "synthetic-001@example.test"))
        self.assertEqual(first.date_ts, 1780003600)
        self.assertEqual((first.unread, first.starred), (0, 0))
        self.assertEqual((listed[2].unread, listed[2].starred), (1, 0))
        self.assertEqual((listed[3].unread, listed[3].starred), (1, 1))
        # Encoded words are kept as received and read on demand.
        self.assertTrue(listed[7].subject.startswith("=?UTF-8?B?"))
        self.assertEqual(summary.subject(listed[7]), "Reunión sintética con ñ y €")
        # Thunderbird stores a reply's subject without its "Re: " and flags the message.
        self.assertEqual(listed[9].subject, "Synthetic message 008 about topic-1")
        self.assertEqual(summary.subject(listed[9]), "Re: Synthetic message 008 about topic-1")

    def test_a_message_removed_from_the_folder_is_not_listed_though_its_row_lingers(self):
        text = (FIXTURES / "expunged.summary").read_bytes()
        # Thunderbird wrote to the row of message 2 again after taking it out of the folder.
        self.assertIn(b"[2:^80(", text[text.index(b"@$${"):])
        listing = self.place("expunged")
        self.assertEqual(len(listing.messages), 33)
        self.assertFalse({2, 5, 12, 20, 21, 33, 40} & {message.key for message in listing.messages})

    def test_later_transactions_change_flags_and_add_mail(self):
        listed = {message.key: message for message in self.place("deleted_and_new").messages}
        self.assertEqual(len(listed), 33)
        self.assertEqual((listed[10].unread, listed[10].starred), (0, 1))
        self.assertEqual((listed[14].starred, listed[14].token), (1, None))
        self.assertEqual({41, 42, 43} - set(listed), set())
        self.assertNotIn(6, listed)

    def test_compaction_gives_every_body_a_new_place(self):
        before = {message.key: message.token for message in self.place("deleted_and_new").messages}
        after = {message.key: message.token for message in self.place("compacted").messages}
        self.assertEqual(set(before), set(after))
        self.assertNotEqual(before[41], after[41])
        mail = (FIXTURES / "compacted.mail").read_bytes()
        self.assertTrue(all(mail.startswith(b"From ", token) for token in after.values() if token is not None))

    def test_a_folder_thunderbird_never_opened_has_no_listing(self):
        self.assertIsNone(self.place("never_opened"))

    def test_every_prefix_is_refused_or_a_state_thunderbird_committed(self):
        text = (FIXTURES / "deleted_and_new.summary").read_bytes()

        def state(data):
            return frozenset((message.key, message.flags, message.token) for message in summary._read(data)[0])
        committed = {state(text), state(text[:text.index(b"@$${")])}
        committed.update(state(text[:match.end()]) for match in re.finditer(rb"@\$\$\}[0-9A-F]+\}@", text))
        accepted = 0
        for cut in range(0, len(text), 23):
            try:
                found = state(text[:cut])
            except ValueError:
                continue
            accepted += 1
            self.assertIn(found, committed, f"cut at byte {cut}")
        self.assertGreater(accepted, 100)


class WrittenSummaryTests(SummaryFixture):
    def test_a_written_summary_reads_back(self):
        listing = self.place(text=summary_text([
            {"key": 7, "flags": OFFLINE | READ, "token": 0, "message_id": "one@example.test",
             "subject": "Budget (draft) $5 \\ née", "sender": "Sender <sender@example.test>"},
            {"key": 9, "flags": STARRED, "message_id": "two@example.test"}]))
        first, second = listing.messages
        self.assertEqual((first.key, first.token, first.subject, first.unread), (7, 0, "Budget (draft) $5 \\ née", 0))
        self.assertEqual((second.key, second.token, second.starred, second.unread), (9, None, 1, 1))

    def test_the_folders_own_flags_are_read(self):
        self.assertEqual(self.place(text=summary_text([], flags=0x40082014)).folder_flags, 0x40082014)
        self.assertIsNone(self.place(text=summary_text([])).folder_flags)
        # Captured from Thunderbird: its Trash, and an inbox.
        self.assertEqual(self.place("trash").folder_flags & 0x100, 0x100)
        self.assertEqual(self.place("first_sync").folder_flags & 0x40000100, 0)

    def test_an_emptied_folder_lists_nothing(self):
        self.assertEqual(self.place(text=summary_text([])).messages, ())

    def test_a_summary_from_before_store_tokens_gives_the_offset_it_has(self):
        listing = self.place(text=summary_text([{"key": 1, "flags": OFFLINE, "token": 4096}], legacy=True))
        self.assertEqual(listing.messages[0].token, 4096)

    def test_a_message_count_that_is_not_the_tables_gives_no_listing(self):
        messages = [{"key": 1, "flags": OFFLINE, "token": 0}, {"key": 2, "flags": 0}]
        self.assertIsNotNone(self.place(text=summary_text(messages)))
        self.assertIsNone(self.place(text=summary_text(messages, count=3)))
        self.assertIsNone(self.place(text=summary_text(messages, count=1)))

    def test_a_downloaded_message_without_a_place_gives_no_listing(self):
        self.assertIsNone(self.place(text=summary_text([{"key": 1, "flags": OFFLINE}])))

    def test_what_is_not_a_summary_gives_no_listing(self):
        whole = summary_text([{"key": 1, "flags": 0}])
        for text in (b"", b"not a summary at all", whole[1:], whole[:-2], whole.replace(b"[1(^88", b"[1(^88("),
                     whole.replace(b"[1(^88=0)", b"[1(^88=0)x"),
                     whole + b"@$${2{@\n[1:^80(^88=1)]\n@$$}~~}@\n", whole + b"@$${2{@\n[1:^80(^88=1)]\n@$$}3}@\n",
                     os.urandom(4096)):
            self.assertIsNone(self.place(text=text), text[:60])
        self.assertIsNone(summary.folder_listing(self.directory / "Absent"))
        summary.summary_path(self.directory / "Directory").mkdir()
        self.assertIsNone(summary.folder_listing(self.directory / "Directory"))

    def test_a_transaction_still_being_written_has_not_happened(self):
        whole = summary_text([{"key": 1, "flags": 0}])
        listing = self.place(text=whole + b"\n@$${2{@\n[1:^80(^88=1)]\n")
        # The list is the one from before, and says that it is not the file's latest word.
        self.assertEqual((listing.messages[0].unread, listing.complete), (1, False))
        listing = self.place(text=whole + b"\n@$${2{@\n[1:^80(^88=1)]\n@$$}2}@\n")
        self.assertEqual((listing.messages[0].unread, listing.complete), (0, True))

    def test_values_with_ids_larger_than_the_file_are_read(self):
        # Thunderbird keeps the ids of a file it rewrites: a small summary of a busy folder has large ones.
        whole = summary_text([{"key": 1, "flags": 0}])
        far = whole.replace(b"{1:^80", b"<(7FFF0=far@example.test)(80000=Far away)>\n{1:^80", 1)
        listing = self.place(text=far.replace(b"[1(^88=0)", b"[1(^88=0)(^83^7FFF0)(^81^80000)", 1))
        self.assertGreater(0x7FFF0, len(far))
        first = listing.messages[0]
        self.assertEqual((first.message_id, first.subject), ("far@example.test", "Far away"))
        self.assertIsNone(self.place(text=far.replace(b"[1(^88=0)", b"[1(^88=0)(^83^7FFF1)", 1)))

    def test_bytes_lost_between_transactions_are_passed_over_if_no_change_to_the_list_fits_in_them(self):
        whole = summary_text([{"key": 1, "flags": 0}, {"key": 2, "flags": 0}])
        later = b"\n@$${3{@\n[1:^80(^88=5)]\n@$$}3}@\n"
        # An empty transaction that never reached the disk: Thunderbird went on writing after it.
        lost = b"\n@$${2{@\n@$$}2}@\n"
        listing = self.place(text=whole + b"\0" * len(lost) + later)
        self.assertEqual([(message.key, message.unread, message.starred) for message in listing.messages],
                         [(1, 0, 1), (2, 1, 0)])
        # Room enough for a transaction that takes a message off the list; or inside a transaction.
        removal = b"\n@$${2{@\n{1:^80 {(s=9)} -2}\n@$$}2}@\n"
        for text in (whole + b"\0" * len(removal) + later, whole + b"\0" * 29 + later,
                     whole + later.replace(b"\n[1:", b"\n" + b"\0" * 4 + b"[1:"), whole + b"\0" * 4 + b"x" + later):
            self.assertIsNone(self.place(text=text), text[len(whole):])

    def test_text_that_never_ends_is_given_up_at_once(self):
        whole = summary_text([{"key": key, "flags": 0} for key in range(1, 400)])
        started = time.monotonic()
        for text in (whole[:whole.index(b"(81=")] + b"(81=" + b"x " * 40_000,
                     # A cell that never closes, before hundreds of rows that each begin with white space.
                     whole.replace(b"[1(^88=0)", b"[1(^88=0", 1),
                     whole.replace(b"}\n{1:^9F", b"\n{1:^9F", 1)):
            self.assertIsNone(self.place(text=text))
        self.assertLess(time.monotonic() - started, 5)

    def test_a_summary_is_read_once_until_it_changes(self):
        path = summary.summary_path(self.mail)
        first = self.place(text=summary_text([{"key": 1, "flags": 0}]))
        with patch.object(summary, "_read", side_effect=AssertionError("read again")):
            self.assertIs(summary.folder_listing(self.mail), first)
        second = self.place(text=summary_text([{"key": 1, "flags": READ}]))
        self.assertEqual((first.messages[0].unread, second.messages[0].unread), (1, 0))
        self.assertEqual(second.mtime, self.written)
        # A refusal is remembered as well: a broken summary is not parsed on every search.
        self.assertIsNone(self.place(text=b"broken"))
        with patch.object(summary, "_read", side_effect=AssertionError("read again")):
            self.assertIsNone(summary.folder_listing(self.mail))

    def test_a_summary_that_changes_while_it_is_read_gives_no_listing(self):
        path = summary.summary_path(self.mail)
        path.write_bytes(summary_text([{"key": 1, "flags": 0}]))
        real, calls = os.fstat, []

        def fstat(descriptor):
            calls.append(descriptor)
            if len(calls) == 3:  # Opening the file looks once, reading it before and after.
                os.utime(path, (1_800_000_000, 1_800_000_000))
            return real(descriptor)
        with patch.object(summary.os, "fstat", fstat):
            self.assertIsNone(summary.folder_listing(self.mail))
        self.assertIsNotNone(summary.folder_listing(self.mail))


if __name__ == "__main__":
    unittest.main()
