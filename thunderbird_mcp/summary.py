"""Thunderbird's own list of a folder's messages, read from the folder summary.

``folder_listing`` is the whole interface: for a folder's mail file it returns
the messages Thunderbird lists in that folder, each with its flags, its
headers and, if its body is downloaded, where it lies in the mail file. The
indexer uses that for what the mail file of an IMAP account does not say:
which of its messages are deleted, which are read or starred, and which
messages exist without a body.

Today the list comes from the ``<folder>.msf`` file beside the mail file, a
Mork 1.4 text database. Thunderbird's planned global database
(``panorama.sqlite``) keeps the same fields per message, so a reader for it
can return the same ``Listing`` and nothing else has to change.

The reader below is written from the published Mork grammar and from files
Thunderbird 140 wrote. It reads only what a listing needs and refuses
anything it does not expect: a summary that cannot be read to its end, or
that does not agree with itself, gives no listing at all, and the caller
goes on as if there were no summary.
"""

from __future__ import annotations

import os
import re
import threading
from array import array
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from pathlib import Path

from .profile import open_regular

# A summary holds about 500 bytes per message and is read whole.
MAX_SUMMARY_BYTES = 256 * 1024 * 1024
# nsMsgMessageFlags: the message is read, is starred, had "Re:" cut off its
# stored subject, has its body in the folder's mail file.
READ, MARKED, HAS_RE, OFFLINE = 0x1, 0x4, 0x10, 0x80

_MAGIC = b'// <!-- <mdb:mork:z v="1.4"/> -->'
_MESSAGES = b"ns:msg:db:row:scope:msgs:all"
_MESSAGE_TABLE = b"ns:msg:db:table:kind:msgs"
_FOLDER_INFO = b"ns:msg:db:row:scope:dbfolderinfo:all"
# The cells of a message row that are kept, in this order.
_CELLS = (b"flags", b"storeToken", b"msgOffset", b"message-id", b"date", b"subject", b"sender", b"recipients",
          b"ccList", b"references")
_SLOT = {name: slot for slot, name in enumerate(_CELLS)}
_OTHER, _MESSAGE, _INFO = 0, 1, 2

# Text up to its closing parenthesis, which a backslash escapes. Written so that
# text which never closes is given up in one pass: a file can end anywhere.
_VALUE = rb"[^\\)]*(?:\\[\s\S][^\\)]*)*"
_SPACE = re.compile(rb"(?:\s+|//[^\n]*)*")
# Thunderbird breaks a long line between an entry's id and its "=".
_ALIAS = re.compile(rb"\s*\(\s*([0-9A-Fa-f]+)\s*=(" + _VALUE + rb")\)")
# (^column=text) or (^column^atom); a name in place of ^column, and an atom of
# another dictionary (^atom:c), occur only outside message rows.
_CELL = re.compile(rb"\s*(?:(-)\s*)?\(\s*(?:\^([0-9A-Fa-f]+)|([^\^=)\s]+))\s*"
                   rb"(?:=(" + _VALUE + rb")|\^([0-9A-Fa-f]+)(?::(\^?[^)\s]+))?\s*)\)")
# No white space here can be taken by either of two parts of a pattern: one that
# could would be tried both ways for every cell before a row is given up.
_CELLS_END = re.compile(rb"(?:\s*(?:-\s*)?\(" + _VALUE + rb"\))*\s*([\]}])")
_ID = re.compile(rb"\s*(?:(-)\s*)?([0-9A-Fa-f]+)(?::(\^?)([^\s()\[\]{}!]+))?")
_META = re.compile(rb"<\s*((?:\(" + _VALUE + rb"\)\s*)*)>")
# A row's end, with the place in its table that may follow it.
_ROW_END = re.compile(rb"\s*\](?:\s*!\s*[0-9A-Fa-f]+)?")
_POSITION = re.compile(rb"\s*!\s*[0-9A-Fa-f]+")
_GROUP = re.compile(rb"@\$\$\{([0-9A-Fa-f]+)\{@")
_GROUP_END = re.compile(rb"@\$\$\}(~~|[0-9A-Fa-f]+)\}@")
_ESCAPE = re.compile(rb"\\(\r\n|[\s\S])|\$([0-9A-Fa-f]{2})")
_ZEROS = re.compile(rb"\0+")
# Fewer bytes than the shortest transaction that can change a table: its two
# marks and a table's head, "@$${1{@" "{1:^80 {(s=9)}}" "@$$}1}@".
_HOLE_MAX = 28


