"""Add-on bridge tests with a fake add-on speaking the native-messaging protocol.

No Thunderbird, profile or network is involved: the fake peer is a thread on
the other end of two pipes, and every endpoint lives in a temporary directory.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
import secrets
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
LINUX = sys.platform.startswith("linux")
ADDON_INFO = {"session": SESSION, "addon_version": "0.1.0", "protocol": 1,
              "thunderbird": {"name": "Thunderbird", "version": "140.7.1"}}


def _row(number: int, account: str = "account1", subject: str = "Synthetic") -> dict:
    return {"id": number, "date": "2026-12-01T10:00:00.000Z", "from": "Alice <alice@example.invalid>",
            "to": ["bob@example.invalid"], "cc": [], "subject": subject,
            "message_id": f"<m{number}@example.invalid>", "read": False, "flagged": False, "tags": [],
            "size": 100, "folder": {"folder_id": f"{account}://INBOX", "account_id": account,
                                    "path": "/INBOX", "name": "Inbox", "special_use": ["inbox"]}}


def _wait(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class FakeAddon:
    """The add-on's end of the pipes Thunderbird would give the native host."""

    def __init__(self, directory: Path, handler=None, drain: bool = True):
        to_host_read, to_host_write = os.pipe()
        from_host_read, from_host_write = os.pipe()
        self._write = os.fdopen(to_host_write, "wb", buffering=0)
        self._read = os.fdopen(from_host_read, "rb")
        self._drain = drain
        self.requests: list[dict] = []
        self.handler = handler or (lambda request: {"echo": request["params"]})
        self.host = bridge_host.Host(os.fdopen(to_host_read, "rb"), os.fdopen(from_host_write, "wb"), directory)
        self.host.start()
        self.served = threading.Thread(target=self.host.serve, daemon=True)
        self.served.start()
        self._reader = threading.Thread(target=self._loop if drain else lambda: None, daemon=True)
        self._reader.start()

    def send(self, message: dict) -> None:
        self._write.write(bridge.encode_frame(message, byteorder=sys.byteorder))

    def hello(self) -> None:
        self.send({"type": "hello", **ADDON_INFO})
        _wait(lambda: self.host._addon is not None)

    def event(self, account: str | None, path: str = "/INBOX", event: str = "new_mail", **extra) -> None:
        self.send({"type": "event", "event": event,
                   "data": {"folder": {"account_id": account, "path": path, "special_use": []}, **extra}})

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
        if not self._drain:
            self._read.close()  # releases a host writer blocked on the full pipe
        self.served.join(timeout=5)
        if not self.served.is_alive():
            # The session is over: release the pipe ends the host was given.
            for stream in (self.host._out, self.host._in):
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
            self._reader.join(timeout=2)
            if not self._reader.is_alive() and not self._read.closed:
                self._read.close()


class FakeHost:
    """A listener published in the bridge directory, scripted by the test.

    It stands in for whatever answers at an advertised endpoint: an impostor
    that does not hold the token, or a host that authenticates and then
    misbehaves.
    """

    def __init__(self, directory: Path, behave, token: str | None = None):
        self.token = token or secrets.token_hex(32)
        self.received = bytearray()
        self.name = f"s-{secrets.token_hex(8)}.sock"
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(directory / self.name))
        self.server.listen(4)
        descriptor = os.open(directory / bridge.ENDPOINT_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"protocol": bridge.PROTOCOL, "socket": self.name, "token": self.token,
                       "pid": os.getpid(), "session": "fakehost"}, stream)
        self._behave = behave
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection: socket.socket) -> None:
        try:
            self._behave(self, connection)
        except (OSError, bridge.ProtocolError, TypeError):
            pass
        finally:
            connection.close()

    def read(self, connection: socket.socket) -> dict:
        """Read one frame, keeping every byte the client sent for inspection."""
        def recv(size):
            chunk = connection.recv(size)
            self.received.extend(chunk)
            return chunk
        return bridge.read_frame(recv)

    def authenticate(self, connection: socket.socket) -> dict:
        """The real host's side of the handshake; returns the client's request."""
        connection.settimeout(5)
        hello = self.read(connection)
        nonce = secrets.token_hex(32)
        connection.sendall(bridge.encode_frame({
            "type": "challenge", "nonce": nonce, "proof": bridge.proof(self.token, "host", hello["nonce"], nonce)}))
        self.read(connection)
        connection.sendall(bridge.encode_frame({"type": "hello", "ok": True, "protocol": bridge.PROTOCOL,
                                                "host_session": "fakehost", "addon": ADDON_INFO}))
        return self.read(connection)

    def close(self) -> None:
        self.server.close()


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

    def addon(self, handler=None, hello=True, drain=True, directory=None) -> FakeAddon:
        addon = FakeAddon(directory or self.directory, handler, drain)
        self.addCleanup(addon.disconnect)
        if hello:
            addon.hello()
        return addon

    def fake_host(self, behave, token=None) -> FakeHost:
        host = FakeHost(self.directory, behave, token)
        self.addCleanup(host.close)
        return host

    def private_dir(self, prefix: str) -> Path:
        path = Path(tempfile.mkdtemp(prefix=prefix))
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def endpoint(self) -> dict:
        return json.loads((self.directory / bridge.ENDPOINT_FILE).read_text())

    def connect(self) -> bridge.Channel:
        """A raw client connection that bypasses the client's own checks."""
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(connection.close)
        connection.connect(str(self.directory / self.endpoint()["socket"]))
        return bridge.Channel(connection, time.monotonic() + 5)

    def login(self, token: str | None = None) -> bridge.Channel:
        channel = self.connect()
        nonce = secrets.token_hex(32)
        channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": nonce})
        challenge = channel.receive()
        channel.send({"type": "auth", "proof": bridge.proof(token or self.endpoint()["token"], "client",
                                                            nonce, challenge["nonce"])})
        self.assertTrue(channel.receive()["ok"])
        return channel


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

    def test_proofs_depend_on_token_role_and_both_nonces(self):
        base = bridge.proof("token", "host", "a" * 32, "b" * 32)
        for other in (("other", "host", "a" * 32, "b" * 32), ("token", "client", "a" * 32, "b" * 32),
                      ("token", "host", "c" * 32, "b" * 32), ("token", "host", "a" * 32, "c" * 32),
                      ("token", "host", "b" * 32, "a" * 32)):
            self.assertNotEqual(bridge.proof(*other), base)
        self.assertEqual(len(base), 64)


