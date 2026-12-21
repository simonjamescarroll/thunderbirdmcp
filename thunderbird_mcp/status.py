"""Read-only diagnostics for the mailbox, local index, and account connection."""

from __future__ import annotations

import datetime as dt
import importlib.metadata
import json
import os
import sqlite3
import stat
from pathlib import Path

from . import index
from .profile import discover_folders, locate_profile, thunderbird_counts


# How many folders whose count differs from Thunderbird's mail_status names,
# and how many a search does.
DIFFERENCES_LISTED = 10
UNCOMPACTED_LISTED = 3


def _iso(timestamp: int | float | None) -> str | None:
    if timestamp is None or timestamp == 0:
        return None
    return dt.datetime.fromtimestamp(timestamp, dt.timezone.utc).isoformat()


def audit_entry(found: int, skipped: dict, examples: list) -> dict:
    """One folder's parse record as the tools report it; empty parts are left out."""
    return {"in_file": found, **({"skipped": skipped} if skipped else {}),
            **({"skipped_at": examples} if examples else {})}


def folder_audits(conn) -> dict[str, dict]:
    """For each folder parsed in full: the messages its file held and those not indexed, by reason.

    A folder is left out when it has no record (indexed by an earlier version,
    or last refreshed in part by a search) or its record belongs to another
    state of the file. The next refresh that parses the folder writes one;
    ``tbmail reindex --full`` does for every folder.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='folder_audit'").fetchone():
        return {}
    audits = {}
    for row in conn.execute("SELECT a.folder, a.found, a.skipped FROM folder_audit a JOIN folders f"
                            " ON f.folder=a.folder AND f.size IS a.size AND f.mtime IS a.mtime"):
        skipped = json.loads(row["skipped"])
        audits[row["folder"]] = audit_entry(row["found"], skipped["counts"], skipped["examples"])
    return audits


def folder_listings(conn) -> dict[str, dict]:
    """For each folder indexed by Thunderbird's own list of its messages: what that list came to.

    ``listed`` is the number of messages Thunderbird lists in the folder,
    ``header_only`` how many of them are indexed by their headers alone
    because Thunderbird has not downloaded them, and ``unsettled`` how many
    messages of the folder's file are indexed although the list does not
    account for them: deleted mail the list does not prove deleted, or mail
    that arrived after the list was written. A trash or junk folder also has
    ``kind`` ("trash" or "junk") and ``left_out``, the messages it lists
    without a body in its file, which get no entry there. The numbers are
    those of the last refresh. A folder is left out when the index has no usable list for
    it (see index.ensure_listing_schema) or its rows were written again since
    by something that did not apply one.
    """
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='folder_listing'").fetchone():
        return {}
    return {row["folder"]: {**{key: row[key] for key in ("listed", "header_only", "unsettled")},
                            **({"left_out": row["left_out"], "kind": row["kind"]}
                               if "kind" in row.keys() and row["kind"] else {})}
            for row in conn.execute("SELECT l.* FROM folder_listing l JOIN folders f ON f.folder=l.folder"
                                    " AND f.indexed_at IS l.indexed_at WHERE l.listed IS NOT NULL")}


def thunderbird_differences(conn, names=None) -> dict[str, dict]:
    """Indexed folders whose message count Thunderbird itself keeps, and the cause of a difference.

    Not for a folder indexed by Thunderbird's own list of its messages
    (``folder_listings``): there the list says message by message what a
    count can only hint at. ``names`` limits the answer to those folders. A
    folder is compared only
    when both counts describe the same file: Thunderbird saved its counts no
    earlier than the file last changed, and the index has the file as it is
    now. An IMAP account leaves a deleted or moved message in the file,
    unmarked, until the folder is compacted (nsImapMailFolder::
    DeleteStoreMessages removes it only from a store that cannot be
    compacted), so such a file can hold more messages than Thunderbird lists
    (``awaiting_compaction``); it holds fewer when some were never downloaded
    (``not_downloaded``). A cause is given only where the evidence settles it:
    for an mbox of an account known not to mark deletions in its files, and
    ``not_downloaded`` only when the last full parse counted fewer messages in
    the file than Thunderbird lists. Otherwise the two numbers stand alone.

    The counts are read from the profile the indexed files lie in, the
    directory above their ``ImapMail`` or ``Mail`` store, so they belong to
    the index whatever profile is selected now. A folder of an account whose
    mail is kept outside the profile has none.
    """
    known = {row[1] for row in conn.execute("PRAGMA table_info(folders)")}
    rows = [row for row in conn.execute(
        "SELECT folder, path, mtime, count" + (", keeps_state" if "keeps_state" in known else "")
        + " FROM folders WHERE path IS NOT NULL AND mtime IS NOT NULL") if names is None or row["folder"] in names]
    counts: dict[Path, tuple[dict, float | None]] = {}
    audits = folder_audits(conn)
    by_list = folder_listings(conn)
    result = {}
    for row in rows:
        if row["folder"] in by_list:
            continue
        path = Path(row["path"])
        profile = next((parent.parent for parent in path.parents if parent.name in ("ImapMail", "Mail")), None)
        if profile is None:
            continue
        if profile not in counts:
            counts[profile] = thunderbird_counts(profile)
        listed, saved = counts[profile]
        ours = listed.get(os.path.normcase(str(path)))
        if ours is None or saved < row["mtime"]:
            continue
        try:
            source = path.stat()
        except OSError:
            continue  # The file is not there: nothing to compare the count with.
        mbox = stat.S_ISREG(source.st_mode)
        # A Maildir's indexed time is that of its newest message file, not the directory's.
        if mbox and source.st_mtime != row["mtime"]:
            continue
        indexed = row["count"] or 0
        entry = {"indexed": indexed, "thunderbird": {**ours, "as_of": _iso(saved)}}
        # A cause is named only where the evidence settles it; otherwise the numbers stand alone.
        # Not for a Maildir (nothing to compact, and its files were not checked again here),
        # nor where the index does not know how the account keeps deletions (NULL after an upgrade).
        if mbox and "keeps_state" in known and row["keeps_state"] == 0:
            if indexed > ours["messages"]:
                entry["cause"] = "awaiting_compaction"
            # Fewer indexed than listed is mail not downloaded only if the file itself holds
            # fewer: messages this index skipped (unparseable, deleted) are in the file.
            elif row["folder"] in audits and audits[row["folder"]]["in_file"] < ours["messages"]:
                entry["cause"] = "not_downloaded"
        result[row["folder"]] = entry
    return result


def uncompacted(names) -> dict | None:
    """Which of the folders ``names`` hold more messages than Thunderbird lists, for a search to say so.

    Counts only, the largest surplus first: this goes into every search answer
    that has results from such a folder, which on IMAP is most of them.
    """
    if not names:
        return None
    try:
        conn = index.connect(read_only=True)
    except sqlite3.Error:
        return None
    try:
        found = [{"folder": name, "indexed": entry["indexed"], "thunderbird": entry["thunderbird"]["messages"]}
                 for name, entry in thunderbird_differences(conn, set(names)).items()
                 if entry.get("cause") == "awaiting_compaction"]
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    found.sort(key=lambda folder: folder["thunderbird"] - folder["indexed"])
    return {"count": len(found), "folders": found[:UNCOMPACTED_LISTED]} if found else None


def mail_status(check_network: bool = False, account: str | None = None) -> dict:
    """Inspect local health; optionally authenticate to IMAP/SMTP without sending."""
    result: dict = {"ok": True, "transport": "stdio", "warnings": []}
    try:
        result["version"] = importlib.metadata.version("thunderbird-mcp")
    except importlib.metadata.PackageNotFoundError:
        result["version"] = "development"

    folders = None
    try:
        choice = locate_profile()
        folders = discover_folders(choice.path)
        result["profile"] = {"path": str(choice.path), "source": choice.source, "local_folders": len(folders)}
        if choice.others:
            result["profile"]["also_found"] = [str(other) for other in choice.others]
        if choice.default:
            result["profile"]["thunderbird_default"] = str(choice.default)
        if choice.note():
            result["warnings"].append(choice.note())
        if not folders:
            result["warnings"].append("This Thunderbird profile has no downloaded mail folders. If Thunderbird "
                                      "uses another profile, set TB_PROFILE to that profile folder.")
    except (OSError, ValueError) as exc:
        result["profile"] = {"error": str(exc)}
        result["warnings"].append("Thunderbird's local mail store is unavailable.")

    path = index.default_db_path()
    result["index"] = {"path": str(path), "exists": path.is_file()}
    if path.is_file():
        conn = None
        try:
            conn = index.connect(read_only=True)
            aggregate = conn.execute(
                "SELECT count(*) AS messages, count(DISTINCT folder) AS folders, "
                "max(date_ts) AS newest FROM emails"
            ).fetchone()
            indexed = {r["folder"]: r for r in conn.execute("SELECT * FROM folders")}
            changed = []
            missing = []
            if folders is not None:
                for folder in folders:
                    prior = indexed.get(folder.name)
                    if (prior is None or prior["size"] != folder.size
                            or abs((prior["mtime"] or 0) - folder.mtime) >= 0.001
                            or prior["schema_version"] != index.FOLDER_SCHEMA_VERSION):
                        changed.append(folder.name)
                missing = sorted(set(indexed) - {f.name for f in folders})
            result["index"].update({
                "messages": aggregate["messages"],
                "folders": aggregate["folders"],
                "tracked_local_folders": len(indexed),
                "newest_message": _iso(aggregate["newest"]),
                "last_folder_indexed": _iso(max(
                    (r["indexed_at"] or 0 for r in indexed.values()), default=0)),
                "changed_local_folders": changed,
                "missing_local_folders": missing,
                "refresh_needed": bool(changed or missing),
                "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
            })
            refusal = (index.other_profile(conn, indexed.values(), choice.path, folders)
                       if folders is not None else None)
            if refusal is not None:
                # The profile the index is known to be from; unknown for one from before it was recorded.
                result["index"]["built_from"] = str(refusal.origin) if refusal.origin else None
                result["warnings"].append(str(refusal))
            elif changed or missing:
                result["warnings"].append("The index needs a refresh from Thunderbird's local mail.")
            audits = folder_audits(conn)
            skipped: dict[str, int] = {}
            for audit in audits.values():
                for reason, count in audit.get("skipped", {}).items():
                    skipped[reason] = skipped.get(reason, 0) + count
            # Folders without a record were last parsed by an earlier version.
            result["index"]["skipped_messages"] = {"folders_checked": len(audits), **skipped}
            listings = folder_listings(conn)
            # IMAP folders indexed by Thunderbird's own list of their messages; the mail it showed
            # to be deleted is counted above. Headers only: listed there, not downloaded.
            result["index"]["thunderbird_listing"] = {"folders": len(listings), **{
                key: sum(listing.get(key, 0) for listing in listings.values())
                for key in ("header_only", "unsettled", "left_out")}}
            unindexed = sum(count for reason, count in skipped.items() if reason != "deleted")
            if unindexed:
                result["warnings"].append(f"{unindexed} message(s) could not be indexed; tbmail folders shows where.")
            # Information, not a warning: an IMAP folder that awaits compaction
            # or is not fully downloaded is the ordinary case.
            compared = thunderbird_differences(conn)
            differing = sorted((name for name, entry in compared.items()
                                if entry["indexed"] != entry["thunderbird"]["messages"]),
                               key=lambda name: -abs(compared[name]["indexed"] - compared[name]["thunderbird"]["messages"]))
            result["index"]["thunderbird_counts"] = {
                "folders_compared": len(compared), "folders_differing": len(differing),
                "largest_differences": [
                    {"folder": name, "indexed": compared[name]["indexed"],
                     "thunderbird": compared[name]["thunderbird"]["messages"],
                     **({"cause": compared[name]["cause"]} if "cause" in compared[name] else {})}
                    for name in differing[:DIFFERENCES_LISTED]]}
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'"
            ).fetchone()
            vectors = conn.execute("SELECT count(*) FROM embeddings").fetchone()[0] if exists else 0
            from . import search
            result["search"] = {"keyword": True, "stored_embeddings": vectors,
                                "semantic_index_available": bool(vectors),
                                # Where search by meaning keeps its model, and whether one is there yet.
                                "model_cache": str(search.model_cache_dir()), "model_cached": search.models_cached()}
            columns = {row[1] for row in conn.execute("PRAGMA table_info(emails)")}
            if "body_truncated" in columns:
                # Indexed whole apart from body text past index.MAX_BODY_CHARS, which search cannot find.
                result["index"]["bodies_truncated"] = conn.execute(
                    "SELECT count(*) FROM emails WHERE body_truncated=1").fetchone()[0]
            if "attachments_indexed" in columns:
                extracted = conn.execute(
                    "SELECT sum(attachment_count) AS attachments, "
                    "sum(CASE WHEN attachments_indexed=1 THEN 1 ELSE 0 END) AS messages_processed, "
                    "sum(CASE WHEN length(attachment_text)>0 THEN 1 ELSE 0 END) AS messages_with_text, "
                    "sum(CASE WHEN attachments_indexed=0 AND attachment_count>0 THEN 1 ELSE 0 END) AS pending "
                    "FROM emails"
                ).fetchone()
                result["attachments"] = {key: extracted[key] or 0 for key in extracted.keys()}
                result["attachments"]["extraction_statuses"] = {
                    row["status"]: row["count"] for row in conn.execute(
                        "SELECT json_extract(a.value,'$.status') AS status, count(*) AS count "
                        "FROM emails e, json_each(e.attachments_json) a GROUP BY status")
                }
        except (sqlite3.Error, OSError) as exc:
            result["ok"] = False
            result["index"]["error"] = str(exc)
        finally:
            if conn is not None:
                conn.close()
    else:
        result["ok"] = False
        result["warnings"].append("Build the index with tbmail reindex.")

    from . import outgoing
    try:
        result["account"] = outgoing.account_config(account)
        result["connection"] = outgoing.health_check(check_network=check_network, account=account)
        if not result["connection"].get("ready", False):
            result["ok"] = False
    except (RuntimeError, OSError, ValueError) as exc:
        result["account"] = {"error": str(exc)}
        result["ok"] = False
    result["scope"] = ("Local search covers downloaded mail and extracted attachments. "
                       "Live search reads the selected IMAP folder directly. "
                       "IMAP/SMTP use the selected account; drafts retain their original account.")
    return result
