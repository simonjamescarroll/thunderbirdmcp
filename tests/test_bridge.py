"""Add-on bridge tests with a fake add-on speaking the native-messaging protocol.

No Thunderbird, profile or network is involved: the fake peer is a thread on
the other end of two pipes, and every endpoint lives in a temporary directory.
"""

import asyncio
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from thunderbird_mcp import bridge, bridge_host, policy, server, setup

PROJECT = Path(__file__).resolve().parent.parent
SESSION = "addonsession01"


def _row(number: int, account: str = "account1", subject: str = "Synthetic") -> dict:
    return {"id": number, "date": "2026-12-01T10:00:00.000Z", "from": "Alice <alice@example.invalid>",
            "to": ["bob@example.invalid"], "cc": [], "subject": subject,
            "message_id": f"<m{number}@example.invalid>", "read": False, "flagged": False, "tags": [],
            "size": 100, "folder": {"folder_id": f"{account}://INBOX", "account_id": account,
                                    "path": "/INBOX", "name": "Inbox", "special_use": ["inbox"]}}


class FakeAddon:
    """The add-on's end of the pipes Thunderbird would give the native host."""

    def __init__(self, directory: Path, handler=None, transport: str | None = None):
        to_host_read, to_host_write = os.pipe()
        from_host_read, from_host_write = os.pipe()
        self._write = os.fdopen(to_host_write, "wb", buffering=0)
        self._read = os.fdopen(from_host_read, "rb")
        self.requests: list[dict] = []
        self.handler = handler or (lambda request: {"echo": request["params"]})
        self.host = bridge_host.Host(os.fdopen(to_host_read, "rb"), os.fdopen(from_host_write, "wb"),
                                     directory, transport=transport)
        self.host.start()
        self.served = threading.Thread(target=self.host.serve, daemon=True)
        self.served.start()
        threading.Thread(target=self._loop, daemon=True).start()

    def send(self, message: dict) -> None:
        self._write.write(bridge.encode_frame(message, byteorder=sys.byteorder))

    def hello(self) -> None:
        self.send({"type": "hello", "protocol": 1, "session": SESSION, "addon_version": "0.1.0",
                   "thunderbird": {"name": "Thunderbird", "version": "140.7.1"}})
        deadline = time.monotonic() + 5
        while self.host._addon is None and time.monotonic() < deadline:
            time.sleep(0.01)

    def _loop(self) -> None:
        try:
            while True:
                request = bridge.read_frame(self._read.read, byteorder=sys.byteorder)
                if request is None:
                    return
                self.requests.append(request)
                answer = self.handler(request)
                if answer is None:
                    continue  # Simulates a Thunderbird that never answers.
                if isinstance(answer, bridge.BridgeError):
                    self.send({"type": "response", "id": request["id"], "ok": False,
                               "error": {"code": answer.code, "message": answer.message}})
                else:
                    self.send({"type": "response", "id": request["id"], "ok": True, "result": answer})
        except (OSError, ValueError, bridge.ProtocolError):
            return

    def disconnect(self) -> None:
        """Close the add-on's port, as Thunderbird does on exit."""
        try:
            self._write.close()
        except OSError:
            pass
        self.served.join(timeout=5)


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="tbb-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        environment = {name: value for name, value in os.environ.items()
                       if not name.startswith("TB_MCP_") and name != "TB_PROFILE"}
        environment["TB_MCP_BRIDGE_DIR"] = str(self.directory)
        # Folder mapping must never fall back to the developer's real profile.
        self.profile = Path(tempfile.mkdtemp(prefix="tbb-profile-"))
        self.addCleanup(shutil.rmtree, self.profile, ignore_errors=True)
        environment["TB_PROFILE"] = str(self.profile)
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def addon(self, handler=None, transport=None, hello=True) -> FakeAddon:
        addon = FakeAddon(self.directory, handler, transport)
        self.addCleanup(addon.disconnect)
        if hello:
            addon.hello()
        return addon


