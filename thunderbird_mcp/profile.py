"""Locate the active Thunderbird profile and enumerate its mbox mail folders."""

from __future__ import annotations

import configparser
import itertools
import json
import os
import re
import stat
import sys
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ProfileNotFound(FileNotFoundError):
    """No usable Thunderbird profile; the message says where it was looked for."""


@dataclass(frozen=True)
class ProfileChoice:
    """The profile in use and why, so that the choice can be shown."""
    path: Path
    source: str  # "TB_PROFILE", or the profiles.ini that lists the profile
    # Profiles of other locations that could have been chosen instead.
    others: tuple[Path, ...] = ()
    # The profile Thunderbird opens by default in the same location, when it is not this one.
    default: Path | None = None
    # profiles.ini files that could not be read; their profiles were not considered.
    unreadable: tuple[Path, ...] = ()

    def note(self) -> str | None:
        """What a user should know about the choice; None when it was the only one."""
        parts = []
        if self.others:
            parts.append("Thunderbird profiles were found in more than one place; using the one Thunderbird "
                         f"wrote to most recently ({self.path}), not " + ", ".join(map(str, self.others)) + ".")
        if self.default:
            parts.append(f"Thunderbird's default profile is {self.default}; {self.path} is read instead, because "
                         "of the profiles one profiles.ini lists, the one with the largest mail store is used.")
        if self.unreadable:
            parts.append("Could not read " + ", ".join(map(str, self.unreadable)) + "; its profiles were not considered.")
        return " ".join(parts) + " Set TB_PROFILE to a profile folder to choose it yourself." if parts else None


def _candidate_roots(home: Path | None = None, env: Mapping[str, str] | None = None) -> list[Path]:
    """Directories in which Thunderbird keeps profiles.ini, per kind of installation."""
    home = Path.home() if home is None else home
    env = os.environ if env is None else env
    config = env.get("XDG_CONFIG_HOME")
    config = Path(config) if config and Path(config).is_absolute() else home / ".config"
    roots = [
        home / ".thunderbird",
        # Thunderbird 154 and later keep a new installation's profiles here
        # when ~/.thunderbird does not exist (toolkit nsXREDirProvider).
        config / "thunderbird",
        home / ".mozilla-thunderbird",
        # The Snap runs with HOME set to ~/snap/thunderbird/common. The second
        # is where its packaging would put the same new-style directory; it has
        # not been seen on a real installation.
        home / "snap" / "thunderbird" / "common" / ".thunderbird",
        home / "snap" / "thunderbird" / "current" / ".config" / "thunderbird",
        # Flatpak persists ~/.thunderbird under the application's own directory.
        # Flathub has carried Thunderbird under each of these IDs.
        *(home / ".var" / "app" / app / ".thunderbird"
          for app in ("org.mozilla.Thunderbird", "org.mozilla.thunderbird", "org.mozilla.thunderbird_esr")),
    ]
    if sys.platform == "darwin":
        roots.insert(0, home / "Library" / "Thunderbird")
    elif sys.platform == "win32":
        appdata = env.get("APPDATA")
        roaming = Path(appdata).expanduser() if appdata and Path(appdata).expanduser().is_absolute() else home / "AppData" / "Roaming"
        roots.insert(0, roaming / "Thunderbird")
    return roots


def _listed_profiles(root: Path) -> tuple[list[Path], Path | None]:
    """The existing profile folders root/profiles.ini lists, and its default profile.

    Follows Thunderbird's profile service (toolkit nsToolkitProfileService): a
    path is relative to the directory of profiles.ini when IsRelative=1 and
    absolute otherwise. Thunderbird opens the profile named by the Default= of
    its own [Install<hash>] section, or the profile with Default=1 where it has
    none (always so in a Snap). The hash depends on where Thunderbird is
    installed, which is not known here, so an install default counts only when
    every install section names the same profile. installs.ini only backs up
    those sections for older versions and is not read.
    """
    # Profile names and paths can contain literal percent signs. Thunderbird
    # skips a UTF-8 byte order mark, which Windows editors add.
    # Thunderbird's own parser takes a repeated key or section and lets the last value stand.
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    with (root / "profiles.ini").open(encoding="utf-8-sig") as stream:
        cfg.read_file(stream)

    def folder(value: str | None, relative: bool = True) -> Path | None:
        if not value:
            return None
        if sys.platform == "win32":
            value = value.replace("\\", "/")
        # Thunderbird writes a default outside the root as an absolute path,
        # which replaces the root here.
        path = root / value if relative else Path(value)
        return path if path.is_absolute() else None

    profiles: list[Path] = []
    marked, installs = None, set()
    for section in cfg.sections():
        values = cfg[section]
        if section.lower().startswith("install"):
            installs.add(folder(values.get("Default")))  # None: this installation has no default.
        elif section.lower().startswith("profile"):
            path = folder(values.get("Path"), values.get("IsRelative", "1") == "1")
            if path is not None and path.is_dir():
                profiles.append(path)
                if values.get("Default") == "1":
                    marked = path
    # An installation without a default disagrees with one that names a profile.
    installed = installs.pop() if len(installs) == 1 else None
    return profiles, installed if installed in profiles else marked