@unittest.skipUnless(LINUX, "The bridge is implemented for Linux")
class TransportTests(BridgeCase):
    """Where the endpoint lives and whether it can be trusted."""

    def test_only_a_unix_socket_is_ever_used(self):
        for module in (bridge, bridge_host):
            source = Path(module.__file__).read_text(encoding="utf-8")
            for forbidden in ("AF_INET", "127.0.0.1", "os.kill", "win32"):
                self.assertNotIn(forbidden, source, f"{forbidden} in {module.__name__}")
        self.addon()
        endpoint = self.endpoint()
        self.assertEqual(set(endpoint), {"protocol", "socket", "token", "pid", "session", "started"})
        self.assertTrue(stat.S_ISSOCK((self.directory / endpoint["socket"]).stat().st_mode))
        self.assertEqual(bridge.call("ping", {"a": 1})[0], {"echo": {"a": 1}})
        # A long directory path used to switch silently to a TCP port. The socket
        # is now addressed through the open directory, whatever its path length.
        deep = self.directory / ("d" * 70) / ("e" * 70)
        self.assertGreater(len(str(deep)), 108)
        self.addon(directory=deep)
        self.assertEqual(set(json.loads((deep / bridge.ENDPOINT_FILE).read_text())), set(endpoint))
        self.assertEqual(bridge.call("ping", {"deep": True}, directory=deep)[0], {"echo": {"deep": True}})

    def test_endpoints_naming_another_transport_or_location_are_ignored(self):
        addon = self.addon()
        good = self.endpoint()
        for bad in ({**good, "protocol": 1, "transport": "tcp", "port": 9}, {**good, "socket": "../s-00000000.sock"},
                    {**good, "socket": "/tmp/s-0000000000000000.sock"}, {**good, "token": "short"},
                    {key: value for key, value in good.items() if key != "socket"}):
            with self.subTest(endpoint=bad):
                (self.directory / bridge.ENDPOINT_FILE).write_text(json.dumps(bad))
                with self.assertRaises(bridge.NotConnected) as caught:
                    bridge.call("ping")
                self.assertEqual(caught.exception.code, "no_endpoint")
        self.assertEqual(addon.requests, [])

    def test_runtime_directory_candidates_and_requirement(self):
        uid_dir = Path(f"/run/user/{os.getuid()}")
        os.environ.pop("TB_MCP_BRIDGE_DIR")
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/somewhere/else"}):
            self.assertEqual(bridge.runtime_bases(), [Path("/somewhere/else"), uid_dir])
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(uid_dir) + "/"}):
            self.assertEqual(bridge.runtime_bases(), [uid_dir])
        os.environ.pop("XDG_RUNTIME_DIR", None)
        self.assertEqual(bridge.runtime_bases(), [uid_dir])

        xdg, run = self.private_dir("tbb-xdg-"), self.private_dir("tbb-run-")
        with patch.object(bridge, "runtime_bases", return_value=[xdg, run]):
            self.assertEqual(bridge.runtime_dirs(), [xdg / "thunderbird-mcp/bridge", run / "thunderbird-mcp/bridge"])
            os.chmod(xdg, 0o750)  # not private: skipped, never trusted
            self.assertEqual(bridge.runtime_dirs(), [run / "thunderbird-mcp/bridge"])
            os.chmod(run, 0o701)
            self.assertEqual(bridge.runtime_dirs(), [])  # no state-directory fallback any more
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("ping")
            self.assertEqual(caught.exception.code, "no_runtime_dir")
            self.assertIn("private per-user runtime directory", caught.exception.message)
            status = bridge.status()
            self.assertEqual((status["reason"], status["searched"]), ("no_runtime_dir", [str(xdg), str(run)]))
            self.assertIn("XDG_RUNTIME_DIR", status["detail"])
            with self.assertRaisesRegex(RuntimeError, "private per-user runtime directory"):
                bridge_host.Host(Mock(), Mock(), bridge.runtime_dirs()).start()
            self.assertEqual(sorted(path.name for path in (*xdg.iterdir(), *run.iterdir())), [])
        with patch.object(bridge, "runtime_bases", return_value=[Path("relative/path")]):
            self.assertEqual(bridge.runtime_dirs(), [])
        os.environ["TB_MCP_BRIDGE_DIR"] = str(self.directory)
        self.assertEqual(bridge.runtime_dirs(), [self.directory])

    def test_client_looks_in_each_runtime_directory_the_host_may_have_used(self):
        """Thunderbird and the MCP client may see different XDG_RUNTIME_DIR values."""
        xdg, run = self.private_dir("tbb-xdg-"), self.private_dir("tbb-run-")
        os.environ.pop("TB_MCP_BRIDGE_DIR")
        # The host saw no XDG_RUNTIME_DIR, so only /run/user/<uid> qualified for it.
        with patch.object(bridge, "runtime_bases", return_value=[run]):
            self.addon(directory=bridge.runtime_dirs()[0])
        with patch.object(bridge, "runtime_bases", return_value=[xdg, run]):
            self.assertEqual(bridge.call("ping", {"n": 1})[0], {"echo": {"n": 1}})
            (xdg / "thunderbird-mcp/bridge").mkdir(parents=True, mode=0o700)  # an empty first candidate
            os.chmod(xdg / "thunderbird-mcp", 0o700)
            self.assertEqual(bridge.call("ping", {"n": 2})[0], {"echo": {"n": 2}})
        with patch.object(bridge, "runtime_bases", return_value=[xdg]):
            status = bridge.status()
        self.assertEqual((status["reason"], status["searched"]), ("no_endpoint", [str(xdg / "thunderbird-mcp/bridge")]))
        self.assertNotIn("detail", status)

    def test_host_program_publishes_in_the_runtime_directory_and_cleans_up(self):
        """The entry point as Thunderbird starts it: manifest path and add-on ID."""
        runtime = Path(tempfile.mkdtemp(prefix="tbb-run-"))
        home = Path(tempfile.mkdtemp(prefix="tbb-home-"))
        self.addCleanup(shutil.rmtree, runtime, ignore_errors=True)
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        environment = {**os.environ, "XDG_RUNTIME_DIR": str(runtime), "HOME": str(home)}
        del environment["TB_MCP_BRIDGE_DIR"]
        process = subprocess.Popen(
            [sys.executable, "-m", "thunderbird_mcp.bridge_host", "/manifest.json", bridge.ADDON_ID],
            cwd=PROJECT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL)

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
        process.stdin.write(bridge.encode_frame({"type": "hello", **ADDON_INFO}, byteorder=sys.byteorder))
        process.stdin.flush()
        published = runtime / "thunderbird-mcp/bridge"
        with patch.dict(os.environ, environment, clear=True):
            deadline = time.monotonic() + 20
            while True:
                try:
                    result, hello = bridge.call("search", {"query": "café"})
                    break
                except bridge.NotConnected:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            self.assertEqual(result, {"op": "search", "params": {"query": "café"}})
            self.assertEqual(hello["addon"]["session"], SESSION)
            self.assertEqual(stat.S_IMODE(published.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(published.parent.stat().st_mode), 0o700)
            self.assertTrue((published / bridge.ENDPOINT_FILE).is_file())
            self.assertFalse((home / ".local").exists())  # there is no fallback under the home directory
            process.stdin.close()  # Thunderbird closing the port
            self.assertEqual(process.wait(10), 0)
            self.assertEqual([path.name for path in published.iterdir()], [bridge_host.LOCK_FILE])
            with self.assertRaises(bridge.NotConnected):
                bridge.call("search")

    def test_endpoint_is_private_and_loose_permissions_are_refused(self):
        addon = self.addon()
        endpoint_file = self.directory / bridge.ENDPOINT_FILE
        endpoint = self.endpoint()
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(endpoint_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.directory / endpoint["socket"]).stat().st_mode) & 0o077, 0)
        self.assertEqual(len(endpoint["token"]), 64)
        self.assertNotEqual(endpoint["token"], addon.host.session)
        self.assertEqual(bridge.call("anything", {"n": 1})[0], {"echo": {"n": 1}})
        os.chmod(endpoint_file, 0o644)
        with self.assertRaises(bridge.NotConnected):
            bridge.call("anything")
        os.chmod(endpoint_file, 0o600)
        os.chmod(self.directory, 0o755)
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("anything")
        self.assertEqual(caught.exception.code, "untrusted_directory")
        os.chmod(self.directory, 0o700)
        link = self.directory.with_name(self.directory.name + "-link")
        link.symlink_to(self.directory)
        self.addCleanup(link.unlink)
        self.assertIsNone(bridge.read_endpoint(link))
        with self.assertRaises(bridge.NotConnected):
            bridge.call("anything", directory=link)
        # The endpoint file itself must not be a link to something else either.
        endpoint_file.rename(self.directory / "real.json")
        endpoint_file.symlink_to(self.directory / "real.json")
        with self.assertRaises(bridge.NotConnected):
            bridge.call("anything")

    def test_directory_another_user_could_redirect_is_refused(self):
        parent = Path(tempfile.mkdtemp(prefix="tbb-parent-"))
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        target = parent / "bridge"
        os.chmod(parent, 0o700)
        addon = self.addon(directory=target)
        self.assertEqual(bridge.call("ping", directory=target)[0], {"echo": {}})
        self.assertTrue(bridge.path_is_trusted(target))

        os.chmod(parent, 0o777)  # anyone may rename the bridge directory away
        self.assertFalse(bridge.path_is_trusted(target))
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("ping", directory=target)
        self.assertEqual(caught.exception.code, "untrusted_directory")
        self.assertIsNone(bridge.read_endpoint(target))
        with self.assertRaisesRegex(RuntimeError, "redirect"):
            bridge_host.Host(Mock(), Mock(), target).start()
        self.assertEqual(len(addon.requests), 1)

        self.assertTrue(bridge.path_is_trusted(self.directory))  # under /tmp: sticky and root's
        os.chmod(parent, 0o1777)  # sticky but not root's: its owner is not root
        self.assertFalse(bridge.path_is_trusted(target))
        os.chmod(parent, 0o770)  # group-writable, even if the group looks like the user's own
        self.assertFalse(bridge.path_is_trusted(target))
        os.chmod(parent, 0o700)
        if shutil.which("setfacl") and subprocess.run(
                ["setfacl", "-m", "u:65534:rwx", str(parent)], capture_output=True).returncode == 0:
            # With an ACL the group bits hold the mask: another user can write here.
            self.assertTrue(parent.stat().st_mode & 0o020)
            self.assertFalse(bridge.path_is_trusted(target))
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("ping", directory=target)
            self.assertEqual(caught.exception.code, "untrusted_directory")
            subprocess.run(["setfacl", "-b", str(parent)], check=True)

        os.chmod(parent, 0o700)
        loose = Path(tempfile.mkdtemp(prefix="tbb-loose-"))
        self.addCleanup(shutil.rmtree, loose, ignore_errors=True)
        os.chmod(loose, 0o777)
        (loose / "elsewhere").mkdir(mode=0o700)
        via_link = parent / "via-link"
        via_link.symlink_to(loose / "elsewhere")  # a link leading through a directory open to others
        self.assertFalse(bridge.path_is_trusted(via_link / "bridge"))
        self.assertFalse(bridge.path_is_trusted(parent / "missing" / "bridge"))

    def test_what_was_checked_is_what_is_used_when_the_path_is_swapped(self):
        self.addon()
        token = self.endpoint()["token"]
        moved = self.directory.with_name(self.directory.name + "-moved")
        self.addCleanup(shutil.rmtree, moved, ignore_errors=True)
        impostor = {}
        real_read = bridge.read_endpoint_at

        def swap_then_read(descriptor):
            # Between the checks on the directory and the read of its endpoint,
            # the path starts naming a different directory with its own endpoint.
            if not impostor:
                self.directory.rename(moved)
                self.directory.mkdir(mode=0o700)
                impostor["host"] = self.fake_host(lambda host, connection: host.read(connection), token="f" * 64)
            return real_read(descriptor)

        with patch.object(bridge, "read_endpoint_at", swap_then_read):
            result, hello = bridge.call("ping", {"n": 7})
        self.assertEqual(result, {"echo": {"n": 7}})  # answered by the directory that was checked
        self.assertNotEqual(hello["host_session"], "fakehost")
        self.assertEqual(impostor["host"].received, b"")
        self.assertNotEqual(self.endpoint()["token"], token)  # the path does name the other one now

    def test_dead_sockets_are_removed_but_nothing_else(self):
        live = self.addon()
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(str(self.directory / "s-00000000deadbeef.sock"))
        dead.close()  # bound, never listening: what a killed host leaves behind
        (self.directory / "s-1111111111111111.sock").write_text("a regular file with a socket's name")
        (self.directory / "notes.txt").write_text("unrelated")
        elsewhere = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        elsewhere.bind(str(self.profile / "target.sock"))
        elsewhere.close()
        (self.directory / "s-2222222222222222.sock").symlink_to(self.profile / "target.sock")
        newer = self.addon()
        names = {path.name for path in self.directory.iterdir()}
        self.assertNotIn("s-00000000deadbeef.sock", names)
        self.assertLessEqual({"s-1111111111111111.sock", "s-2222222222222222.sock", "notes.txt",
                              live.host._socket_name, newer.host._socket_name}, names)
        self.assertTrue((self.profile / "target.sock").exists())
        self.assertEqual(self.endpoint()["session"], newer.host.session)
        self.assertEqual(bridge.call("ping")[0], {"echo": {}})


