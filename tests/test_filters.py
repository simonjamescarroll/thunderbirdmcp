"""Filter reads use synthetic msgFilterRules.dat files; no real profile is opened."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import filters, policy, server
from test_accounts import account_prefs
from test_calendars import write_prefs

# Written as Thunderbird writes it: WriteStrAttr escapes every '"' as '\"' but
# not backslashes, so a value quote already escaped in the condition becomes \\".
RULES = r'''version="9"
logging="yes"
name="Boss \"VIP\" mail"
enabled="yes"
type="17"
action="Move to folder"
actionValue="imap://me@imap.example.test/Boss"
action="Mark read"
condition="AND (from,contains,boss@example.test) AND (subject,contains,\"(urgent) \\"now\\"\")"
name="Désactivé"
enabled="no"
type="48"
action="AddTag"
actionValue="$label1"
action="Change priority"
actionValue="Highest"
condition="OR (\"X-Spam-Flag\",is,YES) OR (size,is greater than,100) OR (to or cc,contains, padded)"
name="Broken rule"
enabled="yes"
type="1"
action="Explode mailbox"
condition="AND (subject,contains,x)"
name="Everything"
enabled="yes"
type="16"
action="Custom"
customId="example@addon#act"
actionValue="arg"
action="Stop execution"
condition="ALL"
name="No operator"
enabled="yes"
type="1"
action="Delete"
condition="AND (subject)"
name="Half"
enabled="yes"
type="1"
action="Delete"
condition="AND (subject,contains,a) AND (body,contains,b"
'''


class ParseTests(unittest.TestCase):
    def test_rules_quotes_disabled_and_malformed(self):
        parsed = filters.parse(RULES)
        self.assertEqual((parsed["version"], parsed["logging"], parsed["problem"]), (9, True, None))
        rules = parsed["rules"]
        self.assertEqual([rule["name"] for rule in rules],
                         ['Boss "VIP" mail', "Désactivé", "Broken rule", "Everything", "No operator", "Half"])
        boss = rules[0]
        self.assertTrue(boss["enabled"])
        self.assertEqual(boss["type"], {"value": 17, "runs": ["incoming", "manual"]})
        self.assertEqual(boss["match"], "all")
        self.assertEqual(boss["conditions"][1], {"boolean": "and", "attribute": "subject", "operator": "contains",
                                                 "value": '(urgent) "now"'})
        self.assertEqual(boss["actions"], [{"action": "Move to folder", "value": "imap://me@imap.example.test/Boss"},
                                           {"action": "Mark read"}])
        disabled = rules[1]
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["match"], "any")
        self.assertEqual(disabled["conditions"][0], {"boolean": "or", "header": "X-Spam-Flag", "operator": "is",
                                                     "value": "YES"})
        self.assertEqual(disabled["conditions"][1]["value"], "100")
        self.assertEqual(disabled["conditions"][2]["value"], "padded")
        self.assertEqual(disabled["actions"][1], {"action": "Change priority", "value": "Highest"})
        broken = rules[2]
        self.assertEqual((broken["enabled"], broken["unparseable"], broken["reason"]),
                         (False, True, "the rule has an unknown action"))
        self.assertTrue(broken["raw"].startswith('name="Broken rule"'))
        self.assertNotIn("conditions", broken)
        self.assertEqual(rules[3]["match"], "all messages")
        self.assertEqual(rules[3]["actions"][0], {"action": "Custom", "custom_id": "example@addon#act", "value": "arg"})
        self.assertEqual(rules[4]["reason"], "a condition has no operator")
        self.assertEqual(len(rules[5]["conditions"]), 1)
        self.assertIn("unterminated", rules[5]["warnings"][0])

    def test_fatal_value_stops_loading_and_is_reported(self):
        parsed = filters.parse('version="9"\nlogging="no"\nname="Good"\nenabled="yes"\ntype="1"\n'
                               'action="Delete"\ncondition="ALL"\nname="Bad"\nenabled=yes\nname="Never read"\n')
        self.assertEqual([rule["name"] for rule in parsed["rules"]], ["Good", "Bad"])
        self.assertIn("stops loading", parsed["problem"])
        self.assertTrue(parsed["rules"][1]["unparseable"])
        self.assertIn("Never read", parsed["rules"][1]["raw"])

    def test_invalid_header_aborts_like_thunderbird(self):
        parsed = filters.parse('version="9"\nname="Hdr"\ncondition="AND (\\"Bad Header\\",is,x)"\nname="After"\n')
        self.assertEqual([rule["name"] for rule in parsed["rules"]], ["Hdr"])
        self.assertIn("invalid header", parsed["problem"])

    def test_old_versions_add_manual_context_and_eof_value_is_empty(self):
        parsed = filters.parse('version="8"\nname="Old"\ntype="1"\ndescription="never closed')
        self.assertEqual(parsed["rules"][0]["type"]["runs"], ["incoming", "manual"])
        self.assertEqual(parsed["rules"][0]["description"], "")
        self.assertEqual(filters.parse("")["rules"], [])

    def test_integers_follow_thunderbird_to_integer(self):
        for text, expected in (("9", 9), (" 17 ", 17), ("\u00b2", 0), ("17abc", 0), ("x48", 48), ("-3", -3),
                               ("99999999999", 0), ("", 0)):
            self.assertEqual(filters._integer(text), expected, text)
        parsed = filters.parse('version="\u00b2"\nname="R"\ntype="\u00b2"\n')
        self.assertEqual(parsed["version"], 0)
        self.assertEqual(parsed["rules"][0]["type"], {"value": 16, "runs": ["manual"]})

    def test_or_search_is_bounded_to_the_current_term(self):
        scanned = []

        class Counting(str):
            def find(self, sub, start=0, end=None):
                if sub == "O":
                    scanned.append((end if end is not None else len(self)) - start)
                return str.find(self, sub, start, len(self) if end is None else end)
        text = "AND (subject,contains,x) " * 400 + "x" * 100_000
        terms, _ = filters._condition(Counting(text), filters.MAX_CONDITIONS)
        self.assertEqual(len(terms), 400)
        self.assertLess(sum(scanned), len(text))

    def test_rule_without_conditions_matches_every_message(self):
        for condition in ('condition=""\n', 'condition="AND (subject,contains,x"\n', ""):
            rule = filters.parse('name="Empty"\nenabled="yes"\naction="Delete"\n' + condition)["rules"][0]
            self.assertEqual((rule["match"], rule["conditions"]), ("all messages (no conditions)", []), condition)

    def test_condition_and_action_counts_are_bounded_in_linear_time(self):
        text = 'version="9"\nname="Many"\n' + 'condition="ALL"\n' * 200_000 + 'name="Next"\naction="Delete"\n'
        self.assertLess(len(text), filters.MAX_FILE_BYTES)
        began = time.monotonic()
        rules = filters.parse(text)["rules"]
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((rules[0]["unparseable"], rules[0]["enabled"]), (True, False))
        self.assertIn(f"more than {filters.MAX_CONDITIONS} conditions", rules[0]["reason"])
        self.assertEqual(rules[1]["actions"], [{"action": "Delete"}])
        line = 'condition="' + "AND (subject,contains,x) " * 100_000 + '"\n'
        began = time.monotonic()
        rule = filters.parse('name="Long"\n' + line)["rules"][0]
        self.assertLess(time.monotonic() - began, 5)
        self.assertIn("conditions", rule["reason"])
        rule = filters.parse('name="Acts"\n' + 'action="Delete"\n' * (filters.MAX_ACTIONS + 1))["rules"][0]
        self.assertIn(f"more than {filters.MAX_ACTIONS} actions", rule["reason"])


class ListFiltersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name) / "profile"
        account = self.profile / "ImapMail" / "imap.example.test-1"
        account.mkdir(parents=True)
        (self.profile / "ImapMail" / "imap.example.test-2").mkdir()
        (account / "msgFilterRules.dat").write_text(RULES, encoding="utf-8")
        write_prefs(self.profile, account_prefs())
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
        patcher = patch.dict(os.environ, {**environment, "TB_PROFILE": str(self.profile)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_account_and_one_account(self):
        result = {item["account_id"]: item for item in server.list_filters()["accounts"]}
        self.assertEqual(result["account1"]["count"], 6)
        self.assertEqual((result["account2"]["available"], result["account2"]["count"]), (True, 0))
        self.assertFalse(result["account3"]["available"])
        only = server.list_filters(account="personal@example.test")["accounts"]
        self.assertEqual([item["account_id"] for item in only], ["account2"])
        with self.assertRaises(ValueError):
            server.list_filters(account="nobody")

    def test_oversized_file_is_refused(self):
        with patch.object(filters, "MAX_FILE_BYTES", 10):
            entry = server.list_filters(account="account1")["accounts"][0]
        self.assertEqual((entry["available"], entry["reason"]), (False, "The filter file exceeds the 4 MiB read limit"))
        exact = self.profile / "ImapMail" / "imap.example.test-2" / "msgFilterRules.dat"
        exact.write_bytes(b"x" * 10)
        with patch.object(filters, "MAX_FILE_BYTES", 10):
            self.assertTrue(server.list_filters(account="account2")["accounts"][0]["available"])

    @unittest.skipIf(not hasattr(os, "mkfifo"), "needs FIFOs")
    def test_fifo_is_refused_without_blocking(self):
        os.mkfifo(self.profile / "ImapMail" / "imap.example.test-2" / "msgFilterRules.dat")
        result = {item["account_id"]: item for item in server.list_filters()["accounts"]}
        self.assertEqual(result["account2"]["reason"], "The filter file is not a regular file")
        self.assertEqual(result["account1"]["count"], 6)

    def test_one_failing_file_does_not_hide_other_accounts(self):
        real = filters.parse

        def parse(text):
            if "Boss" in text:
                raise ValueError("synthetic")
            return real(text)
        (self.profile / "ImapMail" / "imap.example.test-2" / "msgFilterRules.dat").write_text(
            'version="9"\nname="Other"\naction="Delete"\ncondition="ALL"\n')
        with patch.object(filters, "parse", parse):
            result = {item["account_id"]: item for item in server.list_filters()["accounts"]}
        self.assertEqual(result["account1"]["reason"], "The filter file could not be parsed")
        self.assertEqual(result["account2"]["rules"][0]["name"], "Other")

    def test_account_restrictions(self):
        with policy.context(policy.Policy(accounts={"account1"})):
            self.assertEqual([item["account_id"] for item in server.list_filters()["accounts"]], ["account1"])
            with self.assertRaises(policy.PolicyError):
                server.list_filters(account="account2")
        with policy.context(policy.Policy(accounts={"account1", "account2"})):
            with self.assertRaises(policy.PolicyError):
                server.list_filters()
            result = server.list_filters(account="account2")
            self.assertNotIn("Boss", json.dumps(result))
        with policy.context(policy.Policy(accounts={"account2"})):
            self.assertNotIn("Boss", json.dumps(server.list_filters()))

    def test_authorization_runs_before_prefs_even_with_no_accounts(self):
        from thunderbird_mcp import outgoing
        with patch.dict(os.environ, TB_MCP_TOOLS="search_email"), \
                patch.object(outgoing, "_prefs", side_effect=AssertionError("prefs read")), \
                self.assertRaises(policy.PolicyError):
            filters.list_filters()
        with patch.object(outgoing, "_prefs", return_value={}):
            self.assertEqual(filters.list_filters()["accounts"], [])

    def test_policy_and_toolset(self):
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"):
            server.list_filters(account="account1")
        self.assertEqual(policy.TOOL_CAPABILITIES["list_filters"], "read")
        self.assertIn("list_filters", policy.TOOLSETS["organize"])
        self.assertNotIn("list_filters", policy.TOOLSETS["core"])


if __name__ == "__main__":
    unittest.main()