# Choosing a profile runs before every command, so it looks at directory entries
# only: this many account directories per store and entries per account, and
# never into a folder's messages. A mail store of many gigabytes costs the same.
_ACCOUNTS_SCANNED = 64
_ENTRIES_SCANNED = 2048
# Sizes are compared only among several profiles with mail in one profiles.ini,
# and once per process.
_footprints: dict[Path, int] = {}


def _entries(directory: Path, limit: int) -> list[os.DirEntry]:
    try:
        with os.scandir(directory) as found:
            return list(itertools.islice(found, limit))
    except OSError:
        return []


def _folder_sizes(profile: Path) -> Iterator[int]:
    """A size for each mail folder at the top of the profile's account directories that holds something.

    The profile's own ImapMail and Mail first; prefs.js is read for accounts
    with a directory elsewhere only if those hold nothing. A folder is what
    discovery would index: a non-empty file with a .msf summary beside it, or
    a Maildir with a message in it. An empty Mail or ImapMail, or the empty
    Inbox Thunderbird creates for a new account, is not mail.
    """
    def accounts() -> Iterator[Path]:
        for store in ("ImapMail", "Mail"):
            for entry in _entries(profile / store, _ACCOUNTS_SCANNED):
                yield Path(entry.path)
        for root, _ in mail_stores(profile)[2:]:
            yield root

    for account in accounts():
        for entry in _entries(account, _ENTRIES_SCANNED):
            try:
                if entry.name.endswith(".msf"):
                    folder = os.stat(entry.path[:-4])
                    if stat.S_ISREG(folder.st_mode) and folder.st_size:
                        yield folder.st_size
                elif entry.is_dir() and not entry.name.endswith(".sbd"):
                    for part in ("cur", "new"):
                        messages = os.path.join(entry.path, part)
                        if _entries(Path(messages), 1):
                            yield os.stat(messages).st_size  # grows with the number of messages
                            break
            except OSError:
                continue


def _has_mail(profile: Path) -> bool:
    return next(_folder_sizes(profile), None) is not None


def _last_used(profile: Path) -> float:
    """When Thunderbird last wrote the profile's settings or session; 0 if never."""
    newest = 0.0
    for name in ("prefs.js", "session.json"):
        try:
            newest = max(newest, (profile / name).stat().st_mtime)
        except OSError:
            pass
    return newest


def _identity(path: Path):
    """What makes two paths the same directory, whatever they are spelled like."""
    try:
        status = path.stat()
        return status.st_dev, status.st_ino
    except OSError:
        return path.resolve()


