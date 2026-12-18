"""An index compared with Thunderbird's own folder counts, on synthetic profiles only."""

import json
import mailbox
import os
import time
from unittest.mock import patch

from thunderbird_mcp import cli, index, profile, server, status
from test_index import mail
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

    def test_hostile_folder_cache_never_breaks_a_search_or_status(self):
        self.refresh()
        cache = self.profile / "folderCache.json"
        key = json.dumps(str(self.imap) + ".msf")
        deep = "[" * 200_000 + "]" * 200_000  # nested past any parser's recursion limit, in 400 kB
        for content in (deep, "{" + key + ': {"totalMsgs": ' + deep + "}}",
                        "{" + key + ': {"totalMsgs": 1e999, "expungedBytes": NaN}}', "\x00\xff" * 50):
            with self.subTest(content=content[:20]):
                cache.write_text(content, encoding="utf-8", errors="surrogatepass")
                os.utime(cache, (time.time() + 60, time.time() + 60))
                self.assertEqual(profile.thunderbird_counts(self.profile)[0], {})
                found = server.search_email("numbat", semantic=False)
                self.assertNotIn("error", found)
                self.assertIn("index", server.mail_status())
                self.assertEqual(len(server.list_folders()["folders"]), 2)

    def test_a_difference_is_explained_by_how_the_account_keeps_deletions(self):
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1, "expungedBytes": 400}, self.local: {"totalMsgs": 3}})
        found = self.differences()
        inbox, saved = found[self.INBOX], found[self.SAVED]
        self.assertEqual((inbox["indexed"], inbox["thunderbird"]["messages"], inbox["cause"]), (2, 1, "awaiting_compaction"))
        self.assertEqual(inbox["thunderbird"]["awaiting_compaction_bytes"], 400)
        # Local Folders marks deletions in the file, where they are skipped: no such explanation.
        self.assertEqual((saved["indexed"], saved["thunderbird"]["messages"], "cause" in saved), (4, 3, False))
        self.cache({self.imap: {"totalMsgs": 5}, self.local: {"totalMsgs": 4}})
        found = self.differences()
        self.assertEqual(found[self.INBOX]["cause"], "not_downloaded")
        self.assertEqual(set(found[self.SAVED]), {"indexed", "thunderbird"})  # Equal: nothing to explain.
        # Counts only: what a cause means and what to do is in the tool descriptions and tbmail folders.
        self.assertEqual(set(found[self.INBOX]), {"indexed", "thunderbird", "cause"})

    def unparseable(self, *ids):
        """Make the email parser fail on the messages with these ids."""
        real = index.parse_message

        def parse(message, **options):
            if message["message-id"] in {f"<{mid}@example.test>" for mid in ids}:
                raise IndexError("string index out of range")
            return real(message, **options)
        return patch.object(index, "parse_message", side_effect=parse)

    def test_a_shortfall_our_own_skips_explain_is_not_called_undownloaded(self):
        # Both messages are in the file and Thunderbird lists both; one could not be parsed.
        with self.unparseable("server-read"):
            self.refresh()
        self.cache({self.imap: {"totalMsgs": 2}, self.local: {"totalMsgs": 4}})
        inbox = self.differences()[self.INBOX]
        self.assertEqual((inbox["indexed"], inbox["thunderbird"]["messages"], "cause" in inbox), (1, 2, False))
        shown = cli.render(server.list_folders(), cli.parser().parse_args(["folders"]))
        self.assertIn(f"{self.INBOX}: 1 indexed of 2 in the file · Thunderbird lists 2\n  1 not indexed: ", shown)
        self.assertNotIn("not downloaded", shown)
        self.assertNotIn("--live", shown)
        # Thunderbird lists more than the file holds: that part was not downloaded.
        self.cache({self.imap: {"totalMsgs": 5}})
        self.assertEqual(self.differences()[self.INBOX]["cause"], "not_downloaded")

    def test_a_shortfall_is_only_numbers_where_the_file_was_not_counted(self):
        self.refresh()
        # As indexed by a version that kept no count of what a file holds.
        conn = index.connect(self.db)
        conn.execute("DELETE FROM folder_audit")
        conn.commit()
        conn.close()
        self.cache({self.imap: {"totalMsgs": 9}})
        inbox = self.differences()[self.INBOX]
        self.assertEqual((inbox["indexed"], inbox["thunderbird"]["messages"], "cause" in inbox), (2, 9, False))
        # More in the file than Thunderbird lists needs no count of ours to be explained.
        self.cache({self.imap: {"totalMsgs": 1}})
        self.assertEqual(self.differences()[self.INBOX]["cause"], "awaiting_compaction")
        # A full parse counts the file: then fewer than listed is mail that was not downloaded.
        self.refresh(full=True)
        self.cache({self.imap: {"totalMsgs": 9}})
        self.assertEqual(self.differences()[self.INBOX]["cause"], "not_downloaded")

    def test_no_cause_without_knowing_how_the_account_keeps_deletions_or_for_a_maildir(self):
        box = self.profile / "ImapMail/imap.example.test-1/Queue"  # an IMAP folder kept as a Maildir
        (box / "tmp").mkdir(parents=True)
        (box / "cur").mkdir()
        for mid in ("one", "two"):
            (box / "cur" / mid).write_bytes(stored(mid, 0).split(b"\n", 1)[1])
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 3}, box: {"totalMsgs": 1}})
        found = self.differences()
        self.assertEqual(found[self.INBOX]["cause"], "awaiting_compaction")
        # A Maildir has nothing to compact, and its files were not looked at again for this.
        queue = found["imap.example.test-1/Queue"]
        self.assertEqual((queue["indexed"], queue["thunderbird"]["messages"], "cause" in queue), (2, 1, False))
        # An index upgraded from before the account kind was recorded does not know: numbers only.
        conn = index.connect(self.db)
        conn.execute("UPDATE folders SET keeps_state=NULL")
        conn.commit()
        conn.close()
        found = self.differences()
        self.assertEqual({name: "cause" in entry for name, entry in found.items()},
                         {self.INBOX: False, self.SAVED: False, "imap.example.test-1/Queue": False})
        self.assertIsNone(status.uncompacted({self.INBOX}))
        # A file that is gone is not compared at all.
        self.imap.unlink()
        self.assertNotIn(self.INBOX, self.differences())

    def test_folder_whose_every_message_was_skipped_is_still_listed(self):
        with self.unparseable("server-unread", "server-read"):
            self.refresh()
        listed = {row["folder"]: row for row in server.list_folders()["folders"]}
        self.assertEqual((listed[self.INBOX]["messages"], listed[self.INBOX]["in_file"], listed[self.INBOX]["skipped"]),
                         (0, 2, {"unparseable": 2}))
        self.assertEqual(server.list_folders()["total_messages"], 4)
        self.assertEqual(server.list_folders(account="account1")["folders"][0]["folder"], self.INBOX)
        shown = cli.render(server.list_folders(), cli.parser().parse_args(["folders"]))
        self.assertIn(f"{self.INBOX}: 0 indexed of 2 in the file\n  2 not indexed: ", shown)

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

    def test_counts_come_from_the_profile_the_indexed_files_lie_in(self):
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1}})
        # Whatever profile is selected now, and without looking for one.
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root / "missing")}), \
                patch.object(index, "find_profile", side_effect=AssertionError("no discovery")):
            self.assertEqual(list(self.differences()), [self.INBOX])
        # A folder kept outside any profile store has no counts to compare with.
        conn = index.connect(self.db)
        try:
            conn.execute("UPDATE folders SET path=? WHERE folder=?", (str(self.root / "elsewhere" / "INBOX"), self.INBOX))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.differences(), {})

    def test_search_says_when_results_can_include_mail_thunderbird_no_longer_lists(self):
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 2}})
        result = self.find("", folder="INBOX")
        # Counts and nothing else: on IMAP nearly every answer carries this.
        self.assertEqual(result["diagnostics"]["uncompacted"],
                         {"count": 1, "folders": [{"folder": self.INBOX, "indexed": 2, "thunderbird": 1}]})
        args = cli.parser().parse_args(["search", "--folder", "INBOX"])
        self.assertIn(f"Results can include mail already deleted or moved in Thunderbird: {self.INBOX} holds 1 more "
                      "messages than the 1 Thunderbird lists. tbmail folders shows each and what to do.",
                      cli.render(result, args))
        many = {"count": 5, "folders": [{"folder": "a/INBOX", "indexed": 9, "thunderbird": 2}]}
        self.assertIn("a/INBOX holds 7 more messages than the 2 Thunderbird lists, and 4 more folder(s) likewise.",
                      cli.render({"count": 0, "results": [], "diagnostics": {"uncompacted": many}}, args))
        # Only folders that results came from, and only where deletions are not marked in the file.
        self.assertNotIn("uncompacted", self.find("", folder="Saved")["diagnostics"])
        self.cache({self.imap: {"totalMsgs": 2}})
        self.assertNotIn("uncompacted", self.find("", folder="INBOX")["diagnostics"])

    def test_a_search_names_only_the_folders_with_the_largest_surplus(self):
        other = self.store("ImapMail/imap.example.test-1/Archive", stored("a", 0), stored("b", 0), stored("c", 0))
        self.refresh()
        self.cache({self.imap: {"totalMsgs": 1}, other: {"totalMsgs": 0}})
        with patch.object(status, "UNCOMPACTED_LISTED", 1):
            found = self.find("")["diagnostics"]["uncompacted"]
        self.assertEqual(found, {"count": 2, "folders": [
            {"folder": "imap.example.test-1/Archive", "indexed": 3, "thunderbird": 0}]})

    def test_search_page_reports_folding_and_uncompacted_folders_like_search_email(self):
        reply = {"In-Reply-To": "<start@example.test>", "References": "<start@example.test>"}
        box = mailbox.mbox(self.profile / "ImapMail" / "imap.example.test-1" / "Threads")
        for message in (mail("start", body="pangolin"), mail("reply", body="pangolin", **reply), mail("alone", body="pangolin")):
            box.add(message)
        box.close()
        (self.profile / "ImapMail" / "imap.example.test-1" / "Threads.msf").touch()
        self.refresh()
        self.cache({self.profile / "ImapMail" / "imap.example.test-1" / "Threads": {"totalMsgs": 1}})
        expected = {"count": 1, "folders": [{"folder": "imap.example.test-1/Threads", "indexed": 3, "thunderbird": 1}]}
        first = server.search_page("pangolin", limit=1)
        self.assertEqual((first["snapshot_results"], first["diagnostics"]["grouping"]["folded_messages"]), (2, 1))
        second = server.search_page(cursor=first["next_cursor"], limit=1)
        # The snapshot's diagnostics, on every page; each result says what it stands for.
        for page in (first, second):
            self.assertEqual(page["diagnostics"]["uncompacted"], expected)
            self.assertEqual(page["diagnostics"]["grouping"]["by"], "conversation")
        self.assertEqual(sorted(page["results"][0].get("more_in_conversation", 0) for page in (first, second)), [0, 1])
        listing = server.search_page("", filters={"folder": "Threads"})
        self.assertEqual((listing["count"], listing["diagnostics"]["grouping"]),
                         (3, {"by": "message", "folded_messages": 0}))
        self.assertEqual(listing["diagnostics"]["uncompacted"], expected)

    def test_folders_status_and_reindex_report_thunderbirds_count(self):
        self.cache({self.imap: {"totalMsgs": 1}, self.local: {"totalMsgs": 4}}, age=-3600)
        with patch.object(server, "_background_builds", False):
            built = {row["folder"]: row for row in server.reindex(full=True)["folders"]}
        self.assertEqual((built[self.INBOX]["indexed"], built[self.INBOX]["thunderbird"]["messages"],
                          built[self.INBOX]["cause"]), (2, 1, "awaiting_compaction"))
        self.assertNotIn("cause", built[self.SAVED])
        listed = {row["folder"]: row for row in server.list_folders()["folders"]}
        self.assertEqual((listed[self.INBOX]["messages"], listed[self.INBOX]["in_file"],
                          listed[self.INBOX]["thunderbird"]["messages"]), (2, 2, 1))
        # The time it was indexed is not overwritten by the comparison's count of the same name.
        self.assertRegex(listed[self.INBOX]["indexed"], r"^20\d\d-\d\d-\d\dT")
        shown = cli.render(server.list_folders(), cli.parser().parse_args(["folders"])).splitlines()
        self.assertIn(f"{self.INBOX}: 2 indexed of 2 in the file · Thunderbird lists 1 "
                      "(1 fewer: deleted or moved mail not yet compacted away)", shown)
        self.assertIn(f"{self.SAVED}: 4 indexed of 4 in the file · Thunderbird lists 4", shown)
        # What to do about it is said once, after the folders.
        self.assertTrue(shown[-1].startswith("Mail deleted or moved in Thunderbird stays in an IMAP folder's file"))
        self.assertEqual(sum("compact the folder" in line for line in shown), 1)
        fewer = {"folder_count": 2, "total_messages": 5, "folders": [
            {"folder": "a/INBOX", "messages": 2, "thunderbird": {"messages": 5}, "cause": "not_downloaded"},
            {"folder": "Local Folders/Saved", "messages": 3, "thunderbird": {"messages": 2}}]}
        self.assertEqual(cli.render(fewer, cli.parser().parse_args(["folders"])).splitlines()[1:], [
            "a/INBOX: 2 indexed · Thunderbird lists 5 (3 more: not downloaded for offline use)",
            "Local Folders/Saved: 3 indexed · Thunderbird lists 2",
            "Mail that Thunderbird has not downloaded for offline use is not in the folder's file: search it with --live."])
        report = server.mail_status()
        self.assertEqual(report["index"]["thunderbird_counts"], {
            "folders_compared": 2, "folders_differing": 1, "largest_differences": [
                {"folder": self.INBOX, "indexed": 2, "thunderbird": 1, "cause": "awaiting_compaction"}]})
        # Ordinary on IMAP, so information and not a warning: warnings stay for real problems.
        self.assertFalse(any("Thunderbird lists" in warning for warning in report["warnings"]))

    def test_status_counts_messages_whose_body_was_cut(self):
        self.store("Mail/Local Folders/Long", stored("long", 0, body="word " * 12_000))
        self.refresh()
        self.assertEqual(server.mail_status()["index"]["bodies_truncated"], 1)
