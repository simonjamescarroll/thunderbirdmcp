"""Parse Thunderbird mbox folders into a SQLite FTS5 full-text index."""

from __future__ import annotations

import calendar
import email
import email.parser
import email.policy
import functools
import hashlib
import json
import mailbox
import os
import re
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass, field
from collections import defaultdict, deque
from datetime import timezone
from email.utils import parsedate, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Collection, Iterable

from .attachments import summarise_message
from .profile import (Folder, _folder_name, claimed_directories, discover_folders, find_profile, folder_flags,
                      is_directory, locate_profile, mail_directories, mail_stores)
from .summary import Listed, decoded, folder_listing, subject as listed_subject

# Cap stored body length so the index stays manageable on huge newsletters.
MAX_BODY_CHARS = 50_000
# An mbox's last indexed message is hashed in full to verify that the file up
# to it is unchanged before only the appended tail is indexed. Every search of
# a changed folder re-reads it, so a larger last message gets no tail state.
ANCHOR_MAX_BYTES = 64 * 1024 * 1024
_ANCHOR_CHUNK = 1024 * 1024
# Digests recorded before schema 5 covered at most this many bytes.
_LEGACY_ANCHOR_BYTES = 64 * 1024
# A folder interrupted at the deadline is remembered (and not retried while
# unchanged) only if its parse began with at least this share of the budget.
INTERRUPTED_BUDGET_SHARE = 0.9
# A search-time refresh starts a full mbox parse only if it can finish within
# the budget at this deliberately low rate; larger folders wait for a full refresh.
SEARCH_PARSE_BYTES_PER_SECOND = 2 * 1024 * 1024
# Likewise for reading a folder's summary and comparing the folder with it,
# measured at 15 MB of summary a second (some 500 bytes per message): a
# summary larger than fits the budget waits for a full refresh.
SEARCH_SUMMARY_BYTES_PER_SECOND = 8 * 1024 * 1024
# ``body_truncated`` of an entry that has no body at all: Thunderbird lists the
# message but has not downloaded it, and its headers come from the folder's
# summary. Not a column of its own, so that code which does not know such
# entries, an older version sharing the index included, still says of one that
# its body is not all there.
BODY_NOT_DOWNLOADED = 2
# Headers Thunderbird patches in place (read/flag status and tags) without
# moving any other byte; they must not invalidate the anchor.
_MUTABLE_HEADERS = re.compile(rb"(?im)^X-Mozilla-(?:Status2?|Keys):[^\r\n]*")
_ATTACHMENT_FIELDS = frozenset({"attachment_text", "attachment_names", "attachments_json", "attachments_indexed"})
_STATE_FIELDS = ("unread", "starred")
# Thunderbird looks for the status header it patches only in a message's first
# 512 bytes, "From " line included, and by this exact spelling
# (nsMsgLocalStoreUtils::FindXMozillaStatusHeaders). Any other is never
# rewritten, so it says nothing about the state now.
STATUS_WINDOW = 512
_STATUS = re.compile(rb"(?m)^X-Mozilla-Status:[ \t]*([0-9a-fA-F]{1,8})[ \t]*\r?\n")
# Before a row takes its state from the bytes at its recorded offset, the
# Message-ID in the headers there is compared with the row's. Headers are read
# this much at a time; beyond the maximum the comparison is given up.
_IDENTITY_CHUNK = 8 * 1024
_IDENTITY_MAX_BYTES = 256 * 1024
_HEADERS_END = re.compile(rb"\n\r?\n")
_HEADER_VALUE = re.compile(rb"(?:[^\r\n]*\r?\n[ \t])*[^\r\n]*")  # Folded lines included.
# How many skipped messages a folder's record locates (all of them are counted).
SKIP_EXAMPLES = 20
# An mbox counts as last modified by the writing of its last message if its
# modification time is at most this long after the time in that message's
# "From " line, and the line is within this many bytes of the file's end.
LAST_WRITE_SECONDS = 5
_LAST_MESSAGE_BYTES = 1024 * 1024
_FROM_LINE_MAX_BYTES = 1024
SCHEMA_VERSION = 6
# Lets a search by read/starred state count each folder's messages of unknown
# state and find the few unread or starred ones without reading every row.
# Building it reads the whole table, so a search-time refresh never does.
_STATE_INDEX = "CREATE INDEX IF NOT EXISTS idx_emails_state ON emails(folder, unread, starred)"
# Lets a folder's rows be compared with Thunderbird's listing, which a search
# does whenever Thunderbird has written the folder's summary, without reading
# the messages themselves. Built like the index above, and when it is.
_LISTING_INDEX = ("CREATE INDEX IF NOT EXISTS idx_emails_listing"
                  " ON emails(folder, source_offset, body_truncated, stable_key)")
# Search needs this version's full-text schema; later versions only add or
# change refresh state, which a search-time refresh migrates within its budget.
SEARCHABLE_SCHEMA_VERSION = 3
# How a folder's messages were parsed; a folder indexed with an older value is
# parsed again. Unlike SCHEMA_VERSION, bumping it forces a full re-parse.
FOLDER_SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
    id          INTEGER PRIMARY KEY,
    folder      TEXT NOT NULL,
    sender      TEXT,
    recipients  TEXT,
    subject     TEXT,
    date_ts     INTEGER,            -- unix epoch seconds, 0 if unknown
    message_id  TEXT,
    body        TEXT,
    stable_key  TEXT,
    source_key  INTEGER,
    source_offset INTEGER,
    source_length INTEGER,
    to_header   TEXT,
    cc          TEXT,
    reply_to    TEXT,
    in_reply_to TEXT,
    references_json TEXT DEFAULT '[]',
    attachment_count INTEGER DEFAULT 0,
    body_truncated INTEGER DEFAULT 0,   -- 1: cut at MAX_BODY_CHARS; 2: no body, see BODY_NOT_DOWNLOADED
    attachment_text TEXT DEFAULT '',
    attachment_names TEXT DEFAULT '',
    attachments_json TEXT DEFAULT '[]',
    attachments_indexed INTEGER DEFAULT 0,
    unread      INTEGER,            -- 1/0 from X-Mozilla-Status; NULL if unknown
    starred     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_emails_folder ON emails(folder);
CREATE INDEX IF NOT EXISTS idx_emails_date ON emails(date_ts);

CREATE VIRTUAL TABLE IF NOT EXISTS emails_fts USING fts5(
    subject, sender, recipients, body, attachment_text, attachment_names,
    content='emails', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

-- Keep the FTS index in sync with the content table.
CREATE TRIGGER IF NOT EXISTS emails_ai AFTER INSERT ON emails BEGIN
    INSERT INTO emails_fts(rowid, subject, sender, recipients, body, attachment_text, attachment_names)
    VALUES (new.id, new.subject, new.sender, new.recipients, new.body, new.attachment_text, new.attachment_names);
END;
CREATE TRIGGER IF NOT EXISTS emails_ad AFTER DELETE ON emails BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, recipients, body, attachment_text, attachment_names)
    VALUES ('delete', old.id, old.subject, old.sender, old.recipients, old.body, old.attachment_text, old.attachment_names);
END;
CREATE TRIGGER IF NOT EXISTS emails_au AFTER UPDATE OF subject, sender, recipients, body, attachment_text, attachment_names ON emails BEGIN
    INSERT INTO emails_fts(emails_fts, rowid, subject, sender, recipients, body, attachment_text, attachment_names)
    VALUES ('delete', old.id, old.subject, old.sender, old.recipients, old.body, old.attachment_text, old.attachment_names);
    INSERT INTO emails_fts(rowid, subject, sender, recipients, body, attachment_text, attachment_names)
    VALUES (new.id, new.subject, new.sender, new.recipients, new.body, new.attachment_text, new.attachment_names);
END;

-- Term list for typo correction in search.
CREATE VIRTUAL TABLE IF NOT EXISTS emails_vocab USING fts5vocab(emails_fts, 'row');

CREATE TABLE IF NOT EXISTS folders (
    folder      TEXT PRIMARY KEY,
    path        TEXT,
    size        INTEGER,
    mtime       REAL,
    count       INTEGER,
    indexed_at  INTEGER,
    schema_version INTEGER DEFAULT 0,
    tail_size   INTEGER,            -- mbox bytes indexed through, by any refresh
    dir_mtime   REAL,               -- Maildir cur/new directory time when indexed
    anchor_id   INTEGER,            -- mbox: last indexed message and a digest of
    anchor_offset INTEGER,          -- all its anchor_length bytes
    anchor_length INTEGER,
    anchor_digest TEXT,
    tail_base_size INTEGER,         -- size and mtime of this row that the tail
    tail_base_mtime REAL,           -- and anchor columns above belong to
    keeps_state INTEGER,            -- 1 if the account writes read/starred state into its files
    state_size  INTEGER,            -- file size and mtime that the unread/starred
    state_mtime REAL                -- columns of this folder's messages are current for
);
CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL);
INSERT OR IGNORE INTO index_meta(key, value) VALUES ('revision', 0);
CREATE TRIGGER IF NOT EXISTS emails_revision_ai AFTER INSERT ON emails BEGIN
    UPDATE index_meta SET value = value + 1 WHERE key = 'revision';
END;
-- The revision tells search when what it derived from the indexed text is out
-- of date. A change of read/starred state alone leaves that text as it was.
-- Replaced, not kept: an index from before state was recorded counts every update.
-- Only unreleased development builds had schema version 6 with the older
-- trigger, so no version-6 index in use needs it replaced: no migration step.
DROP TRIGGER IF EXISTS emails_revision_au;
CREATE TRIGGER emails_revision_au
AFTER UPDATE OF subject, sender, recipients, body, attachment_text, attachment_names ON emails BEGIN
    UPDATE index_meta SET value = value + 1 WHERE key = 'revision';
END;
CREATE TRIGGER IF NOT EXISTS emails_revision_ad AFTER DELETE ON emails BEGIN
    UPDATE index_meta SET value = value + 1 WHERE key = 'revision';
