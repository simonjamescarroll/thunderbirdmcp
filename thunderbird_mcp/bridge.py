"""Optional bridge to a running Thunderbird through this project's add-on.

Nothing here is needed for the default operation, which indexes downloaded mail
and talks IMAP/SMTP itself. When the user installs the add-on from ``addon/``
and Thunderbird is running, these functions ask Thunderbird to search, read and
open compose windows using its own signed-in sessions.

Path of one call::

    MCP server --local socket + token--> native host --native messaging--> add-on

Thunderbird starts the native host (``bridge_host.py``) when the add-on
connects. The host listens on a user-private local endpoint and writes its
address and a per-session random token to ``endpoint.json`` beside it. This
module is the client side and the policy boundary: every operation is
authorized here before it is forwarded, and the add-on only executes it.

Module-level imports stay within the standard library because the native host
imports the framing helpers at Thunderbird startup.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import stat
import sys
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

PROTOCOL = 1
HOST_NAME = "thunderbird_mcp_bridge"
ADDON_ID = "thunderbird-mcp-bridge@simonjamescarroll.github.io"
# Thunderbird rejects native-host messages above 1 MiB; the same bound is
# applied to every frame in every direction.
MAX_FRAME = 1024 * 1024
ENDPOINT_FILE = "endpoint.json"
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
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("invalid_json") from None
    if not isinstance(message, dict):
        raise ProtocolError("invalid_message")
    return message


# --- private endpoint ----------------------------------------------------------

def runtime_dir() -> Path:
    """Directory holding the endpoint file and socket of the current session.

    It is derived from the home directory only, not from XDG variables: the
    native host inherits Thunderbird's environment and the MCP server its
    client's, and both must agree. TB_MCP_BRIDGE_DIR overrides it for both.
    """
    override = os.environ.get("TB_MCP_BRIDGE_DIR")
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local and Path(local).is_absolute() else home / "AppData/Local"
        return base / "thunderbird-mcp/bridge"
    if sys.platform == "darwin":
        return home / "Library/Application Support/thunderbird-mcp/bridge"
    return home / ".local/state/thunderbird-mcp/bridge"


def is_private(path: Path, *, directory: bool) -> bool:
    """Whether path is the current user's own and closed to everyone else."""
    try:
        state = path.lstat()
    except OSError:
        return False
    if not (stat.S_ISDIR(state.st_mode) if directory else stat.S_ISREG(state.st_mode)):
        return False
    if os.name != "posix":
        return True  # Per-user profile directories carry the ACL on Windows.
    return state.st_uid == os.getuid() and not state.st_mode & 0o077


def read_endpoint(directory: Path | None = None) -> dict | None:
    """Return the advertised endpoint, or None when none can be trusted."""
    directory = runtime_dir() if directory is None else directory
    path = directory / ENDPOINT_FILE
    if not is_private(directory, directory=True) or not is_private(path, directory=False):
        return None
    try:
        endpoint = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(endpoint, dict) or endpoint.get("protocol") != PROTOCOL
            or not isinstance(endpoint.get("token"), str)):
        return None
    return endpoint


def _connect(endpoint: dict, timeout: float) -> socket.socket:
    if endpoint.get("transport") == "unix" and hasattr(socket, "AF_UNIX"):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        address = endpoint.get("path")
    elif endpoint.get("transport") == "tcp":
        connection = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        address = ("127.0.0.1", endpoint.get("port"))
    else:
        raise NotConnected("unsupported_endpoint", "The bridge endpoint uses an unknown transport.")
    try:
        connection.settimeout(timeout)
        connection.connect(address)
    except (OSError, TypeError, ValueError):
        connection.close()
        raise NotConnected("stale_endpoint", "The bridge endpoint is no longer listening.") from None
    return connection


def call(op: str, params: dict | None = None, *, timeout: float = DEFAULT_TIMEOUT,
         directory: Path | None = None) -> tuple[dict, dict]:
    """Run one operation and return (result, session description).

    A new authenticated connection is used per call, so a restarted Thunderbird
    is picked up without any state here. Responses are matched to their request
    by ID, and the whole exchange is bounded by timeout.
    """
    timeout = max(1.0, min(float(timeout), MAX_TIMEOUT))
    endpoint = read_endpoint(directory)
    if endpoint is None:
        raise NotConnected("no_endpoint", "No bridge session is advertised.")
    # The host applies the same limit and answers with a clear error; the
    # socket waits slightly longer so that answer is the one reported.
    connection = _connect(endpoint, timeout + 2.0)
    try:
        stream = connection.makefile("rb")
        connection.sendall(encode_frame({"type": "hello", "protocol": PROTOCOL, "token": endpoint["token"]}))
        hello = read_frame(stream.read)
        if hello is None or hello.get("type") != "hello" or not hello.get("ok"):
            raise NotConnected((hello or {}).get("error", "handshake_failed"),
                               "The bridge host refused the connection.")
        if not hello.get("addon"):
            raise NotConnected("addon_not_ready", "The add-on has not introduced itself yet.")
        request_id = uuid.uuid4().hex
        connection.sendall(encode_frame({"type": "request", "id": request_id, "op": op,
                                         "params": params or {}, "timeout_ms": int(timeout * 1000)}))
        while True:
            response = read_frame(stream.read)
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
        connection.close()


