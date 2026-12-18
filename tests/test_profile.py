"""Profile discovery checks never inspect a user's real Thunderbird directory."""

from contextlib import closing
import json
import mailbox
import os
import shutil
from email.message import EmailMessage
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from thunderbird_mcp import index, maildir, outgoing, profile
from test_accounts import account_prefs


SNAP = "snap/thunderbird/common/.thunderbird"


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        for context in (patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.home)):
            context.start()
            self.addCleanup(context.stop)

    def tree(self, root: str, name: str = "abcd1234.default", *, mail: bool = True, used: float | None = None) -> Path:
        """A profile listed by the profiles.ini of a location under the synthetic home."""
        folder = self.home / root / name
        folder.mkdir(parents=True)
        if mail:
            mbox(folder / "ImapMail/example.test/INBOX")
        else:
            (folder / "Mail").mkdir()  # Thunderbird makes the directories at first start; that is not mail
        if used is not None:
            (folder / "prefs.js").write_text("", encoding="utf-8")
            os.utime(folder / "prefs.js", (used, used))
        (self.home / root / "profiles.ini").write_text(
            f"[Profile0]\nName=default\nIsRelative=1\nPath={name}\nDefault=1\n\n[General]\nVersion=2\n", encoding="utf-8")
        return folder

    def test_missing_profile_lists_every_location_and_explains_override(self):
        with self.assertRaisesRegex(FileNotFoundError, "Set TB_PROFILE") as result:
            profile.find_profile()
        self.assertIsInstance(result.exception, profile.ProfileNotFound)
        for root in profile._candidate_roots():
            self.assertIn(str(root), str(result.exception))
        self.assertIn(str(self.home / SNAP), str(result.exception))

    def test_each_standard_location_is_found_on_its_own(self):
        locations = (".thunderbird", ".config/thunderbird", ".mozilla-thunderbird", SNAP,
                     "snap/thunderbird/current/.config/thunderbird",
                     ".var/app/org.mozilla.Thunderbird/.thunderbird",
                     ".var/app/org.mozilla.thunderbird/.thunderbird",
                     ".var/app/org.mozilla.thunderbird_esr/.thunderbird")
        for number, location in enumerate(locations):
            with self.subTest(location=location):
                self.home = Path(self.temporary.name) / str(number)
                with patch.object(Path, "home", return_value=self.home):
                    selected = self.tree(location)
                    choice = profile.locate_profile()
                # Same file, not same spelling: two of the Flatpak names differ only by
                # case, which is one directory on macOS and Windows.
                self.assertTrue(os.path.samefile(choice.path, selected))
                self.assertTrue(os.path.samefile(choice.source, self.home / location / "profiles.ini"))
                self.assertEqual((choice.others, choice.unreadable, choice.note()), ((), (), None))

    def test_xdg_config_home_is_used_only_when_absolute(self):
        selected = self.tree("xdg/thunderbird")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "xdg")}):
            self.assertEqual(profile.find_profile(), selected)
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": "xdg"}), self.assertRaises(profile.ProfileNotFound):
            profile.find_profile()

    def test_profile_with_mail_wins_over_an_empty_one_in_an_earlier_location(self):
        # The reported case: an unused ~/.thunderbird beside the Snap's profile.
        self.tree(".thunderbird", "old00000.default", mail=False, used=2_000_000_000)
        selected = self.tree(SNAP, used=1_000_000_000)
        choice = profile.locate_profile()
        self.assertEqual(choice.path, selected)
        self.assertEqual(choice.others, ())

    def test_most_recently_used_location_wins_and_the_other_is_reported(self):
        classic = self.tree(".thunderbird", "old00000.default", used=1_000_000_000)
        snap = self.tree(SNAP, used=1_000_000_000)
        flatpak = self.tree(".var/app/org.mozilla.Thunderbird/.thunderbird", "flat0000.default", mail=False, used=1_900_000_000)
        # A copy that Thunderbird has not used since ties with its original: the first location stays.
        self.assertEqual(profile.find_profile(), classic)
        for newer, older in ((snap, classic), (classic, snap)):
            os.utime(newer / "prefs.js", (1_800_000_000, 1_800_000_000))
            os.utime(older / "prefs.js", (1_700_000_000, 1_700_000_000))
            choice = profile.locate_profile()
            self.assertEqual((choice.path, choice.others), (newer, (older,)))
            self.assertIn(str(older), choice.note())
            self.assertIn("TB_PROFILE", choice.note())
        # session.json counts as use too; a profile without mail never competes.
        (snap / "session.json").write_text("{}", encoding="utf-8")
        os.utime(snap / "session.json", (1_850_000_000, 1_850_000_000))
        self.assertEqual(profile.find_profile(), snap)
        self.assertNotIn(flatpak, profile.locate_profile().others)
        with patch.dict(os.environ, {"TB_PROFILE": str(flatpak)}):
            choice = profile.locate_profile()
        self.assertEqual((choice.path, choice.source, choice.note()), (flatpak, "TB_PROFILE", None))

    @unittest.skipIf(sys.platform == "win32", "Symbolic links need a privilege on Windows")
    def test_one_profile_reached_through_two_locations_is_one_profile(self):
        self.tree(SNAP)
        (self.home / ".thunderbird").symlink_to(self.home / SNAP, target_is_directory=True)
        choice = profile.locate_profile()
        self.assertEqual(choice.path, self.home / ".thunderbird/abcd1234.default")
        self.assertEqual(choice.others, ())

    def test_largest_mail_store_of_a_location_is_kept_and_thunderbirds_default_is_reported(self):
        root = self.home / ".thunderbird"
        small, large = root / "small.default", root / "large.default-release"
        for folder, size in ((small, 1), (large, 100)):
            (folder / "Mail/Local Folders").mkdir(parents=True)
            (folder / "Mail/Local Folders/Inbox").write_bytes(b"x" * size)
            (folder / "Mail/Local Folders/Inbox.msf").touch()
        listed = "[Profile0]\nName=a\nIsRelative=1\nPath=small.default\n[Profile1]\nName=b\nIsRelative=1\nPath=large.default-release\n"
        marked = listed.replace("Path=small.default\n", "Path=small.default\nDefault=1\n")
        # Each case: profiles.ini, and the default Thunderbird opens when it is not the profile read.
        cases = (
            (listed, None),
            (listed + "[Profile2]\nName=gone\nIsRelative=1\nPath=missing.default\nDefault=1\n", None),
            (listed + "[InstallABCDEF0123456789]\nDefault=small.default\nLocked=1\n", small),
            (listed + f"[InstallABCDEF0123456789]\nDefault={small}\n", small),
            (listed + "[InstallABCDEF0123456789]\nDefault=large.default-release\n", None),
            # Two installations disagree, so neither is known to be the one in use.
            (listed + "[Install01]\nDefault=small.default\n[Install02]\nDefault=large.default-release\n", None),
            # An installation without a default disagrees with one that names a profile.
            (listed + "[Install01]\nDefault=small.default\n[Install02]\nDefault=\n", None),
            (listed + "[Install01]\nDefault=small.default\n[Install02]\nLocked=1\n", None),
            # Thunderbird's own parser takes a repeated key or section; the last value counts.
            (listed + "[Profile1]\nName=b\nName=again\nIsRelative=1\nPath=large.default-release\n", None),
            (marked, small),
            # An installation's own default is what Thunderbird opens, before Default=1.
            (marked + "[Install01]\nDefault=large.default-release\n", None),
        )
        for contents, default in cases:
            with self.subTest(contents=contents):
                (root / "profiles.ini").write_text(contents, encoding="utf-8")
                choice = profile.locate_profile()
                # The profile earlier versions read: an existing index keeps it.
                self.assertEqual((choice.path, choice.default), (large, default))
                if default is None:
                    self.assertIsNone(choice.note())
                else:
                    self.assertIn(f"Thunderbird's default profile is {small}", choice.note())
                    self.assertIn("TB_PROFILE", choice.note())
        # A default without mail is reported as well; the profile with mail is read.
        (small / "Mail/Local Folders/Inbox").write_bytes(b"")  # emptied; its directories stay
        (root / "profiles.ini").write_text(marked, encoding="utf-8")
        choice = profile.locate_profile()
        self.assertEqual((choice.path, choice.default), (large, small))

    def test_profiles_file_paths_follow_thunderbird(self):
        root = self.home / ".thunderbird"
        root.mkdir()
        elsewhere = self.home / "elsewhere"
        (elsewhere / "Mail").mkdir(parents=True)
        (root / "relative.default").mkdir()
        # An absolute path is used as written; a relative one marked absolute names nothing.
        (root / "profiles.ini").write_bytes(
            b"\xef\xbb\xbf[Profile0]\nName=a\nIsRelative=0\nPath=relative.default\n"
            + f"[Profile1]\nName=b\nIsRelative=0\nPath={elsewhere}\n".encode())
        self.assertEqual(profile.find_profile(), elsewhere)
        (root / "profiles.ini").write_text("[Profile0]\nName=a\nIsRelative=0\nPath=relative.default\n", encoding="utf-8")
        with self.assertRaises(profile.ProfileNotFound):
            profile.find_profile()
        (root / "profiles.ini").write_text("[Profile0]\nName=a\nIsRelative=1\nPath=deleted.default\n", encoding="utf-8")
        with self.assertRaises(profile.ProfileNotFound):
            profile.find_profile()

    def test_macos_profile_root_and_literal_percent_path(self):
        root = self.home / "Library/Thunderbird"
        selected = root / "Profiles/100% mail"
        selected.mkdir(parents=True)
        (root / "profiles.ini").write_text("[Profile0]\nIsRelative=1\nPath=Profiles/100% mail\n", encoding="utf-8")
        with patch.object(profile.sys, "platform", "darwin"):
            self.assertEqual(profile.find_profile(), selected)
            self.assertEqual(profile._candidate_roots()[0], root)

    def test_empty_mail_directories_are_not_mail_and_an_account_directory_elsewhere_is(self):
        # A newer profile that Thunderbird started once: Mail/Local Folders exists, with nothing in it.
        stub = self.tree(SNAP, "stub0000.default", mail=False, used=2_000_000_000)
        (stub / "Mail/Local Folders").mkdir()
        (stub / "Mail/Local Folders/Trash").touch()
        (stub / "Mail/Local Folders/Trash.msf").touch()
        populated = self.tree(".thunderbird", "old00000.default", used=1_000_000_000)
        choice = profile.locate_profile()
        self.assertEqual((choice.path, choice.others), (populated, ()))
        # All of a profile's mail in an account directory of its own counts as mail too.
        shutil.rmtree(populated / "ImapMail")
        self.assertEqual(profile.find_profile(), stub)  # most recently used, when neither has mail
        mbox(self.home / "data/acct/INBOX")
        write_prefs(populated, {"mail.server.server1.directory": str(self.home / "data/acct")})
        os.utime(populated / "prefs.js", (1_000_000_000, 1_000_000_000))
        self.assertEqual(profile.find_profile(), populated)
        # A Maildir folder with a message is mail; one with empty cur and new is not.
        shutil.rmtree(self.home / "data")
        maildir_folder = populated / "ImapMail/example.test/INBOX"
        for part in ("cur", "new", "tmp"):
            (maildir_folder / part).mkdir(parents=True)
        self.assertEqual(profile.find_profile(), stub)
        (maildir_folder / "cur/1700000000.M1.host:2,S").write_bytes(b"Subject: x\n\nbody\n")
        self.assertEqual(profile.find_profile(), populated)

    def test_discovery_looks_at_directory_entries_only_and_sizes_stores_once(self):
        root = self.home / ".thunderbird"
        profiles = [root / "one.default", root / "two.default-release"]
        for number, folder in enumerate(profiles, 1):
            mbox(folder / "ImapMail/example.test/INBOX")
            (folder / "ImapMail/example.test/INBOX").write_bytes(b"x" * 1000 * number)
            messages = folder / "ImapMail/example.test/Archive/cur"
            messages.mkdir(parents=True)
            for index in range(300):  # a Maildir folder with many message files
                (messages / f"{index}.M1.host:2,S").write_bytes(b"Subject: x\n\nbody\n")
            deep = folder / "ImapMail/example.test/INBOX.sbd/Old.sbd"
            deep.mkdir(parents=True)
            for index in range(300):
                (deep / f"sub{index}").write_bytes(b"y")
        (root / "profiles.ini").write_text(
            "[Profile0]\nName=a\nIsRelative=1\nPath=one.default\n[Profile1]\nName=b\nIsRelative=1\nPath=two.default-release\n",
            encoding="utf-8")
        seen = []
        real_scandir, real_stat = os.scandir, os.stat

        def scandir(path):
            seen.append(("scandir", str(path)))
            return real_scandir(path)

        def stat(path, *args, **kwargs):
            seen.append(("stat", str(path)))
            return real_stat(path, *args, **kwargs)
        with patch.dict(profile._footprints, clear=True), patch.object(profile.os, "scandir", scandir), \
                patch.object(profile.os, "stat", stat), patch.object(Path, "rglob", side_effect=AssertionError("walked")):
            self.assertEqual(profile.find_profile(), profiles[1])  # the larger store, by its top-level folders
            first = len(seen)
            for _ in range(5):
                self.assertEqual(profile.find_profile(), profiles[1])
        # No message file and nothing below a subfolder directory was looked at.
        self.assertFalse([path for _, path in seen if ".M1.host" in path or "Old.sbd" in path])
        self.assertLess(first, 60)
        # Later discoveries reuse the sizes: only the look for any mail at all is repeated.
        self.assertLess((len(seen) - first) / 5, first)

    def test_linux_selection_preserves_largest_populated_profile(self):
        root = self.home / ".thunderbird"
        stub, populated = root / "empty.default", root / "mail.default-release"
        stub.mkdir(parents=True)
        mail = populated / "ImapMail/example.test"
        mail.mkdir(parents=True)
        (mail / "INBOX").write_bytes(b"synthetic content")
        (mail / "INBOX.msf").touch()
        (root / "profiles.ini").write_text("[Profile0]\nPath=empty.default\nDefault=1\n[Profile1]\nPath=mail.default-release\n", encoding="utf-8")
        with patch.object(profile.sys, "platform", "linux"):
            self.assertEqual(profile.find_profile(), populated)

    def test_windows_roaming_profile_discovery_and_backslash_paths(self):
        roaming = self.home / "custom roaming"
        root = roaming / "Thunderbird"
        selected = root / "Profiles" / "100% native mail"
        selected.mkdir(parents=True)
        (root / "profiles.ini").write_text("[Profile0]\nIsRelative=1\nPath=Profiles\\100% native mail\n", encoding="utf-8")
        with patch.object(profile.sys, "platform", "win32"), patch.dict(os.environ, {"APPDATA": str(roaming)}):
            self.assertEqual(profile._candidate_roots()[0], root)
            self.assertEqual(profile.find_profile(), selected)
        with patch.object(profile.sys, "platform", "win32"), patch.dict(os.environ, {"APPDATA": "relative"}):
            self.assertEqual(profile._candidate_roots()[0], self.home / "AppData/Roaming/Thunderbird")

    def test_absolute_profile_location_and_explicit_override(self):
        root = self.home / ".thunderbird"
        root.mkdir()
        selected = self.home / "mail elsewhere"
        selected.mkdir()
        (root / "profiles.ini").write_text(f"[Profile0]\nIsRelative=0\nPath={selected}\n", encoding="utf-8")
        self.assertEqual(profile.find_profile(), selected)
        override = self.home / "another profile"
        override.mkdir()
        with patch.dict(os.environ, {"TB_PROFILE": str(override)}):
            self.assertEqual(profile.find_profile(), override)

    def test_malformed_profiles_file_gives_actionable_error(self):
        root = self.home / ".thunderbird"
        root.mkdir()
        (root / "profiles.ini").write_text("not an ini file", encoding="utf-8")
        with self.assertRaisesRegex(profile.ProfileNotFound, "Set TB_PROFILE") as result:
            profile.find_profile()
        self.assertIn(f"Could not read: {root / 'profiles.ini'}", str(result.exception))
        self.assertNotIn("not an ini file", str(result.exception))
        # Another location still works, and the unread file is not passed over in silence.
        selected = self.tree(SNAP)
        choice = profile.locate_profile()
        self.assertEqual((choice.path, choice.unreadable), (selected, (root / "profiles.ini",)))
        self.assertIn(str(root / "profiles.ini"), choice.note())