class FramingTests(unittest.TestCase):
    def reader(self, data: bytes):
        import io
        return io.BytesIO(data).read

    def test_round_trip_in_both_byte_orders_and_clean_end(self):
        message = {"type": "request", "text": "café \U0001f4e8"}
        for order in ("big", "little"):
            frame = bridge.encode_frame(message, byteorder=order)
            self.assertEqual(int.from_bytes(frame[:4], order), len(frame) - 4)
            self.assertEqual(bridge.read_frame(self.reader(frame), byteorder=order), message)
        self.assertIsNone(bridge.read_frame(self.reader(b"")))

    def test_size_limit_applies_before_the_payload_is_read(self):
        with self.assertRaisesRegex(bridge.ProtocolError, "frame_too_large"):
            bridge.encode_frame({"blob": "x" * bridge.MAX_FRAME})
        reads = []

        def read(size):
            reads.append(size)
            return (bridge.MAX_FRAME + 1).to_bytes(4, "big") if len(reads) == 1 else b"x" * size

        with self.assertRaisesRegex(bridge.ProtocolError, "frame_too_large"):
            bridge.read_frame(read)
        self.assertEqual(reads, [4])  # Nothing beyond the length was consumed.
        exact = bridge.encode_frame({"k": "x" * (bridge.MAX_FRAME - 8)})
        self.assertEqual(len(exact) - 4, bridge.MAX_FRAME)
        self.assertEqual(len(bridge.read_frame(self.reader(exact))["k"]), bridge.MAX_FRAME - 8)

    def test_truncated_and_malformed_frames_are_refused(self):
        frame = bridge.encode_frame({"a": 1})
        for bad, reason in ((frame[:3], "truncated_frame"), (frame[:-1], "truncated_frame"),
                            ((3).to_bytes(4, "big") + b"{{{", "invalid_json"),
                            ((2).to_bytes(4, "big") + b"\xff\xfe", "invalid_json"),
                            ((2).to_bytes(4, "big") + b"[]", "invalid_message")):
            with self.subTest(reason=reason), self.assertRaisesRegex(bridge.ProtocolError, reason):
                bridge.read_frame(self.reader(bad))


