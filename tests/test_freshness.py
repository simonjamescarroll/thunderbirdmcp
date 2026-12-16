"""Refresh-on-search, freshness reporting and the opt-in live INBOX top-up, on synthetic mail."""

import contextlib
import mailbox
import os
import sqlite3
import time
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, index, live, maildir, outgoing, server
from test_accounts import account_prefs
from test_index import MailFixture, mail
from test_live import FakeIMAP


class FreshnessTests(MailFixture):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {
            "TB_PROFILE": str(self.profile), "TB_MAIL_INDEX_DB": str(self.db),
            "TB_OUTBOX_DB": str(self.root / "outbox.sqlite"),
            "TB_SEARCH_SNAPSHOTS_DB": str(self.root / "snapshots.sqlite")}, clear=True)
        for context in (environment, patch.object(outgoing, "_prefs", return_value=account_prefs()),
                        patch.dict(server._build, clear=True), patch.dict(freshness._interrupted, clear=True)):
            context.start()
            self.addCleanup(context.stop)
        self.account = self.profile / "ImapMail" / "imap.example.test-1"
        self.inbox = self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget",
                                                **{"X-Mozilla-Status": "0000"})])
        self.folder("Archive", [mail("archived", subject="Archived", body="Wombat history")])
        self.refresh()
        self.arrive()

    def touch(self, path, seconds=5):
        later = time.time() + seconds
        os.utime(path, (later, later))

    def append(self, *messages, raw=b""):
        """Append the way Thunderbird does: at the end, never rewriting the prefix."""
        box = mailbox.mbox(self.inbox)
        for message in messages:
            box.add(message)
        box.flush()
        box.close()
        with open(self.inbox, "ab") as stream:
            stream.write(raw)
        self.touch(self.inbox)

    def arrive(self):
        """Thunderbird downloads a new message into INBOX after the last refresh."""
        self.append(mail("new", subject="Platypus invoice", body="Platypus payment due",
                         Date="Tue, 15 Dec 2026 10:00:00 +0000"))

    def ids(self):
        conn = index.connect(self.db, read_only=True)
        try:
            return {row["message_id"] or row["subject"]: row["id"] for row in conn.execute(
                "SELECT id,message_id,subject FROM emails WHERE folder LIKE '%/INBOX'")}
        finally:
            conn.close()

    def inbox_rows(self):
        return [row for row in self.rows() if row["folder"].endswith("/INBOX")]

    def search(self, **kwargs):
        return server.search_email("platypus", semantic=False, **kwargs)

    def test_changed_folder_is_refreshed_and_the_new_message_found_without_reparsing_others(self):
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            result = self.search()
        self.assertEqual([call.args[0] for call in parsed.call_args_list], [self.inbox])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["results"][0]["subject"], "Platypus invoice")
        self.assertTrue(result["freshness"]["current"])
        self.assertEqual(result["freshness"]["refreshed"], 1)
        self.assertNotIn("stale", result["freshness"])
        with patch.object(index, "_iter_messages") as parsed:
            again = self.search()
        parsed.assert_not_called()
        self.assertNotIn("refreshed", again["freshness"])
        semantic = server.search_email("wombat")
        self.assertTrue(semantic["freshness"]["current"])

    def test_semantic_search_says_new_mail_needs_embeddings(self):
        result = server.search_email("platypus")
        self.assertIn("thunderbird-mcp-embed", result["freshness"]["note"])

    def test_exhausted_budget_is_reported_and_not_retried_for_the_same_folder_state(self):
        def slow(path, *tail):
            for message in original(path, *tail):
                time.sleep(0.2)
                yield message
        original = index._iter_messages
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
                patch.object(index, "_iter_messages", side_effect=slow) as parsed:
            result = self.search()
            self.assertEqual(parsed.call_count, 1)
            again = self.search()
            self.assertEqual(parsed.call_count, 1)
        self.assertEqual(result["count"], 0)
        for response in (result, again):
            self.assertFalse(response["freshness"]["current"])
            self.assertEqual(response["freshness"]["stale"],
                             {"count": 1, "folders": ["imap.example.test-1/INBOX"], "reason": "time_budget"})
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}):
            disabled = self.search()
        self.assertEqual(disabled["freshness"]["stale"]["reason"], "disabled")

    def test_running_background_build_means_no_refresh(self):
        server._build.update(started=time.time(), folders_started=1)
        with patch.object(index, "reindex") as reindex:
            result = self.search()
        reindex.assert_not_called()
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["freshness"]["stale"]["reason"], "background_build")
        self.assertIn("still being built", result["notice"])

    def test_policy_without_index_capability_only_reports_staleness(self):
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "search_email"}), \
                patch.object(index, "_iter_messages") as parsed:
            result = self.search()
        parsed.assert_not_called()
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["freshness"]["stale"]["reason"], "not_permitted")

    def test_refresh_error_still_returns_existing_results(self):
        with patch.object(index, "reindex", side_effect=RuntimeError("disk trouble")):
            result = server.search_email("wombat", semantic=False)
        self.assertEqual(result["count"], 2)
        self.assertIn("disk trouble", result["freshness"]["error"])
        self.assertEqual(result["freshness"]["stale"]["reason"], "error")

    def test_concurrent_writer_holding_the_index_is_reported_as_busy(self):
        writer = index.connect(self.db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.2"}):
                result = server.search_email("wombat", semantic=False)
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["freshness"]["stale"]["reason"], "index_busy")
        self.assertEqual(self.search()["count"], 1)

    def test_quiet_store_suggests_live_search(self):
        old = time.time() - 3 * 86400
        for path in (self.inbox, self.account / "Archive"):
            os.utime(path, (old, old))
        result = self.search()
        self.assertIn("search_live_email", result["freshness"]["hint"])

    def test_search_page_reports_freshness_for_new_local_searches_only(self):
        first = server.search_page("platypus wombat", limit=1)
        self.assertTrue(first["freshness"]["current"])
        self.assertEqual(first["freshness"]["refreshed"], 1)
        self.assertNotIn("freshness", server.search_page(cursor=first["next_cursor"], limit=1))

    def test_cli_mirrors_freshness_in_one_line_and_json(self):
        args = cli.parser().parse_args(["search", "platypus", "--keyword"])
        result = cli.dispatch(args)
        rendered = cli.render(result, args).splitlines()
        lines = [line for line in rendered if line.startswith("Index:")]
        self.assertEqual(len(lines), 1)
        self.assertIn("refreshed 1 folder(s)", lines[0])
        json_args = cli.parser().parse_args(["--json", "search", "platypus", "--keyword"])
        self.assertIn('"freshness"', cli.render(cli.dispatch(json_args), json_args))

    def test_live_inbox_is_off_by_default(self):
        with patch.object(live.imap, "session", side_effect=AssertionError("network touched")):
            result = self.search()
        self.assertNotIn("live_inbox", result)

    def test_live_inbox_lists_newer_mail_and_reports_each_account_failure(self):
        connection = FakeIMAP({3: mail("old", subject="Quarterly report"),
                               9: mail("server-only", subject="Platypus reminder",
                                       Date="Wed, 16 Dec 2026 08:00:00 +0000")})

        def session(*, config):
            if config["account_id"] == "account2":
                raise OSError("synthetic network failure")
            return contextlib.nullcontext(connection)

        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}), \
                patch.object(live.imap, "session", side_effect=session):
            result = self.search(live_inbox=True)
        inbox = result["live_inbox"]
        self.assertEqual([row["subject"] for row in inbox["results"]], ["Platypus reminder"])
        self.assertEqual(inbox["accounts"][0]["account_id"], "account1")
        self.assertEqual(inbox["accounts"][0]["count"], 1)
        self.assertEqual(inbox["accounts"][1]["account_id"], "account2")
        self.assertIn("Live IMAP request failed", inbox["accounts"][1]["error"])
        searches = [call for call in connection.calls if call[0] == "SEARCH"]
        self.assertIn("SENTSINCE", searches[0])
        self.assertEqual(result["count"], 0)  # Not merged into the ranked local results.

    def test_appended_mail_is_indexed_from_the_tail_and_a_full_refresh_keeps_its_ids(self):
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            result = self.search()
        self.assertEqual(len(parsed.call_args_list), 1)
        self.assertEqual(len(parsed.call_args.args), 3)  # From the last indexed message, not the start.
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["freshness"]["current"])
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)
        tail_ids, reference = self.ids(), result["results"][0]["reference"]

        stats = self.refresh()  # The timer's unbounded refresh still reconciles INBOX.
        self.assertEqual((stats.folders_indexed, stats.folders_skipped), (1, 1))
        self.assertEqual(self.ids(), tail_ids)
        rows = self.inbox_rows()
        self.assertEqual(len(rows), len({row["stable_key"] for row in rows}))
        self.assertEqual(len(rows), 2)
        after = self.search()
        self.assertEqual(after["results"][0]["reference"], reference)
        self.assertNotIn("pending_full_refresh", after["freshness"])

    def test_status_flag_rewritten_in_place_is_not_reported_stale(self):
        self.refresh()
        data = self.inbox.read_bytes()
        self.assertEqual(data.count(b"X-Mozilla-Status: 0000"), 1)
        self.inbox.write_bytes(data.replace(b"X-Mozilla-Status: 0000", b"X-Mozilla-Status: 0001"))
        self.touch(self.inbox, 10)
        with patch.object(index, "_iter_messages") as parsed:
            result = self.search()
        parsed.assert_not_called()
        self.assertTrue(result["freshness"]["current"])
        self.assertNotIn("stale", result["freshness"])
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)
        args = cli.parser().parse_args(["search", "platypus", "--keyword"])
        self.assertIn("await a full refresh", cli.render(cli.dispatch(args), args))

    def test_expunged_mail_is_removed_by_the_next_full_refresh_after_a_tail_refresh(self):
        self.search()
        data = self.inbox.read_bytes()
        self.inbox.write_bytes(data.replace(b"X-Mozilla-Status: 0000", b"X-Mozilla-Status: 0008"))
        self.touch(self.inbox, 10)
        self.assertEqual(server.search_email("quarterly", semantic=False)["count"], 1)
        self.refresh()
        self.assertNotIn("<old@example.test>", self.ids())
        self.assertIn("<new@example.test>", self.ids())

    def test_message_indexed_mid_write_is_completed_with_the_same_id(self):
        self.refresh()
        message = mail(None, subject="Echidna notes", body="Echidna first half. Final word numbat.")
        whole = b"From MAILER-DAEMON Wed Dec 16 08:00:00 2026\n" + message.as_bytes() + b"\n"
        cut = whole.index(b"Final word")
        self.append(raw=whole[:cut])
        partial = server.search_email("echidna", semantic=False)
        self.assertEqual(partial["count"], 1)
        self.assertEqual(server.search_email("numbat", semantic=False)["count"], 0)
        truncated_id = partial["results"][0]["id"]

        self.append(raw=whole[cut:])
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            completed = server.search_email("numbat", semantic=False)
        self.assertGreater(parsed.call_args.args[1], 0)  # A tail pass from the truncated message.
        self.assertEqual(completed["count"], 1)
        self.assertEqual(completed["results"][0]["id"], truncated_id)
        self.assertEqual(len([row for row in self.inbox_rows() if row["subject"] == "Echidna notes"]), 1)
        self.refresh()
        self.assertEqual(server.search_email("numbat", semantic=False)["results"][0]["id"], truncated_id)

    def test_rewritten_prefix_falls_back_to_a_full_parse(self):
        before = self.ids()["<old@example.test>"]
        # Compaction-like rewrite that also grew the file: the prefix moved.
        self.folder("INBOX", [mail("inserted", subject="Inserted", body="Kangaroo " * 50),
                              mail("old", subject="Quarterly report", body="Wombat budget"),
                              mail("new", subject="Platypus invoice", body="Platypus payment due")])
        self.touch(self.inbox)
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            result = self.search()
        self.assertEqual(parsed.call_args.args, (self.inbox,))  # Whole file, not a tail.
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["freshness"]["current"])
        self.assertNotIn("pending_full_refresh", result["freshness"])
        self.assertEqual(self.ids()["<old@example.test>"], before)

    def test_index_from_before_the_tail_columns_keeps_working_without_a_rebuild(self):
        conn = sqlite3.connect(self.db)
        conn.executescript("ALTER TABLE folders DROP COLUMN tail_size; ALTER TABLE folders DROP COLUMN dir_mtime;"
                           "PRAGMA user_version=3;")
        conn.close()
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            first = server.search_page("platypus")
        self.assertEqual(first["count"], 1)
        self.assertEqual([call.args[0] for call in parsed.call_args_list], [self.inbox])
        self.assertEqual(len(parsed.call_args.args), 3)
        conn = index.connect(self.db, read_only=True)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], index.SCHEMA_VERSION)
        finally:
            conn.close()

    def test_maildir_freshness_check_does_not_list_message_files(self):
        folder = self.account / "Notes"
        for name in ("cur", "new", "tmp"):
            (folder / name).mkdir(parents=True)
        (folder / "cur" / "1").write_bytes(mail("note", subject="Note", body="Wallaby").as_bytes())
        self.refresh()
        with patch.object(maildir, "snapshot", wraps=maildir.snapshot) as snapshot:
            unchanged = server.search_email("wallaby", semantic=False)
        snapshot.assert_not_called()
        self.assertEqual(unchanged["count"], 1)
        (folder / "cur" / "2").write_bytes(mail("note2", subject="Note two", body="Wallaby quokka").as_bytes())
        self.touch(folder / "cur")
        with patch.object(maildir, "snapshot", wraps=maildir.snapshot) as snapshot:
            changed = server.search_email("quokka", semantic=False)
        snapshot.assert_called()
        self.assertEqual(changed["count"], 1)
        self.assertTrue(changed["freshness"]["current"])