@unittest.skipUnless(LINUX, "The bridge is implemented for Linux")
class AuthenticationTests(BridgeCase):
    def test_token_is_never_sent_and_an_impostor_gets_no_session(self):
        """A stale endpoint whose address someone else now answers."""
        def legacy(host, connection):  # accepts whatever arrives and claims success
            host.read(connection)
            connection.sendall(bridge.encode_frame({"type": "hello", "ok": True, "protocol": bridge.PROTOCOL,
                                                    "addon": ADDON_INFO}))
            host.read(connection)

        def wrong_proof(host, connection):
            hello = host.read(connection)
            nonce = secrets.token_hex(32)
            connection.sendall(bridge.encode_frame({
                "type": "challenge", "nonce": nonce,
                "proof": bridge.proof("0" * 64, "host", hello["nonce"], nonce)}))
            host.read(connection)

        def reflect(host, connection):  # hopes the client's own material is accepted back
            hello = host.read(connection)
            connection.sendall(bridge.encode_frame({"type": "challenge", "nonce": hello["nonce"],
                                                    "proof": hello["nonce"]}))
            host.read(connection)

        for behave in (legacy, wrong_proof, reflect):
            with self.subTest(impostor=behave.__name__):
                host = self.fake_host(behave)
                with self.assertRaises(bridge.NotConnected) as caught:
                    bridge.call("compose", {"to": ["dana@example.invalid"], "subject": "Private subject",
                                            "body": "Private body"})
                self.assertEqual(caught.exception.code, "untrusted_endpoint")
                _wait(lambda host=host: len(host.received) > 0)
                seen = bytes(host.received)
                self.assertNotIn(host.token.encode(), seen)
                for private in (b"Private", b"dana@", b"compose", b"auth"):
                    self.assertNotIn(private, seen)
                # All the impostor ever learns is one random nonce.
                self.assertEqual(set(json.loads(seen[4:])), {"type", "protocol", "nonce"})
                result = server.bridge_status()
                self.assertEqual((result["connected"], result["error"]), (False, "bridge_not_connected"))
                host.close()

    def test_host_proves_itself_and_requires_the_clients_proof(self):
        addon = self.addon()
        token = self.endpoint()["token"]
        channel = self.connect()
        nonce = secrets.token_hex(32)
        channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": nonce})
        challenge = channel.receive()
        self.assertEqual(challenge["proof"], bridge.proof(token, "host", nonce, challenge["nonce"]))
        self.assertNotIn(token, json.dumps(challenge))
        # The host's own proof replayed as the client's is not accepted.
        channel.send({"type": "auth", "proof": challenge["proof"]})
        self.assertEqual(channel.receive(), {"type": "hello", "ok": False, "error": "unauthorized"})

        for attempt in ({"type": "hello", "protocol": bridge.PROTOCOL, "token": token},  # the old handshake
                        {"type": "hello", "protocol": 1, "nonce": nonce},
                        {"type": "hello", "protocol": bridge.PROTOCOL, "nonce": "short"},
                        {"type": "request", "id": "a", "op": "status", "params": {}}):
            with self.subTest(first_frame=attempt):
                channel = self.connect()
                channel.send(attempt)
                self.assertEqual(channel.receive(), {"type": "hello", "ok": False, "error": "unauthorized"})
        for proof in ("", "0" * 64, bridge.proof("0" * 64, "client", nonce, "x" * 64)):
            with self.subTest(proof=proof):
                channel = self.connect()
                channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": nonce})
                channel.receive()
                channel.send({"type": "auth", "proof": proof})
                self.assertEqual(channel.receive(), {"type": "hello", "ok": False, "error": "unauthorized"})
        self.assertEqual(addon.requests, [])

        channel = self.login()
        channel.send({"type": "request", "id": "a", "op": "ping", "params": {"n": 1}})
        self.assertEqual(channel.receive()["result"], {"echo": {"n": 1}})
        with patch.object(bridge, "read_endpoint_at", return_value={**self.endpoint(), "token": "f" * 64}):
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("status")
        self.assertEqual(caught.exception.code, "untrusted_endpoint")

    def test_both_sides_require_the_peer_to_be_the_same_user(self):
        addon = self.addon()
        self.assertEqual(bridge.call("ping")[0], {"echo": {}})
        with patch.object(bridge, "peer_uid", return_value=os.getuid() + 1):
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("ping")
            self.assertEqual(caught.exception.code, "untrusted_endpoint")
            channel = self.connect()  # a raw client that skips its own check
            channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": secrets.token_hex(32)})
            self.assertEqual(channel.receive(), {"type": "hello", "ok": False, "error": "unauthorized"})
        with patch.object(bridge, "peer_uid", return_value=None):
            with self.assertRaises(bridge.NotConnected):
                bridge.call("ping")
        self.assertEqual(len(addon.requests), 1)
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(connection.close)
        connection.connect(str(self.directory / self.endpoint()["socket"]))
        self.assertEqual(bridge.peer_uid(connection), os.getuid())


