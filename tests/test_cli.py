import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from thunderbird_mcp import cli


class CliTests(unittest.TestCase):
    def test_send_without_confirmation_only_previews(self):
        with patch("thunderbird_mcp.server.get_draft", return_value={"draft_id": "abc", "body": "Reviewed text"}) as get, patch("thunderbird_mcp.server.send_draft") as send:
            result = cli.dispatch(cli.parser().parse_args(["send", "abc"]))
        get.assert_called_once_with("abc")
        send.assert_not_called()
        self.assertTrue(result["preview"])
        self.assertIn("--confirm", result["next_step"])

    def test_confirmed_send_dispatches_exact_draft(self):
        with patch("thunderbird_mcp.server.send_draft", return_value={"sent": True}) as send:
            self.assertTrue(cli.dispatch(cli.parser().parse_args(["send", "abc", "--confirm"]))["sent"])
        send.assert_called_once_with("abc", retry_failed=False)

    def test_reindex_passes_the_folder_selector(self):
        with patch("thunderbird_mcp.server.reindex", return_value={}) as reindex:
            cli.dispatch(cli.parser().parse_args(["reindex", "--folder", "example.test/INBOX"]))
            cli.dispatch(cli.parser().parse_args(["reindex", "--full"]))
        self.assertEqual(reindex.call_args_list[0].kwargs,
                         {"full": False, "embeddings": False, "folder": "example.test/INBOX"})
        self.assertEqual(reindex.call_args_list[1].kwargs, {"full": True, "embeddings": False, "folder": None})

    def test_reindex_and_folders_are_readable_and_locate_skipped_messages(self):
        args = cli.parser().parse_args(["reindex"])
        result = {"folders_indexed": 2, "folders_unchanged": 3, "messages_added": 7, "seconds": 0.5, "folders_deferred": 1,
                  "folders_state_refreshed": 1, "folders_removed": 1, "messages_removed": 4,
                  "deferred_folders": ["example.test/Busy"], "folders": [
                      {"folder": "example.test/INBOX", "indexed": 5, "in_file": 7, "skipped": {"unparseable": 1, "too_large": 1},
                       "skipped_at": [{"reason": "unparseable", "offset": 120, "bytes": 300, "error": "IndexError"},
                                      {"reason": "too_large", "file": "cur/big\x1b[2J", "bytes": 9}]},
                      {"folder": "example.test/Sent", "indexed": 2, "in_file": 2}]}
        self.assertEqual(cli.render(result, args).splitlines(), [
            "Parsed 2 folder(s) (7 messages) in 0.5s; 3 unchanged; read/starred state re-read in 1",
            "Removed 1 folder(s) no longer on disk (4 messages)",
            "example.test/INBOX: 5 indexed of 7 in the file",
            "  1 not indexed: could not be parsed",
            "  1 not indexed: over the size limit",
            "    unparseable at byte 120 (300 bytes, IndexError)",
            "    too_large at cur/big\\x1b[2J (9 bytes)",
            "example.test/Sent: 2 indexed of 2 in the file",
            "Changed while being read, previous index kept (run tbmail reindex again): example.test/Busy"])
        named = cli.render({**result, "folders": [], "deferred_folders": [], "profile": "/home/u/.thunderbird/a.default",
                            "profile_note": "Another profile also has mail."}, args).splitlines()
        self.assertEqual(named[-2:], ["Profile: /home/u/.thunderbird/a.default", "Another profile also has mail."])
        # A background build's answer, and live folders, have no such shape and stay JSON.
        self.assertEqual(json.loads(cli.render({"status": "started"}, args)), {"status": "started"})
        folders = cli.parser().parse_args(["folders"])
        self.assertEqual(json.loads(cli.render({"account_id": "a", "folders": []}, folders))["account_id"], "a")
        listed = {"folder_count": 1, "total_messages": 3, "folders": [{"folder": "example.test/Old", "messages": 3}]}
        self.assertEqual(cli.render(listed, folders).splitlines(),
                         ["1 folders, 3 messages indexed", "example.test/Old: 3 indexed"])
        self.assertEqual(json.loads(cli.render(listed, cli.parser().parse_args(["--json", "folders"]))), listed)

    def test_save_draft_dispatches_without_sending(self):
        with patch("thunderbird_mcp.server.save_draft_to_thunderbird", return_value={"saved": True}) as save, patch("thunderbird_mcp.server.send_draft") as send:
            self.assertTrue(cli.dispatch(cli.parser().parse_args(["save-draft", "abc"]))["saved"])
        save.assert_called_once_with("abc")
        send.assert_not_called()

    def test_native_draft_preview_directs_user_to_thunderbird(self):
        with patch("thunderbird_mcp.server.get_draft", return_value={"status": "saved_to_thunderbird"}):
            result = cli.dispatch(cli.parser().parse_args(["send", "abc"]))
        self.assertIn("Thunderbird", result["next_step"])
        self.assertNotIn("--confirm", result["next_step"])

    def test_unsuccessful_native_save_exits_nonzero(self):
        for result in ({"saved": False}, {"saved": None}, {"saved": True}):
            with self.subTest(result=result), patch.object(cli, "dispatch", return_value=result), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["save-draft", "abc"]), 0 if result["saved"] else 1)

    def test_body_stdin_and_attachment_argument(self):
        with patch("sys.stdin", io.StringIO("First line\nSecond line")), patch("thunderbird_mcp.server.draft_email", return_value={"draft_id": "abc"}) as draft:
            cli.dispatch(cli.parser().parse_args(["draft", "--to", "person@example.test", "--subject", "A subject", "--body-file", "-", "--attach", "file with spaces.txt"]))
        self.assertEqual(draft.call_args.kwargs["body"], "First line\nSecond line")
        self.assertEqual(draft.call_args.kwargs["attachments"], ["file with spaces.txt"])

    def test_json_before_and_after_subcommand(self):
        self.assertTrue(cli.parser().parse_args(["--json", "status"]).json)
        self.assertTrue(cli.parser().parse_args(["status", "--json"]).json)
        self.assertFalse(cli.parser().parse_args(["status"]).json)

    def test_message_terminal_controls_are_not_executed(self):
        output = cli.render({"subject": "mail\x1b]52;c;payload\x07", "body": "before\x1b[2Jafter\x9b"}, cli.parser().parse_args(["read", "1"]))
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\x07", output)
        self.assertNotIn("\x9b", output)
        self.assertIn("\\x1b", output)

    def test_json_escapes_terminal_controls_without_losing_unicode(self):
        value = {"body": "café\x9b\x1b"}
        text = cli.render(value, cli.parser().parse_args(["--json", "read", "1"]))
        self.assertNotIn("\x9b", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("café", text)
        self.assertEqual(json.loads(text), value)

    def test_search_reports_semantic_fallback(self):
        result = {"results": [], "diagnostics": {"warnings": ["Semantic search unavailable"]}}
        self.assertIn("Semantic search unavailable", cli.render(result, cli.parser().parse_args(["search", "test"])))

    def test_grouped_listing_says_what_the_limit_left_out_and_any_mode_does_not_claim_all(self):
        args = cli.parser().parse_args(["search", "--conversations", "--limit", "2"])
        row = {"id": 1, "date": "2026-11-05", "subject": "One", "from": "a@example.test", "folder": "INBOX"}
        grouped = {"count": 2, "results": [row, row], "diagnostics": {
            "listing": True, "keyword_matched": 50, "omitted_ranked_candidates": 28,
            "grouping": {"by": "conversation", "folded_messages": 20}}}
        self.assertEqual(cli.render(grouped, args).splitlines()[0],
                         "2 matches · one per conversation · 20 more matching message(s) are in these conversations; "
                         "--all-messages lists each · 28 more not shown; raise --limit")
        # A listing of messages, cut by the limit, in any match mode.
        args = cli.parser().parse_args(["search", "--match", "any", "--limit", "2"])
        listed = {"count": 2, "results": [row, row], "diagnostics": {
            "listing": True, "keyword_matched": 250, "omitted_ranked_candidates": 198, "grouping": {"by": "message"}}}
        self.assertEqual(cli.render(listed, args).splitlines()[0],
                         "2 matches · the newest of 250 messages; raise --limit or narrow with --since/--until")

    def test_reindex_text_shows_the_last_background_build_in_words(self):
        args = cli.parser().parse_args(["reindex"])
        result = {"folders_indexed": 0, "messages_added": 0, "seconds": 0.0, "folders_unchanged": 3}
        done = cli.render({**result, "last_background_build": {"messages_added": 12, "seconds": 3.4}}, args)
        self.assertEqual(done.splitlines()[-1], "Last background build: 12 messages in 3.4s")
        failed = cli.render({**result, "last_background_build": {"error": "No mail folders were found"}}, args)
        self.assertEqual(failed.splitlines()[-1], "Last background build failed: No mail folders were found")
        self.assertNotIn("{", done + failed)

    def test_live_search_refuses_the_grouping_it_cannot_do(self):
        with patch("thunderbird_mcp.server.search_live_email", return_value={"results": []}) as live:
            with self.assertRaisesRegex(ValueError, "--conversations groups a local search; omit --live"):
                cli.dispatch(cli.parser().parse_args(["search", "--live", "--conversations", "x"]))
            # Live search lists every message anyway.
            cli.dispatch(cli.parser().parse_args(["search", "--live", "--all-messages", "x"]))
        live.assert_called_once()

    def test_search_shows_the_spelling_it_also_searched_for(self):
        args = cli.parser().parse_args(["search", "cooking"])
        row = {"id": 17, "date": "2026-11-05", "subject": "Booking confirmation", "from": "a@example.test", "folder": "INBOX"}
        rendered = cli.render({"count": 1, "results": [row],
                               "diagnostics": {"spelling_corrections": {"cooking": "booking"}}}, args).splitlines()
        self.assertEqual(rendered[:2], ["1 matches", 'Also searched for "booking", the closest word in the mail to "cooking".'])
        plain = cli.render({"count": 1, "results": [row], "diagnostics": {"spelling_corrections": {}}}, args)
        self.assertNotIn("Also searched", plain)

    def test_search_says_what_to_do_about_a_folder_it_could_not_refresh(self):
        args = cli.parser().parse_args(["search", "test"])

        def line(**freshness):
            return cli.render({"results": [], "freshness": {"current": False, **freshness}}, args).splitlines()[-1]
        stale = {"count": 1, "folders": ["mail.example.test/INBOX"]}
        # A reason code alone tells a newcomer nothing: an upgraded index with a large INBOX reports this one.
        self.assertEqual(line(stale={**stale, "reason": "needs_background_refresh"}, last_indexed="2026-12-18T10:00:00+00:00"),
                         "Index: 1 changed folder(s) not refreshed (too large to refresh during a search; run "
                         "`tbmail reindex`): mail.example.test/INBOX · last indexed 2026-12-18T10:00:00+00:00")
        self.assertIn("(not done within the search's time limit; run `tbmail reindex`)",
                      line(stale={**stale, "reason": "time_budget"}))
        self.assertIn("(another process is using the index; search again shortly)",
                      line(state_stale={**stale, "reason": "index_busy"}))
        self.assertIn("(background_build)", line(stale={**stale, "reason": "background_build"}))  # the notice explains it
        self.assertIn("1 folder(s) await a full refresh (`tbmail reindex`) for in-place changes",
                      line(pending_full_refresh=1))

    def test_search_joins_words_and_preserves_filters(self):
        with patch("thunderbird_mcp.server.search_email", return_value={"results": []}) as search:
            cli.dispatch(cli.parser().parse_args(["search", "project", "meeting", "from:example", "--limit", "4"]))
        self.assertEqual(search.call_args.args, ("project meeting from:example",))
        self.assertEqual(search.call_args.kwargs["limit"], 4)

    def test_search_passes_the_match_mode_and_explains_the_tiers(self):
        with patch("thunderbird_mcp.server.search_email", return_value={"results": []}) as search:
            cli.dispatch(cli.parser().parse_args(["search", '"exact phrase"', "subject:report", "--match", "any"]))
            cli.dispatch(cli.parser().parse_args(["search", "report"]))
        self.assertEqual(search.call_args_list[0].args, ('"exact phrase" subject:report',))
        self.assertEqual([call.kwargs["match"] for call in search.call_args_list], ["any", "auto"])
        with self.assertRaises(ValueError):
            cli.dispatch(cli.parser().parse_args(["search", "report", "--live", "--match", "all"]))
        args = cli.parser().parse_args(["search", "report"])
        self.assertIn("these are related", cli.render({"results": [], "diagnostics": {"tier": "related"}}, args))
        withheld = cli.render({"results": [], "diagnostics": {"tier": "exact", "related_withheld": 2}}, args)
        self.assertIn("2 related results not shown; add --match any", withheld)
        self.assertNotIn("these are related", withheld)

    def test_search_grouping_flags_and_default(self):
        for flags, expected in (([], None), (["--all-messages"], False), (["--conversations"], True)):
            with self.subTest(flags=flags), \
                    patch("thunderbird_mcp.server.search_email", return_value={"results": []}) as search:
                cli.dispatch(cli.parser().parse_args(["search", "report", *flags]))
                self.assertIs(search.call_args.kwargs["deduplicate_threads"], expected)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.parser().parse_args(["search", "--all-messages", "--conversations"])

    def test_search_heading_says_what_the_count_leaves_out(self):
        args = cli.parser().parse_args(["search", "report", "--limit", "20"])
        row = {"id": 1, "subject": "Budget", "more_in_conversation": 2}
        grouped = cli.render({"count": 1, "results": [row], "diagnostics": {
            "listing": False, "grouping": {"by": "conversation", "folded_messages": 2},
            "omitted_ranked_candidates": 3}}, args)
        self.assertIn("1 matches · one per conversation · 2 more matching message(s) are in these conversations; "
                      "--all-messages lists each · 3 more not shown; raise --limit", grouped.splitlines()[0])
        self.assertIn("+2 more matching in this conversation", grouped)
        listing = {"listing": True, "grouping": {"by": "message", "folded_messages": 0}}
        whole = cli.render({"count": 45, "results": [], "diagnostics": {
            **listing, "keyword_matched": 45, "duplicate_copies": 1, "folders_searched": {"count": 3, "folders": [
                {"folder": "example.test/INBOX", "messages": 46}, {"folder": "Local Folders/Inbox", "messages": 5}]}}}, args)
        self.assertEqual(whole.splitlines()[:2], [
            "45 matches · every message, newest first · 1 further copies with the same Message-ID not listed",
            "In 3 folder(s): example.test/INBOX (46), Local Folders/Inbox (5) and 1 more"])
        cut = {"count": 20, "results": [], "diagnostics": {**listing, "keyword_matched": 110}}
        self.assertIn("the newest of 110 messages; raise --limit or narrow with --since/--until", cli.render(cut, args))
        full = cli.parser().parse_args(["search", "--limit", "100"])
        self.assertIn("the newest of 110 messages; narrow with", cli.render({**cut, "count": 100}, full))
        # A live result has no local diagnostics and keeps its own heading.
        self.assertEqual(cli.render({"count": 0, "results": [], "source": "imap"}, args).splitlines()[0],
                         "0 matches (live IMAP)")

    def test_search_can_list_recent_mail_without_semantics(self):
        with patch("thunderbird_mcp.server.search_email", return_value={"results": []}) as search:
            cli.dispatch(cli.parser().parse_args(["search", "--keyword", "--all-messages", "--sender", "person"]))
        self.assertEqual(search.call_args.args, ("",))
        self.assertFalse(search.call_args.kwargs["semantic"])
        self.assertIs(search.call_args.kwargs["deduplicate_threads"], False)
        self.assertEqual(search.call_args.kwargs["sender"], "person")

    def test_live_search_keeps_folder_operator_and_account_selection(self):
        with patch("thunderbird_mcp.server.search_live_email", return_value={"results": []}) as search:
            cli.dispatch(cli.parser().parse_args(["search", "folder:Archive", "receipt", "--live", "--account", "account2", "--unread"]))
        self.assertEqual(search.call_args.args, ("folder:Archive receipt",))
        self.assertIsNone(search.call_args.kwargs["folder"])
        self.assertEqual(search.call_args.kwargs["account"], "account2")
        self.assertTrue(search.call_args.kwargs["unread"])

    def test_local_search_attachment_and_account_filters(self):
        with patch("thunderbird_mcp.server.search_email", return_value={"results": []}) as search:
            cli.dispatch(cli.parser().parse_args(["search", "report", "--has-attachment", "--attachment", "notes.pdf", "--account", "account2"]))
        self.assertTrue(search.call_args.kwargs["has_attachment"])
        self.assertEqual(search.call_args.kwargs["attachment"], "notes.pdf")
        self.assertEqual(search.call_args.kwargs["account"], "account2")

    def test_search_rejects_filters_that_do_not_apply_to_source(self):
        for args in (["--live", "--has-attachment"], ["--live", "--attachment", "a.pdf"], ["--subject", "meeting"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                cli.dispatch(cli.parser().parse_args(["search", *args]))

    def test_read_and_starred_flags_reach_local_and_live_search(self):
        for flags, expected in ((["--unread"], (True, None)), (["--read", "--starred"], (False, True)),
                                (["--unstarred"], (None, False)), ([], (None, None))):
            for live in ([], ["--live"]):
                target = "search_live_email" if live else "search_email"
                with self.subTest(flags=flags, live=live), \
                        patch(f"thunderbird_mcp.server.{target}", return_value={"results": []}) as search:
                    cli.dispatch(cli.parser().parse_args(["search", "report", *flags, *live]))
                self.assertEqual((search.call_args.kwargs["unread"], search.call_args.kwargs["starred"]), expected)
        for conflict in (["--unread", "--read"], ["--starred", "--unstarred"]):
            with self.subTest(conflict=conflict), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                cli.parser().parse_args(["search", *conflict])

    def test_oauth_import_reads_stdin_without_returning_token(self):
        output = io.StringIO()
        secret = "synthetic-access-token"
        with patch("sys.stdin", io.StringIO(json.dumps({"access_token": secret}))), \
             patch("thunderbird_mcp.outgoing.account_config", return_value={"account_id": "account2"}), \
             patch("thunderbird_mcp.oauth.store_token", return_value={"stored": True}) as store, \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["auth-import", "--account", "account2", "--protocol", "smtp", "--token-file", "-"]), 0)
        self.assertEqual(store.call_args.args, ({"account_id": "account2"}, "smtp", {"access_token": secret}))
        self.assertNotIn(secret, output.getvalue())

    def test_invalid_oauth_json_does_not_echo_input(self):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO("synthetic-secret-with-invalid-json")), \
             patch("thunderbird_mcp.outgoing.account_config", return_value={}), \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["auth-import", "--token-file", "-"]), 1)
        self.assertNotIn("synthetic-secret", output.getvalue())

    def test_password_stdin_preserves_spaces_and_keeps_output_redacted(self):
        output = io.StringIO()
        with patch("sys.stdin", io.StringIO("synthetic password  \n")), \
             patch("thunderbird_mcp.outgoing.account_config", return_value={"account_id": "account2"}), \
             patch("thunderbird_mcp.outgoing.store_password", return_value={"stored": True}) as store, \
             contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["password-set", "--account", "account2", "--protocol", "smtp", "--stdin"]), 0)
        self.assertEqual(store.call_args.args, ({"account_id": "account2"}, "smtp", "synthetic password  "))
        self.assertNotIn("synthetic password", output.getvalue())

    def test_send_preview_preserves_prior_delivery_audit(self):
        audit = {"sent": True, "sent_copy_saved": False}
        with patch("thunderbird_mcp.server.get_draft", return_value={"status": "sent", "delivery": audit}):
            result = cli.dispatch(cli.parser().parse_args(["send", "abc"]))
        self.assertTrue(result["preview"])
        self.assertEqual(result["delivery"], audit)

    def test_failed_health_or_incomplete_delivery_has_nonzero_exit(self):
        cases = [(["status"], {"ok": False}), (["send", "abc", "--confirm"], {"status": "partially_sent", "sent": True}), (["send", "abc", "--confirm"], {"status": "uncertain", "sent": None})]
        for args, result in cases:
            with self.subTest(result=result), patch("thunderbird_mcp.cli.dispatch", return_value=result), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(args), 1)

    def test_lookup_failure_has_no_traceback(self):
        output = io.StringIO()
        with patch("thunderbird_mcp.cli.dispatch", side_effect=LookupError("message missing")), contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["read", "missing"]), 1)
        self.assertIn("Error: message missing", output.getvalue())

    def test_errors_are_nonzero_machine_readable(self):
        output = io.StringIO()
        with patch("thunderbird_mcp.cli.dispatch", side_effect=ValueError("bad reference")), contextlib.redirect_stdout(output):
            result = cli.main(["--json", "read", "missing"])
        self.assertEqual(result, 1)
        self.assertEqual(json.loads(output.getvalue()), {"error": "bad reference"})

    def test_attachment_export_passes_explicit_absolute_destination(self):
        with tempfile.TemporaryDirectory() as root, patch("thunderbird_mcp.server.export_attachment", return_value={"saved": True}) as export:
            destination = str(Path(root) / "attachment.pdf")
            cli.dispatch(cli.parser().parse_args(["export-attachment", "thunderbird://key", "part-1", destination]))
        export.assert_called_once_with("thunderbird://key", "part-1", destination=destination)


if __name__ == "__main__":
    unittest.main()
