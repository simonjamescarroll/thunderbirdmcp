"""Install user-scoped MCP entries and terminal commands without changing sessions.

The default invocation only previews changes. ``--apply`` writes private backups
before atomically updating individual files; unrelated client settings survive.
"""

from __future__ import annotations

import argparse
from collections.abc import MutableMapping
import copy
import datetime as dt
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import tempfile
from typing import Any

import tomlkit

from . import bridge as _bridge
from . import profile as _profile

CLIENTS = ("claude", "claude-desktop", "codex", "opencode", "agy", "gemini")
SERVER_NAME = "thunderbird"


def _json_clean(raw: str) -> str:
    """Blank JSONC comments/trailing commas while retaining character offsets."""
    chars = list(raw)
    i = 0
    quoted = False
    while i < len(chars):
        char = chars[i]
        if quoted:
            if char == "\\":
                i += 2
                continue
            if char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif raw[i:i + 2] == "//":
            end = raw.find("\n", i)
            end = len(raw) if end < 0 else end
            chars[i:end] = " " * (end - i)
            i = end
            continue
        elif raw[i:i + 2] == "/*":
            end = raw.find("*/", i + 2)
            if end < 0:
                raise ValueError("Unterminated JSONC comment")
            end += 2
            chars[i:end] = ["\n" if c == "\n" else " " for c in raw[i:end]]
            i = end
            continue
        i += 1
    quoted = False
    i = 0
    while i < len(chars):
        if quoted:
            if chars[i] == "\\":
                i += 2
                continue
            if chars[i] == '"':
                quoted = False
        elif chars[i] == '"':
            quoted = True
        elif chars[i] == ",":
            nxt = i + 1
            while nxt < len(chars) and chars[nxt].isspace():
                nxt += 1
            if nxt < len(chars) and chars[nxt] in "}]":
                chars[i] = " "
        i += 1
    return "".join(chars)


def _json_load(raw: str) -> dict:
    value = json.loads(_json_clean(raw))
    if not isinstance(value, dict):
        raise ValueError("Client configuration must be a JSON object")
    return value


def _json_set(raw: str, keys: tuple[str, ...], value: Any) -> str:
    """Replace one nested value, preserving every unrelated byte and comment."""
    clean = _json_clean(raw)
    decoder = json.JSONDecoder()

    def skip(pos: int) -> int:
        while pos < len(clean) and clean[pos].isspace():
            pos += 1
        return pos

    def edit(start: int, remaining: tuple[str, ...]) -> str:
        if clean[start] != "{":
            raise ValueError("MCP configuration section must be an object")
        pos = skip(start + 1)
        has_members = clean[pos] != "}"
        while clean[pos] != "}":
            key, key_end = decoder.raw_decode(clean, pos)
            value_start = skip(skip(key_end) + 1)  # skip the colon
            _, value_end = decoder.raw_decode(clean, value_start)
            if key == remaining[0]:
                if len(remaining) > 1:
                    return edit(value_start, remaining[1:])
                replacement = json.dumps(value, ensure_ascii=False, indent=2)
                return raw[:value_start] + replacement + raw[value_end:]
            pos = skip(value_end)
            if clean[pos] == ",":
                pos = skip(pos + 1)
        nested = value
        for key in reversed(remaining[1:]):
            nested = {key: nested}
        insertion = "\n  " + json.dumps(remaining[0]) + ": "
        insertion += json.dumps(nested, ensure_ascii=False, indent=2)
        insertion += "," if has_members else "\n"
        return raw[:start + 1] + insertion + raw[start + 1:]

    result = edit(skip(0), keys)
    _json_load(result)
    return result


def _entrypoint_program(module: str, project: Path) -> str:
    # Import from the project without cd: callers' attachment paths stay relative
    # to their terminal. Avoid uv startup and dependence on a client's PATH.
    return (
        "import runpy,sys; "
        f"sys.path.insert(0, {str(project)!r}); "
        "from thunderbird_mcp.runtime import configure_session_environment; "
        "configure_session_environment(); "
        f"runpy.run_module({module!r}, run_name='__main__')"
    )


def _launcher(python: Path, module: str, project: Path) -> str:
    return "#!/bin/sh\n# Managed by thunderbird-mcp-setup.\nexec " + shlex.quote(str(python)) + " -c " + shlex.quote(_entrypoint_program(module, project)) + ' "$@"\n'


