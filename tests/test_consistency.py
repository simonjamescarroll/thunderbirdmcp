"""An index compared with Thunderbird's own folder counts, on synthetic profiles only."""

import json
import os
import time
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, index, profile, server, status
from test_state import StateFixture, stored


class ThunderbirdCountTests(StateFixture):
    """The fixture's IMAP INBOX holds two messages and Local Folders/Saved four."""

    INBOX, SAVED = "imap.example.test-1/INBOX", "Local Folders/Saved"

    def cache(self, entries, *, age=-60):
        """Write folderCache.json as Thunderbird does: keyed by summary file, saved ``age`` seconds ago."""
        path = self.profile / "folderCache.json"
        path.write_text(json.dumps({str(key) + ".msf": value for key, value in entries.items()}), encoding="utf-8")
        saved = time.time() - age
        os.utime(path, (saved, saved))

    def differences(self):
        conn = index.connect(self.db, read_only=True)
        try:
            return status.thunderbird_differences(conn)
        finally:
            conn.close()

    def test_folder_cache_is_read_by_mail_file_and_anything_unexpected_is_ignored(self):
        self.assertEqual(profile.thunderbird_counts(self.profile), ({}, None))
        self.cache({self.imap: {"totalMsgs": 7, "expungedBytes": 900, "flags": 4},
                    self.local: {"totalMsgs": 3},
                    self.profile / "unknown": {"totalMsgs": -1},        # Not established yet.
                    self.profile / "text": {"totalMsgs": "12"},
                    self.profile / "negative": {"totalMsgs": 2, "expungedBytes": -5},
                    self.profile / "list": [1, 2]})
        (self.profile / "folderCache.json").write_text(
            (self.profile / "folderCache.json").read_text().replace("}}", '}, "/server/root": {"totalMsgs": 9}}'))
        counts, saved = profile.thunderbird_counts(self.profile)
        self.assertEqual(counts, {
            os.path.normcase(str(self.imap)): {"messages": 7, "awaiting_compaction_bytes": 900},
            os.path.normcase(str(self.local)): {"messages": 3, "awaiting_compaction_bytes": 0},
            os.path.normcase(str(self.profile / "negative")): {"messages": 2, "awaiting_compaction_bytes": 0}})
        self.assertEqual(saved, (self.profile / "folderCache.json").stat().st_mtime)
        for content in ("not json", "[1, 2]", '"text"'):
            (self.profile / "folderCache.json").write_text(content)
            self.assertEqual(profile.thunderbird_counts(self.profile), ({}, None) if content == "not json"
                             else ({}, (self.profile / "folderCache.json").stat().st_mtime))
        with patch.object(profile, "MAX_FOLDER_CACHE_BYTES", 3):
            self.assertEqual(profile.thunderbird_counts(self.profile)[0], {})

    def test_a_difference_is_explained_by_how_the_account_keeps_deletions(self):
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1, "expungedBytes": 400}, self.local: {"totalMsgs": 3}})
        found = self.differences()
        inbox, saved = found[self.INBOX], found[self.SAVED]
        self.assertEqual((inbox["indexed"], inbox["thunderbird"]["messages"], inbox["cause"]), (2, 1, "awaiting_compaction"))
        self.assertEqual(inbox["thunderbird"]["awaiting_compaction_bytes"], 400)
        self.assertIn("1 more than the 1 Thunderbird lists. Mail deleted or moved", inbox["note"])
        self.assertIn("Compact", inbox["note"])
        # Local Folders marks deletions in the file, where they are skipped: no such explanation.
        self.assertEqual((saved["note"], "cause" in saved), ("1 more than the 3 Thunderbird lists.", False))
        self.cache({self.imap: {"totalMsgs": 5}, self.local: {"totalMsgs": 4}})
        found = self.differences()
        self.assertEqual(found[self.INBOX]["cause"], "not_downloaded")
        self.assertIn("3 fewer than the 5 Thunderbird lists. Those are not in the folder's file", found[self.INBOX]["note"])
        self.assertEqual(set(found[self.SAVED]), {"indexed", "thunderbird"})  # Equal: nothing to explain.

    def test_counts_that_do_not_describe_the_indexed_file_are_not_compared(self):
        self.refresh()
        counts = {self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 4}}
        self.cache(counts, age=3600)  # Saved before the mail files last changed.
        self.assertEqual(self.differences(), {})
        self.cache(counts)
        self.assertEqual(set(self.differences()), {self.INBOX, self.SAVED})
        self.arrive(self.imap, "later")  # The file is ahead of the index: its count is not the indexed one.
        self.cache(counts, age=-3600)
        self.assertEqual(list(self.differences()), [self.SAVED])
        # No profile, no counts: the tools then report the index alone.
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root / "missing")}), patch.dict(freshness._profiles, clear=True):
            self.assertEqual(self.differences(), {})

    def test_search_says_when_results_can_include_mail_thunderbird_no_longer_lists(self):
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 2}})
        result = self.find("", folder="INBOX")
        stale = result["diagnostics"]["uncompacted"]
        self.assertEqual(stale["folders"], [{"folder": self.INBOX, "indexed": 2, "thunderbird": 1}])
        self.assertIn(f"{self.INBOX} holds 1 more messages than the 1 Thunderbird lists", stale["note"])
        args = cli.parser().parse_args(["search", "--folder", "INBOX"])
        self.assertIn("Results can include mail already deleted or moved in Thunderbird", cli.render(result, args))
        # Only folders that results came from, and only where deletions are not marked in the file.
        self.assertNotIn("uncompacted", self.find("", folder="Saved")["diagnostics"])
        self.cache({self.imap: {"totalMsgs": 2}})
        self.assertNotIn("uncompacted", self.find("", folder="INBOX")["diagnostics"])

    def test_folders_status_and_reindex_report_thunderbirds_count(self):
        self.cache({self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 4}}, age=-3600)
        with patch.object(server, "_background_builds", False):
            built = {row["folder"]: row for row in server.reindex(full=True)["folders"]}
        self.assertEqual((built[self.INBOX]["indexed"], built[self.INBOX]["thunderbird"]["messages"],
                          built[self.INBOX]["cause"]), (2, 1, "awaiting_compaction"))
        self.assertNotIn("note", built[self.SAVED])
        listed = {row["folder"]: row for row in server.list_folders()["folders"]}
        self.assertEqual((listed[self.INBOX]["messages"], listed[self.INBOX]["in_file"],
                          listed[self.INBOX]["thunderbird"]["messages"]), (2, 2, 1))
        self.assertNotIn("indexed", listed[self.INBOX]["thunderbird"])
        shown = cli.render(server.list_folders(), cli.parser().parse_args(["folders"])).splitlines()
        self.assertIn(f"{self.INBOX}: 2 indexed of 2 in the file · Thunderbird lists 1 "
                      "(1 fewer: deleted or moved mail not yet compacted away)", shown)
        self.assertIn(f"{self.SAVED}: 4 indexed of 4 in the file · Thunderbird lists 4", shown)
        # What to do about it is said once, after the folders.
        self.assertTrue(shown[-1].startswith("Mail deleted or moved in Thunderbird stays in an IMAP folder's file"))
        self.assertEqual(sum("compact the folder" in line for line in shown), 1)
        fewer = {"folder_count": 2, "total_messages": 5, "folders": [
            {"folder": "a/INBOX", "messages": 2, "thunderbird": {"messages": 5}, "cause": "not_downloaded", "note": "long"},
            {"folder": "Local Folders/Saved", "messages": 3, "thunderbird": {"messages": 2},
             "note": "1 more than the 2 Thunderbird lists."}]}
        self.assertEqual(cli.render(fewer, cli.parser().parse_args(["folders"])).splitlines()[1:], [
            "a/INBOX: 2 indexed · Thunderbird lists 5 (3 more: not downloaded for offline use)",
            "Local Folders/Saved: 3 indexed · Thunderbird lists 2",
            "  1 more than the 2 Thunderbird lists.",
            "Mail that Thunderbird has not downloaded for offline use is not in the folder's file: search it with --live."])
        report = server.mail_status()
        self.assertEqual(report["index"]["thunderbird_counts"], {
            "folders_compared": 2, "folders_differing": 1, "largest_differences": [
                {"folder": self.INBOX, "indexed": 2, "thunderbird": 1, "cause": "awaiting_compaction"}]})
        self.assertIn("1 folder(s) hold a different number of messages than Thunderbird lists; "
                      "tbmail folders explains each.", report["warnings"])

    def test_status_counts_messages_whose_body_was_cut(self):
        self.store("Mail/Local Folders/Long", stored("long", 0, body="word " * 12_000))
        self.refresh()
        self.assertEqual(server.mail_status()["index"]["bodies_truncated"], 1)
