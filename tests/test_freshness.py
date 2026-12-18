"""Refresh-on-search, freshness reporting and the opt-in live INBOX top-up, on synthetic mail."""

import contextlib
import datetime as dt
import mailbox
import os
import shutil
import sys
import sqlite3
import threading
import time
import unittest
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, imap, index, live, maildir, oauth, outgoing, server, status
from test_accounts import account_prefs
from test_index import FakeClock, MailFixture, mail
from test_live import FakeIMAP


def html_report(word):
    """A message with over 64 KiB of markup before its only distinctive text."""
    message = mail(None, subject="Long report",
                   body='<div class="filler"></div>\n' * 4000 + f"<p>Closing word {word}.</p>\n")
    message.replace_header("Content-Type", 'text/html; charset="utf-8"')
    return message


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

    def test_folder_operator_inside_a_quoted_phrase_does_not_narrow_the_refresh(self):
        result = server.search_email('"see folder:Archive today"', semantic=False)
        self.assertEqual(result["freshness"]["refreshed"], 1)
        self.assertTrue(result["freshness"]["current"])
        # The same reading for the live top-up: a phrase is not a malformed filter.
        with patch.object(live, "search_email", return_value={"results": []}) as asked:
            inbox = freshness.live_inbox('"note to: all staff" after:2026-12-01', account="account1")
        self.assertNotIn("error", inbox)
        self.assertEqual(asked.call_args.kwargs["since"], "2026-12-15")

    def test_semantic_search_says_new_mail_needs_embeddings(self):
        result = server.search_email("platypus")
        self.assertIn("thunderbird-mcp-embed", result["freshness"]["note"])

    def test_exhausted_budget_is_reported_and_not_retried_for_the_same_folder_state(self):
        def slow(path, *tail, **options):
            for message in original(path, *tail, **options):
                clock.advance(0.2)
                yield message
        original, clock = index._iter_messages, FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}), \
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
        first = server.search_page("wombat", limit=1)
        self.assertTrue(first["freshness"]["current"])
        self.assertEqual(first["freshness"]["refreshed"], 1)
        # A later page reports the snapshot's freshness; it does not refresh or check again.
        self.arrive()
        with patch.object(freshness, "check", side_effect=AssertionError("must not check")):
            self.assertEqual(server.search_page(cursor=first["next_cursor"], limit=1)["freshness"], first["freshness"])

    def test_indexed_folders_of_a_missing_mail_directory_are_not_called_current(self):
        def wombat(**scope):
            return server.search_email("wombat", semantic=False, deduplicate_threads=False, **scope)
        self.search()  # indexes the mail that arrived
        self.account = self.profile / "Mail" / "Local Folders"
        self.account.mkdir(parents=True)
        self.folder("Notes", [mail("note", subject="Note", body="Wombat note")])
        self.refresh()
        away = self.profile / "ImapMail.away"
        (self.profile / "ImapMail").rename(away)  # unmounted for a moment; Local Folders is still there
        for scope, count, absent in (({}, 3, 2), ({"folder": "INBOX"}, 1, 1)):
            with self.subTest(scope=scope):
                found = wombat(**scope)
                self.assertEqual(found["count"], count)  # still searched, from the index as it is
                fresh = found["freshness"]
                self.assertFalse(fresh["current"])
                self.assertEqual(fresh["absent"]["count"], absent)
                self.assertIn("imap.example.test-1/INBOX", fresh["absent"]["folders"])
                self.assertIsNotNone(fresh["last_indexed"])
        args = cli.parser().parse_args(["search", "wombat", "--keyword", "--folder", "INBOX"])
        self.assertIn("\nIndex: the mail directory of 1 indexed folder(s) is missing, so they are searched as last "
                      "indexed: imap.example.test-1/INBOX · last indexed 2", cli.render(cli.dispatch(args), args))
        # A search of the folders that are there says nothing of it, and all is well once it is back.
        self.assertEqual((wombat(folder="Notes")["freshness"]["current"], "absent" in wombat(folder="Notes")["freshness"]),
                         (True, False))
        away.rename(self.profile / "ImapMail")
        self.assertEqual((wombat()["freshness"]["current"], "absent" in wombat()["freshness"]), (True, False))

    def test_filter_that_matches_no_folder_is_not_a_profile_without_mail(self):
        # The profile has downloaded mail; only this folder or account filter finds none of it.
        for scope in ({"folder": "NoSuchFolder"}, {"account": "account2"}):
            with self.subTest(scope=scope):
                found = server.search_email("platypus", semantic=False, **scope)
                self.assertEqual(found["count"], 0)
                self.assertNotIn("error", found["freshness"])
                self.assertTrue(found["freshness"]["current"])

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

        def session(*, config, deadline=None):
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

    def test_a_tail_refresh_drops_the_parse_record_until_the_folder_is_parsed_in_full(self):
        def recorded():
            conn = index.connect(self.db, read_only=True)
            try:
                return status.folder_audits(conn).get("imap.example.test-1/INBOX")
            finally:
                conn.close()
        self.refresh()
        self.assertEqual(recorded(), {"in_file": 2})
        self.append(mail("later", subject="Echidna", body="Echidna"))
        self.search()  # Indexes the appended message only: the whole file was not read.
        self.assertIsNone(recorded())
        self.assertEqual(self.refresh().audits["imap.example.test-1/INBOX"].found, 3)
        self.assertEqual(recorded(), {"in_file": 3})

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
        self.assertEqual(result["freshness"]["pending_full_refresh"], 1)  # Attachments, flags: timer.
        self.assertEqual(self.ids()["<old@example.test>"], before)

    def test_index_from_before_the_tail_columns_keeps_working_without_a_rebuild(self):
        self.downgrade_to_version_3()
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            first = server.search_page("platypus")
        self.assertEqual(first["count"], 1)
        # Only the changed folder is parsed, in full: old rows carry no anchor yet.
        self.assertEqual([call.args for call in parsed.call_args_list], [(self.inbox,)])
        conn = index.connect(self.db, read_only=True)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], index.SCHEMA_VERSION)
        finally:
            conn.close()
        self.append(mail("next", subject="Next", body="Bandicoot"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.assertEqual(server.search_email("bandicoot", semantic=False)["count"], 1)
        self.assertEqual(len(parsed.call_args.args), 3)

    def simulate_old_writer(self, folder):
        """A version-3 process re-parsed the folder: only size and mtime change."""
        state = folder.stat()
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE folders SET size=?, mtime=? WHERE path=?", (state.st_size, state.st_mtime, str(folder)))
        conn.commit()
        conn.close()

    def test_old_writer_leaves_no_permanent_false_staleness(self):
        self.search()  # Tail pass: tail state ahead of the row's baseline.
        self.simulate_old_writer(self.inbox)
        self.assertTrue(self.search()["freshness"]["current"])
        self.refresh()  # Skips INBOX as unchanged and repairs its tail state.
        self.append(mail("next", subject="Next", body="Bandicoot"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.assertEqual(server.search_email("bandicoot", semantic=False)["count"], 1)
        self.assertEqual(len(parsed.call_args.args), 3)

    def test_old_writer_after_compaction_does_not_hide_regrown_mail(self):
        self.search()
        tail_size = self.inbox.stat().st_size
        # Compaction dropped "new", and the old version re-indexed the smaller file.
        self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget",
                                   **{"X-Mozilla-Status": "0000"})])
        self.simulate_old_writer(self.inbox)
        # New mail grows the file back to exactly the size the tail pass indexed.
        regrown = mail("newx", subject="Platypus invoicx", body="Numbat payments due",
                       Date="Tue, 15 Dec 2026 10:00:00 +0000")
        self.append(regrown)
        self.assertEqual(self.inbox.stat().st_size, tail_size)
        result = server.search_email("numbat", semantic=False)
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["freshness"]["current"])

    @contextlib.contextmanager
    def recorded_file_access(self):
        touched = []
        real = {name: getattr(os, name) for name in ("scandir", "listdir", "stat", "lstat")}

        def recorder(name):
            def call(path=".", *args, **kwargs):
                touched.append((name, Path(os.fsdecode(path))))
                return real[name](path, *args, **kwargs)
            return call

        with contextlib.ExitStack() as stack:
            for name in real:
                stack.enter_context(patch.object(os, name, recorder(name)))
            yield touched

    def make_maildir(self, name="Notes", count=40):
        folder = self.account / name
        for subdir in ("cur", "new", "tmp"):
            (folder / subdir).mkdir(parents=True)
        for number in range(count):
            (folder / "cur" / str(number)).write_bytes(mail(f"{name}{number}", body="Wallaby").as_bytes())
        return folder

    def message_file_access(self, touched):
        """Listings of Maildir message directories, and stats of files inside them."""
        def inside(path):
            return path.is_relative_to(self.profile) and {"cur", "new", "tmp"} & set(path.relative_to(self.profile).parts)
        listed = [path for name, path in touched if name in ("scandir", "listdir") and inside(path)]
        statted = [path for name, path in touched if name in ("stat", "lstat") and inside(path.parent)]
        return listed, statted

    def test_maildir_freshness_check_does_not_list_message_files(self):
        folder = self.account / "Notes"
        for name in ("cur", "new", "tmp"):
            (folder / name).mkdir(parents=True)
        (folder / "cur" / "1").write_bytes(mail("note", subject="Note", body="Wallaby").as_bytes())
        for number in range(2, 40):
            (folder / "cur" / str(number)).write_bytes(mail(f"n{number}", body="Filler").as_bytes())
        self.refresh()
        with self.recorded_file_access() as touched:
            unchanged = server.search_email("wallaby", semantic=False)
        self.assertTrue(touched)  # The recorder saw the discovery.
        self.assertEqual(self.message_file_access(touched), ([], []))
        self.assertEqual(unchanged["count"], 1)
        (folder / "cur" / "2").write_bytes(mail("note2", subject="Note two", body="Wallaby quokka").as_bytes())
        self.touch(folder / "cur")
        with patch.object(maildir, "snapshot", wraps=maildir.snapshot) as snapshot:
            changed = server.search_email("quokka", semantic=False)
        snapshot.assert_called()
        self.assertEqual(changed["count"], 1)
        self.assertTrue(changed["freshness"]["current"])

    def test_different_message_with_same_headers_at_the_anchor_falls_back_to_a_full_parse(self):
        def automated(body):
            return mail(None, subject="Nightly job", body=body, Date="Tue, 15 Dec 2026 02:00:00 +0000")
        self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget"), automated("Run one ok.")])
        self.refresh()
        self.folder("INBOX", [mail("old", subject="Quarterly report", body="Wombat budget"), automated("Run two ok."),
                              mail("later", subject="Platypus invoice", body="Platypus payment due")])
        self.touch(self.inbox)
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.search()
        self.assertEqual(parsed.call_args.args, (self.inbox,))  # Not a tail pass.
        bodies = [row["body"].strip() for row in self.inbox_rows() if row["subject"] == "Nightly job"]
        self.assertEqual(bodies, ["Run two ok."])

    def test_read_flag_toggled_on_the_newest_message_keeps_the_tail_path(self):
        self.append(mail("flagged", subject="Flagged", body="Numbat", **{"X-Mozilla-Status": "0000"}))
        self.refresh()
        data = self.inbox.read_bytes()
        self.inbox.write_bytes(data[:data.rindex(b"X-Mozilla-Status: 0000")] + b"X-Mozilla-Status: 0001"
                               + data[data.rindex(b"X-Mozilla-Status: 0000") + 22:])
        self.append(mail("after", subject="After", body="Bilby arrived"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            result = server.search_email("bilby", semantic=False)
        self.assertEqual(len(parsed.call_args.args), 3)
        self.assertEqual(result["count"], 1)

    def test_same_size_rewrite_that_replaced_a_message_is_stale(self):
        self.refresh()
        size = self.inbox.stat().st_size
        # Compaction dropped "old"; an appended message has the same serialized length.
        self.folder("INBOX", [mail("new", subject="Platypus invoice", body="Platypus payment due",
                                   Date="Tue, 15 Dec 2026 10:00:00 +0000"),
                              mail("olx", subject="Quarterly report", body="Numbat budget",
                                   **{"X-Mozilla-Status": "0000"})])
        self.assertEqual(self.inbox.stat().st_size, size)
        self.touch(self.inbox, 20)
        result = server.search_email("numbat", semantic=False)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["freshness"]["refreshed"], 1)

    def test_search_time_refresh_never_drops_another_accounts_rows(self):
        self.account = self.profile / "ImapMail" / "imap.example.test-2"
        self.folder("Other", [mail("elsewhere", subject="Elsewhere", body="Cassowary")])
        self.refresh()
        self.append(mail("more", subject="More", body="Dingo"))
        before = {row["id"] for row in self.rows() if "test-2" in row["folder"]}
        shutil.move(self.account, self.root / "unmounted")  # The other store is unavailable.
        self.assertEqual(server.search_email("dingo", semantic=False, account="account1")["count"], 1)
        self.append(mail("again", subject="Again", body="Quoll"))
        self.assertEqual(server.search_email("quoll", semantic=False)["count"], 1)
        self.assertEqual({row["id"] for row in self.rows() if "test-2" in row["folder"]}, before)

    def downgrade_to_version_3(self):
        conn = sqlite3.connect(self.db)
        for column in ("tail_size", "dir_mtime", "anchor_id", "anchor_offset", "anchor_length", "anchor_digest",
                       "tail_base_size", "tail_base_mtime"):
            conn.execute(f"ALTER TABLE folders DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()

    def test_unmigrated_index_held_by_another_writer_is_searched_without_waiting(self):
        self.downgrade_to_version_3()
        writer = sqlite3.connect(self.db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.5"}):
                result = server.search_email("wombat", semantic=False)
                page = server.search_page("wombat")
            elapsed = time.monotonic() - started
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual((result["count"], page["count"]), (2, 2))
        self.assertEqual(result["freshness"]["stale"]["reason"], "index_busy")
        self.assertEqual(page["freshness"]["stale"]["reason"], "index_busy")
        self.assertLess(elapsed, 3)  # Each wait is bounded by the 0.5 s budget.
        self.assertEqual(self.search()["count"], 1)  # Migrates and refreshes once free.

    def test_full_parse_that_cannot_finish_is_left_for_a_full_refresh(self):
        self.folder("INBOX", [mail("inserted", subject="Inserted", body="Kangaroo"),
                              mail("old", subject="Quarterly report", body="Wombat budget"),
                              mail("new", subject="Platypus invoice", body="Platypus payment due")])
        self.touch(self.inbox)
        with patch.object(index, "SEARCH_PARSE_BYTES_PER_SECOND", 1), \
                patch.object(index, "_iter_messages") as parsed:
            result = self.search()
        parsed.assert_not_called()
        self.assertEqual(result["freshness"]["stale"]["reason"], "needs_background_refresh")

    def test_planning_a_search_time_refresh_stops_at_the_deadline(self):
        self.search()
        self.append(mail("more", subject="More", body="Dingo"))
        archive = self.account / "Archive"
        box = mailbox.mbox(archive)
        box.add(mail("later", subject="Later", body="Quokka"))
        box.close()
        self.touch(archive)
        notes = self.make_maildir()
        self.refresh()
        self.append(mail("again", subject="Again", body="Dingo"))
        box = mailbox.mbox(archive)
        box.add(mail("latest", subject="Latest", body="Quokka"))
        box.close()
        self.touch(archive, 10)
        real = index._tail_anchor

        def slow(*args):
            clock.advance(0.3)
            return real(*args)
        clock = FakeClock()
        with patch.object(time, "monotonic", clock), patch.object(index, "_tail_anchor", side_effect=slow) as anchors:
            stats = self.refresh(deadline=clock() + 0.2)
        self.assertEqual(anchors.call_count, 1)  # No second anchor is hashed after the deadline.
        # The unchanged Maildir too: without a listing nothing says it is unchanged.
        self.assertEqual(sorted(stats.unrefreshed), ["imap.example.test-1/Archive", "imap.example.test-1/INBOX",
                                                     "imap.example.test-1/Notes"])
        # A Maildir listing that runs out of time is unrefreshed, not "changed while read".
        (notes / "cur" / "extra").write_bytes(mail("extra", subject="Extra", body="Wallaby").as_bytes())
        real_signature = maildir._signature

        def slow_signature(state):
            clock.advance(0.05)
            return real_signature(state)
        with patch.object(time, "monotonic", clock), patch.object(maildir, "_signature", side_effect=slow_signature):
            stats = self.refresh(deadline=clock() + 0.2, only={"imap.example.test-1/Notes"})
        self.assertEqual((stats.unrefreshed, stats.folders_deferred), (["imap.example.test-1/Notes"], 0))
        self.assertEqual(self.refresh(deadline=time.monotonic() + 5).unrefreshed, [])

    def test_maildir_validation_before_commit_stops_at_the_deadline(self):
        notes = self.make_maildir(count=2)
        self.refresh()
        (notes / "cur" / "extra").write_bytes(mail("extra", subject="Extra", body="Wallaby").as_bytes())
        real = maildir.snapshot

        def slow(*args, **kwargs):
            clock.advance(0.3)
            return real(*args, **kwargs)
        clock = FakeClock()
        # The planning listing fits the budget; the validating one is called in time but runs past it.
        with patch.object(time, "monotonic", clock), patch.object(maildir, "snapshot", side_effect=slow):
            stats = self.refresh(deadline=clock() + 0.5, only={"imap.example.test-1/Notes"})
        self.assertEqual((stats.unrefreshed, stats.folders_indexed, stats.folders_deferred),
                         (["imap.example.test-1/Notes"], 0, 0))
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM emails WHERE message_id='<extra@example.test>'")
                             .fetchone()[0], 0)
        finally:
            conn.close()

    def test_tail_scan_stops_at_the_deadline(self):
        with open(self.inbox, "rb") as source, self.assertRaises(index._DeadlineReached):
            index._toc_from(source, 0, 0, time.monotonic() - 1)

    def test_attachment_text_of_mail_indexed_at_search_time_waits_for_a_full_refresh(self):
        report = mail("report", subject="Report", body="See the attached report")
        report.add_attachment("Zephyrlattice findings", subtype="plain", filename="findings.txt")
        self.append(report)
        result = server.search_email("report", semantic=False)
        self.assertIn("attachments_pending", result["freshness"])
        self.assertEqual(server.search_email("zephyrlattice", semantic=False)["count"], 0)
        self.refresh()
        self.assertEqual(server.search_email("zephyrlattice", semantic=False)["count"], 1)
        # A later search-time full parse keeps the text already extracted.
        data = self.inbox.read_bytes()
        self.inbox.write_bytes(b"From MAILER-DAEMON Wed Dec 16 08:00:00 2026\n"
                               + mail("first", body="Prepended").as_bytes() + b"\n" + data)
        self.touch(self.inbox, 30)
        found = server.search_email("zephyrlattice", semantic=False)
        self.assertEqual(found["freshness"]["refreshed"], 1)
        self.assertEqual(found["count"], 1)

    def live_topup(self, connection, **kwargs):
        def session(*, config, deadline=None):
            self.sessions.append(config)
            if config["account_id"] == "account2":
                raise OSError("synthetic network failure")
            return contextlib.nullcontext(connection)
        self.sessions = []
        with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0"}), \
                patch.object(live.imap, "session", side_effect=session):
            return self.search(live_inbox=True, **kwargs)["live_inbox"]

    def test_future_dated_mail_does_not_hide_todays_live_mail(self):
        self.append(mail("future", subject="Future", body="Dated ahead", Date="Fri, 01 Jan 2100 00:00:00 +0000"))
        self.refresh()
        earlier = format_datetime(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=30))
        inbox = self.live_topup(FakeIMAP({5: mail("today", subject="Platypus today", Date=earlier)}),
                                account="account1")
        self.assertEqual([row["subject"] for row in inbox["results"]], ["Platypus today"])

    def test_live_deduplication_stays_within_the_account(self):
        self.account = self.profile / "ImapMail" / "imap.example.test-2"
        self.folder("Other", [mail("shared", subject="Shared", body="Copy")])
        self.refresh()
        inbox = self.live_topup(FakeIMAP({5: mail("shared", subject="Platypus shared",
                                                  Date="Wed, 16 Dec 2026 08:00:00 +0000")}), account="account1")
        self.assertEqual([row["subject"] for row in inbox["results"]], ["Platypus shared"])

    def test_live_top_up_bounds_every_network_wait_by_its_budget(self):
        class Socket:
            def __init__(self):
                self.timeouts = []

            def settimeout(self, value):
                self.timeouts.append(value)
        connection = FakeIMAP({5: mail("late", subject="Platypus late", Date="Wed, 16 Dec 2026 08:00:00 +0000")})
        connection.sock = Socket()
        with patch.object(freshness, "LIVE_SECONDS", 2):
            inbox = self.live_topup(connection)
        self.assertEqual(inbox["accounts"][0]["count"], 1)
        self.assertTrue(all(0 < config["timeout"] <= 2 for config in self.sessions))
        self.assertTrue(connection.sock.timeouts)
        self.assertTrue(all(0 < value <= 2 for value in connection.sock.timeouts))

    def test_search_time_refresh_does_not_list_unrelated_maildir_messages(self):
        self.make_maildir()
        self.refresh()
        self.append(mail("more", subject="More", body="Dingo"))
        with self.recorded_file_access() as touched:
            result = server.search_email("dingo", semantic=False)
        self.assertEqual(result["freshness"]["refreshed"], 1)
        self.assertEqual(self.message_file_access(touched), ([], []))

    def test_cheap_tail_pass_runs_before_an_expensive_full_parse(self):
        self.append(mail("big", subject="Big", body="Filler " * 4000))
        self.refresh()
        self.folder("Archive", [mail("inserted", subject="Inserted", body="Kangaroo"),
                                mail("archived", subject="Archived", body="Wombat history")])
        self.touch(self.account / "Archive")
        self.append(mail("more", subject="More", body="Dingo"))
        self.assertGreater(self.inbox.stat().st_size, (self.account / "Archive").stat().st_size)
        original = index._iter_messages

        def slow_full_parse(path, *tail, **options):
            for message in original(path, *tail, **options):
                if not tail:
                    clock.advance(0.4)
                yield message
        clock = FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.3"}), \
                patch.object(index, "_iter_messages", side_effect=slow_full_parse):
            result = server.search_email("dingo", semantic=False)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["freshness"]["stale"]["folders"], ["imap.example.test-1/Archive"])
        self.assertEqual(freshness._interrupted, {})  # Archive never had the whole budget.

    def test_interruption_memory_is_per_budget(self):
        original = index._iter_messages

        def slow(path, *tail, **options):
            for message in original(path, *tail, **options):
                clock.advance(0.2)
                yield message
        clock = FakeClock()
        with patch.object(time, "monotonic", clock), patch.object(index, "_iter_messages", side_effect=slow) as parsed:
            with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.1"}):
                self.search()
                self.search()
            self.assertEqual(parsed.call_count, 1)
            with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.15"}):
                self.search()
            self.assertEqual(parsed.call_count, 2)
        self.assertEqual({key[1] for key in freshness._interrupted}, {0.1, 0.15})

    def test_no_schema_write_when_refresh_is_off_or_not_permitted(self):
        self.downgrade_to_version_3()
        for environment in ({"TB_SEARCH_REFRESH_SECONDS": "0"}, {"TB_MCP_TOOLS": "search_email"}):
            with self.subTest(environment=environment), patch.dict(os.environ, environment):
                self.assertEqual(self.search()["count"], 0)
                conn = sqlite3.connect(self.db)
                try:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
                finally:
                    conn.close()

    def test_busy_index_during_maildir_stamp_update_is_reported_busy(self):
        folder = self.make_maildir(count=3)
        self.refresh()
        self.touch(folder / "cur")  # Directory time changes, files do not.
        writer = index.connect(self.db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.2"}):
                result = server.search_email("wallaby", semantic=False)
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(result["freshness"]["stale"]["reason"], "index_busy")

    def test_mail_appended_while_refreshing_is_not_reported_stale(self):
        real = index.reindex

        def thunderbird_appends_first(*args, **kwargs):
            self.append(mail("during", subject="During", body="Platypus again"))
            return real(*args, **kwargs)
        with patch.object(index, "reindex", side_effect=thunderbird_appends_first):
            result = self.search()
        self.assertEqual(result["count"], 2)
        self.assertTrue(result["freshness"]["current"])
        self.assertEqual(result["freshness"]["refreshed"], 1)

    def test_large_last_message_changed_after_its_first_64_kib_is_reindexed(self):
        self.append(html_report("numbat"))
        self.refresh()
        data = self.inbox.read_bytes()
        self.assertGreater(len(data) - data.rindex(b"\nFrom "), 64 * 1024 + 1000)
        # Same size, same first 64 KiB: a different message sits at the anchor.
        self.inbox.write_bytes(data.replace(b"Closing word numbat", b"Closing word dugong"))
        self.touch(self.inbox, 10)
        result = server.search_email("dugong", semantic=False)
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["freshness"]["current"])

    def test_large_last_message_replaced_by_a_longer_one_gets_neither_its_id_nor_its_attachments(self):
        report = html_report("numbat")
        report.add_attachment("Zephyrlattice findings", subtype="plain", filename="findings.txt")
        self.append(report)
        self.refresh()
        before = next(row["id"] for row in self.inbox_rows() if row["subject"] == "Long report")
        data = self.inbox.read_bytes()
        self.inbox.write_bytes(data.replace(b"Closing word numbat", b"Closing word dugong, revised")
                               .replace(b"Zephyrlattice findings", b"Quokkadrift findings"))
        self.touch(self.inbox, 10)
        self.append(mail("after", subject="After", body="Bilby arrived"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.assertEqual(server.search_email("dugong", semantic=False)["count"], 1)
        self.assertEqual(parsed.call_args.args, (self.inbox,))  # Not a tail pass.
        reports = [row for row in self.inbox_rows() if row["subject"] == "Long report"]
        self.assertEqual(len(reports), 1)
        self.assertNotEqual(reports[0]["id"], before)
        self.assertEqual(server.search_email("zephyrlattice", semantic=False)["count"], 0)
        self.refresh()
        self.assertEqual(server.search_email("quokkadrift", semantic=False)["count"], 1)

    def test_large_message_indexed_mid_write_is_completed_with_the_same_id(self):
        self.refresh()
        message = html_report("numbat")
        message.replace_header("Subject", "Echidna notes")
        whole = b"From MAILER-DAEMON Wed Dec 16 08:00:00 2026\n" + message.as_bytes() + b"\n"
        cut = 100 * 1024
        self.append(raw=whole[:cut])
        partial = server.search_email("echidna", semantic=False)
        self.assertEqual(partial["count"], 1)
        self.append(raw=whole[cut:])
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            completed = server.search_email("numbat", semantic=False)
        self.assertEqual(len(parsed.call_args.args), 3)  # A tail pass from the truncated message.
        self.assertEqual(completed["count"], 1)
        self.assertEqual(completed["results"][0]["id"], partial["results"][0]["id"])

    def test_message_indexed_with_only_its_from_line_is_no_anchor(self):
        separator = b"From MAILER-DAEMON Wed Dec 16 08:00:00 2026\n"
        self.append(raw=separator)  # Thunderbird has written nothing after it yet.
        self.refresh()
        data = self.inbox.read_bytes()
        # Rewritten before the separator, which stays at the same offset, then grown.
        self.inbox.write_bytes(data.replace(b"Platypus payment due", b"Numbatus payment due")
                               + mail("late", subject="Late", body="Arrived late").as_bytes() + b"\n")
        self.touch(self.inbox, 10)
        result = server.search_email("numbatus", semantic=False)
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["freshness"]["current"])

    @unittest.skipIf(sys.platform == "win32", "Symbolic links need a privilege on Windows")
    def test_search_of_the_profile_by_another_path_parses_once_and_leaves_attachments_to_a_full_refresh(self):
        report = mail("report", subject="Report", body="See the attached report")
        report.add_attachment("Zephyrlattice findings", subtype="plain", filename="findings.txt")
        self.append(report)
        # An index that wrote the profile's folders under another path than the one they are found
        # under now, as an earlier version did for a profile reached through a link.
        moved = self.root / "linked-profile"
        moved.symlink_to(self.profile, target_is_directory=True)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE folders SET path=replace(path, ?, ?)", (str(self.profile), str(moved)))
        conn.commit()
        conn.close()
        with patch.dict(os.environ, {"TB_PROFILE": str(moved)}):
            with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
                first = self.search()
            self.assertEqual(parsed.call_count, 2)  # INBOX and Archive, in full.
            self.assertTrue(first["freshness"]["current"])
            with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
                second = self.search()
            parsed.assert_not_called()
            self.assertTrue(second["freshness"]["current"])
            self.assertEqual(server.search_email("zephyrlattice", semantic=False)["count"], 0)
            self.refresh()
            self.assertEqual(server.search_email("zephyrlattice", semantic=False)["count"], 1)

    def test_refresh_committed_by_another_process_meanwhile_keeps_its_tail_state(self):
        real, done = index._tail_anchor, []

        def another_process_refreshes_first(*args):
            anchor = real(*args)
            if not done:
                done.append(True)
                self.refresh()  # Commits a full refresh of INBOX before this pass locks.
            return anchor
        with patch.object(index, "_tail_anchor", side_effect=another_process_refreshes_first):
            self.assertEqual(self.search()["count"], 1)
        self.append(mail("next", subject="Next", body="Bandicoot"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.assertEqual(server.search_email("bandicoot", semantic=False)["count"], 1)
        self.assertEqual(len(parsed.call_args.args), 3)

    def test_full_parse_needed_after_another_process_changed_the_folder_is_weighed_against_the_budget(self):
        real, done = index._tail_anchor, []

        def an_old_version_reparses_first(*args):
            anchor = real(*args)
            if not done:
                done.append(True)
                conn = sqlite3.connect(self.db)  # Its row keeps no tail state this pass could use.
                conn.execute("UPDATE folders SET mtime=mtime-1 WHERE path=?", (str(self.inbox),))
                conn.commit()
                conn.close()
            return anchor
        with patch.object(index, "_tail_anchor", side_effect=an_old_version_reparses_first), \
                patch.object(index, "SEARCH_PARSE_BYTES_PER_SECOND", 1), \
                patch.object(index, "_iter_messages") as parsed:
            result = self.search()
        parsed.assert_not_called()  # Planned as a tail pass; a full parse does not fit the budget.
        self.assertEqual(result["freshness"]["stale"]["reason"], "needs_background_refresh")
        self.assertEqual(self.search()["count"], 1)  # Small enough at the real rate.

    def test_full_parse_needed_after_another_process_changed_the_folder_gets_the_budget_left_after_the_lock(self):
        real, calls, clock = index._tail_anchor, [], FakeClock()

        def an_old_version_reparses_while_this_pass_waits(*args):
            calls.append(True)
            if len(calls) == 2:
                clock.advance(0.8)  # The lock wait, then reading the new anchor, took most of the budget.
            anchor = real(*args)
            if len(calls) == 1:
                conn = sqlite3.connect(self.db)
                conn.execute("UPDATE folders SET mtime=mtime-1 WHERE path=?", (str(self.inbox),))
                conn.commit()
                conn.close()
            return anchor
        # A full parse fits the budget planned for, not what is left of it.
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "1"}), \
                patch.object(index, "_tail_anchor", side_effect=an_old_version_reparses_while_this_pass_waits), \
                patch.object(index, "SEARCH_PARSE_BYTES_PER_SECOND", 2 * self.inbox.stat().st_size), \
                patch.object(index, "_iter_messages") as parsed:
            result = self.search()
        self.assertEqual(len(calls), 2)
        parsed.assert_not_called()
        self.assertEqual(result["freshness"]["stale"]["reason"], "needs_background_refresh")

    def test_full_parse_is_weighed_against_the_budget_left_after_a_long_lock_wait(self):
        # Rewritten, not appended to: only a full parse can index it.
        data = self.inbox.read_bytes()
        self.inbox.write_bytes(b"From MAILER-DAEMON Wed Dec 16 08:00:00 2026\n"
                               + mail("first", body="Prepended").as_bytes() + b"\n" + data)
        self.touch(self.inbox, 30)
        before = self.rows()
        writer, locked, waits, clock = sqlite3.connect(self.db, check_same_thread=False), [], [], FakeClock()
        waiting, real_anchor, real_connect = threading.Event(), index._tail_anchor, index.connect

        def another_writer_takes_the_lock(*args):
            # Planning is done without the write lock; the parse needs it.
            if not locked:
                locked.append(True)
                writer.execute("BEGIN IMMEDIATE")
            return real_anchor(*args)

        def traced(sql):
            # Called as the statement starts, before SQLite waits for the lock. The run's
            # first transaction, which settles whose index this is, is over by then.
            if sql.startswith("BEGIN IMMEDIATE") and locked:
                waits.append(sql)
                waiting.set()

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(traced)
            return conn

        def release_after_a_long_wait():
            # Only once this pass waits for the lock: four fifths of its budget go to that wait.
            waiting.wait(60)
            clock.advance(80)
            writer.rollback()
        releaser = threading.Thread(target=release_after_a_long_wait)
        releaser.start()
        try:
            with patch.object(time, "monotonic", clock), patch.object(index, "connect", side_effect=connect), \
                    patch.object(index, "_tail_anchor", side_effect=another_writer_takes_the_lock), \
                    patch.object(index, "SEARCH_PARSE_BYTES_PER_SECOND", self.inbox.stat().st_size / 50), \
                    patch.object(index, "_iter_messages") as parsed:
                # The parse takes 50 s: it fits the 100 s budget, not the 20 s left after the wait.
                stats = self.refresh(deadline=clock() + 100, only={"imap.example.test-1/INBOX"})
        finally:
            waiting.set()
            releaser.join()
            writer.close()
        self.assertEqual(waits, ["BEGIN IMMEDIATE"] * 2)  # the folder's, which waited, and the housekeeping after it
        parsed.assert_not_called()  # Its row did not change; the wait still spent the budget.
        self.assertEqual((stats.unrefreshed, stats.too_large, stats.folders_indexed),
                         (["imap.example.test-1/INBOX"], ["imap.example.test-1/INBOX"], 0))
        self.assertEqual(self.rows(), before)

    def test_tail_state_repair_is_retried_when_the_anchor_cannot_be_read(self):
        self.search()
        self.simulate_old_writer(self.inbox)
        with patch.object(index, "_anchor_read", return_value=None):
            self.refresh()  # Skips INBOX as unchanged; its repair fails transiently.
        self.refresh()
        self.append(mail("next", subject="Next", body="Bandicoot"))
        with patch.object(index, "_iter_messages", wraps=index._iter_messages) as parsed:
            self.assertEqual(server.search_email("bandicoot", semantic=False)["count"], 1)
        self.assertEqual(len(parsed.call_args.args), 3)

    def test_lock_waits_after_a_slow_step_share_the_remaining_budget(self):
        self.downgrade_to_version_3()
        real, clock = index._migrate, FakeClock()

        def slow_migrate(*args, **kwargs):
            clock.advance(9.8)  # Connecting took most of the budget.
            return real(*args, **kwargs)
        writer = sqlite3.connect(self.db)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "10"}), \
                    patch.object(index, "_migrate", side_effect=slow_migrate):
                started = time.perf_counter()
                result = server.search_email("wombat", semantic=False)
                elapsed = time.perf_counter() - started
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(result["freshness"]["stale"]["reason"], "index_busy")
        # The lock is never released, so the search waits for it in real time: the 0.2 s left
        # of the budget when the waits share it, the whole 10 s when the migration's wait does not.
        self.assertLess(elapsed, 5)

    def test_folder_whose_budget_went_to_setup_is_not_remembered_as_interrupted(self):
        original, real_connect = index._iter_messages, index.connect

        def slow(path, *tail, **options):
            for message in original(path, *tail, **options):
                clock.advance(0.3)
                yield message

        def slow_connect(*args, **kwargs):
            if not kwargs.get("read_only"):
                clock.advance(0.25)  # Waiting for another writer's lock, say.
            return real_connect(*args, **kwargs)
        clock = FakeClock()
        with patch.object(time, "monotonic", clock), patch.dict(os.environ, {"TB_SEARCH_REFRESH_SECONDS": "0.4"}), \
                patch.object(index, "connect", side_effect=slow_connect), \
                patch.object(index, "_iter_messages", side_effect=slow) as parsed:
            self.assertEqual(self.search()["freshness"]["stale"]["reason"], "time_budget")
            self.assertEqual(freshness._interrupted, {})
            self.search()
        self.assertEqual(parsed.call_count, 2)  # Tried again: it never had the budget to itself.

    def test_imap_session_setup_and_logout_stay_within_the_deadline(self):
        events, clock = [], FakeClock()

        class Socket:
            def settimeout(self, value):
                events.append(("wait", value, time.monotonic()))

        class Server:
            def __init__(self, host, port, timeout):
                events.append(("wait", timeout, time.monotonic()))
                clock.advance(0.2)
                self.sock = Socket()

            def starttls(self, ssl_context):
                clock.advance(0.2)
                return "OK", [b""]

            def authenticate(self, mechanism, respond):
                clock.advance(0.2)
                respond(b"")
                return "OK", [b""]

            def capability(self):
                return "OK", [b"IMAP4rev1"]

            def logout(self):
                events.append(("logout",))

            def shutdown(self):
                events.append(("shutdown",))

        def access_token(config, protocol):
            events.append(("wait", config["timeout"], time.monotonic()))
            clock.advance(0.2)
            return "synthetic-token"
        config = {"imap_host": "imap.example.test", "imap_port": 143, "imap_user": "reader", "imap_tls": "starttls",
                  "imap_auth": "oauth2", "timeout": 15, "account_id": "account1"}
        with patch.object(time, "monotonic", clock), patch.object(imap.imaplib, "IMAP4", Server), \
                patch.object(oauth, "access_token", access_token), \
                patch.object(oauth, "xoauth2", return_value="synthetic-payload"):
            deadline = time.monotonic() + 2
            with self.assertRaises(TimeoutError), imap.session(config=config, deadline=deadline):
                clock.advance(deadline - time.monotonic() + 0.01)  # The server stalls past the deadline.
                raise TimeoutError
            waits = [event for event in events if event[0] == "wait"]
            self.assertEqual(len(waits), 5)  # Token, connect, STARTTLS, login, CAPABILITY.
            for _, value, at in waits:
                self.assertTrue(0 < value <= deadline - at, (value, deadline - at))
            self.assertEqual(events[-1], ("shutdown",))  # No LOGOUT round trip after the deadline.
            events.clear()
            with self.assertRaises(RuntimeError), imap.session(config=config, deadline=time.monotonic() + 30):
                raise RuntimeError("synthetic failure")
            self.assertEqual(events[-1], ("logout",))
            self.assertLessEqual(events[-2][1], imap.LOGOUT_SECONDS)
