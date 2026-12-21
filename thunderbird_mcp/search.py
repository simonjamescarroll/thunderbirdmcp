"""Hybrid mail search: FTS5 keywords + local multilingual embeddings, fused by rank.

Results come in two tiers. Exact: every quoted phrase, subject: term and other
query term matches. Related: enough of the terms match, or the message is close
in meaning; at most MEANING_RESULTS messages are related by meaning alone, and
only to a query that the searched mail shares a word with. Nothing is added to
fill the page.

Embeddings are keyed by Message-ID (or a content hash) rather than row id,
because reindexing a folder deletes and re-inserts its rows with new ids, and
the same message often lives in several folders.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np

from . import index as _index
from . import messages as _messages

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_DOWNLOAD = "about 250 MB"  # what its first use fetches; said wherever embeddings are suggested
# The repositories fastembed downloads the two models from, which name their cache directories.
MODEL_REPOSITORY = "qdrant/paraphrase-multilingual-MiniLM-L12-v2-onnx-Q"
RERANK_REPOSITORY = "jinaai/jina-reranker-v2-base-multilingual"
EMBED_CHARS = 600  # the model truncates at 128 tokens anyway
RRF_K = 60
RECENCY_HALF_LIFE_DAYS = 365

EMB_TABLE = "embeddings"


def _schema(table: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError("Invalid embedding table name")
    return f"CREATE TABLE IF NOT EXISTS {table} (key TEXT PRIMARY KEY, vec BLOB NOT NULL, doc_hash TEXT, model TEXT)"
_OPERATORS = "from|to|folder|after|before|has|attachment|subject|is"
# A run of spaces, or one token: an operator with its value, a quoted phrase,
# or a plain word. A quote runs to the next quote and is consumed with the
# token it opened, so the closing quote of a filter value can never pair with
# the quote that opens a later phrase.
_TOKEN = re.compile(rf'\s+|(?:({_OPERATORS}):)?(?:"([^"]*)("?)|(\S*))', re.I)
_STATES = {"unread": ("unread", True), "read": ("unread", False),
           "starred": ("starred", True), "unstarred": ("starred", False)}

MATCH_MODES = ("auto", "all", "any")
# What a message that lacks some query terms needs to be shown as related.
# Both were tuned on the calibration queries in scripts/h2h_corpus.py
# (dev_specs), never on the published benchmark queries.
KEYWORD_FLOOR = 0.5   # share of the query's IDF weight carried by the terms it has
SEMANTIC_FLOOR = 0.5  # cosine similarity between the query and the message
# A neighbour must also stand out from what the query scores against the mailbox
# in general: a long question, or one in the mailbox's main language, is fairly
# close to everything. Counted in standard deviations above the mean cosine.
SEMANTIC_STANDOUT = 3.2
STANDOUT_POPULATION = 100  # fewer scores than this say little about what is ordinary
# Results found by meaning alone are the query's nearest neighbours, with no
# keyword to support them. The best of N cosines stands further above the mean
# as N grows, even for nonsense, so on a large mailbox ever more of them pass
# both thresholds. Only the closest few are returned, whatever the mailbox size.
MEANING_RESULTS = 5

RERANK_MODEL = "jinaai/jina-reranker-v2-base-multilingual"
RERANK_TOP = 20
RERANK_CHARS = 400
RERANK_WEIGHT = 1.5

_BOILER = [
    re.compile(r"<URL: https?://\S+ >"),
    re.compile(r"^.*Request \d+ was acted upon\..*?Requestors?:[^\n]*", re.S | re.M),
    re.compile(r"^>.*$", re.M),                      # quoted replies
    re.compile(r"^On .{5,80} wrote:\s*$", re.M),
    re.compile(r"^El .{5,80} escribió:\s*$", re.M),
    re.compile(r"\n-- ?\n.*", re.S),                 # signature and below
    re.compile(r"-{20,}.*", re.S),                     # RT/helpdesk signature rulers
]


def clean_body(body: str) -> str:
    """Strip ticket boilerplate, quoted history and signatures; keep what the message says."""
    for rx in _BOILER:
        body = rx.sub(" ", body)
    return " ".join(body.split())

_model = None
_reranker = None
_model_lock = threading.Lock()
_logger = logging.getLogger(__name__)


def _threads() -> int:
    try:
        return max(1, min(8, int(os.environ.get("TB_EMBED_THREADS", "2"))))
    except ValueError:
        return 2


# Without fastembed's listing, weights smaller than this are not a model: the smallest it offers is far larger.
_LEAST_WEIGHTS_BYTES = 1024 * 1024


def _model_complete(cache: Path, repository: str, *, listed_only: bool = True) -> bool:
    """Whether ``cache`` holds every file of the model, as fastembed checks before it loads one offline.

    fastembed keeps a model in models--<owner>--<name>, its files under
    snapshots/<revision>, and lists them with their sizes in
    files_metadata.json once a download is complete: every listed file must be
    there at its listed size. Files without the listing are an unfinished
    download, except (``listed_only=False``) in a cache an older fastembed
    wrote before it kept one: there the tokenizer, the configuration and
    weights of a plausible size count, unless a blob is still marked as being
    downloaded.
    """
    directory = cache / ("models--" + repository.replace("/", "--"))
    try:
        listing = directory / "files_metadata.json"
        if listing.is_file():
            listed = json.loads(listing.read_text(encoding="utf-8"))
            return (isinstance(listed, dict) and any(name.endswith(".onnx") for name in listed)
                    and all((directory / name).stat().st_size == entry["size"] for name, entry in listed.items()))
        if listed_only or any((directory / "blobs").glob("*.incomplete")):
            return False
        return any(all((snapshot / name).is_file() for name in ("tokenizer.json", "config.json"))
                   and any(weights.stat().st_size >= _LEAST_WEIGHTS_BYTES for weights in snapshot.rglob("*.onnx"))
                   for snapshot in (directory / "snapshots").iterdir())
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _model_caches() -> tuple[Path | None, Path, Path]:
    """The cache FASTEMBED_CACHE_PATH names (or None), the per-user one, and fastembed's own under the temp directory."""
    override = os.environ.get("FASTEMBED_CACHE_PATH")
    root = os.environ.get("XDG_CACHE_HOME")
    if root and Path(root).expanduser().is_absolute():
        cache = Path(root).expanduser()
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        cache = (Path(local).expanduser() if local and Path(local).expanduser().is_absolute()
                 else Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        cache = Path.home() / "Library" / "Caches"
    else:
        cache = Path.home() / ".cache"
    return (Path(override).expanduser() if override else None, cache / "thunderbird-mcp" / "models",
            Path(tempfile.gettempdir()) / "fastembed_cache")


def model_cache_dir(repository: str = MODEL_REPOSITORY) -> Path:
    """Where a model (the embedding model by default) is downloaded to and loaded from.

    FASTEMBED_CACHE_PATH decides when set. Otherwise it is a per-user cache
    directory: fastembed's own default is under the system temp directory, which
    a reboot clears, and search by meaning then needs the download again. A
    model an earlier version left there is used where it is for as long as the
    per-user directory does not hold all of that model's files, so that nobody
    who could search offline has to download.
    """
    chosen, persistent, earlier = _model_caches()
    if chosen is not None:
        return chosen
    if not _model_complete(persistent, repository) and _model_complete(earlier, repository, listed_only=False):
        return earlier
    return persistent


def models_cached() -> bool:
    """Whether the embedding model is complete in the cache directory in use."""
    chosen, persistent, earlier = _model_caches()
    directory = model_cache_dir()
    # Only fastembed's own temp-directory cache can be older than its listing of files.
    return _model_complete(directory, MODEL_REPOSITORY, listed_only=directory != earlier or chosen is not None)


def _cross_encoder():
    global _reranker
    if _reranker is None:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        _reranker = TextCrossEncoder(RERANK_MODEL, threads=_threads(), cache_dir=str(model_cache_dir(RERANK_REPOSITORY)))
    return _reranker


def _embedder():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                from fastembed import TextEmbedding
                _model = TextEmbedding(MODEL, threads=_threads(), cache_dir=str(model_cache_dir()))
    return _model


def _key(message_id: str | None, sender: str, subject: str, date_ts: int) -> str:
    if message_id:
        return message_id
    return "h:" + hashlib.sha1(f"{sender}|{subject}|{date_ts}".encode()).hexdigest()


def _doc(subject: str, sender: str, body: str, attachment_text: str = "", attachment_names: str = "") -> str:
    text = clean_body(body or "")
    if attachment_text or attachment_names:
        text = text[:400] + "\nAttachments: " + clean_body(attachment_names + " " + attachment_text)[:200]
    return f"{subject or ''}\n{sender or ''}\n{text[:EMBED_CHARS]}"


def _embedding_schema(conn, table):
    conn.execute(_schema(table))
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for column in ("doc_hash", "model"):
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    conn.execute("INSERT OR IGNORE INTO index_meta(key,value) VALUES (?,0)", (f"{table}_revision",))
    for suffix, event in (("ai", "INSERT"), ("au", "UPDATE"), ("ad", "DELETE")):
        conn.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_revision_{suffix} AFTER {event} ON {table} BEGIN "
                     f"UPDATE index_meta SET value=value+1 WHERE key='{table}_revision'; END")
    conn.execute(f"DROP TRIGGER IF EXISTS {table}_invalidate")
    conn.execute(f"CREATE TRIGGER {table}_invalidate AFTER UPDATE OF subject,sender,body,attachment_text,attachment_names ON emails "
                 "WHEN old.subject IS NOT new.subject OR old.sender IS NOT new.sender OR old.body IS NOT new.body "
                 "OR old.attachment_text IS NOT new.attachment_text OR old.attachment_names IS NOT new.attachment_names BEGIN "
                 f"DELETE FROM {table} WHERE key IN (old.stable_key,old.message_id); END")
    conn.commit()