@unittest.skipUnless(LINUX, "The bridge is implemented for Linux")
class HostTests(BridgeCase):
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
        _wait(lambda: len(results) >= 2)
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
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(addon.host._pending, {})
        addon.send({"type": "response", "id": addon.requests[0]["id"], "ok": True, "result": {"late": True}})
        addon.send({"type": "response", "id": "never-issued", "ok": True, "result": {}})
        self.assertEqual(bridge.call("quick")[0], {"fine": True})  # the session survives a slow Thunderbird

    def test_handshake_has_one_deadline_and_a_small_frame_limit(self):
        self.addon()
        with patch.object(bridge_host, "HELLO_TIMEOUT", 1.0):
            # Eight clients, one for every slot, each sending a byte now and then.
            frame = bridge.encode_frame({"type": "hello", "protocol": bridge.PROTOCOL,
                                         "nonce": secrets.token_hex(32)})
            channels = [self.connect() for _ in range(bridge_host.MAX_CLIENTS)]
            started = time.monotonic()
            for position in range(4):
                for channel in channels:
                    try:
                        channel.connection.sendall(frame[position:position + 1])
                    except OSError:
                        pass  # already dropped by the host
                time.sleep(0.4)  # each gap is well inside a per-read timeout
            for channel in channels:
                channel.connection.settimeout(3)
                try:
                    dropped = channel.connection.recv(4096) == b""
                except socket.timeout:
                    dropped = False  # still held open: the slot is being occupied
                except OSError:
                    dropped = True  # reset by the host
                self.assertTrue(dropped)
            self.assertLess(time.monotonic() - started, 4)
            self.assertEqual(bridge.call("ping")[0], {"echo": {}})  # the slots are free again
        # Before authentication only a small frame is read at all.
        channel = self.connect()
        channel.connection.sendall((bridge.HANDSHAKE_FRAME + 1).to_bytes(4, "big"))
        self.assertEqual(channel.receive(), {"type": "error", "error": "frame_too_large"})
        channel = self.connect()
        nonce = secrets.token_hex(32)
        channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": nonce})
        channel.receive()
        channel.connection.sendall((bridge.HANDSHAKE_FRAME + 1).to_bytes(4, "big"))
        self.assertEqual(channel.receive(), {"type": "error", "error": "frame_too_large"})

    def test_call_never_outlasts_its_timeout_whatever_the_peer_sends(self):
        def noise(host, connection):  # authenticates, then answers other requests forever
            host.authenticate(connection)
            while True:
                connection.sendall(bridge.encode_frame({"type": "response", "id": "someone-else", "ok": True}))
                time.sleep(0.2)

        def trickle(host, connection):  # authenticates, then sends the answer a byte at a time
            request = host.authenticate(connection)
            frame = bridge.encode_frame({"type": "response", "id": request["id"], "ok": True,
                                         "result": {"blob": "x" * 500}})
            for position in range(len(frame)):
                connection.sendall(frame[position:position + 1])
                time.sleep(0.2)

        def silent(host, connection):  # accepts and says nothing
            host.read(connection)
            time.sleep(30)

        for behave, code in ((noise, "timeout"), (trickle, "timeout")):
            with self.subTest(peer=behave.__name__):
                host = self.fake_host(behave)
                started = time.monotonic()
                with self.assertRaises(bridge.BridgeError) as caught:
                    bridge.call("search", timeout=1)
                self.assertEqual(caught.exception.code, code)
                self.assertLess(time.monotonic() - started, 1.5)
                host.close()
        host = self.fake_host(silent)
        started = time.monotonic()
        with patch.object(bridge, "HANDSHAKE_TIMEOUT", 1.0), self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("search", timeout=60)
        self.assertEqual(caught.exception.code, "untrusted_endpoint")
        self.assertLess(time.monotonic() - started, 1.5)
        host.close()

    def test_stalled_thunderbird_pipe_fails_requests_and_ends_the_session(self):
        addon = self.addon(drain=False)  # like a Thunderbird that stopped reading its pipe
        outcomes = {}

        def request(name, params, timeout):
            started = time.monotonic()
            try:
                bridge.call(name, params, timeout=timeout)
                outcomes[name] = ("answered", 0)
            except bridge.BridgeError as error:
                outcomes[name] = (error.code, time.monotonic() - started)

        # The first request fills the pipe; the others queue behind it.
        threads = [threading.Thread(target=request, args=("big", {"blob": "x" * 400_000}, 2))]
        threads += [threading.Thread(target=request, args=(f"small{number}", {}, 30)) for number in range(3)]
        threads[0].start()
        time.sleep(0.3)
        for thread in threads[1:]:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(outcomes["big"][0], "addon_stalled")
        self.assertLess(outcomes["big"][1], 2.5)
        for number in range(3):
            code, elapsed = outcomes[f"small{number}"]
            self.assertEqual(code, "addon_disconnected")  # failed with the session, not after 30 seconds
            self.assertLess(elapsed, 3)
        addon.served.join(5)
        self.assertFalse(addon.served.is_alive())
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())
        self.assertEqual(addon.host._pending, {})
        with self.assertRaises(bridge.NotConnected):
            bridge.call("small")

    def test_oversized_messages_are_refused_in_every_direction(self):
        # Sized to fit the add-on's frame but not the client's, whose request ID is longer.
        overhead = len(bridge.encode_frame({"type": "response", "id": "0" * 16, "ok": True,
                                            "result": {"blob": ""}})) - 4
        addon = self.addon(lambda request: {"blob": "x" * (bridge.MAX_FRAME - overhead - 8)}
                           if request["op"] == "big" else {"ok": True})
        # Client to host: the declared length alone ends the conversation.
        channel = self.login()
        channel.connection.sendall((bridge.MAX_FRAME + 1).to_bytes(4, "big") + b"{}")
        self.assertEqual(channel.receive(), {"type": "error", "error": "frame_too_large"})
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
        channel = self.login()
        for bad in ({"type": "request", "op": "status"}, {"type": "request", "id": 7, "op": "x"}):
            channel.send(bad)
            self.assertEqual(channel.receive()["error"]["code"], "invalid_request")

    def test_disconnect_withdraws_the_endpoint_and_fails_waiting_requests(self):
        addon = self.addon(lambda request: None)
        outcome = {}

        def waiting():
            started = time.monotonic()
            try:
                bridge.call("slow", timeout=20)
            except bridge.BridgeError as error:
                outcome.update(code=error.code, quick=time.monotonic() - started < 5)

        thread = threading.Thread(target=waiting)
        thread.start()
        _wait(lambda: addon.requests)
        socket_path = self.directory / self.endpoint()["socket"]
        addon.disconnect()
        thread.join(5)
        self.assertEqual(outcome, {"code": "addon_disconnected", "quick": True})
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())
        self.assertFalse(socket_path.exists())
        with self.assertRaises(bridge.NotConnected) as caught:
            bridge.call("status")
        self.assertEqual(caught.exception.code, "no_endpoint")

    def test_request_arriving_as_the_session_closes_fails_at_once(self):
        addon = self.addon(lambda request: None)
        channel = self.login()  # authenticated before the session ends
        addon.disconnect()
        started = time.monotonic()
        answer = addon.host._handle({"type": "request", "id": "late", "op": "search", "params": {},
                                     "timeout_ms": 30_000})
        self.assertEqual(answer["error"]["code"], "addon_disconnected")
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(addon.host._pending, {})
        del channel
        # Registration and closing share one lock, whichever comes first.
        for _ in range(20):
            racing = self.addon(lambda request: None)
            answers = []
            asker = threading.Thread(target=lambda host=racing.host, answers=answers: answers.append(host._handle(
                {"type": "request", "id": "r", "op": "search", "params": {}, "timeout_ms": 30_000})))
            started = time.monotonic()
            asker.start()
            racing.host.close()
            asker.join(5)
            self.assertFalse(asker.is_alive())
            self.assertEqual(answers[0]["error"]["code"], "addon_disconnected")
            self.assertLess(time.monotonic() - started, 2)

    def test_overlapping_sessions_never_withdraw_each_others_endpoint(self):
        old = self.addon()
        new = self.addon()
        old.disconnect()
        self.assertEqual(self.endpoint()["session"], new.host.session)
        self.assertEqual(bridge.call("ping", {"a": 1})[0], {"echo": {"a": 1}})

        # Publication and withdrawal take the same lock: while it is held
        # elsewhere, neither a closing host nor a starting one gets through.
        closing = self.addon()
        lock = os.open(self.directory / bridge_host.LOCK_FILE, os.O_RDWR)
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = {}
        closer = threading.Thread(target=closing.disconnect)
        starter = threading.Thread(target=lambda: started.update(addon=self.addon(hello=False)))
        try:
            closer.start()
            starter.start()
            time.sleep(0.4)
            still_published = (self.directory / bridge.ENDPOINT_FILE).exists() and self.endpoint()["session"]
            self.assertEqual(still_published, closing.host.session)
            self.assertNotIn("addon", started)
        finally:
            os.close(lock)
            closer.join(5)
            starter.join(5)
        self.assertEqual(self.endpoint()["session"], started["addon"].host.session)

        # Many overlaps: the endpoint always ends up describing the live host.
        current = started["addon"]
        for _ in range(25):
            leaving = threading.Thread(target=current.disconnect)
            leaving.start()
            current = self.addon(hello=False)
            leaving.join(5)
            self.assertEqual(self.endpoint()["session"], current.host.session)
        current.hello()
        self.assertEqual(bridge.call("ping")[0], {"echo": {}})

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

    def test_each_account_has_its_own_bounded_event_stream(self):
        with patch.object(bridge_host, "MAX_EVENTS_PER_ACCOUNT", 5), \
                patch.object(bridge_host, "MAX_EVENT_STREAMS", 3):
            addon = self.addon()
            for number in range(3):
                addon.event("account1", count=number)
            for number in range(8):
                addon.event("account2", count=number)
            addon.event(None, event="folder_info")  # e.g. a unified folder
            addon.event("account3")  # a fourth stream: over the limit, dropped
            addon.send({"type": "event", "event": "new_mail",
                        "data": {"folder": {"account_id": "account1"}, "blob": "x" * bridge_host.MAX_EVENT_BYTES}})
            self.assertTrue(_wait(lambda: addon.host._order == 12))
            time.sleep(0.05)
        self.assertEqual(set(addon.host._streams), {"account1", "account2", ""})

        one, _ = bridge.call("host.events", {"accounts": ["account1"], "limit": 2})
        self.assertEqual([event["data"]["count"] for event in one["events"]], [0, 1])
        self.assertEqual((one["cursor"], one["reset"]), ({"account1": 2}, False))
        rest, _ = bridge.call("host.events", {"accounts": ["account1"], "cursor": one["cursor"],
                                              "session": one["session"]})
        self.assertEqual([event["data"]["count"] for event in rest["events"]], [2])
        self.assertEqual((rest["cursor"], rest["reset"]), ({"account1": 3}, False))
        two, _ = bridge.call("host.events", {"accounts": ["account2"]})
        self.assertEqual([event["data"]["count"] for event in two["events"]], [3, 4, 5, 6, 7])
        self.assertEqual((two["cursor"], two["reset"]), ({"account2": 8}, True))  # its own first three were dropped
        everything, _ = bridge.call("host.events", {"accounts": None})
        self.assertEqual(len(everything["events"]), 9)
        self.assertEqual(set(everything["cursor"]), {"account1", "account2", ""})
        earlier, _ = bridge.call("host.events", {"accounts": ["account1"], "cursor": {"account1": 3},
                                                 "session": "an-earlier-session"})
        self.assertEqual((len(earlier["events"]), earlier["reset"]), (3, True))
        nothing, _ = bridge.call("host.events", {"accounts": "account1"})
        self.assertEqual(nothing["events"], [])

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


