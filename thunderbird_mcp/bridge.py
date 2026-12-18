"""Optional bridge to a running Thunderbird through this project's add-on.

Nothing here is needed for the default operation, which indexes downloaded mail
and talks IMAP/SMTP itself. When the user installs the add-on from ``addon/``
and Thunderbird is running, these functions ask Thunderbird to search, read and
open compose windows using its own signed-in sessions.

Path of one call::

    MCP server --Unix socket, mutual proof--> native host --native messaging--> add-on

Thunderbird starts the native host (``bridge_host.py``) when the add-on
connects. The host listens on a Unix socket in a user-private directory and
writes the socket's name and a per-session random token to ``endpoint.json``
beside it. This module is the client side and the policy boundary: every
operation is authorized here before it is forwarded, and the add-on only
executes it.

The token is never sent. Client and host each prove knowledge of it with an
HMAC over fresh nonces from both sides, and each checks that the peer runs as
the same user, so a stale or forged endpoint yields "not connected" rather
than a session. The bridge is implemented for Linux only.

Module-level imports stay within the standard library because the native host
imports these helpers at Thunderbird startup.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import re
import secrets
import socket
import stat
import struct
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

PROTOCOL = 2  # between this client and the native host
ADDON_PROTOCOL = 1  # between the native host and the add-on
HOST_NAME = "thunderbird_mcp_bridge"
ADDON_ID = "thunderbird-mcp-bridge@simonjamescarroll.github.io"
# Thunderbird rejects native-host messages above 1 MiB; the same bound is
# applied to every frame in every direction.
MAX_FRAME = 1024 * 1024
# Nothing sent before both sides are authenticated needs more than this.
HANDSHAKE_FRAME = 1024
HANDSHAKE_TIMEOUT = 5.0
ENDPOINT_FILE = "endpoint.json"
ENDPOINT_BYTES = 4096
SOCKET_NAME = re.compile(r"s-[0-9a-f]{8,64}\.sock")
# Tokens, nonces and proofs are lowercase hex; anything else from a peer is
# refused before it reaches an encoder or a comparison.
HEX_SECRET = re.compile(r"[0-9a-f]{32,128}")
HEX_PROOF = re.compile(r"[0-9a-f]{64}")
REFERENCE_PREFIX = "thunderbird://bridge/"

DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 120.0
MAX_RESULTS = 100
MAX_BODY_CHARS = 50_000
MAX_COMPOSE_BODY_CHARS = 200_000
MAX_RECIPIENTS = 100
SEARCH_TIME_LIMIT = 15.0
COMPOSE_MODES = ("new", "reply", "reply_all", "forward")


class ProtocolError(Exception):
    """A peer sent a frame that violates the wire protocol."""


class BridgeError(Exception):
    """The bridge answered with an error, or could not complete a request."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message
        self.searched: list[str] | None = None  # directories looked in, for NotConnected


class NotConnected(BridgeError):
    """No add-on session is reachable; the caller reports setup guidance."""


# --- framing -----------------------------------------------------------------

def encode_frame(message: dict, *, byteorder: str = "big", limit: int = MAX_FRAME) -> bytes:
    """Serialize one message as a 4-byte length followed by UTF-8 JSON."""
    payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if len(payload) > limit:
        raise ProtocolError("frame_too_large")
    return len(payload).to_bytes(4, byteorder) + payload