END;
"""

_POLICY = email.policy.default


def default_db_path() -> Path:
    override = os.environ.get("TB_MAIL_INDEX_DB")
    if override:
        return Path(override).expanduser()
    root = Path(__file__).resolve().parent.parent
    if (root / "pyproject.toml").is_file():
        # Keep existing source checkouts and their stable message ids unchanged.
        return root / "mail-index.sqlite"
    # Installed wheels must not write private data into site-packages, which
    # may be read-only or replaced during an upgrade.
    override_root = os.environ.get("XDG_DATA_HOME")
    if override_root and Path(override_root).expanduser().is_absolute():
        data = Path(override_root).expanduser()
    elif sys.platform == "win32":
        windows_root = os.environ.get("LOCALAPPDATA")
        data = (Path(windows_root).expanduser() if windows_root and Path(windows_root).expanduser().is_absolute()
                else Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        data = Path.home() / "Library" / "Application Support"
    else:
        data = Path.home() / ".local" / "share"
    return data / "thunderbird-mcp" / "mail-index.sqlite"


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        # Reported like any other lock wait that ran out (see is_busy).
        raise sqlite3.OperationalError("database is locked: refresh time budget spent")
    return remaining


def _wait_at_most(conn: sqlite3.Connection, deadline: float | None) -> None:
    """Bound the next lock wait by what remains until ``deadline``."""
    if deadline is not None:
        conn.execute(f"PRAGMA busy_timeout={int(_remaining(deadline) * 1000)}")


def connect(db_path: Path | None = None, *, read_only: bool = False, timeout: float = 30,
            deadline: float | None = None) -> sqlite3.Connection:
    """Open the index; with a ``deadline`` no lock wait outlasts it."""
    path = Path(db_path or default_db_path()).expanduser().resolve()
    if deadline is not None:
        timeout = _remaining(deadline)
    if read_only:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create with private permissions before SQLite can create journal files.
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        conn = sqlite3.connect(path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    if not read_only:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            _migrate(conn, deadline)
        except BaseException:
            conn.close()
            raise
    return conn


def normalize_message_id(value: str | None) -> str:
    match = re.search(r"<[^<>\s]+>", value or "")
    return match.group(0) if match else ""


def message_ids(value: str | None) -> list[str]:
    return list(dict.fromkeys(re.findall(r"<[^<>\s]+>", value or "")))


def stable_key(message_id: str | None, sender: str | None, recipients: str | None,
               subject: str | None, date_ts: int | None, body: str | None) -> str:
    """Content identity unaffected by folder moves or Thunderbird status headers."""
    if mid := normalize_message_id(message_id):
        return "mid:" + mid
    content = json.dumps([sender or "", (recipients or "").strip(), subject or "",
                          date_ts or 0, (body or "")[:MAX_BODY_CHARS]], ensure_ascii=False)
    return "sha256:" + hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()


def _migrate(conn: sqlite3.Connection, deadline: float | None = None) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    had_fts = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='emails_fts'").fetchone())
    _wait_at_most(conn, deadline)
    # The derived FTS table and its triggers must change together. An aborted
    # migration rolls back to the original searchable database.
    conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(emails)")}
    additions = {
        "stable_key": "TEXT", "source_key": "INTEGER", "source_offset": "INTEGER",
        "source_length": "INTEGER", "to_header": "TEXT", "cc": "TEXT", "reply_to": "TEXT",
        "in_reply_to": "TEXT", "references_json": "TEXT DEFAULT '[]'",
        "attachment_count": "INTEGER DEFAULT 0", "body_truncated": "INTEGER DEFAULT 0",
        "attachment_text": "TEXT DEFAULT ''", "attachment_names": "TEXT DEFAULT ''",
        "attachments_json": "TEXT DEFAULT '[]'", "attachments_indexed": "INTEGER DEFAULT 0",
        "unread": "INTEGER", "starred": "INTEGER",
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE emails ADD COLUMN {name} {definition}")
    if deadline is None:
        conn.execute(_STATE_INDEX)
        conn.execute(_LISTING_INDEX)
    folder_columns = {r[1] for r in conn.execute("PRAGMA table_info(folders)")}
    for name, definition in {"schema_version": "INTEGER DEFAULT 0", "tail_size": "INTEGER",
                             "dir_mtime": "REAL", "anchor_id": "INTEGER", "anchor_offset": "INTEGER",
                             "anchor_length": "INTEGER", "anchor_digest": "TEXT",
                             "tail_base_size": "INTEGER", "tail_base_mtime": "REAL",
                             "keeps_state": "INTEGER", "state_size": "INTEGER", "state_mtime": "REAL"}.items():
        if name not in folder_columns:
            conn.execute(f"ALTER TABLE folders ADD COLUMN {name} {definition}")
    if version < 5:
        # Older digests may cover only a message's first 64 KiB, or none of
        # it. Drop such tail state; the next full refresh records it again.
        conn.execute("UPDATE folders SET tail_size=NULL, anchor_id=NULL, anchor_offset=NULL, anchor_length=NULL,"
                     " anchor_digest=NULL, tail_base_size=NULL, tail_base_mtime=NULL"
                     " WHERE NOT COALESCE(anchor_length > 0 AND anchor_length < ? AND anchor_digest IS NOT NULL, 0)",
                     (_LEGACY_ANCHOR_BYTES,))
    # FTS5 columns cannot be altered. Replace only the derived search index;
    # content rows, numeric IDs, references, and source locations stay intact.
    fts_columns = "subject,sender,recipients,body,attachment_text,attachment_names"
    old_fts = "attachment_text" not in {r[1] for r in conn.execute("PRAGMA table_info(emails_fts)")}
    for trigger in ("emails_ai", "emails_ad", "emails_au"):
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    if old_fts:
        conn.execute("DROP TABLE IF EXISTS emails_vocab")
        conn.execute("DROP TABLE emails_fts")
        conn.execute(f"CREATE VIRTUAL TABLE emails_fts USING fts5({fts_columns},"
                     "content='emails',content_rowid='id',tokenize='unicode61 remove_diacritics 2')")
        conn.execute("CREATE VIRTUAL TABLE emails_vocab USING fts5vocab(emails_fts, 'row')")
    old_values = ",".join(f"old.{name}" for name in fts_columns.split(","))
    new_values = ",".join(f"new.{name}" for name in fts_columns.split(","))
    insert = f"INSERT INTO emails_fts(rowid,{fts_columns}) VALUES (new.id,{new_values});"
    delete = f"INSERT INTO emails_fts(emails_fts,rowid,{fts_columns}) VALUES ('delete',old.id,{old_values});"
    conn.execute(f"CREATE TRIGGER emails_ai AFTER INSERT ON emails BEGIN {insert} END")
    conn.execute(f"CREATE TRIGGER emails_ad AFTER DELETE ON emails BEGIN {delete} END")
    conn.execute(f"CREATE TRIGGER emails_au AFTER UPDATE OF {fts_columns} ON emails BEGIN {delete} {insert} END")
    for row in conn.execute("SELECT id,message_id,sender,recipients,subject,date_ts,body FROM emails WHERE stable_key IS NULL"):
        key = stable_key(row["message_id"], row["sender"], row["recipients"], row["subject"], row["date_ts"], row["body"])
        conn.execute("UPDATE emails SET stable_key = ?, body_truncated = ? WHERE id = ?",
                     (key, int(len(row["body"] or "") >= MAX_BODY_CHARS), row["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_stable_key ON emails(stable_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_message_id ON emails(message_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_emails_in_reply_to ON emails(in_reply_to)")
    conn.execute("CREATE TABLE IF NOT EXISTS message_links (email_id INTEGER NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY(email_id,message_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_message_links_mid ON message_links(message_id)")
    conn.execute("CREATE TRIGGER IF NOT EXISTS emails_links_ad AFTER DELETE ON emails BEGIN DELETE FROM message_links WHERE email_id=old.id; END")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone():
        conn.execute("DROP TRIGGER IF EXISTS embeddings_invalidate")
        conn.execute("""CREATE TRIGGER embeddings_invalidate
            AFTER UPDATE OF subject,sender,body,attachment_text,attachment_names ON emails
            WHEN old.subject IS NOT new.subject OR old.sender IS NOT new.sender OR old.body IS NOT new.body
            OR old.attachment_text IS NOT new.attachment_text OR old.attachment_names IS NOT new.attachment_names BEGIN
            DELETE FROM embeddings WHERE key IN (old.stable_key,old.message_id); END""")
    conn.execute("INSERT OR IGNORE INTO index_meta(key,value) SELECT 'next_message_id',COALESCE(MAX(id),0)+1 FROM emails")
    if not had_fts or old_fts:
        conn.execute("INSERT INTO emails_fts(emails_fts) VALUES('rebuild')")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()


# --- message parsing --------------------------------------------------------


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)

    def text(self) -> str:
        return " ".join("".join(self._parts).split())


def _html_to_text(html: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        return html
    return p.text()


def _extract_body(msg) -> str:
    try:
        if msg.is_multipart():
            part = msg.get_body(preferencelist=("plain", "html"))
            if part is None:
                return ""
            content = part.get_content()
            if part.get_content_type() == "text/html":
                content = _html_to_text(content)
            return content
        ctype = msg.get_content_type()
        if ctype == "text/html":
            return _html_to_text(msg.get_content())
        if ctype.startswith("text/"):
            return msg.get_content()
        return ""
    except Exception:
        # Last-ditch fallback for messages the modern API chokes on.
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                return payload.decode("utf-8", "replace")
        except Exception:
            pass
        return ""


def _header(msg, name: str) -> str:
    try:
        value = msg[name]
        return str(value).strip() if value is not None else ""
    except Exception:
        return ""


def _date_ts(msg) -> int:
    raw = _header(msg, "date")
    if not raw:
        return 0
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp()) if dt else 0
    except Exception:
        return 0


@dataclass
class ParsedMessage:
    sender: str
    recipients: str
    subject: str
    date_ts: int
    message_id: str
    body: str
    stable_key: str = ""
    source_key: int | None = None
    source_offset: int | None = None
    source_length: int | None = None
    to_header: str = ""
    cc: str = ""
    reply_to: str = ""
    in_reply_to: str = ""
    references_json: str = "[]"
    attachment_count: int = 0
    body_truncated: int = 0
    attachment_text: str = ""
    attachment_names: str = ""
    attachments_json: str = "[]"
    attachments_indexed: int = 0
    unread: int | None = None
    starred: int | None = None


def message_state(head: bytes) -> dict:
    """Read/starred state from a message's first bytes as stored; None where unknown."""
    head = head[:STATUS_WINDOW]
    end = _HEADERS_END.search(head)
    found = _STATUS.findall(head[:end.end()] if end else head)
    if len(found) != 1:
        return dict.fromkeys(_STATE_FIELDS)
    status = int(found[0], 16)
    return {"unread": int(not status & 0x0001), "starred": int(bool(status & 0x0004))}


def _state_at(source, offset: int | None, message_id: str = "") -> dict:
    """State of the mbox message whose headers start at ``offset`` of an open file.

    ``message_id`` is that of the indexed row the offset was recorded for. A
    file rewritten by something other than Thunderbird can hold another
    message there with every size and offset still fitting; if the headers
    name another Message-ID, or run past _IDENTITY_MAX_BYTES unchecked, the
    row's state is unknown, not that message's.
    A row indexed without a Message-ID is taken to be where it was.
    """
    if offset is None:
        return message_state(b"")
    begin = max(0, offset - STATUS_WINDOW)
    source.seek(begin)
    data = source.read(offset - begin + (_IDENTITY_CHUNK if message_id else STATUS_WINDOW))
    before = data[:offset - begin]
    line = before.rfind(b"\n", 0, len(before) - 1) + 1
    # No "From " line ends here: this is not the file that was indexed.
    if not before.endswith(b"\n") or (line == 0 and begin > 0) or not before.startswith(b"From ", line):
        return message_state(b"")
    if message_id:
        # From the line break that ends the "From " line: a message without
        # headers has its blank line right there.
        start, stop = offset - begin - 1, None
        while not (end := _HEADERS_END.search(data, start)) and len(data) - start < _IDENTITY_MAX_BYTES:
            more = source.read(_IDENTITY_CHUNK)
            if not more:
                stop = len(data)  # The file ends inside the headers: they are all there is.
                break
            data += more
        if end:
            stop = end.end()
        # Headers not read to their end cannot show that this is the indexed message.
        if stop is None or not _has_message_id(data[start:stop], message_id):
            return message_state(b"")
    return message_state(data[line:line + STATUS_WINDOW])


def _has_message_id(headers: bytes, message_id: str) -> bool:
    """Whether a complete header block, from the line break before it, yields ``message_id`` when indexed."""
    # Plain byte searches first: this runs for every row of a folder at search time.
    at = headers.lower().find(b"\nmessage-id:")
    if at >= 0:
        value = _HEADER_VALUE.match(headers, at + len(b"\nmessage-id:"))[0]
        if normalize_message_id(value.decode("ascii", "replace")) == message_id:
            return True
    # Not at a glance. Decide the way the row was indexed, which is slower.
    parsed = email.message_from_bytes(headers[1:], policy=_POLICY)
    return normalize_message_id(_header(parsed, "message-id")) == message_id


def parse_message(msg, *, extract_attachments: bool = True, **location) -> ParsedMessage:
    body = _extract_body(msg) or ""
    to, cc = _header(msg, "to"), _header(msg, "cc")
    item = ParsedMessage(
        sender=_header(msg, "from"), recipients=to + " " + cc,
        subject=_header(msg, "subject"), date_ts=_date_ts(msg),
        message_id=normalize_message_id(_header(msg, "message-id")),
        body=body[:MAX_BODY_CHARS], to_header=to, cc=cc,
        reply_to=_header(msg, "reply-to"),
        in_reply_to=normalize_message_id(_header(msg, "in-reply-to")),
        references_json=json.dumps(message_ids(_header(msg, "references"))),
        attachment_count=sum(1 for p in msg.walk() if not p.is_multipart()
                             and (p.get_content_disposition() == "attachment" or p.get_filename())),
        body_truncated=int(len(body) > MAX_BODY_CHARS),
        **(summarise_message(msg) if extract_attachments else {}), **location,
    )
    item.stable_key = stable_key(item.message_id, item.sender, item.recipients,
                                item.subject, item.date_ts, item.body)
    return item


# What Python's email package raises on malformed input, beyond its own errors
# (IndexError and KeyError are LookupErrors, UnicodeError a ValueError). Anything
# else, such as an I/O error, exhausted memory or a defect, is not a property of
# the message: it must stop the folder, not skip the message.
PARSER_ERRORS = (email.errors.MessageError, LookupError, ValueError, TypeError, AttributeError)