class HostTests(BridgeCase):
    def raw(self, token: str | None, frames: list[dict]) -> list[dict | None]:
        """Talk to the host directly, bypassing the client's own checks."""
        endpoint = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())
        connection = socket.socket(socket.AF_UNIX if endpoint["transport"] == "unix" else socket.AF_INET)
        self.addCleanup(connection.close)
        connection.settimeout(5)
        connection.connect(endpoint["path"] if endpoint["transport"] == "unix" else ("127.0.0.1", endpoint["port"]))
        stream = connection.makefile("rb")
        answers = []
        if token is not None:
            connection.sendall(bridge.encode_frame({"type": "hello", "protocol": 1, "token": token}))
            answers.append(bridge.read_frame(stream.read))
        for frame in frames:
            connection.sendall(frame if isinstance(frame, bytes) else bridge.encode_frame(frame))
            answers.append(bridge.read_frame(stream.read))
        return answers

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_endpoint_is_private_and_untrusted_endpoints_are_ignored(self):
        addon = self.addon()
        endpoint_file = self.directory / bridge.ENDPOINT_FILE
        endpoint = json.loads(endpoint_file.read_text())
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(endpoint_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(endpoint["path"]).stat().st_mode) & 0o077, 0)
        self.assertEqual(endpoint["transport"], "unix")
        self.assertEqual(len(endpoint["token"]), 64)
        self.assertNotEqual(endpoint["token"], addon.host.session)
        self.assertEqual(bridge.call("anything", {"n": 1})[0], {"echo": {"n": 1}})
        os.chmod(endpoint_file, 0o644)
        with self.assertRaises(bridge.NotConnected):
            bridge.call("anything")
        os.chmod(endpoint_file, 0o600)
        os.chmod(self.directory, 0o755)
        with self.assertRaises(bridge.NotConnected):
            bridge.call("anything")
        os.chmod(self.directory, 0o700)
        link = self.directory.with_name(self.directory.name + "-link")
        link.symlink_to(self.directory)
        self.addCleanup(link.unlink)
        self.assertIsNone(bridge.read_endpoint(link))

    def test_wrong_or_missing_token_reaches_nothing(self):
        addon = self.addon()
        token = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())["token"]
        for bad in ("", "0" * 64, token[:-1], token + "0"):
            with self.subTest(token=bad):
                answers = self.raw(bad, [])
                self.assertEqual(answers, [{"type": "hello", "ok": False, "error": "unauthorized"}])
        # A request sent without a handshake is treated as a failed handshake.
        answers = self.raw(None, [{"type": "request", "id": "a", "op": "status", "params": {}}])
        self.assertEqual(answers, [{"type": "hello", "ok": False, "error": "unauthorized"}])
        with patch.object(bridge, "read_endpoint", return_value={
                **json.loads((self.directory / bridge.ENDPOINT_FILE).read_text()), "token": "f" * 64}):
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("status")
        self.assertEqual(caught.exception.code, "unauthorized")
        self.assertEqual(addon.requests, [])
        hello = self.raw(token, [])[0]
        self.assertTrue(hello["ok"])
        self.assertNotIn("token", json.dumps(hello))

    def test_answers_are_matched_to_their_requests(self):
        release = threading.Event()

        def handler(request):
            if request["params"]["n"] == 1:
                release.wait(5)  # The first request is answered last.
            return {"n": request["params"]["n"]}

        addon = self.addon()
        results = {}

        def answer_async(request):
            # Answer from separate threads so that answers can overtake each other.
            threading.Thread(target=lambda: addon.send(
                {"type": "response", "id": request["id"], "ok": True, "result": handler(request)}),
                daemon=True).start()
            return None

        addon.handler = answer_async

        def run(number):
            results[number] = bridge.call("echo", {"n": number})[0]

        threads = [threading.Thread(target=run, args=(number,)) for number in (1, 2, 3)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 5
        while len(results) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(results, {2: {"n": 2}, 3: {"n": 3}})
        release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(results[1], {"n": 1})
        # Host IDs are its own: the client's request ID never reaches the add-on.
        self.assertEqual(len({request["id"] for request in addon.requests}), 3)

    def test_unanswered_request_times_out_and_a_late_answer_is_dropped(self):
        addon = self.addon(lambda request: None if request["op"] == "slow" else {"fine": True})
        started = time.monotonic()
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("slow", timeout=1)
        self.assertEqual(caught.exception.code, "timeout")
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(addon.host._pending, {})
        addon.send({"type": "response", "id": addon.requests[0]["id"], "ok": True, "result": {"late": True}})
        addon.send({"type": "response", "id": "never-issued", "ok": True, "result": {}})
        self.assertEqual(bridge.call("quick")[0], {"fine": True})

    def test_oversized_messages_are_refused_in_every_direction(self):
        # Sized to fit the add-on's frame but not the client's, whose request ID is longer.
        overhead = len(bridge.encode_frame({"type": "response", "id": "0" * 16, "ok": True,
                                            "result": {"blob": ""}})) - 4
        addon = self.addon(lambda request: {"blob": "x" * (bridge.MAX_FRAME - overhead - 8)}
                           if request["op"] == "big" else {"ok": True})
        token = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())["token"]
        # Client to host: the declared length alone ends the conversation.
        answers = self.raw(token, [(bridge.MAX_FRAME + 1).to_bytes(4, "big") + b"{}"])
        self.assertEqual(answers[1], {"type": "error", "error": "frame_too_large"})
        # Client side refuses to build such a request at all.
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("search", {"query": "x" * bridge.MAX_FRAME})
        self.assertEqual(caught.exception.code, "request_too_large")
        # Add-on answer that no longer fits once re-addressed to the client.
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("big")
        self.assertEqual(caught.exception.code, "response_too_large")
        self.assertEqual(bridge.call("small")[0], {"ok": True})
        # Add-on to host: an oversized frame ends the session and its endpoint.
        # (Only the length is written: the host stops reading at that point.)
        with patch.object(sys, "stderr"):
            addon._write.write((bridge.MAX_FRAME + 1).to_bytes(4, sys.byteorder) + b'{"type":"event"')
            addon.served.join(5)
        self.assertFalse(addon.served.is_alive())
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())
        with self.assertRaises(bridge.NotConnected):
            bridge.call("small")

    def test_addon_errors_unknown_host_operations_and_bad_requests(self):
        self.addon(lambda request: bridge.BridgeError("message_not_found", "gone"))
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("get_message", {"message_id": 1})
        self.assertEqual((caught.exception.code, caught.exception.message), ("message_not_found", "gone"))
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("host.shutdown")
        self.assertEqual(caught.exception.code, "unknown_operation")
        token = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())["token"]
        answers = self.raw(token, [{"type": "request", "op": "status"}, {"type": "request", "id": 7, "op": "x"}])
        self.assertEqual([answer["error"]["code"] for answer in answers[1:]], ["invalid_request"] * 2)

    def test_disconnect_withdraws_the_endpoint_and_fails_waiting_requests(self):
        addon = self.addon(lambda request: None)
        outcome = {}

        def waiting():
            try:
                bridge.call("slow", timeout=20)
            except bridge.BridgeError as error:
                outcome["code"] = error.code

        thread = threading.Thread(target=waiting)
        thread.start()
        deadline = time.monotonic() + 5
        while not addon.requests and time.monotonic() < deadline:
            time.sleep(0.01)
        socket_path = Path(json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())["path"])
        addon.disconnect()
        thread.join(5)
        self.assertEqual(outcome, {"code": "addon_disconnected"})
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())
        self.assertFalse(socket_path.exists())
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("status")
        self.assertEqual(caught.exception.code, "no_endpoint")

    def test_a_newer_session_is_not_withdrawn_by_an_older_one(self):
        old = self.addon()
        new = self.addon()
        old.disconnect()
        endpoint = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())
        self.assertEqual(endpoint["session"], new.host.session)
        self.assertEqual(bridge.call("ping", {"a": 1})[0], {"echo": {"a": 1}})

    def test_stale_endpoint_and_missing_addon_hello_read_as_not_connected(self):
        addon = self.addon(hello=False)
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("status")
        self.assertEqual(caught.exception.code, "addon_not_ready")
        saved = (self.directory / bridge.ENDPOINT_FILE).read_bytes()
        addon.disconnect()
        descriptor = os.open(self.directory / bridge.ENDPOINT_FILE, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(descriptor, saved)
        os.close(descriptor)
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("status")
        self.assertEqual(caught.exception.code, "stale_endpoint")

    def test_loopback_transport_for_systems_without_unix_sockets(self):
        self.addon(transport="tcp")
        endpoint = json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())
        self.assertEqual(endpoint["transport"], "tcp")
        self.assertNotIn("path", endpoint)
        self.assertEqual(bridge.call("ping", {"a": 1})[0], {"echo": {"a": 1}})
        self.assertEqual(self.raw("0" * 64, []), [{"type": "hello", "ok": False, "error": "unauthorized"}])

    def test_events_are_bounded_ordered_and_resumable(self):
        addon = self.addon()
        folder = {"account_id": "account1", "path": "/INBOX", "special_use": ["inbox"]}
        for number in range(3):
            addon.send({"type": "event", "event": "new_mail", "data": {"folder": folder, "count": number}})
        addon.send({"type": "event", "event": "folder_info", "data": {"blob": "x" * (bridge_host.MAX_EVENT_BYTES + 1)}})
        deadline = time.monotonic() + 5
        while addon.host._seq < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        first, hello = bridge.call("host.events", {"after": 0, "limit": 2})
        self.assertEqual([event["seq"] for event in first["events"]], [1, 2])
        self.assertFalse(first["reset"])
        rest, _ = bridge.call("host.events", {"after": first["next_after"], "session": hello["host_session"]})
        self.assertEqual([event["seq"] for event in rest["events"]], [3, 4])
        self.assertEqual(rest["events"][-1]["data"], {"oversized": True})
        other, _ = bridge.call("host.events", {"after": 3, "session": "an-earlier-session"})
        self.assertTrue(other["reset"])
        self.assertEqual(other["events"][0]["seq"], 1)
        with patch.object(bridge_host, "MAX_EVENTS", 5):
            small = self.addon()
        for _ in range(8):
            small.send({"type": "event", "event": "new_mail", "data": {"folder": folder}})
        deadline = time.monotonic() + 5
        while small.host._seq < 8 and time.monotonic() < deadline:
            time.sleep(0.01)
        kept, _ = bridge.call("host.events", {"after": 0})
        self.assertEqual([event["seq"] for event in kept["events"]], [4, 5, 6, 7, 8])
        self.assertTrue(kept["reset"])  # Events 1-3 were dropped.

    def test_host_program_relays_over_real_pipes_and_cleans_up(self):
        """The entry point as Thunderbird starts it: manifest path and add-on ID."""
        process = subprocess.Popen(
            [sys.executable, "-m", "thunderbird_mcp.bridge_host", "/manifest.json", bridge.ADDON_ID],
            cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def stop():
            if process.poll() is None:
                process.kill()
            process.wait(10)
            process.stdout.close()

        self.addCleanup(stop)

        def answer():
            while True:
                request = bridge.read_frame(process.stdout.read, byteorder=sys.byteorder)
                if request is None:
                    return
                process.stdin.write(bridge.encode_frame(
                    {"type": "response", "id": request["id"], "ok": True,
                     "result": {"op": request["op"], "params": request["params"]}}, byteorder=sys.byteorder))
                process.stdin.flush()

        threading.Thread(target=answer, daemon=True).start()
        process.stdin.write(bridge.encode_frame({"type": "hello", "protocol": 1, "session": SESSION,
                                                 "addon_version": "0.1.0"}, byteorder=sys.byteorder))
        process.stdin.flush()
        deadline = time.monotonic() + 20
        while True:
            try:
                result, hello = bridge.call("search", {"query": "caf\u00e9"})
                break
            except bridge.NotConnected:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(result, {"op": "search", "params": {"query": "caf\u00e9"}})
        self.assertEqual(hello["addon"]["session"], SESSION)
        process.stdin.close()  # Thunderbird closing the port
        self.assertEqual(process.wait(10), 0)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_host_imports_only_the_standard_library(self):
        # Thunderbird starts the host on every launch; it must not load the MCP stack.
        code = ("import sys, thunderbird_mcp.bridge_host; print(sorted(name for name in list(sys.modules) "
                "if name.split('.')[0] in ('mcp', 'numpy', 'fastembed', 'tomlkit', 'keyring', 'pydantic') "
                "or name in ('thunderbird_mcp.policy', 'thunderbird_mcp.index', 'thunderbird_mcp.server')))")
        output = subprocess.run([sys.executable, "-c", code], cwd=PROJECT, capture_output=True, text=True,
                                check=True).stdout
        self.assertEqual(output.strip(), "[]")

    def test_host_program_refuses_a_terminal_and_other_addons(self):
        with patch.object(sys, "stderr"):
            self.assertEqual(bridge_host.main(["/manifest.json", "someone-else@example.invalid"]), 2)
            with patch.object(bridge_host.sys, "stdin", Mock(isatty=lambda: True)):
                self.assertEqual(bridge_host.main(["/manifest.json", bridge.ADDON_ID]), 2)
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())


