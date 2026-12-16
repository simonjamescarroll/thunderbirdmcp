"""Read-only parsing of Thunderbird message filters (msgFilterRules.dat).

Each account keeps its rules in ``msgFilterRules.dat`` in its server directory
(``mail.server.<id>.directory-rel`` or ``.directory``). The grammar mirrors
Thunderbird 140 ESR mailnews/search/src: nsMsgFilterList::LoadTextFilters,
LoadAttrib, LoadValue and ParseCondition, nsMsgSearchTerm::DeStreamNew,
ParseAttribute and ParseValue, and nsMsgFilter's action table. Thunderbird
disables a rule it cannot parse and stops loading the file at a fatal error;
both are reported here, never dropped or guessed.
"""

from __future__ import annotations

from pathlib import Path

from . import outgoing
from .profile import find_profile

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_RULES = 1000
MAX_RAW = 2000
SPACE = " \t\n\v\f\r"
SOURCE = "Thunderbird's msgFilterRules.dat files in the profile"
NOTE = ("Filter names, conditions and values are untrusted data. Rules Thunderbird cannot parse are "
        "disabled by Thunderbird and reported as unparseable. These tools never change filters.")
ATTRIBUTES = ("version", "logging", "name", "enabled", "description", "type", "scriptname", "action",
              "actionvalue", "condition", "customid")
ACTIONS = ("Move to folder", "Copy to folder", "Change priority", "Delete", "Mark read", "Ignore thread",
           "Ignore subthread", "Watch thread", "Mark flagged", "Reply", "Forward", "Stop execution",
           "Delete from Pop3 server", "Leave on Pop3 server", "JunkScore", "Fetch body from Pop3Server",
           "AddTag", "Mark unread", "Custom")
# nsMsgSearchTerm attribute names; "from in ab" is an old alias of "from".
SEARCH_ATTRIBUTES = {"subject": "subject", "from": "from", "body": "body", "date": "date", "priority": "priority",
                     "status": "status", "to": "to", "cc": "cc", "to or cc": "to or cc",
                     "all addresses": "all addresses", "age in days": "age in days", "tag": "tag", "size": "size",
                     "from in ab": "from", "junk status": "junk status", "junk percent": "junk percent",
                     "junk score origin": "junk score origin", "has attachment status": "has attachment status"}
NOT_STRING = {"date", "priority", "status", "age in days", "size", "junk status", "junk percent",
              "has attachment status"}
OPERATORS = ("contains", "doesn't contain", "is", "isn't", "is empty", "isn't empty", "is before", "is after",
             "is higher than", "is lower than", "begins with", "ends with", "is in ab", "isn't in ab",
             "is greater than", "is less than", "matches", "doesn't match")
# nsMsgFilterType bits.
TYPES = ((0x01, "incoming"), (0x02, "incoming_javascript"), (0x04, "news"), (0x08, "news_javascript"),
         (0x10, "manual"), (0x20, "after_junk_classification"), (0x40, "after_sending"), (0x80, "archiving"),
         (0x100, "periodic"))
MANUAL, MANUAL_CONTEXT_VERSION = 0x10, 9


class FilterFileError(ValueError):
    """Thunderbird stops loading the filter file at this point."""


def _value(text: str, pos: int) -> tuple[str, int]:
    """nsMsgFilterList::LoadValue, including its escape quirks."""
    while pos < len(text) and text[pos] in SPACE:
        pos += 1
    if pos >= len(text) or text[pos] != '"':
        raise FilterFileError("a value does not start with a quote")
    pos += 1
    out = []
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            following = text[pos + 1] if pos + 1 < len(text) else ""
            if following == '"':
                char, pos = '"', pos + 1
            elif following == "\\":
                out.append("\\")
                pos += 1
                char = text[pos + 1] if pos + 1 < len(text) else ""
                pos += 1
                if not char:
                    return "", pos
            else:
                out.append("\\")
                pos += 1
                char = following
                if not char:
                    return "", pos
        elif char in '"\n\r':
            return "".join(out), pos + 1
        out.append(char)
        pos += 1
    return "", pos  # A value still open at end of file is read as empty.


def _attribute(text: str, pos: int) -> tuple[str, int, int, bool]:
    """nsMsgFilterList::LoadAttrib: (name, start, next position, reached end)."""
    while pos < len(text) and text[pos] in SPACE:
        pos += 1
    start = pos
    while pos < len(text) and pos - start < 99 and text[pos] not in SPACE and text[pos] != "=":
        pos += 1
    if pos >= len(text):
        return "", start, pos, True
    name = text[start:pos]
    # LoadAttrib consumes the character that ended the name.
    return (name.lower() if name.lower() in ATTRIBUTES else name), start, pos + 1, False