def locate_profile(home: Path | None = None, env: Mapping[str, str] | None = None) -> ProfileChoice:
    """Choose the Thunderbird profile to read, and report how it was chosen.

    TB_PROFILE (a profile folder) always wins. Otherwise every standard
    location is read. Within one location the profile is the one that holds
    mail, and among several the one with the largest mail store. This avoids
    Thunderbird's empty default-profile stub, and it is what earlier versions
    chose: an existing index keeps its profile. Thunderbird's own default is
    reported when it is another profile. When more than one location has a
    profile (a .deb installation migrated to the Snap leaves both), the one
    Thunderbird wrote to most recently wins, so that a stale copy is not
    read, and the others are reported.
    """
    env = os.environ if env is None else env
    override = env.get("TB_PROFILE")
    if override:
        p = Path(override).expanduser().absolute()
        if not p.is_dir():
            raise ProfileNotFound(f"TB_PROFILE is not a directory: {p}")
        return ProfileChoice(p, "TB_PROFILE")

    roots = _candidate_roots(home, env)
    # resolved profile -> (profile, profiles.ini, Thunderbird's default there if another)
    found: dict[Path, tuple[Path, Path, Path | None]] = {}
    unreadable = []
    for root in roots:
        ini = root / "profiles.ini"
        if not ini.is_file():
            continue
        try:
            profiles, default = _listed_profiles(root)
        except (configparser.Error, UnicodeError, OSError):
            unreadable.append(ini)
            continue
        # Prefer a profile that actually has mail stores on disk.
        candidates = [p for p in profiles if _has_mail(p)] or profiles
        if not candidates:
            continue
        # Largest mail footprint wins (handles default vs default-release).
        chosen = candidates[0] if len(candidates) == 1 else max(candidates, key=_mail_footprint)
        if default is not None and default.resolve() == chosen.resolve():
            default = None
        # One profile reached through two locations is one profile: a symlinked
        # ~/.thunderbird, or two names that differ only by case on a file system
        # that ignores case, which resolve() does not fold.
        found.setdefault(_identity(chosen), (chosen, ini, default))

    if not found:
        message = ("No Thunderbird profile was found. Looked for profiles.ini in: "
                   + ", ".join(map(str, roots)) + ".")
        if unreadable:
            message += " Could not read: " + ", ".join(map(str, unreadable)) + "."
        raise ProfileNotFound(message + " Set TB_PROFILE to your profile folder (the one that contains prefs.js); "
                              "Thunderbird shows it under Help > Troubleshooting Information.")
    pool = [item for item in found.values() if _has_mail(item[0])] or list(found.values())
    # max() keeps the first of equals: a copy not yet used again ties with its original.
    path, ini, default = max(pool, key=lambda item: _last_used(item[0]))
    return ProfileChoice(path, str(ini), tuple(item[0] for item in pool if item[0] != path), default, tuple(unreadable))


def find_profile() -> Path:
    """Return the Thunderbird profile to read; see locate_profile for the rules."""
    return locate_profile().path


def _mail_footprint(profile: Path) -> int:
    """How much mail the profile's top-level folders hold, from the same bounded look; kept for the process."""
    if profile not in _footprints:
        _footprints[profile] = sum(_folder_sizes(profile))
    return _footprints[profile]


@dataclass
class Folder:
    name: str  # human-readable, e.g. "mail.example.org/INBOX" or "Local Folders/Sent"
    path: Path  # absolute path to the mbox file
    size: int
    mtime: float
    # Whether Thunderbird writes read/starred changes into this folder's files.
    keeps_state: bool = False
    # Size and modification time of the folder's summary file, for an mbox of
    # an IMAP account: there the summary, not the mail file, says which
    # messages are deleted, read or starred, and which have no body yet.
    summary: tuple[int, float] | None = None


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


def mail_directories(profile: Path) -> tuple[list[Path], list[Path]]:
    """Where the profile keeps mail, present or not: ImapMail and Mail, and each account's own directory."""
    prefs = _readable_prefs(profile)
    servers = {parts[2] for parts in (key.split(".") for key in prefs)
               if len(parts) == 4 and parts[:2] == ["mail", "server"] and parts[3] in ("directory", "directory-rel")}
    accounts = []
    for server in sorted(servers):
        declared = _declared_directories(profile, prefs, server)
        # After a profile is moved the absolute entry can still name the old place: where
        # one entry is there, that is the account's directory, as _server_directory has it.
        accounts.extend(next(([candidate] for candidate in declared if is_directory(candidate)), declared))
    return [profile / "ImapMail", profile / "Mail"], accounts


def claimed_directories(profile: Path) -> list[Path]:
    """The directories discovery reads the profile's mail from, or would if they were there.

    The mail stores in use, and each account directory prefs.js names that is
    not there now (a volume that is not mounted) under a name no store in use
    has. A directory discovery leaves out because its name is taken is not
    the profile's, there or not.
    """
    stores = mail_stores(profile)
    names = {prefix for _, prefix in stores[2:]}
    for root, _ in stores[:2]:
        names.update(entry.name for entry in _entries(root, _ENTRIES_SCANNED))
    return [root for root, _ in stores] + [
        directory for directory in mail_directories(profile)[1]
        if not is_directory(directory) and urllib.parse.unquote(directory.name) not in names]


def is_directory(path: Path, *, with_content: bool = False) -> bool:
    """Whether a directory is there, and on request holds anything at all.

    One that cannot be looked at (no permission, a dead mount) is not there.
    """
    try:
        return path.is_dir() and (not with_content or any(path.iterdir()))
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