def _addon_handler(calls: list):
    """A fake Thunderbird with two accounts, one message in each."""
    accounts = [
        {"account_id": "account1", "name": "Work", "type": "imap",
         "identities": [{"identity_id": "id1", "email": "me@example.invalid", "name": "Me"}]},
        {"account_id": "account2", "name": "Home", "type": "imap",
         "identities": [{"identity_id": "id2", "email": "home@example.invalid", "name": "Me"}]},
    ]

    def handler(request):
        calls.append((request["op"], request["params"]))
        op, params = request["op"], request["params"]
        if op == "status":
            return {"session": SESSION, "thunderbird": {"name": "Thunderbird", "version": "140.7.1"},
                    "addon": {"id": bridge.ADDON_ID, "version": "0.1.0", "manifest_version": 3},
                    "capabilities": ["status", "search", "get_message", "compose"], "accounts": accounts}
        if op == "search":
            # Deliberately ignores the account filter, like a buggy add-on would.
            return {"session": SESSION, "messages": [_row(1, "account1"), _row(2, "account2")],
                    "matched": 2, "scanned": 10, "complete": True}
        if op == "get_message":
            if params["session"] != SESSION:
                return bridge.BridgeError("stale_reference", "search again")
            account = "account1" if params["message_id"] == 1 else "account2"
            return {"session": SESSION, "id": params["message_id"], "account_id": account, "folder": "/INBOX",
                    "headers": {"subject": "Synthetic"}, "read": False, "body": "synthetic body",
                    "body_format": "plain", "body_truncated": False, "attachments": [],
                    "read_state_unchanged": True}
        if op == "compose":
            owner = params.get("account_id") or "account2"
            return {"session": SESSION, "sent": False, "identity_id": "id1" if owner == "account1" else "id2",
                    "identity_account_id": owner, "to": params["to"], "cc": [], "bcc": [],
                    "subject": params.get("subject") or "", "window_open": not params["save_as_draft"],
                    "draft": _row(9, "account1", "Saved") if params["save_as_draft"] else None}
        return bridge.BridgeError("unknown_operation", "not implemented")

    return handler


