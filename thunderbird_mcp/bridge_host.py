"""Native-messaging host that relays between the add-on and local MCP processes.

Thunderbird starts this program when the add-on calls ``connectNative`` and
stops it when the add-on disconnects or Thunderbird exits, so there is no
daemon and nothing listens while Thunderbird is closed. Standard input and
output carry Thunderbird's native-messaging frames (native-endian length, then
JSON). Local clients reach it through a Unix socket in a user-private directory
(loopback TCP on a random port where Unix sockets are unavailable) and must
present the session token written to ``endpoint.json``.

The host forwards requests and answers and keeps a bounded list of the events
the add-on reports. It holds no mail, no credentials and no policy: policy is
enforced by the MCP process before it sends a request.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import __version__, bridge

MAX_CLIENTS = 8
MAX_PENDING = 32
MAX_EVENTS = 1000
MAX_EVENT_BYTES = 16 * 1024
HELLO_TIMEOUT = 5.0
IDLE_TIMEOUT = 60.0
# sun_path holds 104 bytes on macOS and 108 on Linux, including the terminator.
MAX_SOCKET_PATH = 100


def _error(request_id, code: str, message: str) -> dict:
    return {"type": "response", "id": request_id, "ok": False, "error": {"code": code, "message": message}}


class Host:
    """One relay session between an add-on connection and local clients."""

    def __init__(self, addon_in, addon_out, directory: Path, *, transport: str | None = None):
        self._in = addon_in
        self._out = addon_out
        self.directory = Path(directory)
        self._transport = transport
        self._write_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._events: deque = deque(maxlen=MAX_EVENTS)
        self._seq = 0
        self._addon: dict | None = None
        self._clients = threading.BoundedSemaphore(MAX_CLIENTS)
        self._closing = threading.Event()
        self._server: socket.socket | None = None
        self._socket_path: Path | None = None
        self.token = secrets.token_hex(32)
        self.session = secrets.token_hex(8)

    # --- lifecycle ---------------------------------------------------------------

    def start(self) -> None:
        """Open the private endpoint and advertise it."""
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and self.directory.lstat().st_uid == os.getuid() and not self.directory.is_symlink():
            os.chmod(self.directory, 0o700)
        if not bridge.is_private(self.directory, directory=True):
            raise RuntimeError(f"Bridge directory is not private to this user: {self.directory}")
        self._remove_dead_sockets()
        endpoint = self._listen()
        endpoint.update(protocol=bridge.PROTOCOL, token=self.token, pid=os.getpid(),
                        session=self.session, started=int(time.time()))
        self._write_endpoint(endpoint)
        threading.Thread(target=self._accept, name="bridge-accept", daemon=True).start()

    def serve(self) -> None:
        """Relay until the add-on closes its end, then withdraw the endpoint."""
        try:
            self._read_addon()
        finally:
            self.close()

    def run(self) -> int:
        self.start()
        self.serve()
        return 0

    def close(self) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        with self._lock:
            waiters = list(self._pending.values())
        for event, _ in waiters:
            event.set()
        path = self.directory / bridge.ENDPOINT_FILE
        try:
            # A newer session may have replaced the advertisement; leave that one.
            if json.loads(path.read_text(encoding="utf-8")).get("session") == self.session:
                path.unlink()
        except (OSError, ValueError, AttributeError):
            pass
        if self._server is not None:
            for stop in (lambda: self._server.shutdown(socket.SHUT_RDWR), self._server.close):
                try:
                    stop()  # shutdown wakes the accept thread where the platform allows it
                except OSError:
                    pass
        if self._socket_path is not None:
            try:
                self._socket_path.unlink()
            except OSError:
                pass

    def _remove_dead_sockets(self) -> None:
        # Sockets are named s-<pid>-<session>.sock; one whose process is gone
        # was left by a host that could not clean up.
        for path in self.directory.glob("s-*.sock"):
            try:
                os.kill(int(path.name.split("-")[1]), 0)
            except (ValueError, IndexError, ProcessLookupError):
                try:
                    path.unlink()
                except OSError:
                    pass
            except OSError:
                pass

    def _listen(self) -> dict:
        path = self.directory / f"s-{os.getpid()}-{self.session[:8]}.sock"
        use_unix = (self._transport != "tcp" and hasattr(socket, "AF_UNIX")
                    and len(os.fsencode(str(path))) <= MAX_SOCKET_PATH)
        if use_unix:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                path.unlink()
            except OSError:
                pass
            previous = os.umask(0o077)
            try:
                server.bind(str(path))
            finally:
                os.umask(previous)
            self._socket_path = path
            endpoint = {"transport": "unix", "path": str(path)}
        else:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            endpoint = {"transport": "tcp", "port": server.getsockname()[1]}
        server.listen(MAX_CLIENTS)
        self._server = server
        return endpoint

    def _write_endpoint(self, endpoint: dict) -> None:
        path = self.directory / bridge.ENDPOINT_FILE
        temporary = self.directory / f".endpoint-{self.session}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(endpoint, stream)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()

    # --- add-on side ---------------------------------------------------------------

    def _send_addon(self, message: dict) -> None:
        frame = bridge.encode_frame(message, byteorder=sys.byteorder)
        with self._write_lock:
            self._out.write(frame)
            self._out.flush()

    def _read_addon(self) -> None:
        while True:
            try:
                message = bridge.read_frame(self._in.read, byteorder=sys.byteorder)
            except bridge.ProtocolError as error:
                # The stream cannot be resynchronized; ending the session makes
                # the add-on reconnect with a fresh one.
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
                    self._addon = {key: message.get(key) for key in ("addon_version", "thunderbird", "session", "protocol")}

    def _record_event(self, message: dict) -> None:
        data = message.get("data") if isinstance(message.get("data"), dict) else {}
        if len(json.dumps(data)) > MAX_EVENT_BYTES:
            data = {"oversized": True}
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "time": round(time.time(), 3),
                                 "event": str(message.get("event"))[:64], "data": data})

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

    def _same_user(self, connection: socket.socket) -> bool:
        if connection.family != getattr(socket, "AF_UNIX", None) or not hasattr(socket, "SO_PEERCRED"):
            return True  # Only the token is available on this platform or transport.
        try:
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", credentials)[1] == os.getuid()
        except OSError:
            return False

    def _serve_client(self, connection: socket.socket) -> None:
        try:
            connection.settimeout(HELLO_TIMEOUT)
            stream = connection.makefile("rb")
            hello = bridge.read_frame(stream.read)
            token = hello.get("token") if hello else None
            if (hello is None or hello.get("type") != "hello" or hello.get("protocol") != bridge.PROTOCOL
                    or not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.token.encode())
                    or not self._same_user(connection)):
                connection.sendall(bridge.encode_frame({"type": "hello", "ok": False, "error": "unauthorized"}))
                return
            with self._lock:
                addon = dict(self._addon) if self._addon else None
            connection.sendall(bridge.encode_frame({
                "type": "hello", "ok": True, "protocol": bridge.PROTOCOL, "host_version": __version__,
                "host_session": self.session, "addon": addon}))
            connection.settimeout(IDLE_TIMEOUT)
            while not self._closing.is_set():
                request = bridge.read_frame(stream.read)
                if request is None:
                    return
                response = self._handle(request)
                try:
                    frame = bridge.encode_frame(response)
                except bridge.ProtocolError:
                    frame = bridge.encode_frame(_error(response.get("id"), "response_too_large",
                                                       "The answer exceeds the bridge's 1 MiB message limit."))
                connection.sendall(frame)
        except bridge.ProtocolError as error:
            try:
                connection.sendall(bridge.encode_frame({"type": "error", "error": str(error)}))
            except OSError:
                pass
        except OSError:  # Includes timeouts: an idle or stalled client is dropped.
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
        timeout = max(1.0, min(timeout, bridge.MAX_TIMEOUT))
        host_id = secrets.token_hex(8)
        waiter = (threading.Event(), [])
        with self._lock:
            if len(self._pending) >= MAX_PENDING:
                return _error(request_id, "busy", "Too many bridge requests are in progress.")
            self._pending[host_id] = waiter
        try:
            try:
                self._send_addon({"type": "request", "id": host_id, "op": op, "params": params})
            except bridge.ProtocolError:
                return _error(request_id, "request_too_large", "The request exceeds the bridge's 1 MiB message limit.")
            except (OSError, ValueError):
                return _error(request_id, "addon_disconnected", "Thunderbird closed the bridge.")
            if not waiter[0].wait(timeout):
                return _error(request_id, "timeout", f"Thunderbird did not answer within {int(timeout)} seconds.")
        finally:
            with self._lock:
                self._pending.pop(host_id, None)
        if not waiter[1]:
            return _error(request_id, "addon_disconnected", "Thunderbird closed the bridge.")
        answer = waiter[1][0]
        if answer.get("ok"):
            result = answer.get("result")
            return {"type": "response", "id": request_id, "ok": True,
                    "result": result if isinstance(result, dict) else {}}
        error = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        return _error(request_id, str(error.get("code") or "addon_error")[:64],
                      str(error.get("message") or "The add-on reported an error.")[:2000])

    def _events_after(self, params: dict) -> dict:
        try:
            after = max(0, int(params.get("after") or 0))
            limit = max(1, min(int(params.get("limit") or 100), 500))
        except (TypeError, ValueError):
            after, limit = 0, 100
        reset = params.get("session") not in (None, self.session)
        if reset:
            after = 0  # The cursor belongs to an earlier session.
        with self._lock:
            events = [event for event in self._events if event["seq"] > after][:limit]
            oldest = self._events[0]["seq"] if self._events else self._seq + 1
        # Events between the cursor and the oldest retained one were dropped.
        reset = reset or after + 1 < oldest
        return {"events": events, "next_after": events[-1]["seq"] if events else after,
                "reset": reset, "session": self.session}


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
    host = Host(addon_in, addon_out, bridge.runtime_dir())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        return host.run()
    except RuntimeError as error:
        print(f"thunderbird-mcp bridge: {error}", file=sys.stderr)
        return 1
    finally:
        host.close()


if __name__ == "__main__":
    raise SystemExit(main())