def embed_missing(progress=print, table: str | None = None, *, db_path: Path | None = None) -> int:
    """Embed every indexed message that has no stored vector yet."""
    table = table or EMB_TABLE
    conn = _index.connect(db_path)
    try:
        _embedding_schema(conn, table)
        have = {r[0]: (r[1], r[2]) for r in conn.execute(f"SELECT key,doc_hash,model FROM {table}")}
        todo: dict[str, tuple[str, str]] = {}
        # Entries made of headers alone wait: a copy with its body says more of the message.
        whole, entries = set(), {}
        for r in conn.execute("SELECT * FROM emails"):
            k = _messages.key_for_row(r)
            doc = _doc(r["subject"], r["sender"], r["body"], r["attachment_text"], r["attachment_names"])
            digest = hashlib.sha256(doc.encode()).hexdigest()
            if _index.headers_only(r):
                entries.setdefault(k, (doc, digest))
                continue
            whole.add(k)
            if have.get(k) != (digest, MODEL) and k not in todo:
                todo[k] = (doc, digest)
        todo.update((k, entry) for k, entry in entries.items() if k not in whole and have.get(k) != (entry[1], MODEL))
        if not todo:
            return 0
        keys = list(todo)
        done, t0 = 0, time.time()
        for i in range(0, len(keys), 512):
            batch = keys[i:i + 512]
            vecs = list(_embedder().embed([todo[k][0] for k in batch], batch_size=64))
            if len(vecs) != len(batch):
                raise RuntimeError("Embedding model returned an incomplete batch")
            conn.executemany(
                f"INSERT OR REPLACE INTO {table}(key,vec,doc_hash,model) VALUES (?,?,?,?)",
                [(k, np.asarray(v, dtype=np.float32).tobytes(), todo[k][1], MODEL) for k, v in zip(batch, vecs)])
            conn.executemany(f"DELETE FROM {table} WHERE key=?", [(k[4:],) for k in batch if k.startswith("mid:")])
            conn.commit()
            done += len(vecs)
            if progress:
                progress(f"embedded {done}/{len(todo)} ({done / max(time.time() - t0, .001):.0f}/s)")
        conn.execute(f"DELETE FROM {table} WHERE NOT EXISTS (SELECT 1 FROM emails WHERE stable_key={table}.key OR message_id={table}.key)")
        conn.commit()
        return done
    finally:
        conn.close()


class _VectorCache:
    """All embeddings in memory (~40k x 384 floats = 60 MB); reloaded when the table grows."""

    def __init__(self):
        self.lock = threading.Lock()
        self.token = None
        self.keys: list[str] = []
        self.matrix = np.zeros((0, 384), dtype=np.float32)
        self.live_for = None
        self.live_keys = np.zeros(0, dtype=bool)

    def get(self, conn: sqlite3.Connection):
        with self.lock:
            return self._get(conn)

    def _get(self, conn: sqlite3.Connection):
        try:
            _schema(EMB_TABLE)
            token = _database_token(conn, EMB_TABLE)
            rows = None
            if token != self.token:
                rows = conn.execute(f"SELECT key,vec FROM {EMB_TABLE}").fetchall()
        except sqlite3.OperationalError:
            return [], np.zeros((0, 0), dtype=np.float32)
        if rows is not None:
            valid = [(r[0], np.frombuffer(r[1], dtype=np.float32)) for r in rows if len(r[1]) and len(r[1]) % 4 == 0]
            dimensions = max((len(v) for _, v in valid), default=0)
            valid = [(k, v) for k, v in valid if len(v) == dimensions and np.isfinite(v).all() and np.linalg.norm(v) > 0]
            self.keys = [k for k, _ in valid]
            m = np.stack([v for _, v in valid]) if valid else np.zeros((0, 0), dtype=np.float32)
            self.matrix = m / np.linalg.norm(m, axis=1, keepdims=True) if valid else m
            self.token = token
        return self.keys, self.matrix

    def live(self, conn: sqlite3.Connection, keys: list[str], scope: str = "", scope_params=()) -> np.ndarray:
        """Which of ``keys`` belong to a message that is indexed (and inside ``scope``).

        A vector stays behind when its message is deleted, until embeddings are
        next built. Listing the indexed messages takes about 70 ms per 100,000,
        so the answer is kept until the index or the vectors change.
        """
        token = _database_token(conn), tuple(scope_params)
        with self.lock:
            if self.live_for is None or self.live_for[0] != token or self.live_for[1] is not keys:
                indexed = set()
                for row in conn.execute(f"SELECT e.stable_key,e.message_id FROM emails e WHERE 1=1{scope}", scope_params):
                    indexed.update(row)
                self.live_keys = np.fromiter((key in indexed for key in keys), dtype=bool, count=len(keys))
                self.live_for = token, keys
            return self.live_keys


