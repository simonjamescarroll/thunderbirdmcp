"""Locate the active Thunderbird profile and enumerate its mbox mail folders."""

from __future__ import annotations

import configparser
import json
import os
import re
import stat
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path


def _candidate_roots() -> list[Path]:
    home = Path.home()
    roots = [
        home / ".thunderbird",
        home / ".mozilla-thunderbird",
        home / "snap" / "thunderbird" / "common" / ".thunderbird",
        home / ".var" / "app" / "org.mozilla.Thunderbird" / ".thunderbird",
    ]
    if sys.platform == "darwin":
        roots.insert(0, home / "Library" / "Thunderbird")
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        roaming = Path(appdata).expanduser() if appdata and Path(appdata).expanduser().is_absolute() else home / "AppData" / "Roaming"
        roots.insert(0, roaming / "Thunderbird")
    return roots


def find_profile() -> Path:
    """Return the path to the Thunderbird profile to index.

    Honours the TB_PROFILE env var (absolute path to a profile dir). Otherwise
    reads profiles.ini and picks the profile with the largest local mail store.
    This avoids Thunderbird's empty default-profile stub. Set TB_PROFILE when
    several populated profiles exist and a different one should be selected.
    """
    override = os.environ.get("TB_PROFILE")
    if override:
        p = Path(override).expanduser().absolute()
        if not p.is_dir():
            raise FileNotFoundError(f"TB_PROFILE is not a directory: {p}")
        return p

    for root in _candidate_roots():
        ini = root / "profiles.ini"
        if not ini.is_file():
            continue
        # Profile names and paths can contain literal percent signs.
        cfg = configparser.ConfigParser(interpolation=None)
        try:
            cfg.read(ini, encoding="utf-8")
        except (configparser.Error, UnicodeError, OSError):
            raise ValueError(f"Could not read Thunderbird profiles.ini: {ini}. Set TB_PROFILE to the profile directory.") from None

        profiles: list[Path] = []
        for section in cfg.sections():
            if not section.lower().startswith("profile"):
                continue
            path = cfg[section].get("Path")
            if not path:
                continue
            is_relative = cfg[section].get("IsRelative", "1") == "1"
            if sys.platform == "win32":
                path = path.replace("\\", "/")
            profile_dir = (root / path) if is_relative else Path(path)
            if profile_dir.is_dir():
                profiles.append(profile_dir)

        # Prefer a profile that actually has mail stores on disk.
        with_mail = [p for p in profiles if (p / "ImapMail").is_dir() or (p / "Mail").is_dir()]
        candidates = with_mail or profiles
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            # Largest mail footprint wins (handles default vs default-release).
            return max(candidates, key=_mail_footprint)

    raise FileNotFoundError(
        "Could not locate a Thunderbird profile. Set TB_PROFILE to the profile directory."
    )


def _mail_footprint(profile: Path) -> int:
    total = 0
    for base in ("ImapMail", "Mail"):
        d = profile / base
        if d.is_dir():
            for f in d.rglob("*"):
                try:
                    if f.is_file():
                        total += f.stat().st_size
                except OSError:
                    pass
    return total


@dataclass
class Folder:
    name: str  # human-readable, e.g. "mail.example.org/INBOX" or "Local Folders/Sent"
    path: Path  # absolute path to the mbox file
    size: int
    mtime: float
    # Whether Thunderbird writes read/starred changes into this folder's files.
    keeps_state: bool = False


_PREF = re.compile(r'^user_pref\(("(?:[^"\\]|\\.)*"),\s*(.+)\);$')


def read_prefs(profile: Path) -> dict:
    """Return the user preferences in a profile's prefs.js; none if it is missing."""
    try:
        contents = (profile / "prefs.js").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    out = {}
    for line in contents.splitlines():
        match = _PREF.match(line.strip())
        if match:
            try:
                out[json.loads(match[1])] = json.loads(match[2])
            except (ValueError, TypeError):
                continue
    return out