# --- results -------------------------------------------------------------------

NOT_CONNECTED_STEPS = [
    "Install the add-on: in Thunderbird open Add-ons and Themes, choose 'Install Add-on From File' "
    "(or Debug Add-ons > Load Temporary Add-on) and select the project's addon/ directory or its packed .xpi.",
    "Register the native-messaging host once: thunderbird-mcp-setup --bridge --apply",
    "Keep Thunderbird running; the add-on reconnects within a minute.",
    "Every other tool works without the bridge.",
]


def _not_connected(error: NotConnected) -> dict:
    return {"connected": False, "error": "bridge_not_connected", "reason": error.code,
            "message": "The Thunderbird add-on bridge is not connected. It is optional: it needs the "
                       "project's add-on installed and Thunderbird running.",
            "next_steps": NOT_CONNECTED_STEPS}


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
           sender: str | None = None, recipient: str | None = None, body: bool = False) -> dict:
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
              "to_ms": _epoch_ms(until, end_of_day=True), "unread": unread, "sender": sender,
              "recipient": recipient, "body": bool(body), "time_limit_ms": int(SEARCH_TIME_LIMIT * 1000)}
    try:
        result, _ = call("search", params, timeout=SEARCH_TIME_LIMIT + 15.0)
    except BridgeError as error:
        return {**_failure(error), "results": [], "count": 0}
    session = str(result.get("session") or "")
    allowed = _allowed_accounts()
    rows = [_row(row, session) for row in result.get("messages") or [] if isinstance(row, dict)]
    # The add-on is asked for one account, but its answer is not trusted to
    # have honoured that: rows from any other account are dropped here.
    rows = [row for row in rows if row["reference"] and (account is None or row["account"] == account)
            and (allowed is None or row["account"] in allowed)][:limit]
    return {"connected": True, "count": len(rows), "results": rows,
            "complete": bool(result.get("complete")), "scanned": result.get("scanned"),
            "matched": result.get("matched"), "searched_bodies": bool(body),
            "source": "thunderbird-addon"}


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
    params["account_id"] = account
    params["require_account_identity"] = _allowed_accounts() is not None
    policy.require("draft", tool="bridge_compose", account=account)
    try:
        result, _ = call("compose", params, timeout=45.0)
    except BridgeError as error:
        return _failure(error)
    allowed = _allowed_accounts()
    if allowed is not None and result.get("identity_account_id") not in allowed:
        raise policy.PolicyError("Thunderbird composed with an identity outside the permitted accounts")
    session = str(result.get("session") or "")
    draft = result.get("draft") if isinstance(result.get("draft"), dict) else None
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


def folder_events(after: int = 0, limit: int = 100, session: str | None = None) -> dict:
    """Return folder-change events the add-on reported since a cursor.

    For the search-freshness work: poll with the ``next_after`` and ``session``
    of the previous call, and refresh each distinct ``index_folder`` (for
    example ``index.reindex(folder=name)``). Events are kept in the native
    host's memory only, at most the latest 1000 of one Thunderbird session, so
    they are a hint: ``reset`` is true when the session changed or older events
    were dropped, and then a normal incremental reindex is the safe response.

    Each event has ``seq``, ``time`` (epoch seconds), ``event`` (new_mail,
    folder_info, messages_moved, messages_copied, messages_deleted,
    folder_created, folder_renamed or folder_deleted), ``account``, ``folder``
    (Thunderbird's path within the account) and ``index_folder``.
    ``index_folder`` is None when the folder has no matching file in the
    indexed profile; see index_folder for why that mapping is not guaranteed.
    """
    from . import policy
    allowed = _allowed_accounts()
    policy.require("read", tool="bridge_status", account=None if allowed is None else next(iter(allowed), None))
    limit = max(1, min(int(limit), 500))
    try:
        result, hello = call("host.events", {"after": max(0, int(after)), "limit": limit,
                                             "session": session}, timeout=10.0)
    except BridgeError as error:
        return {**_failure(error), "events": [], "next_after": after, "session": session, "reset": False}
    current = hello.get("host_session")
    events = []
    names: dict[tuple, str | None] = {}
    for item in result.get("events") or []:
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        folder = data.get("folder") if isinstance(data.get("folder"), dict) else {}
        account, path = folder.get("account_id"), folder.get("path")
        if allowed is not None and account not in allowed:
            continue
        if (account, path) not in names:
            names[(account, path)] = index_folder(account, path)
        events.append({"seq": item.get("seq"), "time": item.get("time"), "event": item.get("event"),
                       "account": account, "folder": path, "special_use": folder.get("special_use") or [],
                       "index_folder": names[(account, path)],
                       **{key: data[key] for key in ("count", "total", "unread") if key in data}})
    return {"connected": True, "session": current, "events": events,
            "next_after": result.get("next_after", after),
            "reset": bool(result.get("reset"))}