def _database_token(conn, table="emails"):
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    # File identity + WAL modification time catch same-count edits from other
    # processes, and do not confuse two databases that happen to have equal size.
    stamps = []
    for name in (path, path + "-wal"):
        try:
            stat = os.stat(name)
            stamps.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except OSError:
            stamps.append(None)
    revision = conn.execute("SELECT value FROM index_meta WHERE key=?", ("revision" if table == "emails" else f"{table}_revision",)).fetchone()
    return path, table, tuple(stamps), revision[0] if revision else None, conn.total_changes


_cache = _VectorCache()


def parse_query(raw: str) -> tuple[str, list[str], dict]:
    """The plain text, quoted phrases and filters of a query, read left to right.

    Local search, its freshness check and live search all read a query through
    this one function, so they agree on what it asks for. An operator inside a
    quoted phrase is part of the phrase.
    """
    kept, phrases, filters = [], [], {}
    for m in _TOKEN.finditer(raw):
        name, quoted, closed, bare = m.groups()
        name = name and name.lower()
        # "is:" with nothing after it is prose ("what the status is: ...").
        if quoted is None and (name is None or name == "is" and not bare):
            kept.append(m.group())
            continue
        kept.append(" ")
        if quoted is not None and not closed:
            raise ValueError(f"Unclosed quote in {name}: filter" if name else "Unclosed quote in the search text")
        if name is None:
            phrases.append(quoted)
            continue
        value = bare if quoted is None else quoted
        if not bare and quoted is None:
            raise ValueError("A mail filter is missing a value or closing quote")
        if not value or '"' in value:
            raise ValueError(f"Invalid {name}: filter")
        if name == "is":
            # Unlike the other filters, states combine: is:unread is:starred.
            filters.setdefault("is", []).append(value.lower())
        elif name == "subject":  # repeatable; the quotes are kept, they make it a phrase
            filters.setdefault(name, []).append(value if quoted is None else f'"{value}"')
        elif name in filters:
            raise ValueError(f"Duplicate {name}: filter")
        else:
            filters[name] = value
    return "".join(kept).strip(), phrases, filters


def _state_filters(filters: dict, unread: bool | None, starred: bool | None) -> dict[str, bool]:
    """The read/starred filters asked for by is: operators and parameters together."""
    wanted = {}
    for name, value in (("unread", unread), ("starred", starred)):
        if value is not None:
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true, false, or omitted")
            wanted[name] = value
    for word in filters.get("is", ()):
        if word not in _STATES:
            raise ValueError("Supported is: filters are is:unread, is:read, is:starred and is:unstarred")
        name, value = _STATES[word]
        if wanted.setdefault(name, value) is not value:
            raise ValueError(f"is:{word} conflicts with {name}={wanted[name]}")
    return wanted


def _account_for(store: str) -> str:
    """The account id a store directory belongs to, or its name if none is known."""
    try:
        from .outgoing import infer_account
        return infer_account(store + "/") or store
    except Exception:  # No readable profile: the directory name still says which.
        return store