class ToolTests(BridgeCase):
    def test_every_tool_reports_a_missing_bridge_without_raising(self):
        reference = bridge.make_reference("account1", SESSION, 1)
        for name, call in (("status", lambda: server.bridge_status()),
                           ("search", lambda: server.bridge_search("hello")),
                           ("get", lambda: server.bridge_get_message(reference)),
                           ("compose", lambda: server.bridge_compose(to=["a@example.invalid"], body="x")),
                           ("events", lambda: bridge.folder_events())):
            with self.subTest(tool=name):
                result = call()
                self.assertIs(result["connected"], False)
                self.assertEqual(result["error"], "bridge_not_connected")
                self.assertEqual(result["reason"], "no_endpoint")
                self.assertIn("thunderbird-mcp-setup --bridge --apply", " ".join(result["next_steps"]))
                self.assertNotIn("Traceback", json.dumps(result))
        self.assertEqual(server.bridge_search("hello")["results"], [])

    def test_status_search_and_read_round_trip(self):
        calls = []
        self.addon(_addon_handler(calls))
        status = server.bridge_status()
        self.assertTrue(status["connected"])
        self.assertEqual(status["thunderbird"]["version"], "140.7.1")
        self.assertEqual(status["addon"]["version"], "0.1.0")
        self.assertEqual([account["account_id"] for account in status["accounts"]], ["account1", "account2"])
        self.assertFalse(status["sends_mail"])

        found = server.bridge_search("synthetic", since="2026-12-01", until="2026-12-01", unread=True)
        self.assertEqual(found["count"], 2)
        params = calls[-1][1]
        self.assertIsNone(params["account_id"])
        self.assertEqual(params["to_ms"] - params["from_ms"], 24 * 3600 * 1000)
        self.assertIs(params["unread"], True)
        row = found["results"][0]
        self.assertEqual(row["reference"], f"thunderbird://bridge/account1/{SESSION}/1")
        self.assertEqual((row["account"], row["folder"], row["message_id"]),
                         ("account1", "/INBOX", "<m1@example.invalid>"))
        message = server.bridge_get_message(row["reference"])
        self.assertEqual(message["body"], "synthetic body")
        self.assertTrue(message["read_state_unchanged"])
        self.assertEqual(calls[-1][1]["expected_account_id"], "account1")
        stale = server.bridge_get_message("thunderbird://bridge/account1/oldsession/1")
        self.assertEqual((stale["connected"], stale["error"]), (True, "stale_reference"))

        for bad in ({"limit": 0}, {"limit": 101}, {"since": "yesterday"}, {"folder": "INBOX"},
                    {"query": "x" * 501}):
            with self.subTest(arguments=bad), self.assertRaises(ValueError):
                server.bridge_search(**bad)
        for bad in ("thunderbird://bridge/account1/s", "thunderbird://bridge/account1/s/abc",
                    "thunderbird://bridge//s/1"):
            with self.subTest(reference=bad), self.assertRaises(ValueError):
                bridge.parse_reference(bad)
        with self.assertRaises(ValueError):
            server.bridge_get_message(row["reference"], max_body_chars=50_001)

    def test_read_only_profile_cannot_compose_and_nothing_reaches_thunderbird(self):
        calls = []
        self.addon(_addon_handler(calls))
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"):
            with self.assertRaises(policy.PolicyError):
                server.bridge_compose(to=["a@example.invalid"], subject="s", body="b")
            with self.assertRaises(policy.PolicyError):
                bridge.compose(to=["a@example.invalid"], subject="s", body="b")  # not only at the tool wrapper
            self.assertEqual(calls, [])
            self.assertTrue(server.bridge_status()["connected"])
            self.assertEqual(server.bridge_search("x")["count"], 2)
            listed = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
            self.assertNotIn("bridge_compose", listed)
            self.assertLessEqual({"bridge_status", "bridge_search", "bridge_get_message"}, listed)
            with self.assertRaises(policy.PolicyError):
                asyncio.run(server.mcp.call_tool("bridge_compose", {"to": ["a@example.invalid"], "body": "b"}))
        self.assertEqual([op for op, _ in calls], ["status", "search"])

    def test_draft_only_profile_composes_for_review_and_never_requests_a_send(self):
        calls = []
        self.addon(_addon_handler(calls))
        with patch.dict(os.environ, TB_MCP_PROFILE="draft-only"):
            opened = server.bridge_compose(to=["Dana <dana@example.invalid>"], subject="Hello", body="Text")
            saved = server.bridge_compose(mode="reply", body="Thanks", save_as_draft=True,
                                          reference=bridge.make_reference("account1", SESSION, 1))
        self.assertEqual((opened["state"], opened["sent"], opened["window_open"]), ("open_for_review", False, True))
        self.assertEqual((saved["state"], saved["sent"], saved["window_open"]), ("saved_as_draft", False, False))
        self.assertEqual(saved["draft"]["reference"], f"thunderbird://bridge/account1/{SESSION}/9")
        self.assertEqual(calls[-1][1]["account_id"], "account1")  # replies come from the message's account
        self.assertEqual(calls[-1][1]["expected_account_id"], "account1")
        for _, params in calls:
            self.assertNotIn("send", json.dumps(params).lower())
        self.assertEqual({op for op, _ in calls}, {"compose"})
        for bad in ({"mode": "send"}, {"mode": "reply"}, {"mode": "new", "reference": "thunderbird://bridge/a/s/1"},
                    {"mode": "forward", "reference": bridge.make_reference("account1", SESSION, 1)},
                    {"to": ["a@example.invalid\r\nBcc: x@example.invalid"]}, {"subject": "a\nb"},
                    {"to": ["a@example.invalid"] * 101}, {"body": "x" * 200_001}):
            with self.subTest(arguments=bad), self.assertRaises(ValueError):
                server.bridge_compose(**bad)
        self.assertEqual(len(calls), 2)

    def test_account_restriction_is_applied_before_and_after_the_addon(self):
        calls = []
        self.addon(_addon_handler(calls))
        mine = bridge.make_reference("account1", SESSION, 1)
        theirs = bridge.make_reference("account2", SESSION, 2)
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1", TB_MCP_PROFILE="draft-only"):
            status = server.bridge_status()
            self.assertEqual([account["account_id"] for account in status["accounts"]], ["account1"])

            found = server.bridge_search("synthetic")  # the single permitted account is selected
            self.assertEqual(calls[-1][1]["account_id"], "account1")
            self.assertEqual([row["account"] for row in found["results"]], ["account1"])  # stray row dropped
            calls.clear()
            for refused in (lambda: server.bridge_search("x", account="account2"),
                            lambda: server.bridge_search("x", folder="account2://INBOX"),
                            lambda: server.bridge_get_message(theirs),
                            lambda: server.bridge_compose(mode="reply", reference=theirs, body="x"),
                            lambda: server.bridge_compose(to=["a@example.invalid"], body="x", account="account2"),
                            lambda: bridge.get_message(theirs)):
                with self.assertRaises(policy.PolicyError):
                    refused()
            self.assertEqual(calls, [])  # none of them reached the add-on

            self.assertEqual(server.bridge_get_message(mine)["body"], "synthetic body")
            # A reference forged to name the permitted account for another account's message.
            forged = bridge.make_reference("account1", SESSION, 2)
            with self.assertRaises(policy.PolicyError):
                server.bridge_get_message(forged)
            self.assertEqual(calls[-1][1]["expected_account_id"], "account1")

            composed = server.bridge_compose(to=["a@example.invalid"], body="x")
            self.assertEqual(composed["account"], "account1")
            self.assertTrue(calls[-1][1]["require_account_identity"])
            with patch.object(bridge, "call", return_value=({"identity_account_id": "account2"}, {})):
                with self.assertRaises(policy.PolicyError):
                    server.bridge_compose(to=["a@example.invalid"], body="x")
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1,account2"):
            with self.assertRaises(policy.PolicyError):
                server.bridge_search("x")  # several accounts permitted: one must be chosen
            self.assertEqual(server.bridge_search("x", account="account2")["count"], 1)
        with patch.dict(os.environ, TB_MCP_ACCOUNTS=""):
            with self.assertRaises(policy.PolicyError):
                server.bridge_status()

    def test_toolset_is_hidden_by_default_and_opt_in(self):
        tools = {"bridge_status", "bridge_search", "bridge_get_message", "bridge_compose"}
        self.assertEqual(policy.TOOLSETS["bridge"], tools)
        self.assertFalse(tools & policy.TOOLSETS["core"])
        self.assertEqual({policy.TOOL_CAPABILITIES[name] for name in tools - {"bridge_compose"}}, {"read"})
        self.assertEqual(policy.TOOL_CAPABILITIES["bridge_compose"], "draft")

        def listed(**environment):
            with patch.dict(os.environ, environment):
                return {tool.name for tool in asyncio.run(server.mcp.list_tools())}

        default = {"TB_MCP_PROFILE": server.MCP_DEFAULT_PROFILE, "TB_MCP_TOOLSETS": server.MCP_DEFAULT_TOOLSETS}
        self.assertFalse(tools & listed(**default))
        self.assertLessEqual(tools, listed(**{**default, "TB_MCP_TOOLSETS": "core,bridge"}))
        with patch.dict(os.environ, default), self.assertRaises(policy.PolicyError):
            asyncio.run(server.mcp.call_tool("bridge_status", {}))
        with patch.dict(os.environ, {**default, "TB_MCP_TOOLSETS": "core,bridge", "TB_MCP_TOOLS": "bridge_status"}):
            with self.assertRaises(policy.PolicyError):
                server.bridge_search("x")
            self.assertFalse(server.bridge_status()["connected"])

    def test_folder_events_map_to_index_folder_names_only_when_the_folder_exists(self):
        store = self.profile / "ImapMail/mail.example.invalid"
        (store / "INBOX.sbd").mkdir(parents=True)
        for name in ("INBOX", "INBOX.sbd/Projects"):
            (store / name).write_bytes(b"From - \n")
            (store / (name + ".msf")).write_bytes(b"")
        (self.profile / "prefs.js").write_text(
            'user_pref("mail.account.account1.server", "server1");\n'
            'user_pref("mail.server.server1.directory-rel", "[ProfD]ImapMail/mail.example.invalid");\n'
            'user_pref("mail.account.account2.server", "server2");\n', encoding="utf-8")
        self.assertEqual(bridge.index_folder("account1", "/INBOX"), "mail.example.invalid/INBOX")
        self.assertEqual(bridge.index_folder("account1", "/INBOX/Projects"), "mail.example.invalid/INBOX/Projects")
        for account, path in (("account1", "/Renamed On Server"), ("account1", "/../../etc"), ("account1", "/"),
                              ("account2", "/INBOX"), ("account9", "/INBOX"), (None, "/INBOX")):
            with self.subTest(account=account, path=path):
                self.assertIsNone(bridge.index_folder(account, path))

        addon = self.addon()
        for account, path, event in (("account1", "/INBOX", "new_mail"), ("account2", "/INBOX", "new_mail"),
                                     ("account1", "/Renamed On Server", "folder_info")):
            addon.send({"type": "event", "event": event,
                        "data": {"folder": {"account_id": account, "path": path, "special_use": []}, "count": 2}})
        deadline = time.monotonic() + 5
        while addon.host._seq < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        events = bridge.folder_events()
        self.assertEqual([(event["event"], event["account"], event["folder"], event["index_folder"])
                          for event in events["events"]],
                         [("new_mail", "account1", "/INBOX", "mail.example.invalid/INBOX"),
                          ("new_mail", "account2", "/INBOX", None),
                          ("folder_info", "account1", "/Renamed On Server", None)])
        self.assertEqual(events["events"][0]["count"], 2)
        self.assertEqual(bridge.folder_events(after=events["next_after"], session=events["session"])["events"], [])
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"):
            self.assertEqual({event["account"] for event in bridge.folder_events()["events"]}, {"account1"})
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only", TB_MCP_TOOLS="search_email"):
            with self.assertRaises(policy.PolicyError):
                bridge.folder_events()


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="tbb-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.manifest = self.home / ".mozilla/native-messaging-hosts" / (bridge.HOST_NAME + ".json")
        self.host = self.home / ".local/bin/thunderbird-mcp-bridge-host"

    def plan(self, action):
        return setup.build_plan(project=PROJECT, home=self.home, clients=[], python=Path(sys.executable),
                                bridge=action)

    @unittest.skipUnless(sys.platform == "linux", "Bridge setup is implemented for Linux")
    def test_bridge_is_opt_in_previewed_installed_and_removed(self):
        bridge_kinds = ("bridge-host", "native-messaging-manifest")
        ordinary = self.plan(None)
        self.assertFalse([item for item in ordinary["report"]["files"] if item["kind"] in bridge_kinds])

        plan = self.plan("install")
        kinds = {item["kind"]: item for item in plan["report"]["files"]}
        self.assertEqual(kinds["native-messaging-manifest"]["path"], str(self.manifest))
        self.assertTrue(kinds["bridge-host"]["changed"])
        self.assertFalse(self.manifest.exists())  # planning writes nothing
        self.assertIn("addon", " ".join(plan["report"]["notes"]))
        setup.apply_plan(plan)
        manifest = json.loads(self.manifest.read_text())
        self.assertEqual(manifest, {"name": bridge.HOST_NAME, "description": manifest["description"],
                                    "path": str(self.host), "type": "stdio",
                                    "allowed_extensions": [bridge.ADDON_ID]})
        self.assertRegex(bridge.HOST_NAME, r"^\w+(\.\w+)*$")
        self.assertTrue(os.access(self.host, os.X_OK))
        self.assertIn("thunderbird_mcp.bridge_host", self.host.read_text())
        self.assertFalse([item for item in self.plan("install")["report"]["files"]
                          if item["kind"] in bridge_kinds and item["changed"]])  # idempotent

        removal = self.plan("remove")
        self.assertEqual({item["kind"] for item in removal["report"]["files"] if item.get("remove")},
                         {"native-messaging-manifest", "bridge-host"})
        self.assertTrue(self.manifest.exists())  # still only a preview
        report = setup.apply_plan(removal)
        self.assertFalse(self.manifest.exists())
        self.assertFalse(self.host.exists())
        self.assertEqual(len([path for path in report["backups"] if bridge.HOST_NAME in path
                              or "bridge-host" in path]), 2)
        self.assertTrue((self.home / ".local/bin/thunderbird-mcp").exists())  # ordinary commands stay
        self.assertEqual(self.plan("remove")["report"]["change_count"], 0)

    @unittest.skipUnless(sys.platform == "linux", "Bridge setup is implemented for Linux")
    def test_command_line_previews_by_default(self):
        arguments = ["--home", str(self.home), "--project", str(PROJECT), "--python", sys.executable,
                     "--clients", "none", "--no-index"]
        with patch("builtins.print") as printed:
            self.assertEqual(setup.main([*arguments, "--bridge"]), 0)
        report = json.loads(printed.call_args.args[0])
        self.assertFalse(report["applied"])
        self.assertIn(str(self.manifest), [item["path"] for item in report["files"]])
        self.assertFalse(self.manifest.exists())
        with patch("builtins.print"):
            self.assertEqual(setup.main([*arguments, "--bridge", "--apply"]), 0)
        self.assertTrue(self.manifest.exists())
        with patch("builtins.print"), patch.object(sys, "stderr"), self.assertRaises(SystemExit):
            setup.main([*arguments, "--bridge", "--remove-bridge"])

    def test_other_systems_are_refused_instead_of_guessed(self):
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform), patch.object(setup.sys, "platform", platform):
                with self.assertRaisesRegex(ValueError, "Linux only"):
                    setup.build_plan(project=PROJECT, home=self.home, clients=[],
                                     python=Path(sys.executable), bridge="install")
        with self.assertRaises(ValueError):
            self.plan("upgrade")


