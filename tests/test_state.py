"""Read/starred state from X-Mozilla-Status: indexing, refresh and search filters, on synthetic mail."""

import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, index, maildir, pagination, profile, search, server
from test_accounts import account_prefs
from test_index import FakeClock, MailFixture, mail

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

    def maildir(self, name, statuses):
        """A Maildir folder of the POP3 account with one message per id and status."""
        box = self.profile / "Mail" / "pop.example.test" / name
        for directory in ("cur", "tmp"):
            (box / directory).mkdir(parents=True)
        for mid, status in statuses.items():
            (box / "cur" / mid).write_bytes(stored(mid, status, subject="Numbat").split(b"\n", 1)[1])
        return box

    def arrive(self, path, mid):
        """Thunderbird appends a message to an mbox."""
        with open(path, "ab") as stream:
            stream.write(stored(mid, 0, subject="Platypus invoice"))
        later = time.time() + 20
        os.utime(path, (later, later))

    def state(self):
        return {row["message_id"]: (row["unread"], row["starred"]) for row in self.rows()}

    def found(self, result):
        return sorted(row["message_id"] for row in result["results"])

    def find(self, query="", **kwargs):
        return server.search_email(query, semantic=False, **kwargs)

    def state_index(self):
        conn = sqlite3.connect(self.db)
        try:
            return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE name='idx_emails_state'")]
        finally:
            conn.close()

    def downgrade_to_version_5(self):
        conn = sqlite3.connect(self.db)
        conn.execute("DROP INDEX IF EXISTS idx_emails_state")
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

    def test_unexpected_server_preferences_never_claim_state(self):
        with open(self.profile / "prefs.js", "a", encoding="utf-8") as prefs:
            prefs.write(
                # A nested preference that ends in ".type", for a server without a type of its own.
                'user_pref("mail.server.server99.auth.type", "none");\n'
                'user_pref("mail.server.server99.directory-rel", "[ProfD]Mail/Local Folders/Untyped");\n'
                'user_pref("mail.server.server98.type", 3);\n'
                'user_pref("mail.server.server98.directory-rel", "[ProfD]Mail/Local Folders/Numbered");\n')
        for name in ("Untyped", "Numbered"):
            self.store(f"Mail/Local Folders/{name}/Inbox", stored(name, 0))
        kept = {folder.name: folder.keeps_state for folder in profile.discover_folders(self.profile)}
        self.assertEqual(kept, {"imap.example.test-1/INBOX": False, "Local Folders/Saved": True,
                                "Local Folders/Untyped/Inbox": False, "Local Folders/Numbered/Inbox": False})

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

    def test_maildir_flag_patched_in_place_is_seen_by_a_state_search(self):
        box = self.profile / "Mail" / "pop.example.test" / "Inbox"
        for name in ("cur", "tmp"):
            (box / name).mkdir(parents=True)
        message = box / "cur" / "one"
        message.write_bytes(stored("one", 0, subject="Numbat").split(b"\n", 1)[1])
        self.refresh()
        directory_time = (box / "cur").stat().st_mtime
        message.write_bytes(message.read_bytes().replace(b"Status: 0000", b"Status: 0001"))
        later = time.time() + 10
        os.utime(message, (later, later))
        os.utime(box / "cur", (directory_time, directory_time))
        self.assertTrue(self.find("numbat")["freshness"]["current"])  # Not looked at without a state filter.
        with patch.object(maildir, "snapshot", wraps=maildir.snapshot) as listed:
            result = self.find("numbat", unread=False)
        self.assertEqual(self.found(result), ["<one@example.test>"])
        self.assertEqual(result["freshness"]["state_refreshed"], 1)
        self.assertTrue(result["freshness"]["current"])
        # To see the change, to read the folder, and to check it before the commit: not once more after.
        self.assertEqual(listed.call_count, 3)
        with patch.object(maildir, "read_entry", wraps=maildir.read_entry) as read:
            self.assertEqual(self.find("numbat", unread=False)["count"], 1)
        read.assert_not_called()  # Listed, found unchanged, not opened.


    def test_ordinary_search_of_a_maildir_does_no_state_work(self):
        box = self.profile / "Mail" / "pop.example.test" / "Inbox"
        for name in ("cur", "tmp"):
            (box / name).mkdir(parents=True)
        for name in ("one", "two"):
            (box / "cur" / name).write_bytes(stored(name, 0, subject="Numbat").split(b"\n", 1)[1])
        self.refresh()
        self.downgrade_to_version_5()
        # A directory that changed without any message changing is not walked for state.
        later = time.time() + 5
        os.utime(box / "cur", (later, later))
        with patch.object(maildir, "iter_messages", wraps=maildir.iter_messages) as walked:
            self.assertTrue(self.find("numbat", deduplicate_threads=False)["freshness"]["current"])
        walked.assert_not_called()
        (box / "cur" / "three").write_bytes(stored("three", READ, subject="Numbat").split(b"\n", 1)[1])
        later = time.time() + 10
        os.utime(box / "cur", (later, later))
        with patch.object(maildir, "read_entry", wraps=maildir.read_entry) as read, \
                patch.object(index, "state_changes", side_effect=AssertionError("no state filter")):
            self.assertEqual(self.find("numbat", deduplicate_threads=False)["count"], 3)
        self.assertEqual([call.args[1].relative for call in read.call_args_list], ["cur/three"])  # The new file only.
        self.assertEqual(self.state()["<one@example.test>"], (None, None))
        result = self.find("numbat", unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<one@example.test>", "<two@example.test>"])
        self.assertTrue(result["freshness"]["current"])

    def test_no_maildir_is_listed_for_state_without_a_refresh_budget(self):
        self.maildir("Inbox", {"one": 0})
        self.refresh()
        stale = {"count": 1, "folders": ["pop.example.test/Inbox"]}
        for environment, building, reason in (({"TB_SEARCH_REFRESH_SECONDS": "0"}, {}, "disabled"),
                                              ({"TB_MCP_TOOLS": "search_email"}, {}, "not_permitted"),
                                              ({}, {"started": time.time(), "folders_started": 1}, "background_build")):
            with self.subTest(reason=reason), patch.dict(os.environ, environment), \
                    patch.dict(server._build, building), \
                    patch.object(maildir, "snapshot", side_effect=AssertionError("no budget")) as listed:
                result = self.find("numbat", unread=True)
                listed.assert_not_called()
                self.assertEqual(self.found(result), ["<one@example.test>"])
                # Not looked at, so not known to be current.
                self.assertEqual(result["freshness"]["state_stale"], {**stale, "reason": reason})
                self.assertFalse(result["freshness"]["current"])
        self.assertTrue(self.find("numbat", unread=True)["freshness"]["current"])

    def test_maildir_listing_for_state_stops_at_the_deadline(self):
        box = self.maildir("Inbox", {f"m{number}": 0 for number in range(40)})
        self.refresh()
        with self.assertRaises(TimeoutError):
            maildir.snapshot(box, deadline=time.monotonic() - 1)

        def slow(state):
            clock.advance(0.05)
            return original(state)
        original, clock = maildir._signature, FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.2"}), \
                patch.object(maildir, "_signature", side_effect=slow) as listed, \
                patch.object(index, "reindex") as refresh:
            result = self.find("numbat", unread=True)
        refresh.assert_not_called()  # Nothing of the budget was left for it.
        self.assertLessEqual(listed.call_count, 5)  # Of 40 files: one whole listing takes 2 s here.
        self.assertEqual(result["freshness"]["state_stale"],
                         {"count": 1, "folders": ["pop.example.test/Inbox"], "reason": "time_budget"})
        self.assertFalse(result["freshness"]["current"])

    def test_maildir_whose_listing_for_state_took_a_whole_budget_is_not_listed_by_every_search(self):
        box = self.maildir("Inbox", {f"m{number}": 0 for number in range(40)})
        self.refresh()

        def slow(state):
            clock.advance(0.05)
            return original(state)
        original, clock = maildir._signature, FakeClock()
        stale = {"count": 1, "folders": ["pop.example.test/Inbox"], "reason": "time_budget"}
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.2"}), \
                patch.object(maildir, "_signature", side_effect=slow), \
                patch.object(maildir, "snapshot", wraps=maildir.snapshot) as listed:
            for _ in range(2):
                result = self.find("numbat", unread=True)
                self.assertEqual(listed.call_count, 1)  # The second search does not spend its budget again.
                self.assertEqual(result["freshness"]["state_stale"], stale)
            # New mail changes the directory: the folder is tried again.
            (box / "cur" / "new").write_bytes(stored("new", 0, subject="Numbat").split(b"\n", 1)[1])
            later = time.time() + 10
            os.utime(box / "cur", (later, later))
            self.find("numbat", unread=True)
            self.assertGreater(listed.call_count, 1)
        self.assertEqual({key[2] for key in freshness._interrupted}, {"pop.example.test/Inbox"})

    def test_maildir_found_current_is_not_listed_again_after_a_refresh_that_ran_out_of_time(self):
        self.maildir("Inbox", {"one": 0})
        self.refresh()
        self.patch_status(self.local, "unread", READ)

        def slow(source, offset, *identity):
            clock.advance(0.06)
            return original(source, offset, *identity)
        original, clock = index._state_at, FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
                patch.object(index, "_state_at", side_effect=slow), \
                patch.object(maildir, "snapshot", wraps=maildir.snapshot) as listed:
            result = self.find(unread=True)
        self.assertEqual(listed.call_count, 1)
        self.assertEqual(result["freshness"]["state_stale"],
                         {"count": 1, "folders": ["Local Folders/Saved"], "reason": "time_budget"})

    def test_maildir_with_new_mail_is_listed_for_the_refresh_only(self):
        box = self.maildir("Inbox", {"one": 0})
        self.refresh()
        (box / "cur" / "two").write_bytes(stored("two", 0, subject="Numbat").split(b"\n", 1)[1])
        later = time.time() + 10
        os.utime(box / "cur", (later, later))
        with patch.object(maildir, "snapshot", wraps=maildir.snapshot) as listed:
            result = self.find("numbat", unread=True, deduplicate_threads=False)
        self.assertEqual(result["count"], 2)
        self.assertTrue(result["freshness"]["current"])
        self.assertEqual(listed.call_count, 2)  # To read the folder, and to check it before the commit.

    def test_ordinary_search_refreshing_several_maildirs_does_no_state_work_in_any(self):
        boxes = [self.maildir(name, {f"{name}-one": 0, f"{name}-two": READ}) for name in ("Inbox", "Kept")]
        self.refresh()
        self.downgrade_to_version_5()
        for box in boxes:
            (box / "cur" / "new").write_bytes(stored(f"{box.name}-new", 0, subject="Numbat").split(b"\n", 1)[1])
            later = time.time() + 10
            os.utime(box / "cur", (later, later))
        with patch.object(maildir, "read_entry", wraps=maildir.read_entry) as read:
            self.assertEqual(self.find("numbat", deduplicate_threads=False)["count"], 6)
        # The new file of each folder, and no unchanged one for its state.
        self.assertEqual(sorted(call.args[1].relative for call in read.call_args_list), ["cur/new", "cur/new"])
        self.assertEqual(self.state()["<Kept-one@example.test>"], (None, None))
        self.assertEqual(self.state()["<Inbox-one@example.test>"], (None, None))
        result = self.find("numbat", unread=True, deduplicate_threads=False)
        self.assertEqual(len(self.found(result)), 4)
        self.assertTrue(result["freshness"]["current"])


class StateRefreshTests(StateFixture):
    def test_ordinary_search_refreshing_several_folders_does_no_state_work_in_any(self):
        other = self.store("Mail/Local Folders/Other", stored("other-unread", 0), stored("other-read", READ))
        third = self.store("Mail/pop.example.test/Inbox", stored("pop-unread", 0), stored("pop-read", READ))
        self.refresh()
        for path, mid in ((self.local, "unread"), (other, "other-unread"), (third, "pop-unread")):
            self.patch_status(path, mid, READ)
            self.arrive(path, f"arrived-{path.name}")
        with patch.object(index, "_refresh_state", wraps=index._refresh_state) as passed:
            result = self.find("platypus", deduplicate_threads=False)
        self.assertEqual(result["count"], 3)
        passed.assert_not_called()
        self.assertTrue(result["freshness"]["current"])
        for mid in ("unread", "other-unread", "pop-unread"):
            self.assertEqual(self.state()[f"<{mid}@example.test>"], (1, 0), mid)  # As it was: not looked at.
        # Every baseline still says so, and a search by state catches up in each folder.
        by_state = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(by_state["freshness"]["state_refreshed"], 3)
        self.assertEqual(self.found(by_state), ["<arrived-Inbox@example.test>", "<arrived-Other@example.test>",
                                                "<arrived-Saved@example.test>", "<both@example.test>"])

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

    def test_unmigrated_index_stays_searchable_and_says_state_is_missing(self):
        self.refresh()
        self.downgrade_to_version_5()
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}):
            self.assertEqual(self.find("wombat")["count"], 6)
            unmigrated = self.find(unread=True)
        self.assertEqual(unmigrated["count"], 0)
        self.assertIn("run reindex", unmigrated["error"])
        self.assertEqual(unmigrated["freshness"]["state_stale"]["reason"], "disabled")
        self.assertFalse(unmigrated["freshness"]["current"])

    def test_version_5_index_is_migrated_by_the_first_state_search(self):
        self.refresh()
        self.downgrade_to_version_5()
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            result = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<both@example.test>", "<unread@example.test>"])
        self.assertTrue(result["freshness"]["current"])
        self.assertEqual(result["diagnostics"]["state"]["excluded_accounts"], ["account1"])
        # Building the state index reads the whole table: left to a refresh without a deadline.
        self.assertEqual(self.state_index(), [])
        self.refresh()
        self.assertEqual(self.state_index(), ["idx_emails_state"])

    def test_flag_changed_in_place_is_re_read_by_a_state_search_only(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)
        self.patch_status(self.local, "read", STARRED)
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            plain = self.find("wombat")
            self.assertEqual(self.state()["<unread@example.test>"], (1, 0))  # Not this search's concern.
            self.assertEqual(plain["freshness"]["pending_full_refresh"], 1)
            self.assertNotIn("unread", plain["results"][0])
            result = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<both@example.test>", "<read@example.test>"])
        self.assertEqual({row["message_id"]: (row["unread"], row["starred"]) for row in result["results"]},
                         {"<both@example.test>": (True, True), "<read@example.test>": (True, True)})
        self.assertEqual(result["freshness"]["state_refreshed"], 1)
        self.assertTrue(result["freshness"]["current"])
        self.assertNotIn("state_stale", result["freshness"])
        # Deletions and attachments still wait for the full refresh, which parses the folder.
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)
        with patch.object(index, "_refresh_state", wraps=index._refresh_state) as passed:
            self.assertEqual(self.find(unread=True, deduplicate_threads=False)["count"], 2)
        passed.assert_not_called()  # Already current.
        self.assertEqual(self.refresh().folders_indexed, 1)
        self.assertEqual(self.state()["<read@example.test>"], (1, 1))

    def test_operator_inside_a_quoted_phrase_does_not_stop_the_state_refresh(self):
        for name, query in (("memo", '"note to: all staff" is:unread'), ("status", '"status is:read today" is:unread')):
            with self.subTest(query=query):
                path = self.store(f"Mail/Local Folders/{name.title()}", stored(
                    name, 0, body="Send the note to: all staff. The status is:read today."))
                self.refresh()
                self.assertEqual(self.found(self.find(query)), [f"<{name}@example.test>"])
                self.patch_status(path, name, READ)
                result = self.find(query)
                self.assertEqual(result["count"], 0)
                self.assertEqual(result["freshness"]["state_refreshed"], 1)
                self.assertTrue(result["freshness"]["current"])

    def test_spent_budget_leaves_state_untouched_and_says_so(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)

        def slow(source, offset, *identity):
            clock.advance(0.06)
            return original(source, offset, *identity)
        original, clock = index._state_at, FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
                patch.object(index, "_state_at", side_effect=slow):
            result = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(self.state()["<unread@example.test>"], (1, 0))
        self.assertFalse(result["freshness"]["current"])
        self.assertEqual(result["freshness"]["state_stale"],
                         {"count": 1, "folders": ["Local Folders/Saved"], "reason": "time_budget"})
        self.assertNotIn("state_refreshed", result["freshness"])
        args = cli.parser().parse_args(["search", "--unread", "--keyword"])
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}):
            self.assertIn("read/starred state not current in 1 folder(s) (refreshing before a search is off; "
                          "run `tbmail reindex`): Local Folders/Saved", cli.render(cli.dispatch(args), args))
        self.assertEqual(self.find(unread=True, deduplicate_threads=False)["count"], 1)  # With time, it catches up.
        self.assertEqual(self.state()["<unread@example.test>"], (0, 0))

    def test_state_pass_that_took_a_whole_budget_waits_until_the_file_changes(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)

        def slow(source, offset, *identity):
            clock.advance(0.06)
            return original(source, offset, *identity)
        original, clock = index._state_at, FakeClock()
        stale = {"count": 1, "folders": ["Local Folders/Saved"], "reason": "time_budget"}
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
                patch.object(index, "_state_at", side_effect=slow), \
                patch.object(index, "_refresh_state", wraps=index._refresh_state) as passed:
            for _ in range(2):
                result = self.find(unread=True)
                self.assertEqual(passed.call_count, 1)  # The second search does not spend its budget again.
                self.assertEqual(result["freshness"]["state_stale"], stale)
                self.assertFalse(result["freshness"]["current"])
            self.patch_status(self.local, "read", STARRED, seconds=30)
            self.find(unread=True)
            self.assertEqual(passed.call_count, 2)
        self.assertEqual({key[2] for key in freshness._interrupted}, {"Local Folders/Saved"})
        self.assertTrue(self.find(unread=True)["freshness"]["current"])  # Another budget, another try.

    def test_maildir_state_pass_that_took_a_whole_budget_is_not_repeated_by_every_search(self):
        box = self.maildir("Inbox", {f"m{number}": 0 for number in range(12)})
        self.refresh()
        directory_time = (box / "cur").stat().st_mtime
        message = box / "cur" / "m3"
        message.write_bytes(message.read_bytes().replace(b"Status: 0000", b"Status: 0001"))
        os.utime(box / "cur", (directory_time, directory_time))

        def slow(*args, **kwargs):
            for parsed in original(*args, **kwargs):
                clock.advance(0.05)
                yield parsed

        def slow_listing(state):
            clock.advance(0.01)
            return signature(state)
        original, signature, clock = maildir.iter_messages, maildir._signature, FakeClock()
        stale = {"count": 1, "folders": ["pop.example.test/Inbox"], "reason": "time_budget"}
        # Listing the folder is part of its pass: a quarter of the budget here.
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.6"}), \
                patch.object(maildir, "_signature", side_effect=slow_listing), \
                patch.object(maildir, "iter_messages", side_effect=slow) as walked:
            for _ in range(2):
                result = self.find("numbat", unread=True)
                self.assertEqual(walked.call_count, 1)
                self.assertEqual(result["freshness"]["state_stale"], stale)
        self.assertEqual(self.find("numbat", unread=False)["count"], 1)

    def test_maildir_that_cannot_even_be_listed_for_its_refresh_is_not_tried_by_every_search(self):
        box = self.maildir("Inbox", {f"m{number}": 0 for number in range(12)})
        self.refresh()
        directory_time = (box / "cur").stat().st_mtime
        message = box / "cur" / "m3"
        message.write_bytes(message.read_bytes().replace(b"Status: 0000", b"Status: 0001"))
        os.utime(box / "cur", (directory_time, directory_time))

        def slow_listing(state):
            clock.advance(0.02)
            return signature(state)
        signature, clock = maildir._signature, FakeClock()
        # Time to see that the folder changed, but not to list it once more for the refresh.
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.4"}), \
                patch.object(maildir, "_signature", side_effect=slow_listing), \
                patch.object(index, "reindex", wraps=index.reindex) as refreshed:
            for _ in range(2):
                result = self.find("numbat", unread=True)
                self.assertEqual(refreshed.call_count, 1)
                self.assertEqual(result["freshness"]["state_stale"]["reason"], "time_budget")
        self.assertEqual(self.find("numbat", unread=False)["count"], 1)

    def test_appended_mail_is_indexed_even_if_the_state_pass_runs_out_of_time(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)
        with open(self.local, "ab") as stream:
            stream.write(stored("arrived", 0, subject="Platypus invoice"))
        later = time.time() + 20
        os.utime(self.local, (later, later))
        with patch.object(index, "_refresh_state", side_effect=index._DeadlineReached):
            result = self.find("platypus", unread=True)
        self.assertEqual(self.found(result), ["<arrived@example.test>"])
        self.assertEqual(result["freshness"]["refreshed"], 1)
        self.assertEqual(result["freshness"]["state_stale"]["reason"], "time_budget")
        self.assertFalse(result["freshness"]["current"])
        with patch.object(index, "_iter_messages", side_effect=AssertionError("tail already indexed")):
            again = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(again), ["<arrived@example.test>", "<both@example.test>"])
        self.assertTrue(again["freshness"]["current"])

    def test_tail_refresh_re_reads_state_before_the_anchor_only_for_a_state_search(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ | STARRED)
        with open(self.local, "ab") as stream:
            stream.write(stored("arrived", 0, subject="Platypus invoice"))
        later = time.time() + 20
        os.utime(self.local, (later, later))
        # An ordinary search indexes the new message and pays for nothing else.
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed, \
                patch.object(index, "_state_at", wraps=index._state_at) as read, \
                patch.object(index, "state_changes", side_effect=AssertionError("no state filter")):
            result = self.find("platypus")
        self.assertEqual(len(parsed.call_args.args), 3)  # A tail pass.
        self.assertEqual(result["count"], 1)
        self.assertLessEqual(read.call_count, 2)  # The anchor and the new message, not the folder.
        self.assertEqual(self.state()["<arrived@example.test>"], (1, 0))
        self.assertEqual(self.state()["<unread@example.test>"], (1, 0))  # As it was: not looked at.
        self.assertTrue(result["freshness"]["current"])
        # The baseline still says so, and the next search by state catches up without a parse.
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            by_state = self.find(starred=True, deduplicate_threads=False)
        self.assertEqual(self.found(by_state), ["<both@example.test>", "<starred@example.test>", "<unread@example.test>"])
        self.assertEqual(by_state["freshness"]["state_refreshed"], 1)
        self.assertTrue(by_state["freshness"]["current"])

    def test_tail_refresh_for_a_state_search_re_reads_state_before_the_anchor(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ | STARRED)
        with open(self.local, "ab") as stream:
            stream.write(stored("arrived", 0, subject="Platypus invoice"))
        later = time.time() + 20
        os.utime(self.local, (later, later))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            result = self.find(starred=True, deduplicate_threads=False)
        self.assertEqual(len(parsed.call_args.args), 3)  # One refresh: the tail, then the rows before it.
        self.assertEqual(self.found(result), ["<both@example.test>", "<starred@example.test>", "<unread@example.test>"])
        self.assertEqual(self.state()["<arrived@example.test>"], (1, 0))
        self.assertTrue(result["freshness"]["current"])

    def test_file_changed_during_the_state_pass_is_left_for_the_next_search(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)

        def changing(conn, folder, deadline, before=None):
            original(conn, folder, deadline, before)
            later = time.time() + 30
            os.utime(folder.path, (later, later))
        original = index._refresh_state
        with patch.object(index, "_refresh_state", side_effect=changing):
            result = self.find(unread=True)
        self.assertEqual(result["freshness"]["state_stale"]["reason"], "changed_during_read")
        self.assertEqual(self.state()["<unread@example.test>"], (1, 0))  # What was read meanwhile is not kept.
        self.assertTrue(self.find(unread=True)["freshness"]["current"])
        self.assertEqual(self.state()["<unread@example.test>"], (0, 0))

    def test_search_without_a_state_filter_never_looks_at_state(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)
        with open(self.imap, "ab") as stream:
            stream.write(stored("arrived", 0, subject="Platypus invoice"))

        def slow(path, *tail, **options):
            clock.advance(0.3)
            yield from original(path, *tail, **options)
        original, clock = index._iter_messages, FakeClock()
        # Also after a refresh that ran out of time, which remembers the folder.
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
                patch.object(index, "_iter_messages", side_effect=slow), \
                patch.object(index, "state_changes", side_effect=AssertionError("no state filter")):
            result = self.find("platypus")
        self.assertEqual(result["freshness"]["stale"]["reason"], "time_budget")
        self.assertNotIn("state_stale", result["freshness"])

    def test_policy_without_index_capability_only_reports_stale_state(self):
        self.refresh()
        self.patch_status(self.local, "unread", READ)
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "search_email"}), \
                patch.object(index, "_refresh_state") as passed:
            result = self.find(unread=True, deduplicate_threads=False)
        passed.assert_not_called()
        self.assertEqual(result["freshness"]["state_stale"]["reason"], "not_permitted")
        self.assertEqual(self.found(result), ["<both@example.test>", "<unread@example.test>"])

    def test_message_moved_within_a_file_of_the_same_size_gets_unknown_state_not_its_neighbours(self):
        # Not something Thunderbird does: two messages of one length change places
        # ahead of an untouched last message, so sizes and offsets all still fit.
        first, second, last = stored("aaaa", 0), stored("bbbb", READ | STARRED), stored("last", READ)
        self.assertEqual(len(first), len(second))
        self.store("Mail/Local Folders/Saved", first, second, last)
        self.refresh()
        self.local.write_bytes(second + first + last)
        later = time.time() + 10
        os.utime(self.local, (later, later))
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            result = self.find(unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), [])
        self.assertEqual(result["diagnostics"]["state"]["unknown_messages"], 2)
        state = self.state()
        self.assertEqual((state["<aaaa@example.test>"], state["<bbbb@example.test>"], state["<last@example.test>"]),
                         ((None, None), (None, None), (0, 0)))
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)
        self.refresh()  # Parses the file as it is now.
        state = self.state()
        self.assertEqual((state["<aaaa@example.test>"], state["<bbbb@example.test>"]), ((1, 0), (0, 1)))

    def test_message_moved_with_headers_too_long_to_verify_gets_unknown_state(self):
        def long(mid, status):
            return stored(mid, status).replace(b"X-Mozilla-Status2: 00000000\n",
                                               b"X-Mozilla-Status2: 00000000\nX-Filler: " + b"x" * 300000 + b"\n")
        first, second, last = long("aaaa", 0), long("bbbb", READ | STARRED), stored("last", READ)
        self.assertEqual(len(first), len(second))
        self.store("Mail/Local Folders/Saved", first, second, last)
        self.refresh()
        self.local.write_bytes(second + first + last)
        later = time.time() + 10
        os.utime(self.local, (later, later))
        with patch.object(index, "_iter_messages", side_effect=AssertionError("must not parse")):
            result = self.find(starred=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), [])
        state = self.state()
        self.assertEqual((state["<aaaa@example.test>"], state["<bbbb@example.test>"]), ((None, None), (None, None)))
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)

    def test_identity_check_reads_the_message_id_the_way_the_index_does(self):
        def state(headers, message_id):
            path = self.root / "probe"
            path.write_bytes(b"From - Mon Nov 02 10:00:00 2026\nX-Mozilla-Status: 0000\n" + headers + b"\nBody\n")
            with open(path, "rb") as source:
                return index._state_at(source, 32, message_id)["unread"]
        long = b"X-Filler: " + b"x" * 20000 + b"\n"
        for headers, message_id, unread in (
                (b"Message-ID: <one@example.test>\n", "<one@example.test>", 1),
                (b"Message-ID: <two@example.test>\n", "<one@example.test>", None),
                (b"MESSAGE-id:\r\n\t<one@example.test>\r\n", "<one@example.test>", 1),  # Folded, any case.
                (long + b"Message-Id: <one@example.test>\n", "<one@example.test>", 1),  # Far into the headers.
                (long + b"Message-Id: <two@example.test>\n", "<one@example.test>", None),
                (b"Subject: none\n", "<one@example.test>", None),
                (b"References: <one@example.test>\nMessage-ID: <two@example.test>\n", "<one@example.test>", None),
                (b"Message-ID: (note) <one@example.test>\n", "<one@example.test>", 1),
                # What the index made of a header it had to repair or decode is found again.
                (b"Message-ID: <one@example.test\n", "<one@example.test>", 1),
                (b"Message-ID: <caf\xc3\xa9@example.test>\n", "<caf\u00e9@example.test>", 1),
                (b"Message-ID: <caf\xc3\xa9@example.test>\n", "<cafe@example.test>", None),
                # No Message-ID was indexed: nothing to compare, the offset is trusted.
                (b"Subject: none\n", "", 1),
                # Headers too long to read through: not known to be this message.
                (b"X-Filler: " + b"x" * 300000 + b"\nMessage-ID: <two@example.test>\n", "<one@example.test>", None),
                (b"X-Filler: " + b"x" * 300000 + b"\nMessage-ID: <one@example.test>\n", "<one@example.test>", None)):
            with self.subTest(headers=headers[:40], message_id=message_id):
                self.assertEqual(state(headers, message_id), unread)

    def revision(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT value FROM index_meta WHERE key='revision'").fetchone()[0]
        finally:
            conn.close()

    def test_state_change_alone_does_not_advance_the_revision_of_the_searchable_text(self):
        self.refresh()
        # An index from before state was recorded counted every update of a row.
        self.downgrade_to_version_5()
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TRIGGER emails_revision_au")
        conn.execute("CREATE TRIGGER emails_revision_au AFTER UPDATE ON emails BEGIN"
                     " UPDATE index_meta SET value = value + 1 WHERE key = 'revision'; END")
        conn.commit()
        conn.close()
        self.refresh()
        before = self.revision()
        self.patch_status(self.local, "unread", READ)
        self.assertEqual(self.find(unread=True)["freshness"]["state_refreshed"], 1)
        self.patch_status(self.local, "read", STARRED, seconds=20)
        self.assertEqual(self.refresh().folders_indexed, 1)  # A full parse that finds only state changed.
        self.assertEqual(self.state()["<read@example.test>"], (1, 1))
        self.assertEqual(self.revision(), before)
        self.arrive(self.local, "arrived")
        self.assertEqual(self.find("platypus")["count"], 1)
        self.assertGreater(self.revision(), before)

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


class StateSearchTests(StateFixture):
    def setUp(self):
        super().setUp()
        self.refresh()

    def test_parameters_and_operators_filter_local_mail(self):
        every = {"deduplicate_threads": False}
        self.assertEqual(self.found(self.find(unread=True, **every)), ["<both@example.test>", "<unread@example.test>"])
        self.assertEqual(self.found(self.find(unread=False, **every)), ["<read@example.test>", "<starred@example.test>"])
        self.assertEqual(self.found(self.find(starred=True, **every)), ["<both@example.test>", "<starred@example.test>"])
        self.assertEqual(self.found(self.find("is:unstarred", **every)), ["<read@example.test>", "<unread@example.test>"])
        self.assertEqual(self.found(self.find("is:unread is:starred", **every)), ["<both@example.test>"])
        self.assertEqual(self.found(self.find("wombat IS:Read", starred=True, **every)), ["<starred@example.test>"])
        result = self.find("is:starred", unread=True, **every)
        self.assertEqual(result["results"][0]["unread"], True)
        self.assertEqual(result["results"][0]["starred"], True)
        self.assertEqual(result["diagnostics"]["filters"], {"is": ["starred"]})
        self.assertLessEqual({"is:unread", "is:read", "is:starred", "is:unstarred"},
                             set(result["diagnostics"]["supported_filters"]))
        self.assertNotIn("state", self.find("wombat")["diagnostics"])

    def test_state_filters_are_answered_from_the_state_index(self):
        self.assertEqual(self.state_index(), ["idx_emails_state"])
        conn = index.connect(self.db, read_only=True)
        try:
            for wanted in ({"unread": True}, {"starred": True}, {"unread": False, "starred": True}):
                clause, _ = search._state_scope(conn, wanted, "", [])
                for query in (f"SELECT e.* FROM emails e WHERE 1=1{clause} ORDER BY e.date_ts DESC,e.id DESC LIMIT 200",
                              f"SELECT COUNT(DISTINCT e.stable_key) FROM emails e WHERE e.sender LIKE '%x%'{clause}"):
                    plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query))
                    self.assertIn("idx_emails_state (folder=? AND unread=? AND starred=?)", plan, wanted)
            # What was left out is counted from that index alone, whatever else the search filters on.
            statements = []
            conn.set_trace_callback(statements.append)
            search._state_scope(conn, {"unread": True}, " AND e.folder LIKE ? ESCAPE '\\'", ["%Saved%"])
            conn.set_trace_callback(None)
            scope = next(statement for statement in statements if "GROUP BY" in statement)
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + scope))
            self.assertIn("COVERING INDEX idx_emails_state", plan)
        finally:
            conn.close()
        other = self.find(unread=True, sender="nobody@example.test")
        self.assertEqual(other["count"], 0)
        self.assertEqual(other["diagnostics"]["state"]["excluded_accounts"], ["account1"])
        self.assertEqual(other["diagnostics"]["state"]["searched_messages"], 4)

    def test_conflicts_and_unknown_values_are_rejected(self):
        for query, options, message in (
                ("is:read", {"unread": True}, "is:read conflicts with unread=True"),
                ("is:unread is:read", {}, "is:read conflicts with unread=True"),
                ("is:starred", {"starred": False}, "is:starred conflicts with starred=False"),
                ("is:important", {}, "Supported is: filters"),
                ("", {"unread": "yes"}, "unread must be true, false, or omitted"),
                ('is:"unread', {}, "Unclosed quote in is: filter")):
            with self.subTest(query=query, options=options), self.assertRaisesRegex(ValueError, message):
                self.find(query, **options)
        # Prose is not an operator.
        self.assertEqual(self.find("the budget is: wombat")["count"], 6)

    def test_imap_accounts_are_left_out_and_named(self):
        result = self.find("wombat", unread=True, deduplicate_threads=False)
        self.assertEqual(self.found(result), ["<both@example.test>", "<unread@example.test>"])
        self.assertNotIn("error", result)
        state = result["diagnostics"]["state"]
        self.assertEqual(state["excluded_accounts"], ["account1"])
        self.assertEqual((state["excluded_messages"], state["searched_messages"], state["unknown_messages"]), (2, 4, 0))
        self.assertIn("search_live_email(unread=True)", state["notice"])
        self.assertIn("`tbmail search --live --unread`", state["notice"])  # the terminal's own words
        self.assertNotIn("note", state)
        # The same sentence at the top of the response, where a few local hits cannot hide it.
        self.assertEqual(result["notice"], state["notice"])
        args = cli.parser().parse_args(["search", "wombat", "--unread", "--keyword"])
        rendered = cli.render(cli.dispatch(args), args).splitlines()
        self.assertTrue(rendered[1].startswith("Not searched: account1"), rendered[:2])
        page = server.search_page("wombat", filters={"unread": True}, deduplicate_threads=False, limit=1)
        self.assertEqual(page["notice"], state["notice"])
        self.assertEqual(server.search_page(cursor=page["next_cursor"], limit=1)["notice"], state["notice"])
        # Nothing left out, nothing to say.
        self.assertNotIn("notice", self.find("wombat", unread=True, folder="Local Folders"))
        self.assertNotIn("notice", self.find("wombat"))
        # Even a value left in such a row (say, by an account whose type was misread once) is not used.
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE emails SET unread=1, starred=0 WHERE folder LIKE 'imap.example.test-1/%'")
        conn.commit()
        conn.close()
        self.assertEqual(self.found(self.find("wombat", unread=True, deduplicate_threads=False)),
                         ["<both@example.test>", "<unread@example.test>"])

    def test_notice_about_left_out_accounts_joins_an_index_build_notice(self):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES ('build_incomplete',1)")
        conn.commit()
        conn.close()
        notice = self.find("wombat", starred=True)["notice"]
        self.assertTrue(notice.startswith("Not searched: account1."), notice)
        self.assertIn("search_live_email(starred=True)", notice)
        self.assertIn("The search index is incomplete", notice)
        self.assertTrue(self.find("wombat")["notice"].startswith("The search index is incomplete"))
        scoped = self.find(starred=True, account="account1")
        self.assertIn("Not searched: account1", scoped["error"])
        self.assertTrue(scoped["notice"].startswith("The search index is incomplete"))

    def test_search_scoped_to_an_imap_account_or_folder_is_an_error_not_an_empty_answer(self):
        for scope in ({"account": "account1"}, {"folder": "INBOX"}, {"folder": "imap.example.test-1"}):
            with self.subTest(scope=scope):
                result = self.find(starred=True, unread=False, **scope)
                self.assertEqual((result["count"], result["results"]), (0, []))
                self.assertIn("Not searched: account1", result["error"])
                self.assertIn("search_live_email(unread=False, starred=True)", result["error"])
                self.assertIn("`tbmail search --live --read --starred`", result["error"])
        args = cli.parser().parse_args(["search", "--starred", "--keyword", "--folder", "INBOX"])
        self.assertTrue(cli.render(cli.dispatch(args), args).startswith("Error: Not searched: account1"))
        # A scope that holds nothing is simply empty.
        self.assertNotIn("error", self.find(unread=True, folder="Nowhere"))

    def test_messages_without_readable_state_are_left_out_and_counted(self):
        self.store("Mail/pop.example.test/Inbox", stored("pop-unread", 0), stored("no-header"))
        result = self.find(unread=True, folder="pop.example.test")
        self.assertEqual(self.found(result), ["<pop-unread@example.test>"])
        self.assertEqual(result["diagnostics"]["state"]["unknown_messages"], 1)
        self.assertIn("1 message(s) whose state could not be read", result["diagnostics"]["state"]["note"])
        self.assertEqual(self.found(self.find(unread=False, folder="pop.example.test")), [])

    def test_paged_search_takes_the_same_filters(self):
        page = server.search_page("wombat", filters={"unread": True, "starred": True}, deduplicate_threads=False)
        self.assertEqual([row["message_id"] for row in page["results"]], ["<both@example.test>"])
        self.assertTrue(page["freshness"]["current"])
        with self.assertRaisesRegex(ValueError, "Unsupported filters"):
            pagination.search_page("wombat", filters={"flagged": True})

    def test_paged_search_does_not_call_a_partial_state_answer_complete(self):
        every = {"deduplicate_threads": False}
        partial = server.search_page("wombat", filters={"unread": True}, **every)
        self.assertEqual((partial["count"], partial["coverage_complete"]), (2, False))
        self.assertNotIn("error", partial)
        # Nothing was left out of a search of the folders that keep the state.
        whole = server.search_page("wombat", filters={"unread": True, "folder": "Local Folders"}, **every)
        self.assertEqual((whole["count"], whole["coverage_complete"]), (2, True))
        self.assertTrue(server.search_page("wombat", **every)["coverage_complete"])
        # Like search_email: nothing searched keeps this state, which is not "no unread mail".
        for scope in ({"account": "account1"}, {"filters": {"folder": "INBOX"}}):
            with self.subTest(scope=scope):
                scope = {**scope, "filters": {"unread": True, **scope.get("filters", {})}}
                page = server.search_page("", **scope)
                self.assertEqual((page["count"], page["coverage_complete"]), (0, False))
                self.assertIn("Not searched: account1", page["error"])
                self.assertEqual(page["error"], server.search_email(
                    "", account=scope.get("account"), semantic=False, **scope["filters"])["error"])
        self.store("Mail/pop.example.test/Inbox", stored("pop-unread", 0), stored("no-header"))
        unknown = server.search_page("wombat", filters={"unread": True, "folder": "pop.example.test"}, **every)
        self.assertEqual((unknown["count"], unknown["coverage_complete"]), (1, False))

    def test_every_page_of_a_snapshot_says_its_state_was_not_current(self):
        self.patch_status(self.local, "read", 0)
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}):
            first = server.search_page("wombat", filters={"unread": True}, deduplicate_threads=False, limit=1)
        stale = {"count": 1, "folders": ["Local Folders/Saved"], "reason": "disabled"}
        self.assertEqual(first["freshness"]["state_stale"], stale)
        self.assertEqual(first["remaining_in_snapshot"], 1)
        # The second page holds flags from the same out-of-date state.
        second = server.search_page(cursor=first["next_cursor"], limit=1)
        self.assertEqual(second["freshness"], first["freshness"])

    def test_search_function_needs_no_profile_to_name_a_store(self):
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root / "missing")}):
            results = search.search("", use=("fts",), db_path=self.db, unread=True, folder="INBOX")
        self.assertEqual(list(results), [])
        self.assertEqual(results.diagnostics["state"]["excluded_accounts"], ["imap.example.test-1"])
        self.assertTrue(results.diagnostics["state"]["unavailable"])