@dataclass(frozen=True, slots=True)
class Listed:
    """One message as Thunderbird lists it in a folder.

    ``token`` is the offset of the message's "From " line in the folder's mbox
    when Thunderbird has its body there, else None: the message is then known
    by its headers only. Header values are as received, encoded words
    included; ``decoded`` reads them.
    """
    key: int  # Thunderbird's key for the message; in an IMAP folder its UID.
    flags: int
    token: int | None
    message_id: str  # Without angle brackets, as Thunderbird keeps it.
    date_ts: int
    subject: str
    sender: str
    recipients: str
    cc: str
    references: str

    @property
    def unread(self) -> int:
        return int(not self.flags & READ)

    @property
    def starred(self) -> int:
        return int(bool(self.flags & MARKED))


@dataclass(frozen=True)
class Listing:
    messages: tuple[Listed, ...]
    # Of the summary this was read from: what tells one state of it from the next.
    size: int
    mtime: float
    # False when the file ends in a transaction Thunderbird had not finished
    # writing: the list is then that of the last finished one, and the file's
    # time says nothing of how old that is.
    complete: bool = True
    # The folder's own flags (nsMsgFolderFlags), as its summary keeps them; None if it does not.
    folder_flags: int | None = None


class _Unreadable(ValueError):
    """The summary is not what this reader takes; there is no listing."""


def decoded(value: str) -> str:
    """A header value with its RFC 2047 encoded words read; as it is where they cannot be."""
    if "=?" not in value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except (HeaderParseError, LookupError, ValueError):
        return value


def subject(message: Listed) -> str:
    """The subject as it was sent: Thunderbird stores it without a leading "Re: " and flags that."""
    text = decoded(message.subject)
    return "Re: " + text if message.flags & HAS_RE else text


def _text(raw: bytes) -> bytes:
    if b"\\" not in raw and b"$" not in raw:
        return raw
    return _ESCAPE.sub(lambda match: bytes([int(match[2], 16)]) if match[2]
                       else b"" if match[1] in (b"\n", b"\r", b"\r\n") else match[1], raw)