class AddonPackageTests(unittest.TestCase):
    """Static guards for the rules the add-on must keep."""

    def setUp(self):
        self.addon = PROJECT / "addon"
        self.manifest = json.loads((self.addon / "manifest.json").read_text(encoding="utf-8"))
        self.scripts = {path.name: path.read_text(encoding="utf-8") for path in self.addon.glob("*.js")}

    def test_manifest_uses_only_official_apis_and_cannot_send(self):
        self.assertEqual(self.manifest["manifest_version"], 3)
        self.assertNotIn("experiment_apis", self.manifest)
        permissions = set(self.manifest["permissions"])
        self.assertEqual(permissions, {"accountsRead", "messagesRead", "compose", "compose.save",
                                       "nativeMessaging", "alarms"})
        self.assertFalse(self.manifest.get("optional_permissions"))
        self.assertFalse(self.manifest.get("host_permissions"))
        gecko = self.manifest["browser_specific_settings"]["gecko"]
        self.assertEqual(gecko["id"], bridge.ADDON_ID)
        self.assertEqual(gecko["strict_min_version"], "128.0")
        self.assertEqual(set(self.manifest["background"]["scripts"]), set(self.scripts))
        self.assertEqual({path.name for path in self.addon.iterdir()}, {"manifest.json", *self.scripts})

    def test_scripts_match_the_python_side_and_have_no_send_or_network_path(self):
        source = "\n".join(self.scripts.values())
        source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
        source = re.sub(r"^\s*//.*$", "", source, flags=re.M)
        self.assertIn(f'const HOST = "{bridge.HOST_NAME}";', source)
        self.assertIn(f"const PROTOCOL = {bridge.PROTOCOL};", source)
        for forbidden in ("sendMessage", "compose.send", "fetch(", "XMLHttpRequest", "WebSocket",
                          "eval(", "messages.delete", "messages.move", "messages.update", "ChromeUtils",
                          "Services."):
            self.assertNotIn(forbidden, source, forbidden)
        self.assertRegex(source, r"OPERATIONS = Object\.freeze\(\{\s*status: opStatus,\s*search: opSearch,"
                                 r"\s*get_message: opGetMessage,\s*compose: opCompose,\s*\}\)")


if __name__ == "__main__":
    unittest.main()