def _server_order(server: str) -> tuple[int, str]:
    digits = server[len("server"):]
    return (int(digits), server) if server.startswith("server") and digits.isdigit() else (sys.maxsize, server)


def _readable_prefs(profile: Path) -> dict:
    try:
        return read_prefs(profile)
    except (OSError, UnicodeError):
        return {}


def mail_stores(profile: Path, prefs: dict | None = None) -> list[tuple[Path, str]]:
    """Return each mail store root with the prefix of its folder names.

    ImapMail and Mail hold one directory per account, so their folder names
    already start with that directory. Thunderbird also lets an account keep its
    store elsewhere (Server Settings > Local Directory); prefs.js then records it
    in mail.server.<id>.directory-rel or .directory. Folders of such a store are
    named after its directory, as the account's IMAP prefix expects. A store
    that overlaps one already listed, or whose name another store already uses,
    is left out so that every folder keeps one unique name.
    """
    stores = [(profile / base, "") for base in ("ImapMail", "Mail")]
    covered = [root.resolve() for root, _ in stores]
    names = set()
    for root in covered:
        if root.is_dir():
            names.update(child.name for child in root.iterdir())
    prefs = _readable_prefs(profile) if prefs is None else prefs
    servers = {key.split(".")[2] for key in prefs
               if key.startswith("mail.server.") and key.endswith((".directory", ".directory-rel"))}
    for server in sorted(servers, key=_server_order):
        directory = _server_directory(profile, prefs, server)
        if directory is None:
            continue
        overlaps = any(directory == root or root in directory.parents or directory in root.parents
                       for root in covered)
        name = urllib.parse.unquote(directory.name)
        if not overlaps and name not in names:
            stores.append((directory, name))
            covered.append(directory)
            names.add(name)
    return stores


def _declared_directories(profile: Path, prefs: dict, server: str) -> list[Path]:
    """Where prefs.js says an account's mail is, present or not; the profile-relative entry first."""
    candidates = []
    relative = prefs.get(f"mail.server.{server}.directory-rel")
    if isinstance(relative, str) and relative.startswith("[ProfD]"):
        candidates.append(profile / relative[len("[ProfD]"):].lstrip("/\\"))
    absolute = prefs.get(f"mail.server.{server}.directory")
    if isinstance(absolute, str) and absolute and Path(absolute).expanduser().is_absolute():
        candidates.append(Path(absolute).expanduser())
    return candidates


def mail_directories(profile: Path) -> list[Path]:
    """Every directory the profile keeps mail in, present or not: ImapMail, Mail and each account's own."""
    prefs = _readable_prefs(profile)
    servers = {parts[2] for parts in (key.split(".") for key in prefs)
               if len(parts) == 4 and parts[:2] == ["mail", "server"] and parts[3] in ("directory", "directory-rel")}
    directories = [profile / "ImapMail", profile / "Mail"]
    for server in sorted(servers):
        declared = _declared_directories(profile, prefs, server)
        # After a profile is moved the absolute entry can still name the old place: where
        # one entry is there, that is the account's directory, as _server_directory has it.
        directories.extend(next(([candidate] for candidate in declared if is_directory(candidate)), declared))
    return directories


def is_directory(path: Path) -> bool:
    """Whether a directory is there; one that cannot be looked at (no permission, a dead mount) is not."""
    try:
        return path.is_dir()
    except OSError:
        return False


def _server_directory(profile: Path, prefs: dict, server: str) -> Path | None:
    """The existing directory prefs.js records for an account's mail, resolved."""
    for candidate in _declared_directories(profile, prefs, server):
        try:
            directory = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if directory.is_dir():
            return directory
    return None


# Account types whose folders are Thunderbird's nsMsgLocalMailFolder. Only that
# class writes a read or starred change into the mail file (X-Mozilla-Status);
# IMAP, Exchange and news keep it on the server and in the .msf database, and
# an IMAP offline copy always says "read".
_STATE_IN_FILES = frozenset({"none", "pop3", "rss"})