@unittest.skipUnless(LINUX, "The bridge is implemented for Linux")
class RecheckTests(BridgeCase):
    """Regressions from the second security review of the bridge."""

    def test_malformed_handshake_fields_end_as_not_connected_on_the_client(self):
        def challenge_with(**fields):
            def behave(host, connection):
                hello = host.read(connection)
                nonce = secrets.token_hex(32)
                message = {"type": "challenge", "nonce": nonce,
                           "proof": bridge.proof(host.token, "host", hello["nonce"], nonce)}
                message.update(fields)
                connection.sendall(bridge.encode_frame(message))
                host.read(connection)
            return behave

        good = bridge.proof("0" * 64, "host", "a" * 64, "b" * 64)
        variants = [{"proof": "\u00e9"}, {"proof": "\u00e9" * 64}, {"proof": "\ud800" * 64}, {"proof": 7},
                    {"proof": None}, {"proof": ["x"]}, {"proof": good.upper()}, {"proof": good[:-1]},
                    {"nonce": "\u00e9" * 64}, {"nonce": "\ud800" * 64}, {"nonce": 5}, {"nonce": "Z" * 64},
                    {"type": ["challenge"]}, {"type": None}]
        other = self.private_dir("tbb-second-")
        self.addon(directory=other)
        for fields in variants:
            with self.subTest(fields=fields):
                host = self.fake_host(challenge_with(**fields))
                with self.assertRaises(bridge.NotConnected) as caught:
                    bridge.call("ping")
                self.assertEqual(caught.exception.code, "untrusted_endpoint")
                status = server.bridge_status()
                self.assertEqual((status["connected"], status["reason"]), (False, "untrusted_endpoint"))
                # A bad endpoint in the first directory does not stop the search.
                with patch.object(bridge, "runtime_dirs", return_value=[self.directory, other]):
                    self.assertEqual(bridge.call("ping", {"n": 1})[0], {"echo": {"n": 1}})
                host.close()
        for token in ("\u00e9" * 64, "\ud800" * 64, "A" * 64):
            with self.subTest(token=token):
                (self.directory / bridge.ENDPOINT_FILE).write_text(json.dumps(
                    {"protocol": bridge.PROTOCOL, "socket": "s-00000000.sock", "token": token}))
                self.assertIsNone(bridge.read_endpoint(self.directory))

    def test_malformed_handshake_fields_end_as_unauthorized_on_the_host(self):
        addon = self.addon()
        failures = []
        self.addCleanup(setattr, threading, "excepthook", threading.excepthook)
        threading.excepthook = failures.append
        unauthorized = {"type": "hello", "ok": False, "error": "unauthorized"}
        nonce = secrets.token_hex(32)
        for hello in ({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": "\u00e9" * 64},
                      {"type": "hello", "protocol": bridge.PROTOCOL, "nonce": "\ud800" * 64},
                      {"type": "hello", "protocol": bridge.PROTOCOL, "nonce": ["a" * 64]},
                      {"type": "hello", "protocol": [2], "nonce": nonce},
                      {"type": {"hello": 1}, "protocol": bridge.PROTOCOL, "nonce": nonce}):
            with self.subTest(hello=hello):
                channel = self.connect()
                channel.send(hello)
                self.assertEqual(channel.receive(), unauthorized)
        for proof in ("\u00e9", "\u00e9" * 64, "\ud800" * 64, 12, None, {"p": 1}, "F" * 64, "0" * 63):
            with self.subTest(proof=proof):
                channel = self.connect()
                channel.send({"type": "hello", "protocol": bridge.PROTOCOL, "nonce": nonce})
                channel.receive()
                channel.send({"type": "auth", "proof": proof})
                self.assertEqual(channel.receive(), unauthorized)
        channel = self.connect()
        nested = b"[" * 400 + b"]" * 400
        channel.connection.sendall(len(nested).to_bytes(4, "big") + nested)
        self.assertEqual(channel.receive(), {"type": "error", "error": "invalid_message"})
        self.assertEqual(failures, [])
        self.assertEqual(addon.requests, [])
        self.assertEqual(bridge.call("ping")[0], {"echo": {}})

    def test_deeply_nested_json_is_a_protocol_error(self):
        import io
        nested = b"[" * 100_000 + b"]" * 100_000
        with self.assertRaisesRegex(bridge.ProtocolError, "invalid_json"):
            bridge.read_frame(io.BytesIO(len(nested).to_bytes(4, "big") + nested).read)

    def test_nothing_is_created_below_a_directory_others_can_write(self):
        parent = self.private_dir("tbb-parent-")
        loose = self.private_dir("tbb-loose-")
        os.chmod(loose, 0o777)  # like a directory another user controls
        (parent / "link").symlink_to(loose)
        for target in (parent / "link" / "sub" / "bridge", loose / "sub" / "bridge"):
            with self.subTest(target=target), self.assertRaisesRegex(RuntimeError, "redirect"):
                bridge_host.Host(Mock(), Mock(), target).start()
            self.assertEqual(list(loose.iterdir()), [])
        os.chmod(loose, 0o1777)  # sticky but not root's
        with self.assertRaisesRegex(RuntimeError, "redirect"):
            bridge_host.Host(Mock(), Mock(), loose / "sub").start()
        self.assertEqual(list(loose.iterdir()), [])
        # A missing component that appears meanwhile as a link is not followed.
        elsewhere = self.private_dir("tbb-elsewhere-")
        real_mkdir = os.mkdir

        def planted(name, mode=0o777, *, dir_fd=None):
            os.symlink(elsewhere, name, dir_fd=dir_fd)
            real_mkdir(name, mode, dir_fd=dir_fd)

        with patch.object(bridge_host.os, "mkdir", planted), self.assertRaises(RuntimeError):
            bridge_host.Host(Mock(), Mock(), parent / "new" / "bridge").start()
        self.assertEqual(list(elsewhere.iterdir()), [])
        # Created one level at a time, each private, through a trusted link.
        self.addon(directory=parent / "a" / "b" / "bridge")
        for path in (parent / "a", parent / "a" / "b", parent / "a" / "b" / "bridge"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        ok = self.private_dir("tbb-ok-")
        (parent / "ok").symlink_to(ok)
        self.addon(directory=parent / "ok" / "bridge")
        self.assertEqual(bridge.call("ping", directory=parent / "ok" / "bridge")[0], {"echo": {}})
        self.assertTrue((ok / "bridge" / bridge.ENDPOINT_FILE).is_file())

    def test_paths_with_dot_dot_or_relative_paths_are_refused(self):
        home = self.private_dir("tbb-home-")
        mallory = self.private_dir("tbb-mallory-")
        os.chmod(mallory, 0o777)
        (mallory / "sub").mkdir(mode=0o700)
        (home / "link").symlink_to(mallory / "sub")
        (home / "bridge").mkdir(mode=0o700)
        lexical = Path(str(home / "link") + "/../bridge")  # names mallory/bridge for the kernel
        self.assertIn("..", lexical.parts)
        for path in (lexical, Path("relative/bridge"), Path(str(home) + "/../" + home.name + "/bridge")):
            with self.subTest(path=path):
                self.assertFalse(bridge.path_is_trusted(path))
                with self.assertRaisesRegex(PermissionError, r"absolute path without '\.\.'"):
                    bridge.open_private_dir(path)
                with self.assertRaisesRegex(RuntimeError, r"absolute path without '\.\.'"):
                    bridge_host.Host(Mock(), Mock(), path).start()
                with self.assertRaises(bridge.NotConnected) as caught:
                    bridge.call("ping", directory=path)
                self.assertEqual(caught.exception.code, "untrusted_directory")
        self.assertEqual(sorted(path.name for path in mallory.iterdir()), ["sub"])
        self.assertEqual(list((home / "bridge").iterdir()), [])
        # Links whose targets use .. are still resolved the way the kernel does.
        (home / "up").symlink_to("../" + home.name + "/bridge")
        self.assertTrue(bridge.path_is_trusted(home / "up"))

    def start_host(self, directory: Path) -> subprocess.Popen:
        environment = {**os.environ, "TB_MCP_BRIDGE_DIR": str(directory)}
        process = subprocess.Popen(
            [sys.executable, "-m", "thunderbird_mcp.bridge_host", "/manifest.json", bridge.ADDON_ID],
            cwd=PROJECT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)

        def stop():
            if process.poll() is None:
                process.kill()
            process.wait(10)
            for stream in (process.stdin, process.stdout, process.stderr):
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

        self.addCleanup(stop)
        process.stdin.write(bridge.encode_frame({"type": "hello", **ADDON_INFO}, byteorder=sys.byteorder))
        process.stdin.flush()
        self.assertTrue(_wait(lambda: (directory / bridge.ENDPOINT_FILE).exists(), 20))
        return process

    def test_host_exits_promptly_when_thunderbird_stops_reading(self):
        # Standard output is a pipe nobody reads; the request fills it.
        process = self.start_host(self.directory)
        with self.assertRaises(bridge.BridgeError) as caught:
            bridge.call("search", {"blob": "x" * 400_000}, timeout=2)
        self.assertEqual(caught.exception.code, "addon_stalled")
        started = time.monotonic()
        self.assertEqual(process.wait(5), 0)
        self.assertLess(time.monotonic() - started, 3)
        self.assertNotIn(b"Fatal Python error", process.stderr.read())
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())

    def test_host_exits_on_sigterm_while_its_pipe_is_full(self):
        process = self.start_host(self.directory)
        outcome = []

        def ask():
            try:
                bridge.call("search", {"blob": "x" * 400_000}, timeout=30)
            except bridge.BridgeError as error:
                outcome.append(error.code)

        caller = threading.Thread(target=ask, daemon=True)
        caller.start()
        time.sleep(1.0)  # the writer is now blocked on the full pipe
        process.terminate()
        self.assertEqual(process.wait(5), 0)
        self.assertFalse((self.directory / bridge.ENDPOINT_FILE).exists())
        caller.join(5)
        self.assertEqual(len(outcome), 1)  # failed when the host left, not after 30 seconds

    def test_one_accounts_overflow_does_not_rewind_another(self):
        with patch.object(bridge_host, "MAX_EVENTS_PER_ACCOUNT", 3):
            addon = self.addon()
            for number in range(2):
                addon.event("quiet", count=number)
            for number in range(6):
                addon.event("busy", count=number)
            self.assertTrue(_wait(lambda: addon.host._order == 8))
        first, _ = bridge.call("host.events", {"accounts": ["quiet"]})
        self.assertEqual((first["cursor"], first["reset"]), ({"quiet": 2}, False))
        for order in (["busy", "quiet"], ["quiet", "busy"]):
            with self.subTest(order=order):
                both, _ = bridge.call("host.events", {"accounts": order, "cursor": {"quiet": 2, "busy": 0},
                                                      "session": first["session"]})
                self.assertTrue(both["reset"])  # busy dropped events its cursor never saw
                self.assertEqual([(event["account"], event["data"]["count"]) for event in both["events"]],
                                 [("busy", 3), ("busy", 4), ("busy", 5)])
                self.assertEqual(both["cursor"], {"quiet": 2, "busy": 6})
        changed, _ = bridge.call("host.events", {"accounts": ["busy", "quiet"], "cursor": {"quiet": 2, "busy": 6},
                                                 "session": "an-earlier-session"})
        self.assertTrue(changed["reset"])
        self.assertEqual(len(changed["events"]), 5)  # a new session rewinds every account
        odd, _ = bridge.call("host.events", {"accounts": ["quiet"], "cursor": {"quiet": 1e400}, "limit": 1e400})
        self.assertEqual(len(odd["events"]), 2)


class PlatformTests(unittest.TestCase):
    def test_other_systems_report_not_connected_instead_of_trying(self):
        with patch.object(bridge.sys, "platform", "darwin"):
            self.assertIsNone(bridge.read_endpoint())
            with self.assertRaises(bridge.NotConnected) as caught:
                bridge.call("status")
            self.assertEqual(caught.exception.code, "unsupported_platform")
            with self.assertRaisesRegex(RuntimeError, "Linux only"):
                bridge_host.Host(Mock(), Mock(), Path("/nonexistent")).start()
            with patch.dict(os.environ, {"TB_MCP_PROFILE": "full"}):
                os.environ.pop("TB_MCP_ACCOUNTS", None)
                os.environ.pop("TB_MCP_TOOLS", None)
                self.assertEqual(bridge.status()["error"], "bridge_not_connected")


def _addon_handler(calls: list, search: dict | None = None):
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
                    "matched": 2, "scanned": 10, "complete": True, "stopped": None, "stopped_in": None,
                    **(search or {})}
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
                    # Like Thunderbird's default for POP3: drafts go to another account's folder.
                    "draft": _row(9, "account1", "Saved") if params["save_as_draft"] else None}
        return bridge.BridgeError("unknown_operation", "not implemented")

    return handler