def _in_time(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise _DeadlineReached


@dataclass
class FolderAudit:
    """What a parse found in a folder's file(s), and what it did not index and why.

    Reasons: ``deleted`` (Thunderbird marked the message deleted; it stays in
    the file until the folder is compacted), ``unparseable`` (Python's email
    parser raised on it) and ``too_large`` (a Maildir file over the size limit).
    Skipped messages other than deleted ones are located in ``examples``, up
    to SKIP_EXAMPLES per folder, by where they are and the error's type only:
    an error's text can quote the message.
    """
    found: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    examples: list[dict] = field(default_factory=list)

    def skip(self, reason: str, **where) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        if where and len(self.examples) < SKIP_EXAMPLES:
            self.examples.append({"reason": reason, **where})


def ensure_audit_schema(conn: sqlite3.Connection) -> None:
    """Add the per-folder record of the last full parse; no existing row changes.

    ``size`` and ``mtime`` are those of the folders row it belongs to: a writer
    that does not know this table (an older version still running) re-parses a
    folder without updating it, and the record is then ignored.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS folder_audit(folder TEXT PRIMARY KEY, size INTEGER, mtime REAL,"
                 " found INTEGER NOT NULL, skipped TEXT NOT NULL)")


def _toc_from(file, start: int, first_key: int, deadline: float | None) -> dict:
    """mailbox.mbox._generate_toc, but scanning only from ``start``, a "From " line."""
    linesep = mailbox.linesep
    starts, stops = [], []
    last_was_empty = False
    file.seek(start)
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise _DeadlineReached
        line_pos = file.tell()
        line = file.readline()
        if line.startswith(b"From "):
            if len(stops) < len(starts):
                stops.append(line_pos - len(linesep) if last_was_empty else line_pos)
            starts.append(line_pos)
            last_was_empty = False
        elif not line:
            stops.append(line_pos - len(linesep) if last_was_empty else line_pos)
            break
        else:
            last_was_empty = line == linesep
    return {first_key + i: bounds for i, bounds in enumerate(zip(starts, stops))}


# --- Thunderbird's own listing ------------------------------------------------


def ensure_listing_schema(conn: sqlite3.Connection) -> None:
    """Add the per-folder record of what was taken from Thunderbird's listing; no existing row changes.

    ``summary_size`` and ``summary_mtime`` are those of the folder summary last
    read for the folder. ``size`` and ``mtime`` are those of the mail file its
    listing was applied to and ``indexed_at`` that of the folders row then: a
    writer that does not know this table (an older version still running)
    parses a folder again without updating it, and the listing is then applied
    again. ``listed`` is the number of messages Thunderbird lists, NULL when
    the summary could not be used: the folder is then indexed as if it had
    none. ``header_only`` counts its entries that have no body and
    ``unsettled`` the messages in its file that the listing does not account
    for and that stay indexed. In a trash or junk folder, ``kind`` says which
    and ``left_out`` counts the messages it lists that get no entry (see
    _left_out); ``left_out`` is NULL in a record written before there was
    such a rule, whose folder is then due again.
    """
    conn.execute("CREATE TABLE IF NOT EXISTS folder_listing(folder TEXT PRIMARY KEY, summary_size INTEGER NOT NULL,"
                 " summary_mtime REAL NOT NULL, size INTEGER, mtime REAL, indexed_at INTEGER, listed INTEGER,"
                 " header_only INTEGER NOT NULL DEFAULT 0, unsettled INTEGER NOT NULL DEFAULT 0)")
    if "left_out" not in {row[1] for row in conn.execute("PRAGMA table_info(folder_listing)")}:
        conn.execute("ALTER TABLE folder_listing ADD COLUMN left_out INTEGER")
        conn.execute("ALTER TABLE folder_listing ADD COLUMN kind TEXT")


def listing_records(conn: sqlite3.Connection) -> dict:
    """Each folder's record of the listing applied to it; none in an index from before there were any."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='folder_listing'").fetchone():
        return {}
    return {row["folder"]: row for row in conn.execute("SELECT * FROM folder_listing")}


def _listing_due(record, prior, folder: Folder) -> bool:
    """Whether an indexed folder's rows predate its summary, or were written by something else since.

    Only an mbox of an IMAP account has a summary to go by (``folder.summary``).
    """
    if folder.summary is None or prior is None:
        return False
    return record is None or "left_out" not in record.keys() or record["left_out"] is None or (
        (record["summary_size"], record["summary_mtime"], record["size"], record["mtime"], record["indexed_at"])
        != (*folder.summary, folder.size, folder.mtime, prior["indexed_at"]))


@dataclass
class _Placement:
    """Thunderbird's listing of a folder, with each downloaded message found in the folder's mbox.

    ``at`` maps the offset at which a listed message's headers begin to that
    message. A message in the file that is not among them was deleted or moved
    in Thunderbird (an IMAP account's file keeps it, unmarked, until the
    folder is compacted), or Thunderbird has not written it into the summary
    yet: it does that well after the mail, in bulk downloads minutes after.
    ``dead`` tells the two apart and calls a message deleted only where the
    summary proves it.
    """
    at: dict[int, Listed]
    # Listed without a body in the file.
    headers: list[Listed]
    listed: int
    # The last listed message in the file, -1 without any.
    top: int
    # Whether the summary was written after the last message of the mail file.
    settled: bool
    # Size and modification time of the summary read.
    summary: tuple[int, float]
    # Stable keys of the messages listed without a body and nowhere with one,
    # and of those listed with a body that is not where the summary says; ""
    # for one without a Message-ID. A message in the file that has such a key
    # is the body of a message Thunderbird lists, whatever its place says:
    # Thunderbird has not noted the download yet, has made the summary anew
    # and lost track of it, or kept a place the file no longer has.
    awaited: set[str] = field(default_factory=set)
    # Where the headers begin of messages that a listed message's place leads
    # to, under another Message-ID than the listed one: Thunderbird may have
    # read the id otherwise (from a second Message-ID header, say).
    pointed: set[int] = field(default_factory=set)
    # "trash" or "junk" for a folder whose messages without a body get no entry (see _left_out).
    kind: str | None = None

    def dead(self, offset: int | None) -> bool:
        """Whether the message whose headers begin at ``offset`` lies where one Thunderbird no longer lists would.

        Thunderbird appends to the file and writes every message it has
        finished into the summary at once. So a message before a listed one
        was in the file when the summary was written and was left out because
        it had been removed. One after the last listed message is newer than
        the summary unless the summary is known to be the newer of the two.
        A message in such a place is deleted unless a listed message's place
        leads to it (``pointed``) or ``awaits`` its key.
        """
        return (offset is not None and offset not in self.at and offset not in self.pointed
                and (offset < self.top or self.settled))

    def awaits(self, key: str) -> bool:
        """Whether a message of the file whose stable key is ``key`` may be one Thunderbird lists elsewhere.

        Without a Message-ID the file's copy cannot be told from the one
        awaited, nor can one whose header Thunderbird reads otherwise (an id
        without angle brackets): such a message is kept while any is awaited.
        """
        return bool(self.awaited) and (key in self.awaited or not key.startswith("mid:"))

    def state(self, offset: int | None) -> dict:
        """Read/starred state of the message at ``offset``: Thunderbird's, or unknown if it lists none there."""
        message = self.at.get(offset)
        return dict.fromkeys(_STATE_FIELDS) if message is None else {"unread": message.unread,
                                                                    "starred": message.starred}


def _is_listed(headers: bytes, listed_id: str) -> bool:
    """Whether a header block, from the line break before it, is that of the message listed as ``listed_id``."""
    expected = normalize_message_id(f"<{listed_id}>")
    if expected and _has_message_id(headers, expected):
        return True
    # Not at a glance. Thunderbird keeps the header's value without one "<" and
    # ">" around it, whatever it holds (nsParseMailMessageState::FinalizeHeaders).
    value = _header(email.message_from_bytes(headers[1:], policy=_POLICY), "message-id")
    if not value:
        # For a message without the header Thunderbird makes an id up.
        return listed_id.startswith("md5:")
    return value.removeprefix("<").removesuffix(">") == listed_id


def _message_at(source, message: Listed) -> tuple[int, bool] | None:
    """Where the headers of the message at a listed message's place begin in the open mbox ``source``,
    and whether they are those of the listed message; None if no message begins there.

    The summary gives the offset of the message's "From " line. A summary that
    belongs to another state of the file (written before a compaction, or
    restored from a backup) gives offsets that lead elsewhere, so the headers
    there must name the listed Message-ID; headers that run past
    _IDENTITY_MAX_BYTES unchecked do not show it. A message that Thunderbird
    before 128 copied into the folder offline (moved to the Trash or marked
    as junk) was written without a "From " line (CopyStoreMessage): its
    headers begin at the offset itself, and only its Message-ID says so.
    """
    source.seek(max(message.token - 1, 0))
    # From the line break before the message, made up at the file's start.
    data = (b"" if message.token else b"\n") + source.read(1 + _IDENTITY_CHUNK)
    if data[:1] != b"\n":
        return None
    if data.startswith(b"From ", 1):
        line = data.find(b"\n", 1)
    else:
        # Without a "From " line only the Message-ID itself, not a made-up one, says a message begins here.
        line = -1 if message.message_id.startswith("md5:") else 0
    if line < 0:
        return None
    # From the line break that ends the "From " line: a message without
    # headers has its blank line right there.
    while not (end := _HEADERS_END.search(data, line)) and len(data) < _IDENTITY_MAX_BYTES:
        more = source.read(_IDENTITY_CHUNK)
        if not more:
            break  # The file ends inside the headers: they are all there is.
        data += more
    listed = not (end is None and len(data) >= _IDENTITY_MAX_BYTES) and _is_listed(
        data[line:end.end() if end else len(data)], message.message_id)
    return (message.token + line, listed) if listed or line else None


def _from_time(line: bytes) -> tuple | None:
    """The time in a "From " line as Thunderbird writes one, "From - Mon Dec 21 08:31:33 2026"; None without one."""
    return parsedate(b" ".join(line.split()[2:]).decode("ascii", "replace"))


def _written_by_thunderbird(source, offset: int | None) -> bool:
    """Whether the "From " line before the headers at ``offset`` of the open mbox ``source`` is one Thunderbird wrote.

    Before 128 Thunderbird did not escape a line of a message's text that
    begins with "From " (one real mailbox held 43 such lines). The mbox parser
    takes one for the start of a message, and what follows it for a message
    Thunderbird does not list: it is the rest of a listed one.
    """
    if source is None or not offset:
        return False
    begin = max(0, offset - _FROM_LINE_MAX_BYTES)
    source.seek(begin)
    data = source.read(offset - begin)
    start = data.rfind(b"\n", 0, len(data) - 1) + 1
    return (start > 0 or not begin) and data.startswith(b"From ", start) and _from_time(data[start:]) is not None


def _written_last(path: Path, mtime: float) -> bool:
    """Whether an mbox modified at ``mtime`` was last modified by the writing of its last message.

    A profile copied without its file times has every file modified when it
    was copied, in no order: a summary can then look newer than a mail file
    it is far behind. Thunderbird begins each message with a "From " line
    that carries the time of writing (UTC since Thunderbird 128, local time
    before: nsMsgDBFolder::StartNewOfflineMessage, MboxMsgOutputStream), and
    in an IMAP account writes nothing else into the file, so there the file's
    own time is that of its last message unless something else set it. One
    that took longer than LAST_WRITE_SECONDS to arrive does not pass either.
    """
    try:
        with open(path, "rb") as source:
            begin = max(0, source.seek(0, os.SEEK_END) - _LAST_MESSAGE_BYTES)
            source.seek(begin)
            tail = source.read()
    except OSError:
        return False
    at = tail.rfind(b"\nFrom ") + 1
    if not at and (begin or not tail.startswith(b"From ")):
        return False
    written = _from_time(tail[at:tail.find(b"\n", at)])
    try:
        return written is not None and any(
            -1 <= mtime - moment <= LAST_WRITE_SECONDS for moment in (calendar.timegm(written), time.mktime(written)))
    except (OverflowError, ValueError):
        return False


def _placement(folder: Folder, deadline: float | None, cached_flags=dict) -> _Placement | None:
    """Thunderbird's listing of an mbox folder, checked against the mail file; None if there is none to go by.

    That is the case without a usable summary (see ``folder_listing``) and
    when as many listed messages are not where the summary says as are: the
    summary is then of another state of the file, and none of it is trusted.
    Fewer such places are those of bodies Thunderbird no longer has, with the
    flag that says it has them left behind: those messages are taken as
    listed without a body, so that any copy of them in the file stays.
    """
    listing = folder_listing(folder.path)
    if listing is None:
        return None
    at, headers, stale, pointed = {}, [], [], set()
    try:
        with open(folder.path, "rb") as source:
            for message in listing.messages:
                _in_time(deadline)
                if message.token is None:
                    headers.append(message)
                    continue
                offset, listed = _message_at(source, message) or (None, False)
                if not listed:
                    stale.append(message)
                    if offset is not None:
                        pointed.add(offset)
                elif offset == message.token:
                    # No "From " line: the mbox parser takes it for part of the message before it.
                    headers.append(message)
                else:
                    at[offset] = message
    except (OSError, ValueError, OverflowError):
        # Also a place no file can have: the summary is damaged, and is not used.
        return None
    if stale and len(stale) >= sum(message.token is not None for message in listing.messages) - len(stale):
        return None
    # Strictly later: two writes within one tick of the file system's clock say
    # nothing. A summary that ends in an unfinished transaction has the time
    # of that write, and lists what it listed before. One with a wrong place
    # may be of another state of the file, restored from a backup say.
    settled = (not stale and listing.complete and listing.mtime > folder.mtime
               and _written_last(folder.path, folder.mtime))
    def key(message: Listed) -> str:
        return "mid:" + _listed_id(message) if _listed_id(message) else ""
    # A body whose place is wrong is awaited even beside a copy in its place: which of them it is cannot be told.
    awaited = ({key(message) for message in headers} - {key(message) for message in at.values() if key(message)}
               | {key(message) for message in stale})
    return _Placement(at, headers + stale, len(listing.messages), max(at, default=-1), settled,
                      (listing.size, listing.mtime), awaited, pointed,
                      _left_out(folder, listing.folder_flags if listing.folder_flags is not None
                                else cached_flags().get(os.path.normcase(str(folder.path)))))


# nsMsgFolderFlags::Trash and ::Junk.
_TRASH, _JUNK = 0x100, 0x40000000
# The names Thunderbird and the common servers give those folders.
_TRASH_NAMES = {"trash", "deleted items", "deleted messages", "bin"}
_JUNK_NAMES = {"junk", "spam", "junk e-mail", "junk email", "bulk mail"}


def _left_out(folder: Folder, flags: int | None) -> str | None:
    """"trash" or "junk" for a folder whose listed messages get no entry made of their headers; None for others.

    Thousands of headers of junk and of deleted mail would crowd every search,
    and Thunderbird's own global search leaves those folders out too. Mail
    with its body in their file is indexed all the same. The folder's flags
    are the ones Thunderbird set, whatever the folder is called: as its
    summary keeps them or, where it keeps none (one real profile had five
    such summaries), as folderCache.json does. Only without either do the
    usual names stand in.
    """
    if flags is not None:
        return "trash" if flags & _TRASH else "junk" if flags & _JUNK else None
    name = folder.path.name.lower()
    return "trash" if name in _TRASH_NAMES else "junk" if name in _JUNK_NAMES else None


def headers_only(row) -> bool:
    """Whether an indexed row is the entry of a message Thunderbird lists without a body."""
    return row["body_truncated"] == BODY_NOT_DOWNLOADED


NOT_DOWNLOADED_NOTICE = (
    "Thunderbird lists this message but has not downloaded its body, so only its sender, recipients, subject and "
    "date are in the local index. Open it in Thunderbird, or let Thunderbird download the folder for offline "
    "use, and refresh; live search (search_live_email, `tbmail search --live`) reads it from the server.")


def _listed_id(message: Listed) -> str:
    """The Message-ID of a listed message as the index writes one; none for an id Thunderbird made up."""
    return "" if message.message_id.startswith("md5:") else normalize_message_id(f"<{message.message_id}>")


def _key_at(box: mailbox.mbox, key: int) -> str:
    """The stable key of a message of an open mbox, from its headers alone; '' if they give no Message-ID."""
    with box.get_file(key) as source:
        head = source.read(_IDENTITY_MAX_BYTES)
    end = _HEADERS_END.search(b"\n" + head)
    try:
        found = _header(email.message_from_bytes(head[:end.end() - 1] if end else head, policy=_POLICY), "message-id")
    except PARSER_ERRORS:
        return ""
    return "mid:" + normalize_message_id(found) if normalize_message_id(found) else ""


def _header_entry(message: Listed) -> ParsedMessage:
    """What is indexed of a message Thunderbird lists without a body: the headers its summary keeps."""
    sender, to, cc = decoded(message.sender), decoded(message.recipients), decoded(message.cc)
    message_id = _listed_id(message)
    item = ParsedMessage(
        sender=sender, recipients=to + " " + cc, subject=listed_subject(message), date_ts=message.date_ts,
        message_id=message_id, body="", to_header=to, cc=cc,
        references_json=json.dumps(message_ids(message.references)), body_truncated=BODY_NOT_DOWNLOADED,
        unread=message.unread, starred=message.starred)
    item.stable_key = stable_key(item.message_id, item.sender, item.recipients, item.subject, item.date_ts, "")
    return item


def _iter_messages(mbox_path: Path, start: int | None = None, first_key: int = 0, *,
                   deadline: float | None = None, extract_attachments: bool = True,
                   state: bool = False, audit: FolderAudit | None = None,
                   listing: _Placement | None = None) -> Iterable[ParsedMessage]:
    """Parse an mbox; ``state`` also reads read/starred state, for folders that keep it.

    With a ``listing``, a message it shows to be deleted is not parsed, and the
    others take their state from it. Every message of the file (from
    ``start``) is counted in ``audit``, and one that is not yielded is recorded
    there with the reason.
    """
    audit = FolderAudit() if audit is None else audit
    box = mailbox.mbox(
        str(mbox_path),
        factory=lambda f: email.message_from_binary_file(f, policy=_POLICY),
        create=False,
    )
    states = lines = None
    try:
        if state:
            states = open(mbox_path, "rb")
        if listing is not None:
            lines = open(mbox_path, "rb")
        if start is not None:
            # Appended mail: index the tail without scanning the whole file.
            box._toc = _toc_from(box._file, start, first_key, deadline)
            box._next_key = first_key + len(box._toc)
        for key in box.iterkeys():
            audit.found += 1
            # mbox has no public offset API. PartialFile's bounds are optional
            # acceleration only; readers validate identity and can scan instead.
            with box.get_file(key) as source:
                offset = getattr(source, "_start", None)
                stop = getattr(source, "_stop", None)
            length = stop - offset if offset is not None and stop is not None else None
            if listing is not None and listing.dead(offset) and _written_by_thunderbird(lines, offset) and not (
                    listing.awaited and listing.awaits(_key_at(box, key))):
                audit.skip("deleted")
                _in_time(deadline)
                continue
            try:
                msg = box[key]
                try:
                    expunged = int(_header(msg, "x-mozilla-status") or "0", 16) & 0x0008
                except ValueError:
                    expunged = False
                if expunged:
                    audit.skip("deleted")
                    _in_time(deadline)
                    continue
                parsed = parse_message(msg, extract_attachments=extract_attachments, source_key=key,
                                       source_offset=offset, source_length=length,
                                       **(listing.state(offset) if listing is not None
                                          else _state_at(states, offset) if states else {}))
            except PARSER_ERRORS as error:
                # The email parser raises on some malformed headers. One such
                # message must not stop the folder and every folder after it.
                audit.skip("unparseable", offset=offset, bytes=length, error=type(error).__name__)
                # A message that is skipped takes time too: the consumer sees none of it.
                _in_time(deadline)
                continue
            yield parsed
    finally:
        box.close()
        for handle in (states, lines):
            if handle:
                handle.close()


# --- indexing ---------------------------------------------------------------


@dataclass
class IndexStats:
    folders_indexed: int = 0
    folders_skipped: int = 0
    messages_added: int = 0
    seconds: float = 0.0
    folders_deferred: int = 0
    # Only a run with a deadline leaves changed folders unrefreshed.
    unrefreshed: list[str] = field(default_factory=list)
    interrupted: str | None = None
    index_busy: bool = False
    # Folders a deadline run would have to parse in full but could not finish,
    # or whose summary it could not read in the time left.
    too_large: list[str] = field(default_factory=list)
    # New messages whose attachment text waits for the next full refresh.
    attachments_deferred: int = 0
    # Folders whose new mail was indexed but whose read/starred state was not
    # re-read before the deadline.
    state_unrefreshed: list[str] = field(default_factory=list)
    # Folders that needed nothing but their read/starred state re-read.
    state_refreshed: int = 0
    # Folders whose rows were brought in line with Thunderbird's listing, in a
    # parse or without one: what each then held (see ensure_listing_schema).
    listings: dict[str, dict] = field(default_factory=dict)
    # Folders no longer on disk, and their messages, dropped by a run without a deadline.
    folders_removed: int = 0
    messages_removed: int = 0
    # Folders not on disk whose rows stay because their mail store is not there to judge by.
    folders_kept: int = 0
    messages_kept: int = 0
    # The Thunderbird profile that was read, and what to know about how it was chosen.
    profile: Path | None = None
    profile_note: str | None = None
    # Folders left as they were because their files changed while being read.
    deferred: list[str] = field(default_factory=list)
    # For each folder this run parsed in full: what its files held and what was skipped.
    audits: dict[str, FolderAudit] = field(default_factory=dict)


class _DeadlineReached(Exception):
    pass


class ProfileChanged(RuntimeError):
    """The profile in use is not the one the index was built from."""


def ensure_origin_schema(conn: sqlite3.Connection) -> None:
    """Add the record of the profile an index was built from; no existing row changes."""
    conn.execute("CREATE TABLE IF NOT EXISTS index_origin(key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def built_from(conn: sqlite3.Connection) -> str | None:
    """The resolved profile folder the index was built from; None where no version recorded it yet."""
    try:
        row = conn.execute("SELECT value FROM index_origin WHERE key='profile'").fetchone()
    except sqlite3.OperationalError:  # An index from before the record: the table is not there.
        return None
    return row[0] if row else None


def _same_place(first, second) -> bool:
    """Whether two paths are one file or directory: by identity where both exist, else as resolved paths.

    Identity also holds across a link and across letter case on a file system
    that ignores it, where a resolved path keeps the spelling it was given.
    """
    try:
        return os.path.samefile(first, second)
    except OSError:
        return os.path.realpath(first) == os.path.realpath(second)


def _identity(path) -> tuple[int, int] | None:
    """What makes two paths one file or directory; None when nothing is there."""
    try:
        status = os.stat(path)
    except OSError:
        return None
    return status.st_dev, status.st_ino


def other_profile(conn: sqlite3.Connection, rows: Iterable, profile: Path,
                  folders: Iterable[Folder]) -> ProfileChanged | None:
    """Why ``profile`` may not refresh this index, as the refusal to raise; None when it may.

    ``rows`` are the index's folder records and ``folders`` those now on disk.
    Folders are known by name, so a refresh from another profile would replace
    or drop the indexed mail without a word. The index records the profile it
    was built from, and only that record decides: where mail is kept says
    nothing, since two profiles can share an account directory and one profile
    can move its own, and folder names say nothing either, since any two
    profiles have an Inbox. A profile that was moved is therefore another
    directory like any other; a full rebuild takes it over.

    An index from before the record is taken over only by the profile that
    would read the very files it was built from, judged folder by folder: at
    least one indexed folder is, by file identity, the folder ``profile`` finds
    under that name, and every other one is either that too, or gone from a
    mail directory of ``profile``, or the empty file ``profile`` would find
    under that name if it held mail. A directory prefs.js names but discovery
    does not use says nothing.
    """
    rows = list(rows)
    recorded = built_from(conn)
    if recorded is not None:
        # Also while it holds nothing yet: a rebuild for that profile may be under way.
        return None if _same_place(recorded, profile) else profile_changed(Path(recorded), profile)
    if not rows:
        # Messages whose folders the index no longer lists are somebody's mail all the
        # same, and nothing ties them to this profile. Only a truly empty index is nobody's.
        orphaned = conn.execute("SELECT 1 FROM emails LIMIT 1").fetchone()
        return profile_changed(None, profile) if orphaned else None
    found = {folder.name: _identity(folder.path) for folder in folders}
    stores = mail_stores(profile)
    claimed = claimed_directories(profile)
    corresponding = 0
    for row in rows:
        path = row["path"]
        identity = _identity(path) if path else None
        if path and identity is None and _lies_in(Path(path), claimed):
            # Deleted since, or its volume is not mounted. A folder that is gone from
            # somewhere else was another profile's, which may only be away.
            continue
        if identity is not None and found.get(row["folder"]) == identity:
            corresponding += 1
        elif identity is None or not _empty_folder_of(profile, stores, Path(path), row["folder"]):
            return profile_changed(None, profile, Path(path) if path else None)
    return None if corresponding else profile_changed(None, profile, Path(rows[0]["path"]))


def _lies_in(path: Path, directories: Iterable[Path]) -> bool:
    """Whether ``path`` is one of ``directories`` or below one, where neither need be on disk.

    Decided at the nearest ancestor that exists, by its identity: an index may
    have written another spelling of a directory than the profile gives. Only
    what lies below that ancestor, which no file system can vouch for, is
    compared as written.
    """
    def anchored(target: Path) -> tuple[Path, list[str]]:
        current, below = Path(os.path.abspath(target)), []
        while _identity(current) is None and current.parent != current:
            below.insert(0, current.name)
            current = current.parent
        return current, below

    nearest, below = anchored(path)
    above = {_identity(ancestor) for ancestor in (nearest, *nearest.parents)}
    for directory in directories:
        there, missing = anchored(directory)
        if (_identity(there) in above) if not missing else (
                _identity(there) == _identity(nearest) and below[:len(missing)] == missing):
            return True
    return False


def _empty_folder_of(profile: Path, stores: list[tuple[Path, str]], path: Path, name: str) -> bool:
    """Whether ``path`` is an empty file that ``profile`` would find as folder ``name`` if it held mail.

    Discovery leaves out a folder Thunderbird has emptied. The path is placed
    in a mail store by the identity of its directories, not by its spelling:
    on a file system that ignores case the index may have written another.
    """
    try:
        status = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(status.st_mode) or status.st_size:
        return False
    roots = {_identity(root): root for root, _ in stores}
    roots.pop(None, None)  # a store that is not there holds no file
    for parent in path.parents:
        root = roots.get(_identity(parent))
        if root is not None:
            return _folder_name(profile, root / path.relative_to(parent), stores) == name
    return False


def profile_changed(origin: Path | None, profile: Path, example: Path | None = None) -> ProfileChanged:
    """The refusal to refresh an index of ``origin`` from ``profile``, with both ways out.

    ``origin`` is None for an index from before the profile was recorded;
    ``example`` is then an indexed folder that is not one of ``profile``'s.
    """
    rebuild = (f"To rebuild the index from {profile}, run `tbmail reindex --full` (the reindex tool with "
               "full=true); that discards the index of the other profile.")
    if origin is None:
        refusal = ProfileChanged(
            "This index was built before the profile was recorded, and its folders are not those of the profile "
            f"in use ({profile})" + (f": {example} is not one of them" if example else "") + ". Refreshing would "
            f"replace the indexed mail. To keep it, set TB_PROFILE to the profile it was built from. {rebuild}")
    else:
        gone = "" if origin.is_dir() else ", which is not on disk now (not mounted, or moved)"
        refusal = ProfileChanged(
            f"This index was built from the Thunderbird profile {origin}{gone}, but the profile in use is now "
            f"{profile}. Refreshing would replace the indexed mail. To keep the first, set "
            f"TB_PROFILE={origin}. {rebuild}")
    refusal.origin, refusal.example = origin, example
    return refusal


def _store(conn: sqlite3.Connection, row_id: int, folder: str, m: ParsedMessage, extract: bool = True) -> int:
    """Write message ``m`` of ``folder`` as row ``row_id``; return 1 if the row was added or changed, else 0.

    Without ``extract`` the attachment text already indexed is kept. State is
    written apart: a flag change alone is no reason to extract a message's
    attachments again, and does not count as a change.
    """
    fields = ("folder", *m.__dataclass_fields__)
    values = (folder, *(getattr(m, f) for f in m.__dataclass_fields__))
    updated = [f for f in fields if f not in _STATE_FIELDS and (extract or f not in _ATTACHMENT_FIELDS)]
    assignments = ",".join(f"{f}=excluded.{f}" for f in updated)
    changed = " OR ".join(f"emails.{f} IS NOT excluded.{f}" for f in updated)
    written = conn.execute(
        f"INSERT INTO emails(id,{','.join(fields)}) VALUES ({','.join('?' for _ in range(len(values)+1))}) "
        f"ON CONFLICT(id) DO UPDATE SET {assignments} WHERE {changed}", (row_id, *values)).rowcount
    conn.execute("UPDATE emails SET unread=?1, starred=?2 WHERE id=?3"
                 " AND (unread IS NOT ?1 OR starred IS NOT ?2)", (m.unread, m.starred, row_id))
    links = message_ids(m.in_reply_to) + json.loads(m.references_json)
    conn.execute("DELETE FROM message_links WHERE email_id=?", (row_id,))
    conn.executemany("INSERT OR IGNORE INTO message_links(email_id,message_id) VALUES (?,?)",
                     [(row_id, link) for link in links])
    return written


class _Unindexed(Exception):
    """A message Thunderbird lists with its body is in the file and not in the index: only a parse adds it."""


def _apply_listing(conn: sqlite3.Connection, folder: Folder, placement: _Placement, deadline: float | None,
                   next_id: int, parsed: bool = True) -> tuple[dict, int]:
    """Bring a folder's rows in line with Thunderbird's listing; return what it comes to and the next free id.

    A message Thunderbird no longer lists leaves the index, the others take
    Thunderbird's read/starred state, and each message it lists without a body
    gets an entry made of its headers, unless the folder's file holds that
    message already (its body has arrived and the summary does not say so
    yet). Nothing is written if the deadline arrives first.

    Without a parse just before (``parsed`` false), a listed message that has
    no row raises _Unindexed: an earlier listing had it left out, and this one
    says it is there after all. Messages the parser could not read are the
    exception, as many as the folder's parse record counts.
    """
    gone, states, held, bodies, unsettled, placed = [], [], defaultdict(deque), set(), 0, set()
    # Two queries, each answered from an index: one over every column would read each message.
    stored = {row[0]: (row[1], row[2]) for row in conn.execute(
        "SELECT id, unread, starred FROM emails WHERE folder=?", (folder.name,))}
    try:
        lines = open(folder.path, "rb")
    except OSError:
        lines = None  # Nothing can be checked, so nothing is deleted.
    try:
        for row in conn.execute("SELECT id, source_offset, body_truncated, stable_key FROM emails WHERE folder=?",
                                (folder.name,)).fetchall():
            _in_time(deadline)
            if row["body_truncated"] == BODY_NOT_DOWNLOADED:
                held[row["stable_key"]].append(row["id"])
            elif (placement.dead(row["source_offset"]) and not placement.awaits(row["stable_key"])
                  and _written_by_thunderbird(lines, row["source_offset"])):
                gone.append(row["id"])
            else:
                bodies.add(row["stable_key"])
                placed.add(row["source_offset"])
                unsettled += row["source_offset"] not in placement.at
                state = tuple(placement.state(row["source_offset"]).values())
                if state != stored[row["id"]]:
                    states.append((*state, row["id"]))
    finally:
        if lines:
            lines.close()
    if not parsed and len(placement.at.keys() - placed) > _unreadable(conn, folder):
        raise _Unindexed
    entries, left_out = [], 0
    for message in placement.headers:
        _in_time(deadline)
        entry = _header_entry(message)
        if entry.stable_key in bodies:
            continue
        if placement.kind:
            left_out += 1  # Counted, not made: one an earlier version made goes with the rest of ``held``.
        else:
            entries.append((held[entry.stable_key].popleft() if held[entry.stable_key] else None, entry))
    gone.extend(row_id for ids in held.values() for row_id in ids)
    conn.executemany("DELETE FROM emails WHERE id=?", [(row_id,) for row_id in gone])
    conn.executemany("UPDATE emails SET unread=?, starred=? WHERE id=?", states)
    for row_id, entry in entries:
        if row_id is None:
            row_id, next_id = next_id, next_id + 1
        _store(conn, row_id, folder.name, entry)
    return {"listed": placement.listed, "header_only": len(entries), "unsettled": unsettled,
            "hidden": len(gone) - sum(len(ids) for ids in held.values()),
            **({"left_out": left_out, "kind": placement.kind} if placement.kind else {})}, next_id


def _unreadable(conn: sqlite3.Connection, folder: Folder) -> int:
    """How many messages of a folder's file its last full parse could not index, deleted ones apart; 0 if unknown."""
    row = conn.execute("SELECT a.skipped FROM folder_audit a JOIN folders f ON f.folder=a.folder AND f.size IS a.size"
                       " AND f.mtime IS a.mtime WHERE a.folder=?", (folder.name,)).fetchone()
    return sum(count for reason, count in json.loads(row[0])["counts"].items() if reason != "deleted") if row else 0


def _record_listing(conn: sqlite3.Connection, folder: Folder, summary: tuple[int, float], indexed_at: int | None,
                    applied: dict | None) -> None:
    """Note which summary a folder's rows were compared with, and what came of it (see ensure_listing_schema)."""
    if applied is None:
        # No listing to go by: its entries without a body stay as the last one left them.
        applied = {"listed": None, "unsettled": 0, "header_only": conn.execute(
            "SELECT count(*) FROM emails WHERE folder=? AND body_truncated=?",
            (folder.name, BODY_NOT_DOWNLOADED)).fetchone()[0]}
    conn.execute("INSERT OR REPLACE INTO folder_listing(folder, summary_size, summary_mtime, size, mtime, indexed_at,"
                 " listed, header_only, unsettled, left_out, kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (folder.name, *summary, folder.size, folder.mtime, indexed_at, applied["listed"],
                  applied["header_only"], applied["unsettled"], applied.get("left_out", 0), applied.get("kind")))


def _note_hidden(conn: sqlite3.Connection, folder: Folder, prior, hidden: int) -> None:
    """Keep a folder's parse record and tail anchor true after ``hidden`` of its messages left without a parse."""
    if not hidden:
        return
    row = conn.execute("SELECT skipped FROM folder_audit WHERE folder=?", (folder.name,)).fetchone()
    if row:
        skipped = json.loads(row["skipped"])
        skipped["counts"]["deleted"] = skipped["counts"].get("deleted", 0) + hidden
        conn.execute("UPDATE folder_audit SET skipped=? WHERE folder=?", (json.dumps(skipped), folder.name))
    # A tail refresh starts from the last indexed message: if that one left, the last that is still there.
    if prior["anchor_id"] is not None and not conn.execute(
            "SELECT 1 FROM emails WHERE id=?", (prior["anchor_id"],)).fetchone():
        conn.execute("UPDATE folders SET anchor_id=?, anchor_offset=?, anchor_length=?, anchor_digest=?"
                     " WHERE folder=?", (*_anchor_state(conn, folder), folder.name))


def is_busy(error: sqlite3.OperationalError) -> bool:
    return getattr(error, "sqlite_errorcode", None) in (5, 6) or "locked" in str(error)


def _unchanged(conn: sqlite3.Connection, prior, folder: Folder) -> bool:
    """Whether ``folder`` matches its indexed state, so reindex would skip it."""
    from . import maildir
    if (prior is None or prior["schema_version"] != FOLDER_SCHEMA_VERSION or prior["path"] != str(folder.path)
            or prior["size"] != folder.size or prior["mtime"] != folder.mtime):
        return False
    if not isinstance(folder, maildir.MaildirFolder):
        return True
    try:
        return maildir.fingerprint_matches(conn, folder)
    except sqlite3.OperationalError:  # Read-only index without Maildir checkpoints yet.
        return False


def folder_changes(conn: sqlite3.Connection, folders: Iterable[Folder]) -> tuple[list[Folder], list[Folder]]:
    """Split folders that differ from the index into (unindexed, reconcile_only).

    Uses stats, plus one bounded read per mbox whose size is unchanged since
    it was last indexed. Thunderbird appends new mail to an mbox and patches
    status flags in place, so such an mbox whose last indexed message is intact
    holds no unindexed mail: it waits only for a full refresh. Anything else
    (another size, a moved anchor, a new folder, a changed Maildir directory)
    may hold unindexed mail. So does, in this sense, an IMAP folder whose
    summary Thunderbird has written since: what it lists there may have been
    deleted, flagged or added without a byte of the mail file changing.
    """
    from . import maildir
    seen = {row["folder"]: row for row in conn.execute("SELECT * FROM folders")}
    records = listing_records(conn)
    unindexed, reconcile = [], []
    for folder in folders:
        prior = seen.get(folder.name)
        keys = prior.keys() if prior is not None else ()
        if (prior is None or prior["schema_version"] != FOLDER_SCHEMA_VERSION
                or prior["path"] != str(folder.path)):
            unindexed.append(folder)
        elif isinstance(folder, maildir.MaildirFolder):
            if "dir_mtime" not in keys or prior["dir_mtime"] != folder.dir_mtime:
                unindexed.append(folder)
        elif _listing_due(records.get(folder.name), prior, folder):
            # Its file may be as indexed: Thunderbird's own list of it is not.
            unindexed.append(folder)
        elif prior["size"] == folder.size and prior["mtime"] == folder.mtime:
            continue
        elif _patched_in_place(prior, folder):
            reconcile.append(folder)
        else:
            unindexed.append(folder)
    return unindexed, reconcile


def _patched_in_place(prior, folder: Folder) -> bool:
    """Whether an mbox differs from its indexed rows by in-place patches alone.

    Its size is the one indexed through and its last indexed message is
    intact, so every row's offset still leads to that row's message.
    """
    tail = _tail_state(prior)
    return bool(tail and prior["schema_version"] == FOLDER_SCHEMA_VERSION and prior["path"] == str(folder.path)
                and folder.size == tail["tail_size"] and _anchor_offset(folder, tail) is not None)


def _state_due(prior, folder: Folder) -> bool:
    """Whether an indexed folder's stored read/starred state predates its files."""
    from . import maildir
    if prior is None or not folder.keeps_state:
        return False
    if isinstance(folder, maildir.MaildirFolder):
        # A changed message file is parsed again, state included; only a folder
        # indexed before state was recorded needs a visit of its own.
        return prior["state_mtime"] is None
    return (prior["state_size"], prior["state_mtime"]) != (folder.size, folder.mtime)


def state_changes(conn: sqlite3.Connection, folders: Iterable[Folder], deadline: float | None = None,
                  listed: Collection[str] = (), unlisted: Collection[str] = (),
                  timed_out: dict[str, float] | None = None) -> tuple[list[Folder], list[Folder]]:
    """Split indexed folders whose read/starred state is not current into (due, unrecorded).

    ``due`` folders keep state in their files, which changed since it was read:
    a refresh re-reads it. ``unrecorded`` folders have no current note of
    whether they keep state at all; any refresh writes it. Stats only for an
    mbox; a Maildir that keeps state costs one lstat per message, because
    Thunderbird patches a message file without touching its directory. No
    such listing starts or goes on after ``deadline`` (time.monotonic()): a
    Maildir not listed in full counts as due, since nothing says its state is
    current. ``listed`` names Maildir folders already known to be current,
    which are not listed again; ``unlisted`` names ones not to list, which
    count as due. A listing cut off by the deadline is added to ``timed_out``
    with the seconds it had.
    """
    from . import maildir
    seen = {row["folder"]: row for row in conn.execute("SELECT * FROM folders")}
    due, unrecorded = [], []
    for folder in folders:
        prior = seen.get(folder.name)
        if prior is None:
            continue  # Not indexed at all: folder_changes reports it.
        if "keeps_state" not in prior.keys() or prior["keeps_state"] != int(folder.keeps_state):
            unrecorded.append(folder)
            if "keeps_state" not in prior.keys():
                continue
        if not folder.keeps_state:
            continue
        if isinstance(folder, maildir.MaildirFolder) and prior["state_mtime"] is not None:
            if folder.name in listed:
                continue
            current = False
            # A changed directory is due without a listing: the refresh makes its own.
            if (prior["dir_mtime"] == folder.dir_mtime and folder.name not in unlisted
                    and (deadline is None or time.monotonic() < deadline)):
                listing_started = time.monotonic()
                try:
                    current = maildir.fingerprint_matches(
                        conn, maildir.snapshot(folder.path, folder.name, deadline=deadline))
                except TimeoutError:
                    if timed_out is not None:
                        timed_out[folder.name] = deadline - listing_started
                except (OSError, ValueError, sqlite3.OperationalError):
                    pass
            if not current:
                due.append(folder)
        elif _state_due(prior, folder):
            due.append(folder)
    return due, unrecorded


def _refresh_state(conn: sqlite3.Connection, folder: Folder, deadline: float | None,
                   before: int | None = None) -> None:
    """Re-read the read/starred state of an mbox's indexed messages from its file.

    Thunderbird patches the status header in place, so each row's recorded
    offset still leads to its message; only the bytes around that offset are
    read, never the message. ``before`` limits the pass to rows ahead of that
    offset. Nothing is written if the deadline arrives first.
    """
    query, values = "SELECT id,source_offset,message_id,unread,starred FROM emails WHERE folder=?", [folder.name]
    if before is not None:
        query += " AND (source_offset IS NULL OR source_offset < ?)"
        values.append(before)
    changes = []
    with open(folder.path, "rb") as source:
        for row in conn.execute(query + " ORDER BY source_offset", values).fetchall():
            if deadline is not None and time.monotonic() >= deadline:
                raise _DeadlineReached
            state = _state_at(source, row["source_offset"], row["message_id"] or "")
            if (state["unread"], state["starred"]) != (row["unread"], row["starred"]):
                changes.append((state["unread"], state["starred"], row["id"]))
    conn.executemany("UPDATE emails SET unread=?,starred=? WHERE id=?", changes)


_TAIL_COLUMNS = ("tail_size", "anchor_id", "anchor_offset", "anchor_length", "anchor_digest")


def _tail_state(prior) -> dict | None:
    """The tail-refresh state of a folders row, if it belongs to the row's baseline.

    A writer that does not know these columns (an older version still running)
    re-parses a folder by updating size and mtime only; the recorded baseline
    then no longer matches and the tail state is ignored until repaired.
    """
    if (prior is None or "tail_base_size" not in prior.keys() or prior["tail_size"] is None
            or not prior["anchor_digest"] or not prior["anchor_length"]):
        return None
    if prior["tail_base_size"] != prior["size"] or prior["tail_base_mtime"] != prior["mtime"]:
        return None
    return {name: prior[name] for name in _TAIL_COLUMNS}


def _anchor_state(conn: sqlite3.Connection, folder: Folder) -> tuple:
    """Anchor columns for an mbox as indexed now: its last message by file offset."""
    row = conn.execute("SELECT id,source_offset,source_length FROM emails WHERE folder=? AND source_offset IS NOT NULL"
                       " AND source_length IS NOT NULL ORDER BY source_offset DESC LIMIT 1", (folder.name,)).fetchone()
    if row is None:
        return (None,) * 4
    read = _anchor_read(folder.path, row["source_offset"], row["source_length"])
    return (row["id"], row["source_offset"], row["source_length"], read[0]) if read else (None,) * 4


def _anchor_read(path: Path, offset: int, length: int) -> tuple[str, int] | None:
    """Digest of all ``length`` bytes of a message and its "From " line offset.

    The headers Thunderbird patches in place are left out, so a read/unread
    toggle does not invalidate it. None if no "From " line ends at ``offset``,
    if fewer bytes could be read, or if the message is empty or too large: an
    empty digest would match any message later written at that offset.
    """
    if not 0 < length <= ANCHOR_MAX_BYTES:
        return None
    digest, head, left = hashlib.sha256(), b"", length
    try:
        with open(path, "rb") as source:
            begin = max(0, offset - 1024)
            source.seek(begin)
            before = source.read(offset - begin)
            line = before.rfind(b"\n", 0, len(before) - 1) + 1
            if (len(before) != offset - begin or not before.endswith(b"\n") or (line == 0 and begin > 0)
                    or not before[line:].startswith(b"From ")):
                return None
            while left:
                chunk = source.read(min(left, _ANCHOR_CHUNK))
                if not chunk:
                    return None
                left -= len(chunk)
                if head is None:
                    digest.update(chunk)
                    continue
                head += chunk
                blank = re.search(rb"\r?\n\r?\n", head)
                if blank or not left:
                    split = blank.end() if blank else len(head)
                    digest.update(_MUTABLE_HEADERS.sub(b"", head[:split]) + head[split:])
                    head = None
                elif len(head) > _ANCHOR_CHUNK:
                    return None  # No end of headers in the first MiB: not worth tracking.
    except OSError:
        return None
    return digest.hexdigest(), begin + line


def _anchor_offset(folder: Folder, tail: dict) -> int | None:
    """The "From " line offset of the last indexed message, if its bytes are unchanged."""
    read = _anchor_read(folder.path, tail["anchor_offset"], tail["anchor_length"])
    return read[1] if read and read[0] == tail["anchor_digest"] else None


def _tail_anchor(conn: sqlite3.Connection, folder: Folder, prior) -> dict | None:
    """The last indexed message of an mbox that has only grown, if still intact.

    A tail refresh re-parses from this message, so one that Thunderbird was
    still writing when indexed is completed. Compaction or any rewrite of the
    file before it changes the anchor digest and falls back to a full parse.
    """
    tail = _tail_state(prior)
    if (tail is None or prior["schema_version"] != FOLDER_SCHEMA_VERSION or prior["path"] != str(folder.path)
            or folder.size <= tail["tail_size"]):
        return None
    from_offset = _anchor_offset(folder, tail)
    if from_offset is None:
        return None
    row = conn.execute("SELECT id,stable_key,source_key,source_offset FROM emails "
                       "WHERE id=? AND folder=? AND source_offset=?",
                       (tail["anchor_id"], folder.name, tail["anchor_offset"])).fetchone()
    if row is None or row["source_key"] is None:
        return None
    return {**dict(row), "from_offset": from_offset, "anchor_length": tail["anchor_length"]}


def reindex(
    db_path: Path | None = None,
    *,
    full: bool = False,
    profile: Path | None = None,
    progress: Callable[[str], None] | None = None,
    folder: str | None = None,
    only: Collection[str] | None = None,
    deadline: float | None = None,
    state: bool = True,
) -> IndexStats:
    """Refresh the index atomically per folder while preserving message IDs.

    A folder is re-parsed only when its mbox size or mtime changed since the
    last run, so day-to-day reindexing is cheap. ``folder`` (a folder name or
    its file path) limits the run to that folder; no other folder is parsed.
    ``only`` limits it to these discovered folder names, ignoring unknown ones.
    With a ``deadline`` (time.monotonic()), smaller folders go first; a folder
    unfinished at the deadline is rolled back and listed in ``unrefreshed``.
    A deadline run (refresh at search time) indexes only the appended tail of
    an mbox that has only grown, skips a full mbox parse it cannot finish,
    defers attachment text of new mbox mail, and removes no missing folders.
    It records an mbox as reconciled only after a full parse that changed no
    message, so the next run without a deadline still reconciles in-place
    changes and deletions before a tail, and extracts deferred attachments.
    Read/starred state is recorded for folders that keep it in their files.
    An indexed mbox that needs nothing else (its file is as indexed, or, in a
    deadline run, differs by in-place patches alone) has only that state
    re-read at its messages' offsets, without parsing any message.
    ``state=False`` (a search that does not filter by state) does no work for
    state alone: messages it parses anyway get theirs, and a folder whose
    other messages may have changed state keeps a baseline that says so.

    An mbox of an IMAP account says none of this in its file, and keeps mail
    deleted in Thunderbird until the folder is compacted. Thunderbird's own
    listing of the folder (``summary.folder_listing``) does: a message it
    proves deleted is not indexed, the others take its read/starred state,
    and each message it lists without a body gets an entry made of its
    headers (``BODY_NOT_DOWNLOADED``). The listing is applied in every parse
    of such a folder and, when the summary alone changed, in a pass like the
    one for state, whatever ``state`` says. Where it cannot be used the
    folder is indexed as before.
    """
    from . import maildir, policy
    policy.require("index", tool="reindex")
    started = time.time()
    budget = deadline - time.monotonic() if deadline is not None else None
    note = None
    if profile is None:
        choice = locate_profile()
        profile, note = choice.path, choice.note()
    # The directory is settled once: a link to the profile that is pointed elsewhere
    # while this run reads mail does not lead its later folders into another profile.
    source = Path(os.path.realpath(profile))
    # At search time, list Maildir message files only for folders to refresh.
    folders = discover_folders(source, files=deadline is None)
    # The loop below reuses the name ``folder`` for each discovered folder.
    wanted, scoped, selected = folder, folder is not None, folders
    if scoped:
        wanted_path = Path(os.path.realpath(Path(wanted).expanduser()))
        selected = [f for f in folders if f.name == wanted or f.path == wanted_path]
    if only is not None:
        selected = [f for f in selected if f.name in only]
    unknown = ValueError(f"Unknown folder: {wanted}. Use a name from `tbmail folders` or the folder's file path.")
    stats = IndexStats(profile=profile, profile_note=note)

    # Folders commit one at a time, so an interrupted first build leaves a
    # usable but partial index. Mark it until a run finishes every folder.
    fresh = not Path(db_path or default_db_path()).expanduser().is_file()
    if scoped and not selected and fresh:
        raise unknown
    # A profile without mail is the wrong profile or one Thunderbird has not
    # filled yet. Building an empty index from it would look like success. An
    # index that has folders still goes on, so that mail deleted since leaves it.
    no_mail = FileNotFoundError(
        f"No mail folders were found in the Thunderbird profile {profile}. Local search reads mail that "
        "Thunderbird has downloaded there. If Thunderbird uses another profile, set TB_PROFILE to that "
        "profile folder; `tbmail status` shows the one in use.") if not folders and deadline is None else None
    if no_mail and fresh:
        raise no_mail
    # A search-time refresh must not wait out another writer's migration lock.
    conn = connect(db_path, deadline=deadline)
    try:
        _wait_at_most(conn, deadline)
        # Whose index this is, is decided and recorded under the write lock, in one
        # transaction: two runs for different profiles cannot both pass, and the record
        # never names a profile whose mail is not what the index holds.
        conn.execute("BEGIN IMMEDIATE")
        maildir.ensure_schema(conn)
        ensure_audit_schema(conn)
        ensure_origin_schema(conn)
        ensure_listing_schema(conn)
        if deadline is None:
            conn.execute(_STATE_INDEX)  # An index migrated by a search has none yet.
            conn.execute(_LISTING_INDEX)
        if fresh:
            conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES ('build_incomplete',1)")
        seen = {row["folder"]: row for row in conn.execute("SELECT * FROM folders")}
        if no_mail and not seen:
            raise no_mail
        # The index belongs to one profile. Only a full rebuild hands it to another;
        # every other run stops before it reads or writes anything.
        refusal = other_profile(conn, seen.values(), source, folders)
        if refusal is not None:
            if not full:
                # Said with the path as the user gave it.
                raise profile_changed(refusal.origin, profile, refusal.example)
            if not folders:
                # Not even a full rebuild trades indexed mail for a profile that has
                # none: that is the wrong profile, and the result would be an empty index.
                conn.rollback()
                raise no_mail or FileNotFoundError(
                    f"No mail folders were found in the Thunderbird profile {profile}.")
            # The rebuild that was asked for: the other profile's mail goes in the
            # transaction that records the new owner, before anything is indexed.
            # Interrupted after it, the index is this profile's, incomplete, and a
            # plain refresh carries on. Vectors of the removed mail are ignored by
            # search and pruned by the next embedding run.
            stats.folders_removed = len(seen)
            stats.messages_removed = conn.execute("DELETE FROM emails").rowcount
            for table in ("folders", "folder_audit", "folder_listing", "maildir_entries", "maildir_folders"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("INSERT OR REPLACE INTO index_meta(key,value) VALUES ('build_incomplete',1)")
            seen = {}
        # A profile without any mail folder is never recorded as an owner.
        owner = built_from(conn)
        if folders and (owner is None or not _same_place(owner, source)):
            owner = str(source)
            conn.execute("INSERT OR REPLACE INTO index_origin(key, value) VALUES ('profile', ?)", (owner,))
        conn.commit()

        def still_ours() -> None:
            """Inside a write transaction: stop if the index was handed to another profile meanwhile."""
            now = built_from(conn)
            if now != owner:
                conn.rollback()
                raise profile_changed(Path(now) if now else None, profile)
        # Discovery skips a folder Thunderbird has emptied to a zero-length file.
        # While it is still indexed it is a valid choice: nothing is parsed and
        # the cleanup below drops its rows.
        if scoped and not selected and not any(
                wanted == row["folder"] or str(wanted_path) == row["path"] for row in seen.values()):
            raise unknown

        records = listing_records(conn)
        # Read once, and only for a summary that does not keep the folder's flags.
        cached_flags = functools.cache(lambda: folder_flags(profile))

        def due(prior, folder) -> bool:
            # Thunderbird's listing says which messages are still there, so it is
            # applied whether or not the caller asked for state.
            return state and _state_due(prior, folder) or _listing_due(records.get(folder.name), prior, folder)

        def same(first, second) -> bool:
            return (tuple(first) if first else None) == (tuple(second) if second else None)

        def next_free_id() -> int:
            return max(conn.execute("SELECT value FROM index_meta WHERE key='next_message_id'").fetchone()[0],
                       conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM emails").fetchone()[0])

        def summary_in_time(folder) -> bool:
            return deadline is None or folder.summary[0] <= (deadline - time.monotonic()) * SEARCH_SUMMARY_BYTES_PER_SECOND

        def state_only(prior, folder, unchanged: bool) -> bool:
            return (not full and not isinstance(folder, maildir.MaildirFolder) and due(prior, folder)
                    and (unchanged or (deadline is not None and _patched_in_place(prior, folder))))

        anchors, state_passes, listing_seconds = {}, set(), {}

        def parse_interrupted(folder, parse_started) -> None:
            conn.rollback()
            # Remembered only if it had (nearly) the whole budget to itself:
            # connecting, migrating or waiting for the lock does not count.
            # Listing a Maildir does: every try for the folder pays it again.
            if attempted == 1 and (deadline - parse_started + listing_seconds.get(folder.name, 0)
                                   >= INTERRUPTED_BUDGET_SHARE * budget):
                stats.interrupted = folder.name
            stats.unrefreshed.append(folder.name)
        if deadline is not None:
            snapshots = []
            for folder in selected:
                # Planning costs a Maildir listing or the hash of an mbox's last
                # message (up to ANCHOR_MAX_BYTES) per folder: none starts late.
                if isinstance(folder, maildir.MaildirFolder):
                    listing_started = time.monotonic()
                    try:
                        folder = maildir.snapshot(folder.path, folder.name, folder.keeps_state, deadline=deadline)
                    except TimeoutError:
                        # Not listed, so not known to be unchanged. With (nearly)
                        # the whole budget gone on it, the next try would end the same.
                        if deadline - listing_started >= INTERRUPTED_BUDGET_SHARE * budget:
                            stats.interrupted = folder.name
                        stats.unrefreshed.append(folder.name)
                        continue
                    except OSError:  # Includes SnapshotChanged: still being written.
                        stats.folders_deferred += 1
                        stats.deferred.append(folder.name)
                        continue
                    listing_seconds[folder.name] = time.monotonic() - listing_started
                elif not full and time.monotonic() < deadline:
                    prior = seen.get(folder.name)
                    anchors[folder.name] = _tail_anchor(conn, folder, prior)
                    if state_only(prior, folder, _unchanged(conn, prior, folder)):
                        state_passes.add(folder.name)
                snapshots.append(folder)
            # Cheapest first: tail and state passes take milliseconds, full parses grow with size.
            selected = sorted(snapshots, key=lambda f: (anchors.get(f.name) is None and f.name not in state_passes,
                                                        f.size))

        stamps, repairs, attempted = [], [], 0
        for folder in selected:
            is_maildir = isinstance(folder, maildir.MaildirFolder)
            prior = seen.get(folder.name)
            unchanged = not full and _unchanged(conn, prior, folder)
            if unchanged and not due(prior, folder):
                stats.folders_skipped += 1
                if is_maildir and prior["dir_mtime"] != folder.dir_mtime:
                    stamps.append((folder.dir_mtime, folder.name))
                if not is_maildir and _tail_state(prior) is None:
                    repairs.append(folder)
                continue
            anchor = anchors.get(folder.name)
            only_state = (folder.name in state_passes if deadline is not None
                          else state_only(prior, folder, unchanged))
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stats.unrefreshed.append(folder.name)
                    continue
                if not is_maildir and not full and not only_state:
                    if anchor is None and folder.size > remaining * SEARCH_PARSE_BYTES_PER_SECOND:
                        stats.too_large.append(folder.name)
                        stats.unrefreshed.append(folder.name)
                        continue
                if only_state and folder.summary is not None and not summary_in_time(folder):
                    stats.too_large.append(folder.name)
                    stats.unrefreshed.append(folder.name)
                    continue
                # Another refresh (timer, tbmail, MCP server) may hold the write
                # lock for a whole folder; wait no longer than the budget.
                conn.execute(f"PRAGMA busy_timeout={int(remaining * 1000)}")

            if progress:
                doing = ("indexing" if not only_state else "reading read/starred state of" if folder.summary is None
                         else "reading Thunderbird's list of")
                progress(f"{doing} {folder.name} ({folder.size // (1024*1024)} MB)")

            try:
                conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if deadline is None or not is_busy(error):
                    raise
                stats.index_busy = True
                stats.unrefreshed.append(folder.name)
                continue
            still_ours()
            # Another process may have refreshed this folder since ``seen`` was
            # read; every decision and write below must use its current row.
            current = conn.execute("SELECT * FROM folders WHERE folder=?", (folder.name,)).fetchone()
            record = conn.execute("SELECT * FROM folder_listing WHERE folder=?", (folder.name,)).fetchone()
            if not (same(current, prior) and same(record, records.get(folder.name))):
                prior, records[folder.name] = current, record
                unchanged = not full and _unchanged(conn, prior, folder)
                if unchanged and not due(prior, folder):
                    conn.rollback()
                    stats.folders_skipped += 1
                    continue
                was_only_state, only_state = only_state, state_only(prior, folder, unchanged)
                if deadline is not None and was_only_state and not only_state:
                    # Another process changed what this folder needs; a parse
                    # was not weighed against the budget, so it waits.
                    conn.rollback()
                    stats.unrefreshed.append(folder.name)
                    continue
                if deadline is not None and not is_maildir and not full:
                    anchor = _tail_anchor(conn, folder, prior)
            if deadline is not None and not is_maildir and not full and not only_state and anchor is None:
                # The lock wait (and any new anchor read) came out of the budget,
                # and a full parse cannot stop partway through scanning the file.
                # This also holds a pass planned as a tail, now needing a full
                # parse, to the same limit as one planned from the start.
                remaining = deadline - time.monotonic()
                if remaining <= 0 or folder.size > remaining * SEARCH_PARSE_BYTES_PER_SECOND:
                    conn.rollback()
                    if remaining > 0:
                        stats.too_large.append(folder.name)
                    stats.unrefreshed.append(folder.name)
                    continue
            if only_state:
                # No message is parsed, so the folder stays as unreconciled as it
                # was: only what its state, or Thunderbird's listing, was read for
                # advances.
                pass_started = time.monotonic()
                placement = applied = None
                try:
                    if folder.summary is None:
                        _refresh_state(conn, folder, deadline)
                    elif (placement := _placement(folder, deadline, cached_flags)) is not None:
                        applied, next_id = _apply_listing(conn, folder, placement, deadline, next_free_id(),
                                                          parsed=False)
                except _DeadlineReached:
                    conn.rollback()
                    # Like a parse below: a pass that had (nearly) the whole
                    # budget would only spend the next search's as well.
                    if deadline - pass_started >= INTERRUPTED_BUDGET_SHARE * budget:
                        stats.interrupted = folder.name
                    stats.unrefreshed.append(folder.name)
                    continue
                except _Unindexed:
                    # Mail that is in the file and in Thunderbird's list is not in
                    # the index. The folder is parsed in full after all, at search
                    # time under the limit that holds for any full parse there.
                    conn.rollback()
                    if deadline is not None and folder.size > (deadline - time.monotonic()) * SEARCH_PARSE_BYTES_PER_SECOND:
                        stats.too_large.append(folder.name)
                        stats.unrefreshed.append(folder.name)
                        continue
                    conn.execute("BEGIN IMMEDIATE")
                    still_ours()
                    only_state, anchor = False, None
            if only_state:
                after = folder.path.stat()
                if after.st_size != folder.size or after.st_mtime != folder.mtime:
                    conn.rollback()
                    stats.folders_deferred += 1
                    stats.deferred.append(folder.name)
                    continue
                if folder.summary is None:
                    conn.execute("UPDATE folders SET keeps_state=1, state_size=?, state_mtime=? WHERE folder=?",
                                 (folder.size, folder.mtime, folder.name))
                    stats.state_refreshed += 1
                else:
                    if applied is not None:
                        conn.execute("UPDATE index_meta SET value=? WHERE key='next_message_id'", (next_id,))
                        _note_hidden(conn, folder, prior, applied["hidden"])
                        stats.listings[folder.name] = applied
                    _record_listing(conn, folder, placement.summary if placement else folder.summary,
                                    prior["indexed_at"], applied)
                conn.commit()
                if unchanged and _tail_state(prior) is None:
                    repairs.append(folder)
                continue
            attempted += 1
            parse_started = time.monotonic()
            # Attachment extraction can take seconds per document; at search time
            # it waits for the next full refresh, which runs it for these messages.
            extract = deadline is None or is_maildir
            # Thunderbird's listing, where the folder has one and there is time to
            # read it. A summary too large for a search's budget is left for the
            # next full refresh: the folder's new mail is indexed as before.
            placement, examined, summary_waits = None, False, False
            if folder.summary is not None:
                summary_waits = not summary_in_time(folder)
                if not summary_waits:
                    try:
                        placement, examined = _placement(folder, deadline, cached_flags), True
                    except _DeadlineReached:
                        parse_interrupted(folder, parse_started)
                        continue
            # Entries without a body are in no file. They are offered to the parse
            # all the same, after the rest: a message whose body has arrived takes
            # over the entry made of its headers, and with it that entry's id.
            # Otherwise they are left to the listing, unless a full rebuild finds none.
            keep_entries = folder.summary is not None and not (full and examined and placement is None)
            existing, entries = defaultdict(deque), set()
            for row in conn.execute(
                    "SELECT id, stable_key, body_truncated FROM emails WHERE folder=?1"
                    + (" AND (source_offset >= ?3 OR body_truncated = ?2)" if anchor else "")
                    + " ORDER BY body_truncated = ?2, id",
                    (folder.name, BODY_NOT_DOWNLOADED, *([anchor["source_offset"]] if anchor else []))):
                existing[row["stable_key"]].append(row["id"])
                if keep_entries and row["body_truncated"] == BODY_NOT_DOWNLOADED:
                    entries.add(row["id"])
            next_id = next_free_id()
            count = 0
            last = None
            changed_during_read = False
            # Rows written without attachment extraction, which may now carry
            # stale or missing attachment text until a full refresh.
            unextracted = 0
            audit = FolderAudit()
            if is_maildir:
                iterator = maildir.iter_messages(folder, conn, fill_state=state, audit=audit, deadline=deadline,
                                                 full=full or prior is None
                                                 or prior["schema_version"] != FOLDER_SCHEMA_VERSION)
            elif anchor:
                iterator = _iter_messages(folder.path, anchor["from_offset"], anchor["source_key"], audit=audit,
                                          deadline=deadline, extract_attachments=False, state=folder.keeps_state,
                                          listing=placement)
            else:
                iterator = _iter_messages(folder.path, audit=audit, deadline=deadline, listing=placement,
                                          **({} if extract else {"extract_attachments": False}),
                                          **({"state": True} if folder.keeps_state else {}))
            try:
                for m in iterator:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise _DeadlineReached
                    previous_id, previous_key = getattr(m, "_maildir_previous_id", None), m.stable_key
                    if (anchor and m.source_offset == anchor["source_offset"]
                            and (m.source_length or 0) >= anchor["anchor_length"]):
                        # Its bytes as indexed were verified by the digest and it
                        # holds them all: the same message, completed if it was
                        # indexed mid-write. Keep its ID even if its key changed.
                        previous_id, previous_key = anchor["id"], anchor["stable_key"]
                    if previous_id is not None and previous_id in existing[previous_key]:
                        existing[previous_key].remove(previous_id)
                        row_id = previous_id
                    else:
                        row_id = existing[m.stable_key].popleft() if existing[m.stable_key] else next_id
                    if row_id == next_id:
                        next_id += 1
                        if not extract and m.attachment_count:
                            stats.attachments_deferred += 1
                    written = _store(conn, row_id, folder.name, m, extract)
                    if not extract:
                        unextracted += written
                    if is_maildir:
                        maildir.record_entry(conn, folder, m, row_id)
                    count += 1
                    last = (row_id, m)
            except maildir.SnapshotChanged:
                changed_during_read = True
            except _DeadlineReached:
                iterator.close()
                parse_interrupted(folder, parse_started)
                continue
            # Every message parsed above carries its state. A tail pass leaves
            # the rows before its anchor, and a Maildir indexed before state
            # was recorded its unchanged files: read here only if state matters
            # to the caller, else the baseline below keeps saying "not current".
            state_current = folder.keeps_state and (state or not (
                anchor or (is_maildir and prior is not None and prior["state_mtime"] is None)))
            if anchor and state_current:
                try:
                    _refresh_state(conn, folder, deadline, before=anchor["source_offset"])
                except _DeadlineReached:
                    # The appended mail is indexed all the same.
                    state_current = False
                    stats.state_unrefreshed.append(folder.name)
            if not is_maildir:
                after = folder.path.stat()
                changed_during_read = after.st_size != folder.size or after.st_mtime != folder.mtime
            for ids in existing.values():
                conn.executemany("DELETE FROM emails WHERE id=?", [(i,) for i in ids if i not in entries])
            applied = None
            if placement is not None:
                try:
                    applied, next_id = _apply_listing(conn, folder, placement, deadline, next_id)
                except _DeadlineReached:
                    # The mail is indexed all the same; the next refresh applies the listing.
                    examined = False
                    stats.state_unrefreshed.append(folder.name)
            if is_maildir and not changed_during_read:
                try:
                    changed_during_read = not maildir.finish_folder(conn, folder, deadline)
                except maildir.SnapshotChanged:
                    changed_during_read = True
                except TimeoutError:  # Not validated in time: not committed either.
                    parse_interrupted(folder, parse_started)
                    continue
            if changed_during_read:
                conn.rollback()
                stats.folders_deferred += 1
                stats.deferred.append(folder.name)
                if progress:
                    progress(f"deferred changing folder {folder.name}; retaining prior index")
                continue
            conn.execute("UPDATE index_meta SET value=? WHERE key='next_message_id'", (next_id,))
            new_anchor = (None,) * 4
            if last is not None and not is_maildir and last[1].source_length is not None:
                read = _anchor_read(folder.path, last[1].source_offset, last[1].source_length)
                if read:
                    new_anchor = (last[0], last[1].source_offset, last[1].source_length, read[0])
            elif anchor and last is None:
                kept = _tail_state(prior)
                new_anchor = (kept["anchor_id"], kept["anchor_offset"], kept["anchor_length"], kept["anchor_digest"])
                if placement is not None:
                    # The listing can have taken that very message out: the last one left anchors the next tail.
                    new_anchor = _anchor_state(conn, folder)
            # A tail pass leaves the file before its anchor unreconciled. A full
            # parse at search time is complete except for attachment text, so
            # it counts as reconciled unless it wrote rows without extracting.
            reconciled = is_maildir or deadline is None or not (anchor or unextracted)
            if reconciled:
                size, mtime = folder.size, folder.mtime
            elif anchor:
                size, mtime = prior["size"], prior["mtime"]
            else:
                # No baseline: the next full refresh parses it again and extracts.
                size, mtime = None, None
            tail = (folder.size, *new_anchor, size, mtime) if new_anchor[3] else (None,) * 7
            # Not named ``state``: that is this run's parameter, read for every folder.
            if state_current:
                state_baseline = (folder.size, folder.mtime)
            elif folder.keeps_state and prior is not None:
                state_baseline = (prior["state_size"], prior["state_mtime"])
            else:
                state_baseline = (None, None)
            indexed_at = int(time.time())
            conn.execute(
                "INSERT INTO folders(folder, path, size, mtime, count, indexed_at, schema_version, dir_mtime,"
                " tail_size, anchor_id, anchor_offset, anchor_length, anchor_digest, tail_base_size, tail_base_mtime,"
                " keeps_state, state_size, state_mtime)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(folder) DO UPDATE SET path=excluded.path, size=excluded.size, mtime=excluded.mtime,"
                " schema_version=excluded.schema_version,"
                + (" count=excluded.count, dir_mtime=excluded.dir_mtime," if reconciled else "")
                + " indexed_at=excluded.indexed_at, tail_size=excluded.tail_size, anchor_id=excluded.anchor_id,"
                " anchor_offset=excluded.anchor_offset, anchor_length=excluded.anchor_length,"
                " anchor_digest=excluded.anchor_digest, tail_base_size=excluded.tail_base_size,"
                " tail_base_mtime=excluded.tail_base_mtime, keeps_state=excluded.keeps_state,"
                " state_size=excluded.state_size, state_mtime=excluded.state_mtime",
                (folder.name, str(folder.path), size, mtime, count, indexed_at, FOLDER_SCHEMA_VERSION,
                 getattr(folder, "dir_mtime", None), *tail, int(folder.keeps_state), *state_baseline),
            )
            if examined:
                _record_listing(conn, folder, placement.summary if placement else folder.summary, indexed_at, applied)
            if applied is not None:
                stats.listings[folder.name] = applied
            if summary_waits:
                stats.too_large.append(folder.name)
            if reconciled:
                conn.execute("INSERT OR REPLACE INTO folder_audit(folder,size,mtime,found,skipped) VALUES (?,?,?,?,?)",
                             (folder.name, size, mtime, audit.found,
                              json.dumps({"counts": audit.skipped, "examples": audit.examples})))
                stats.audits[folder.name] = audit
            else:
                # Only part of the file was read, or its rows await a full
                # refresh: what the whole file holds is not known until then.
                conn.execute("DELETE FROM folder_audit WHERE folder=?", (folder.name,))
            conn.commit()
            stats.folders_indexed += 1
            stats.messages_added += count

        if deadline is not None:
            # Housekeeping only: the next unbounded refresh does it if the lock is held.
            conn.execute("PRAGMA busy_timeout=0")
        try:
            # Drop rows for folders that no longer exist on disk. Not at search
            # time: an unmounted store would lose its rows and, later, its IDs.
            # Rows can also outlive their folder record: an index upgraded from
            # an older schema may hold messages of folders it no longer lists.
            conn.execute("BEGIN IMMEDIATE")
            still_ours()
            live = {f.name for f in folders}
            stale = [] if deadline is not None else sorted(
                {*seen, *(row[0] for row in conn.execute("SELECT DISTINCT folder FROM emails"))} - live)
            # A full rebuild is the request to make the index match the profile as it is now.
            kept = set() if full else store_absent(source, stale, seen, bool(folders))
            for name in stale:
                if name in kept:
                    stats.messages_kept += conn.execute("SELECT count(*) FROM emails WHERE folder = ?", (name,)).fetchone()[0]
                    continue
                stats.messages_removed += conn.execute("DELETE FROM emails WHERE folder = ?", (name,)).rowcount
                conn.execute("DELETE FROM folders WHERE folder = ?", (name,))
                conn.execute("DELETE FROM folder_audit WHERE folder = ?", (name,))
                conn.execute("DELETE FROM folder_listing WHERE folder = ?", (name,))
            stats.folders_kept = len(kept)
            stats.folders_removed += len(stale) - len(kept)
            maildir_names = {folder.name for folder in folders if isinstance(folder, maildir.MaildirFolder)}
            for row in conn.execute("SELECT folder FROM maildir_folders").fetchall() if deadline is None else ():
                if row[0] not in maildir_names and row[0] not in kept:
                    conn.execute("DELETE FROM maildir_entries WHERE folder=?", (row[0],))
                    conn.execute("DELETE FROM maildir_folders WHERE folder=?", (row[0],))
            conn.executemany("UPDATE folders SET dir_mtime=? WHERE folder=?", stamps)
            # Whether a folder keeps state follows its account, not its contents.
            conn.executemany("UPDATE folders SET keeps_state=?1 WHERE folder=?2 AND keeps_state IS NOT ?1",
                             [(int(f.keeps_state), f.name) for f in folders])
            for folder in repairs:
                # Tail state lost to an older writer: rebuild it for the file as
                # indexed. An anchor that cannot be read now is retried next run.
                rebuilt = _anchor_state(conn, folder)
                if rebuilt[3]:
                    conn.execute("UPDATE folders SET tail_size=size, anchor_id=?, anchor_offset=?, anchor_length=?,"
                                 " anchor_digest=?, tail_base_size=size, tail_base_mtime=mtime"
                                 " WHERE folder=? AND size=? AND mtime=?",
                                 (*rebuilt, folder.name, folder.size, folder.mtime))
            conn.executemany("UPDATE folders SET count=(SELECT count(*) FROM emails WHERE emails.folder=folders.folder)"
                             " WHERE folder=?", [(f.name,) for f in selected])
            if not (stats.folders_deferred or stats.unrefreshed or scoped or only is not None):
                conn.execute("DELETE FROM index_meta WHERE key='build_incomplete'")
            conn.commit()
        except sqlite3.OperationalError as error:
            if deadline is None or not is_busy(error):
                raise
            stats.index_busy = True
            conn.rollback()
    finally:
        conn.close()

    stats.seconds = round(time.time() - started, 1)
    return stats


def store_absent(profile: Path, missing: Iterable[str], recorded: dict, profile_has_mail: bool) -> set[str]:
    """The folders among ``missing`` whose mail store is not there to say that they are gone.

    A folder's file can be missing because Thunderbird deleted the folder, or
    because its mail is not where this run looks: a mail directory of the
    profile is unmounted or moved away, or the profile is an empty one and the
    indexed profile is not on disk at all (while it is, ``other_profile``
    stops the run before this). Dropping the rows then would empty a good
    index, embeddings included.
    """
    missing = list(missing)
    if not missing:
        return set()

    def resolved(path: Path) -> Path:
        try:
            return path.resolve()
        except (OSError, RuntimeError):  # A symlink loop, or a path that cannot be read: compare it as written.
            return path

    stores, accounts = mail_directories(profile)
    homes = [resolved(directory) for directory in (*stores, *accounts)]
    # A mail directory that had indexed folders and is there with nothing at all in it
    # is a mount point without its volume: Thunderbird keeps files of its own in every
    # account directory, and an account directory in Mail and ImapMail.
    absent = [resolved(directory) for directory in (*stores, *accounts)
              if not is_directory(directory, with_content=True)]

    def within(path: Path, directories: list[Path]) -> bool:
        # A Maildir account directory can be the folder itself.
        return any(directory == path or directory in path.parents for directory in directories)

    kept = set()
    for name in missing:
        path = resolved(Path(recorded[name]["path"])) if name in recorded and recorded[name]["path"] else None
        if path is not None and within(path, absent) or not profile_has_mail and (path is None or not within(path, homes)):
            kept.add(name)
    return kept


def kept_report(stats) -> dict:
    """What a refresh left in the index because the mail it came from was not there to compare."""
    if not getattr(stats, "folders_kept", 0):
        return {}
    return {"folders_kept": stats.folders_kept, "messages_kept": stats.messages_kept, "notice": (
        f"{stats.folders_kept} indexed folder(s) with {stats.messages_kept} message(s) were not found in the "
        "Thunderbird profile in use, and neither was the mail directory they were indexed from, so they stay in "
        "the index. If that is not your profile, set TB_PROFILE to the right one, also for the MCP client; "
        "`tbmail status` shows the profile in use. To drop them instead, run `tbmail reindex --full` "
        "(the reindex tool with full=true).")}


def tail_state_missing(db_path: Path | None = None) -> bool:
    """Whether an indexed mbox folder has no tail state, as after an upgrade.

    Until a refresh without a deadline records it, a change to such a folder
    needs a full parse, which a search-time refresh skips for a large file.
    """
    path = Path(db_path or default_db_path()).expanduser()
    if not path.is_file():
        return False
    conn = connect(path, read_only=True)
    try:
        maildirs = ({row[0] for row in conn.execute("SELECT folder FROM maildir_folders")}
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='maildir_folders'").fetchone() else set())
        return any(_tail_state(row) is None for row in conn.execute("SELECT * FROM folders WHERE count > 0")
                   if row["folder"] not in maildirs)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def build_incomplete(db_path: Path | None = None) -> bool:
    """Whether an existing index is from a first build that has not finished."""
    path = Path(db_path or default_db_path()).expanduser()
    if not path.is_file():
        return False
    conn = connect(path, read_only=True)
    try:
        return conn.execute("SELECT 1 FROM index_meta WHERE key='build_incomplete'").fetchone() is not None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def cli() -> None:
    """`thunderbird-mcp-index` entry point: build the index from the terminal."""
    full = "--full" in sys.argv
    try:
        stats = reindex(full=full, progress=lambda s: print(s, file=sys.stderr))
    except (FileNotFoundError, ProfileChanged) as error:
        # No profile, one without mail, or another than the index was built from:
        # the message says what to do, a traceback would bury it.
        raise SystemExit(f"Error: {error}") from None
    print(
        f"done: {stats.messages_added} messages from {stats.folders_indexed} folders"
        f" ({stats.folders_skipped} unchanged) in {stats.seconds}s"
    )


if __name__ == "__main__":
    cli()