class _Reader:
    """One pass over a Mork file, keeping the message table, its rows' wanted cells and the folder's own row.

    Values stay where they are in ``data`` until the end: a cell holds the
    start and end of its text packed into one integer, and so does each
    dictionary entry, in an array by its id: a folder of 50,000 messages has
    300,000 of them, numbered one after the other. Ids are not reused, and a
    file Thunderbird has rewritten keeps those it had: a small summary of a
    folder that has seen much mail holds a few values with large ids, which
    are kept apart (``far``) so that the array stays the size of the file.
    """

    def __init__(self, data: bytes):
        self.data = data
        self.columns: dict[int, bytes] = {}
        self.slots: dict[int, int] = {}
        self.atoms = array("Q")
        self.far: dict[int, int] = {}
        self.rows: dict[int, list] = {}
        self.info: dict[bytes, bytes] = {}
        self.kinds: dict[tuple[bytes | None, int], bytes] = {}
        self.listed: dict[tuple[bytes | None, int], set[int]] = {}
        self.unfinished = False
        self._content(len(_MAGIC), len(data), grouped=False)

    def _scope(self, caret: bytes, name: bytes) -> bytes:
        return self._column(name) if caret else name

    def _atom(self, ident: bytes) -> int:
        """Where the text of a dictionary entry lies; it is never at the file's first byte."""
        number = int(ident, 16)
        span = self.atoms[number] if number < len(self.atoms) else 0
        if not span:
            span = self.far.get(number, 0)
        if not span:
            raise _Unreadable("a value is used before it is given")
        return span

    def _column(self, ident: bytes) -> bytes:
        try:
            return self.columns[int(ident, 16)]
        except KeyError:
            raise _Unreadable("a column is used before it is named") from None

    def _content(self, pos: int, end: int, grouped: bool) -> None:
        data = self.data
        while True:
            pos = _SPACE.match(data, pos, end).end()
            if pos >= end:
                return
            mark = data[pos]
            if mark == 0x3C:  # <
                pos = self._dictionary(pos + 1)
            elif mark == 0x5B:  # [
                pos = self._row(pos + 1, None)[0]
            elif mark == 0x7B:  # {
                pos = self._table(pos + 1)
            elif mark == 0x40 and not grouped:  # @
                start = _GROUP.match(data, pos)
                if not start:
                    raise _Unreadable("unexpected @")
                finish = _GROUP_END.search(data, start.end())
                if not finish:
                    # A transaction Thunderbird is still writing: it has not happened yet.
                    self.unfinished = True
                    return
                # ~~ ends a transaction Thunderbird gave up: what its own reader makes of the
                # file after one is not plain, so such a summary is not read at all.
                if finish[1] == b"~~" or int(finish[1], 16) != int(start[1], 16):
                    raise _Unreadable("a transaction that was given up, or closed by another's mark")
                self._content(start.end(), finish.start(), grouped=True)
                pos = finish.end()
            elif mark == 0 and not grouped and (hole := _ZEROS.match(data, pos, end)).end() - pos <= _HOLE_MAX:
                # Zeros where Thunderbird had written something that did not reach
                # the disk, and went on writing after it: one summary had an empty
                # transaction's room zeroed. Too few to have held a change to the
                # list. Thunderbird's own reader refuses such a file when it next
                # opens it (morkParser::ReadContent).
                pos = hole.end()
            else:
                raise _Unreadable("unexpected byte")
            if pos > end:
                raise _Unreadable("an item runs past the end of its transaction")

    def _dictionary(self, pos: int) -> int:
        data, columns = self.data, False
        while True:
            # Aliases come by the thousand: take each run of them without looking between.
            if columns:
                while match := _ALIAS.match(data, pos):
                    ident, name = int(match[1], 16), _text(match[2])
                    self.columns[ident] = name
                    if name in _SLOT:
                        self.slots[ident] = _SLOT[name]
                    pos = match.end()
            else:
                atoms = self.atoms
                while match := _ALIAS.match(data, pos):
                    ident, span = int(match[1], 16), match.start(2) << 32 | match.end(2)
                    if ident >= len(atoms):
                        if ident > len(data) // 4:
                            self.far[ident] = span
                            pos = match.end()
                            continue
                        atoms.frombytes(bytes(8 * (ident - len(atoms) + 4096)))
                    atoms[ident] = span
                    pos = match.end()
            pos = _SPACE.match(data, pos).end()
            mark = data[pos:pos + 1]
            if mark == b">":
                return pos + 1
            if mark == b"(" and _ALIAS.match(data, pos):
                continue  # More of them after a comment.
            meta = _META.match(data, pos)
            if not meta:
                raise _Unreadable("unexpected byte in a dictionary")
            # <(a=c)> says the entries that follow name columns.
            columns = any(cell[3] == b"a" and cell[4] == b"c" for cell in _CELL.finditer(meta[1]))
            pos = meta.end()

    def _row(self, pos: int, table: tuple[bytes | None, int] | None) -> tuple[int, int | None, bool]:
        """Read a row from after its ``[``; return where it ends, and its key if it is a message's."""
        data = self.data
        head = _ID.match(data, pos)
        if not head:
            raise _Unreadable("a row without an id")
        scope = self._scope(head[3], head[4]) if head[4] else table[0] if table else None
        key, pos = int(head[2], 16), head.end()
        message = scope == _MESSAGES
        if message:
            row = self.rows.get(key)
            if row is None or head[1]:
                row = self.rows[key] = [None] * len(_CELLS)
            # Cell by cell, so that nothing between two of them goes unread.
            while cell := _CELL.match(data, pos):
                pos = cell.end()
                slot = self.slots.get(int(cell[2], 16)) if cell[2] else _SLOT.get(cell[3])
                if slot is None:
                    continue
                if cell[1]:
                    row[slot] = None
                elif cell[5] is None:
                    row[slot] = cell.start(4) << 32 | cell.end(4)
                elif cell[6] is None:
                    row[slot] = self._atom(cell[5])
                else:
                    raise _Unreadable("a message cell of another dictionary")
        elif scope == _FOLDER_INFO and key == 1:
            if head[1]:
                self.info.clear()
            while cell := _CELL.match(data, pos):
                pos = cell.end()
                name = self._column(cell[2]) if cell[2] else cell[3]
                if cell[1]:
                    self.info.pop(name, None)
                elif cell[5] is None:
                    self.info[name] = _text(cell[4])
                elif cell[6] is None:
                    span = self._atom(cell[5])
                    self.info[name] = _text(data[span >> 32:span & 0xFFFFFFFF])
        else:
            # Any other row, of a thread say, is only passed over.
            passed = _CELLS_END.match(data, pos)
            if passed:
                pos = passed.start(1)
        end = _ROW_END.match(data, pos)
        if not end:
            raise _Unreadable("a row does not end where its cells do")
        return end.end(), key if message else None, message

    def _table(self, pos: int) -> int:
        data = self.data
        head = _ID.match(data, pos)
        if not head or not head[4]:
            raise _Unreadable("a table without an id and scope")
        table = (self._scope(head[3], head[4]), int(head[2], 16))
        pos = _SPACE.match(data, head.end()).end()
        if data[pos:pos + 1] == b"{":
            # {(k^96:c)(s=9) 2:m}: the table's kind, then its own row, which says nothing here.
            end = data.find(b"}", pos)
            if end < 0:
                raise _Unreadable("a table's description does not end")
            for cell in _CELL.finditer(data, pos + 1, end):
                if cell[3] == b"k" and cell[5] and cell[6] in (b"c", b"^c"):
                    self.kinds[table] = self._column(cell[5])
            pos = end + 1
        members = None
        if table[0] == _MESSAGES and self.kinds.get(table) == _MESSAGE_TABLE:
            members = self.listed.setdefault(table, set())
            if head[1]:
                members.clear()
        remove = False
        while True:
            pos = _SPACE.match(data, pos).end()
            mark = data[pos:pos + 1]
            if mark == b"}":
                return pos + 1
            if mark == b"-":
                remove, pos = True, pos + 1
                continue
            if mark == b"[":
                pos, key, message = self._row(pos + 1, table)
            else:
                row = _ID.match(data, pos)
                if not row or row[1] or row.end() == pos:
                    raise _Unreadable("unexpected byte in a table")
                message = (self._scope(row[3], row[4]) if row[4] else table[0]) == _MESSAGES
                key = int(row[2], 16)
                position = _POSITION.match(data, row.end())
                pos = position.end() if position else row.end()
            if members is not None and message:
                if remove:
                    members.discard(key)
                else:
                    members.add(key)
            remove = False


