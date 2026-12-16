"""Opt-in end-to-end check of the add-on bridge against the installed Thunderbird.

Set TB_RUN_BRIDGE_SMOKE=1 to run it. It needs ``thunderbird`` and ``xvfb-run``.

It starts a separate Thunderbird that cannot touch the user's own: a new
profile and a new HOME in a temporary directory, ``--no-remote``, no session
D-Bus, offline mode, its own X server, and no outgoing mail server at all. The
native-messaging manifest is read from that temporary HOME, so nothing is
installed for the real user. Only the process group started here is stopped.
"""

import datetime
import email.message
import email.utils
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import bridge, policy, setup

PROJECT = Path(__file__).resolve().parent.parent
ENABLED = os.environ.get("TB_RUN_BRIDGE_SMOKE") == "1"

PREFS = {
    # Two accounts: Local Folders, and a POP3 account on a reserved name that
    # cannot resolve, in a Thunderbird started offline. The POP3 account provides
    # the sending identity and holds the synthetic mail as its Inbox.
    # login_at_startup makes Thunderbird show that Inbox when it starts, which
    # builds the folder's summary database; messages.query silently skips a
    # folder that has none.
    "mail.accountmanager.accounts": "account1,account2",
    "mail.accountmanager.localfoldersserver": "server1",
    "mail.accountmanager.defaultaccount": "account2",
    "mail.account.account1.server": "server1",
    "mail.server.server1.type": "none",
    "mail.server.server1.hostname": "Local Folders",
    "mail.server.server1.userName": "nobody",
    "mail.server.server1.name": "Local Folders",
    "mail.server.server1.directory-rel": "[ProfD]Mail/Local Folders",
    "mail.account.account2.server": "server2",
    "mail.account.account2.identities": "id1",
    "mail.server.server2.type": "pop3",
    "mail.server.server2.hostname": "pop.example.invalid",
    "mail.server.server2.userName": "bridge-smoke",
    "mail.server.server2.name": "Smoke POP",
    "mail.server.server2.directory-rel": "[ProfD]Mail/pop.example.invalid",
    "mail.server.server2.check_new_mail": False,
    "mail.server.server2.login_at_startup": True,
    "mail.server.server2.download_on_biff": False,
    "mail.identity.id1.fullName": "Bridge Smoke",
    "mail.identity.id1.useremail": "smoke@example.invalid",
    "mail.identity.id1.valid": True,
    "mail.identity.id1.compose_html": False,
    "mail.identity.id1.fcc": False,
    "mail.identity.id1.draft_folder": "mailbox://nobody@Local%20Folders/Drafts",
    "mail.identity.id1.drafts_folder_picker_mode": "1",
    # Enable the add-on placed in the profile without asking; otherwise it is
    # registered but left disabled. Thunderbird does not require add-on
    # signatures, so no signing preference is needed.
    "extensions.autoDisableScopes": 0,
    # Quiet first-run behaviour and anything that would use the network.
    "mail.shell.checkDefaultClient": False,
    "mail.provider.suppress_dialog_on_startup": True,
    "mailnews.start_page.enabled": False,
    "mailnews.start_page_override.mstone": "ignore",
    "mail.rights.version": 1,
    "mail.spotlight.firstRunDone": True,
    "mail.winsearch.firstRunDone": True,
    "mail.inappnotifications.enabled": False,
    "mailnews.database.global.indexer.enabled": False,
    "app.update.enabled": False,
    "app.update.auto": False,
    "extensions.update.enabled": False,
    "extensions.getAddons.cache.enabled": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "toolkit.telemetry.enabled": False,
    "mail.compose.autosave": False,  # a window left open for review must not write a draft by itself
    "network.manage-offline-status": False,
    "offline.autoDetect": False,
    "devtools.console.stdout.chrome": True,
}


def _mbox(messages: list[email.message.EmailMessage]) -> bytes:
    out = []
    for message in messages:
        lines = message.as_bytes().replace(b"\r\n", b"\n").split(b"\n")
        body = b"\n".join(b">" + line if line.startswith(b"From ") else line for line in lines)
        out.append(b"From - Mon Nov 30 10:00:00 2026\nX-Mozilla-Status: 0000\nX-Mozilla-Status2: 00000000\n"
                   + body.rstrip(b"\n") + b"\n\n")
    return b"".join(out)


BULK = 300


