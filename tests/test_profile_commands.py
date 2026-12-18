"""What the commands say about the profile, over synthetic homes only."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from thunderbird_mcp import cli, freshness, index, outgoing, policy, server
from test_accounts import account_prefs
from test_profile import SNAP, mbox, write_prefs


class ProfileCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # Resolved, as the index records a profile: macOS temp directories are symlinked.
        self.home = Path(self.temporary.name).resolve() / "home"
        self.home.mkdir()
        self.index = Path(self.temporary.name) / "index.sqlite"
        environment = {"TB_MAIL_INDEX_DB": str(self.index), "TB_OUTBOX_DB": str(self.index.with_name("outbox.sqlite"))}
        for context in (patch.dict(os.environ, environment, clear=True),
                        patch.object(Path, "home", return_value=self.home),
                        # A search remembers the profile it found for the life of the process.
                        patch.dict(freshness._profiles, clear=True),
                        # Status must not ask the desktop keyring for a password.
                        patch.object(outgoing, "health_check", return_value={"ready": True})):
            context.start()
            self.addCleanup(context.stop)

    def snap_profile(self, *, mail: bool = True) -> Path:
        root = self.home / SNAP
        folder = root / "abcd1234.default"
        folder.mkdir(parents=True)
        (root / "profiles.ini").write_text("[Profile0]\nName=default\nIsRelative=1\nPath=abcd1234.default\nDefault=1\n",
                                           encoding="utf-8")
        if mail:
            write_prefs(folder, account_prefs())
            mbox(folder / "ImapMail/imap.example.test-1/INBOX", "Snapmail arrival")
        return folder

    def run_cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = cli.main(list(arguments))
        return status, output.getvalue()

    def assert_explains_missing_profile(self, text: str) -> None:
        self.assertIn("No Thunderbird profile was found", text)
        self.assertIn(str(self.home / SNAP), text)
        self.assertIn(str(self.home / ".thunderbird"), text)
        self.assertIn("Set TB_PROFILE", text)

    def test_without_a_profile_every_command_says_so_and_fails(self):
        for command in ("accounts", "reindex"):
            with self.subTest(command=command):
                status, text = self.run_cli(command)
                self.assertEqual(status, 1)
                self.assertTrue(text.startswith("Error: "))
                self.assert_explains_missing_profile(text)
        self.assertFalse(self.index.exists())
        status, text = self.run_cli("status")
        self.assertEqual(status, 1)
        self.assert_explains_missing_profile(json.loads(text)["profile"]["error"])
        # The MCP server's tools say the same.
        self.assert_explains_missing_profile(server.list_accounts()["error"])
        with self.assertRaises(FileNotFoundError) as failure:
            server.reindex()
        self.assert_explains_missing_profile(str(failure.exception))
        self.assertIn("Index not built yet", server.search_email("anything", semantic=False)["error"])
        # thunderbird-mcp-index ends with the message, not a traceback.
        with patch.object(sys, "argv", ["thunderbird-mcp-index"]), self.assertRaises(SystemExit) as stop:
            index.cli()
        self.assert_explains_missing_profile(stop.exception.code)

    def test_accounts_from_the_environment_need_no_profile(self):
        with patch.dict(os.environ, {"TB_IMAP_HOST": "imap.example.test", "TB_IMAP_USER": "user"}):
            status, text = self.run_cli("accounts")
        result = json.loads(text)
        self.assertEqual(status, 0)
        self.assertEqual(result["accounts"][0]["imap_host"], "imap.example.test")
        self.assert_explains_missing_profile(result["warning"])

    def test_snap_profile_is_found_indexed_and_shown(self):
        folder = self.snap_profile()
        status, text = self.run_cli("reindex", "--json")
        self.assertEqual(status, 0)
        result = json.loads(text)
        self.assertEqual((result["messages_added"], result["profile"]), (1, str(folder)))
        status, text = self.run_cli("accounts")
        self.assertEqual((status, json.loads(text)["profile"]), (0, str(folder)))
        shown = json.loads(self.run_cli("status")[1])["profile"]
        self.assertEqual(shown, {"path": str(folder), "source": str(self.home / SNAP / "profiles.ini"), "local_folders": 1})

    def test_status_reports_a_second_location_and_the_override(self):
        folder = self.snap_profile()
        stale = self.classic_profile()
        result = json.loads(self.run_cli("status")[1])
        self.assertEqual((result["profile"]["path"], result["profile"]["also_found"]), (str(folder), [str(stale)]))
        self.assertTrue(any(str(stale) in warning and "TB_PROFILE" in warning for warning in result["warnings"]))
        empty = self.home / "empty0000.default"
        (empty / "Mail").mkdir(parents=True)  # a directory Thunderbird made and never filled
        with patch.dict(os.environ, {"TB_PROFILE": str(empty)}):
            result = json.loads(self.run_cli("status")[1])
        self.assertEqual(result["profile"], {"path": str(empty), "source": "TB_PROFILE", "local_folders": 0})
        self.assertTrue(any("no downloaded mail folders" in warning for warning in result["warnings"]))

    def test_profile_without_mail_is_not_reported_as_an_indexed_mailbox(self):
        folder = self.snap_profile(mail=False)
        for attempt in ("no index yet", "an empty index left by an earlier version"):
            with self.subTest(attempt=attempt):
                status, text = self.run_cli("reindex")
                self.assertEqual(status, 1)
                self.assertIn(f"No mail folders were found in the Thunderbird profile {folder}", text)
                self.assertIn("TB_PROFILE", text)
            if not self.index.exists():
                index.connect().close()
        status, text = self.run_cli("accounts")
        self.assertEqual(status, 1)
        self.assertIn(f"No mail accounts are configured in the Thunderbird profile {folder}", text)
        found = server.search_email("anything", semantic=False)
        self.assertEqual(found["count"], 0)
        self.assertIn("no downloaded mail folders", found["freshness"]["error"])
        self.assertNotIn(str(self.home), found["freshness"]["error"])

    def test_mail_deleted_since_the_last_run_still_leaves_the_index(self):
        folder = self.snap_profile()
        self.assertEqual(self.run_cli("reindex")[0], 0)
        (folder / "ImapMail/imap.example.test-1/INBOX").unlink()
        status, text = self.run_cli("reindex", "--json")
        self.assertEqual((status, json.loads(text)["messages_removed"]), (0, 1))

    def classic_profile(self, name: str = "old00000.default") -> Path:
        """A second profile with mail of its own, in ~/.thunderbird; never used since."""
        folder = self.home / ".thunderbird" / name
        mbox(folder / "Mail/Local Folders/Kept", "Kept in the first profile")
        (folder.parent / "profiles.ini").write_text(f"[Profile0]\nName=default\nIsRelative=1\nPath={name}\n",
                                                    encoding="utf-8")
        return folder

    def test_profile_that_is_not_thunderbirds_default_is_said_so(self):
        folder = self.snap_profile()
        other = folder.parent / "wxyz5678.default"
        other.mkdir()
        (folder.parent / "profiles.ini").write_text(
            "[Profile0]\nName=a\nIsRelative=1\nPath=abcd1234.default\n"
            "[Profile1]\nName=b\nIsRelative=1\nPath=wxyz5678.default\nDefault=1\n", encoding="utf-8")
        status = json.loads(self.run_cli("status")[1])
        self.assertEqual((status["profile"]["path"], status["profile"]["thunderbird_default"]), (str(folder), str(other)))
        for note in (next(warning for warning in status["warnings"] if "default profile" in warning),
                     json.loads(self.run_cli("accounts")[1])["profile_note"],
                     json.loads(self.run_cli("reindex", "--json")[1])["profile_note"]):
            self.assertIn(f"Thunderbird's default profile is {other}", note)
            self.assertIn("TB_PROFILE", note)

    def test_refresh_refuses_to_replace_the_index_of_another_profile(self):
        first = self.classic_profile()
        self.assertEqual(self.run_cli("reindex")[0], 0)
        self.assertEqual(server.search_email("kept", semantic=False)["count"], 1)
        # Discovery now resolves to the Snap profile: it has been used since.
        second = self.snap_profile()
        status, text = self.run_cli("reindex")
        self.assertEqual(status, 1)
        for expected in (f"built from the Thunderbird profile {first}", f"now {second}",
                         f"TB_PROFILE={first}", "tbmail reindex --full"):
            self.assertIn(expected, text)
        shown = json.loads(self.run_cli("status")[1])
        self.assertEqual(shown["index"]["built_from"], str(first))
        self.assertTrue(any(f"TB_PROFILE={first}" in warning for warning in shown["warnings"]))
        # A search does not mix the new profile in either, and says why.
        freshness._profiles.clear()
        found = server.search_email("kept", semantic=False)
        self.assertEqual(found["count"], 1)
        self.assertTrue(found["freshness"]["error"].startswith("This index was built from the Thunderbird profile"))
        # One message: the other profile's folders are not listed as changed folders of this index.
        self.assertEqual(set(found["freshness"]), {"error"})
        args = cli.parser().parse_args(["search", "kept", "--keyword"])
        self.assertIn("\nIndex freshness unknown: This index was built from", cli.render(cli.dispatch(args), args))
        self.assertEqual(server.search_email("snapmail", semantic=False)["count"], 0)
        with patch.object(sys, "argv", ["thunderbird-mcp-index"]), self.assertRaises(SystemExit) as stop:
            index.cli()
        self.assertIn(f"TB_PROFILE={first}", stop.exception.code)
        remote = policy.Policy(policy.current().profile, policy.current().tools, None, None, "remote-user")
        with patch.object(policy, "current", return_value=remote), self.assertRaises(RuntimeError) as refused:
            server.reindex()
        self.assertNotIn(str(self.home), str(refused.exception))
        # Either way out works: keep the first profile, or rebuild from the second.
        with patch.dict(os.environ, {"TB_PROFILE": str(first)}):
            status, text = self.run_cli("reindex", "--json")
        self.assertEqual((status, json.loads(text)["folders_unchanged"]), (0, 1))
        status, text = self.run_cli("reindex", "--full", "--json")
        result = json.loads(text)
        self.assertEqual((status, result["messages_added"], result["messages_removed"]), (0, 1, 1))
        self.assertEqual(server.search_email("kept", semantic=False)["count"], 0)
        self.assertEqual(server.search_email("snapmail", semantic=False)["count"], 1)
        self.assertEqual(self.run_cli("reindex")[0], 0)
        self.assertNotIn("built_from", json.loads(self.run_cli("status")[1])["index"])

    def test_linked_profile_is_refreshed_as_before_and_a_moved_one_needs_a_full_rebuild(self):
        first = self.classic_profile()
        self.assertEqual(self.run_cli("reindex")[0], 0)
        # Emptied folders are not found on disk; the index is still this profile's.
        (first / "Mail/Local Folders/Kept").write_bytes(b"")
        mbox(first / "Mail/Local Folders/New", "Arrived later")
        status, text = self.run_cli("reindex", "--json")
        self.assertEqual((status, json.loads(text)["messages_added"]), (0, 1))
        renamed = first.with_name("renamed.default")
        first.rename(renamed)
        (renamed.parent / "profiles.ini").write_text("[Profile0]\nName=default\nIsRelative=1\nPath=renamed.default\n",
                                                     encoding="utf-8")
        # A renamed profile is another directory: nothing says it is the same mail.
        status, text = self.run_cli("reindex")
        self.assertEqual(status, 1)
        self.assertIn("is not on disk now", text)
        self.assertIn("tbmail reindex --full", text)
        status, text = self.run_cli("reindex", "--full", "--json")
        self.assertEqual((status, json.loads(text)["profile"]), (0, str(renamed)))
        if sys.platform != "win32":  # Symbolic links need a privilege on Windows.
            link = self.home / "linked"
            link.symlink_to(renamed, target_is_directory=True)
            # Every folder was replaced, so no recorded path is found by name alone.
            (renamed / "Mail/Local Folders/New").unlink()
            mbox(renamed / "Mail/Local Folders/Newer", "Arrived last")
            with patch.dict(os.environ, {"TB_PROFILE": str(link)}):
                status, text = self.run_cli("reindex", "--json")
            self.assertEqual((status, json.loads(text)["messages_added"]), (0, 1))

    def test_remote_principals_receive_no_path_from_a_failed_build_either(self):
        # What a background build left behind: both of its messages name directories of the server.
        remote = policy.Policy(policy.current().profile, policy.current().tools, None, None, "remote-user")
        for error in (f"No Thunderbird profile was found. Looked for profiles.ini in: {self.home}/.thunderbird.",
                      f"This index was built from the Thunderbird profile {self.home}/a, but the profile in use is now "
                      f"{self.home}/b."):
            with self.subTest(error=error[:30]):
                build = {"started": 1.0, "finished": 2.0, "folders_started": 0, "outcome": {"error": error}}
                with patch.dict(server._build, build, clear=True):
                    # The operator at the terminal still reads it in full.
                    self.assertIn(str(self.home), server.search_email("anything", semantic=False)["error"])
                    with patch.object(policy, "current", return_value=remote):
                        unbuilt = server.search_email("anything", semantic=False)
                        self.assertIn("Building the search index failed", unbuilt["error"])
                        with patch.object(server, "_background_builds", True), \
                                patch.object(server, "_start_background_build", return_value={"status": "started"}):
                            started = server.reindex()
                        self.snap_profile()
                        with patch.object(server, "_background_builds", False):
                            done = server.reindex()
                        self.assertIn("previous_error", started)
                        self.assertIn("error", done["last_background_build"])
                        self.assertNotIn(str(self.home), json.dumps([unbuilt, started, done]))
                    __import__("shutil").rmtree(self.home / SNAP)
                    self.index.unlink()
        # A refresh that fails on the server's own files says so without the file's name.
        self.snap_profile()
        with patch.object(policy, "current", return_value=remote), \
                patch.object(index, "reindex", side_effect=PermissionError(13, "Permission denied", str(self.home / "x"))), \
                self.assertRaises(RuntimeError) as refused:
            server.reindex()
        self.assertNotIn(str(self.home), str(refused.exception))

    def test_unexpected_refresh_errors_reach_a_remote_principal_without_their_text(self):
        self.snap_profile()
        remote = policy.Policy(policy.current().profile, policy.current().tools, None, None, "remote-user")
        where = str(self.home / "snap")
        for error in (RuntimeError(f"Symlink loop from '{where}/Mail'"), KeyError(where), MemoryError(where)):
            with self.subTest(error=type(error).__name__), patch.object(index, "reindex", side_effect=error):
                with patch.object(policy, "current", return_value=remote), self.assertLogs("thunderbird_mcp.server") as log, \
                        self.assertRaises(RuntimeError) as refused:
                    server.reindex()
                self.assertNotIn(where, str(refused.exception))
                self.assertIn(type(error).__name__, "".join(log.output))  # the detail stays in the server's log
                with self.assertRaises(type(error)):  # and with the operator at the terminal
                    server.reindex()
        # What the caller may know is still said: its own mistake, and what its policy refuses.
        with patch.object(policy, "current", return_value=remote):
            with self.assertRaisesRegex(ValueError, "Unknown folder: Nowhere"):
                server.reindex(folder="Nowhere")
            with patch.object(index, "reindex", side_effect=policy.PolicyError("reindex is not permitted")), \
                    self.assertRaisesRegex(policy.PolicyError, "not permitted"):
                server.reindex()

    def test_remote_principals_receive_no_profile_path(self):
        folder = self.snap_profile()
        remote = policy.Policy(policy.current().profile, policy.current().tools, None, None, "remote-user")
        with patch.object(policy, "current", return_value=remote):
            self.assertNotIn("profile", server.list_accounts())
            self.assertNotIn(str(folder), json.dumps(server.reindex()))
        self.assertEqual(server.list_accounts()["profile"], str(folder))


if __name__ == "__main__":
    unittest.main()
