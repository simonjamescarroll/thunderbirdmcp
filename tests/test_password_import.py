"""Password import from synthetic profiles whose key4.db is made by NSS here; no real profile or keyring."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import hashlib
import io
import json
import logging
import os
import signal
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import keyring

from thunderbird_mcp import bridge, caldav, cli, outgoing, password_import, policy, server
from test_accounts import account_prefs

MARKER = "Synthetic-Secret"
IMAP_WORK, SMTP_WORK, DAV_WORK = (f"{MARKER}-imap-1 ", f"{MARKER}-smtp-1", f"{MARKER}-dav-1")
OAUTH_TOKEN = f"{MARKER}-oauth-refresh"
DECOY = f"{MARKER}-decoy"

load_nss = password_import.load_nss  # Unpatched: synthetic profiles are made outside the spy.
try:
    load_nss()
    NSS = None
except RuntimeError as error:
    NSS = str(error)


def login(origin: str, username: str, secret: str, realm: str | None = None, **fields) -> tuple:
    return origin, origin if realm is None else realm, username, secret, fields


LOGINS = [
    login("imap://imap.example.test", "work", IMAP_WORK),
    login("smtp://smtp.example.test", "work", SMTP_WORK),
    login("https://dav.example.test", "work", DAV_WORK, realm="SabreDAV"),
    login("oauth://accounts.google.com", "work", OAUTH_TOKEN, realm="https://mail.google.com/"),
    # Strict matching: none of these may be taken for account2 ("personal").
    login("imap://imap.example.test", "Personal", DECOY),  # username differs in case only
    login("imap://other.example.test", "personal", DECOY),  # another host
    login("mailbox://smtp.example.test", "personal", DECOY),  # another scheme (POP3)
    login("smtp://smtp.example.test:465", "personal", DECOY),  # origin with a port
    # Same users on the other calendar's port: an origin without its port would take these.
    login("https://dav.example.test:8443", "work", DECOY, realm="SabreDAV"),
    login("https://dav.example.test", "personal", DECOY, realm="SabreDAV"),
]


def make_profile(directory: Path, logins=LOGINS, primary: bytes = b"") -> None:
    """A profile with a fresh NSS key database and logins.json encrypted with it."""
    lib = load_nss()
    item = ctypes.POINTER(password_import._SECItem)
    lib.PK11_InitPin.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.PK11SDR_Encrypt.argtypes = [item, item, item, ctypes.c_void_p]
    context = lib.NSS_InitContext(f"sql:{directory}".encode(), b"", b"", b"", None,
                                  password_import._NSS_INIT_NOMODDB | password_import._NSS_INIT_NOROOTINIT)
    assert context
    slot = lib.PK11_GetInternalKeySlot()

    def encrypt(text: str) -> str:
        data = text.encode()
        source = password_import._SECItem(0, ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p), len(data))
        key, result = password_import._SECItem(0, None, 0), password_import._SECItem()
        assert lib.PK11SDR_Encrypt(ctypes.byref(key), ctypes.byref(source), ctypes.byref(result), None) == 0
        blob = ctypes.string_at(result.data, result.len)
        lib.SECITEM_ZfreeItem(ctypes.byref(result), 0)
        return base64.b64encode(blob).decode()

    try:
        assert lib.PK11_InitPin(slot, None, primary) == 0
        assert lib.PK11_CheckUserPassword(slot, primary) == 0
        entries = [{"id": number, "hostname": origin, "httpRealm": realm, "formSubmitURL": None,
                    "usernameField": "", "passwordField": "", "encryptedUsername": encrypt(username),
                    "encryptedPassword": encrypt(secret), "guid": f"{{{number}}}", "encType": 1, **fields}
                   for number, (origin, realm, username, secret, fields) in enumerate(logins, 1)]
    finally:
        lib.PK11_FreeSlot(slot)
        lib.NSS_ShutdownContext(context)
    (directory / "logins.json").write_text(json.dumps({"nextId": len(entries) + 1, "logins": entries, "version": 3}))


def prefs() -> dict:
    values = account_prefs()
    for cal_id, uri, username in (("cal-dav", "https://dav.example.test/dav/work/", "work"),
                                  ("cal-port", "https://dav.example.test:8443/dav/", "personal")):
        values.update({f"calendar.registry.{cal_id}.{key}": value for key, value in
                       {"type": "caldav", "name": cal_id, "uri": uri, "username": username}.items()})
    values["calendar.registry.cal-ro.type"] = "caldav"
    values["calendar.registry.cal-ro.readOnly"] = True
    return values


def fingerprint(directory: Path) -> dict:
    return {path.name: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in directory.iterdir()}


class PlatformTests(unittest.TestCase):
    def test_other_platforms_and_missing_library_are_explained(self):
        with patch.object(sys, "platform", "darwin"), self.assertRaisesRegex(RuntimeError, "not supported on this platform yet"):
            password_import.load_nss()
        with patch.object(sys, "platform", "linux"), patch.object(password_import.ctypes.util, "find_library", return_value=None), \
                patch.object(password_import.ctypes, "CDLL", side_effect=OSError("missing")), \
                self.assertRaisesRegex(RuntimeError, "libnss3.*Debian/Ubuntu: libnss3"):
            password_import.load_nss()

    def test_library_without_a_needed_function_is_explained(self):
        with patch.object(sys, "platform", "linux"), \
                patch.object(password_import.ctypes, "CDLL", return_value=types.SimpleNamespace()), \
                self.assertRaisesRegex(RuntimeError, "lacks NSS_IsInitialized"):
            password_import.load_nss()

    def test_not_an_mcp_tool_nor_reachable_through_call(self):
        def suspicious(names):
            return sorted(name for name in names if "password" in name or "import" in name)
        # Unfiltered registry and no TB_MCP_* selection, so a hidden registration is still seen.
        with patch.dict(os.environ, {key: value for key, value in os.environ.items()
                                     if not key.startswith("TB_MCP_")}, clear=True):
            self.assertEqual(suspicious(tool.name for tool in server.mcp._tool_manager.list_tools()), [])
            self.assertEqual(suspicious(tool.name for tool in asyncio.run(server.mcp.list_tools())), [])
        self.assertEqual(suspicious(policy.TOOL_CAPABILITIES), [])
        self.assertEqual(suspicious(name for toolset in policy.TOOLSETS.values() for name in toolset), [])
        self.assertEqual(suspicious(policy.PROFILE_WIDE_TOOLS), [])
        for name in ("password_import", "password-import", "import_passwords"):
            output = io.StringIO()
            with self.subTest(name=name), contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(["call", name]), 1)
            self.assertIn("Unknown MCP tool", output.getvalue())

    def test_argument_combinations(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.parser().parse_args(["password-import"])
        for argv in (["--calendar", "cal-dav", "--account", "account1"], ["--calendar", "cal-dav", "--protocol", "imap"],
                     ["--account", "account1", "--protocol", "caldav"]):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                cli.dispatch(cli.parser().parse_args(["password-import", "--from-thunderbird", *argv]))


@unittest.skipIf(NSS, NSS)
class ImportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        environment = patch.dict(os.environ, {"TB_PROFILE": str(self.profile), "XDG_RUNTIME_DIR": str(self.runtime),
                                              "TMPDIR": str(self.root / "shared"),
                                              "TB_OUTBOX_DB": str(self.root / "outbox.sqlite")}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.prefs = prefs()
        started = patch.object(outgoing, "_prefs", side_effect=lambda: self.prefs)
        started.start()
        self.addCleanup(started.stop)
        self.secrets, self.writes = {}, []

        def store(service, name, value):
            self.writes.append((service, name))
            self.secrets[(service, name)] = value
        for name, fake in (("get_password", lambda service, name: self.secrets.get((service, name))),
                           ("set_password", store),
                           ("delete_password", lambda *args: self.fail("nothing is deleted"))):
            started = patch.object(keyring, name, side_effect=fake)
            started.start()
            self.addCleanup(started.stop)
        self.copies, self.configdirs = [], []
        real_mkdtemp, real_load = tempfile.mkdtemp, load_nss

        def mkdtemp(*args, **kwargs):
            self.copies.append(Path(real_mkdtemp(*args, **kwargs)))
            return str(self.copies[-1])

        def load():
            lib = real_load()
            init = lib.NSS_InitContext

            def spy(configdir, *rest):
                copy = Path(configdir.decode().removeprefix("sql:"))
                self.configdirs.append(copy)
                # NSS sees only the private copy, with private permissions.
                self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o700)
                self.assertEqual({path.name: stat.S_IMODE(path.stat().st_mode) for path in copy.iterdir()},
                                 {"logins.json": 0o600, "key4.db": 0o600, "cert9.db": 0o600})
                return init(configdir, *rest)
            lib.NSS_InitContext = spy
            for name in ("NSS_Init", "NSS_InitReadOnly", "NSS_Initialize", "NSS_NoDB_Init"):
                setattr(lib, name, lambda *args, name=name: self.fail(f"{name} would open a database outside the copy"))
            return lib
        for target, replacement in ((password_import.tempfile, ("mkdtemp", mkdtemp)),
                                    (password_import, ("load_nss", load))):
            started = patch.object(target, replacement[0], side_effect=replacement[1])
            started.start()
            self.addCleanup(started.stop)

    @contextlib.contextmanager
    def no_secret_anywhere(self):
        """Python streams, logging at every level and the process's own fds 1 and 2."""
        output, records = io.StringIO(), []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: records.append(record.getMessage() + (record.exc_text or ""))
        root, level = logging.getLogger(), logging.getLogger().level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        sys.stdout.flush(), sys.stderr.flush()
        saved = [os.dup(1), os.dup(2)]
        with tempfile.TemporaryFile() as raw:
            os.dup2(raw.fileno(), 1), os.dup2(raw.fileno(), 2)
            try:
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    yield output
            finally:
                os.dup2(saved[0], 1), os.dup2(saved[1], 2)
                for descriptor in saved:
                    os.close(descriptor)
                root.removeHandler(handler)
                root.setLevel(level)
                raw.seek(0)
                low_level = raw.read().decode(errors="replace")
        for text in (output.getvalue(), low_level, *records):
            self.assertNotIn(MARKER, text)

    def run_json(self, *argv: str) -> tuple[int, dict]:
        with self.no_secret_anywhere() as output:
            code = cli.main(["--json", "password-import", "--from-thunderbird", *argv])
        return code, json.loads(output.getvalue())

    def stored(self, protocol: str, account: str = "account1") -> str | None:
        config = outgoing.account_config(account)
        return self.secrets.get((config[f"{protocol}_keyring_service"], outgoing.credential_key(config, protocol)))

    def assertCleanedUp(self, nss_opened: bool = True):
        self.assertTrue(self.copies)
        self.assertEqual({path.parent for path in self.copies}, {self.runtime})
        self.assertFalse([path for path in self.copies if path.exists()])
        # NSS was given exactly the private copies and nothing else.
        self.assertEqual([path.resolve() for path in self.configdirs],
                         [path.resolve() for path in self.copies] if nss_opened else [])
        self.configdirs.clear()
        self.copies.clear()

    def reset_profile(self, logins=LOGINS, **options):
        for path in self.profile.iterdir():
            path.unlink()
        make_profile(self.profile, logins, **options)

    def by_target(self, result: dict) -> dict:
        return {(entry.get("calendar_id") or entry["account_id"], entry["protocol"]): entry for entry in result["entries"]}

    def test_imports_mail_and_caldav_under_password_set_keys_with_strict_matching(self):
        make_profile(self.profile)
        before = fingerprint(self.profile)
        code, result = self.run_json()
        self.assertEqual(code, 0)
        entries = self.by_target(result)
        self.assertEqual({key: entry["status"] for key, entry in entries.items()}, {
            ("account1", "imap"): "imported", ("account1", "smtp"): "imported", ("cal-dav", "caldav"): "imported",
            ("account2", "imap"): "not_found", ("account2", "smtp"): "not_found",
            ("cal-port", "caldav"): "not_found", ("cal-ro", "caldav"): "skipped"})
        self.assertEqual(result["oauth_logins_skipped"], 1)
        self.assertIn("OAuth", result["note"])
        # Downstream lookups find exactly what password-set would have stored.
        self.assertEqual(outgoing.password(outgoing.account_config("account1"), "imap"), IMAP_WORK)
        self.assertEqual(outgoing.password(outgoing.account_config("account1"), "smtp"), SMTP_WORK)
        prefs = outgoing._prefs()
        self.assertEqual(caldav._password(caldav._endpoint(caldav._entry("cal-dav", prefs), prefs)), DAV_WORK)
        self.assertEqual(len(self.secrets), 3)
        self.assertNotIn(DECOY, self.secrets.values())
        self.assertNotIn(OAUTH_TOKEN, self.secrets.values())
        self.assertEqual(fingerprint(self.profile), before)
        self.assertCleanedUp()

    def test_caldav_takes_only_one_http_auth_login_and_shows_its_realm(self):
        for logins in ([login("https://dav.example.test", "work", DECOY, realm="SabreDAV", formSubmitURL="")],
                       [login("https://dav.example.test", "work", DECOY, realm="SabreDAV",
                              formSubmitURL="https://dav.example.test")],
                       [login("https://dav.example.test", "work", DECOY, realm="")],
                       [login("https://dav.example.test", "work", DECOY, realm="SabreDAV"),
                        login("https://dav.example.test", "work", DECOY, realm="Admin")]):
            with self.subTest(logins=[entry[1:3] + (entry[4],) for entry in logins]):
                self.reset_profile(logins)
                self.secrets.clear()
                code, result = self.run_json("--calendar", "cal-dav")
                self.assertEqual(result["entries"][0]["status"], "not_found")
                self.assertEqual(self.secrets, {})
        self.assertIn('"Admin"', result["entries"][0]["reason"])
        self.reset_profile()
        code, result = self.run_json("--calendar", "cal-dav", "--dry-run")
        self.assertEqual(result["entries"][0], {"calendar_id": "cal-dav", "protocol": "caldav",
                                                "status": "would_import", "realm": "SabreDAV"})
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["password-import", "--from-thunderbird", "--calendar", "cal-dav"]), 0)
        self.assertIn('imported      cal-dav caldav (realm "SabreDAV")', output.getvalue())

    def test_hosts_compare_ascii_case_insensitively_only(self):
        self.prefs["mail.server.server1.hostname"] = "imap.strasse.test"
        self.reset_profile([login("imap://imap.straße.test", "work", DECOY),
                            login("smtp://SMTP.Example.TEST", "work", SMTP_WORK)])
        code, result = self.run_json("--account", "account1")
        self.assertEqual({key: entry["status"] for key, entry in self.by_target(result).items()},
                         {("account1", "imap"): "not_found", ("account1", "smtp"): "imported"})
        self.assertEqual(list(self.secrets.values()), [SMTP_WORK])

    def test_mail_targets_must_be_thunderbirds_own_password_servers(self):
        make_profile(self.profile, LOGINS + [login("imap://imap.example.test", "personal", DECOY),
                                             login("smtp://smtp.example.test", "personal", DECOY)])
        cases = (({"TB_IMAP_PORT": "1993"}, {}, ("account1", "imap"), "password-set"),
                 ({"TB_SMTP_HOST": "smtp.example.test"}, {}, ("account1", "smtp"), "password-set"),
                 ({"TB_ACCOUNT_ACCOUNT2_IMAP_USER": "personal"}, {}, ("account2", "imap"), "password-set"),
                 ({}, {"mail.smtpserver.smtp1.authMethod": 1}, ("account1", "smtp"), "not use a password"),
                 ({}, {"mail.smtpserver.smtp2.username": None}, ("account2", "smtp"), "password-set"),
                 ({}, {"mail.server.server2.authMethod": 10}, ("account2", "imap"), "OAuth"))
        for environment, changes, key, reason in cases:
            with self.subTest(environment=environment, changes=changes), patch.dict(os.environ, environment):
                self.prefs = prefs()
                for name, value in changes.items():
                    self.prefs.pop(name) if value is None else self.prefs.__setitem__(name, value)
                self.secrets.clear()
                code, result = self.run_json("--dry-run")
                entry = self.by_target(result)[key]
                self.assertEqual(entry["status"], "skipped")
                self.assertIn(reason, entry["reason"])

    def test_ipv6_smtp_hosts_with_or_without_brackets(self):
        self.reset_profile([login("smtp://[2001:db8::1]", "work", SMTP_WORK)])
        for host in ("2001:db8::1", "[2001:db8::1]"):
            with self.subTest(host=host):
                self.prefs["mail.smtpserver.smtp1.hostname"] = host
                self.secrets.clear()
                code, result = self.run_json("--account", "account1", "--protocol", "smtp")
                self.assertEqual(result["entries"][0]["status"], "imported")

    def test_human_output_names_each_entry_without_secrets(self):
        make_profile(self.profile)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(cli.main(["password-import", "--from-thunderbird", "--account", "account1"]), 0)
        text = output.getvalue()
        self.assertNotIn(MARKER, text)
        self.assertIn("imported      account1 imap", text)
        self.assertIn("imported      account1 smtp", text)
        self.assertIn("OAuth token login(s) in Thunderbird were not imported", text)
        self.assertNotIn("cal-dav", text)

    def test_narrowing_by_protocol_and_calendar(self):
        make_profile(self.profile)
        self.assertEqual(list(self.by_target(self.run_json("--protocol", "smtp")[1])),
                         [("account1", "smtp"), ("account2", "smtp")])
        self.assertEqual(list(self.by_target(self.run_json("--calendar", "cal-dav")[1])), [("cal-dav", "caldav")])
        self.assertEqual(sorted(self.secrets.values()), [DAV_WORK, SMTP_WORK])

    def test_existing_keyring_entries_are_skipped_unless_forced(self):
        make_profile(self.profile)
        config = outgoing.account_config("account1")
        outgoing.store_password(config, "imap", "kept")
        self.writes.clear()
        code, result = self.run_json("--account", "account1", "--protocol", "imap")
        self.assertEqual(self.by_target(result)[("account1", "imap")]["status"], "skipped")
        self.assertIn("--force", self.by_target(result)[("account1", "imap")]["reason"])
        self.assertEqual((code, self.writes, self.stored("imap")), (0, [], "kept"))
        code, result = self.run_json("--account", "account1", "--protocol", "imap", "--force")
        self.assertEqual(self.by_target(result)[("account1", "imap")], {
            "account_id": "account1", "protocol": "imap", "status": "imported", "overwrote": True})
        self.assertEqual(self.stored("imap"), IMAP_WORK)

    def test_dry_run_stores_nothing(self):
        make_profile(self.profile)
        code, result = self.run_json("--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["counts"]["would_import"], 3)
        self.assertEqual((self.writes, self.secrets), ([], {}))
        self.assertCleanedUp()

    def test_primary_password_profile_is_refused(self):
        make_profile(self.profile, primary=b"primary-pw")
        code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("primary password", result["error"])
        self.assertIn("password-set", result["error"])
        self.assertEqual(self.writes, [])
        self.assertCleanedUp()

    def test_missing_and_corrupt_stores_fail_cleanly(self):
        make_profile(self.profile)
        (self.profile / "logins.json").write_text('{"logins": [ ' + MARKER)
        code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("not a readable login store", result["error"])
        self.assertCleanedUp(nss_opened=False)
        for name in ("logins.json", "key4.db"):
            for path in self.profile.iterdir():
                path.unlink()
            make_profile(self.profile)
            (self.profile / name).unlink()
            with self.subTest(missing=name):
                code, result = self.run_json()
                self.assertEqual(code, 1)
                self.assertIn(f"no {name}", result["error"])
        self.assertEqual(self.writes, [])

    def test_profile_files_must_be_regular_and_bounded(self):
        outside = self.root / "outside"
        outside.mkdir()
        make_profile(outside)
        make_profile(self.profile)
        (self.profile / "logins.json").unlink()
        (self.profile / "logins.json").symlink_to(outside / "logins.json")
        code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("logins.json is not a regular file", result["error"])
        self.assertCleanedUp(nss_opened=False)
        self.reset_profile()
        (self.profile / "cert9.db").unlink()
        os.mkfifo(self.profile / "cert9.db")
        code, result = self.run_json()
        self.assertIn("cert9.db is not a regular file", result["error"])
        self.reset_profile()
        logins = (self.profile / "logins.json").read_bytes()
        (self.profile / "logins.json").write_bytes(logins + b" " * (16 * 1024 * 1024))
        code, result = self.run_json()
        self.assertIn("logins.json is larger than 16 MiB", result["error"])
        self.reset_profile()
        with (self.profile / "key4.db").open("r+b") as stream:
            stream.truncate(65 * 1024 * 1024)
        code, result = self.run_json()
        self.assertIn("key4.db is larger than 64 MiB", result["error"])
        self.assertEqual(self.writes, [])
        self.assertCleanedUp(nss_opened=False)

    def test_nss_already_initialised_in_the_process_is_refused(self):
        other = self.root / "other"
        other.mkdir()
        make_profile(other)
        make_profile(self.profile)
        lib = load_nss()
        context = lib.NSS_InitContext(f"sql:{other}".encode(), b"", b"", b"", None, password_import._NSS_INIT_READONLY
                                      | password_import._NSS_INIT_NOMODDB | password_import._NSS_INIT_NOROOTINIT)
        self.assertTrue(context)
        try:
            code, result = self.run_json()
        finally:
            self.assertEqual(lib.NSS_ShutdownContext(context), 0)
        self.assertEqual(code, 1)
        self.assertIn("NSS is already initialised in this process", result["error"])
        self.assertEqual((self.writes, self.copies, self.configdirs), ([], [], []))

    def test_uninitialised_key_database_is_reported_as_such(self):
        lib = load_nss()
        context = lib.NSS_InitContext(f"sql:{self.profile}".encode(), b"", b"", b"", None,
                                      password_import._NSS_INIT_NOMODDB | password_import._NSS_INIT_NOROOTINIT)
        self.assertEqual(lib.NSS_ShutdownContext(context), 0)
        (self.profile / "logins.json").write_text('{"logins": []}')
        code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("key database has never been initialised", result["error"])
        self.assertNotIn("primary password", result["error"])
        self.assertCleanedUp()

    def test_failed_nss_shutdown_is_reported_and_the_copy_still_removed(self):
        make_profile(self.profile)
        real_load = password_import.load_nss

        def load():
            lib = real_load()
            shutdown = lib.NSS_ShutdownContext
            lib.NSS_ShutdownContext = lambda context: shutdown(context) or -1
            return lib
        with patch.object(password_import, "load_nss", side_effect=load):
            code, result = self.run_json("--account", "account1")
        self.assertEqual(code, 0)
        self.assertEqual(result["counts"], {"imported": 2})
        self.assertIn("NSS did not shut down cleanly", result["warning"])
        self.assertCleanedUp()

    def test_malformed_login_stores_are_refused(self):
        for text in ('{"logins": "corrupt"}', '{"logins": {"k": {}}}', '[]', '[' * 100_000):
            with self.subTest(text=text[:20]):
                self.reset_profile()
                (self.profile / "logins.json").write_text(text)
                code, result = self.run_json()
                self.assertEqual(code, 1)
                self.assertEqual(result["error"], "Thunderbird's logins.json is not a readable login store")
        self.assertEqual(self.writes, [])

    def test_an_unreadable_login_blocks_only_a_target_it_could_be(self):
        self.reset_profile(LOGINS + [login("imap://imap.example.test", "personal", DECOY, encType=0),
                                     login("smtp://smtp.example.test", "personal", DECOY)])
        logins = json.loads((self.profile / "logins.json").read_text())
        logins["logins"][-1]["encryptedUsername"] = base64.b64encode(b"not an SDR blob").decode()
        (self.profile / "logins.json").write_text(json.dumps(logins))
        code, result = self.run_json()
        entries = self.by_target(result)
        # Thunderbird's login manager skips logins it cannot decrypt, so a readable match still wins ...
        self.assertEqual(entries[("account1", "imap")]["status"], "imported")
        self.assertEqual(entries[("account1", "smtp")]["status"], "imported")
        # ... but with no readable match the unreadable login might be the one asked for.
        for key in (("account2", "imap"), ("account2", "smtp")):
            self.assertEqual(entries[key]["status"], "error")
            self.assertIn("could not be decrypted", entries[key]["reason"])
        self.assertEqual(code, 1)
        self.assertNotIn(DECOY, self.secrets.values())

    def test_missing_cert_database_is_reported(self):
        make_profile(self.profile)
        (self.profile / "cert9.db").unlink()
        code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("no cert9.db", result["error"])
        self.assertCleanedUp(nss_opened=False)

    def test_duplicate_mail_logins_are_refused(self):
        self.reset_profile([login("imap://imap.example.test", "work", IMAP_WORK),
                            login("imap://imap.example.test", "work", DECOY)])
        code, result = self.run_json("--account", "account1", "--protocol", "imap")
        self.assertEqual(result["entries"][0]["status"], "not_found")
        self.assertIn("several saved passwords match", result["entries"][0]["reason"])
        self.assertEqual(self.secrets, {})

    def test_keyring_failures_are_redacted_on_every_path(self):
        make_profile(self.profile)
        failure = RuntimeError(f"backend echoed {DAV_WORK} {IMAP_WORK}")
        with patch.object(keyring, "set_password", side_effect=failure):
            code, result = self.run_json("--calendar", "cal-dav")
        self.assertEqual(result["entries"][0]["reason"], "Cannot store the CalDAV password in the keyring (RuntimeError)")
        with patch.object(keyring, "get_password", side_effect=failure):
            code, result = self.run_json()
        self.assertEqual((code, result["error"]), (1, "Cannot access the system keyring (RuntimeError)"))
        human = io.StringIO()
        with patch.object(keyring, "set_password", side_effect=failure), self.no_secret_anywhere() as human:
            self.assertEqual(cli.main(["password-import", "--from-thunderbird"]), 1)
        self.assertIn("Cannot store IMAP password in keyring (RuntimeError)", human.getvalue())

    def test_logins_from_another_key_database_report_errors_without_secrets(self):
        other = self.root / "other"
        other.mkdir()
        make_profile(other)
        make_profile(self.profile, logins=[])
        (self.profile / "logins.json").write_bytes((other / "logins.json").read_bytes())
        code, result = self.run_json("--account", "account1")
        self.assertEqual(code, 1)
        self.assertEqual({entry["status"] for entry in result["entries"]}, {"error"})
        self.assertIn("could not be decrypted", result["entries"][0]["reason"])
        self.assertEqual(self.writes, [])
        self.assertCleanedUp()

    def test_failed_keyring_write_removes_copy_and_hides_secret(self):
        make_profile(self.profile)
        with patch.object(keyring, "set_password", side_effect=RuntimeError(f"backend echoed {IMAP_WORK}")):
            code, result = self.run_json("--account", "account1", "--protocol", "imap")
        self.assertEqual(code, 1)
        self.assertEqual(result["entries"][0]["status"], "error")
        self.assertIn("Cannot store IMAP password in keyring (RuntimeError)", result["entries"][0]["reason"])
        self.assertCleanedUp()

    def test_copy_needs_a_private_runtime_directory(self):
        make_profile(self.profile)
        shared = self.root / "shared"
        shared.mkdir(mode=0o755)
        with patch.object(bridge, "runtime_bases", return_value=[shared]):
            code, result = self.run_json()
        self.assertEqual(code, 1)
        self.assertIn("private per-user runtime directory", result["error"])
        self.assertEqual((self.copies, list(shared.iterdir()), self.writes), ([], [], []))

    def test_keyring_is_consulted_before_the_copy_exists(self):
        make_profile(self.profile)
        seen = []

        def get(service, name):
            seen.append([path for path in self.copies if path.exists()])
            return None
        with patch.object(keyring, "get_password", side_effect=get):
            self.run_json("--dry-run")
        self.assertEqual(len(seen), 6)
        self.assertEqual(seen, [[]] * 6)

    def test_termination_signals_remove_the_copy_and_restore_handlers(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number):
                self.reset_profile()
                self.secrets.clear()
                previous = signal.getsignal(number)
                with patch.object(keyring, "set_password", side_effect=lambda *args: os.kill(os.getpid(), number)), \
                        self.assertRaises(SystemExit):
                    password_import.import_passwords(account="account1", protocol="imap")
                self.assertIs(signal.getsignal(number), previous)
                self.assertCleanedUp()

    def test_unexpected_exception_still_removes_copy(self):
        make_profile(self.profile)
        with patch.object(password_import, "_caldav_targets", return_value=[]), \
                patch.object(password_import._SavedLogins, "matching", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            password_import.import_passwords()
        self.assertCleanedUp()


if __name__ == "__main__":
    unittest.main()
