#!/usr/bin/env python3
"""Head-to-head search benchmark: this project against TKasperczyk/thunderbird-mcp.

Both systems answer the same labelled queries over the synthetic mailbox from
h2h_corpus.py, each through its own MCP stdio interface, each asked for at most
K results, each with the most favourable single call its documented tools allow
(see ours_call and theirs_calls; every call is recorded in the results).

  h2h_corpus.py DIR                                  write the mailbox and queries
  h2h_benchmark.py ours --corpus DIR --out A.json    index, embed, query this project
  h2h_benchmark.py competitor --corpus DIR --xpi X --bridge B --out B.json
                                                     run the add-on in a throwaway,
                                                     network-less Thunderbird
  h2h_benchmark.py report --ours A.json --competitor B.json --out results.json
  h2h_benchmark.py ours --dev --corpus DIR --out D.json
                                                     the calibration queries, which
                                                     search thresholds are tuned on
  h2h_benchmark.py summary D.json                    this project's scores alone

Nothing here reads a real Thunderbird profile or a real mail index.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import platform
import queue
import random
import re
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import h2h_corpus as corpus  # noqa: E402  (next to this script, which is how it is run)

ADDON_ID = "thunderbird-mcp@tkasperczyk.dev"
WARM_UP_QUERY = "status update"
# Categories the add-on documents a feature for; the other three it cannot express.
SHARED = ("header", "phrase", "keywords", "state", "attachment_name")
# Words a keyword-literate agent leaves out of an all-words-must-match engine.
STOP_WORDS = set("""a an and are as at be by do for from has have i in into is it me my of on or our the their they
to was we what when which who with you your el la los las un una de del que en por para con se su me va es al lo
porque esta está""".split())
# Preferences for the throwaway profile. On Thunderbird 140.7.1esr side-loading the
# unsigned add-on needed only extensions.autoDisableScopes; the next three are set for
# builds or profiles that are stricter. The rest keep a fresh profile quiet.
THUNDERBIRD_PREFS = {
    "extensions.autoDisableScopes": 0,
    "extensions.enabledScopes": 15,
    "extensions.experiments.enabled": True,
    "xpinstall.signatures.required": False,
    "extensions.update.enabled": False,
    "extensions.update.autoUpdateDefault": False,
    "app.update.enabled": False,
    "app.update.auto": False,
    "toolkit.telemetry.reportingpolicy.firstRun": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "mail.shell.checkDefaultClient": False,
    "mailnews.start_page.enabled": False,
    "mail.provider.suppress_dialog_on_startup": True,
    "mail.spotlight.firstRunDone": True,
    "mail.winsearch.firstRunDone": True,
    "mail.rights.version": 1,
    # Gloda does not index while Thunderbird is in offline mode, so it runs "online"
    # inside a network namespace that has no route out; these keep it from switching.
    "offline.autoDetect": False,
    "network.manage-offline-status": False,
    "offline.startup_state": 0,
    "mail.startup.enabledMailCheckOnce": False,
    "mailnews.database.global.indexer.enabled": True,
    # Lets this script read Gloda's database while Thunderbird runs, to verify indexing.
    "storage.sqlite.exclusiveLock.enabled": False,
}

# ---------------------------------------------------------------- MCP over stdio


class Mcp:
    """The few lines of MCP a benchmark needs: initialize, then tools/call, over stdio."""

    def __init__(self, command: list[str], env: dict, log: Path):
        self.log = open(log, "ab")
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.log, env=env, cwd=tempfile.gettempdir())
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0
        self.server = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                  "clientInfo": {"name": "h2h-benchmark", "version": "1"}},
                                   timeout=120)["result"].get("serverInfo", {})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _send(self, message: dict):
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method: str, params: dict, timeout: float = 120) -> dict:
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                raise TimeoutError(f"No answer to {method} within {timeout} s") from None
            if line is None:
                raise RuntimeError(f"The MCP server exited during {method}")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("id") == self.next_id:
                return message

    def call(self, tool: str, arguments: dict, timeout: float = 120) -> tuple[object, float]:
        """Return (decoded result or {'error': ...}, seconds for the round trip)."""
        start = time.perf_counter()
        answer = self.request("tools/call", {"name": tool, "arguments": arguments}, timeout)
        seconds = time.perf_counter() - start
        if "error" in answer:
            return {"error": answer["error"].get("message", "error")}, seconds
        result = answer["result"]
        text = "".join(part.get("text", "") for part in result.get("content", []) if part.get("type") == "text")
        if result.get("isError"):
            return {"error": text[:500]}, seconds
        if isinstance(result.get("structuredContent"), dict) and "result" not in result["structuredContent"]:
            return result["structuredContent"], seconds
        try:
            return json.loads(text), seconds
        except ValueError:
            return {"error": "undecodable result", "text": text[:500]}, seconds

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        self.log.close()


# ---------------------------------------------------------------- the calls


def ours_call(case: dict, *, semantic: bool, k: int = corpus.K) -> dict:
    """The call an agent would make to this project's tools for a case.

    A phrase goes in quotes, each subject word in a subject: operator, and
    unread or starred state in the unread and starred filters.
    """
    if "message_id" in case:
        return {"tool": "get_email", "arguments": {"reference": case["message_id"]}, "unsupported": []}
    text = case.get("text", "")
    words = [f'"{text}"' if case.get("phrase") else text, *(f"subject:{word}" for word in case.get("subject", "").split())]
    arguments = {"query": " ".join(filter(None, words)), "limit": k, "semantic": semantic,
                 "deduplicate_threads": False}
    for condition, parameter in (("sender", "sender"), ("recipient", "recipient"), ("after", "since"),
                                 ("before", "until"), ("attachment_name", "attachment")):
        if condition in case:
            arguments[parameter] = case[condition]
    if "folder" in case:
        arguments["folder"] = f"{corpus.ACCOUNTS[case['account']]}/{case['folder']}"
    for condition, parameter in (("unread", "unread"), ("flagged", "starred")):
        if condition in case:
            arguments[parameter] = case[condition]
    unsupported = []
    return {"tool": "search_email", "arguments": arguments, "unsupported": unsupported}


def theirs_calls(case: dict, folders: dict, *, k: int = corpus.K) -> list[dict]:
    """The call(s) an agent would make to the add-on's tools for a case.

    folders maps (account, folder name) to the folder URI listFolders returned.
    searchAttachments looks at one folder per call (the Inboxes by default), so
    file-name lookups call it once per folder and merge the answers by date.
    """
    filters = {"maxResults": k}
    for condition, parameter in (("after", "startDate"), ("before", "endDate")):
        if condition in case:
            filters[parameter] = case[condition]
    for condition, parameter in (("unread", "unreadOnly"), ("flagged", "flaggedOnly")):
        if case.get(condition):
            filters[parameter] = True
    if "folder" in case:
        filters["folderPath"] = folders[case["account"], case["folder"]]
    if "message_id" in case:
        return [{"tool": "searchMessages", "arguments": {"query": "mid:" + case["message_id"], **filters}}]
    if "attachment_name" in case:
        scope = [filters["folderPath"]] if "folderPath" in filters else [folders[key] for key in sorted(folders)]
        # It inspects only maxResults x 4 flagged messages per folder, so ask for the
        # documented maximum and cut to k after merging.
        return [{"tool": "searchAttachments", "arguments": {"nameContains": case["attachment_name"],
                                                            "folderPath": uri, "maxResults": 200}} for uri in scope]
    if case.get("text"):
        text = case["text"]
        if case.get("phrase"):
            text = f'"{text}"'
        elif case["category"] in {"paraphrase", "negative"}:
            text = " ".join(word for word in text.split() if word.casefold().strip("¿?¡!.,") not in STOP_WORDS)
        return [{"tool": "searchMessages", "arguments": {"query": text, "searchBody": True, **filters}}]
    fields = [(operator, case[condition]) for condition, operator in
              (("sender", "from"), ("recipient", "to"), ("subject", "subject")) if condition in case]
    if len(fields) == 1:
        query = f"{fields[0][0]}:{fields[0][1]}"
    else:  # one operator per query: several header fields become plain all-must-match words
        query = " ".join(value for _, value in fields)
    return [{"tool": "searchMessages", "arguments": {"query": query, **filters}}]


def _bare(message_id: str | None) -> str:
    return (message_id or "").strip().strip("<>")


def ours_ids(tool: str, payload) -> list[str]:
    if not isinstance(payload, dict) or payload.get("error"):
        return []
    if tool == "get_email":
        return [_bare(payload.get("message_id"))] if payload.get("message_id") else []
    return [_bare(row.get("message_id")) for row in payload.get("results", [])]


def theirs_ids(payloads: list, k: int) -> list[str]:
    """Rows of one or more calls, newest first across calls, cut to k."""
    rows = []
    for payload in payloads:
        if isinstance(payload, dict):
            payload = payload.get("messages", [])
        rows.extend(row for row in payload if isinstance(row, dict) and row.get("id"))
    if len(payloads) > 1:
        rows.sort(key=lambda row: row.get("date") or "", reverse=True)
    return [_bare(row["id"]) for row in rows][:k]


# ---------------------------------------------------------------- scoring


def score_case(case: dict, returned: list[str], k: int = corpus.K) -> dict:
    actual = returned[:k]
    expected = {_bare(value) for value in case["expected"]}
    if not expected:
        return {"false_positives": len(actual)}
    hits = expected.intersection(actual)
    return {"recall": len(hits) / len(expected),
            "precision": len(hits) / len(actual) if actual else 0.0,
            "reciprocal_rank": next((1 / rank for rank, value in enumerate(actual, 1) if value in expected), 0.0),
            "top1": bool(actual and actual[0] in expected)}


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * fraction) - 1]


def summarise(cases: list[dict], results: dict, k: int = corpus.K) -> dict:
    """Per-category and overall metrics for one system. results: case id -> {'ids', 'latency_ms'}."""
    table = {}
    groups = {category: [case for case in cases if case["category"] == category] for category in corpus.CATEGORIES}
    groups["shared"] = [case for case in cases if case["category"] in SHARED]
    groups["all"] = cases
    for name, group in groups.items():
        scores = [score_case(case, results[case["id"]]["ids"], k) for case in group]
        positive = [s for s in scores if "recall" in s]
        negative = [s for s in scores if "false_positives" in s]
        latencies = [ms for case in group for ms in results[case["id"]]["latency_ms"]]
        row = {"cases": len(group), "positive_cases": len(positive)}
        if positive:
            row.update(recall_at_k=statistics.mean(s["recall"] for s in positive),
                       precision=statistics.mean(s["precision"] for s in positive),
                       mrr=statistics.mean(s["reciprocal_rank"] for s in positive),
                       top1=statistics.mean(s["top1"] for s in positive))
        if negative:
            row.update(negative_cases=len(negative),
                       negative_cases_with_false_positives=sum(s["false_positives"] > 0 for s in negative),
                       false_positive_results=sum(s["false_positives"] for s in negative))
        row.update(latency_median_ms=round(statistics.median(latencies), 1),
                   latency_p95_ms=round(percentile(latencies, .95), 1))
        table[name] = row
    return table


def paired_difference(cases: list[dict], first: dict, second: dict, metric: str = "recall",
                      k: int = corpus.K, resamples: int = 5000) -> dict:
    """Mean per-case difference (first - second) with a paired bootstrap 95% interval."""
    out = {}
    groups = {category: [case for case in cases if case["category"] == category and case["expected"]]
              for category in corpus.CATEGORIES}
    groups["shared"] = [case for case in cases if case["expected"] and case["category"] in SHARED]
    groups["all"] = [case for case in cases if case["expected"]]
    rng = random.Random(corpus.SEED)
    for name, group in groups.items():
        if not group:
            continue
        deltas = [float(score_case(case, first[case["id"]]["ids"], k)[metric])
                  - float(score_case(case, second[case["id"]]["ids"], k)[metric]) for case in group]
        means = sorted(statistics.mean(rng.choices(deltas, k=len(deltas))) for _ in range(resamples))
        out[name] = {"cases": len(deltas), "difference": round(statistics.mean(deltas), 4),
                     "low": round(means[int(resamples * .025)], 4), "high": round(means[int(resamples * .975) - 1], 4),
                     "first_better": sum(d > 0 for d in deltas), "second_better": sum(d < 0 for d in deltas)}
    return out


# ---------------------------------------------------------------- shared run pieces


def load_cases(corpus_dir: Path, *, dev: bool = False) -> list[dict]:
    data = json.loads((corpus_dir / "queries.json").read_text(encoding="utf-8"))
    if data["corpus_version"] != corpus.CORPUS_VERSION:
        raise ValueError("queries.json was written by another corpus version")
    return corpus.cases(dev=True) if dev else data["cases"]


def run_cases(cases: list[dict], ask, repeat: int) -> dict:
    """ask(case) -> (calls, ids). Every case is asked `repeat` times; all timings are kept."""
    results = {}
    for round_number in range(repeat):
        for case in cases:
            start = time.perf_counter()
            calls, ids, errors = ask(case)
            elapsed = round((time.perf_counter() - start) * 1000, 2)
            entry = results.setdefault(case["id"], {"calls": calls, "ids": ids, "errors": errors,
                                                    "latency_ms": [], "stable": True})
            entry["latency_ms"].append(elapsed)
            entry["stable"] = entry["stable"] and ids == entry["ids"]
    return results


def machine() -> dict:
    cpu = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")), platform.processor()) if Path("/proc/cpuinfo").is_file() else platform.processor()
    memory = next((int(line.split()[1]) // 1024 ** 2 for line in Path("/proc/meminfo").read_text().splitlines()
                   if line.startswith("MemTotal")), None) if Path("/proc/meminfo").is_file() else None
    return {"cpu": cpu, "logical_cpus": os.cpu_count(), "memory_gb": memory,
            "os": f"{platform.system()} {platform.release()}", "python": platform.python_version()}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def corpus_digest(corpus_dir: Path) -> str:
    digest = hashlib.sha256()
    for account, directory in corpus.ACCOUNTS.items():
        for folder in corpus.BACKGROUND[account]:
            digest.update((corpus_dir / "profile" / "Mail" / directory / folder).read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------- this project


def run_ours(args) -> dict:
    from thunderbird_mcp import __version__, index, search
    cases = load_cases(args.corpus, dev=args.dev)
    profile = args.corpus / "profile"
    work = Path(tempfile.mkdtemp(prefix="h2h-ours-"))
    try:
        database = work / "index.sqlite"
        start = time.perf_counter()
        stats = index.reindex(db_path=database, profile=profile)
        index_seconds = time.perf_counter() - start
        connection = sqlite3.connect(database)
        indexed = connection.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        with_text = connection.execute("SELECT COUNT(*) FROM emails WHERE attachment_text != ''").fetchone()[0]
        connection.close()
        # The server process must find only the synthetic profile and this index.
        env = {"PATH": os.environ["PATH"], "HOME": str(work), "TB_PROFILE": str(profile),
               "TB_MAIL_INDEX_DB": str(database), "DBUS_SESSION_BUS_ADDRESS": "disabled:",
               "PYTHONPATH": str(ROOT), "LANG": "C.UTF-8"}
        for name in ("FASTEMBED_CACHE_PATH", "HF_HOME", "TMPDIR"):
            if os.environ.get(name):
                env[name] = os.environ[name]
        server = [sys.executable, "-m", "thunderbird_mcp.server"]

        def mode(semantic: bool) -> dict:
            client = Mcp(server, env, work / "server.log")
            try:
                def ask(case):
                    call = ours_call(case, semantic=semantic)
                    payload, _ = client.call(call["tool"], call["arguments"])
                    error = payload.get("error") if isinstance(payload, dict) else None
                    state = (payload.get("diagnostics") or {}).get("semantic") if isinstance(payload, dict) else None
                    return [{**call, "semantic_state": state}], ours_ids(call["tool"], payload), [error] if error else []
                # One text query that is not a benchmark case: in default mode it loads the
                # embedding model. Reported as the first-call time, not part of the latencies.
                _, warm_up = client.call("search_email", {"query": WARM_UP_QUERY, "limit": corpus.K, "semantic": semantic})
                results = run_cases(cases, ask, args.repeat)
            finally:
                client.close()
            return {"first_call_seconds": round(warm_up, 3), "results": results}

        keyword = mode(False)
        start = time.perf_counter()
        embedded = search.embed_missing(db_path=database, progress=lambda line: print(line, file=sys.stderr))
        embed_seconds = time.perf_counter() - start
        default = mode(True)
        states = sorted({call["semantic_state"] for entry in default["results"].values()
                         for call in entry["calls"] if call["tool"] == "search_email"}, key=str)
        commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        return {
            "system": "thunderbird-mcp (this project)", "version": __version__, "commit": commit, "run_at": now(),
            "queries": "dev" if args.dev else "published",
            "machine": machine(), "corpus_sha256": corpus_digest(args.corpus), "k": corpus.K, "repeat": args.repeat,
            "interface": "MCP stdio: python -m thunderbird_mcp.server (tools search_email, get_email)",
            "thunderbird_must_be_running": False,
            "setup": {"messages_indexed": indexed, "messages_with_attachment_text": with_text,
                      "index_build_seconds": round(index_seconds, 2), "indexer_reported_seconds": round(stats.seconds, 2),
                      "embedding_seconds": round(embed_seconds, 2), "messages_embedded": embedded,
                      "embedding_model": search.MODEL,
                      "embedding_model_note": "model files were already in the local cache; a first run also downloads them"},
            "modes": {"keyword": {"description": "search_email(semantic=false)", **keyword},
                      "default": {"description": "search_email(semantic=true), local embeddings built",
                                  "semantic_states": states, **default}},
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- the add-on in Thunderbird


def _gloda(profile: Path, expected_ids: set[str]) -> dict:
    """Read Thunderbird's global index (read-only) and count what it holds of the corpus."""
    connection = sqlite3.connect(f"file:{profile / 'global-messages-db.sqlite'}?mode=ro", uri=True, timeout=20)
    try:
        rows = connection.execute(
            "SELECT m.headerMessageID, t.c0body IS NOT NULL FROM messages m "
            "LEFT JOIN messagesText_content t ON t.docid = m.id "
            "WHERE m.folderID IS NOT NULL AND m.deleted = 0 AND m.jsonAttributes IS NOT NULL").fetchall()
        dirty = connection.execute("SELECT COUNT(*) FROM folderLocations WHERE dirtyStatus != 0 "
                                   "AND folderURI LIKE '%example.test%'").fetchone()[0]
    finally:
        connection.close()
    indexed = {row[0] for row in rows}
    return {"corpus_messages": len(expected_ids), "indexed": len(indexed & expected_ids),
            "with_body_text": len({row[0] for row in rows if row[1]} & expected_ids), "dirty_folders": dirty}