def _synthetic_mail() -> bytes:
    # Oldest first, as a mailbox grows: a broad search must still return the newest.
    bulk = []
    for number in range(BULK):
        message = email.message.EmailMessage()
        message["From"] = "Bulk Sender <bulk@example.invalid>"
        message["To"] = "smoke@example.invalid"
        message["Subject"] = f"Bulk {number:03d}"
        message["Date"] = email.utils.format_datetime(
            datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=number))
        message["Message-ID"] = f"<bulk-{number}@example.invalid>"
        message.set_content("Filler.\n")
        bulk.append(message)
    first = email.message.EmailMessage()
    first["From"] = "Alice Example <alice@example.invalid>"
    first["To"] = "Bridge Smoke <smoke@example.invalid>"
    first["Subject"] = "Quarterly QUASAR report"
    first["Date"] = "Mon, 30 Nov 2026 09:00:00 +0000"
    first["Message-ID"] = "<quasar-1@example.invalid>"
    first.set_content("The zebrafish figures are attached.\n")
    first.add_attachment(b"synthetic notes\n", maintype="text", subtype="plain", filename="notes.txt")
    second = email.message.EmailMessage()
    second["From"] = "Bob Example <bob@example.invalid>"
    second["To"] = "smoke@example.invalid"
    second["Subject"] = "Lunch plans"
    second["Date"] = "Tue, 01 Dec 2026 12:00:00 +0000"
    second["Message-ID"] = "<lunch-2@example.invalid>"
    second.set_content("Meet at the nebulafountain at noon.\n")
    third = email.message.EmailMessage()
    third["From"] = "Carol Example <carol@example.invalid>"
    third["To"] = "smoke@example.invalid"
    third["Subject"] = "HTML only"
    third["Date"] = "Wed, 02 Dec 2026 08:00:00 +0000"
    third["Message-ID"] = "<html-3@example.invalid>"
    third.set_content("<html><body><p>Rendered <b>marmalade</b> text</p></body></html>", subtype="html")
    return _mbox([*bulk, first, second, third])


def _pref_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


@unittest.skipUnless(ENABLED, "Set TB_RUN_BRIDGE_SMOKE=1 with thunderbird and xvfb-run installed "
                              "for the real add-on bridge check")
class BridgeSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for program in ("thunderbird", "xvfb-run"):
            if not shutil.which(program):
                raise unittest.SkipTest(f"{program} is not installed")
        cls.root = Path(tempfile.mkdtemp(prefix="tbmcp-bridge-smoke-"))
        cls.addClassCleanup(shutil.rmtree, cls.root, ignore_errors=True)
        cls.home = cls.root / "home"
        cls.profile = cls.root / "profile"
        cls.bridge_dir = cls.root / "bridge"
        store = cls.profile / "Mail/pop.example.invalid"
        store.mkdir(parents=True)
        (cls.profile / "Mail/Local Folders").mkdir()
        cls.home.mkdir()
        cls.inbox = store / "Inbox"
        cls.inbox_bytes = _synthetic_mail()
        cls.inbox.write_bytes(cls.inbox_bytes)
        (cls.profile / "user.js").write_text(
            "".join(f'user_pref("{name}", {_pref_value(value)});\n' for name, value in PREFS.items()),
            encoding="utf-8")

        # Side-load: the packed add-on, named after its ID, in the profile.
        extensions = cls.profile / "extensions"
        extensions.mkdir()
        with zipfile.ZipFile(extensions / f"{bridge.ADDON_ID}.xpi", "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted((PROJECT / "addon").iterdir()):
                archive.write(path, path.name)

        # The real setup code writes the launcher and native manifest, into the
        # temporary HOME that the test Thunderbird will run with.
        plan = setup.build_plan(project=PROJECT, home=cls.home, python=Path(sys.executable),
                                bridge="install", ordinary=False)
        setup.apply_plan(plan)
        cls.manifest = cls.home / ".mozilla/native-messaging-hosts" / f"{bridge.HOST_NAME}.json"
        written = sorted(str(path.relative_to(cls.home)) for path in cls.home.rglob("*") if path.is_file())
        assert written == [".local/bin/thunderbird-mcp-bridge-host",
                           f".mozilla/native-messaging-hosts/{bridge.HOST_NAME}.json"], written

        # A minimal environment: no session D-Bus, display or XDG paths of the
        # real user reach the test instance, and its temporary files stay here.
        (cls.root / "tmp").mkdir()
        environment = {name: value for name, value in os.environ.items() if name in ("PATH", "LANG", "LC_ALL")}
        environment.update(HOME=str(cls.home), TMPDIR=str(cls.root / "tmp"),
                           TB_MCP_BRIDGE_DIR=str(cls.bridge_dir), MOZ_CRASHREPORTER_DISABLE="1")
        cls.log = (cls.root / "thunderbird.log").open("wb")
        cls.addClassCleanup(cls.log.close)
        cls.process = subprocess.Popen(
            ["xvfb-run", "-a", "thunderbird", "--profile", str(cls.profile),
             "--no-remote", "--new-instance", "-offline"],
            env=environment, stdin=subprocess.DEVNULL, stdout=cls.log, stderr=subprocess.STDOUT,
            start_new_session=True)
        cls.addClassCleanup(cls._stop)

        cls.environment = patch.dict(os.environ, {
            "TB_MCP_BRIDGE_DIR": str(cls.bridge_dir), "TB_PROFILE": str(cls.profile),
            "TB_MCP_PROFILE": "full"})
        cls.environment.start()
        cls.addClassCleanup(cls.environment.stop)
        for name in ("TB_MCP_ACCOUNTS", "TB_MCP_TOOLS"):
            os.environ.pop(name, None)

        deadline = time.monotonic() + 120
        status = {}
        while time.monotonic() < deadline:
            if cls.process.poll() is not None:
                break
            status = bridge.status()
            if status.get("connected"):
                break
            time.sleep(1)
        if not status.get("connected"):
            raise AssertionError(f"The add-on did not connect: {status}\n{cls._log_tail()}")
        cls.status = status

    @classmethod
    def _log_tail(cls) -> str:
        try:
            return (cls.root / "thunderbird.log").read_text(errors="replace")[-6000:]
        except OSError:
            return ""

    @classmethod
    def _stop(cls):
        """Stop only the process group this test started."""
        if cls.process.poll() is None:
            for sign, wait in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
                try:
                    os.killpg(cls.process.pid, sign)
                except ProcessLookupError:
                    break
                try:
                    cls.process.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        # Thunderbird's own children can outlive xvfb-run within the group.
        try:
            os.killpg(cls.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _find(self, **arguments):
        deadline = time.monotonic() + 60
        while True:
            result = bridge.search(account="account2", **arguments)
            if result.get("count") or time.monotonic() > deadline:
                return result
            time.sleep(1)  # Thunderbird may still be parsing the new mbox.

    def test_1_status_reports_the_running_thunderbird(self):
        status = self.status
        self.assertEqual(status["thunderbird"]["name"], "Thunderbird")
        installed = subprocess.run(["thunderbird", "--version"], capture_output=True, text=True,
                                   env={"PATH": os.environ["PATH"], "HOME": str(self.home)}).stdout
        self.assertIn(status["thunderbird"]["version"].replace("esr", ""), installed)
        self.assertEqual(status["addon"]["id"], bridge.ADDON_ID)
        self.assertEqual(status["addon"]["manifest_version"], 3)
        accounts = {account["account_id"]: account for account in status["accounts"]}
        self.assertEqual(accounts["account1"]["type"], "local")
        self.assertEqual(accounts["account2"]["identities"][0]["email"], "smoke@example.invalid")
        self.assertFalse(status["sends_mail"])

    def test_2_search_and_read_without_marking_read(self):
        found = self._find(query="quasar")  # Stored as "QUASAR": matching ignores case.
        self.assertEqual(found["count"], 1, found)
        row = found["results"][0]
        self.assertEqual(row["subject"], "Quarterly QUASAR report")
        self.assertEqual(row["folder"], "/Inbox")
        self.assertIn("inbox", row["special_use"])
        self.assertEqual(row["message_id"], "<quasar-1@example.invalid>")
        self.assertIs(row["read"], False)

        message = bridge.get_message(row["reference"])
        self.assertIn("zebrafish", message["body"])
        self.assertEqual(message["body_format"], "plain")
        self.assertEqual([item["name"] for item in message["attachments"]], ["notes.txt"])
        self.assertTrue(message["read_state_unchanged"])
        self.assertIs(message["read"], False)
        # Thunderbird records the read flag in the mbox; the file is untouched.
        self.assertEqual(self.inbox.read_bytes(), self.inbox_bytes)
        self.assertIs(self._find(query="quasar")["results"][0]["read"], False)
        self.assertEqual(self._find(query="quasar", unread=True)["count"], 1)
        self.assertEqual(bridge.search(account="account2", query="quasar", unread=False)["count"], 0)

        everything = self._find(folder="Inbox", since="2026-11-30")
        self.assertEqual([item["subject"] for item in everything["results"]],
                         ["HTML only", "Lunch plans", "Quarterly QUASAR report"])  # newest first
        self.assertTrue(everything["complete"])
        # The mailbox stores the oldest first; of 300 matches the five newest come back.
        broad = bridge.search(account="account2", query="bulk", limit=5)
        self.assertEqual([item["subject"] for item in broad["results"]],
                         [f"Bulk {number}" for number in (299, 298, 297, 296, 295)])
        self.assertEqual((broad["matched"], broad["scanned"], broad["complete"]), (BULK, BULK + 3, True))
        self.assertNotIn("notice", broad)
        newest = bridge.search(account="account2", limit=2)
        self.assertEqual([item["subject"] for item in newest["results"]], ["HTML only", "Lunch plans"])
        self.assertEqual(bridge.search(account="account2", since="2026-12-01", until="2026-12-01")["count"], 1)
        self.assertEqual(bridge.search(account="account2", query="nebulafountain")["count"], 0)
        in_body = bridge.search(account="account2", query="nebulafountain", body=True)
        self.assertEqual([item["subject"] for item in in_body["results"]], ["Lunch plans"])
        # Thunderbird's own text match is an exact, case-sensitive phrase.
        self.assertEqual(bridge.search(account="account2", query="NEBULAFOUNTAIN", body=True)["count"], 0)
        self.assertEqual(bridge.search(account="account2", sender="alice")["count"], 1)
        html = bridge.get_message(self._find(query="html only")["results"][0]["reference"])
        self.assertEqual(html["body_format"], "html-converted")
        self.assertIn("marmalade", html["body"])
        self.assertEqual(self.inbox.read_bytes(), self.inbox_bytes)

        self.assertEqual(bridge.search(account="account1")["count"], 0)
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"), self.assertRaises(policy.PolicyError):
            bridge.get_message(row["reference"])
        forged = bridge.make_reference("account1", *bridge.parse_reference(row["reference"])[1:])
        self.assertEqual(bridge.get_message(forged)["error"], "account_mismatch")

    def test_3_compose_saves_a_draft_and_never_sends(self):
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"), self.assertRaises(policy.PolicyError):
            bridge.compose(to=["nobody@example.invalid"], subject="refused", body="x")
        result = bridge.compose(to=["Dana <dana@example.invalid>"], subject="Bridge smoke draft",
                                body="Saved through the add-on.", account="account2", save_as_draft=True)
        self.assertEqual(result.get("state"), "saved_as_draft", result)
        self.assertFalse(result["sent"])
        self.assertEqual(result["identity"], "id1")
        self.assertEqual(result["draft"]["subject"], "Bridge smoke draft")
        self.assertIn("drafts", result["draft"]["special_use"])
        drafts = (self.profile / "Mail/Local Folders/Drafts").read_bytes()
        self.assertIn(b"Subject: Bridge smoke draft", drafts)
        self.assertIn(b"Saved through the add-on.", drafts)
        self.assertIn(b"From: Bridge Smoke <smoke@example.invalid>", drafts)
        self.assertIn(b"To: Dana <dana@example.invalid>", drafts)

        original = self._find(query="lunch")["results"][0]
        reply = bridge.compose(mode="reply", reference=original["reference"], body="Noon works.",
                               save_as_draft=True)
        self.assertEqual(reply.get("state"), "saved_as_draft", reply)
        self.assertEqual(reply["subject"], "Re: Lunch plans")
        self.assertIn("bob@example.invalid", " ".join(reply["to"]))
        drafts = (self.profile / "Mail/Local Folders/Drafts").read_bytes()
        self.assertIn(b"Noon works.", drafts)
        self.assertIn(b"nebulafountain", drafts)  # the quoted original survived
        self.assertIn(b"In-Reply-To: <lunch-2@example.invalid>", drafts)

        first = self._find(query="quasar")["results"][0]
        forward = bridge.compose(mode="forward", reference=first["reference"], to=["erin@example.invalid"],
                                 body="For your files.", save_as_draft=True)
        self.assertEqual((forward.get("state"), forward["subject"]),
                         ("saved_as_draft", "Fwd: Quarterly QUASAR report"), forward)
        reply_all = bridge.compose(mode="reply_all", reference=first["reference"], body="Thanks all.",
                                   save_as_draft=True)
        self.assertEqual((reply_all.get("state"), reply_all["identity"]), ("saved_as_draft", "id1"), reply_all)
        drafts = (self.profile / "Mail/Local Folders/Drafts").read_bytes().replace(b"\r\n", b"\n")
        self.assertIn(b"For your files.\n\n-------- Forwarded Message --------", drafts)
        self.assertIn(b'filename="notes.txt"', drafts)  # an inline forward keeps the attachment

        # Requests that cannot be carried out as stated are refused, with no window left open.
        self.assertEqual(bridge.compose(to=["x@example.invalid"], body="x", identity="id999")["error"],
                         "identity_not_found")
        self.assertEqual(bridge.compose(to=["x@example.invalid"], body="x", account="account1",
                                        identity="id1")["error"], "identity_mismatch")
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"):  # Local Folders has no identity
            self.assertEqual(bridge.compose(to=["x@example.invalid"], body="x", account="account1")["error"],
                             "no_identity")
        self.assertEqual(bridge.search(account="account2", folder="Missing")["error"], "folder_not_found")

        # Limited to account2, whose identity files drafts in account1 (Local
        # Folders): saving is refused before anything is written there, by the
        # server and by the add-on, and the review window remains available.
        saved_before = (self.profile / "Mail/Local Folders/Drafts").read_bytes()
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account2"):
            with self.assertRaisesRegex(policy.PolicyError, "without save_as_draft"):
                bridge.compose(to=["x@example.invalid"], subject="Restricted draft", body="x",
                               account="account2", save_as_draft=True)
            with self.assertRaises(bridge.BridgeError) as refused:
                bridge.call("compose", {"mode": "new", "to": ["x@example.invalid"], "subject": "Restricted draft",
                                        "body": "x", "account_id": "account2", "require_account_identity": True,
                                        "save_as_draft": True})
            self.assertEqual(refused.exception.code, "draft_destination_unknown")
            restricted = bridge.compose(to=["x@example.invalid"], subject="Restricted review", body="x",
                                        account="account2")
            self.assertEqual((restricted.get("state"), restricted["account"], restricted["draft"]),
                             ("open_for_review", "account2", None), restricted)
        time.sleep(2)
        self.assertEqual((self.profile / "Mail/Local Folders/Drafts").read_bytes(), saved_before)

        review = bridge.compose(to=["dana@example.invalid"], subject="Left open", body="For review.")
        self.assertEqual(review.get("state"), "open_for_review", review)
        self.assertTrue(review["window_open"])

        # Nothing was queued or sent: no outbox content and no Sent folder.
        outbox = self.profile / "Mail/Local Folders/Unsent Messages"
        self.assertTrue(not outbox.exists() or outbox.stat().st_size == 0)
        self.assertFalse((self.profile / "Mail/Local Folders/Sent").exists())

    def test_4_folder_events_reach_python_with_index_names(self):
        deadline = time.monotonic() + 30
        while True:
            events = bridge.folder_events()
            drafts = [event for event in events["events"] if event["folder"] == "/Drafts"]
            if drafts or time.monotonic() > deadline:
                break
            time.sleep(1)
        self.assertTrue(drafts, events)
        self.assertLessEqual({event["event"] for event in drafts}, {"folder_created", "folder_info"})
        self.assertEqual(drafts[-1]["account"], "account1")
        self.assertEqual(drafts[-1]["index_folder"], "Local Folders/Drafts")
        self.assertEqual(bridge.index_folder("account2", "/Inbox"), "pop.example.invalid/Inbox")
        later = bridge.folder_events(cursor=events["cursor"])
        self.assertFalse(later["reset"])
        self.assertFalse([event for event in later["events"] if event["event"] == "folder_created"])
        # Limited to account2, neither the events nor the cursor mention account1.
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account2"):
            limited = bridge.folder_events()
        self.assertEqual({event["account"] for event in limited["events"]}, {"account2"})
        self.assertEqual(set(json.loads(limited["cursor"])["after"]), {"account2"})
        self.assertNotIn("Drafts", json.dumps(limited))

    def test_5_addon_reconnects_and_stays_connected_while_idle(self):
        before = bridge.read_endpoint()
        os.kill(before["pid"], signal.SIGTERM)  # the native host Thunderbird started for this test
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            if bridge.status().get("connected"):
                break
            time.sleep(2)
        after = bridge.read_endpoint()
        self.assertIsNotNone(after, "the add-on did not reconnect")
        self.assertNotEqual(after["token"], before["token"])
        self.assertNotEqual(after["pid"], before["pid"])
        # An idle background page would be suspended after 30 seconds, closing
        # the port; the open native port must keep it alive.
        time.sleep(45)
        status = bridge.status()
        self.assertTrue(status.get("connected"), status)
        self.assertEqual(bridge.read_endpoint()["pid"], after["pid"])
        self.assertEqual(self._find(query="quasar")["count"], 1)


if __name__ == "__main__":
    unittest.main()
