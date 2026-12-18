"""Which profile an index belongs to: no start, search or plain reindex may put another profile's mail in its place.

Each test is a sequence a user can reach without choosing it: a decoy profile,
a second profile with mail, a mail store two profiles share, a volume that is
not mounted, a moved profile, a profile reached through a link.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import freshness, index, server
from test_accounts import account_prefs
from test_profile import mbox, write_prefs


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.db = self.root / "index.sqlite"
        for context in (patch.dict(os.environ, {"TB_MAIL_INDEX_DB": str(self.db)}, clear=True),
                        patch.dict(freshness._profiles, clear=True), patch.dict(server._build, clear=True),
                        patch.object(server, "_background_builds", False)):
            context.start()
            self.addCleanup(context.stop)
        # A is the profile the index is built from; B is the one found instead.
        self.a = self.root / "classic" / "aaaa.default"
        self.b = self.root / "snap" / "bbbb.default"
        mbox(self.a / "ImapMail/work.test/INBOX", "Work inbox")
        mbox(self.a / "Mail/Local Folders/Notes", "Work note")
        mbox(self.b / "ImapMail/home.test/INBOX", "Home inbox")
        for profile in (self.a, self.b):
            write_prefs(profile, {})  # every Thunderbird profile has a prefs.js

    def build(self, profile=None, **options):
        return index.reindex(db_path=self.db, profile=profile or self.a, **options)

    def column(self, name):
        conn = sqlite3.connect(self.db)
        try:
            return sorted(row[0] for row in conn.execute(f"SELECT {name} FROM emails"))
        finally:
            conn.close()

    def subjects(self):
        return self.column("subject")

    def forget_origin(self, schema_3: bool = False):
        """Leave the index as a version without the record built it; ``schema_3`` as 0.6.0 and 0.7.0 did."""
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE IF EXISTS index_origin")
        if schema_3:
            conn.execute("DROP TABLE IF EXISTS folder_audit")
            for column in ("tail_size", "dir_mtime", "anchor_id", "anchor_offset", "anchor_length", "anchor_digest",
                           "tail_base_size", "tail_base_mtime"):
                conn.execute(f"ALTER TABLE folders DROP COLUMN {column}")
            conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()

    def refused(self, profile, **options):
        before = self.subjects()
        with self.assertRaises(index.ProfileChanged) as stop:
            self.build(profile, **options)
        self.assertEqual(self.subjects(), before)
        return str(stop.exception)

    def test_decoy_empty_profile_is_refused_by_reindex_start_and_search(self):
        self.build()
        decoy = self.root / "decoy.default"
        decoy.mkdir()
        self.assertIn(f"TB_PROFILE={self.a}", self.refused(decoy))
        with patch.dict(os.environ, {"TB_PROFILE": str(decoy)}):
            found = server.search_email("work", semantic=False, deduplicate_threads=False)
            self.assertEqual(found["count"], 2)
            with self.assertRaises(index.ProfileChanged):
                server.reindex()
            server._start_background_build(full=False)
            deadline = time.monotonic() + 30
            while not server._build.get("finished") and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertIn("This index was built from", server._build["outcome"]["error"])
        self.assertEqual(self.subjects(), ["Work inbox", "Work note"])

    def test_wrong_profile_with_mail_is_refused_also_at_search_time(self):
        self.build()
        message = self.refused(self.b)
        self.assertIn(f"built from the Thunderbird profile {self.a}", message)
        self.assertIn(f"now {self.b}", message)
        with patch.dict(os.environ, {"TB_PROFILE": str(self.b)}):
            found = server.search_email("inbox", semantic=False)
        self.assertEqual([row["subject"] for row in found["results"]], ["Work inbox"])
        self.assertTrue(found["freshness"]["error"].startswith("This index was built from"))
        self.assertEqual(self.subjects(), ["Work inbox", "Work note"])

    def shared_store(self):
        """An account directory outside both profiles that both name in prefs.js."""
        shared = self.root / "data" / "shared"
        mbox(shared / "Archive", "Shared archive")
        for profile in (self.a, self.b):
            write_prefs(profile, {"mail.server.server9.directory": str(shared)})
        return shared

    def test_shared_external_store_does_not_let_another_profile_in(self):
        self.shared_store()
        self.build()
        self.assertEqual(self.subjects(), ["Shared archive", "Work inbox", "Work note"])
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.forget_origin()
                self.refused(self.b)
                self.refused(self.b, deadline=time.monotonic() + 30)
                self.refused(self.b, folder="shared/Archive")

    def test_profile_on_a_volume_that_is_not_mounted_is_not_replaced(self):
        self.build()
        offline = self.a.parent.with_name("classic.offline")
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.forget_origin()
                self.a.parent.rename(offline)
                try:
                    self.assertIn("tbmail reindex --full" if legacy else "is not on disk now", self.refused(self.b))
                    self.refused(self.b, deadline=time.monotonic() + 30)
                    empty = self.root / "empty.default"
                    empty.mkdir(exist_ok=True)
                    self.refused(empty)
                    with patch.dict(os.environ, {"TB_PROFILE": str(self.b)}), patch.dict(freshness._profiles, clear=True):
                        self.assertEqual(server.search_email("home", semantic=False)["count"], 0)
                finally:
                    offline.rename(self.a.parent)
                stats = self.build()  # mounted again: the index was not touched
                self.assertEqual((stats.folders_indexed, stats.messages_removed), (0, 0))

    def test_moving_an_account_directory_is_not_a_profile_change(self):
        # One profile whose mail is all in an account directory of its own choosing.
        only = self.root / "only.default"
        old, new = self.root / "data" / "ext_old", self.root / "data" / "ext_new"
        mbox(old / "INBOX", "External mail")
        write_prefs(only, {"mail.server.server1.directory": str(old)})
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.db.unlink(missing_ok=True)
                shutil.rmtree(new, ignore_errors=True)
                write_prefs(only, {"mail.server.server1.directory": str(old)})
                self.build(only)
                if legacy:
                    self.forget_origin()
                # Local Directory changed in Thunderbird; the old copy is still on disk.
                mbox(new / "INBOX", "External mail")
                write_prefs(only, {"mail.server.server1.directory": str(new)})
                if legacy:
                    # Without the record nothing shows that the old copy was this profile's:
                    # refused, but not as another profile to select.
                    self.assertNotIn("TB_PROFILE=" + str(old), self.refused(only))
                    continue
                stats = self.build(only)
                self.assertEqual((stats.messages_added, stats.messages_removed), (1, 1))
                self.assertEqual(self.subjects(), ["External mail"])

    def test_folder_names_never_make_another_directory_the_indexed_profile(self):
        # The indexed profile is not mounted, and the profile found instead has a folder of the same name.
        self.build()
        same_names = self.root / "other" / "cccc.default"
        mbox(same_names / "ImapMail/work.test/INBOX", "Somebody else's inbox")
        mbox(same_names / "Mail/Local Folders/Notes", "Somebody else's note")
        write_prefs(same_names, {})
        offline = self.a.parent.with_name("classic.offline")
        self.a.parent.rename(offline)
        self.assertIn("tbmail reindex --full", self.refused(same_names))
        self.refused(same_names, deadline=time.monotonic() + 30, only={"work.test/INBOX"})
        offline.rename(self.a.parent)
        self.assertEqual(self.build().folders_indexed, 0)

    def test_moved_profile_is_refused_like_any_other_directory_until_a_full_rebuild(self):
        self.build()
        moved = self.root / "elsewhere" / "aaaa.default"
        moved.parent.mkdir()
        self.a.rename(moved)
        message = self.refused(moved)
        self.assertIn("is not on disk now", message)
        self.assertIn(f"To rebuild the index from {moved}, run `tbmail reindex --full`", message)
        stats = self.build(moved, full=True)
        self.assertEqual((stats.messages_added, self.subjects(), self.origin()), (2, ["Work inbox", "Work note"], str(moved)))
        self.assertEqual(self.build(moved).folders_indexed, 0)

    def test_the_same_directory_spelled_differently_is_the_same_profile(self):
        self.build()
        conn = index.connect(self.db)
        rows = conn.execute("SELECT * FROM folders").fetchall()
        folders = index.discover_folders(self.a)
        # Another spelling of the profile's path. Whether it names the same directory is the file
        # system's to say (one that ignores case says yes), so both answers are given here, not found on disk.
        spelled = Path(str(self.a).replace("aaaa.default", "AAAA.Default"))
        try:
            with patch.object(index.os.path, "samefile", side_effect=FileNotFoundError), \
                    patch.object(index.os.path, "realpath", side_effect=str):
                # Nothing there by that name: the paths as written decide.
                self.assertEqual(index.other_profile(conn, rows, spelled, folders).origin, self.a)
            with patch.object(index.os.path, "samefile", return_value=True) as same:
                self.assertIsNone(index.other_profile(conn, rows, spelled, folders))
            same.assert_called_once_with(str(self.a), spelled)
        finally:
            conn.close()

    @unittest.skipIf(sys.platform == "win32", "Symbolic links need a privilege on Windows")
    def test_profile_reached_through_a_link_is_the_same_profile(self):
        link = self.root / "linked.default"
        link.symlink_to(self.a, target_is_directory=True)
        self.build(link)
        mbox(self.a / "Mail/Local Folders/Later", "Later note")
        self.assertEqual(self.build(self.a).messages_removed, 0)
        self.assertEqual(self.build(link).messages_removed, 0)
        self.assertEqual(self.subjects(), ["Later note", "Work inbox", "Work note"])

    @unittest.skipIf(sys.platform == "win32", "Symbolic links need a privilege on Windows")
    def test_run_reads_the_directory_its_link_named_when_it_started(self):
        link = self.root / "linked.default"
        link.symlink_to(self.a, target_is_directory=True)
        mbox(self.b / "Mail/Local Folders/Notes", "Home note")  # the same folder name in the other profile
        self.build(link)
        mbox(self.a / "Mail/Local Folders/Notes", "Work note two")
        retargeted = []

        def point_the_link_elsewhere(line):
            if not retargeted:
                link.unlink()
                link.symlink_to(self.b, target_is_directory=True)
                retargeted.append(line)
        self.build(link, progress=point_the_link_elsewhere)
        self.assertTrue(retargeted)
        self.assertEqual(self.subjects(), ["Work inbox", "Work note", "Work note two"])
        self.assertIn(f"now {link}", self.refused(link))  # the next run finds another profile there

    def test_account_and_folder_scope_do_not_get_around_the_guard(self):
        # Both profiles have the same account directory and folder name, as a copied profile has.
        for profile, subject in ((self.a, "First copy"), (self.b, "Second copy")):
            write_prefs(profile, account_prefs())
            mbox(profile / "ImapMail/imap.example.test-1/INBOX", subject)
        self.build()
        self.refused(self.b, folder="imap.example.test-1/INBOX")
        self.refused(self.b, only={"imap.example.test-1/INBOX"}, deadline=time.monotonic() + 30)
        with patch.dict(os.environ, {"TB_PROFILE": str(self.b), "TB_MCP_ACCOUNTS": "account1"}):
            found = server.search_email("copy", account="account1", semantic=False)
            self.assertEqual([row["subject"] for row in found["results"]], ["First copy"])
            self.assertIn("error", found["freshness"])
            with self.assertRaises(Exception):
                server.reindex(folder="imap.example.test-1/INBOX")
        self.assertIn("First copy", self.subjects())
        self.assertNotIn("Second copy", self.subjects())

    def test_index_without_a_record_is_adopted_only_where_the_evidence_agrees(self):
        self.build()
        self.forget_origin()
        self.refused(self.b)  # its folders lie in another profile that is there
        self.assertIsNone(self.origin())  # a refusal records nothing
        mbox(self.a / "Mail/Local Folders/Later", "Later note")
        self.assertEqual(self.build().messages_added, 1)  # the profile its folders lie in adopts it
        self.assertEqual(self.origin(), str(self.a))
        self.refused(self.b)

    def test_upgraded_index_is_adopted_while_an_account_directory_that_is_itself_the_folder_is_away(self):
        # A Maildir account directory outside the profile: the folder is the directory prefs.js names.
        direct = self.root / "volume" / "direct"
        for part in ("cur", "new", "tmp"):
            (direct / part).mkdir(parents=True)
        (direct / "cur" / "1.M1.host:2,S").write_bytes(b"Subject: On the volume\nMessage-ID: <v@example.test>\n\nBody\n")
        write_prefs(self.a, {"mail.server.server7.directory": str(direct)})
        self.build()
        self.forget_origin(schema_3=True)
        (self.root / "volume").rename(self.root / "volume.away")  # not mounted at the first refresh after the upgrade
        stats = self.build()
        self.assertEqual((stats.messages_removed, stats.folders_kept, self.origin()), (0, 1, str(self.a)))
        self.assertIn("On the volume", self.subjects())

    def test_index_without_a_record_is_judged_folder_by_folder_not_by_directory(self):
        # Two profiles share an account directory. The second also names the first one's Local Folders
        # in its prefs.js, which discovery ignores because it has a Local Folders of its own.
        first, second, shared = self.root / "first.default", self.root / "second.default", self.root / "data" / "shared"
        mbox(shared / "Archive", "Shared archive")
        mbox(first / "Mail/Local Folders/Notes", "First note")
        mbox(second / "Mail/Local Folders/Notes", "Second note")
        write_prefs(first, {"mail.server.server9.directory": str(shared)})
        write_prefs(second, {"mail.server.server9.directory": str(shared),
                             "mail.server.server8.directory": str(first / "Mail/Local Folders")})
        self.db.unlink(missing_ok=True)
        self.build(first)
        self.forget_origin(schema_3=True)
        self.assertEqual([f.name for f in index.discover_folders(second)], ["Local Folders/Notes", "shared/Archive"])
        self.assertIn(str(first / "Mail/Local Folders/Notes"), self.refused(second))
        self.refused(second, deadline=time.monotonic() + 30, only={"Local Folders/Notes"})
        self.assertEqual((self.subjects(), self.origin()), (["First note", "Shared archive"], None))
        self.assertEqual(self.build(first).messages_removed, 0)  # the first reads its own files: adopted

    def test_offline_profile_that_shares_an_account_directory_is_not_adopted_by_the_other(self):
        # The index has no record. Its profile is not mounted; the profile found instead shares one
        # account directory with it, so one indexed folder is a folder of both.
        self.shared_store()
        self.build()
        self.forget_origin(schema_3=True)
        offline = self.a.parent.with_name("classic.offline")
        self.a.parent.rename(offline)
        try:
            # The other folders are gone from disk, but they were never in a mail directory of this profile.
            self.assertIn(f"{self.a}{os.sep}", self.refused(self.b))  # names one of them
            self.refused(self.b, deadline=time.monotonic() + 30, only={"shared/Archive"})
            # Naming the offline profile's directory in prefs.js does not make it this profile's: it has
            # a Local Folders of its own, so discovery would not use it.
            mbox(self.b / "Mail/Local Folders/Notes", "Home note")
            write_prefs(self.b, {"mail.server.server9.directory": str(self.root / "data" / "shared"),
                                 "mail.server.server8.directory": str(self.a / "Mail/Local Folders")})
            self.refused(self.b)
            self.assertEqual((self.subjects(), self.origin()), (["Shared archive", "Work inbox", "Work note"], None))
        finally:
            offline.rename(self.a.parent)
        self.assertEqual(self.build().messages_removed, 0)

    def test_upgraded_index_is_adopted_where_the_file_system_ignores_case(self):
        mbox(self.a / "ImapMail/work.test/Trash", "Binned")
        mbox(self.a / "ImapMail/work.test/Archive", "Archived")
        self.build()
        self.forget_origin(schema_3=True)
        # The index wrote the profile's path in another letter case than the one now in use.
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE folders SET path=replace(path, 'aaaa.default', 'AAAA.Default')")
        conn.commit()
        conn.close()
        (self.a / "ImapMail/work.test/Archive").unlink()            # deleted since
        (self.a / "ImapMail/work.test/Trash").write_bytes(b"")      # emptied since
        real_identity, real_stat = index._identity, os.stat

        def folded(path):
            return str(path).replace("AAAA.Default", "aaaa.default")
        with patch.object(index, "_identity", side_effect=lambda path: real_identity(folded(path))), \
                patch.object(index.os, "stat", side_effect=lambda path, *a, **k: real_stat(folded(path), *a, **k)):
            rows = sqlite3.connect(self.db)
            rows.row_factory = sqlite3.Row
            try:
                self.assertIsNone(index.other_profile(rows, rows.execute("SELECT * FROM folders").fetchall(),
                                                      self.a, index.discover_folders(self.a)))
            finally:
                rows.close()

    def test_messages_without_folder_records_are_not_an_empty_index(self):
        # An index from an old version can hold messages of folders it no longer lists.
        self.build()
        self.forget_origin()
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM folders")
        conn.commit()
        conn.close()
        for profile in (self.b, self.a):  # nothing ties the messages to either
            with self.subTest(profile=profile.name):
                message = self.refused(profile)
                self.assertIn("tbmail reindex --full", message)
                self.refused(profile, deadline=time.monotonic() + 30)
        self.assertEqual((self.subjects(), self.origin()), (["Work inbox", "Work note"], None))
        stats = self.build(self.b, full=True)
        self.assertEqual((stats.messages_removed, self.subjects(), self.origin()), (2, ["Home inbox"], str(self.b)))

    def test_index_without_a_record_is_not_adopted_where_its_files_are_not_this_profiles(self):
        # Two profiles whose mail is all in account directories of their own, with the same folder names.
        profiles = {}
        for name in ("first", "second"):
            profiles[name] = self.root / f"{name}.default"
            mbox(self.root / f"external-{name}" / "account" / "INBOX", f"Mail of the {name}")
            write_prefs(profiles[name], {"mail.server.server1.directory": str(self.root / f"external-{name}" / "account")})
        self.db.unlink(missing_ok=True)
        self.build(profiles["first"])
        self.forget_origin(schema_3=True)
        message = self.refused(profiles["second"])
        self.assertIn("tbmail reindex --full", message)
        self.assertIn(str(self.root / "external-first" / "account" / "INBOX"), message)
        self.assertNotIn("TB_PROFILE=" + str(self.root / "external-first"), message)  # not a profile to select
        self.refused(profiles["second"], deadline=time.monotonic() + 30)
        # Nor by a profile that has none of its folders, or no folders at all.
        self.refused(self.b)
        decoy = self.root / "decoy.default"
        decoy.mkdir()
        self.refused(decoy)
        self.assertIsNone(self.origin())
        # Its own profile reads the files it indexed: adopted without a word.
        self.assertEqual(self.build(profiles["first"]).messages_removed, 0)
        self.assertEqual(self.origin(), str(profiles["first"]))

    def test_upgraded_index_of_an_unchanged_profile_is_adopted_silently(self):
        # As 0.6.0 or 0.7.0 left it: accounts inside the profile and one outside it.
        outside = self.root / "data" / "ext"
        mbox(outside / "INBOX", "External inbox")
        mbox(outside / "Old", "External old")
        mbox(self.a / "ImapMail/work.test/Trash", "Binned")
        mbox(self.a / "ImapMail/work.test/Archive", "Archived")
        write_prefs(self.a, {"mail.server.server7.directory": str(outside)})
        self.build()
        self.forget_origin(schema_3=True)
        # Since then: a folder deleted inside the profile and one outside it, and the bin emptied.
        (self.a / "ImapMail/work.test/Archive").unlink()
        (outside / "Old").unlink()
        (self.a / "ImapMail/work.test/Trash").write_bytes(b"")
        mbox(self.a / "Mail/Local Folders/Later", "Later note")
        for attempt in ("first refresh after the upgrade", "the next one"):
            with self.subTest(attempt=attempt):
                stats = self.build()
                self.assertEqual(self.subjects(), ["External inbox", "Later note", "Work inbox", "Work note"])
                self.assertEqual((stats.folders_kept, self.origin()), (0, str(self.a)))
        # With the profile's ImapMail not mounted at that first refresh: taken over all the same, and its mail kept.
        self.db.unlink()
        self.build()
        self.forget_origin(schema_3=True)
        away = self.a / "ImapMail.away"
        (self.a / "ImapMail").rename(away)
        stats = self.build()
        self.assertEqual((stats.messages_removed, stats.folders_kept, self.origin()), (0, 1, str(self.a)))
        away.rename(self.a / "ImapMail")
        # At search time too, on a fresh copy of that upgraded index.
        self.db.unlink()
        (self.a / "Mail/Local Folders/Later").unlink()
        self.build()
        self.forget_origin(schema_3=True)
        mbox(self.a / "Mail/Local Folders/Later", "Later note")
        with patch.dict(os.environ, {"TB_PROFILE": str(self.a)}):
            found = server.search_email("later", semantic=False)
        self.assertEqual((found["count"], found["freshness"]["current"], self.origin()), (1, True, str(self.a)))

    def incomplete(self):
        return index.build_incomplete(self.db)

    def test_refresh_that_another_profiles_rebuild_overtook_stops_without_writing(self):
        self.build()
        for number, options in enumerate(({}, {"deadline": time.monotonic() + 30})):
            with self.subTest(options=options):
                mbox(self.a / "Mail/Local Folders/Notes", f"More work {number}")  # a folder for this refresh to parse
                overtaken = []

                def rebuild_meanwhile(line):
                    # This run has passed its check and holds no lock yet: another process rebuilds for B.
                    if not overtaken:
                        overtaken.append(self.build(self.b, full=True))
                with self.assertRaisesRegex(index.ProfileChanged, f"built from the Thunderbird profile {self.b}"):
                    self.build(self.a, progress=rebuild_meanwhile, **options)
                self.assertEqual((self.subjects(), self.origin(), self.incomplete()), (["Home inbox"], str(self.b), False))
                self.build(self.a, full=True)  # back, for the next round

    def test_two_runs_cannot_both_decide_who_owns_a_new_index(self):
        self.db.unlink(missing_ok=True)
        index.connect(self.db).close()
        real, second = index.other_profile, []

        def decide(*arguments):
            if not second:
                # While this run decides, a run for another profile starts. It cannot get in.
                second.append(None)
                with self.assertRaises(sqlite3.OperationalError) as busy:
                    self.build(self.b, deadline=time.monotonic() + 0.3)
                second.append(index.is_busy(busy.exception))
            return real(*arguments)
        with patch.object(index, "other_profile", side_effect=decide):
            self.build(self.a)
        self.assertEqual((second, self.subjects(), self.origin()), ([None, True], ["Work inbox", "Work note"], str(self.a)))
        self.refused(self.b)

    def test_interrupted_rebuild_for_another_profile_leaves_that_profiles_index(self):
        self.build()
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                if legacy:
                    self.forget_origin()
                # It fails on the first folder it reads: nothing of B is indexed yet.
                with patch.object(index, "_iter_messages", side_effect=OSError("disk trouble")), self.assertRaises(OSError):
                    self.build(self.b, full=True)
                # Never B's name over A's mail: the old mail went in the transaction that recorded B.
                self.assertEqual((self.subjects(), self.origin(), self.incomplete()), ([], str(self.b), True))
                self.refused(self.a)
                stats = self.build(self.b)  # a plain refresh carries on
                self.assertEqual((stats.messages_added, self.subjects(), self.incomplete()), (1, ["Home inbox"], False))
                self.build(self.a, full=True)

    def test_rebuild_from_a_profile_without_mail_leaves_an_index_that_is_nobodys(self):
        self.build()
        empty = self.root / "empty.default"
        empty.mkdir()
        stats = self.build(empty, full=True)
        self.assertEqual((stats.messages_removed, self.subjects(), self.origin()), (2, [], None))
        # The next profile with mail takes it, at a plain refresh.
        self.assertEqual((self.build(self.a).messages_added, self.origin()), (2, str(self.a)))

    def test_full_rebuild_of_the_same_profile_keeps_message_ids(self):
        self.build()
        ids = self.column("id")
        stats = self.build(full=True)
        self.assertEqual((stats.messages_removed, self.column("id"), self.origin()), (0, ids, str(self.a)))

    def origin(self):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT value FROM index_origin WHERE key='profile'").fetchone()
            return row[0] if row else None
        except sqlite3.OperationalError:
            return None
        finally:
            conn.close()

    def test_full_rebuild_takes_the_profile_in_use_and_records_it(self):
        self.build()
        self.assertEqual(self.origin(), str(self.a))
        stats = self.build(self.b, full=True)
        self.assertEqual((stats.messages_removed, self.subjects(), self.origin()), (2, ["Home inbox"], str(self.b)))
        self.assertEqual(self.build(self.b).folders_indexed, 0)
        self.refused(self.a)


if __name__ == "__main__":
    unittest.main()