def _windows_launcher(python: Path, script: Path) -> str:
    # Percent is expansion syntax even inside cmd.exe quotes. Disable delayed
    # expansion so literal ! in installation paths remains intact too. MCP
    # clients execute python.exe directly and do not traverse this shell shim.
    executable = str(python).replace("%", "%%")
    target = str(script).replace("%", "%%")
    return f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n"{executable}" "{target}" %*\r\n'


def _bin_dir(home: Path, use_env: bool) -> Path:
    if sys.platform != "win32":
        return home / ".local/bin"
    local = os.environ.get("LOCALAPPDATA") if use_env else None
    data = Path(local).expanduser() if local and Path(local).expanduser().is_absolute() else home / "AppData/Local"
    return data / "thunderbird-mcp/bin"


def _read(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ValueError(f"Refusing to replace symlink: {path}")
    return path.read_bytes() if path.exists() else None


def _installed_entrypoint(path: Path, python: Path, module: str) -> bool:
    """Recognize uv-tool/pipx links to this environment without replacing them."""
    if not path.is_symlink():
        return False
    expected = python.parent / path.name
    try:
        if expected.is_symlink() or not expected.is_file() or not os.access(expected, os.X_OK):
            return False
        if path.resolve(strict=True) != expected.resolve(strict=True):
            return False
        return any(line.strip() == f"from {module} import main" for line in expected.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError, RuntimeError):
        return False


def _claude_desktop_dir(home: Path, use_env: bool) -> Path:
    env = os.environ if use_env else {}
    if sys.platform == "darwin":
        return home / "Library/Application Support/Claude"
    if sys.platform == "win32":
        return Path(env.get("APPDATA", home / "AppData/Roaming")) / "Claude"
    return Path(env.get("XDG_CONFIG_HOME", home / ".config")) / "Claude"


def _detected(client: str, home: Path, use_env: bool) -> bool:
    # The desktop app has no command on PATH; its settings directory marks it.
    if client == "claude-desktop":
        return _claude_desktop_dir(home, use_env).is_dir()
    return bool(shutil.which(client))


def _client_path(client: str, home: Path, use_env: bool) -> Path:
    env = os.environ if use_env else {}
    if client == "claude-desktop":
        return _claude_desktop_dir(home, use_env) / "claude_desktop_config.json"
    if client == "claude":
        override = env.get("CLAUDE_CONFIG_DIR")
        return Path(override) / ".claude.json" if override else home / ".claude.json"
    if client == "codex":
        return Path(env.get("CODEX_HOME", home / ".codex")) / "config.toml"
    if client == "opencode":
        root = Path(env.get("XDG_CONFIG_HOME", home / ".config")) / "opencode"
        jsonc = root / "opencode.jsonc"
        return jsonc if jsonc.exists() else root / "opencode.json"
    if client == "agy":
        return home / ".gemini/config/mcp_config.json"
    return home / ".gemini/settings.json"


def _client_update(client: str, raw: str, command: str, args: list[str] | None = None) -> tuple[str, list[str]]:
    notes: list[str] = []
    args = list(args or [])
    if client == "codex":
        doc = tomlkit.parse(raw)
        servers = doc.setdefault("mcp_servers", tomlkit.table())
        if not isinstance(servers, MutableMapping):
            raise ValueError("mcp_servers must be a TOML table")
        entry = servers.setdefault(SERVER_NAME, tomlkit.table())
        if not isinstance(entry, MutableMapping):
            raise ValueError("thunderbird MCP entry must be a TOML table")
        for name in ("url", "bearer_token_env_var", "http_headers", "env_http_headers", "oauth"):
            entry.pop(name, None)
        entry["command"] = command
        entry["args"] = args
        entry["enabled"] = True
        entry["startup_timeout_sec"] = 30
        entry["tool_timeout_sec"] = 180
        return tomlkit.dumps(doc), notes
    doc = _json_load(raw or "{}\n")
    group = "mcp" if client == "opencode" else "mcpServers"
    servers = doc.get(group, {})
    if not isinstance(servers, dict):
        raise ValueError(f"{group} must be an object")
    entry = copy.deepcopy(servers.get(SERVER_NAME, {}))
    if not isinstance(entry, dict):
        raise ValueError("thunderbird MCP entry must be an object")
    for name in ("url", "serverUrl", "httpUrl", "headers", "oauth"):
        entry.pop(name, None)
    if client == "opencode":
        entry.update(type="local", command=[command, *args], enabled=True, timeout=180000)
        entry.pop("args", None)
    else:
        entry.update(command=command, args=args)
        if client == "claude":
            entry["type"] = "stdio"
        else:
            entry.pop("type", None)
        if "disabled" in entry:
            entry["disabled"] = False
    if client == "claude":
        for project, options in doc.get("projects", {}).items():
            if SERVER_NAME in options.get("mcpServers", {}):
                notes.append(f"Claude project entry overrides user configuration: {project}")
            if SERVER_NAME in options.get("disabledMcpServers", []):
                notes.append(f"Thunderbird is disabled in Claude project: {project}")
    if servers.get(SERVER_NAME) == entry:
        return raw, notes
    return _json_set(raw or "{}\n", (group, SERVER_NAME), entry), notes


def build_plan(
    *, project: Path | None = None, home: Path | None = None,
    clients: list[str] | None = None, python: Path | None = None,
    bridge: str | None = None, ordinary: bool = True,
) -> dict:
    """Return a serializable plan, including original bytes for change detection.

    ``report`` is safe to print; ``changes`` contains private config contents and
    must never be printed or logged. ``bridge`` adds or removes the add-on
    bridge's native-messaging files; ``ordinary=False`` leaves out the commands
    and client configurations, so that a bridge change touches nothing else.
    """
    windows = sys.platform == "win32"
    explicit_project = project is not None
    project = (project or Path(__file__).resolve().parent.parent).expanduser().absolute()
    use_env = home is None
    home = (home or Path.home()).expanduser().absolute()
    checkout_python = project / (".venv/Scripts/python.exe" if windows else ".venv/bin/python")
    if python is None:
        # A wheel/pipx installation has no checkout-local .venv. Its running
        # interpreter already contains this package and all its dependencies.
        python = checkout_python if checkout_python.is_file() or explicit_project else Path(sys.executable)
    python = python.expanduser().absolute()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError(f"Python environment is missing: {python}. Run uv sync in {project} first.")
    if not (project / "thunderbird_mcp/server.py").is_file():
        raise ValueError(f"Thunderbird MCP source was not found in {project}")
    if not ordinary:
        clients = []
    if clients is None:
        clients = [client for client in CLIENTS if _detected(client, home, use_env)]
    unknown = sorted(set(clients) - set(CLIENTS))
    if unknown:
        raise ValueError("Unknown clients: " + ", ".join(unknown))
    bin_dir = _bin_dir(home, use_env)
    command = str(python) if windows else str(bin_dir / "thunderbird-mcp")
    command_args = [str(bin_dir / "thunderbird-mcp.py")] if windows else []
    report: dict[str, Any] = {"project": str(project), "python": str(python), "clients": [], "files": [], "notes": []}
    changes: list[dict] = []

    def add(path: Path, content: str, mode: int, kind: str) -> None:
        before = _read(path)
        after = content.encode("utf-8")
        changed = before != after or (not windows and path.exists() and stat.S_IMODE(path.stat().st_mode) != mode)
        report["files"].append({"path": str(path), "kind": kind, "changed": changed})
        if changed:
            changes.append({"path": str(path), "before": before, "after": after, "mode": mode})

    commands = (("thunderbird-mcp", "thunderbird_mcp.server"), ("tbmail", "thunderbird_mcp.cli"),
                ("thunderbird-mail", "thunderbird_mcp.cli"), ("thunderbird-mcp-setup", "thunderbird_mcp.setup"),
                ("thunderbird-mcp-service", "thunderbird_mcp.service"), ("thunderbird-mcp-http", "thunderbird_mcp.remote"))
    for name, module in commands if ordinary else ():
        if windows:
            script = bin_dir / (name + ".py")
            add(script, "# Managed by thunderbird-mcp-setup.\n" + _entrypoint_program(module, project) + "\n", 0o600, "command")
            add(bin_dir / (name + ".cmd"), _windows_launcher(python, script), 0o755, "command")
            continue
        path = bin_dir / name
        if _installed_entrypoint(path, python, module):
            report["files"].append({"path": str(path), "kind": "command", "changed": False, "preserved_entrypoint": True})
        else:
            add(path, _launcher(python, module, project), 0o755, "command")
    if bridge not in (None, "install", "remove"):
        raise ValueError("bridge must be install or remove")
    if bridge:
        # The add-on bridge is optional: Thunderbird starts this launcher through
        # the native-messaging manifest only when the project's add-on asks.
        if sys.platform != "linux":
            raise ValueError("The add-on bridge setup is implemented and verified on Linux only; "
                             "see docs/bridge.md for the state of other systems.")
        host = bin_dir / "thunderbird-mcp-bridge-host"
        manifest = home / ".mozilla/native-messaging-hosts" / (_bridge.HOST_NAME + ".json")
        if bridge == "install":
            add(host, _launcher(python, "thunderbird_mcp.bridge_host", project), 0o755, "bridge-host")
            add(manifest, json.dumps({
                "name": _bridge.HOST_NAME,
                "description": "thunderbird-mcp add-on bridge host",
                "path": str(host), "type": "stdio",
                "allowed_extensions": [_bridge.ADDON_ID],
            }, indent=2) + "\n", 0o600, "native-messaging-manifest")
            guide = "https://github.com/simonjamescarroll/thunderbirdmcp/blob/main/docs/bridge.md"
            # The add-on is in a source checkout only, never in an installed wheel.
            addon = project / "addon" if (project / "addon").is_dir() else (
                "the addon/ directory of a source checkout (it is not part of the installed package)")
            report["notes"].append(
                f"Bridge: install the add-on from {addon} in Thunderbird and add the bridge "
                f"toolset (TB_MCP_TOOLSETS=core,bridge). See {guide}.")
            for build, directory in (("Snap", home / "snap/thunderbird"),
                                     ("Flatpak", home / ".var/app/org.mozilla.Thunderbird")):
                if directory.is_dir():
                    report["notes"].append(
                        f"Bridge: {directory} belongs to a {build} build of Thunderbird. Snap and Flatpak builds "
                        "are confined and are not expected to find or start this native-messaging host; the "
                        "bridge has not been made to work with them. Everything else works without the bridge.")
        else:
            for path, kind in ((manifest, "native-messaging-manifest"), (host, "bridge-host")):
                before = _read(path)
                report["files"].append({"path": str(path), "kind": kind, "changed": before is not None,
                                        "remove": True})
                if before is not None:
                    changes.append({"path": str(path), "before": before, "after": None, "mode": None})
            report["notes"].append("Bridge: also remove the add-on in Thunderbird's Add-ons Manager.")
    for client in dict.fromkeys(clients):
        path = _client_path(client, home, use_env)
        before = _read(path)
        raw = before.decode("utf-8") if before is not None else ("" if client == "codex" else "{}\n")
        result, notes = _client_update(client, raw, command, command_args)
        add(path, result, 0o600, "client")
        report["clients"].append({"name": client, "path": str(path), "installed": _detected(client, home, use_env)})
        report["notes"].extend(notes)
        if client == "claude-desktop":
            report["notes"].append("Quit and reopen Claude Desktop to load Thunderbird.")
    if ordinary:
        # The commands and the server look the profile up themselves on every
        # run; it is shown here so that a missing or unexpected one is noticed
        # at install time. An alternate home is searched without the environment.
        environment = os.environ if use_env else {}
        try:
            choice = _profile.locate_profile(home, environment)
        except FileNotFoundError as error:
            report["profile"] = {"error": str(error)}
        else:
            report["profile"] = {"path": str(choice.path), "source": choice.source}
            if choice.note():
                report["profile"]["note"] = choice.note()
            if environment.get("TB_PROFILE") and clients:
                report["notes"].append(
                    "TB_PROFILE is set in this shell. An MCP client starts the server with its own environment: "
                    "if it does not pass TB_PROFILE on, add it to the thunderbird server's environment in that "
                    "client's configuration (see docs/installation.md).")
        if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
            report["notes"].append(f"Add {bin_dir} to PATH to run tbmail by name; MCP uses an absolute command.")
        report["notes"].append("Reconnect or reload MCP in an existing agent session after setup; restart it if the client cannot reload. Use tbmail immediately from shell tools. See https://github.com/simonjamescarroll/thunderbirdmcp#reload-an-existing-session.")
        from . import search  # Imported late: setup's other paths need neither numpy nor the index.
        report["notes"].append(
            "Search by meaning is not set up by this command: run `tbmail reindex --embeddings` once. Its first "
            f"run downloads the embedding model ({search.MODEL_DOWNLOAD}) to {search.model_cache_dir()} and can take "
            "a few minutes; until then search compares words only.")
    report["change_count"] = len(changes)
    return {"report": report, "changes": changes}


def apply_plan(plan: dict) -> dict:
    """Write reviewed changes, refusing stale inputs and retaining private backups."""
    # Preflight all files before any write; each file is checked again at commit.
    for change in plan["changes"]:
        path = Path(change["path"])
        if _read(path) != change["before"]:
            raise RuntimeError(f"Configuration changed since planning: {path}; rerun setup.")
    report = copy.deepcopy(plan["report"])
    report["backups"] = []
    for change in plan["changes"]:
        path = Path(change["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        if _read(path) != change["before"]:
            raise RuntimeError(f"Configuration changed while applying: {path}; rerun setup.")
        if change["before"] is not None:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = path.with_name(path.name + ".thunderbird-backup-" + stamp)
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(change["before"])
            report["backups"].append(str(backup))
        if change["after"] is None:
            path.unlink()
            continue
        fd, temp = tempfile.mkstemp(prefix=".thunderbird-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(change["after"])
                stream.flush()
                os.fsync(stream.fileno())
                if os.name == "posix":
                    os.fchmod(stream.fileno(), change["mode"])
            if _read(path) != change["before"]:
                raise RuntimeError(f"Configuration changed while applying: {path}; rerun setup.")
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    report["applied"] = True
    return report


_INDEX_PROGRAM = """
import json, sys
sys.path.insert(0, sys.argv[1])
from thunderbird_mcp import index
try:
    stats = index.reindex(progress=lambda line: print("  " + line, file=sys.stderr, flush=True))
except (OSError, RuntimeError, ValueError) as error:
    print(json.dumps({"status": "skipped", "reason": str(error)}))
else:
    print(json.dumps({"status": "built", "folders_indexed": stats.folders_indexed,
                      "folders_unchanged": stats.folders_skipped,
                      "messages_added": stats.messages_added, "seconds": stats.seconds,
                      **index.kept_report(stats)}))
"""


def build_initial_index(python: Path, project: Path) -> dict:
    """Build or refresh the index at install time, where progress is visible and
    no MCP tool timeout applies. It runs with the registered interpreter and
    checkout so the server finds the same database. Unchanged folders are skipped."""
    import subprocess
    print("Indexing Thunderbird's downloaded mail for search (first run can take a few minutes)...",
          file=sys.stderr, flush=True)
    completed = subprocess.run([str(python), "-c", _INDEX_PROGRAM, str(project)],
                               stdout=subprocess.PIPE, text=True, check=False)
    try:
        result = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        result = {"status": "failed", "reason": f"indexer exited with code {completed.returncode}"}
    if result["status"] != "built":
        result["next"] = "Set TB_PROFILE to your Thunderbird profile folder if needed, then run tbmail reindex."
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Install commands and register selected clients (default: preview)")
    parser.add_argument("--clients", nargs="+", choices=(*CLIENTS, "none"), help="Clients to configure; defaults to installed CLIs")
    parser.add_argument("--home", type=Path, help="Alternate user home, useful for preview/testing")
    parser.add_argument("--project", type=Path, help="Optional source checkout; installed packages use their own interpreter")
    parser.add_argument("--python", type=Path, help="Override the selected Python interpreter")
    parser.add_argument("--no-index", action="store_true", help="Skip building the local search index after --apply")
    bridge = parser.add_mutually_exclusive_group()
    bridge.add_argument("--bridge", action="store_true",
                        help="Register only the optional Thunderbird add-on bridge (native-messaging host; see "
                             "docs/bridge.md). Commands, clients and the index are left alone unless --clients is given")
    bridge.add_argument("--remove-bridge", action="store_true",
                        help="Remove only the add-on bridge's native-messaging manifest and launcher")
    args = parser.parse_args(argv)
    if args.clients and "none" in args.clients and len(args.clients) > 1:
        parser.error("--clients none cannot be combined with client names")
    bridge_action = "install" if args.bridge else "remove" if args.remove_bridge else None
    # A bridge change does only that, unless ordinary setup is asked for as well.
    ordinary = bridge_action is None or args.clients is not None
    try:
        plan = build_plan(project=args.project, home=args.home, python=args.python, clients=[] if args.clients == ["none"] else args.clients,
                          bridge=bridge_action, ordinary=ordinary)
        report = apply_plan(plan) if args.apply else {**plan["report"], "applied": False}
        if args.apply and not args.no_index and ordinary:
            report["index"] = build_initial_index(Path(plan["report"]["python"]), Path(plan["report"]["project"]))
        print(json.dumps(report, indent=2, ensure_ascii=False))
        # The report is long JSON; a profile problem must not be missed in it.
        problem = report.get("profile", {})
        if problem.get("error"):
            print("Warning: " + problem["error"] + "\nThe commands and client entries above do not depend on the "
                  "profile; no mail can be read until it is found.", file=sys.stderr)
        elif problem.get("note"):
            print("Note: " + problem["note"], file=sys.stderr)
        # Likewise what the index build kept because its mail was not there.
        if report.get("index", {}).get("notice"):
            print("Note: " + report["index"]["notice"], file=sys.stderr)
        return 0
    except (ValueError, RuntimeError, OSError) as error:
        print(f"Setup failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
