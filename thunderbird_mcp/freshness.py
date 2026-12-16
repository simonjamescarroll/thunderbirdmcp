"""Keep local search current: refresh changed folders before a search, report
how current the searched folders are, and optionally list newer live INBOX mail."""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
import threading
import time
from pathlib import Path

from . import index, live, outgoing, policy

BUDGET_VARIABLE = "TB_SEARCH_REFRESH_SECONDS"
DEFAULT_BUDGET_SECONDS = 3.0
# A store unchanged this long suggests Thunderbird has not been syncing.
QUIET_STORE_SECONDS = 2 * 3600
EXAMPLES = 3
LIVE_LIMIT = 10
LIVE_SECONDS = 20

# (index, budget, folder) -> (size, mtime) of a folder that had a whole budget
# to itself and still did not finish. Retrying it unchanged would spend that
# budget on every search. Shared by the HTTP server's threads; kept small.
_interrupted: dict[tuple[str, float, str], tuple[int, float]] = {}
_interrupted_lock = threading.Lock()
MAX_INTERRUPTED = 256
# Without TB_PROFILE, choosing among several profiles sizes every mail file;
# do that once per process, not on every search.
_profiles: dict[str | None, Path] = {}


def _profile() -> Path:
    key = os.environ.get("TB_PROFILE")
    if key not in _profiles:
        _profiles[key] = index.find_profile()
    return _profiles[key]


def _iso(timestamp: float | None) -> str | None:
    return dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat(timespec="seconds") if timestamp else None


def budget_seconds() -> float:
    raw = os.environ.get(BUDGET_VARIABLE)
    if raw is None:
        return DEFAULT_BUDGET_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0 <= value <= 60:
        raise ValueError(f"{BUDGET_VARIABLE} must be between 0 and 60 seconds")
    return value


def _error(exc: Exception) -> str:
    # Remote principals must not learn filesystem paths from error text.
    return type(exc).__name__ if policy.current().principal is not None else f"{type(exc).__name__}: {exc}"


def check(query: str = "", *, folder: str | None = None, account_prefix: str | None = None,
          semantic: bool = False, blocked: str | None = None) -> dict:
    """Refresh changed searched folders within the budget; never raises.

    ``blocked`` names why the caller must not refresh (a background build, or a
    policy without the index capability); staleness is then only reported.
    """
    try:
        return _check(query, folder, account_prefix, semantic, blocked)
    except Exception as exc:  # Freshness must never make a search fail.
        return {"error": _error(exc)}