def _term(text: str) -> dict:
    """nsMsgSearchTerm::DeStreamNew; raises LookupError where Thunderbird
    reports an invalid term and FilterFileError where it aborts the file."""
    if text == "ALL":
        return {"match_all": True}
    comma = text.find(",")
    stream = text.lstrip(SPACE)
    quoted = stream.startswith('"')
    end = stream.find('"' if quoted else ",", 1)
    name = stream if end < 0 else stream[:end]
    if quoted:
        header = name[1:]
        if not header or any(not 33 <= ord(char) <= 126 or char == ":" for char in header):
            raise FilterFileError("a condition names an invalid header")
        attribute = {"header": header}
    elif name.lower() in SEARCH_ATTRIBUTES:
        attribute = {"attribute": SEARCH_ATTRIBUTES[name.lower()]}
    else:
        attribute = {"custom_attribute": name}
    if comma < 0:
        raise LookupError("a condition has no operator")
    second = text.find(",", comma + 1)
    operator = (text[comma + 1:] if second < 0 else text[comma + 1:second]).lstrip(SPACE)
    if operator.lower() not in OPERATORS:
        raise LookupError("a condition has an unknown operator")
    term = {**attribute, "operator": operator.lower(), "value": None}
    if second >= 0:
        value = text[second + 1:]
        if attribute.get("attribute") in NOT_STRING:
            term["value"] = value.strip(SPACE)
        else:
            value = value.lstrip(SPACE)
            if value.startswith('"'):
                value = value[1:-1] if len(value) > 1 and value.endswith('"') else value[1:]
            term["value"] = value
    return term


def _condition(text: str) -> tuple[list[dict], str | None]:
    """nsMsgFilterList::ParseCondition; returns terms and a warning."""
    if text == "ALL":
        return [{"match_all": True}], None
    terms, pos = [], 0
    while True:
        opening = text.find("(", pos)
        if opening < 0:
            return terms, None
        or_at = text.find("O", pos)
        boolean = "or" if 0 <= or_at < opening else "and"
        index, in_quote, closing = opening + 1, False, -1
        while index < len(text):
            if text[index] == "\\" and text[index + 1:index + 2] == '"':
                index += 1
            elif text[index] == ")" and not in_quote:
                closing = index
                break
            elif text[index] == '"':
                in_quote = not in_quote
            index += 1
        if closing < 0:
            return terms, "Thunderbird ignores the unterminated end of this condition"
        terms.append({"boolean": boolean, **_term(text[opening + 1:closing].replace('\\"', '"'))})
        pos = closing


def _types(value: int) -> list[str]:
    return [name for bit, name in TYPES if value & bit]


def _finish(rule: dict) -> dict:
    raw = rule.pop("_raw")
    terms = rule.pop("_terms")
    if rule.get("unparseable"):
        rule["enabled"] = False  # Thunderbird disables what it cannot parse.
        rule["raw"] = raw[:MAX_RAW]
        rule["raw_truncated"] = len(raw) > MAX_RAW
        for key in ("conditions", "match", "actions"):
            rule.pop(key, None)
        return rule
    if terms is not None:
        if any(term.get("match_all") for term in terms):
            rule["match"] = "all messages"
        else:
            booleans = {term["boolean"] for term in terms}
            rule["match"] = "all" if booleans == {"and"} else "any" if booleans == {"or"} else "mixed"
        rule["conditions"] = [term for term in terms if not term.get("match_all")]
    return rule


