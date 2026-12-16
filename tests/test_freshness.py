"""Refresh-on-search, freshness reporting and the opt-in live INBOX top-up, on synthetic mail."""

import contextlib
import os
import time
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, index, live, outgoing, server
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
        self.inbox = self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget")])
        self.folder("Archive", [mail("archived", subject="Archived", body="Wombat history")])
        self.refresh()
        self.arrive()

    def arrive(self):
        """Thunderbird downloads a new message into INBOX after the last refresh."""
        self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget"),
                              mail("new", subject="Platypus invoice", body="Platypus payment due",
                                   Date="Tue, 15 Dec 2026 10:00:00 +0000")])
        later = time.time() + 5
        os.utime(self.inbox, (later, later))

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
        def slow(path):
            for message in original(path):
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