def _state_scope(conn, state: dict[str, bool], filt: str, params: list) -> tuple[str, dict]:
    """The WHERE clause for read/starred filters, and what it has to leave out.

    State is trusted only in folders the indexer marked as keeping it in their
    files, and in IMAP folders for which it could use Thunderbird's own list
    of their messages; there only for messages whose state either one gave.
    ``filt`` is the folder and account part of the search alone: the counts
    are of all messages in the searched folders, which the index on (folder,
    unread, starred) gives without reading a row.
    """
    if "keeps_state" not in {row[1] for row in conn.execute("PRAGMA table_info(folders)")}:
        return " AND 0", {"unavailable": True, "note": (
            "This index was built before read/starred state was recorded; run reindex once to add it.")}
    info = {"searched_messages": 0, "unknown_messages": 0, "excluded_messages": 0}
    # Folders whose state comes from Thunderbird's listing; none in an index from before there were any.
    listed = ("SELECT folder FROM folder_listing WHERE listed IS NOT NULL" if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='folder_listing'").fetchone() else "SELECT NULL WHERE 0")
    excluded, searched = {}, set()
    unvisited = unlisted = unsettled = 0
    for row in conn.execute(
            "SELECT g.folder, s.keeps_state AS kept, s.folder IS NULL AS unlisted, g.messages, g.unknown, "
            f"g.folder IN ({listed}) AS listed FROM "
            "(SELECT e.folder AS folder, COUNT(*) AS messages, SUM(e.unread IS NULL OR e.starred IS NULL) AS unknown "
            f"FROM emails e WHERE 1=1{filt} GROUP BY e.folder) g LEFT JOIN folders s ON s.folder=g.folder", params):
        store = row["folder"].split("/", 1)[0]
        if row["kept"] == 0 and not row["listed"]:
            info["excluded_messages"] += row["messages"]
            excluded[store] = excluded.get(store, 0) + 1
        else:
            # A folder not yet marked either way is unknown until a refresh visits it.
            unknown_here = row["unknown"] if row["kept"] or row["listed"] else row["messages"]
            info["unknown_messages"] += unknown_here
            info["searched_messages"] += row["messages"] - unknown_here
            searched.add(store)
            if row["listed"]:
                unsettled += unknown_here
            elif row["unlisted"]:
                unlisted += unknown_here
            elif row["kept"] is None:
                unvisited += unknown_here
    if excluded:
        accounts = {store: _account_for(store) for store in excluded}
        info["excluded_accounts"] = sorted(accounts.values())
        # An account some of whose folders were searched is not "not searched".
        named = sorted(accounts[store] if store not in searched else f"{count} folder(s) of {accounts[store]}"
                       for store, count in excluded.items())
        # Short: the server repeats it as the response's top-level notice.
        flags = " ".join("--" + (name if value else {"unread": "read", "starred": "unstarred"}[name])
                         for name, value in state.items())
        info["notice"] = (
            f"Not searched: {', '.join(named)}. Thunderbird keeps the read/starred state of "
            "IMAP accounts on the server, not in local mail files, and its own list of these folders could not be "
            f"used; use search_live_email({', '.join(f'{name}={value}' for name, value in state.items())}), "
            f"`tbmail search --live {flags}`, for them.")
    if info["unknown_messages"]:
        # Only some of these can get their state: say which, not "reindex fixes it".
        info["note"] = " ".join([
            f"{info['unknown_messages']} message(s) whose state could not be read from the mail files were left out.",
            *([f"Reindex reads it for {unvisited} in folders it has not visited yet."] if unvisited else []),
            *([f"{unlisted} are in folders the index has no record of, removed from disk or not refreshed "
               "since an upgrade; a reindex without a folder removes or reads them."] if unlisted else []),
            *([f"{unsettled} are in IMAP folders and not in Thunderbird's own list of them, which it writes some "
               "time after the mail."] if unsettled else [])])
    if (excluded or info["unknown_messages"]) and not info["searched_messages"]:
        info["unavailable"] = True
    # Both columns come from one source, so known state means both are set:
    # naming both lets the index above lead straight to the matches.
    clause = "".join(f" AND e.{name} {'= %d' % state[name] if name in state else 'IN (0,1)'}"
                     for name in ("unread", "starred"))
    return clause + f" AND e.folder IN (SELECT folder FROM folders WHERE keeps_state=1 UNION {listed})", info


def _epoch(value: str) -> int:
    try:
        dt = _dt.datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid date {value!r}; use YYYY-MM-DD or an ISO timestamp") from exc


# Function words in the languages this mailbox uses (en/es/ca). As OR-ed prefix
# terms they match nearly every message and drown out the words that matter.
_STOP = set("""
a an and are as at be by can for from has have how i in is it me my of on or our please re
that the this to was we what when where which who with you your about after any been did do
does get got not some there they will would
de del el la los las un una y o en que por para con se su al lo como mas pero sus le ya
es son esta este hay sobre sin
els les i amb per dels una uns es pel
""".split())

_vocab_cache: dict = {"token": None, "common": {}, "rare": {}, "doc": {}}
_vocab_lock = threading.Lock()  # the HTTP server searches from several threads


def _vocabulary_token(conn):
    """What the vocabulary cache is valid for: this index file at this revision.

    Unlike _database_token it leaves out the file times, which also change when
    a search re-reads read and starred state or a refresh only updates its
    folder records; reading the vocabulary again takes about half a second per
    100,000 messages. The revision advances whenever message text is written.
    """
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    revision = conn.execute("SELECT value FROM index_meta WHERE key='revision'").fetchone()
    try:
        return path, os.stat(path).st_ino, revision[0]
    except (OSError, TypeError):  # no file, or an index from before revisions were counted
        return _database_token(conn)


def _vocab(conn) -> tuple[dict[int, list[str]], dict[int, list[str]], dict[str, int]]:
    """Indexed terms a typed word may be corrected to, by length: those in three
    or more messages and the rarer ones; and every term's message count."""
    token = _vocabulary_token(conn)
    with _vocab_lock:
        if token != _vocab_cache["token"]:
            doc = dict(conn.execute(
                "SELECT term, doc FROM emails_vocab WHERE length(term) BETWEEN 4 AND 24"
                " AND term NOT GLOB '*[0-9]*'").fetchall())
            common, rare = {}, {}
            for term, count in doc.items():
                (common if count >= 3 else rare).setdefault(len(term), []).append(term)
            _vocab_cache.update(token=token, doc=doc, common=common, rare=rare)
        return _vocab_cache["common"], _vocab_cache["rare"], _vocab_cache["doc"]


def _plain(word: str) -> str:
    """The word as the index stores it: without diacritics."""
    return "".join(c for c in unicodedata.normalize("NFKD", word) if not unicodedata.combining(c))


def _correct(word: str, conn) -> str | None:
    """Closest indexed term for a word that looks misspelt, else None."""
    word = _plain(word)  # a word that differs from an indexed term only by accents is not misspelt
    if len(word) < 5 or any(c.isdigit() for c in word):
        return None
    common, rare, doc = _vocab(conn)
    if word in doc or conn.execute("SELECT 1 FROM emails_vocab WHERE term = ?", (word,)).fetchone():
        return None
    from rapidfuzz import process
    from rapidfuzz.distance import DamerauLevenshtein

    def closest(by_length, edits):
        # A term whose length differs by more than the allowed edits cannot match.
        return [hit for length in range(len(word) - edits, len(word) + edits + 1)
                for hit in process.extract(word, by_length.get(length, ()), scorer=DamerauLevenshtein.distance,
                                           score_cutoff=edits, limit=5)]
    hits = closest(common, 1 if len(word) < 8 else 2)
    # A term in one or two messages may be a misspelling itself, so such terms are
    # offered only one edit away, and only to a word that otherwise finds nothing,
    # not even as a prefix.
    if not hits and not conn.execute("SELECT 1 FROM emails_fts WHERE emails_fts MATCH ? LIMIT 1", (f'"{word}"*',)).fetchone():
        hits = closest(rare, 1)
    return max(hits, key=lambda h: (-h[1], doc[h[0]]))[0] if hits else None


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower(), re.UNICODE)


def _term(word: str, conn, corrections: bool) -> tuple[str, str | None]:
    """FTS5 alternatives for one typed word, and the spelling correction among them."""
    # Prefix-match only longer words, so "vm" does not expand to every word
    # starting with "vm".
    alternatives = [f'"{word}"*' if len(word) >= 4 else f'"{word}"']
    fix = _correct(word, conn) if corrections else None
    if fix:
        alternatives.append(f'"{fix}"')
    return "(" + " OR ".join(alternatives) + ")", fix


# How many of the folders a folder filter matched are named in the diagnostics.
FOLDERS_LISTED = 20


class SearchResults(list):
    """List-compatible results with optional health details for MCP callers."""
    def __init__(self, values=(), *, diagnostics=None):
        super().__init__(values)
        self.diagnostics = diagnostics or {}