def _read(data: bytes) -> tuple[tuple[Listed, ...], bool, int | None]:
    """The messages a summary lists, whether it ends with a finished transaction, and the folder's flags."""
    if not data.startswith(_MAGIC) or len(data) >= 1 << 32:
        raise _Unreadable("not a Mork 1.4 file")
    reader = _Reader(data)
    if len(reader.listed) != 1:
        raise _Unreadable("no message table, or more than one")
    members = next(iter(reader.listed.values()))
    # Thunderbird writes the folder's own row last and counts its messages in
    # it: a file cut short anywhere either lacks the row or disagrees with it.
    if int(reader.info.get(b"numMsgs", b"-1") or b"-1", 16) != len(members):
        raise _Unreadable("the folder's message count is not that of its message table")

    def text(row: list, name: bytes) -> str:
        span = row[_SLOT[name]]
        return "" if span is None else _text(data[span >> 32:span & 0xFFFFFFFF]).decode("utf-8", "replace")

    messages = []
    for key in sorted(members):
        row = reader.rows.get(key)
        if row is None:
            raise _Unreadable("a listed message has no row")
        flags = int(text(row, b"flags") or "0", 16)
        token = None
        if flags & OFFLINE:
            # A summary from before Thunderbird 115 gives the offset as msgOffset alone.
            stored, legacy = text(row, b"storeToken"), text(row, b"msgOffset")
            token = int(stored) if stored.isascii() and stored.isdigit() else int(legacy, 16) if legacy else None
            if token is None:
                raise _Unreadable("a downloaded message without a place in the mail file")
        messages.append(Listed(
            key=key, flags=flags, token=token, message_id=text(row, b"message-id"),
            date_ts=int(text(row, b"date") or "0", 16), subject=text(row, b"subject"),
            sender=text(row, b"sender"), recipients=text(row, b"recipients"), cc=text(row, b"ccList"),
            references=text(row, b"references")))
    flags = reader.info.get(b"flags", b"")
    folder_flags = int(flags, 16) if re.fullmatch(rb"[0-9A-Fa-f]{1,8}", flags) else None
    return tuple(messages), not reader.unfinished, folder_flags


