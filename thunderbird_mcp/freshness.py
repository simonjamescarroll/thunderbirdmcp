"""Keep local search current: refresh changed folders before a search, report
how current the searched folders are, and optionally list newer live INBOX mail."""

from __future__ import annotations

import datetime as dt
import os
import time

from . import index, live, outgoing, policy

BUDGET_VARIABLE = "TB_SEARCH_REFRESH_SECONDS"
DEFAULT_BUDGET_SECONDS = 3.0
# A store unchanged this long suggests Thunderbird has not been syncing.
QUIET_STORE_SECONDS = 2 * 3600
EXAMPLES = 3
LIVE_LIMIT = 10
LIVE_SECONDS = 20

# Folder name -> (size, mtime) that last ran out of budget. Retrying the same
# unchanged large folder would spend the whole budget on every search.
_interrupted: dict[str, tuple[int, float]] = {}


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
    try:
        # Stats only: mbox files and Maildir cur/new directories, no message files.
        on_disk = [f for f in index.discover_folders(index.find_profile(), files=False)
                   if f.name.startswith(prefix) and (not folder or folder.casefold() in f.name.casefold())]
    except (OSError, ValueError):
        return {"error": "Thunderbird's local mail store is unavailable; set TB_PROFILE."}

    def changed() -> tuple[list, list]:
        conn = index.connect(read_only=True)
        try:
            return index.folder_changes(conn, on_disk)
        finally:
            conn.close()

    (stale, reconcile), result, reason = changed(), {}, None
    before = len(stale)
    if stale:
        try:
            seconds = budget_seconds()
        except ValueError as exc:
            seconds, result["error"] = 0, str(exc)
        attempt = [f for f in stale if _interrupted.get(f.name) != (f.size, f.mtime)]
        if blocked or not seconds:
            reason = blocked or ("error" if result else "disabled")
        elif attempt:
            try:
                stats = index.reindex(only={f.name for f in attempt}, deadline=time.monotonic() + seconds)
                if stats.interrupted:
                    folder_state = next(f for f in attempt if f.name == stats.interrupted)
                    _interrupted[folder_state.name] = (folder_state.size, folder_state.mtime)
                reason = ("index_busy" if stats.index_busy else "time_budget"
                          if stats.unrefreshed or len(attempt) < len(stale) else "changed_during_read")
            except Exception as exc:
                reason, result["error"] = "error", _error(exc)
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
    if before > len(stale):
        result["refreshed"] = before - len(stale)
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
                newest = conn.execute("SELECT max(date_ts) FROM emails WHERE substr(folder,1,?)=?",
                                      (len(prefix), prefix)).fetchone()[0] or 0
                # A future-dated message must not hide everything that follows.
                newest = min(newest, time.time())
                lower = max([newest, *lower_bounds])
                page = live.search_email(
                    query, limit=min(limit, LIVE_LIMIT), folder="INBOX", account=account_id,
                    sender=sender, recipient=recipient, until=until,
                    since=dt.datetime.fromtimestamp(lower, dt.timezone.utc).date().isoformat() if lower else None,
                    _deadline=deadline)
                found = [row for row in page["results"]
                         if (not row["date"] or dt.datetime.fromisoformat(row["date"]).timestamp() > newest)
                         and not (row["message_id"] and conn.execute(
                             "SELECT 1 FROM emails WHERE message_id=? LIMIT 1", (row["message_id"],)).fetchone())]
                results.extend(found)
                entry.update(count=len(found), newer_than=_iso(newest))
            except Exception as exc:  # One account's failure never hides another's mail.
                entry["error"] = (str(exc) if isinstance(exc, (ValueError, LookupError, RuntimeError, TimeoutError))
                                  else type(exc).__name__)
    finally:
        conn.close()
    return {"results": results, "accounts": accounts,
            "note": "Server INBOX mail newer than the local index; not ranked with results."}
