"""One-time, terminal-only copy of Thunderbird's saved passwords into the system keyring.

Never register this as an MCP tool: it decrypts the user's saved logins. Passwords are
stored under the same keyring keys ``tbmail password-set`` uses and are never returned,
printed or logged. OAuth refresh tokens are deliberately left alone.

Origins matched, from comm-central (read at tip, December 2026):
- IMAP: ``mailnews/base/src/MsgPasswordAuthModule.sys.mjs`` looks up
  ``localStoreType + "://" + hostname`` as both origin and httpRealm and takes the
  login whose username is exactly the server's (``nsImapIncomingServer`` store type
  is ``imap``). No port and no username in the origin.
- SMTP: ``mailnews/compose/src/SmtpServer.sys.mjs`` ``_getPasswordWithoutUI`` uses
  ``smtp://<hostname>`` (IPv6 in brackets) as origin and httpRealm, exact username.
- CalDAV: ``calendar/base/modules/utils/calAuthUtils.sys.mjs`` saves with origin
  ``channel.URI.prePath`` (scheme://host, port only when not the scheme default) and
  httpRealm set to the server's challenge realm, which prefs do not record; the
  username is the calendar's ``username`` property.
- OAuth: ``mailnews/base/src/OAuth2Module.sys.mjs`` stores refresh tokens under
  ``oauth://<issuer>``; those are counted and skipped.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import json
import os
import shutil
import stat
import signal
import string
import sys
import tempfile
from pathlib import Path

import keyring

from . import bridge, caldav, calendars, outgoing
from .profile import find_profile

_NSS_INIT_READONLY, _NSS_INIT_NOMODDB, _NSS_INIT_NOROOTINIT = 0x1, 0x4, 0x10
_MIB = 1024 * 1024
_LIMITS = {"logins.json": 16 * _MIB, "key4.db": 64 * _MIB, "cert9.db": 64 * _MIB}
_PACKAGE_HINT = "install the NSS library (Debian/Ubuntu: libnss3; Fedora/Arch/openSUSE: nss)"
# Thunderbird's nsMsgAuthMethod: 3 passwordCleartext, 4 passwordEncrypted; unset means its default, 3.
_PASSWORD_METHODS = {"None", "3", "4"}
_ALREADY = "already in the keyring; use --force to overwrite"


# Unicode case folding would merge distinct IDNA hosts (straße and strasse); ASCII never does.
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _lower(text: str) -> str:
    return text.translate(_ASCII_LOWER)


class _SECItem(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint), ("data", ctypes.c_void_p), ("len", ctypes.c_uint)]


def load_nss() -> ctypes.CDLL:
    """The system NSS library with the few functions used here declared."""
    if not sys.platform.startswith("linux"):
        raise RuntimeError("Importing Thunderbird passwords is not supported on this platform yet; "
                           "use tbmail password-set")
    # Thunderbird's bundled libnss3 needs its own private copies of the NSS/NSPR
    # libraries loaded first, so only the system library is used.
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("nss3") or "libnss3.so")
    except OSError:
        raise RuntimeError(f"The NSS library (libnss3) was not found; {_PACKAGE_HINT}") from None
    pointer, item = ctypes.c_void_p, ctypes.POINTER(_SECItem)
    for name, restype, argtypes in (
            ("NSS_IsInitialized", ctypes.c_int, []),
            ("NSS_InitContext", pointer, [ctypes.c_char_p] * 4 + [pointer, ctypes.c_uint]),
            ("NSS_ShutdownContext", ctypes.c_int, [pointer]),
            ("PK11_GetInternalKeySlot", pointer, []),
            ("PK11_FreeSlot", None, [pointer]),
            ("PK11_NeedLogin", ctypes.c_int, [pointer]),
            ("PK11_NeedUserInit", ctypes.c_int, [pointer]),
            ("PK11_CheckUserPassword", ctypes.c_int, [pointer, ctypes.c_char_p]),
            ("PK11SDR_Decrypt", ctypes.c_int, [item, item, pointer]),
            ("SECITEM_ZfreeItem", None, [item, ctypes.c_int])):
        try:
            function = getattr(lib, name)
        except AttributeError:
            raise RuntimeError(f"The system NSS library lacks {name}; {_PACKAGE_HINT}") from None
        function.restype, function.argtypes = restype, argtypes
    return lib


class _SavedLogins:
    """Thunderbird's login store, read from a private copy that is deleted on exit.

    The live key database is never opened: Thunderbird may be running, and a copy
    cannot be disturbed by it or disturb it.
    """

    def __init__(self, profile: Path):
        self.profile, self.directory, self.context, self.lib = profile, None, None, None
        self.handlers, self.closing, self.pending = {}, False, None
        self.shutdown_failed = False

    def _terminate(self, number, frame):
        # Unwind through __exit__ so the copy of the key database is deleted.
        if self.closing:
            self.pending = number
            return
        raise SystemExit(128 + number)

    def __enter__(self):
        try:
            for number in (signal.SIGTERM, signal.SIGHUP):
                self.handlers[number] = signal.signal(number, self._terminate)
            self._open()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def _open(self):
        self.lib = load_nss()
        # The internal key slot is process-wide: with NSS already open, the slot checked and
        # used would be another database's, not this copy's.
        if self.lib.NSS_IsInitialized():
            raise RuntimeError("NSS is already initialised in this process; run tbmail password-import on its own")
        base = next((path for path in bridge.runtime_bases() if bridge._private_base(path)), None)
        if base is None:
            # TMPDIR may be shared, persistent or on a network mount; the copy can decrypt every saved password.
            raise RuntimeError("Importing needs a private per-user runtime directory for its temporary copy "
                               "($XDG_RUNTIME_DIR or /run/user/<uid>, owned by you and closed to others); "
                               "none was found. Use tbmail password-set instead.")
        self.directory = Path(tempfile.mkdtemp(prefix="tbmail-logins-", dir=base))
        for name, limit in _LIMITS.items():
            self._copy(name, limit)
        try:
            data = json.loads((self.directory / "logins.json").read_bytes().decode("utf-8"))
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("logins"), list):
            raise RuntimeError("Thunderbird's logins.json is not a readable login store")
        self.logins = [login for login in data["logins"] if isinstance(login, dict)]
        self.context = self.lib.NSS_InitContext(f"sql:{self.directory}".encode(), b"", b"", b"", None,
                                                _NSS_INIT_READONLY | _NSS_INIT_NOMODDB | _NSS_INIT_NOROOTINIT)
        if not self.context:
            raise RuntimeError("NSS could not open the copy of Thunderbird's key database")
        slot = self.lib.PK11_GetInternalKeySlot()
        if not slot:
            raise RuntimeError("NSS could not open the copy of Thunderbird's key database")
        try:
            if self.lib.PK11_NeedUserInit(slot):
                raise RuntimeError("Thunderbird's key database has never been initialised, so it holds no saved "
                                   "passwords; nothing imported")
            # An empty password succeeds only when no primary password is set; NSS
            # has no prompt callback here, so nothing is ever asked for.
            locked = self.lib.PK11_NeedLogin(slot) and self.lib.PK11_CheckUserPassword(slot, b"") != 0
        finally:
            self.lib.PK11_FreeSlot(slot)
        if locked:
            raise RuntimeError("This Thunderbird profile has a primary password; importing its saved passwords "
                               "is not supported. Use tbmail password-set for each account instead.")

    def _copy(self, name: str, limit: int) -> None:
        # No symlink, FIFO or device: it could point outside the profile or block forever.
        try:
            descriptor = os.open(self.profile / name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except FileNotFoundError:
            hint = " (profiles older than Thunderbird 58 use key3.db, which is not supported)" \
                if name == "key4.db" and (self.profile / "key3.db").is_file() else ""
            raise RuntimeError(f"The Thunderbird profile has no {name}; nothing to import{hint}") from None
        except OSError:
            raise RuntimeError(f"The profile's {name} is not a regular file; nothing imported") from None
        with os.fdopen(descriptor, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise RuntimeError(f"The profile's {name} is not a regular file; nothing imported")
            with os.fdopen(os.open(self.directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as copy:
                copied = 0
                while chunk := source.read(_MIB):
                    copied += len(chunk)
                    if copied > limit:
                        raise RuntimeError(f"The profile's {name} is larger than {limit // _MIB} MiB; nothing imported")
                    copy.write(chunk)

    def __exit__(self, *exc):
        self.closing = True
        if self.context:
            self.shutdown_failed = self.lib.NSS_ShutdownContext(self.context) != 0
            self.context = None
        if self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None
        for number, handler in self.handlers.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        self.handlers, self.closing = {}, False
        if self.pending is not None:
            raise SystemExit(128 + self.pending)

    def decrypt(self, encoded) -> str:
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise RuntimeError("A saved login is not in Thunderbird's encrypted format") from None
        source, result = _SECItem(0, ctypes.cast(ctypes.c_char_p(raw), ctypes.c_void_p), len(raw)), _SECItem()
        if self.lib.PK11SDR_Decrypt(ctypes.byref(source), ctypes.byref(result), None) != 0:
            raise RuntimeError("A saved login could not be decrypted with this profile's key database")
        try:
            return ctypes.string_at(result.data, result.len).decode("utf-8")
        except UnicodeDecodeError:
            raise RuntimeError("A saved login is not valid text") from None
        finally:
            self.lib.SECITEM_ZfreeItem(ctypes.byref(result), 0)

    def matching(self, origin: str, username: str, realm: str | None) -> list[dict]:
        """HTTP-auth logins for exactly this origin and username; realm None accepts any one realm."""
        found, unreadable = [], False
        for login in self.logins:
            # A formSubmitURL, even an empty one, marks a web form login, not HTTP auth.
            hostname, stored_realm = login.get("hostname"), login.get("httpRealm")
            if not isinstance(hostname, str) or _lower(hostname) != _lower(origin) \
                    or login.get("formSubmitURL") is not None:
                continue
            if not isinstance(stored_realm, str) or not stored_realm \
                    or (realm is not None and _lower(stored_realm) != _lower(realm)):
                continue
            try:
                if login.get("encType") != 1:
                    raise RuntimeError("not encrypted with the key database")
                if self.decrypt(login.get("encryptedUsername")) == username:
                    found.append(login)
            except RuntimeError:
                unreadable = True
        # Thunderbird's login manager skips logins it cannot decrypt, so a readable match is the one
        # it uses; without one, an unreadable login on this origin may be the one asked for.
        if unreadable and not found:
            raise RuntimeError("A saved login for this server could not be decrypted and no other matches; "
                               "use tbmail password-set")
        return found


def _bracketed(host: str) -> str:
    return f"[{host}]" if ":" in host and not (host.startswith("[") and host.endswith("]")) else host


def _mail_targets(account: str | None, protocols: list[str]) -> list[dict]:
    if account is not None:
        configs = [outgoing.account_config(account)]
    else:
        configs = outgoing.list_accounts()["accounts"]
    targets = []
    for config in configs:
        for protocol in protocols:
            entry = {"account_id": config["account_id"], "protocol": protocol}
            if config.get("error"):
                targets.append({**entry, "problem": config["error"]})
            elif config.get(f"{protocol}_auth") == "oauth2":
                targets.append({**entry, "problem": "uses OAuth; tokens are not imported (use tbmail auth-login)"})
            elif {f"{protocol.upper()}_{name}" for name in ("HOST", "USER", "PORT")} \
                    & set(config["settings_not_from_profile"]):
                # Thunderbird's login has no port and names its own server and user; keyed to a
                # different endpoint it would send this password somewhere Thunderbird never did.
                targets.append({**entry, "problem": "server, user or port is not Thunderbird's own setting "
                                                    "(TB_* override or missing); use tbmail password-set"})
            elif str(config.get(f"{protocol}_auth_method")) not in _PASSWORD_METHODS:
                targets.append({**entry, "problem": "Thunderbird does not use a password for this server "
                                                    f"(authMethod {config[f'{protocol}_auth_method']}); "
                                                    "use tbmail password-set if it needs one"})
            elif not config[f"{protocol}_host"] or not config[f"{protocol}_user"]:
                targets.append({**entry, "problem": "no server or username configured"})
            else:
                host = config[f"{protocol}_host"]
                origin = f"imap://{host}" if protocol == "imap" else f"smtp://{_bracketed(host)}"
                targets.append({**entry, "origin": origin, "realm": origin, "username": config[f"{protocol}_user"],
                                "service": config[f"{protocol}_keyring_service"],
                                "key": outgoing.credential_key(config, protocol),
                                "store": lambda secret, config=config, protocol=protocol:
                                    outgoing.store_password(config, protocol, secret)})
    return targets


def _caldav_targets(calendar: str | None) -> list[dict]:
    prefs = outgoing._prefs()
    if calendar is not None:
        entries = [caldav._entry(calendar, prefs)]
    else:
        entries = [item for item in calendars._registry(prefs) if item["type"] == "caldav"]
    targets = []
    for item in entries:
        entry = {"calendar_id": item["id"], "protocol": "caldav"}
        try:
            target = caldav._endpoint(item, prefs)
        except ValueError as error:
            targets.append({**entry, "problem": str(error)})
            continue
        default_port = 443 if target["scheme"] == "https" else 80
        port = "" if target["port"] == default_port else f":{target['port']}"
        targets.append({**entry, "origin": f"{target['scheme']}://{_bracketed(target['host'])}{port}", "realm": None,
                        "username": target["username"], "service": caldav.KEYRING_SERVICE,
                        "key": caldav._credential_key(target),
                        "store": lambda secret, calendar_id=item["id"]: caldav.store_password(calendar_id, secret)})
    return targets


def _import_one(saved: _SavedLogins, target: dict, entry: dict, present: bool, dry_run: bool) -> None:
    found = saved.matching(target["origin"], target["username"], target["realm"])
    if not found:
        entry.update(status="not_found", reason=f"no saved password for {target['username']} at {target['origin']}")
        return
    if len(found) > 1:
        realms = ", ".join(f'"{login["httpRealm"]}"' for login in found)
        entry.update(status="not_found", reason=f"several saved passwords match (realms {realms}); use tbmail password-set")
        return
    # The CalDAV realm is not in prefs, so show the user which saved login is used.
    if target["realm"] is None:
        entry["realm"] = found[0]["httpRealm"]
    if dry_run:
        entry.update(status="would_import")
        return
    # Decrypted straight into the keyring call so no name holds the password.
    target["store"](saved.decrypt(found[0].get("encryptedPassword")))
    entry.update(status="imported", overwrote=present)


def import_passwords(account: str | None = None, protocol: str | None = None, calendar: str | None = None,
                     dry_run: bool = False, force: bool = False) -> dict:
    """Copy matching saved passwords into the keyring; the result never contains one."""
    if calendar is not None and (account is not None or protocol not in (None, "caldav")):
        raise ValueError("--calendar selects a CalDAV calendar; do not combine it with --account or a mail protocol")
    if account is not None and protocol == "caldav":
        raise ValueError("Select a CalDAV calendar with --calendar, not --account")
    mail = [item for item in ("imap", "smtp") if protocol in (None, item)] if calendar is None else []
    targets = _mail_targets(account, mail) if mail else []
    if protocol in (None, "caldav") and account is None:
        targets += _caldav_targets(calendar)
    entries, pending, oauth, warning = [], [], 0, None
    # The keyring is asked first, so an unlock prompt never waits while the copy exists.
    for target in targets:
        entry = {key: target[key] for key in ("account_id", "calendar_id", "protocol") if key in target}
        entries.append(entry)
        if "problem" in target:
            entry.update(status="skipped", reason=target["problem"])
            continue
        try:
            present = keyring.get_password(target["service"], target["key"]) is not None
        except Exception as exc:
            raise RuntimeError(f"Cannot access the system keyring ({type(exc).__name__})") from None
        if present and not force:
            entry.update(status="skipped", reason=_ALREADY)
        else:
            pending.append((target, entry, present))
    if pending:
        with _SavedLogins(find_profile()) as saved:
            oauth = sum(1 for login in saved.logins
                        if isinstance(login.get("hostname"), str) and _lower(login["hostname"]).startswith("oauth://"))
            for target, entry, present in pending:
                try:
                    _import_one(saved, target, entry, present, dry_run)
                except (RuntimeError, ValueError, LookupError) as error:
                    entry.update(status="error", reason=str(error))
        if saved.shutdown_failed:
            warning = "NSS did not shut down cleanly; the temporary copy was deleted. Run another import in a new process."
    counts = {}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    result = {"dry_run": dry_run, "entries": entries, "counts": counts, "oauth_logins_skipped": oauth}
    if warning:
        result["warning"] = warning
    if oauth:
        result["note"] = (f"{oauth} OAuth token login(s) in Thunderbird were not imported; "
                          "OAuth accounts enroll with tbmail auth-login.")
    return result