@unittest.skipUnless(LINUX, "The bridge is implemented for Linux")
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
        self.assertNotIn("notice", found)
        params = calls[-1][1]
        self.assertIsNone(params["account_id"])
        self.assertEqual(params["to_ms"] - params["from_ms"], 24 * 3600 * 1000)
        self.assertIs(params["unread"], True)
        self.assertIsNone(params["flagged"])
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

    def test_flagged_filter_is_passed_on_and_an_addon_that_ignores_it_is_not_believed(self):
        calls = []
        self.addon(_addon_handler(calls))  # Answers two unflagged rows whatever is asked.
        found = server.bridge_search("synthetic", flagged=False)
        self.assertIs(calls[-1][1]["flagged"], False)
        self.assertEqual(found["count"], 2)
        ignored = server.bridge_search("synthetic", flagged=True)
        self.assertIs(calls[-1][1]["flagged"], True)
        self.assertEqual((ignored["error"], ignored["results"], ignored["count"]), ("addon_outdated", [], 0))
        self.assertIn("thunderbird-mcp-setup --bridge --apply", ignored["message"])

    def test_a_search_cut_short_says_so_and_where(self):
        cut = {"complete": False, "stopped": "time_limit",
               "stopped_in": {"account_id": "account2", "path": "/Archive/2019"}}
        self.addon(_addon_handler([], cut))
        found = server.bridge_search("synthetic")
        self.assertIs(found["complete"], False)
        self.assertEqual(found["stopped"], "time_limit")
        self.assertEqual(found["stopped_in"], {"account": "account2", "folder": "/Archive/2019"})
        self.assertIn("not searched", found["notice"])
        self.assertIn("newest matches among the messages scanned", found["notice"])
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"):
            restricted = server.bridge_search("synthetic")
        self.assertIs(restricted["complete"], False)
        self.assertIsNone(restricted["stopped_in"])  # another account's folder is not named
        self.assertNotIn("Archive", json.dumps(restricted))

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

    def test_restricted_caller_cannot_save_a_draft_into_an_unchecked_folder(self):
        """The fake Thunderbird files account2's drafts under account1."""
        calls = []
        self.addon(_addon_handler(calls))
        reference = bridge.make_reference("account2", SESSION, 2)
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account2", TB_MCP_PROFILE="draft-only"):
            for attempt in (lambda: server.bridge_compose(to=["a@example.invalid"], body="x", save_as_draft=True),
                            lambda: server.bridge_compose(mode="reply", reference=reference, body="x",
                                                          save_as_draft=True),
                            lambda: bridge.compose(to=["a@example.invalid"], body="x", account="account2",
                                                   save_as_draft=True)):
                with self.assertRaisesRegex(policy.PolicyError, "without save_as_draft"):
                    attempt()
            self.assertEqual(calls, [])  # refused before Thunderbird opened or saved anything

            review = server.bridge_compose(to=["a@example.invalid"], body="x")  # the offered alternative
            self.assertEqual((review["state"], review["account"], review["draft"]),
                             ("open_for_review", "account2", None))
            self.assertIs(calls[-1][1]["save_as_draft"], False)

            # Even if a draft row came back, one from an excluded account is never passed on.
            leaked = {"session": SESSION, "identity_account_id": "account2", "window_open": False,
                      "draft": _row(9, "account1", "Saved elsewhere")}
            with patch.object(bridge, "call", return_value=(leaked, {})):
                result = server.bridge_compose(to=["a@example.invalid"], body="x")
            self.assertIsNone(result["draft"])
            self.assertNotIn("account1", json.dumps(result))
            self.assertNotIn("Saved elsewhere", json.dumps(result))
        with patch.dict(os.environ, TB_MCP_PROFILE="draft-only"):  # unrestricted: saving still works
            saved = server.bridge_compose(to=["a@example.invalid"], body="x", account="account2", save_as_draft=True)
        self.assertEqual((saved["state"], saved["draft"]["account"]), ("saved_as_draft", "account1"))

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
        addon.event("account1", "/INBOX", count=2)
        addon.event("account2", "/INBOX", count=2)
        addon.event("account1", "/Renamed On Server", "folder_info")
        self.assertTrue(_wait(lambda: addon.host._order == 3))
        events = bridge.folder_events()
        self.assertEqual([(event["event"], event["account"], event["folder"], event["index_folder"])
                          for event in events["events"]],
                         [("new_mail", "account1", "/INBOX", "mail.example.invalid/INBOX"),
                          ("new_mail", "account2", "/INBOX", None),
                          ("folder_info", "account1", "/Renamed On Server", None)])
        self.assertEqual(events["events"][0]["count"], 2)
        self.assertFalse(events["reset"])
        again = bridge.folder_events(cursor=events["cursor"])
        self.assertEqual((again["events"], again["reset"], again["cursor"]), ([], False, events["cursor"]))
        self.assertTrue(bridge.folder_events(cursor="not a cursor")["reset"])
        self.assertTrue(bridge.folder_events(cursor=json.dumps({"session": "earlier", "after": {}}))["reset"])
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only", TB_MCP_TOOLS="search_email"):
            with self.assertRaises(policy.PolicyError):
                bridge.folder_events()

    def test_restricted_event_stream_reveals_nothing_about_other_accounts(self):
        """What account1's caller sees must not depend on account2's activity."""
        def observe(noisy: bool) -> list:
            with patch.object(bridge_host, "MAX_EVENTS_PER_ACCOUNT", 5):
                addon = self.addon()
                expected = 0
                for number in range(4):
                    addon.event("account1", "/INBOX", count=number)
                    expected += 1
                    for _ in range(30 if noisy else 0):  # far more than one stream holds
                        addon.event("account2", "/Secret project", count=99)
                        expected += 1
                self.assertTrue(_wait(lambda: addon.host._order == expected))
            seen = []
            with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"):
                cursor = None
                for _ in range(3):
                    page = bridge.folder_events(cursor=cursor, limit=3)
                    cursor = page["cursor"]
                    position = json.loads(cursor)
                    position.pop("session")  # random per host
                    seen.append(([{key: value for key, value in event.items() if key != "time"}
                                  for event in page["events"]], position, page["reset"]))
            if noisy:
                everyone = bridge.folder_events()  # an unrestricted caller does see the difference
                self.assertTrue(everyone["reset"])
                self.assertIn("account2", json.loads(everyone["cursor"])["after"])
            return seen

        quiet = observe(noisy=False)
        noisy = observe(noisy=True)
        self.assertEqual(quiet, noisy)
        self.assertEqual([len(events) for events, _, _ in quiet], [3, 1, 0])
        self.assertEqual([position for _, position, _ in quiet],
                         [{"after": {"account1": 3}}, {"after": {"account1": 4}}, {"after": {"account1": 4}}])
        self.assertEqual([reset for _, _, reset in quiet], [False, False, False])
        self.assertNotIn("account2", json.dumps(noisy))
        self.assertNotIn("Secret", json.dumps(noisy))
        # A cursor naming other accounts gains nothing under the restriction.
        with patch.dict(os.environ, TB_MCP_ACCOUNTS="account1"):
            forged = bridge.folder_events(cursor=json.dumps({"session": "x", "after": {"account2": 0}}))
        self.assertEqual({event["account"] for event in forged["events"]}, {"account1"})
        self.assertEqual(set(json.loads(forged["cursor"])["after"]), {"account1"})


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="tbb-home-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.manifest = self.home / ".mozilla/native-messaging-hosts" / (bridge.HOST_NAME + ".json")
        self.host = self.home / ".local/bin/thunderbird-mcp-bridge-host"

    def plan(self, action, ordinary=True):
        return setup.build_plan(project=PROJECT, home=self.home, clients=[], python=Path(sys.executable),
                                bridge=action, ordinary=ordinary)

    def files(self) -> dict:
        return {str(path.relative_to(self.home)): path.read_bytes()
                for path in self.home.rglob("*") if path.is_file()}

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
    def test_bridge_flags_alone_change_nothing_but_the_bridge_files(self):
        """Run exactly as documented: no --clients none and no --no-index to hide side effects."""
        claude = self.home / ".claude.json"
        claude.write_text('{"mcpServers": {"other": {"command": "x"}}}\n')
        codex = self.home / ".codex/config.toml"
        codex.parent.mkdir()
        codex.write_text('model = "x"\n')
        arguments = ["--home", str(self.home), "--project", str(PROJECT), "--python", sys.executable]
        before = self.files()
        # Every client looks installed, so ordinary setup would rewrite all of them.
        with patch.object(setup.shutil, "which", return_value="/usr/bin/client"), \
                patch.object(setup, "build_initial_index") as index, patch("builtins.print") as printed:
            self.assertEqual(setup.main([*arguments, "--bridge"]), 0)
            preview = json.loads(printed.call_args.args[0])
            self.assertEqual(self.files(), before)  # a preview writes nothing
            self.assertEqual((preview["applied"], preview["clients"], preview["change_count"]), (False, [], 2))
            self.assertEqual({item["kind"] for item in preview["files"]},
                             {"bridge-host", "native-messaging-manifest"})

            self.assertEqual(setup.main([*arguments, "--bridge", "--apply"]), 0)
            report = json.loads(printed.call_args.args[0])
            installed = self.files()
            self.assertEqual(set(installed) - set(before),
                             {".mozilla/native-messaging-hosts/" + bridge.HOST_NAME + ".json",
                              ".local/bin/thunderbird-mcp-bridge-host"})
            self.assertEqual({name: installed[name] for name in before}, before)  # clients untouched
            self.assertNotIn("index", report)
            self.assertEqual(report["backups"], [])

            self.assertEqual(setup.main([*arguments, "--remove-bridge"]), 0)
            self.assertEqual(self.files(), installed)
            self.assertEqual(setup.main([*arguments, "--remove-bridge", "--apply"]), 0)
            report = json.loads(printed.call_args.args[0])
            after = self.files()
            self.assertEqual({name: after[name] for name in before}, before)
            self.assertEqual(len(report["backups"]), 2)
            self.assertEqual({name for name in after if name not in before and "thunderbird-backup" not in name},
                             set())
            self.assertFalse((self.home / ".local/bin/thunderbird-mcp").exists())  # no launchers were written
            index.assert_not_called()

            # Ordinary setup happens alongside only when it is asked for as well.
            index.return_value = {"status": "built"}
            self.assertEqual(setup.main([*arguments, "--bridge", "--clients", "claude", "--apply"]), 0)
            # Ordinary setup also warns on stderr that this home has no Thunderbird profile.
            report = json.loads(next(call.args[0] for call in reversed(printed.call_args_list)
                                     if "file" not in call.kwargs))
            self.assertIn("No Thunderbird profile was found", printed.call_args.args[0])
            self.assertEqual([client["name"] for client in report["clients"]], ["claude"])
            self.assertTrue((self.home / ".local/bin/thunderbird-mcp").exists())
            self.assertIn("thunderbird", json.loads(claude.read_text())["mcpServers"])
            self.assertEqual(codex.read_text(), 'model = "x"\n')
            index.assert_called_once()
            with patch.object(sys, "stderr"), self.assertRaises(SystemExit):
                setup.main([*arguments, "--bridge", "--remove-bridge"])

    @unittest.skipUnless(sys.platform == "linux", "Bridge setup is implemented for Linux")
    def test_notes_do_not_lead_a_wheel_or_snap_user_into_a_dead_end(self):
        notes = " ".join(self.plan("install")["report"]["notes"])
        self.assertIn(str(PROJECT / "addon"), notes)
        self.assertIn("https://github.com/simonjamescarroll/thunderbirdmcp/blob/main/docs/bridge.md", notes)
        self.assertNotIn("confined", notes)
        # An installed wheel has neither addon/ nor docs/ next to the package.
        wheel = self.home / "site-packages"
        (wheel / "thunderbird_mcp").mkdir(parents=True)
        (wheel / "thunderbird_mcp/server.py").touch()
        for build, directory in (("Snap", "snap/thunderbird/common/.thunderbird"),
                                 ("Flatpak", ".var/app/org.mozilla.Thunderbird/.thunderbird")):
            (self.home / directory).mkdir(parents=True)
            notes = " ".join(setup.build_plan(project=wheel, home=self.home, clients=[], python=Path(sys.executable),
                                              bridge="install", ordinary=False)["report"]["notes"])
            self.assertNotIn(str(wheel / "addon"), notes)
            self.assertIn("addon/ directory of a source checkout", notes)
            self.assertRegex(notes, rf"belongs to a {build} build of Thunderbird\. Snap and Flatpak builds are confined")
            shutil.rmtree(self.home / directory.split("/")[0])
        self.assertIn("Snap or Flatpak", " ".join(bridge.NOT_CONNECTED_STEPS))

    def test_other_systems_are_refused_instead_of_guessed(self):
        for platform in ("darwin", "win32"):
            with self.subTest(platform=platform), patch.object(setup.sys, "platform", platform):
                with self.assertRaisesRegex(ValueError, "Linux only"):
                    setup.build_plan(project=PROJECT, home=self.home, clients=[],
                                     python=Path(sys.executable), bridge="install")
        with self.assertRaises(ValueError):
            self.plan("upgrade")


