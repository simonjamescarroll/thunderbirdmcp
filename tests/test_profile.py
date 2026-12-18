"""Profile discovery checks never inspect a user's real Thunderbird directory."""

from contextlib import closing
import json
import mailbox
import os
from email.message import EmailMessage
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from thunderbird_mcp import index, maildir, outgoing, profile
from test_accounts import account_prefs


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        for context in (patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.home)):
            context.start()
            self.addCleanup(context.stop)

    def test_missing_profile_explains_override(self):
        with self.assertRaisesRegex(FileNotFoundError, "Set TB_PROFILE"):
            profile.find_profile()

    def test_macos_profile_root_and_literal_percent_path(self):
        root = self.home / "Library/Thunderbird"
        selected = root / "Profiles/100% mail"
        selected.mkdir(parents=True)
        (root / "profiles.ini").write_text("[Profile0]\nIsRelative=1\nPath=Profiles/100% mail\n", encoding="utf-8")
        with patch.object(profile.sys, "platform", "darwin"):
            self.assertEqual(profile.find_profile(), selected)
            self.assertEqual(profile._candidate_roots()[0], root)

    def test_linux_selection_preserves_largest_populated_profile(self):
        root = self.home / ".thunderbird"
        stub, populated = root / "empty.default", root / "mail.default-release"
        stub.mkdir(parents=True)
        mail = populated / "ImapMail/example.test"
        mail.mkdir(parents=True)
        (mail / "INBOX").write_bytes(b"synthetic content")
        (root / "profiles.ini").write_text("[Profile0]\nPath=empty.default\nDefault=1\n[Profile1]\nPath=mail.default-release\n", encoding="utf-8")
        with patch.object(profile.sys, "platform", "linux"):
            self.assertEqual(profile.find_profile(), populated)

    def test_linux_xdg_profile_root_is_found_after_the_legacy_one(self):
        def root(directory):
            selected = directory / "abc.default-release"
            (selected / "ImapMail").mkdir(parents=True)
            (directory / "profiles.ini").write_text("[Profile0]\nIsRelative=1\nPath=abc.default-release\n", encoding="utf-8")
            return selected
        with patch.object(profile.sys, "platform", "linux"):
            # A new installation without ~/.thunderbird keeps its profiles under ~/.config.
            default = root(self.home / ".config" / "thunderbird")
            self.assertEqual(profile.find_profile(), default)
            custom = root(self.home / "xdg" / "thunderbird")
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / "xdg")}):
                self.assertEqual(profile.find_profile(), custom)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": "relative"}):  # Invalid per the specification.
                self.assertEqual(profile.find_profile(), default)
            # Thunderbird keeps using the legacy directory when it exists.
            legacy = root(self.home / ".thunderbird")
            self.assertEqual(profile.find_profile(), legacy)
        for platform in ("darwin", "win32"):
            with patch.object(profile.sys, "platform", platform):
                self.assertNotIn(self.home / ".config" / "thunderbird", profile._candidate_roots())

    def test_missing_profile_says_where_it_looked(self):
        with patch.object(profile.sys, "platform", "linux"), self.assertRaises(FileNotFoundError) as raised:
            profile.find_profile()
        for expected in (str(self.home / ".thunderbird"), str(self.home / ".config" / "thunderbird"), "Profile Folder"):
            self.assertIn(expected, str(raised.exception))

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
        with self.assertRaisesRegex(ValueError, "Set TB_PROFILE") as result:
            profile.find_profile()
        self.assertNotIn("not an ini file", str(result.exception))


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
