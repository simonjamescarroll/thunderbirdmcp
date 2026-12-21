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

# (index, budget, folder) -> (size, mtime) of a folder whose parse or state pass
# had a whole budget to itself and still did not finish. Retrying it unchanged
# would spend that budget on every search. A Maildir is known here by its
# directory time, which a flag patched into a message file does not change:
# its state then waits for new mail or a full refresh. The last value says
# whether listing a Maildir for its state took that budget: then it is not
# listed again either, since a full refresh would not make the listing faster.
# Shared by the HTTP server's threads; kept small.
_interrupted: dict[tuple[str, float, str], tuple[int, float, bool]] = {}
_interrupted_lock = threading.Lock()
MAX_INTERRUPTED = 256
# Without TB_PROFILE, choosing among several profiles sizes every mail file;
# do that once per process, not on every search.
_profiles: dict[str | None, Path] = {}


def _profile() -> Path:
    key = os.environ.get("TB_PROFILE")
    if key not in _profiles:
        # Resolved, as a refresh resolves it: the folders it compares are found under the same paths.
        _profiles[key] = Path(os.path.realpath(index.find_profile()))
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
          semantic: bool = False, blocked: str | None = None,
          unread: bool | None = None, starred: bool | None = None) -> dict:
    """Refresh changed searched folders within the budget; never raises.

    ``blocked`` names why the caller must not refresh (a background build, or a
    policy without the index capability); staleness is then only reported.
    A search by read or starred state also has that state re-read where the
    mail files changed, and ``state_stale`` lists folders where it could not be.
    """
    try:
        return _check(query, folder, account_prefix, semantic, blocked, unread, starred)
    except Exception as exc:  # Freshness must never make a search fail.
        return {"error": _error(exc)}


