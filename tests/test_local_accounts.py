"""Local search scoped to accounts that are not IMAP: Local Folders and POP3."""

import os
import unittest
from unittest.mock import patch

from thunderbird_mcp import outgoing, policy, server
from test_state import READ, StateFixture, stored


class LocalAccountScopeTests(StateFixture):
    def setUp(self):
        super().setUp()
        self.store("Mail/pop.example.test/Inbox", stored("pop-unread", 0), stored("pop-read", READ))
        self.assertEqual(server.reindex()["folders_indexed"], 3)

    def test_search_and_folder_listing_accept_a_local_folders_or_pop3_account(self):
        for account, store, unread in (("account3", "Local Folders", ["<both@example.test>", "<unread@example.test>"]),
                                       ("account4", "pop.example.test", ["<pop-unread@example.test>"])):
            with self.subTest(account=account):
                result = self.find("wombat", account=account)
                self.assertEqual({row["folder_path"].split("/")[0] for row in result["results"]}, {store})
                self.assertEqual(self.found(self.find(account=account, unread=True, deduplicate_threads=False)), unread)
                self.assertNotIn("error", self.find(account=account, unread=True))
                page = server.search_page("wombat", account=account, deduplicate_threads=False)
                self.assertEqual(page["count"], len(result["results"]))
                folders = server.list_folders(account=account)["folders"]
                self.assertEqual(len(folders), 1)
        # The IMAP account is scoped as before.
        self.assertEqual({row["folder_path"] for row in self.find("wombat", account="account1")["results"]},
                         {"imap.example.test-1/INBOX"})

    def test_what_needs_imap_or_smtp_still_refuses_a_local_account(self):
        with self.assertRaisesRegex(ValueError, "not an IMAP account"):
            outgoing.account_config("account3")
        with self.assertRaisesRegex(ValueError, "not an IMAP account"):
            server.search_live_email("wombat", account="account4")
        with self.assertRaisesRegex(ValueError, "Unknown Thunderbird account"):
            self.find("wombat", account="account9")

    def test_account_restriction_still_applies(self):
        with patch.dict(os.environ, {"TB_MCP_ACCOUNTS": "account1"}):
            with self.assertRaises(policy.PolicyError):
                self.find("wombat", account="account3")
        with patch.dict(os.environ, {"TB_MCP_ACCOUNTS": "account3"}):
            self.assertEqual(len(self.find("wombat", account="account3")["results"]), 4)
            # One permitted account is the scope when none is named.
            self.assertEqual({row["folder_path"].split("/")[0] for row in self.find("wombat")["results"]},
                             {"Local Folders"})


if __name__ == "__main__":
    unittest.main()