def _check(query, folder, account_prefix, semantic, blocked) -> dict:
    from .search import _parse
    try:
        folder = folder or _parse(query)[1].get("folder")
    except ValueError:
        pass  # The search itself reports the malformed query.
    prefix = account_prefix.rstrip("/") + "/" if account_prefix else ""

    def discover() -> list:
        # Stats only: mbox files and Maildir cur/new directories, no message files.
        return [f for f in index.discover_folders(profile, files=False)
                if f.name.startswith(prefix) and (not folder or folder.casefold() in f.name.casefold())]

    def changed() -> tuple[list, list]:
        conn = index.connect(read_only=True)
        try:
            return index.folder_changes(conn, on_disk)
        finally:
            conn.close()

    try:
        profile = _profile()
        on_disk = discover()
    except (OSError, ValueError):
        return {"error": "Thunderbird's local mail store is unavailable; set TB_PROFILE."}
    (stale, reconcile), result, reason = changed(), {}, None
    stale_before = {f.name for f in stale}
    if stale:
        try:
            seconds = budget_seconds()
        except ValueError as exc:
            seconds, result["error"] = 0, str(exc)
        database = str(index.default_db_path())
        with _interrupted_lock:
            attempt = [f for f in stale if _interrupted.get((database, seconds, f.name)) != (f.size, f.mtime)]
        if blocked or not seconds:
            reason = blocked or ("error" if result else "disabled")
        elif attempt:
            try:
                stats = index.reindex(profile=profile, only={f.name for f in attempt},
                                      deadline=time.monotonic() + seconds)
                if stats.interrupted:
                    state = next(f for f in attempt if f.name == stats.interrupted)
                    with _interrupted_lock:
                        _interrupted[(database, seconds, state.name)] = (state.size, state.mtime)
                        while len(_interrupted) > MAX_INTERRUPTED:
                            del _interrupted[next(iter(_interrupted))]
                reason = ("index_busy" if stats.index_busy else "needs_background_refresh" if stats.too_large
                          else "time_budget" if stats.unrefreshed or len(attempt) < len(stale)
                          else "changed_during_read")
                if stats.attachments_deferred:
                    result["attachments_pending"] = (
                        f"Attachment text and names of {stats.attachments_deferred} just-indexed message(s) "
                        "are added by the next full refresh.")
            except sqlite3.OperationalError as exc:
                # Typically another process holds the index while migrating or indexing.
                reason = "index_busy" if index.is_busy(exc) else "error"
                if reason == "error":
                    result["error"] = _error(exc)
            except Exception as exc:
                reason, result["error"] = "error", _error(exc)
            # Stat again: Thunderbird may have appended since the first look,
            # and the refresh indexed the file as it was then.
            try:
                on_disk = discover()
            except (OSError, ValueError):
                pass
            stale, reconcile = changed()
        else:
            reason = "time_budget"
    conn = index.connect(read_only=True)
    try:
        indexed_at = dict(conn.execute("SELECT folder, indexed_at FROM folders").fetchall())
    finally:
        conn.close()
    indexed = max((indexed_at.get(f.name) or 0 for f in on_disk), default=0)
    newest_store = max((f.mtime for f in on_disk), default=0)
    result = {"current": not stale, "last_indexed": _iso(indexed), "store_modified": _iso(newest_store), **result}
    refreshed = len(stale_before - {f.name for f in stale})
    if refreshed:
        result["refreshed"] = refreshed
        if semantic:
            result["note"] = ("Just-indexed mail matches keywords; semantic matching includes it "
                              "after thunderbird-mcp-embed runs.")
    if stale:
        stale.sort(key=lambda f: -f.mtime)
        result["stale"] = {"count": len(stale), "folders": [f.name for f in stale[:EXAMPLES]], "reason": reason}
    if reconcile:
        # In-place changes (read flags, deletions) only; no mail is missing.
        result["pending_full_refresh"] = len(reconcile)
    if newest_store and time.time() - newest_store > QUIET_STORE_SECONDS:
        hours = int((time.time() - newest_store) // 3600)
        result["hint"] = (f"Thunderbird's local mail last changed {hours} h ago; "
                          "use search_live_email for newer server mail.")
    return result


def live_inbox(query: str = "", *, account: str | None = None, sender: str | None = None,
               recipient: str | None = None, since: str | None = None, until: str | None = None,
               limit: int = LIVE_LIMIT) -> dict:
    """Live INBOX matches newer than each account's newest indexed message; never raises."""
    from .search import _epoch, _parse
    try:
        after = _parse(query)[1].get("after")
        lower_bounds = [_epoch(value) for value in (since, after) if value]
        allowed = policy.current().accounts
        if account:
            ids = [outgoing.account_config(account)["account_id"]]
        else:
            ids = [item["account_id"] for item in outgoing.list_accounts()["accounts"]
                   if not item.get("error") and (allowed is None or item["account_id"] in allowed)]
    except Exception as exc:
        return {"results": [], "error": _error(exc)}
    results, accounts = [], []
    deadline = time.monotonic() + LIVE_SECONDS
    conn = index.connect(read_only=True)
    try:
        for account_id in ids:
            entry = {"account_id": account_id}
            accounts.append(entry)
            try:
                policy.require("read", account=account_id)
                if time.monotonic() >= deadline:
                    raise TimeoutError("Live INBOX time limit reached")
                prefix = outgoing.account_config(account_id)["account_prefix"]
                # A future-dated message must not hide everything that follows.
                newest = conn.execute("SELECT max(date_ts) FROM emails WHERE substr(folder,1,?)=? AND date_ts<=?",
                                      (len(prefix), prefix, int(time.time()))).fetchone()[0] or 0
                lower = max([newest, *lower_bounds])
                page = live.search_email(
                    query, limit=min(limit, LIVE_LIMIT), folder="INBOX", account=account_id,
                    sender=sender, recipient=recipient, until=until,
                    since=dt.datetime.fromtimestamp(lower, dt.timezone.utc).date().isoformat() if lower else None,
                    _deadline=deadline)
                found = [row for row in page["results"]
                         if (not row["date"] or dt.datetime.fromisoformat(row["date"]).timestamp() > newest)
                         and not (row["message_id"] and conn.execute(
                             "SELECT 1 FROM emails WHERE message_id=? AND substr(folder,1,?)=? LIMIT 1",
                             (row["message_id"], len(prefix), prefix)).fetchone())]
                results.extend(found)
                entry.update(count=len(found), newer_than=_iso(newest))
            except Exception as exc:  # One account's failure never hides another's mail.
                entry["error"] = (str(exc) if isinstance(exc, (ValueError, LookupError, RuntimeError, TimeoutError))
                                  else type(exc).__name__)
    finally:
        conn.close()
    return {"results": results, "accounts": accounts,
            "note": "Server INBOX mail newer than the local index; not ranked with results."}