def account_types(profile: Path, prefs: dict) -> dict[Path, set]:
    """Each account's mail directory, and the types of the accounts that keep their mail in it."""
    types: dict[Path, set] = {}
    # Only mail.server.<id>.<name>: a longer key such as mail.server.<id>.auth.type
    # is another preference, and says nothing about the account's type.
    servers = {parts[2] for parts in (key.split(".") for key in prefs)
               if len(parts) == 4 and parts[:2] == ["mail", "server"]
               and parts[3] in ("type", "directory", "directory-rel")}
    for server in sorted(servers, key=_server_order):
        directory = _server_directory(profile, prefs, server)
        if directory is not None:
            kind = prefs.get(f"mail.server.{server}.type")
            # Two accounts can share a directory. A type that is missing or not a string is None.
            types.setdefault(directory, set()).add(kind if isinstance(kind, str) else None)
    return types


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
    from .maildir import MaildirFolder, discover, is_maildir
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
    types, known = account_types(profile, prefs), {}
    for folder in folders if types else ():
        parent = folder.path.parent
        if parent not in known:
            try:
                resolved = parent.resolve()
            except (OSError, RuntimeError):
                known[parent] = {None}
            else:
                # The nearest account directory above the folder decides.
                known[parent] = next((types[above] for above in (resolved, *resolved.parents) if above in types), {None})
        # Shared by two accounts, a directory is trusted only for what holds for both.
        folder.keeps_state = known[parent] <= _STATE_IN_FILES
        if known[parent] == {"imap"} and not isinstance(folder, MaildirFolder):
            try:
                summary = os.stat(str(folder.path) + ".msf")
            except OSError:
                continue  # Gone since the directory was listed: the folder has none.
            folder.summary = (summary.st_size, summary.st_mtime)
    folders.sort(key=lambda f: f.name.lower())
    return folders


# Thunderbird's folder cache holds a few hundred bytes per folder.
MAX_FOLDER_CACHE_BYTES = 32 * 1024 * 1024


def thunderbird_counts(profile: Path) -> tuple[dict[str, dict], float | None]:
    """Thunderbird's own count of each folder's messages, by mail file path, and when it was saved.

    folderCache.json in the profile keeps, per folder summary (``<file>.msf``),
    ``totalMsgs``, the messages in Thunderbird's folder database, and
    ``expungedBytes``, the size of deleted or moved messages that wait in the
    mail file for compaction (nsMsgDBFolder::WriteToFolderCacheElem).
    Thunderbird saves it about a minute after a change and when it exits, so
    the counts are those of the file's modification time, returned second.
    It is the one place that says how many messages a folder has without
    parsing the Mork summary files. Nothing is returned for a profile without
    the file or with one that is not as expected: it is a cache, not a
    contract, and Thunderbird's planned global database does away with it.
    """
    cache, saved = _folder_cache(profile)
    counts = {}
    for key, entry in cache.items():
        total, waiting = entry.get("totalMsgs"), entry.get("expungedBytes", 0)
        # Thunderbird writes -1 for a count it has not established yet.
        if type(total) is int and total >= 0:
            counts[os.path.normcase(key[:-4])] = {
                "messages": total, "awaiting_compaction_bytes": waiting if type(waiting) is int and waiting > 0 else 0}
    return counts, saved


def folder_flags(profile: Path) -> dict[str, int]:
    """Each folder's nsMsgFolderFlags as folderCache.json keeps them, by mail file path; none without the file."""
    return {os.path.normcase(key[:-4]): entry["flags"] for key, entry in _folder_cache(profile)[0].items()
            if type(entry.get("flags")) is int and 0 <= entry["flags"] < 1 << 32}


def _folder_cache(profile: Path) -> tuple[dict[str, dict], float | None]:
    """folderCache.json's entries of folder summaries (``<file>.msf``), and when it was saved."""
    path = profile / "folderCache.json"
    try:
        with open_regular(path) as stream:
            saved = os.fstat(stream.fileno()).st_mtime
            raw = stream.read(MAX_FOLDER_CACHE_BYTES + 1)
        cache = json.loads(raw) if len(raw) <= MAX_FOLDER_CACHE_BYTES else None
    except (OSError, ValueError, RecursionError, MemoryError):
        # Optional, and written by another program: unreadable, malformed or
        # nested past what the parser takes, it is as if it were not there.
        return {}, None
    return {key: entry for key, entry in cache.items() if key.endswith(".msf") and isinstance(entry, dict)
            } if isinstance(cache, dict) else {}, saved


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