def write_prefs(path: Path, prefs: dict) -> None:
    path.mkdir(parents=True, exist_ok=True)
    lines = [f"user_pref({json.dumps(key)}, {json.dumps(value)});" for key, value in prefs.items()]
    (path / "prefs.js").write_text("// Synthetic prefs\n" + "\n".join(lines) + "\n", encoding="utf-8")


def mbox(path: Path, subject: str = "Synthetic") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    message = EmailMessage()
    message["From"] = "sender@example.test"
    message["To"] = "reader@example.test"
    message["Subject"] = subject
    message["Message-ID"] = f"<{subject.replace(' ', '-')}@example.test>"
    message.set_content("A synthetic message.")
    box = mailbox.mbox(path)
    try:
        box.add(message)
        box.flush()
    finally:
        box.close()
    Path(str(path) + ".msf").touch()
    return path


class ExternalStoreTests(unittest.TestCase):
    """Thunderbird accounts may keep their store outside the profile (Local Directory)."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.profile = self.root / "profile"
        self.inside = self.profile / "ImapMail" / "imap.example.test-1"
        self.outside = self.root / "Documents" / "mail.example.test"
        mbox(self.inside / "INBOX", "inside")
        env = {"TB_PROFILE": str(self.profile), "TB_OUTBOX_DB": str(self.root / "outbox.sqlite")}
        context = patch.dict(os.environ, env, clear=True)
        context.start()
        self.addCleanup(context.stop)

    def names(self):
        return [folder.name for folder in profile.discover_folders(self.profile)]

    def test_store_outside_profile_is_named_like_its_account_prefix(self):
        mbox(self.outside / "INBOX", "outside inbox")
        mbox(self.outside / "Archives.sbd" / "2025", "outside archive")
        mbox(self.root / "archive" / "Old", "local archive")
        prefs = account_prefs()
        del prefs["mail.server.server2.directory-rel"]
        prefs.update({
            "mail.server.server1.directory": str(self.inside),
            "mail.server.server2.directory": str(self.outside),
            "mail.server.server3.directory-rel": "[ProfD]../archive",
        })
        write_prefs(self.profile, prefs)
        self.assertEqual(self.names(), ["archive/Old", "imap.example.test-1/INBOX",
                                        "mail.example.test/Archives/2025", "mail.example.test/INBOX"])
        self.assertEqual(outgoing.account_config("account2")["account_prefix"], "mail.example.test/")

    def test_index_reads_store_outside_profile(self):
        mbox(self.outside / "INBOX", "outside inbox")
        write_prefs(self.profile, {"mail.server.server2.directory": str(self.outside)})
        database = self.root / "index.sqlite"
        index.reindex(db_path=database, profile=self.profile)
        with closing(sqlite3.connect(database)) as conn:
            rows = conn.execute("SELECT folder, subject FROM emails ORDER BY folder").fetchall()
        self.assertEqual(rows, [("imap.example.test-1/INBOX", "inside"), ("mail.example.test/INBOX", "outside inbox")])

    def test_overlapping_colliding_missing_and_relative_directories_are_ignored(self):
        collision = self.root / "other" / "imap.example.test-1"
        mbox(collision / "INBOX", "collision")
        mbox(self.profile / "Mail" / "Local Folders" / "Inbox", "local")
        write_prefs(self.profile, {
            "mail.server.server1.directory": str(self.inside),
            "mail.server.server2.directory": str(collision),
            "mail.server.server3.directory": str(self.root / "missing"),
            "mail.server.server4.directory": str(self.profile),
            "mail.server.server5.directory": "relative/mail",
            "mail.server.server6.directory-rel": "[ProfD]Mail/Local Folders",
        })
        self.assertEqual(self.names(), ["imap.example.test-1/INBOX", "Local Folders/Inbox"])

    def test_first_server_keeps_a_shared_directory_name(self):
        first, second = self.root / "a" / "mail.example.test", self.root / "b" / "mail.example.test"
        mbox(first / "INBOX", "first")
        mbox(second / "INBOX", "second")
        write_prefs(self.profile, {"mail.server.server10.directory": str(second),
                                   "mail.server.server2.directory": str(first)})
        folders = {folder.name: folder.path for folder in profile.discover_folders(self.profile)}
        self.assertEqual(folders["mail.example.test/INBOX"], (first / "INBOX").resolve())
        self.assertEqual(len(folders), 2)

    def test_unreadable_preferences_keep_profile_stores(self):
        self.profile.mkdir(exist_ok=True)
        (self.profile / "prefs.js").write_bytes(b"user_pref(\"mail.server.server1.directory\", \"\xff\");\n")
        self.assertEqual(self.names(), ["imap.example.test-1/INBOX"])

    def test_maildir_store_outside_profile(self):
        folder = self.outside / "INBOX"
        for name in ("cur", "tmp"):
            (folder / name).mkdir(parents=True)
        write_prefs(self.profile, {"mail.server.server2.directory": str(self.outside)})
        self.assertEqual([item.name for item in maildir.discover(self.profile)], ["mail.example.test/INBOX"])


if __name__ == "__main__":
    unittest.main()