def state_directories(profile: Path, prefs: dict) -> dict[Path, bool]:
    """Each account's mail directory, and whether read/starred state is kept in its files."""
    kept = {}
    # Only mail.server.<id>.<name>: a longer key such as mail.server.<id>.auth.type
    # is another preference, and says nothing about the account's type.
    servers = {parts[2] for parts in (key.split(".") for key in prefs)
               if len(parts) == 4 and parts[:2] == ["mail", "server"]
               and parts[3] in ("type", "directory", "directory-rel")}
    for server in sorted(servers, key=_server_order):
        directory = _server_directory(profile, prefs, server)
        if directory is not None:
            kind = prefs.get(f"mail.server.{server}.type")
            # Two accounts sharing a directory: trust it only if both keep state.
            # An account whose type is missing or not a known string keeps none.
            kept[directory] = kept.get(directory, True) and isinstance(kind, str) and kind in _STATE_IN_FILES
    return kept


def _folder_name(profile: Path, mbox: Path, stores: list[tuple[Path, str]] | None = None) -> str:
    """Build a readable folder name from the mbox file path."""
    for root, prefix in stores if stores is not None else [(profile / base, "") for base in ("ImapMail", "Mail")]:
        try:
            rel = mbox.relative_to(root)
        except ValueError:
            continue
        # ".sbd" directories hold subfolders; collapse them into a path separator.
        parts = [urllib.parse.unquote(p[:-4] if p.endswith(".sbd") else p) for p in rel.parts]
        return "/".join([prefix, *parts] if prefix else parts)
    return urllib.parse.unquote(mbox.name)


def discover_folders(profile: Path, *, files: bool = True) -> list[Folder]:
    """Return Thunderbird mbox and Maildir folders of the profile's mail stores.

    files=False does not list Maildir message files (see maildir.discover).

    A file is treated as an mbox folder iff a sibling ``<name>.msf`` summary
    file exists — that is exactly how Thunderbird marks a real mail folder, and
    it cleanly skips .msf/.dat/.sbd and other metadata.
    """
    from .maildir import discover, is_maildir
    folders: list[Folder] = []
    prefs = _readable_prefs(profile)  # Parsed once: this runs before every search.
    stores = mail_stores(profile, prefs)
    for root, _ in stores:
        if not root.is_dir():
            continue
        for current, children, names in os.walk(root):
            # Never descend into Maildir message directories: they can hold
            # many thousands of files and no .msf summaries.
            if "cur" in children and is_maildir(Path(current)):
                children[:] = [child for child in children if child not in {"cur", "new", "tmp"}]
            for name in names:
                if not name.endswith(".msf"):
                    continue
                mbox = Path(current) / name[:-4]  # strip ".msf"
                try:
                    st = mbox.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size == 0:
                    continue
                folders.append(Folder(name=_folder_name(profile, mbox, stores), path=mbox,
                                      size=st.st_size, mtime=st.st_mtime))
    folders.extend(discover(profile, stores, files=files))
    kept, known = state_directories(profile, prefs), {}
    for folder in folders if any(kept.values()) else ():
        parent = folder.path.parent
        if parent not in known:
            try:
                resolved = parent.resolve()
            except (OSError, RuntimeError):
                known[parent] = False
            else:
                # The nearest account directory above the folder decides.
                known[parent] = next((kept[above] for above in (resolved, *resolved.parents) if above in kept), False)
        folder.keeps_state = known[parent]
    folders.sort(key=lambda f: f.name.lower())
    return folders


class NotRegularFile(OSError):
    """A profile path is a FIFO, device or directory, not a regular file."""


def open_regular(path: Path):
    """Open a profile file for binary reading, refusing anything not regular.

    O_NONBLOCK keeps a FIFO swapped in after a stat() from blocking the open;
    fstat() then checks the file actually opened.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotRegularFile(f"{path.name} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