def _check(query, folder, account_prefix, semantic, blocked, unread, starred) -> dict:
    from .search import _state_filters, parse_query
    by_state = unread is not None or starred is not None
    try:
        filters = parse_query(query)[2]
        folder = folder or filters.get("folder")
        by_state = bool(_state_filters(filters, unread, starred))
    except ValueError:
        pass  # The search itself reports the malformed query.
    prefix = account_prefix.rstrip("/") + "/" if account_prefix else ""

    def discover() -> list:
        # Stats only: mbox files and Maildir cur/new directories, no message files.
        return [f for f in index.discover_folders(profile, files=False)
                if f.name.startswith(prefix) and (not folder or folder.casefold() in f.name.casefold())]

    def changed(settled=None) -> tuple[list, list, list]:
        """Folders with unindexed mail, with in-place changes only, and with state not current.

        After a refresh, ``settled`` names the Maildir folders whose state is
        known to be current; no Maildir is listed a second time to find out.
        """
        conn = index.connect(read_only=True)
        try:
            unindexed, patched = index.folder_changes(conn, on_disk)
            limits = ({"deadline": deadline, "unlisted": unlisted, "timed_out": timed_out} if settled is None
                      else {"deadline": float("-inf"), "listed": settled})
            due, unrecorded = index.state_changes(conn, on_disk, **limits) if by_state else ([], [])
            return unindexed, patched, due + [f for f in unrecorded if f not in due]
        finally:
            conn.close()

    try:
        profile = _profile()
        on_disk = discover()
    except (OSError, ValueError):
        return {"error": "Thunderbird's local mail store is unavailable; set TB_PROFILE."}
    if not on_disk and not index.discover_folders(profile, files=False):
        # Another profile than the indexed one, most likely: "up to date" would mislead.
        return {"error": "Thunderbird's profile has no downloaded mail folders, so the index was not checked against "
                         "it. Run `tbmail status` to see which profile is in use; set TB_PROFILE if Thunderbird uses "
                         "another."}
    result, reason, invalid = {}, None, None
    try:
        seconds = budget_seconds()
    except ValueError as exc:
        seconds, invalid = 0, str(exc)
    # The budget starts here: looking at state can mean listing a whole Maildir,
    # which a search that must not or cannot refresh does not do at all.
    deadline = time.monotonic() + (0 if blocked else seconds)
    database = str(index.default_db_path())

    def remember(folder, listing: bool = False) -> None:
        with _interrupted_lock:
            _interrupted[(database, seconds, folder.name)] = (folder.size, folder.mtime, listing)
            while len(_interrupted) > MAX_INTERRUPTED:
                del _interrupted[next(iter(_interrupted))]

    with _interrupted_lock:
        recorded = {f.name: value[2] for f in on_disk
                    if (value := _interrupted.get((database, seconds, f.name))) and value[:2] == (f.size, f.mtime)}
    waiting, unlisted, timed_out = set(recorded), {name for name, listing in recorded.items() if listing}, {}
    stale, reconcile, state_stale = changed()
    for f in on_disk:
        if f.name in timed_out and timed_out[f.name] >= index.INTERRUPTED_BUDGET_SHARE * seconds:
            remember(f, listing=True)
            waiting.add(f.name)
    stale_before, state_before = {f.name for f in stale}, {f.name for f in state_stale}
    if stale or state_stale:
        if invalid:
            result["error"] = invalid
        # Folders with unindexed mail are refreshed, state included, as ``attempt`` decides.
        state_alone = [f for f in state_stale if f.name not in stale_before]
        attempt = [f for f in stale if f.name not in waiting]
        state_only = [f for f in state_alone if f.name not in waiting]
        if blocked or not seconds:
            reason = blocked or ("error" if result else "disabled")
        elif (attempt or state_only) and time.monotonic() < deadline:
            settled = {f.name for f in on_disk} - state_before
            try:
                # A folder that keeps no state needs no visit: any run notes that
                # it keeps none.
                only = {f.name for f in attempt} | {f.name for f in state_only if f.keeps_state}
                stats = index.reindex(profile=profile, deadline=deadline, state=by_state, only=only)
                if not stats.folders_deferred:
                    # Every folder the run was given is in ``unrefreshed``, was
                    # found unchanged or was committed after a last listing.
                    # With a deferred one among them, which is not known: all
                    # stay "not current" until the next search lists them.
                    settled |= only - set(stats.unrefreshed)
                if stats.interrupted:
                    remember(next(f for f in [*attempt, *state_only] if f.name == stats.interrupted))
                reason = ("index_busy" if stats.index_busy else "needs_background_refresh" if stats.too_large
                          else "time_budget" if stats.unrefreshed or stats.state_unrefreshed
                          or len(attempt) < len(stale) or len(state_only) < len(state_alone)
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
            except index.ProfileChanged as exc:
                # Nothing of this profile is in the index: its folders are not "changed folders",
                # and the message already says what to do.
                return {"error": _error(exc) if policy.current().principal is not None else str(exc)}
            except Exception as exc:
                reason, result["error"] = "error", _error(exc)
            # Stat again: Thunderbird may have appended since the first look,
            # and the refresh indexed the file as it was then.
            try:
                on_disk = discover()
            except (OSError, ValueError):
                pass
            stale, reconcile, state_stale = changed(settled)
        else:
            reason = "time_budget"
    conn = index.connect(read_only=True)
    try:
        recorded = {row["folder"]: row for row in conn.execute("SELECT folder, path, indexed_at FROM folders")}
    finally:
        conn.close()
    newest_store = max((f.mtime for f in on_disk), default=0)
    # Searched folders that are indexed and not on disk because their mail directory is
    # not there (unmounted, say): their results cannot be called current.
    found = {f.name for f in on_disk}
    absent = sorted(index.store_absent(profile, (
        name for name in recorded if name not in found and name.startswith(prefix)
        and (not folder or folder.casefold() in name.casefold())), recorded, True))
    indexed = max((recorded[name]["indexed_at"] or 0 for name in (*found, *absent) if name in recorded), default=0)
    result = {"current": not stale and not state_stale and not absent, "last_indexed": _iso(indexed),
              "store_modified": _iso(newest_store), **result}
    if absent:
        result["absent"] = {"count": len(absent), "folders": absent[:EXAMPLES]}
    refreshed = len(stale_before - {f.name for f in stale})
    if refreshed:
        result["refreshed"] = refreshed
        if semantic:
            result["note"] = ("Just-indexed mail matches keywords; semantic matching includes it "
                              "after thunderbird-mcp-embed runs.")
    if stale:
        stale.sort(key=lambda f: -f.mtime)
        result["stale"] = {"count": len(stale), "folders": [f.name for f in stale[:EXAMPLES]], "reason": reason}
    if state_before - {f.name for f in state_stale}:
        result["state_refreshed"] = len(state_before - {f.name for f in state_stale})
    if state_stale:
        # Results filtered by read/starred state may be wrong for these folders.
        result["state_stale"] = {"count": len(state_stale), "folders": [f.name for f in state_stale[:EXAMPLES]],
                                 "reason": reason}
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
               unread: bool | None = None, starred: bool | None = None, limit: int = LIVE_LIMIT) -> dict:
    """Live INBOX matches newer than each account's newest indexed message; never raises."""
    from .search import _epoch, parse_query
    try:
        after = parse_query(query)[2].get("after")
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
                # Mail with its body: what Thunderbird lists by headers alone is still to be had from the server.
                newest = conn.execute("SELECT max(date_ts) FROM emails WHERE substr(folder,1,?)=? AND date_ts<=?"
                                      " AND body_truncated<>?", (len(prefix), prefix, int(time.time()),
                                                                 index.BODY_NOT_DOWNLOADED)).fetchone()[0] or 0
                lower = max([newest, *lower_bounds])
                page = live.search_email(
                    query, limit=min(limit, LIVE_LIMIT), folder="INBOX", account=account_id,
                    sender=sender, recipient=recipient, until=until, unread=unread, starred=starred,
                    since=dt.datetime.fromtimestamp(lower, dt.timezone.utc).date().isoformat() if lower else None,
                    _deadline=deadline)
                found = [row for row in page["results"]
                         if (not row["date"] or dt.datetime.fromisoformat(row["date"]).timestamp() > newest)
                         and not (row["message_id"] and conn.execute(
                             "SELECT 1 FROM emails WHERE message_id=? AND substr(folder,1,?)=?"
                             " AND body_truncated<>? LIMIT 1",
                             (row["message_id"], len(prefix), prefix, index.BODY_NOT_DOWNLOADED)).fetchone())]
                results.extend(found)
                entry.update(count=len(found), newer_than=_iso(newest))
            except Exception as exc:  # One account's failure never hides another's mail.
                entry["error"] = (str(exc) if isinstance(exc, (ValueError, LookupError, RuntimeError, TimeoutError))
                                  else type(exc).__name__)
    finally:
        conn.close()
    return {"results": results, "accounts": accounts,
            "note": "Server INBOX mail newer than the local index; not ranked with results."}