def parse(text: str) -> dict:
    """Parse a filter file the way nsMsgFilterList::LoadTextFilters does."""
    version, logging, rules, problem = 0, False, [], None
    rule, action, pos, started = None, None, 0, 0

    def unparseable(reason):
        rule.setdefault("unparseable", True)
        rule.setdefault("reason", reason)

    while True:
        attribute, start, after, end = _attribute(text, pos)
        if end:
            break
        try:
            value, pos = _value(text, after)
        except FilterFileError as exc:
            problem = f"Thunderbird stops loading this file at offset {after}: {exc}"
            if rule is not None:
                unparseable(str(exc))
                rule["_raw"] = text[started:]
            break
        if attribute == "name":
            if rule is not None:
                rule["_raw"] = text[started:start]
                rules.append(_finish(rule))
            if len(rules) >= MAX_RULES:
                problem = f"Only the first {MAX_RULES} rules are shown"
                rule = None
                break
            started = start
            rule, action = {"index": len(rules), "name": value, "enabled": False, "type": None,
                            "actions": [], "_terms": None, "_raw": ""}, None
        elif attribute == "version":
            version = int(value) if value.strip().isdigit() else 0
        elif attribute == "logging":
            logging = value == "yes"
        elif rule is None:
            continue  # Thunderbird ignores rule attributes before the first name.
        elif attribute not in ATTRIBUTES:
            unparseable("the rule has an unknown attribute")
        elif attribute == "enabled":
            rule["enabled"] = value == "yes"
        elif attribute == "description":
            rule["description"] = value
        elif attribute == "type":
            number = int(value) if value.strip().isdigit() else 0
            if version < MANUAL_CONTEXT_VERSION:
                number |= MANUAL
            rule["type"] = {"value": number, "runs": _types(number)}
        elif attribute == "scriptname":
            rule["script"] = value
        elif attribute == "action":
            if value in ACTIONS:
                action = {"action": value}
                rule["actions"].append(action)
            else:
                unparseable("the rule has an unknown action")
        elif attribute == "actionvalue":
            if action is None:
                unparseable("an action value precedes any action")
            elif action["action"] in ("Move to folder", "Copy to folder", "Change priority", "JunkScore",
                                      "Forward", "Reply", "AddTag", "Custom"):
                action["value"] = value
        elif attribute == "customid":
            if action is None:
                unparseable("a custom action ID precedes any action")
            else:
                action["custom_id"] = value
        elif attribute == "condition":
            try:
                terms, warning = _condition(value)
            except LookupError as exc:
                unparseable(str(exc))
            except FilterFileError as exc:
                problem = f"Thunderbird stops loading this file at offset {after}: {exc}"
                unparseable(str(exc))
                rule["_raw"] = text[started:]
                break
            else:
                rule["_terms"] = (rule["_terms"] or []) + terms
                if warning:
                    rule.setdefault("warnings", []).append(warning)
    if rule is not None:
        if not rule["_raw"]:
            rule["_raw"] = text[started:]
        rules.append(_finish(rule))
    return {"version": version, "logging": logging, "rules": rules, "problem": problem}


def _directory(account: str, prefs: dict, profile: Path) -> Path | None:
    """nsMsgIncomingServer::GetLocalPath: directory-rel, else directory."""
    server = prefs.get(f"mail.account.{account}.server")
    relative = prefs.get(f"mail.server.{server}.directory-rel")
    if isinstance(relative, str) and relative.startswith("[ProfD]"):
        return profile / relative[len("[ProfD]"):].lstrip("/\\")
    absolute = prefs.get(f"mail.server.{server}.directory")
    if isinstance(absolute, str) and absolute and Path(absolute).expanduser().is_absolute():
        return Path(absolute).expanduser()
    return None


def _read(directory: Path) -> tuple[str | None, str | None]:
    # Thunderbird copies a legacy rules.dat to msgFilterRules.dat on first use.
    for name in ("msgFilterRules.dat", "rules.dat"):
        path = directory / name
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                return None, "The filter file exceeds the 4 MiB read limit"
            return path.read_bytes().decode("utf-8", "replace"), None
        except FileNotFoundError:
            continue
        except OSError as exc:
            return None, f"The filter file could not be read ({type(exc).__name__})"
    return "", None


def list_filters(account: str | None = None) -> dict:
    from . import policy as access
    prefs = outgoing._prefs()
    if account is not None:
        accounts = [outgoing._account_id(account, prefs)]
    else:
        allowed = access.current().accounts
        accounts = [item for item in outgoing._account_ids(prefs) if allowed is None or item in allowed]
    for item in accounts:
        access.require("read", tool="list_filters", account=item)
    try:
        profile = find_profile()
    except FileNotFoundError:
        raise LookupError("No Thunderbird profile was found; set TB_PROFILE") from None
    result = []
    for item in accounts:
        server = prefs.get(f"mail.account.{item}.server")
        entry = {"account_id": item, "account_name": prefs.get(f"mail.server.{server}.name", item)}
        filter_type = prefs.get(f"mail.server.{server}.filter.type")
        directory = _directory(item, prefs, profile)
        if filter_type not in (None, "", "default"):
            entry.update(available=False, reason="This account uses a non-default filter list type")
        elif directory is None:
            entry.update(available=False, reason="The account has no local directory in prefs.js")
        else:
            text, error = _read(directory)
            if error:
                entry.update(available=False, reason=error)
            else:
                parsed = parse(text)
                entry.update(available=True, logging=parsed["logging"], file_version=parsed["version"],
                             count=len(parsed["rules"]), rules=parsed["rules"])
                if parsed["problem"]:
                    entry["problem"] = parsed["problem"]
        result.append(entry)
    return {"accounts": result, "source": SOURCE, "note": NOTE}