def _read_exact(read, size: int) -> bytes | None:
    """Read exactly size bytes; None when the stream ended before the first."""
    chunks = []
    remaining = size
    while remaining:
        chunk = read(remaining)
        if not chunk:
            if remaining == size:
                return None
            raise ProtocolError("truncated_frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(read, *, byteorder: str = "big", limit: int = MAX_FRAME) -> dict | None:
    """Read one framed JSON object; None on a clean end of stream.

    The declared length is checked before any payload is read, so an oversized
    frame is refused without buffering it.
    """
    header = _read_exact(read, 4)
    if header is None:
        return None
    size = int.from_bytes(header, byteorder)
    if size > limit:
        raise ProtocolError("frame_too_large")
    payload = _read_exact(read, size) if size else b""
    if payload is None:
        raise ProtocolError("truncated_frame")
    try:
        message = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProtocolError("invalid_json") from None
    if not isinstance(message, dict):
        raise ProtocolError("invalid_message")
    return message


class Channel:
    """Frames over a connected socket, all bounded by one movable deadline.

    A socket timeout restarts with every chunk received, so a peer sending one
    byte at a time could hold a connection indefinitely. Here every read and
    write gets only the time left until ``deadline`` (a ``time.monotonic``
    value) and raises ``socket.timeout`` once it has passed.
    """

    def __init__(self, connection: socket.socket, deadline: float):
        self.connection = connection
        self.deadline = deadline

    def _remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("deadline passed")
        return remaining

    def _read(self, size: int) -> bytes:
        self.connection.settimeout(self._remaining())
        return self.connection.recv(min(size, 65536))

    def receive(self, limit: int = MAX_FRAME) -> dict | None:
        return read_frame(self._read, limit=limit)

    def send(self, message: dict, limit: int = MAX_FRAME) -> None:
        frame = encode_frame(message, limit=limit)
        self.connection.settimeout(self._remaining())
        self.connection.sendall(frame)  # the timeout covers the whole send


def proof(token: str, role: str, client_nonce: str, host_nonce: str) -> str:
    """What one side sends to show it holds the session token.

    The role label keeps a host's proof from being replayed as a client's, and
    the two nonces keep either from being replayed in another handshake.
    """
    message = "\0".join((role, client_nonce, host_nonce)).encode("utf-8")
    return hmac.new(token.encode("utf-8"), message, "sha256").hexdigest()


def valid_nonce(value) -> bool:
    return isinstance(value, str) and HEX_SECRET.fullmatch(value) is not None


def proof_matches(value, expected: str) -> bool:
    """Compare a peer's proof in constant time; any other shape is a mismatch."""
    return (isinstance(value, str) and HEX_PROOF.fullmatch(value) is not None
            and hmac.compare_digest(value.encode("ascii"), expected.encode("ascii")))


def peer_uid(connection: socket.socket) -> int | None:
    """The user ID of the process at the other end of a Unix socket."""
    try:
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", credentials)[1]
    except (OSError, AttributeError, struct.error):
        return None


# --- private endpoint ----------------------------------------------------------

def supported() -> bool:
    return sys.platform.startswith("linux")


RUNTIME_REQUIREMENT = (
    "The add-on bridge needs a private per-user runtime directory, as systemd-logind provides: "
    "$XDG_RUNTIME_DIR or /run/user/<uid>, owned by this user and closed to group and others. "
    "TB_MCP_BRIDGE_DIR can name another directory; it must then be set for Thunderbird and the "
    "MCP server alike.")


def _private_base(path: Path) -> bool:
    try:
        state = path.lstat()
    except OSError:
        return False
    return (path.is_absolute() and stat.S_ISDIR(state.st_mode) and state.st_uid == os.getuid()
            and not state.st_mode & 0o077)


def runtime_bases() -> list[Path]:
    """The runtime directories considered, in order: $XDG_RUNTIME_DIR, then /run/user/<uid>.

    Both are tried because the native host inherits Thunderbird's environment
    and the MCP server its client's, which may lack or differ in the variable.
    """
    bases = [Path(os.environ["XDG_RUNTIME_DIR"])] if os.environ.get("XDG_RUNTIME_DIR") else []
    bases.append(Path(f"/run/user/{os.getuid()}"))
    return list(dict.fromkeys(bases))


def runtime_dirs() -> list[Path]:
    """Directories that may hold the current session's endpoint, best first.

    ``<runtime>/thunderbird-mcp/bridge`` for each runtime base that exists, is
    this user's and is closed to group and others. The host publishes in the
    first and the client looks in each. An empty list means the bridge is
    unavailable (see RUNTIME_REQUIREMENT). TB_MCP_BRIDGE_DIR replaces the list
    for both.
    """
    override = os.environ.get("TB_MCP_BRIDGE_DIR")
    if override:
        return [Path(override).expanduser()]
    return [base / "thunderbird-mcp/bridge" for base in runtime_bases() if _private_base(base)]


def plain_path(path: Path) -> bool:
    """Absolute and free of ``..``, so the path checked is the path the kernel opens."""
    path = Path(path)
    return path.is_absolute() and ".." not in path.parts


def path_is_trusted(path: Path) -> bool:
    """Whether only this user or root can change what a directory path names.

    Every directory on the way must belong to root or this user and must not
    be writable by group or others, except a sticky directory owned by root
    (such as /tmp) whose entry on the path belongs to root or this user.
    Symbolic links on the way are followed and their targets held to the same
    rule. A relative path, or one with ``..`` in it, is not trusted.
    """
    if not plain_path(path):
        return False
    uid = os.getuid()
    parts = list(Path(path).parts)
    current = parts.pop(0)
    try:
        state = os.lstat(current)
        for _ in range(200):
            if not stat.S_ISDIR(state.st_mode) or state.st_uid not in (0, uid):
                return False
            if not parts:
                return True
            name = parts.pop(0)
            if name == "..":  # only from a link target; current is already resolved
                current = os.path.dirname(current) or "/"
                state = os.lstat(current)
                continue
            child = os.path.join(current, name)
            child_state = os.lstat(child)
            if state.st_mode & 0o022 and not (state.st_mode & stat.S_ISVTX and state.st_uid == 0
                                              and child_state.st_uid in (0, uid)):
                return False
            if stat.S_ISLNK(child_state.st_mode):
                target = Path(os.readlink(child))
                if target.is_absolute():
                    current, state = target.anchor, os.lstat(target.anchor)
                    parts = [*target.parts[1:], *parts]
                else:
                    parts = [*target.parts, *parts]
                continue
            current, state = child, child_state
    except OSError:
        return False
    return False


def open_private_dir(path: Path) -> int:
    """Open the bridge directory and return a descriptor for everything else.

    The directory is opened once, without following a link in its last
    component, and its owner and mode are checked on the open descriptor. The
    endpoint file is then read, and the socket reached, relative to that
    descriptor, so what was checked is what is used even if the path is
    replaced meanwhile. Raises FileNotFoundError when there is no such
    directory and PermissionError when it cannot be trusted.
    """
    path = Path(path)
    if not plain_path(path):
        raise PermissionError(f"The bridge directory {path} must be an absolute path without '..'")
    if not os.path.lexists(path):
        raise FileNotFoundError(str(path))
    if not path_is_trusted(path):
        raise PermissionError(f"Another user could redirect the bridge directory {path}")
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    state = os.fstat(descriptor)
    if state.st_uid != os.getuid() or state.st_mode & 0o077:
        os.close(descriptor)
        raise PermissionError(f"The bridge directory {path} is not private to this user")
    return descriptor


def socket_address(directory: int, name: str) -> str:
    """Address of a socket inside an open directory, independent of its path."""
    return f"/proc/self/fd/{directory}/{name}"


def read_endpoint_at(directory: int) -> dict | None:
    """Read the endpoint advertised in an open bridge directory, if trustworthy."""
    try:
        descriptor = os.open(ENDPOINT_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    except OSError:
        return None
    try:
        state = os.fstat(descriptor)
        if (not stat.S_ISREG(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & 0o077
                or state.st_size > ENDPOINT_BYTES):
            return None
        endpoint = json.loads(os.read(descriptor, ENDPOINT_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(descriptor)
    if (not isinstance(endpoint, dict) or endpoint.get("protocol") != PROTOCOL
            or not isinstance(endpoint.get("token"), str) or not HEX_SECRET.fullmatch(endpoint["token"])
            or not isinstance(endpoint.get("socket"), str) or not SOCKET_NAME.fullmatch(endpoint["socket"])):
        return None
    return endpoint


def read_endpoint(directory: Path | None = None) -> dict | None:
    """Return the first advertised endpoint that can be trusted, or None."""
    if not supported():
        return None
    for candidate in ([Path(directory)] if directory is not None else runtime_dirs()):
        try:
            descriptor = open_private_dir(candidate)
        except OSError:
            continue
        try:
            endpoint = read_endpoint_at(descriptor)
        finally:
            os.close(descriptor)
        if endpoint is not None:
            return endpoint
    return None


def _open_session(directory: Path, deadline: float) -> tuple[Channel, dict]:
    """Connect to the host advertised in one directory and authenticate both ways."""
    try:
        descriptor = open_private_dir(directory)
    except FileNotFoundError:
        raise NotConnected("no_endpoint", "No bridge session is advertised.") from None
    except OSError:
        raise NotConnected("untrusted_directory", "The bridge directory is not private to this user.") from None
    connection = None
    try:
        endpoint = read_endpoint_at(descriptor)
        if endpoint is None:
            raise NotConnected("no_endpoint", "No bridge session is advertised.")
        try:
            state = os.stat(endpoint["socket"], dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISSOCK(state.st_mode) or state.st_uid != os.getuid():
                raise OSError("not this user's socket")
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.settimeout(max(0.05, deadline - time.monotonic()))
            connection.connect(socket_address(descriptor, endpoint["socket"]))
        except OSError:
            raise NotConnected("stale_endpoint", "The bridge endpoint is no longer listening.") from None
        untrusted = NotConnected("untrusted_endpoint", "The bridge endpoint did not prove it belongs to this session.")
        if peer_uid(connection) != os.getuid():
            raise untrusted
        channel = Channel(connection, min(deadline, time.monotonic() + HANDSHAKE_TIMEOUT))
        try:
            client_nonce = secrets.token_hex(32)
            channel.send({"type": "hello", "protocol": PROTOCOL, "nonce": client_nonce})
            challenge = channel.receive(HANDSHAKE_FRAME)
            # The host must prove it holds the token before anything else is
            # said to it; the token itself is never sent.
            if (challenge is None or challenge.get("type") != "challenge" or not valid_nonce(challenge.get("nonce"))
                    or not proof_matches(challenge.get("proof"), proof(endpoint["token"], "host", client_nonce,
                                                                       challenge["nonce"]))):
                raise untrusted
            channel.send({"type": "auth", "proof": proof(endpoint["token"], "client", client_nonce,
                                                         challenge["nonce"])})
            hello = channel.receive(64 * 1024)
        except (OSError, ProtocolError):
            raise untrusted from None
        if hello is None or hello.get("type") != "hello" or not hello.get("ok"):
            raise NotConnected("handshake_failed", "The bridge host refused the connection.")
        if not hello.get("addon"):
            raise NotConnected("addon_not_ready", "The add-on has not introduced itself yet.")
        channel.deadline = deadline
        connection = None  # now owned by the caller
        return channel, hello
    finally:
        os.close(descriptor)
        if connection is not None:
            connection.close()


def call(op: str, params: dict | None = None, *, timeout: float = DEFAULT_TIMEOUT,
         directory: Path | None = None) -> tuple[dict, dict]:
    """Run one operation and return (result, session description).

    A new mutually authenticated connection is used per call, so a restarted
    Thunderbird is picked up without any state here. Responses are matched to
    their request by ID. ``timeout`` bounds the whole exchange, from connecting
    to the last byte of the answer, however slowly a peer sends.
    """
    timeout = max(1.0, min(float(timeout), MAX_TIMEOUT))
    deadline = time.monotonic() + timeout
    if not supported():
        raise NotConnected("unsupported_platform", "The add-on bridge is implemented for Linux only.")
    candidates = [Path(directory)] if directory is not None else runtime_dirs()
    if not candidates:
        failure = NotConnected("no_runtime_dir", RUNTIME_REQUIREMENT)
        failure.searched = [str(base) for base in runtime_bases()]
        raise failure
    failure = None
    for candidate in candidates:
        try:
            channel, hello = _open_session(candidate, deadline)
            break
        except NotConnected as error:
            if failure is None or failure.code == "no_endpoint":
                failure = error
    else:
        failure = failure or NotConnected("no_endpoint", "No bridge session is advertised.")
        failure.searched = [str(candidate) for candidate in candidates]
        raise failure
    try:
        request_id = uuid.uuid4().hex
        # The host waits a little less than this client does, so that its
        # clear answer about a slow Thunderbird arrives before the deadline.
        host_ms = int(max(0.2, deadline - time.monotonic() - 0.5) * 1000)
        channel.send({"type": "request", "id": request_id, "op": op,
                      "params": params or {}, "timeout_ms": host_ms})
        while True:
            response = channel.receive()
            if response is None:
                raise BridgeError("connection_closed", "The bridge closed the connection before answering.")
            if response.get("type") == "response" and response.get("id") == request_id:
                break
        if not response.get("ok"):
            error = response.get("error") if isinstance(response.get("error"), dict) else {}
            raise BridgeError(str(error.get("code") or "bridge_error"),
                              str(error.get("message") or "The bridge reported an error."))
        result = response.get("result")
        return (result if isinstance(result, dict) else {}), hello
    except socket.timeout:
        raise BridgeError("timeout", f"Thunderbird did not answer within {int(timeout)} seconds.") from None
    except ProtocolError as error:
        code = "request_too_large" if str(error) == "frame_too_large" else "protocol_error"
        raise BridgeError(code, "The bridge exchange violated the wire protocol: " + str(error)) from None
    except OSError:
        raise NotConnected("connection_lost", "The bridge connection was lost.") from None
    finally:
        channel.connection.close()


# --- results -------------------------------------------------------------------

NOT_CONNECTED_STEPS = [
    "Install the add-on: in Thunderbird open Add-ons and Themes, choose 'Install Add-on From File' "
    "(or Debug Add-ons > Load Temporary Add-on) and select the project's addon/ directory or its packed .xpi.",
    "Register the native-messaging host once: thunderbird-mcp-setup --bridge --apply",
    "Keep Thunderbird running; the add-on reconnects within a minute.",
    "A Snap or Flatpak build of Thunderbird is confined and is not expected to reach the host: "
    "the bridge has not been made to work with those builds.",
    "Every other tool works without the bridge.",
]


def _not_connected(error: NotConnected) -> dict:
    result = {"connected": False, "error": "bridge_not_connected", "reason": error.code,
              "message": "The Thunderbird add-on bridge is not connected. It is optional: it needs the "
                         "project's add-on installed and Thunderbird running.",
              "next_steps": NOT_CONNECTED_STEPS}
    if error.code == "no_runtime_dir":
        result["detail"] = error.message
    if error.searched is not None:
        result["searched"] = error.searched  # paths only, never their contents
    return result


def _failure(error: BridgeError) -> dict:
    if isinstance(error, NotConnected):
        return _not_connected(error)
    return {"connected": True, "error": error.code, "message": error.message}


def _allowed_accounts() -> frozenset[str] | None:
    from . import policy
    return policy.current().accounts


def make_reference(account: str, session: str, message_id: int) -> str:
    return f"{REFERENCE_PREFIX}{quote(account, safe='')}/{quote(session, safe='')}/{int(message_id)}"


def parse_reference(reference: str) -> tuple[str, str, int]:
    """Split a bridge reference into (account, session, Thunderbird message ID)."""
    if not isinstance(reference, str) or not reference.startswith(REFERENCE_PREFIX):
        raise ValueError("Use a thunderbird://bridge/ reference returned by bridge_search")
    parts = urlsplit(reference).path.strip("/").split("/")
    if len(parts) != 3 or not parts[2].isdigit() or not parts[0] or not parts[1]:
        raise ValueError("Malformed bridge reference; search again with bridge_search")
    return unquote(parts[0]), unquote(parts[1]), int(parts[2])


def _row(row: dict, session: str) -> dict:
    """Attach our reference to one header row from the add-on."""
    folder = row.get("folder") if isinstance(row.get("folder"), dict) else {}
    account = folder.get("account_id")
    reference = (make_reference(account, session, row["id"])
                 if isinstance(account, str) and isinstance(row.get("id"), int) else None)
    return {"reference": reference, "account": account, "folder": folder.get("path"),
            "folder_id": folder.get("folder_id"), "special_use": folder.get("special_use") or [],
            **{key: row.get(key) for key in ("date", "from", "to", "cc", "subject", "message_id",
                                             "read", "flagged", "tags", "size")}}


def _epoch_ms(value: str | None, *, end_of_day: bool) -> int | None:
    """Convert an ISO date or date-time to epoch milliseconds in local time."""
    if value is None:
        return None
    text = value.strip()
    try:
        if len(text) == 10:
            day = dt.date.fromisoformat(text)
            moment = dt.datetime.combine(day + dt.timedelta(days=1) if end_of_day else day, dt.time())
        else:
            moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Dates must be ISO dates (YYYY-MM-DD) or date-times") from None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return int(moment.timestamp() * 1000)


def _addresses(name: str, values: list[str] | None) -> list[str]:
    values = [] if values is None else values
    if not isinstance(values, list) or len(values) > MAX_RECIPIENTS:
        raise ValueError(f"{name} must be a list of at most {MAX_RECIPIENTS} addresses")
    for value in values:
        if (not isinstance(value, str) or not value.strip() or len(value) > 512
                or any(ord(char) < 32 for char in value)):
            raise ValueError(f"{name} contains an invalid address")
    return [value.strip() for value in values]


# --- operations ------------------------------------------------------------------

def status() -> dict:
    """Report whether the add-on is connected and which accounts it sees."""
    from . import policy
    allowed = _allowed_accounts()
    policy.require("read", tool="bridge_status", account=None if allowed is None else next(iter(allowed), None))
    try:
        result, hello = call("status", timeout=10.0)
    except BridgeError as error:
        return _failure(error)
    accounts = [account for account in result.get("accounts") or []
                if isinstance(account, dict) and (allowed is None or account.get("account_id") in allowed)]
    return {"connected": True, "transport": "native-messaging", "protocol": hello.get("protocol"),
            "session": result.get("session"), "thunderbird": result.get("thunderbird"),
            "addon": result.get("addon"), "host_version": hello.get("host_version"),
            "accounts": accounts, "capabilities": result.get("capabilities") or [],
            "sends_mail": False}


def search(query: str = "", limit: int = 20, account: str | None = None, folder: str | None = None,
           since: str | None = None, until: str | None = None, unread: bool | None = None,
           sender: str | None = None, recipient: str | None = None, body: bool = False,
           flagged: bool | None = None) -> dict:
    """Search the messages Thunderbird knows about and return header rows."""
    from . import policy
    if not 1 <= limit <= MAX_RESULTS:
        raise ValueError(f"limit must be between 1 and {MAX_RESULTS}")
    if len(query) > 500:
        raise ValueError("query is too long")
    folder_id = folder_path = None
    if folder:
        if "://" in folder:
            folder_id = folder
            folder_account = folder.split("://", 1)[0]
            if account is not None and account != folder_account:
                raise policy.PolicyError("The selected account does not match the folder")
            account = folder_account
        elif account is None:
            raise ValueError("Select an account with a folder path, or pass a folder_id from an earlier result")
        else:
            folder_path = folder
    policy.require("read", tool="bridge_search", account=account)
    params = {"query": query, "limit": limit, "account_id": account, "folder_id": folder_id,
              "folder_path": folder_path, "from_ms": _epoch_ms(since, end_of_day=False),
              "to_ms": _epoch_ms(until, end_of_day=True), "unread": unread, "flagged": flagged, "sender": sender,
              "recipient": recipient, "body": bool(body), "time_limit_ms": int(SEARCH_TIME_LIMIT * 1000)}
    try:
        result, _ = call("search", params, timeout=SEARCH_TIME_LIMIT + 15.0)
    except BridgeError as error:
        return {**_failure(error), "results": [], "count": 0}
    session = str(result.get("session") or "")
    allowed = _allowed_accounts()
    rows = [_row(row, session) for row in result.get("messages") or [] if isinstance(row, dict)]
    if flagged is not None and any(row["flagged"] is not flagged for row in rows):
        # An add-on installed before this filter existed ignores it; its
        # unfiltered answer must not pass for the starred messages.
        return {**_failure(BridgeError("addon_outdated", "The installed bridge add-on does not filter by flagged; "
                                       "update it with thunderbird-mcp-setup --bridge --apply.")),
                "results": [], "count": 0}
    # The add-on is asked for one account, but its answer is not trusted to
    # have honoured that: rows from any other account are dropped here.
    rows = [row for row in rows if row["reference"] and (account is None or row["account"] == account)
            and (allowed is None or row["account"] in allowed)][:limit]
    response = {"connected": True, "count": len(rows), "results": rows,
                "complete": bool(result.get("complete")), "scanned": result.get("scanned"),
                "matched": result.get("matched"), "searched_bodies": bool(body),
                "source": "thunderbird-addon"}
    if not response["complete"]:
        # Thunderbird scans folder by folder in its own order; say where it
        # stopped, since everything after that point was not looked at.
        where = result.get("stopped_in") if isinstance(result.get("stopped_in"), dict) else {}
        reached = where.get("account_id")
        visible = isinstance(reached, str) and (account is None or reached == account) \
            and (allowed is None or reached in allowed)
        response["stopped"] = result.get("stopped") or "time_limit"
        response["stopped_in"] = {"account": reached, "folder": where.get("path")} if visible else None
        response["notice"] = (
            "The scan was cut short: the results are the newest matches among the messages scanned so far, "
            "not of the whole mailbox. The folder it stopped in may be partly searched and the folders "
            "after it were not searched. Narrow the search by account, folder or dates.")
    return response


def get_message(reference: str, max_body_chars: int = 8_000) -> dict:
    """Read one message by bridge reference without changing its read state."""
    from . import policy
    account, session, message_id = parse_reference(reference)
    if not 0 <= max_body_chars <= MAX_BODY_CHARS:
        raise ValueError(f"max_body_chars must be between 0 and {MAX_BODY_CHARS}")
    policy.require("read", tool="bridge_get_message", account=account)
    try:
        result, _ = call("get_message", {"session": session, "message_id": message_id,
                                         "expected_account_id": account, "max_body_chars": max_body_chars})
    except BridgeError as error:
        return _failure(error)
    if result.get("account_id") != account:
        raise policy.PolicyError("The bridge returned a message from another account")
    return {"connected": True, "reference": reference, "account": account,
            **{key: result.get(key) for key in (
                "folder", "folder_id", "headers", "read", "flagged", "tags", "size", "body",
                "body_format", "body_truncated", "body_chars", "encrypted", "attachments",
                "attachments_truncated", "read_state_unchanged")},
            "source": "thunderbird-addon"}


def compose(mode: str = "new", to: list[str] | None = None, subject: str | None = None,
            body: str = "", cc: list[str] | None = None, bcc: list[str] | None = None,
            reference: str | None = None, account: str | None = None, identity: str | None = None,
            save_as_draft: bool = False) -> dict:
    """Open a compose window in Thunderbird for review, or save it as a draft.

    Nothing is sent: the add-on has no permission to send and no such operation.
    """
    from . import policy
    if mode not in COMPOSE_MODES:
        raise ValueError("mode must be one of " + ", ".join(COMPOSE_MODES))
    if len(body) > MAX_COMPOSE_BODY_CHARS:
        raise ValueError(f"body exceeds {MAX_COMPOSE_BODY_CHARS} characters")
    if subject is not None and (len(subject) > 998 or any(ord(char) < 32 for char in subject)):
        raise ValueError("subject is too long or contains control characters")
    params = {"mode": mode, "to": _addresses("to", to), "cc": _addresses("cc", cc),
              "bcc": _addresses("bcc", bcc), "subject": subject, "body": body,
              "identity_id": identity, "save_as_draft": bool(save_as_draft)}
    if mode == "new":
        if reference is not None:
            raise ValueError("A new message takes no reference; use mode reply, reply_all or forward")
    else:
        if reference is None:
            raise ValueError(f"mode {mode} needs the reference of the original message")
        reference_account, session, message_id = parse_reference(reference)
        if account is not None and account != reference_account:
            raise policy.PolicyError("The selected account does not match the message reference")
        account = reference_account
        params.update(session=session, message_id=message_id, expected_account_id=account)
        if mode == "forward" and not params["to"]:
            raise ValueError("A forward needs explicit recipients")
    allowed = _allowed_accounts()
    params["account_id"] = account
    params["require_account_identity"] = allowed is not None
    policy.require("draft", tool="bridge_compose", account=account)
    if allowed is not None and save_as_draft:
        # Thunderbird saves a draft in the folder configured for the identity,
        # which may belong to another account (Local Folders is common), and no
        # official API reports that folder before the draft is written.
        raise policy.PolicyError(
            "With TB_MCP_ACCOUNTS set, a draft cannot be saved through the bridge because the folder "
            "Thunderbird would save it in cannot be checked beforehand. Call again without save_as_draft "
            "to open a compose window for the user to review and save.")
    try:
        result, _ = call("compose", params, timeout=45.0)
    except BridgeError as error:
        return _failure(error)
    if allowed is not None and result.get("identity_account_id") not in allowed:
        raise policy.PolicyError("Thunderbird composed with an identity outside the permitted accounts")
    session = str(result.get("session") or "")
    draft = result.get("draft") if isinstance(result.get("draft"), dict) else None
    if draft is not None and allowed is not None:
        draft = None  # never describe a message outside the permitted accounts
    return {"connected": True, "sent": False, "mode": mode,
            "state": "saved_as_draft" if draft else "open_for_review",
            "account": result.get("identity_account_id"), "identity": result.get("identity_id"),
            "from": result.get("from"), "to": result.get("to"), "cc": result.get("cc"),
            "bcc": result.get("bcc"), "subject": result.get("subject"),
            "draft": _row(draft, session) if draft else None,
            "window_open": bool(result.get("window_open")),
            "next": ("The draft is in Thunderbird's Drafts folder; the user reviews and sends it there."
                     if draft else "A compose window is open in Thunderbird; the user reviews and sends it there.")}


# --- events ----------------------------------------------------------------------

def index_folder(account_id: str | None, path: str | None) -> str | None:
    """Name the local index folder for a Thunderbird account folder, if found.

    The add-on reports folders as (account key, path). The index names folders
    after their files: ``<store directory>/<file path>``. The store directory
    comes from prefs.js and the path is assumed to be the file path, which
    holds for ordinary folders but not always (Thunderbird hashes or rewrites
    some file names). So the name is returned only when that exact folder file
    with its ``.msf`` summary exists in the profile the index reads; otherwise
    None, and the caller should fall back to an unscoped refresh.
    """
    if not account_id or not path or not path.strip("/"):
        return None
    from . import profile as _profile
    try:
        root = _profile.find_profile()
        prefs = _profile.read_prefs(root)
        server = prefs.get(f"mail.account.{account_id}.server")
        if not isinstance(server, str):
            return None
        relative = prefs.get(f"mail.server.{server}.directory-rel")
        absolute = prefs.get(f"mail.server.{server}.directory")
        if isinstance(relative, str) and relative.startswith("[ProfD]"):
            store = root / relative[len("[ProfD]"):].lstrip("/\\")
        elif isinstance(absolute, str) and absolute:
            store = Path(absolute).expanduser()
        else:
            return None
        parts = path.strip("/").split("/")
        if any(part in ("", ".", "..") for part in parts):
            return None
        target = store.joinpath(*[part + ".sbd" for part in parts[:-1]], parts[-1])
        if not target.exists() or not target.with_name(target.name + ".msf").is_file():
            return None
        return _profile._folder_name(root, target, _profile.mail_stores(root))
    except (OSError, RuntimeError, ValueError):
        return None


def _decode_cursor(cursor: str | None) -> tuple[str | None, dict]:
    if cursor is None:
        return None, {}
    try:
        value = json.loads(cursor)
        positions = {str(name): int(seq) for name, seq in value["after"].items()}
        return str(value["session"]), positions
    except (ValueError, TypeError, KeyError, AttributeError):
        return "unknown", {}  # an unusable cursor reads as a changed session


def folder_events(cursor: str | None = None, limit: int = 100) -> dict:
    """Return folder-change events the add-on reported since a cursor.

    For the search-freshness work: pass the ``cursor`` of the previous call
    (None the first time) and refresh each distinct ``index_folder`` (for
    example ``index.reindex(folder=name)``). Events are kept in the native
    host's memory only, the latest 500 per account of one Thunderbird session,
    so they are a hint: ``reset`` is true when the session changed or older
    events were dropped, and then a normal incremental reindex is the safe
    response. The cursor is opaque and only meaningful to this function.

    Each event has ``time`` (epoch seconds), ``event`` (new_mail, folder_info,
    messages_moved, messages_copied, messages_deleted, folder_created,
    folder_renamed or folder_deleted), ``account``, ``folder`` (Thunderbird's
    path within the account) and ``index_folder``. ``index_folder`` is None
    when the folder has no matching file in the indexed profile; see
    index_folder for why that mapping is not guaranteed.

    Under TB_MCP_ACCOUNTS only the permitted accounts' streams are read. Each
    account has its own stream and counter, so the events, cursor and
    ``reset`` a restricted caller sees do not depend on other accounts.
    """
    from . import policy
    allowed = _allowed_accounts()
    policy.require("read", tool="bridge_status", account=None if allowed is None else next(iter(allowed), None))
    limit = max(1, min(int(limit), 500))
    session, positions = _decode_cursor(cursor)
    if allowed is not None:
        positions = {name: seq for name, seq in positions.items() if name in allowed}
    try:
        result, _ = call("host.events", {"accounts": None if allowed is None else sorted(allowed),
                                         "cursor": positions, "session": session, "limit": limit},
                         timeout=10.0)
    except BridgeError as error:
        return {**_failure(error), "events": [], "cursor": cursor, "reset": False}
    events = []
    names: dict[tuple, str | None] = {}
    for item in result.get("events") or []:
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        folder = data.get("folder") if isinstance(data.get("folder"), dict) else {}
        account, path = item.get("account") or None, folder.get("path")
        if allowed is not None and account not in allowed:
            continue
        if (account, path) not in names:
            names[(account, path)] = index_folder(account, path)
        events.append({"time": item.get("time"), "event": item.get("event"),
                       "account": account, "folder": path, "special_use": folder.get("special_use") or [],
                       "index_folder": names[(account, path)],
                       **{key: data[key] for key in ("count", "total", "unread") if key in data}})
    after = result.get("cursor") if isinstance(result.get("cursor"), dict) else {}
    if allowed is not None:
        after = {name: seq for name, seq in after.items() if name in allowed}
    return {"connected": True, "events": events, "reset": bool(result.get("reset")),
            "cursor": json.dumps({"session": result.get("session"), "after": after}, sort_keys=True)}