# Runs the add-on's operations in Node with a scripted `messenger`.
NODE_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const source = fs.readFileSync(process.argv[1], "utf8")
  + "\n;globalThis.__ops = OPERATIONS;";
const calls = [];
function header(i) {
  const folder = "/Year" + (2000 + Math.floor(i / 1000));
  return {id: i, date: new Date(Date.UTC(2000, 0, 1) + i * 3600e3), author: "Sender <s@example.invalid>",
          recipients: ["r@example.invalid"], ccList: [], subject: "Match " + i, headerMessageId: "m" + i,
          read: false, flagged: false, tags: [], size: 1,
          folder: {id: "account1:/" + folder, accountId: "account1", path: folder, name: folder, specialUse: []}};
}
const queries = [];
function messenger(total, delayMs) {
  let position = 0;
  const page = async () => {
    if (delayMs) await new Promise(resolve => setTimeout(resolve, delayMs));
    const messages = [];
    for (let n = 0; n < 100 && position < total; n++, position++) messages.push(header(position));
    return {id: position < total ? "list" : null, messages};
  };
  return {
    messages: {query: async info => { queries.push(info); return page(); }, continueList: async () => page(),
               abortList: async () => { calls.push("abortList"); }},
    accounts: {list: async () => [{id: "account2", identities: [{id: "id2"}]}]},
    compose: {beginNew: async () => { calls.push("beginNew"); return {id: 1, windowId: 1}; },
              getComposeDetails: async () => ({identityId: "id2", to: [], cc: [], bcc: [], subject: ""}),
              saveMessage: async () => { calls.push("saveMessage"); return {messages: []}; }},
    windows: {remove: async () => {}},
  };
}
async function run(fake, body) {
  const sandbox = {messenger: fake, console, Date, setTimeout,
                   crypto: {randomUUID: () => "01234567-89ab-cdef-0123-456789abcdef"}};
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  return body(sandbox.__ops);
}
(async () => {
  const out = {};
  out.broad = await run(messenger(5000, 0), ops => ops.search({query: "match", limit: 5, time_limit_ms: 60000}));
  out.cut = await run(messenger(100000, 150), ops => ops.search({query: "", limit: 3, time_limit_ms: 1000}));
  await run(messenger(1, 0), ops => ops.search({query: "", unread: true, flagged: true}));
  await run(messenger(1, 0), ops => ops.search({query: "", flagged: false}));
  out.states = queries.map(info => [info.read, info.flagged]);
  const restricted = {mode: "new", to: ["x@example.invalid"], body: "x", account_id: "account2",
                      require_account_identity: true};
  try {
    await run(messenger(0, 0), ops => ops.compose({...restricted, save_as_draft: true}));
    out.draft = "saved";
  } catch (error) {
    out.draft = error.code;
  }
  out.callsAfterRefusal = [...calls];
  out.review = await run(messenger(0, 0), ops => ops.compose({...restricted, save_as_draft: false}));
  out.calls = calls;
  console.log(JSON.stringify(out));
})();
"""


class AddonPackageTests(unittest.TestCase):
    """Static guards for the rules the add-on must keep, and its logic in Node."""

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
        self.assertIn(f"const PROTOCOL = {bridge.ADDON_PROTOCOL};", source)
        for forbidden in ("sendMessage", "compose.send", "fetch(", "XMLHttpRequest", "WebSocket",
                          "eval(", "messages.delete", "messages.move", "messages.update", "ChromeUtils",
                          "Services."):
            self.assertNotIn(forbidden, source, forbidden)
        self.assertRegex(source, r"OPERATIONS = Object\.freeze\(\{\s*status: opStatus,\s*search: opSearch,"
                                 r"\s*get_message: opGetMessage,\s*compose: opCompose,\s*\}\)")

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to run the add-on's logic")
    def test_search_keeps_the_newest_matches_and_draft_saving_is_refused_under_restriction(self):
        completed = subprocess.run(["node", "-e", NODE_HARNESS, str(self.addon / "operations.js")],
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        out = json.loads(completed.stdout)

        # Thunderbird yields the oldest first; 5000 matches, of which the newest five must come back.
        broad = out["broad"]
        self.assertEqual([row["subject"] for row in broad["messages"]],
                         [f"Match {number}" for number in (4999, 4998, 4997, 4996, 4995)])
        self.assertEqual((broad["matched"], broad["scanned"], broad["complete"], broad["stopped"],
                          broad["stopped_in"]), (5000, 5000, True, None, None))

        # A scan cut short by the time limit says so, says where, and returns the newest of what it saw.
        cut = out["cut"]
        self.assertEqual((cut["complete"], cut["stopped"]), (False, "time_limit"))
        self.assertTrue(100 <= cut["scanned"] < 100000, cut["scanned"])
        self.assertEqual(cut["matched"], cut["scanned"])
        self.assertEqual([row["id"] for row in cut["messages"]],
                         [cut["scanned"] - 1, cut["scanned"] - 2, cut["scanned"] - 3])
        self.assertEqual(cut["stopped_in"]["path"], f"/Year{2000 + (cut['scanned'] - 1) // 1000}")
        self.assertEqual(cut["stopped_in"]["account_id"], "account1")

        # Read and starred state go to Thunderbird's own query, and only when asked for.
        self.assertEqual(out["states"], [[None, None], [None, None], [False, True], [None, False]])

        # With an account restriction, a draft is refused before any window opens or anything is saved.
        self.assertEqual(out["draft"], "draft_destination_unknown")
        self.assertEqual([call for call in out["callsAfterRefusal"] if call != "abortList"], [])
        self.assertEqual((out["review"]["window_open"], out["review"]["draft"]), (True, None))
        self.assertNotIn("saveMessage", out["calls"])


if __name__ == "__main__":
    unittest.main()
