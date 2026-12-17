"""Read/starred state from X-Mozilla-Status in the index, on synthetic mail."""

import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import freshness, index, profile, server
from test_accounts import account_prefs
from test_index import MailFixture, mail

READ, STARRED = 0x0001, 0x0004


def stored(mid, status=None, *, subject="Wombat report", body="Wombat budget", padding=0):
    """One mbox message the way Thunderbird stores it: status headers first."""
    head = b"From - Mon Nov 02 10:00:00 2026\n" + b"X-Padding: " + b"x" * padding + b"\n" if padding else \
        b"From - Mon Nov 02 10:00:00 2026\n"
    if status is not None:
        head += b"X-Mozilla-Status: %04x\nX-Mozilla-Status2: 00000000\n" % status
    return head + mail(mid, subject=subject, body=body).as_bytes() + b"\n"


class StateFixture(MailFixture):
    """An IMAP account, Local Folders and a POP3 account described by a real prefs.js."""

    def setUp(self):
        super().setUp()
        prefs = account_prefs()
        prefs.update({
            "mail.server.server3.directory-rel": "[ProfD]Mail/Local Folders",
            "mail.account.account4.server": "server4", "mail.server.server4.type": "pop3",
            "mail.server.server4.directory-rel": "[ProfD]Mail/pop.example.test",
        })
        self.profile.mkdir(exist_ok=True)
        (self.profile / "prefs.js").write_text("".join(
            f"user_pref({json.dumps(key)}, {json.dumps(value)});\n" for key, value in prefs.items()), encoding="utf-8")
        environment = patch.dict(os.environ, {
            "TB_PROFILE": str(self.profile), "TB_MAIL_INDEX_DB": str(self.db),
            "TB_OUTBOX_DB": str(self.root / "outbox.sqlite"),
            "TB_SEARCH_SNAPSHOTS_DB": str(self.root / "snapshots.sqlite")}, clear=True)
        for context in (environment, patch.dict(server._build, clear=True),
                        patch.dict(freshness._interrupted, clear=True), patch.dict(freshness._profiles, clear=True)):
            context.start()
            self.addCleanup(context.stop)
        self.imap = self.store("ImapMail/imap.example.test-1/INBOX",
                               stored("server-unread", 0), stored("server-read", READ))
        self.local = self.store("Mail/Local Folders/Saved",
                                stored("unread", 0), stored("read", READ),
                                stored("starred", READ | STARRED), stored("both", STARRED))

    def store(self, relative, *messages):
        path = self.profile / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(messages))
        Path(str(path) + ".msf").touch()
        return path

    def patch_status(self, path, mid, status, seconds=10):
        """Rewrite one message's status in place, as Thunderbird does: same size, new mtime."""
        data = path.read_bytes()
        start = data.rindex(b"X-Mozilla-Status: ", 0, data.index(f"<{mid}@example.test>".encode()))
        patched = data[:start] + b"X-Mozilla-Status: %04x" % status + data[start + 22:]
        self.assertEqual(len(patched), len(data))
        path.write_bytes(patched)
        later = time.time() + seconds
        os.utime(path, (later, later))

    def state(self):
        return {row["message_id"]: (row["unread"], row["starred"]) for row in self.rows()}

    def downgrade_to_version_5(self):
        conn = sqlite3.connect(self.db)
        for table, columns in (("emails", ("unread", "starred")),
                               ("folders", ("keeps_state", "state_size", "state_mtime"))):
            for column in columns:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=5")
        conn.commit()
        conn.close()