def _network_isolated() -> bool:
    try:
        socket.create_connection(("192.0.2.1", 443), timeout=2).close()
        return False
    except OSError as exc:  # unreachable at once means no route; a timeout means there is one
        return not isinstance(exc, TimeoutError)


def run_competitor_inner(args) -> dict:
    """Runs inside `unshare -rn`: a network namespace with only loopback."""
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    isolated = _network_isolated()
    if not isolated:
        raise SystemExit("The network namespace is not isolated; refusing to start third-party code.")
    cases = load_cases(args.corpus)
    mails = corpus.corpus()
    expected_counts, expected_ids = {}, set()
    for mail in mails:
        expected_counts[mail.account, mail.folder] = expected_counts.get((mail.account, mail.folder), 0) + 1
        expected_ids.add(_bare(mail.message_id))
    work = Path(tempfile.mkdtemp(prefix="h2h-tb-"))
    profile, home, tmp = work / "profile", work / "home", work / "tmp"
    for directory in (profile / "extensions", home, tmp):
        directory.mkdir(parents=True)
    for account, directory in corpus.ACCOUNTS.items():
        (profile / "Mail" / directory).mkdir(parents=True)
        for folder in corpus.BACKGROUND[account]:  # mbox only: Thunderbird builds its own summaries
            shutil.copyfile(args.corpus / "profile" / "Mail" / directory / folder, profile / "Mail" / directory / folder)
    shutil.copyfile(args.xpi, profile / "extensions" / f"{ADDON_ID}.xpi")
    (profile / "user.js").write_text("".join(
        f"user_pref({json.dumps(key)}, {json.dumps(value)});\n"
        for key, value in {**THUNDERBIRD_PREFS, **corpus.account_prefs()}.items()), encoding="utf-8")
    env = {"HOME": str(home), "TMPDIR": str(tmp), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
           "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(home / ".cache"),
           "XDG_DATA_HOME": str(home / ".local/share"), "XDG_RUNTIME_DIR": str(tmp),
           "DBUS_SESSION_BUS_ADDRESS": "disabled:", "MOZ_ENABLE_WAYLAND": "0"}
    version = subprocess.run([args.thunderbird, "--version"], env=env, capture_output=True, text=True).stdout.strip()
    log = open(work / "thunderbird.log", "ab")
    started = time.monotonic()
    thunderbird = subprocess.Popen(
        ["xvfb-run", "-a", "-s", "-screen 0 1280x800x24", args.thunderbird, "--profile", str(profile),
         "--no-remote", "--new-instance"], env=env, stdout=log, stderr=subprocess.STDOUT,
        start_new_session=True)
    bridge = None
    try:
        connection_file = tmp / "thunderbird-mcp" / "connection.json"
        while not connection_file.is_file():
            if thunderbird.poll() is not None or time.monotonic() - started > 180:
                raise RuntimeError("The add-on did not start its server; see thunderbird.log")
            time.sleep(1)
        addon_seconds = time.monotonic() - started
        node = shutil.which("node", path=args.node_path) or "node"
        bridge = Mcp([node, str(args.bridge)], {**env, "PATH": f"{args.node_path}:/usr/bin:/bin",
                                               "THUNDERBIRD_MCP_CONNECTION_FILE": str(connection_file)},
                     work / "bridge.log")
        addon_state = next((addon for addon in json.loads((profile / "extensions.json").read_text())["addons"]
                            if addon["id"] == ADDON_ID), {})

        def listing() -> dict:
            payload, _ = bridge.call("listFolders", {})
            found = {}
            for row in payload if isinstance(payload, list) else []:
                uri = row.get("path") or row.get("uri") or row.get("folderPath") or ""
                for account, directory in corpus.ACCOUNTS.items():
                    name = uri.rsplit("/", 1)[-1]
                    if directory in uri and name in corpus.BACKGROUND[account] and uri.count("/") == 3:
                        found[account, name] = (uri, row.get("totalMessages"))
            return found

        folders = {}
        deadline = time.monotonic() + 300
        while len(folders) < len(expected_counts):
            if time.monotonic() > deadline:
                raise RuntimeError(f"Thunderbird lists {len(folders)} of {len(expected_counts)} folders")
            time.sleep(2)
            folders = listing()
        # Ask Thunderbird to parse every mbox, through the add-on's own tool.
        for key, (uri, _) in sorted(folders.items()):
            bridge.call("refreshFolder", {"folderPath": uri, "timeoutMs": 120000}, timeout=180)
        deadline = time.monotonic() + 600
        while True:
            counts = {key: total for key, (_, total) in listing().items()}
            if counts == expected_counts:
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"Folder counts differ from the corpus: {counts} != {expected_counts}")
            time.sleep(3)
        folders_seconds = time.monotonic() - started
        # Wait for Gloda: every corpus message indexed with body text, no dirty
        # folder, and the same answer on three consecutive checks.
        deadline, stable, state, history = time.monotonic() + args.gloda_timeout, 0, {}, []
        while stable < 3:
            if time.monotonic() > deadline:
                raise RuntimeError(f"Gloda did not finish indexing in {args.gloda_timeout} s: {state}")
            time.sleep(10)
            try:
                state = _gloda(profile, expected_ids)
            except sqlite3.Error as exc:
                state = {"error": str(exc)}
            history.append({"seconds": round(time.monotonic() - started), **state})
            print(json.dumps(history[-1]), file=sys.stderr, flush=True)
            complete = state.get("with_body_text") == len(expected_ids) and state.get("dirty_folders") == 0
            stable = stable + 1 if complete else 0
        gloda_seconds = time.monotonic() - started - 20  # two confirming checks are not indexing time
        uris = {key: uri for key, (uri, _) in folders.items()}
        # A functional check through the tool itself: a phrase from the newest template
        # message of every folder. It skips the sentence's first word: Gloda did not match
        # a phrase starting at the word that follows an inverted question mark.
        probes = {}
        for (account, folder), uri in sorted(uris.items()):
            last = [m for m in mails if (m.account, m.folder) == (account, folder) and m.key.startswith("bg-")][-1]
            words = " ".join(re.findall(r"\w+", re.split(r"[.?!,;:]", last.body.lstrip("¿¡"))[0])[1:5])
            payload, _ = bridge.call("searchMessages", {"query": f'"{words}"', "searchBody": True,
                                                        "folderPath": uri, "maxResults": 200})
            ids = theirs_ids([payload], 200)
            probes[f"{account}/{folder}"] = {"query": words, "found_newest_background_message": _bare(last.message_id) in ids}

        def ask(case):
            calls = theirs_calls(case, uris)
            payloads = [bridge.call(call["tool"], call["arguments"])[0] for call in calls]
            errors = [p["error"] for p in payloads if isinstance(p, dict) and p.get("error")]
            return calls, theirs_ids(payloads, corpus.K), errors

        _, warm_up = bridge.call("searchMessages", {"query": WARM_UP_QUERY, "searchBody": True, "maxResults": corpus.K})
        results = run_cases(cases, ask, args.repeat)
        # Control, not scored: the misspelt queries again with the correct spelling,
        # to show their zero comes from the typo and not from a gap in the index.
        typo_control = {}
        for case in cases:
            if case["category"] == "typo":
                payload, _ = bridge.call("searchMessages", {"query": case["corrected"], "searchBody": True, "maxResults": corpus.K})
                typo_control[case["id"]] = score_case(case, theirs_ids([payload], corpus.K))["recall"]
        return {
            "system": "TKasperczyk/thunderbird-mcp", "version": bridge.server.get("version"), "tag": args.tag,
            "commit": args.commit, "xpi_sha256": sha256(args.xpi), "bridge_sha256": sha256(args.bridge),
            "run_at": now(), "machine": machine(), "corpus_sha256": corpus_digest(args.corpus), "k": corpus.K,
            "repeat": args.repeat, "thunderbird": version,
            "node": subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip(),
            "interface": "MCP stdio: node mcp-bridge.cjs -> add-on HTTP server on 127.0.0.1 in Thunderbird",
            "thunderbird_must_be_running": True,
            "isolation": {"network_namespace_without_external_route": isolated, "thunderbird_offline_flag": False,
                          "throwaway_profile": True, "temporary_home": True},
            "addon": {key: addon_state.get(key) for key in ("id", "version", "active", "appDisabled", "signedState")},
            "setup": {"addon_ready_seconds": round(addon_seconds, 1),
                      "folders_parsed_seconds": round(folders_seconds, 1),
                      "gloda_indexed_seconds": round(gloda_seconds, 1),
                      "gloda_verification": state, "gloda_progress": history, "gloda_probes": probes,
                      "typo_queries_spelt_correctly_recall": typo_control,
                      "folder_counts": {f"{a}/{f}": n for (a, f), n in sorted(expected_counts.items())}},
            "modes": {"addon": {"description": "searchMessages / searchAttachments, see calls per case",
                                "first_call_seconds": round(warm_up, 3), "results": results}},
        }
    finally:
        if bridge is not None:
            bridge.close()
        # Only the process group started above; never any other Thunderbird.
        try:
            os.killpg(thunderbird.pid, signal.SIGTERM)
            thunderbird.wait(timeout=30)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(thunderbird.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        log.close()
        if args.keep:
            print(f"kept {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


def run_competitor(args) -> dict:
    """Re-run this script inside a user+network namespace that has no route out."""
    if shutil.which("unshare") is None:
        raise SystemExit("unshare is required to run the add-on without network access")
    inner = [sys.executable, str(Path(__file__).resolve()), "competitor-inner", "--corpus", str(args.corpus.resolve()),
             "--xpi", str(args.xpi.resolve()), "--bridge", str(args.bridge.resolve()), "--tag", args.tag,
             "--commit", args.commit, "--repeat", str(args.repeat), "--thunderbird", args.thunderbird,
             "--gloda-timeout", str(args.gloda_timeout), "--node-path", str(Path(shutil.which("node")).parent),
             "--out", str(args.out.resolve())] + (["--keep"] if args.keep else [])
    return subprocess.run(["unshare", "-rn", *inner]).returncode


# ---------------------------------------------------------------- report


def report(args) -> dict:
    ours = json.loads(args.ours.read_text(encoding="utf-8"))
    theirs = json.loads(args.competitor.read_text(encoding="utf-8"))
    if ours["corpus_sha256"] != theirs["corpus_sha256"]:
        raise SystemExit("The two runs used different corpora")
    if ours.get("queries") == "dev":
        raise SystemExit("The calibration queries were never put to the add-on; use the summary command")
    cases = corpus.cases()
    systems = {"ours_keyword": ours["modes"]["keyword"], "ours_default": ours["modes"]["default"],
               "addon": theirs["modes"]["addon"]}
    metrics = {name: summarise(cases, mode["results"]) for name, mode in systems.items()}
    differences = {f"{name}_minus_addon": {metric: paired_difference(cases, systems[name]["results"],
                                                                     systems["addon"]["results"], metric)
                                           for metric in ("recall", "top1")}
                   for name in ("ours_keyword", "ours_default")}
    return {
        "benchmark": "thunderbird-mcp head-to-head search benchmark", "corpus_version": corpus.CORPUS_VERSION,
        "corpus_sha256": ours["corpus_sha256"], "k": corpus.K, "categories": corpus.CATEGORIES,
        "expected_answer_rule": corpus.EXPECTED_ANSWER_RULE,
        "systems": {"ours": {key: value for key, value in ours.items() if key != "modes"},
                    "addon": {key: value for key, value in theirs.items() if key != "modes"}},
        "metrics": metrics, "paired_differences": differences,
        "cases": [{**case, "results": {name: mode["results"][case["id"]] for name, mode in systems.items()},
                   "scores": {name: score_case(case, mode["results"][case["id"]]["ids"]) for name, mode in systems.items()}}
                  for case in cases],
        "first_call_seconds": {name: mode["first_call_seconds"] for name, mode in systems.items()},
    }


LABELS = {"ours_keyword": "this project, keyword", "ours_default": "this project, default", "addon": "add-on v0.11.0"}


def markdown_tables(data: dict) -> str:
    """The per-category table of the results page, generated so the numbers are verbatim."""
    lines = ["| Category | System | Cases | Recall@10 | Precision | MRR | Top-1 | Median ms | p95 ms |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    titles = {"shared": "first five categories", "all": "all positive cases"}
    for category in [*corpus.CATEGORIES, "shared", "all"]:
        for name, label in LABELS.items():
            row = data["metrics"][name][category]
            if "recall_at_k" not in row:
                continue
            title = titles.get(category, category)
            lines.append(f"| {title} | {label} | {row['positive_cases']} | {row['recall_at_k']:.2f} | {row['precision']:.2f} | "
                         f"{row['mrr']:.2f} | {row['top1']:.2f} | {row['latency_median_ms']:.0f} | {row['latency_p95_ms']:.0f} |")
    lines += ["", "| Negative queries | System | Cases | Cases with any result | Results returned | Median ms | p95 ms |",
              "|---|---|---:|---:|---:|---:|---:|"]
    for name, label in LABELS.items():
        row = data["metrics"][name]["negative"]
        lines.append(f"| negative | {label} | {row['negative_cases']} | {row['negative_cases_with_false_positives']} | "
                     f"{row['false_positive_results']} | {row['latency_median_ms']:.0f} | {row['latency_p95_ms']:.0f} |")
    lines += ["", "| Category | Recall@10 difference: keyword − add-on (95% interval) | default − add-on (95% interval) |",
              "|---|---:|---:|"]
    for category in [*[c for c in corpus.CATEGORIES if c != "negative"], "shared", "all"]:
        cells = []
        for name in ("ours_keyword", "ours_default"):
            d = data["paired_differences"][f"{name}_minus_addon"]["recall"][category]
            cells.append(f"{d['difference']:+.2f} ({d['low']:+.2f} to {d['high']:+.2f})")
        lines.append(f"| {titles.get(category, category)} | {cells[0]} | {cells[1]} |")
    return "\n".join(lines) + "\n"


def summary_table(ours: dict) -> str:
    """This project alone, per category and mode, for an `ours` run on either query set."""
    cases = corpus.cases(dev=ours.get("queries") == "dev")
    lines = ["| Category | Mode | Cases | Recall@10 | Precision | MRR | Top-1 | Cases with any result | Results | Median ms |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    tables = {mode: summarise(cases, ours["modes"][mode]["results"]) for mode in ("keyword", "default")}
    for category in [*corpus.CATEGORIES, "shared", "all"]:
        for mode, table in tables.items():
            row = table[category]
            if "recall_at_k" in row:
                lines.append(f"| {category} | {mode} | {row['positive_cases']} | {row['recall_at_k']:.2f} | {row['precision']:.2f} | "
                             f"{row['mrr']:.2f} | {row['top1']:.2f} | | | {row['latency_median_ms']:.0f} |")
            elif category == "negative":
                lines.append(f"| negative | {mode} | {row['negative_cases']} | | | | | {row['negative_cases_with_false_positives']} | "
                             f"{row['false_positive_results']} | {row['latency_median_ms']:.0f} |")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("ours", "competitor", "competitor-inner"):
        sub = commands.add_parser(name)
        sub.add_argument("--corpus", type=Path, required=True, help="Directory written by h2h_corpus.py")
        sub.add_argument("--out", type=Path, required=True)
        sub.add_argument("--repeat", type=int, default=3, help="Times each query is asked, for latency")
        if name == "ours":
            sub.add_argument("--dev", action="store_true",
                             help="Ask the calibration queries (h2h_corpus.dev_specs) instead of the published ones")
        else:
            sub.add_argument("--xpi", type=Path, required=True, help="The add-on release file")
            sub.add_argument("--bridge", type=Path, required=True, help="mcp-bridge.cjs of the same tag")
            sub.add_argument("--tag", required=True)
            sub.add_argument("--commit", required=True)
            sub.add_argument("--thunderbird", default="/usr/lib/thunderbird/thunderbird")
            sub.add_argument("--gloda-timeout", type=int, default=3600)
            sub.add_argument("--keep", action="store_true", help="Keep the throwaway profile for inspection")
        if name == "competitor-inner":
            sub.add_argument("--node-path", required=True)
    sub = commands.add_parser("report")
    sub.add_argument("--ours", type=Path, required=True)
    sub.add_argument("--competitor", type=Path, required=True)
    sub.add_argument("--out", type=Path, required=True)
    for name in ("tables", "summary"):
        sub = commands.add_parser(name)
        sub.add_argument("results", type=Path)
    args = parser.parse_args(argv)
    if args.command in {"tables", "summary"}:
        data = json.loads(args.results.read_text(encoding="utf-8"))
        print(markdown_tables(data) if args.command == "tables" else summary_table(data), end="")
        return 0
    if args.command == "competitor":
        return run_competitor(args)
    data = {"ours": run_ours, "competitor-inner": run_competitor_inner, "report": report}[args.command](args)
    args.out.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
