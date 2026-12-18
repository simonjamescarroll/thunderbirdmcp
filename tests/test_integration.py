"""Client installation tests use isolated homes and never inspect personal config."""

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import tomlkit

from thunderbird_mcp import setup


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.project = self.root / "project with spaces"
        package = self.project / "thunderbird_mcp"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "server.py").write_text("pass\n")
        (package / "runtime.py").write_text("def configure_session_environment(): pass\n")
        (package / "cli.py").write_text("import os,sys,json\nprint(json.dumps({'cwd':os.getcwd(),'args':sys.argv[1:]}))\n")

    def write(self, name, text):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def plan(self, clients=None):
        return setup.build_plan(home=self.home, project=self.project, python=Path(sys.executable), clients=clients or ["claude", "codex", "opencode", "agy"])

    def test_install_preserves_unrelated_config_private_backups_and_is_idempotent(self):
        claude = self.write(".claude.json", '{"userID":"private-user", "mcpServers":{"other":{"command":"keep-me"}, "thunderbird":{"command":"old", "env":{"CUSTOM":"preserve"}}}}\n')
        codex = self.write(".codex/config.toml", '# keep this comment\nmodel = "existing"\n\n[mcp_servers.other]\ncommand = "keep-me"\n')
        opencode = self.write(".config/opencode/opencode.json", '{"provider":{"example":{"options":{"apiKey":"private-key"}}}}\n')
        old = {p: p.read_bytes() for p in [claude, codex, opencode]}
        plan = self.plan()
        self.assertNotIn("private-key", json.dumps(plan["report"]))
        # The last note: what setup does not do, how large it is and where it goes.
        with patch.dict(os.environ, {"FASTEMBED_CACHE_PATH": str(self.home / "models")}):
            closing = self.plan()["report"]["notes"][-1]
        self.assertIn("`tbmail reindex --embeddings`", closing)
        self.assertIn(f"(about 250 MB) to {self.home / 'models'}", closing)
        self.assertFalse((self.home / ".local/bin/tbmail").exists())
        report = setup.apply_plan(plan)
        self.assertEqual(len(report["backups"]), 3)
        for backup in map(Path, report["backups"]):
            source = Path(str(backup).split(".thunderbird-backup-")[0])
            self.assertEqual(backup.read_bytes(), old[source])
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        data = json.loads(claude.read_text())
        self.assertEqual(data["userID"], "private-user")
        self.assertEqual(data["mcpServers"]["other"]["command"], "keep-me")
        self.assertEqual(data["mcpServers"]["thunderbird"]["env"], {"CUSTOM": "preserve"})
        self.assertIn("# keep this comment", codex.read_text())
        self.assertEqual(tomlkit.parse(codex.read_text())["model"], "existing")
        self.assertEqual(json.loads(opencode.read_text())["provider"]["example"]["options"]["apiKey"], "private-key")
        self.assertEqual(self.plan()["report"]["change_count"], 0)
        self.assertEqual(setup.apply_plan(self.plan())["backups"], [])

    def test_jsonc_comments_and_trailing_commas_survive(self):
        text = '''{
  // keep provider comment
  "provider": {"url": "https://example.test/*literal*/",},
  "mcp": {
    "other": {"command": ["other"],}, // keep MCP comment
    "thunderbird": {"command": ["old"], "enabled": false,},
  },
}
'''
        path = self.write(".config/opencode/opencode.jsonc", text)
        setup.apply_plan(self.plan(["opencode"]))
        after = path.read_text()
        self.assertIn('// keep provider comment', after)
        self.assertIn('"other": {"command": ["other"],}, // keep MCP comment', after)
        self.assertIn('"provider": {"url": "https://example.test/*literal*/",},', after)
        self.assertTrue(setup._json_load(after)["mcp"]["thunderbird"]["enabled"])
        self.assertEqual(self.plan(["opencode"])["report"]["change_count"], 0)

    def test_codex_existing_table_merged_without_destroying_other_tables(self):
        raw = '''# prefix
[mcp_servers.thunderbird]
command = "old" # command comment
env_vars = ["CUSTOM"]
disabled_tools = ["move_emails"]
[mcp_servers.thunderbird.env]
CUSTOM = "value"
[mcp_servers.other]
command = "keep"
'''
        updated, _ = setup._client_update("codex", raw, "/new/bin")
        parsed = tomlkit.parse(updated)
        self.assertEqual(parsed["mcp_servers"]["thunderbird"]["env_vars"], ["CUSTOM"])
        self.assertEqual(parsed["mcp_servers"]["thunderbird"]["disabled_tools"], ["move_emails"])
        self.assertEqual(parsed["mcp_servers"]["thunderbird"]["env"]["CUSTOM"], "value")
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "keep")
        self.assertIn("# command comment", updated)

    def test_stale_config_refuses_before_any_changes(self):
        path = self.write(".claude.json", '{}\n')
        plan = self.plan(["claude"])
        path.write_text('{"changed":true}\n')
        with self.assertRaisesRegex(RuntimeError, "changed since planning"):
            setup.apply_plan(plan)
        self.assertFalse((self.home / ".local/bin/tbmail").exists())
        self.assertEqual(json.loads(path.read_text()), {"changed": True})

    def test_malformed_config_is_never_replaced(self):
        path = self.write(".claude.json", '{invalid')
        with self.assertRaises(ValueError):
            self.plan(["claude"])
        self.assertEqual(path.read_text(), '{invalid')

    def test_symlink_is_not_replaced(self):
        target = self.write("other.json", '{}')
        (self.home / ".claude.json").symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.plan(["claude"])

    def test_launcher_keeps_callers_directory_and_literal_arguments(self):
        setup.apply_plan(self.plan(["claude"]))
        working = self.root / "another project"
        working.mkdir()
        run = subprocess.run([str(self.home / ".local/bin/tbmail"), "--body-file", "text with spaces.txt", "$(literal)`argument`"], cwd=working, capture_output=True, text=True, check=True)
        data = json.loads(run.stdout)
        self.assertEqual(data["cwd"], str(working.resolve()))
        self.assertEqual(data["args"], ["--body-file", "text with spaces.txt", "$(literal)`argument`"])

    def test_project_overrides_are_reported_without_changes(self):
        raw = json.dumps({"projects": {"/example": {"mcpServers": {"thunderbird": {"command": "keep"}}, "disabledMcpServers": ["thunderbird"]}}})
        updated, notes = setup._client_update("claude", raw, "/new/bin")
        self.assertEqual(json.loads(updated)["projects"], json.loads(raw)["projects"])
        self.assertEqual(len(notes), 2)

    def test_auto_detection_only_selects_installed_clients(self):
        with patch("thunderbird_mcp.setup.shutil.which", side_effect=lambda c: "/bin/" + c if c in ["claude", "agy"] else None):
            plan = setup.build_plan(home=self.home, project=self.project, python=Path(sys.executable))
        self.assertEqual([x["name"] for x in plan["report"]["clients"]], ["claude", "agy"])

    def test_claude_desktop_is_detected_by_its_settings_directory(self):
        desktop = setup._claude_desktop_dir(self.home, use_env=False)
        desktop.mkdir(parents=True)
        with patch("thunderbird_mcp.setup.shutil.which", return_value=None):
            plan = setup.build_plan(home=self.home, project=self.project, python=Path(sys.executable))
        self.assertEqual([x["name"] for x in plan["report"]["clients"]], ["claude-desktop"])
        setup.apply_plan(plan)
        entry = json.loads((desktop / "claude_desktop_config.json").read_text())["mcpServers"]["thunderbird"]
        self.assertTrue(entry["command"].endswith("thunderbird-mcp"))
        self.assertNotIn("type", entry)
        self.assertTrue(any("Claude Desktop" in note for note in plan["report"]["notes"]))

    def test_initial_index_is_skipped_with_guidance_when_no_profile_exists(self):
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root / "missing"),
                                     "TB_MAIL_INDEX_DB": str(self.root / "index.sqlite")}):
            result = setup.build_initial_index(Path(sys.executable), Path(__file__).resolve().parents[1])
        self.assertEqual(result["status"], "skipped")
        self.assertIn("tbmail reindex", result["next"])
        self.assertFalse((self.root / "index.sqlite").exists())

    def test_initial_index_reports_folders_kept_for_a_missing_mail_directory(self):
        profile = self.root / "profile"
        for store, name in (("ImapMail/imap.example.test", "INBOX"), ("Mail/Local Folders", "Notes")):
            (profile / store).mkdir(parents=True)
            (profile / store / name).write_bytes(b"From - Mon Nov 02 10:00:00 2026\nSubject: kept\nMessage-ID: <"
                                                 + name.encode() + b"@example.test>\n\nBody\n\n")
            (profile / store / (name + ".msf")).touch()
        project = Path(__file__).resolve().parents[1]
        with patch.dict(os.environ, {"TB_PROFILE": str(profile), "TB_MAIL_INDEX_DB": str(self.root / "index.sqlite")}):
            self.assertEqual(setup.build_initial_index(Path(sys.executable), project)["messages_added"], 2)
            (profile / "ImapMail").rename(profile / "ImapMail.away")  # unmounted when setup runs again
            result = setup.build_initial_index(Path(sys.executable), project)
            self.assertEqual((result["status"], result["folders_kept"], result["messages_kept"]), ("built", 1, 1))
            self.assertIn("set TB_PROFILE", result["notice"])
            errors = io.StringIO()
            with patch.object(setup, "build_initial_index", return_value=result), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(errors):
                setup.main(["--home", str(self.home), "--project", str(self.project), "--python", sys.executable,
                            "--clients", "none", "--apply"])
            self.assertIn("Note: 1 indexed folder(s) with 1 message(s) were not found", errors.getvalue())

    def snap_profile(self):
        root = self.home / "snap/thunderbird/common/.thunderbird"
        (root / "abcd1234.default/ImapMail").mkdir(parents=True)
        (root / "profiles.ini").write_text("[Profile0]\nName=default\nIsRelative=1\nPath=abcd1234.default\n")
        return root / "abcd1234.default"

    def run_setup(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            status = setup.main(["--home", str(self.home), "--project", str(self.project),
                                 "--python", sys.executable, "--clients", "claude", *arguments])
        return status, json.loads(output.getvalue()), errors.getvalue()

    def test_setup_reports_the_profile_it_found_and_records_none_in_client_configuration(self):
        folder = self.snap_profile()
        status, report, errors = self.run_setup("--apply", "--no-index")
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(report["profile"], {"path": str(folder), "source": str(folder.parent / "profiles.ini")})
        self.assertNotIn(str(folder.parent), (self.home / ".claude.json").read_text())

    def test_setup_says_plainly_when_no_profile_is_found(self):
        # An alternate home is searched on its own: TB_PROFILE of the calling shell is not read.
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root)}):
            for arguments in ((), ("--apply", "--no-index")):
                with self.subTest(arguments=arguments):
                    status, report, errors = self.run_setup(*arguments)
                    self.assertEqual(status, 0)
                    for text in (report["profile"]["error"], errors):
                        self.assertIn("No Thunderbird profile was found", text)
                        self.assertIn(str(self.home / "snap/thunderbird/common/.thunderbird"), text)
                        self.assertIn("Set TB_PROFILE", text)
                    self.assertTrue(errors.startswith("Warning: "))
        entry = json.loads((self.home / ".claude.json").read_text())["mcpServers"]["thunderbird"]
        self.assertEqual(sorted(entry), ["args", "command", "type"])

    def test_setup_notes_a_second_profile_and_a_shell_only_override(self):
        folder = self.snap_profile()
        (folder / "prefs.js").write_text("")  # Used since; the other copy has never been.
        stale = self.home / ".thunderbird/old00000.default"
        (stale / "Mail").mkdir(parents=True)
        (stale.parent / "profiles.ini").write_text("[Profile0]\nName=default\nIsRelative=1\nPath=old00000.default\n")
        status, report, errors = self.run_setup()
        self.assertEqual((status, report["profile"]["path"]), (0, str(folder)))
        for text in (report["profile"]["note"], errors):
            self.assertIn(str(stale), text)
            self.assertIn("TB_PROFILE", text)
        environment = {"PATH": os.environ.get("PATH", ""), "TB_PROFILE": str(stale)}
        with patch.dict(os.environ, environment, clear=True), patch.object(Path, "home", return_value=self.home):
            report = setup.build_plan(project=self.project, python=Path(sys.executable), clients=["claude"])["report"]
        self.assertEqual(report["profile"], {"path": str(stale), "source": "TB_PROFILE"})
        self.assertTrue(any("TB_PROFILE is set in this shell" in note for note in report["notes"]))

    def test_installed_package_uses_running_interpreter_without_checkout_venv(self):
        with patch.object(setup, "__file__", str(self.project / "thunderbird_mcp/setup.py")):
            plan = setup.build_plan(home=self.home, clients=["claude"])
        self.assertEqual(plan["report"]["change_count"], 7)
        launcher = next(change for change in plan["changes"] if change["path"].endswith("/tbmail"))
        self.assertIn(str(Path(sys.executable).absolute()).encode(), launcher["after"])
        self.assertNotIn(str(self.project / ".venv/bin/python").encode(), launcher["after"])

    def test_explicit_home_ignores_external_client_directory_overrides(self):
        outside = self.root / "unselected config"
        with patch.dict(os.environ, {"CODEX_HOME": str(outside), "CLAUDE_CONFIG_DIR": str(outside), "XDG_CONFIG_HOME": str(outside)}):
            plan = self.plan(["claude", "codex", "opencode"])
            setup.apply_plan(plan)
        self.assertFalse(outside.exists())
        self.assertTrue(all(Path(change["path"]).is_relative_to(self.home) for change in plan["changes"]))

    def test_uv_tool_entrypoint_symlinks_are_preserved(self):
        environment = self.root / "tool environment/bin"
        environment.mkdir(parents=True)
        python = environment / "python"
        python.symlink_to(sys.executable)
        commands = {"thunderbird-mcp": "server", "tbmail": "cli", "thunderbird-mail": "cli", "thunderbird-mcp-setup": "setup",
                    "thunderbird-mcp-service": "service", "thunderbird-mcp-http": "remote"}
        for name, module in commands.items():
            target = environment / name
            target.write_text(f"#!/usr/bin/env python3\nfrom thunderbird_mcp.{module} import main\n", encoding="utf-8")
            target.chmod(0o755)
            link = self.home / ".local/bin" / name
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
        plan = setup.build_plan(home=self.home, project=self.project, python=python, clients=["claude"])
        self.assertEqual(plan["report"]["change_count"], 1)
        setup.apply_plan(plan)
        self.assertTrue(all((self.home / ".local/bin" / name).is_symlink() for name in commands))
        self.assertEqual(sum(bool(item.get("preserved_entrypoint")) for item in plan["report"]["files"]), 6)

    def test_unrelated_command_symlinks_remain_rejected(self):
        target = self.write("unrelated-command", "#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
        link = self.home / ".local/bin/tbmail"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.plan(["claude"])
        self.assertEqual(link.resolve(), target.resolve())


if __name__ == "__main__":
    unittest.main()