def search(raw: str, limit: int = 40, use: tuple = ("fts", "vec", "rerank"), *,
           db_path: Path | None = None, folder: str | None = None, sender: str | None = None,
           recipient: str | None = None, since: str | None = None, until: str | None = None,
           has_attachment: bool | None = None, attachment: str | None = None,
           account_prefix: str | None = None, unread: bool | None = None, starred: bool | None = None, match: str = "auto",
           deduplicate_threads: bool | None = None, _candidate_limit: int = 200,
           _return_all: bool = False) -> list[dict]:
    """Search the local index.

    deduplicate_threads=True returns one result per conversation, False one per
    message. None (the default) groups a ranked search and not a plain listing
    (filters only, no search words): someone listing a folder expects every
    message in it. A result that stands for more matching messages says how
    many in ``more_in_conversation``; diagnostics["grouping"] has their sum.
    diagnostics["folders_searched"] lists what a folder filter matched.

    match="auto" returns the exact tier, or the related tier when no message is
    exact; "all" returns only the exact tier; "any" returns both, exact first.
    Filters, quoted phrases and subject: terms hold in every mode.
    When search by meaning was asked for ("vec" in ``use``) and cannot take part
    (no embeddings stored, or the model cannot be loaded) and both tiers are
    empty, "auto" and "any" return up to MEANING_RESULTS messages that share at
    least one query word, as match_type "any_term" (tier "last_resort").
    diagnostics["tier"] names the tiers among the results returned, and
    diagnostics["related_withheld"] is how many more results match="any" would
    return for the same limit; "all" does not look for related messages and
    does not report it.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if not isinstance(raw, str) or len(raw) > 10_000:
        raise ValueError("query must be a string of at most 10000 characters")
    if not isinstance(_candidate_limit, int) or not 1 <= _candidate_limit <= 5000:
        raise ValueError("Candidate limit must be between 1 and 5000")
    if match not in MATCH_MODES:
        raise ValueError("match must be auto, all or any")
    text, quoted, f = parse_query(raw)
    # Requirements that hold in every tier, as FTS5 expressions.
    required, subject_words = [], []
    for phrase in map(_words, quoted):
        if not phrase:
            raise ValueError("A quoted phrase needs at least one word")
        required.append('"' + " ".join(phrase) + '"')
    for value in f.get("subject", ()):
        words = _words(value)
        if not words:
            raise ValueError("Invalid subject: filter")
        if value.startswith('"') or len(words) > 1:
            required.append('subject : "' + " ".join(words) + '"')
        else:  # one bare word matches like any other term: prefix and spelling
            subject_words.append(words[0])
    for name, value in (("folder", folder), ("from", sender), ("to", recipient), ("after", since), ("attachment", attachment)):
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} filter must not be empty")
            f[name] = value
    if until is not None:
        hi = _epoch(until)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", until):
            hi += 86400
        f["before"] = _dt.datetime.fromtimestamp(hi, _dt.timezone.utc).isoformat()
    where, params = [], []
    folder_where, folder_params = [], []  # The part of the filters that picks folders.
    for name, column in (("from", "sender"), ("to", "recipients"), ("folder", "folder"), ("attachment", "attachment_names")):
        if name in f:
            where.append(f"e.{column} LIKE ? ESCAPE '\\'")
            value = f[name].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{value}%")
            if column == "folder":
                folder_where, folder_params = where[-1:], params[-1:]
    if "has" in f:
        if f["has"].lower() != "attachment":
            raise ValueError("Supported has: filter is has:attachment")
        if has_attachment is False:
            raise ValueError("has:attachment conflicts with has_attachment=False")
        has_attachment = True
    if has_attachment is not None:
        if not isinstance(has_attachment, bool):
            raise ValueError("has_attachment must be true or false")
        where.append("e.attachment_count > 0" if has_attachment else "COALESCE(e.attachment_count,0) = 0")
    state = _state_filters(f, unread, starred)
    scope, scope_params = "", []
    if account_prefix is not None:
        if not isinstance(account_prefix, str) or not account_prefix.strip("/"):
            raise ValueError("account_prefix must not be empty")
        prefix = account_prefix.rstrip("/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("e.folder LIKE ? ESCAPE '\\'")
        params.append(prefix + "/%")
        folder_where, folder_params = folder_where + where[-1:], folder_params + params[-1:]
        # Term statistics stay inside the account, so they reveal nothing about other mail.
        scope, scope_params = " AND e.folder LIKE ? ESCAPE '\\'", [prefix + "/%"]
    lo = _epoch(f["after"]) if "after" in f else None
    hi = _epoch(f["before"]) if "before" in f else None
    if lo is not None and hi is not None and lo >= hi:
        raise ValueError("The lower date bound must be earlier than the upper date bound")
    if lo is not None:
        where.append("e.date_ts >= ?")
        params.append(lo)
    if hi is not None:
        where.append("e.date_ts < ?")
        params.append(hi)
    filt = (" AND " + " AND ".join(where)) if where else ""

    terms = _words(text)
    # What the query says, for the embedding and the reranker: the words outside
    # filters, phrases included.
    meaning = " ".join([text, *quoted]).strip()
    diagnostics = {"semantic": "disabled" if "vec" not in use else "not_indexed", "warnings": [],
                   "filters": f, "supported_filters": ["from", "to", "folder", "after", "before", "has:attachment", "attachment",
                                         "subject", *(f"is:{word}" for word in _STATES)],
                   "phrases": quoted,
                   "ignored_keyword_terms": sorted({w for w in terms if w in _STOP or len(w) < 2}),
                   "literal_operator_terms": sorted(set(re.findall(r"(?<!\S)([A-Za-z_]+):", text))),
                   "keyword_matched": 0, "candidate_limit": _candidate_limit, "match": match}
    conn = _index.connect(db_path, read_only=True)
    try:
        # One read transaction, so every statement below sees the same index: a
        # refresh that commits meanwhile gives rows new ids, and the ids collected
        # for a term must still be those of the candidates fetched after it. The
        # index is in WAL mode, where this does not hold up the writer.
        conn.execute("BEGIN")
        if state:
            clause, diagnostics["state"] = _state_scope(
                conn, state, "".join(" AND " + term for term in folder_where), folder_params)
            filt += clause
        ranks: dict[str, float] = {}
        rows: dict[str, sqlite3.Row] = {}

        def stale_copy(row) -> bool:
            return bool(re.search(r"-\d+$", row["folder"]))

        def fuller(row, than) -> bool:
            """Whether ``row`` has the body of a message that ``than`` is only the headers of."""
            return _index.headers_only(than) and not _index.headers_only(row)

        def add(ranked_rows, *, described=True) -> int:
            seen_in_list = set()
            for rank, r in enumerate(ranked_rows):
                k = _messages.key_for_row(r)
                if k in seen_in_list:
                    # A further copy counts once, but stands for the message if
                    # the one listed is an entry made of its headers alone.
                    if fuller(r, rows[k]):
                        rows[k] = r
                    continue
                seen_in_list.add(k)
                ranks[k] = ranks.get(k, 0.0) + 1.0 / (RRF_K + rank)
                # Prefer the copy in a real folder over Thunderbird's stale '-1'
                # dirs. Rows that are not ``described`` (no snippet, no hit
                # columns) never replace one already listed, unless that one
                # has no body.
                if k not in rows or fuller(r, rows[k]) or described and stale_copy(rows[k]) and not stale_copy(r):
                    rows[k] = r
            return len(seen_in_list)

        cols = "e.*"
        fixes: dict[str, str] = {}   # typed word -> the indexed spelling also searched
        groups: dict[str, str] = {}  # typed word -> its FTS5 alternatives
        for word in subject_words:
            expr, fixes[word] = _term(word, conn, account_prefix is None)
            required.append(f"subject : {expr}")
        for word in dict.fromkeys(terms):
            if word not in _STOP and len(word) >= 2:
                groups[word], fixes[word] = _term(word, conn, account_prefix is None)
        fixes = {word: fix for word, fix in fixes.items() if fix}
        diagnostics["spelling_corrections"] = fixes
        listing = not (required or groups or meaning)  # filters only
        diagnostics["listing"] = listing
        if deduplicate_threads is None:
            deduplicate_threads = not listing
        if folder_where:
            # The folder filter is a substring: "INBOX" also finds another
            # account's Inbox and every subfolder. Say what it matched. The
            # folder records are aliased ``e`` so the filter's own terms apply.
            matched = conn.execute("SELECT e.folder, e.count FROM folders e WHERE " + " AND ".join(folder_where)
                                   + " ORDER BY e.folder", folder_params).fetchall()
            diagnostics["folders_searched"] = {
                "count": len(matched),
                "folders": [{"folder": row[0], "messages": row[1]} for row in matched[:FOLDERS_LISTED]]}
        holders: dict[str, set] = {}   # typed word -> row ids that have it
        share: dict[int, float] = {}   # row id -> IDF weight of the query terms it has
        enough = 0.0                   # the weight a message needs to count as related
        similarity: dict[str, float] = {}  # embedding key -> cosine to the query
        close = SEMANTIC_FLOOR             # the cosine a message needs to count as related
        matched_all = matched_enough = enough_listed = matched_any = 0
        vectors_cut = False
        strict = []
        members = (f"SELECT e.id FROM emails_fts JOIN emails e ON e.id=emails_fts.rowid WHERE emails_fts MATCH ?{scope}"
                   if scope else "SELECT rowid FROM emails_fts WHERE emails_fts MATCH ?")
        for word, expr in groups.items():
            holders[word] = {r[0] for r in conn.execute(members, [expr, *scope_params])}
        if required or groups:
            source = f"FROM emails_fts JOIN emails e ON e.id=emails_fts.rowid WHERE emails_fts MATCH ?{filt}"
            listed = (f"SELECT {cols}, snippet(emails_fts, -1, '\x02', '\x03', ' … ', 18) AS snip, "
                      "(instr(highlight(emails_fts,4,'\x02','\x03'),'\x02')>0 OR "
                      "instr(highlight(emails_fts,5,'\x02','\x03'),'\x02')>0) AS attachment_hit, "
                      "(instr(highlight(emails_fts,0,'\x02','\x03'),'\x02')>0 OR "
                      "instr(highlight(emails_fts,1,'\x02','\x03'),'\x02')>0 OR "
                      "instr(highlight(emails_fts,2,'\x02','\x03'),'\x02')>0 OR "
                      "instr(highlight(emails_fts,3,'\x02','\x03'),'\x02')>0) AS message_hit " + source)
            best_first = " ORDER BY bm25(emails_fts, 10, 5, 1, 1, 1, 2)"

            def expression(op):
                return " AND ".join([*required, "(" + f" {op} ".join(groups.values()) + ")"] if groups else required)

            # The messages with every term: precise, and lets a rare word like a
            # project code win. Listed twice, so that keywords keep their weight
            # against the semantic list.
            every = [expression("AND"), *params]
            matched_all = matched_enough = conn.execute(f"SELECT COUNT(DISTINCT e.stable_key) {source}", every).fetchone()[0]
            strict = conn.execute(f"{listed}{best_first} LIMIT {_candidate_limit}", every).fetchall() if "fts" in use else []
            enough_listed = add(strict)
            add(strict)
        # Related messages are looked for only where they can be returned, or
        # counted as withheld: not by "all", and not by "auto" once exact
        # matches fill the answer. On a large mailbox, ranking every message
        # that has any of the words costs more than the rest of the search.
        relatable = match != "all" and (match == "any" or not matched_all or _return_all
                                        or _places(strict, deduplicate_threads) < limit)
        if relatable and groups:
            population = conn.execute(f"SELECT COUNT(*) FROM emails e WHERE 1=1{scope}", scope_params).fetchone()[0]
            for word, ids in holders.items():
                # A word found nowhere gets the highest weight: a message that
                # lacks it is missing most of what was asked for.
                weight = math.log(1 + (population - len(ids) + 0.5) / (len(ids) + 0.5))
                enough += KEYWORD_FLOOR * weight
                for row_id in ids:
                    share[row_id] = share.get(row_id, 0.0) + weight
            # A message with exactly that share must pass, and the same weights
            # added in another order differ in their last bits.
            enough -= 1e-9
        if relatable and len(groups) > 1:
            # The messages with any term: bm25 rewards matching more of them,
            # which also ranks the semantic neighbours that share a word with
            # the query. Messages with enough of the terms to be related are
            # listed even beyond the cut, so weaker matches cannot crowd them out.
            ordered = conn.execute(f"SELECT e.id, e.stable_key {source}{best_first}", [expression("OR"), *params]).fetchall()
            matched_any = len({r[1] for r in ordered})
            passing = [r for r in ordered if share.get(r[0], 0.0) >= enough]
            matched_enough = len({r[1] for r in passing})
            enough_listed = 0
            if "fts" in use and ordered:
                kept = passing[:_candidate_limit]
                enough_listed = len({r[1] for r in kept})
                ids = {r[0] for r in (*ordered[:_candidate_limit], *kept)}
                # Those with every term have their own list above, and their rank
                # must not depend on whether this one was needed.
                every_term = set.intersection(*holders.values())
                add(r for r in conn.execute(f"{listed} AND e.id IN ({','.join('?' * len(ids))}){best_first}",
                                            [expression("OR"), *params, *ids]) if r["id"] not in every_term)

        if meaning:
            try:
                keys, matrix = _cache.get(conn) if "vec" in use else ([], None)
                if keys:
                    q = np.asarray(next(iter(_embedder().embed([meaning]))), dtype=np.float32)
                    if not np.isfinite(q).all() or np.linalg.norm(q) == 0:
                        raise ValueError("Invalid query embedding")
                    scores = matrix @ (q / np.linalg.norm(q))
                    similarity = dict(zip(keys, scores.tolist()))
                    # Only messages that exist say what is ordinary and can be
                    # candidates and, like the term statistics, only this account's.
                    live = _cache.live(conn, keys, scope, scope_params)
                    ordinary = scores[live]
                    if len(ordinary) >= STANDOUT_POPULATION:
                        close = max(close, float(ordinary.mean() + SEMANTIC_STANDOUT * ordinary.std()))
                    nearest = np.argsort(-scores)
                    ranked = [keys[i] for i in nearest[live[nearest]]]
                    eligible = None  # embedding key -> a row that meets the filters and requirements
                    if filt or required:
                        eligible = {}
                        table, values = (("emails_fts JOIN emails e ON e.id=emails_fts.rowid WHERE emails_fts MATCH ?",
                                          [" AND ".join(required)]) if required else ("emails e WHERE 1=1", []))
                        for r in conn.execute(f"SELECT e.id,e.stable_key,e.message_id FROM {table}{filt}", [*values, *params]):
                            eligible.setdefault(r["stable_key"], r["id"])
                            eligible.setdefault(r["message_id"], r["id"])
                        ranked = [key for key in ranked if key in eligible]
                    top = ranked[:max(400, _candidate_limit)]
                    vectors_cut = len(ranked) > len(top) and similarity[top[-1]] >= close
                    if top:
                        ph = ",".join("?" for _ in top)
                        by_key = {}
                        # A message can have several copies, and not all of them
                        # need to meet the requirements: fetch the rows found eligible.
                        chosen = (f"e.stable_key IN ({ph}) OR e.message_id IN ({ph})", [*top, *top]) if eligible is None \
                            else (f"e.id IN ({ph})", [eligible[key] for key in top])
                        for r in conn.execute(f"SELECT {cols},NULL AS snip FROM emails e WHERE {chosen[0]}", chosen[1]):
                            for key in (_messages.key_for_row(r), r["message_id"]):
                                if key not in by_key or fuller(r, by_key[key]):
                                    by_key[key] = r
                        add([by_key[k] for k in top if k in by_key], described=False)
                    diagnostics["semantic"] = "used"
            except Exception:
                diagnostics["semantic"] = "unavailable"
                diagnostics["warnings"].append("Semantic search is unavailable; keyword results are shown. Check local model installation or rebuild embeddings.")
                _logger.warning("Semantic search failed; using keyword results", exc_info=False)
        if listing:
            # Filters only: newest first.
            copies, matched_all = conn.execute(
                f"SELECT COUNT(*), COUNT(DISTINCT e.stable_key) FROM emails e WHERE 1=1{filt}", params).fetchone()
            matched_enough = matched_all  # A listing has no tiers: every match mode counts the same messages.
            # Copies of one message (same Message-ID) make one result.
            diagnostics["duplicate_copies"] = copies - matched_all
            add(conn.execute(
                f"SELECT {cols}, NULL AS snip FROM emails e WHERE 1=1{filt} "
                f"ORDER BY e.date_ts DESC,e.id DESC LIMIT {_candidate_limit}", params).fetchall())

        if account_prefix is not None:
            diagnostics["spelling_correction"] = "disabled_for_account_scope"
            diagnostics["unmatchable_keyword_terms"] = [w for w in groups if not conn.execute(
                    f"SELECT 1 FROM emails_fts JOIN emails e ON e.id=emails_fts.rowid WHERE emails_fts MATCH ?{filt} LIMIT 1",
                    ['"' + w + '"' + ("*" if len(w) >= 4 else ""), *params]).fetchone()]
        else:
            diagnostics["unmatchable_keyword_terms"] = [w for w in groups if not holders[w]]
        # Every text has nearest neighbours, gibberish included: a message may be
        # related by meaning alone only to a query that some of the searched mail
        # shares a word with. A phrase or subject: requirement is already met by
        # every candidate.
        grounded = bool(required) or any(holders.values())
        if meaning and not grounded:
            diagnostics["warnings"].append(
                "No search word occurs in the searched mail (common words such as \"the\" are not counted)"
                + (", so nothing is returned by meaning alone." if "vec" in use and match != "all" else "."))

        def cosine(k) -> float:
            return max(similarity.get(rows[k]["stable_key"], -1.0), similarity.get(rows[k]["message_id"], -1.0))

        def match_type(k) -> str | None:
            """How a candidate matches, or None when it is not relevant enough to show."""
            r = rows[k]
            # Every candidate already meets the filters and requirements.
            if listing or (required or groups) and all(r["id"] in ids for ids in holders.values()):
                return "all_terms"
            if not relatable:
                return None
            if groups and share.get(r["id"], 0.0) >= enough:
                return "some_terms"
            if grounded and cosine(k) >= close:
                return "meaning"
            return None

        kinds = {k: match_type(k) for k in ranks}
        # The cap counts results, so it counts conversations when threads are
        # deduplicated, and a conversation a keyword result already stands for
        # takes no place.
        def place(k):
            return _conversation(rows[k], k) if deduplicate_threads else k
        taken = {place(k) for k in ranks if kinds[k] in ("all_terms", "some_terms")}
        by_meaning = set()
        # Matches by meaning in a conversation a keyword result stands for: not
        # listed, but counted with that result as other folded matches are.
        absorbed: dict[str, int] = {}
        for k in sorted((k for k in ranks if kinds[k] == "meaning"), key=cosine, reverse=True):
            if place(k) in taken:
                absorbed[place(k)] = absorbed.get(place(k), 0) + 1
                kinds[k] = None
            elif place(k) not in by_meaning and len(by_meaning) >= MEANING_RESULTS:
                kinds[k] = None
            else:
                by_meaning.add(place(k))
        # Vectors past the candidate cut are farther than every listed one, so
        # they matter only while the cap has places left.
        vectors_cut = vectors_cut and grounded and len(by_meaning) < MEANING_RESULTS
        # Search by meaning was asked for and could not take part (no embeddings stored, or no
        # model): a question in other words than the mail's would find nothing at all, where
        # the default mode promises words or meaning. Then, and only when nothing is exact or
        # related, the few best messages that share a word are offered under their own label.
        last_resort = ("vec" in use and diagnostics["semantic"] in ("not_indexed", "unavailable")
                       and match != "all" and not any(kinds.values()))
        if last_resort:
            sharing = set().union(*holders.values())
            kinds.update((k, "any_term") for k in ranks if rows[k]["id"] in sharing)
        now = time.time()
        def score(k):
            age_days = max(0.0, (now - (rows[k]["date_ts"] or 0)) / 86400)
            return ranks[k] * (0.6 + 0.4 * 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS))

        order = sorted((k for k in ranks if kinds[k]), key=score, reverse=True)
        order.sort(key=lambda k: kinds[k] != "all_terms")  # stable: the exact tier comes first
        with_related = match == "any" or match == "auto" and not (order and kinds[order[0]] == "all_terms")
        shown = [k for k in order if with_related or kinds[k] == "all_terms"]
        if meaning and shown and "rerank" in use:
            try:
                # Only what can be returned is read, exact matches first, so that
                # related ones take none of the places among the RERANK_TOP.
                shown = _rerank(conn, meaning, shown, rows)
                shown.sort(key=lambda k: kinds[k] != "all_terms")
            except Exception:
                diagnostics["warnings"].append("Optional reranking is unavailable; keyword and semantic ranking retained.")
        exact, related, seen, folded = [], [], set(), {}
        for k in (*shown, *(k for k in order if not with_related and kinds[k] != "all_terms")):
            # One result per conversation: RT tickets and lists produce dozens of
            # messages per thread that would otherwise fill the whole page.
            sig = _conversation(rows[k], k)
            if deduplicate_threads and sig in seen:
                if with_related or kinds[k] == "all_terms":  # It would have been listed.
                    folded[sig] = folded.get(sig, 0) + 1
                continue
            seen.add(sig)
            (exact if kinds[k] == "all_terms" else related).append(k)
        if last_resort:
            del related[MEANING_RESULTS:]
        if with_related and deduplicate_threads:
            for sig, more in absorbed.items():
                folded[sig] = folded.get(sig, 0) + more
        out = exact + (related if with_related else [])
        returned = []
        for k in out if _return_all else out[:limit]:
            returned.append({**_result(rows[k]), "match_type": kinds[k]})
            if more := folded.get(_conversation(rows[k], k)):
                returned[-1]["more_in_conversation"] = more
            if state:
                # Shown only by a search that had this state checked for currency.
                returned[-1].update(unread=bool(rows[k]["unread"]), starred=bool(rows[k]["starred"]))
        stored = diagnostics["semantic"] != "not_indexed"
        embeddings_hint = ("no embeddings are stored: `tbmail reindex --embeddings` (reindex with embeddings=True) "
                           f"builds them, and the first run downloads a local model ({MODEL_DOWNLOAD})")
        missing = [word for word in groups if not holders[word]]
        if returned and last_resort:
            diagnostics["warnings"].append(
                "No message has every search word, or enough of them to count as related"
                + (f" ({', '.join(missing)}: in no searched mail)" if missing else "")
                + ". Search by meaning could not help"
                + ("" if stored else f", because {embeddings_hint}")
                + ". These are the closest messages that share at least one search word.")
        elif not returned and grounded:
            diagnostics["warnings"].extend(_why_nothing(
                missing, len(groups), bool(quoted), bool(f.get("subject")), bool(filt), match))
            # Only where search by meaning could have added something: some message passes the filters.
            if groups and not required and match != "all" and "vec" in use and not stored \
                    and conn.execute(f"SELECT 1 FROM emails e WHERE 1=1{filt} LIMIT 1", params).fetchone():
                diagnostics["warnings"].append(
                    f"Search by meaning is off because {embeddings_hint}; only the words were compared.")
        # Both describe the answer as returned, after the limit.
        diagnostics["tier"] = tier(returned)
        if match != "all":
            room = len(related) if _return_all else max(0, limit - len(exact))
            diagnostics["related_withheld"] = 0 if with_related else min(len(related), room)
        # A short list must not read as all the matching mail there is.
        diagnostics["grouping"] = grouping(returned, deduplicate_threads)
        diagnostics["keyword_matched"] = (matched_any if returned and last_resort
                                          else matched_enough if with_related else matched_all)
        diagnostics["ranked_candidates"] = len(out)
        diagnostics["candidate_coverage_limited"] = (
            matched_all > list(kinds.values()).count("all_terms")
            or with_related and (matched_enough > enough_listed or vectors_cut))
        diagnostics["omitted_ranked_candidates"] = 0 if _return_all else max(0, len(out) - limit)
        return SearchResults(returned, diagnostics=diagnostics)
    finally:
        conn.close()


def _why_nothing(missing: list[str], words: int, phrases: bool, subjects: bool, filtered: bool, match: str) -> list[str]:
    """Why a query that shares something with the mail returned nothing, and what to change.

    An empty answer is otherwise indistinguishable from "no such mail": one word
    that occurs nowhere outweighs the rest of a short query.
    """
    scope = " within the filters" if filtered else ""
    if missing:
        return [f"These search words occur in no searched mail: {', '.join(missing)}."
                + (" Search again without them." if len(missing) < words or phrases or subjects else "")]
    if phrases or subjects:
        # The words are there, so it is the exact requirement that nothing meets.
        reasons = ["No message has the " + " and the ".join(["quoted phrase"] * phrases + ["subject: term"] * subjects)
                   + (" together with the other search words" if words else "") + scope + "."]
        if phrases:
            reasons.append("A quoted phrase must occur word for word; without the quotes its words may be anywhere "
                           "in the message.")
        if subjects:
            reasons.append("A subject: term must be in the subject; without subject: the word may be anywhere "
                           "in the message.")
        return reasons
    if not words:
        return []
    advice = " or ".join(["fewer words"] * (words > 1) + ["wider filters"] * filtered)
    return [("No message has every search word" if words > 1 else "No message has the search word")
            + (", or enough of them to count as related" if words > 1 and match != "all" else "")
            + scope + (f". Try {advice}." if advice else ".")]


def grouping(results, deduplicate_threads: bool) -> dict:
    """What the results fold: said of the results given, so that a part of them describes itself."""
    hidden = sum(r.get("more_in_conversation", 0) for r in results)
    return {"by": "conversation" if deduplicate_threads else "message", "folded_messages": hidden,
            **({"note": f"{hidden} more matching message(s) belong to conversations already listed; "
                        "deduplicate_threads=false lists every message."} if hidden else {})}


def tier(results) -> str:
    """The tiers among ``results``: "exact", "related", "exact+related", "last_resort" or "none"."""
    kinds = {r["match_type"] for r in results}
    return "+".join(name for name, part in (
        ("exact", "all_terms" in kinds), ("related", kinds & {"some_terms", "meaning"}),
        ("last_resort", "any_term" in kinds)) if part) or "none"


def _conversation(row, key: str) -> str:
    """What the messages of one thread have in common."""
    refs = json.loads(row["references_json"] or "[]")
    return refs[0] if refs else row["in_reply_to"] or row["message_id"] or key


def _places(listed, deduplicate_threads: bool) -> int:
    """How many results the listed rows make."""
    keys = {_messages.key_for_row(row): row for row in listed}
    return len({_conversation(row, key) for key, row in keys.items()} if deduplicate_threads else keys)


def _rerank(conn, text: str, order: list[str], rows: dict) -> list[str]:
    """Re-score the head of the fused list with a cross-encoder reading query + message together."""
    head, seen = [], set()
    for k in order:  # one candidate per thread, so the budget covers distinct conversations
        t = thread_key(rows[k]["subject"]) or k
        if t not in seen:
            seen.add(t)
            head.append(k)
        if len(head) == RERANK_TOP:
            break
    bodies = {r["id"]: r["body"] for r in conn.execute(
        f"SELECT id, body FROM emails WHERE id IN ({','.join('?' * len(head))})",
        [rows[k]["id"] for k in head])}
    docs = [f"{rows[k]['subject'] or ''}\n{rows[k]['sender'] or ''}\n"
            f"{clean_body((rows[k]['snip'] or '') + ' ' + (bodies.get(rows[k]['id']) or ''))[:RERANK_CHARS]}" for k in head]
    scores = list(_cross_encoder().rerank(text, docs, batch_size=RERANK_TOP))
    # Blend, don't replace: the cross-encoder is strong on meaning but blind to
    # typos and opaque codes that the keyword lists already got right.
    by_ce = {k: i for i, (_, k) in enumerate(sorted(zip(scores, head), key=lambda p: -p[0]))}
    fused = sorted(head, key=lambda k: -(RERANK_WEIGHT / (10 + by_ce[k]) + 1 / (10 + head.index(k))))
    return fused + [k for k in order if k not in set(head)]


def thread_key(subject: str | None) -> str:
    s = (subject or "").lower()
    if (m := re.search(r"\[((?:bsc)?rt\.bsc\.es|eudat\.eu) #(\d+)\]", s)):
        return f"{m.group(1)}#{m.group(2)}"
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"^\s*((re|fwd?|rv|aw|tr|sv)\s*:\s*)+", "", s.strip())
    return re.sub(r"\W+", " ", s).strip()


def _result(r) -> dict:
    snip = r["snip"] or ""
    keys = r.keys()
    attachment_hit = "attachment_hit" in keys and bool(r["attachment_hit"])
    message_hit = "message_hit" in keys and bool(r["message_hit"])
    match_source = ("message_and_attachment" if message_hit else "attachment") if attachment_hit else "message"
    return {
        "id": r["id"],
        "date": _dt.datetime.fromtimestamp(r["date_ts"], _dt.timezone.utc).strftime("%Y-%m-%d") if r["date_ts"] else "",
        "folder": r["folder"].split("/", 1)[-1],
        "folder_path": r["folder"],
        "from": r["sender"] or "",
        "subject": r["subject"] or "(no subject)",
        "snippet": snip,
        "match_source": match_source,
        "attachment_count": r["attachment_count"] or 0,
        "attachments_indexed": bool(r["attachments_indexed"]),
        "attachments": json.loads(r["attachments_json"] or "[]"),
        "message_id": r["message_id"],
        "reference": _messages.reference_for(_messages.key_for_row(r)),
        "uri": _messages.reference_for(_messages.key_for_row(r)),
        # Only on an entry Thunderbird has no body for: it was found by its headers, which are all there is.
        **({"body_downloaded": False} if _index.headers_only(r) else {}),
    }


def cli() -> None:
    n = embed_missing()
    print(f"done: {n} new embeddings")
