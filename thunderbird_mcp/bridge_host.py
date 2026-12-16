"""Native-messaging host that relays between the add-on and local MCP processes.

Thunderbird starts this program when the add-on calls ``connectNative`` and
stops it when the add-on disconnects or Thunderbird exits, so there is no
daemon and nothing listens while Thunderbird is closed. Standard input and
output carry Thunderbird's native-messaging frames (native-endian length, then
JSON). Local clients reach it through a Unix socket in a user-private
directory. Client and host prove to each other that they hold the session
token written to ``endpoint.json``; the token itself is never sent.

The host forwards requests and answers and keeps a bounded list of the events
the add-on reports for each account. It holds no mail, no credentials and no
policy: policy is enforced by the MCP process before it sends a request.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import queue
import secrets
import signal
import socket
import stat
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path

from . import __version__, bridge

MAX_CLIENTS = 8
MAX_PENDING = 32
MAX_EVENTS_PER_ACCOUNT = 500
MAX_EVENT_STREAMS = 64
MAX_EVENT_BYTES = 2048
HELLO_TIMEOUT = bridge.HANDSHAKE_TIMEOUT  # for the whole handshake, not per read
IDLE_TIMEOUT = 60.0
SEND_TIMEOUT = 10.0
CLOSE_GRACE = 1.0  # for answers in flight, such as "addon_stalled", to reach their clients
LOCK_FILE = "endpoint.lock"


def _error(request_id, code: str, message: str) -> dict:
    return {"type": "response", "id": request_id, "ok": False, "error": {"code": code, "message": message}}


class Host:
    """One relay session between an add-on connection and local clients."""

    def __init__(self, addon_in, addon_out, directories: Path | list[Path]):
        self._in = addon_in
        self._out = addon_out
        self._candidates = [Path(directories)] if isinstance(directories, (str, Path)) else list(directories)
        self.directory: Path | None = None
        self._dirfd: int | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._outbox: queue.Queue = queue.Queue()
        self._streams: dict[str, deque] = {}
        self._stream_seq: dict[str, int] = {}
        self._order = 0
        self._answering = 0
        self._addon: dict | None = None
        self._clients = threading.BoundedSemaphore(MAX_CLIENTS)
        self._closing = threading.Event()
        self._closed = threading.Event()
        self._server: socket.socket | None = None
        self.token = secrets.token_hex(32)
        self.session = secrets.token_hex(8)
        self._socket_name = f"s-{self.session}.sock"

    # --- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        """Open the private endpoint and advertise it."""
        if not bridge.supported():
            raise RuntimeError("The add-on bridge is implemented for Linux only")
        problems = []
        if not self._candidates:
            raise RuntimeError(bridge.RUNTIME_REQUIREMENT + " Looked in: "
                               + ", ".join(str(base) for base in bridge.runtime_bases()))
        for candidate in self._candidates:
            try:
                self._dirfd = self._prepare(candidate)
                self.directory = candidate
                break
            except OSError as error:
                problems.append(f"{candidate}: {error}")
        else:
            raise RuntimeError("No private bridge directory is available (" + "; ".join(problems) + ")")
        address = bridge.socket_address(self._dirfd, self._socket_name)
        if len(os.fsencode(address)) > 100:  # sun_path holds 108 bytes including the terminator
            raise RuntimeError("The bridge socket address is too long")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Binding, listening and publishing happen under the directory's lock,
        # as does another host's check for sockets nobody listens on.
        with self._endpoint_lock():
            self._remove_dead_sockets()
            previous = os.umask(0o077)
            try:
                server.bind(address)
            finally:
                os.umask(previous)
            server.listen(MAX_CLIENTS)
            self._server = server
            self._publish({"protocol": bridge.PROTOCOL, "socket": self._socket_name, "token": self.token,
                           "pid": os.getpid(), "session": self.session, "started": int(time.time())})
        for target, name in ((self._accept, "bridge-accept"), (self._write_addon, "bridge-writer")):
            threading.Thread(target=target, name=name, daemon=True).start()

    @staticmethod
    def _prepare(directory: Path) -> int:
        """Open the bridge directory, creating missing parts only below a trusted one.

        The existing part of the path is checked first. Each missing directory
        is then created and opened relative to its parent's open descriptor,
        never through a link, so nothing is created outside what was checked.
        """
        directory = Path(directory)
        if not bridge.plain_path(directory):
            raise PermissionError("the bridge directory must be an absolute path without '..'")
        missing = []
        existing = directory
        while not os.path.lexists(existing):
            missing.append(existing.name)
            existing = existing.parent
        if not bridge.path_is_trusted(existing):
            raise PermissionError("another user could redirect this path")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        # A link among the checked ancestors is fine; the bridge directory itself is never one.
        descriptor = os.open(existing, flags | (0 if missing else os.O_NOFOLLOW))
        try:
            for name in reversed(missing):
                parent = os.fstat(descriptor)
                if parent.st_mode & 0o022 and not (parent.st_mode & stat.S_ISVTX and parent.st_uid == 0):
                    raise PermissionError("another user could redirect this path")
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=descriptor)
                child = os.open(name, flags | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
                if os.fstat(descriptor).st_uid != os.getuid():
                    raise PermissionError("not owned by this user")
            if os.fstat(descriptor).st_uid != os.getuid():
                raise PermissionError("not owned by this user")
            os.fchmod(descriptor, 0o700)
        except OSError:
            os.close(descriptor)
            raise
        return descriptor

    def serve(self) -> None:
        """Relay until the add-on closes its end or the session fails."""
        threading.Thread(target=self._read_addon, name="bridge-reader", daemon=True).start()
        try:
            self._closed.wait()
        finally:
            self.close()
            deadline = time.monotonic() + CLOSE_GRACE
            while self._answering and time.monotonic() < deadline:
                time.sleep(0.01)

    def run(self) -> int:
        self.start()
        self.serve()
        return 0

    def close(self) -> None:
        """Withdraw the endpoint and fail every waiting request at once."""
        with self._lock:
            if self._closing.is_set():
                return
            # Set under the lock that guards registration: a request either
            # registered before this and is woken below, or is refused.
            self._closing.set()
            waiters = list(self._pending.values())
        for event, _ in waiters:
            event.set()
        self._outbox.put(None)
        if self._dirfd is not None:
            with contextlib.suppress(OSError), self._endpoint_lock():
                # A newer session may have published meanwhile; the lock makes
                # this check and the removal one step with respect to it.
                published = bridge.read_endpoint_at(self._dirfd)
                if published is not None and published.get("session") == self.session:
                    os.unlink(bridge.ENDPOINT_FILE, dir_fd=self._dirfd)
            with contextlib.suppress(OSError):
                os.unlink(self._socket_name, dir_fd=self._dirfd)
        if self._server is not None:
            for stop in (lambda: self._server.shutdown(socket.SHUT_RDWR), self._server.close):
                with contextlib.suppress(OSError):
                    stop()  # shutdown wakes the accept thread
        if self._dirfd is not None:
            with contextlib.suppress(OSError):
                os.close(self._dirfd)
        self._closed.set()

    @contextlib.contextmanager
    def _endpoint_lock(self):
        """Serialize publication, withdrawal and socket cleanup across hosts."""
        descriptor = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                             dir_fd=self._dirfd)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)  # releases the lock; the file itself stays

    def _remove_dead_sockets(self) -> None:
        """Remove this user's sockets in the directory that nothing listens on."""
        for name in os.listdir(self._dirfd):
            if not bridge.SOCKET_NAME.fullmatch(name):
                continue
            try:
                state = os.stat(name, dir_fd=self._dirfd, follow_symlinks=False)
                if not stat.S_ISSOCK(state.st_mode) or state.st_uid != os.getuid():
                    continue
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(1.0)
                    probe.connect(bridge.socket_address(self._dirfd, name))
                except ConnectionRefusedError:
                    os.unlink(name, dir_fd=self._dirfd)
                finally:
                    probe.close()
            except OSError:
                continue

    def _publish(self, endpoint: dict) -> None:
        temporary = f".endpoint-{self.session}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=self._dirfd)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(endpoint, stream)
            os.replace(temporary, bridge.ENDPOINT_FILE, src_dir_fd=self._dirfd, dst_dir_fd=self._dirfd)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=self._dirfd)
            raise

    # --- add-on side ---------------------------------------------------------------

    def _write_addon(self) -> None:
        """The only writer to Thunderbird's pipe.

        A pipe Thunderbird has stopped reading blocks this thread alone:
        requests wait on their own deadline, not on a lock held here.
        """
        while True:
            item = self._outbox.get()
            if item is None:
                return
            frame, written = item
            try:
                self._out.write(frame)
                self._out.flush()
            except (OSError, ValueError):
                self.close()
                return
            written.set()

    def _read_addon(self) -> None:
        try:
            while True:
                try:
                    message = bridge.read_frame(self._in.read, byteorder=sys.byteorder)
                except bridge.ProtocolError as error:
                    # The stream cannot be resynchronized; ending the session
                    # makes the add-on reconnect with a fresh one.
                    print(f"thunderbird-mcp bridge: add-on stream error: {error}", file=sys.stderr)
                    return
                except (OSError, ValueError):
                    return
                if message is None:
                    return
                kind = message.get("type")
                if kind == "response" and isinstance(message.get("id"), str):
                    with self._lock:
                        waiter = self._pending.get(message["id"])
                    if waiter is not None:
                        waiter[1].append(message)
                        waiter[0].set()
                elif kind == "event":
                    self._record_event(message)
                elif kind == "hello":
                    with self._lock:
                        self._addon = {key: message.get(key)
                                       for key in ("addon_version", "thunderbird", "session", "protocol")}
        finally:
            self.close()

    def _record_event(self, message: dict) -> None:
        data = message.get("data") if isinstance(message.get("data"), dict) else {}
        folder = data.get("folder") if isinstance(data.get("folder"), dict) else {}
        account = folder.get("account_id") if isinstance(folder.get("account_id"), str) else ""
        if len(json.dumps(data)) > MAX_EVENT_BYTES:
            return
        with self._lock:
            # One stream and one counter per account: an account's events are
            # neither displaced nor counted by another account's activity.
            stream = self._streams.get(account)
            if stream is None:
                if len(self._streams) >= MAX_EVENT_STREAMS:
                    return
                stream = self._streams[account] = deque(maxlen=MAX_EVENTS_PER_ACCOUNT)
            self._stream_seq[account] = self._stream_seq.get(account, 0) + 1
            self._order += 1
            stream.append({"seq": self._stream_seq[account], "order": self._order,
                           "time": round(time.time(), 3), "event": str(message.get("event"))[:64],
                           "data": data})

    # --- client side ---------------------------------------------------------------

    def _accept(self) -> None:
        while not self._closing.is_set():
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            if not self._clients.acquire(blocking=False):
                connection.close()
                continue
            threading.Thread(target=self._serve_client, args=(connection,),
                             name="bridge-client", daemon=True).start()

    def _authenticate(self, channel: bridge.Channel) -> bool:
        """Prove the token to the client, then require the client's proof."""
        hello = channel.receive(bridge.HANDSHAKE_FRAME)
        if (hello is None or hello.get("type") != "hello" or hello.get("protocol") != bridge.PROTOCOL
                or not bridge.valid_nonce(hello.get("nonce"))
                or bridge.peer_uid(channel.connection) != os.getuid()):
            return False
        host_nonce = secrets.token_hex(32)
        channel.send({"type": "challenge", "nonce": host_nonce,
                      "proof": bridge.proof(self.token, "host", hello["nonce"], host_nonce)})
        answer = channel.receive(bridge.HANDSHAKE_FRAME)
        expected = bridge.proof(self.token, "client", hello["nonce"], host_nonce)
        return (answer is not None and answer.get("type") == "auth"
                and bridge.proof_matches(answer.get("proof"), expected))

    def _serve_client(self, connection: socket.socket) -> None:
        # One deadline covers the whole handshake, however slowly bytes arrive.
        channel = bridge.Channel(connection, time.monotonic() + HELLO_TIMEOUT)
        try:
            if not self._authenticate(channel):
                channel.send({"type": "hello", "ok": False, "error": "unauthorized"})
                return
            with self._lock:
                addon = dict(self._addon) if self._addon else None
            channel.send({"type": "hello", "ok": True, "protocol": bridge.PROTOCOL, "host_version": __version__,
                          "host_session": self.session, "addon": addon})
            while not self._closing.is_set():
                channel.deadline = time.monotonic() + IDLE_TIMEOUT
                request = channel.receive()
                if request is None:
                    return
                with self._lock:
                    self._answering += 1
                try:
                    response = self._handle(request)
                    channel.deadline = time.monotonic() + SEND_TIMEOUT
                    try:
                        channel.send(response)
                    except bridge.ProtocolError:  # raised before any byte is sent
                        channel.send(_error(response.get("id"), "response_too_large",
                                            "The answer exceeds the bridge's 1 MiB message limit."))
                finally:
                    with self._lock:
                        self._answering -= 1
        except bridge.ProtocolError as error:
            with contextlib.suppress(OSError, bridge.ProtocolError):
                channel.deadline = time.monotonic() + 1.0
                channel.send({"type": "error", "error": str(error)})
        except OSError:  # Includes passed deadlines: a slow or idle client is dropped.
            pass
        finally:
            connection.close()
            self._clients.release()

    def _handle(self, request: dict) -> dict:
        request_id = request.get("id")
        op = request.get("op")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        if request.get("type") != "request" or not isinstance(request_id, str) or not isinstance(op, str):
            return _error(request_id if isinstance(request_id, str) else None, "invalid_request",
                          "A request needs a string id and op.")
        if op == "host.events":
            return {"type": "response", "id": request_id, "ok": True, "result": self._events_after(params)}
        if op.startswith("host."):
            return _error(request_id, "unknown_operation", "The bridge host does not implement " + op[:64])
        try:
            timeout = float(request.get("timeout_ms", bridge.DEFAULT_TIMEOUT * 1000)) / 1000
        except (TypeError, ValueError):
            timeout = bridge.DEFAULT_TIMEOUT
        timeout = max(0.2, min(timeout, bridge.MAX_TIMEOUT))
        host_id = secrets.token_hex(8)
        try:
            frame = bridge.encode_frame({"type": "request", "id": host_id, "op": op, "params": params},
                                        byteorder=sys.byteorder)
        except bridge.ProtocolError:
            return _error(request_id, "request_too_large", "The request exceeds the bridge's 1 MiB message limit.")
        gone = _error(request_id, "addon_disconnected", "Thunderbird closed the bridge.")
        waiter = (threading.Event(), [])
        written = threading.Event()
        with self._lock:
            if self._closing.is_set():
                return gone
            if len(self._pending) >= MAX_PENDING:
                return _error(request_id, "busy", "Too many bridge requests are in progress.")
            self._pending[host_id] = waiter
        try:
            # The time limit starts now and covers the write to Thunderbird too.
            self._outbox.put((frame, written))
            answered = waiter[0].wait(timeout)
        finally:
            with self._lock:
                self._pending.pop(host_id, None)
        if not answered:
            if not written.is_set():
                # Thunderbird is not reading its pipe. Nothing queued behind
                # this request can succeed either, so the session ends.
                self.close()
                return _error(request_id, "addon_stalled", "Thunderbird stopped reading from the bridge.")
            return _error(request_id, "timeout", f"Thunderbird did not answer within {int(timeout)} seconds.")
        if not waiter[1]:
            return gone
        answer = waiter[1][0]
        if answer.get("ok"):
            result = answer.get("result")
            return {"type": "response", "id": request_id, "ok": True,
                    "result": result if isinstance(result, dict) else {}}
        error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        return _error(request_id, str(error.get("code") or "addon_error")[:64],
                      str(error.get("message") or "The add-on reported an error.")[:2000])

    def _events_after(self, params: dict) -> dict:
        """Events after a per-account cursor, for the named accounts only.

        Everything in the answer (events, cursor, reset) is computed from the
        requested accounts' own streams, so it says nothing about the others.
        """
        try:
            limit = max(1, min(int(params.get("limit") or 100), 500))
        except (TypeError, ValueError, OverflowError):
            limit = 100
        cursor = params.get("cursor") if isinstance(params.get("cursor"), dict) else {}
        accounts = params.get("accounts")
        # A changed session rewinds every account; dropped events only flag reset.
        session_changed = params.get("session") not in (None, self.session)
        reset = session_changed
        found = []
        positions: dict[str, int] = {}
        with self._lock:
            names = (list(self._streams) if accounts is None
                     else [name for name in accounts if isinstance(name, str)] if isinstance(accounts, list)
                     else [])
            for name in names:
                stream = self._streams.get(name, ())
                try:
                    after = 0 if session_changed else max(0, int(cursor.get(name, 0)))
                except (TypeError, ValueError, OverflowError):
                    after = 0
                positions[name] = after
                oldest = stream[0]["seq"] if stream else self._stream_seq.get(name, 0) + 1
                if after + 1 < oldest:
                    reset = True  # events of this account were dropped unseen
                found.extend((event["order"], name, event) for event in stream if event["seq"] > after)
        found.sort(key=lambda item: item[0])
        events = []
        for _, name, event in found[:limit]:
            positions[name] = event["seq"]
            events.append({"account": name, "time": event["time"], "event": event["event"],
                           "data": event["data"]})
        return {"events": events, "cursor": positions, "reset": reset, "session": self.session}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Thunderbird passes the native manifest's path and the calling add-on's ID.
    if len(argv) >= 2 and argv[1] != bridge.ADDON_ID:
        print("thunderbird-mcp bridge: started by an unexpected add-on; refusing.", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("This program is started by Thunderbird for the thunderbird-mcp add-on; "
              "it is not run by hand. See docs/bridge.md.", file=sys.stderr)
        return 2
    addon_in, addon_out = sys.stdin.buffer, sys.stdout.buffer
    # Standard output is the protocol channel; stray prints must not reach it.
    sys.stdout = sys.stderr
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    host = None
    try:
        host = Host(addon_in, addon_out, bridge.runtime_dirs())
        return host.run()
    except RuntimeError as error:
        print(f"thunderbird-mcp bridge: {error}", file=sys.stderr)
        return 1
    finally:
        if host is not None:
            host.close()


def run() -> None:
    """Run the host and leave without flushing Thunderbird's pipe.

    When Thunderbird stopped reading, the writer thread is blocked in a write
    to standard output holding that stream's lock, and the interpreter's own
    shutdown would wait for it. The endpoint is withdrawn by then (also after
    SIGTERM), so nothing is left to clean up and the process exits at once.
    """
    code = 1
    try:
        code = main()
    except SystemExit as stop:  # SIGTERM
        code = stop.code if isinstance(stop.code, int) else 0
    except Exception:
        traceback.print_exc()
    finally:
        with contextlib.suppress(Exception):
            sys.stderr.flush()
        os._exit(code)


if __name__ == "__main__":
    run()