# The last listings read, by summary path, each for the size and time its file
# had: a refresh that ran out of time, or found the mail file changing, asks
# for the same one again. Shared by the HTTP server's threads; kept small,
# since a listing of 50,000 messages takes some 30 MB.
_CACHED = 2
_cache: dict[str, tuple[tuple[int, int], Listing | None]] = {}
_cache_lock = threading.Lock()


def summary_path(mail_file: Path) -> Path:
    return mail_file.with_name(mail_file.name + ".msf")


def folder_listing(mail_file: Path) -> Listing | None:
    """The messages Thunderbird lists in the folder kept in ``mail_file``; None without a usable summary.

    None covers every doubt: no summary, one that is not a regular file or is
    too large, one that cannot be parsed to its end or whose message count is
    not that of its message table (as when Thunderbird is rewriting it), and
    one that changed while it was read. The answer is a state Thunderbird
    committed, which can be older than the mail file: Thunderbird writes its
    summary well after the mail, in bulk downloads minutes after.
    """
    path = summary_path(mail_file)
    try:
        with open_regular(path) as stream:
            before = os.fstat(stream.fileno())
            stamp = (before.st_size, before.st_mtime_ns)
            with _cache_lock:
                cached = _cache.get(str(path))
            if cached and cached[0] == stamp:
                return cached[1]
            data = stream.read(MAX_SUMMARY_BYTES + 1) if before.st_size <= MAX_SUMMARY_BYTES else b""
            after = os.fstat(stream.fileno())
    except OSError:
        return None
    listing = None
    if (after.st_size, after.st_mtime_ns) == stamp and len(data) == before.st_size:
        try:
            messages, complete, flags = _read(data)
            listing = Listing(messages, before.st_size, before.st_mtime, complete, flags)
        except (ValueError, LookupError, OverflowError, RecursionError, MemoryError):
            # Written by another program: malformed in a way nobody foresaw, it is as if it were not there.
            listing = None
    with _cache_lock:
        _cache.pop(str(path), None)
        _cache[str(path)] = (stamp, listing)
        while len(_cache) > _CACHED:
            del _cache[next(iter(_cache))]
    return listing