class StatusParsingTests(StateFixture):
    def test_bits_are_read_only_where_thunderbird_keeps_them(self):
        self.store("Mail/pop.example.test/Inbox", stored("pop-unread", 0), stored("no-header"),
                   stored("spaced", READ).replace(b"Status: 0001", b"Status: 5   "),
                   stored("beyond-window", 0, padding=500),
                   stored("two-headers", 0).replace(b"X-Mozilla-Status2", b"X-Mozilla-Status: 0001\nX-Mozilla-Status2"))
        self.refresh()
        state = self.state()
        self.assertEqual(state["<unread@example.test>"], (1, 0))
        self.assertEqual(state["<read@example.test>"], (0, 0))
        self.assertEqual(state["<starred@example.test>"], (0, 1))
        self.assertEqual(state["<both@example.test>"], (1, 1))
        self.assertEqual(state["<pop-unread@example.test>"], (1, 0))
        self.assertEqual(state["<spaced@example.test>"], (0, 1))  # Thunderbird pads a shorter value.
        # No header, one Thunderbird would never patch, or an ambiguous pair: unknown.
        for name in ("no-header", "beyond-window", "two-headers"):
            self.assertEqual(state[f"<{name}@example.test>"], (None, None), name)
        # An IMAP offline copy always says "read"; its header is not state.
        self.assertEqual(state["<server-unread@example.test>"], (None, None))
        self.assertEqual(state["<server-read@example.test>"], (None, None))

    def test_window_and_header_block_bound_the_header(self):
        self.assertEqual(index.message_state(b"X-Mozilla-Status: 0004\r\nSubject: x\r\n\r\n"),
                         {"unread": 1, "starred": 1})
        self.assertEqual(index.message_state(b"Subject: x\n\nX-Mozilla-Status: 0001\n"),
                         {"unread": None, "starred": None})
        self.assertEqual(index.message_state(b"Subject: " + b"x" * 500 + b"\nX-Mozilla-Status: 0001\n\n"),
                         {"unread": None, "starred": None})
        self.assertEqual(index.message_state(b"X-Mozilla-Status: 0001"), {"unread": None, "starred": None})

    def test_accounts_that_keep_state_are_found_by_type_and_directory(self):
        # The same directory name under ImapMail must not borrow the POP3 account's type.
        self.store("Mail/pop.example.test/Inbox", stored("pop", 0))
        self.store("ImapMail/pop.example.test/INBOX", stored("imap", 0))
        self.store("Mail/Local Folders/Archive.sbd/2025", stored("nested", 0))
        kept = {(folder.path.relative_to(self.profile).as_posix(), folder.keeps_state)
                for folder in profile.discover_folders(self.profile)}
        self.assertEqual(kept, {
            ("ImapMail/imap.example.test-1/INBOX", False), ("ImapMail/pop.example.test/INBOX", False),
            ("Mail/Local Folders/Saved", True), ("Mail/Local Folders/Archive.sbd/2025", True),
            ("Mail/pop.example.test/Inbox", True)})
        # An account kept inside another's directory goes by its own type.
        with open(self.profile / "prefs.js", "a", encoding="utf-8") as prefs:
            prefs.write('user_pref("mail.server.server5.type", "ews");\n'
                        'user_pref("mail.server.server5.directory-rel", "[ProfD]Mail/Local Folders/Exchange");\n')
        self.store("Mail/Local Folders/Exchange/Inbox", stored("exchange", 0))
        kept = {folder.name: folder.keeps_state for folder in profile.discover_folders(self.profile)}
        self.assertEqual((kept["Local Folders/Exchange/Inbox"], kept["Local Folders/Saved"]), (False, True))
        (self.profile / "prefs.js").unlink()
        self.assertFalse(any(folder.keeps_state for folder in profile.discover_folders(self.profile)))

    def test_maildir_store_records_state_and_fills_it_for_an_older_index(self):
        box = self.profile / "Mail" / "pop.example.test" / "Inbox"
        for name in ("cur", "tmp"):
            (box / name).mkdir(parents=True)
        for name, status in (("one", 0), ("two", READ | STARRED)):
            (box / "cur" / name).write_bytes(stored(name, status).split(b"\n", 1)[1])
        self.refresh()
        self.assertEqual(self.state()["<one@example.test>"], (1, 0))
        self.assertEqual(self.state()["<two@example.test>"], (0, 1))
        self.downgrade_to_version_5()
        with patch.object(index, "parse_message", side_effect=AssertionError("must not parse")):
            self.refresh()
        self.assertEqual(self.state()["<two@example.test>"], (0, 1))
        self.assertEqual(self.state()["<unread@example.test>"], (1, 0))

class StateRefreshTests(StateFixture):
    def test_version_5_index_gets_state_without_parsing_a_message(self):
        self.refresh()
        ids = {row["message_id"]: row["id"] for row in self.rows()}
        self.downgrade_to_version_5()
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            stats = self.refresh()
        self.assertEqual((stats.state_refreshed, stats.folders_indexed, stats.folders_skipped), (1, 0, 1))
        self.assertEqual({row["message_id"]: row["id"] for row in self.rows()}, ids)
        self.assertEqual(self.state()["<both@example.test>"], (1, 1))
        self.assertEqual(self.state()["<server-unread@example.test>"], (None, None))
        self.assertEqual(self.refresh().state_refreshed, 0)

    def test_row_whose_offset_no_longer_starts_a_message_becomes_unknown(self):
        self.refresh()
        conn = sqlite3.connect(self.db)
        # One header line further in: a line start, but not the one after a "From " line.
        conn.execute("UPDATE emails SET source_offset=source_offset+23 WHERE message_id='<read@example.test>'")
        conn.execute("UPDATE folders SET state_mtime=NULL")
        conn.commit()
        conn.close()
        self.assertEqual(self.refresh().state_refreshed, 1)
        self.assertEqual(self.state()["<read@example.test>"], (None, None))
        self.assertEqual(self.state()["<starred@example.test>"], (0, 1))
