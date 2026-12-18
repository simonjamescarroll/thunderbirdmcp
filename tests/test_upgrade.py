"""What a running MCP server does about an index upgraded from a version without tail state."""

import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from thunderbird_mcp import index, server
from test_index import MailFixture, mail


class UpgradedIndexStartupTests(MailFixture):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {"TB_PROFILE": str(self.profile), "TB_MAIL_INDEX_DB": str(self.db)},
                                 clear=True)
        for context in (environment, patch.dict(server._build, clear=True),
                        patch.object(server, "_background_builds", False), patch.object(server.mcp, "run")):
            context.start()
            self.addCleanup(context.stop)
        self.folder("INBOX", [mail("one", body="Wombat budget")])
        self.folder("Archive", [mail("two", body="Wombat history")])
        self.refresh()

    def downgrade_to_version_3(self):
        conn = sqlite3.connect(self.db)
        for column in ("tail_size", "dir_mtime", "anchor_id", "anchor_offset", "anchor_length", "anchor_digest",
                       "tail_base_size", "tail_base_mtime"):
            conn.execute(f"ALTER TABLE folders DROP COLUMN {column}")
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()

    def start(self):
        server.main([])
        deadline = time.monotonic() + 30
        while server._build and not server._build.get("finished") and time.monotonic() < deadline:
            time.sleep(.02)

    def test_server_start_records_the_tail_state_an_upgraded_index_lacks(self):
        self.assertFalse(index.tail_state_missing(self.db))
        self.downgrade_to_version_3()
        index.connect(self.db).close()  # What a search migrates, without tail state.
        self.assertTrue(index.tail_state_missing(self.db))
        self.start()
        self.assertNotIn("error", server._build["outcome"])
        self.assertFalse(index.tail_state_missing(self.db))
        # While it ran, a search was told of a refresh of an index that is whole, not of a build.
        with patch.dict(server._build, {"finished": None}):
            notice = server.search_email("wombat", semantic=False)["notice"]
        self.assertIn("is being refreshed", notice)
        self.assertIn("results come from the index as it was", notice)
        # Nothing to record: no refresh at the next start.
        server._build.clear()
        with patch.object(server, "_start_background_build") as started:
            server.main([])
        started.assert_not_called()

    def test_server_start_under_another_profile_keeps_the_index_and_says_so(self):
        # The index was built with TB_PROFILE set in a shell; the MCP client starts
        # the server without it and an empty profile is found instead.
        self.downgrade_to_version_3()
        other = self.root / "stub.default"
        other.mkdir()
        with patch.dict(os.environ, {"TB_PROFILE": str(other)}):
            self.start()
            # The refresh at start refuses, and says which profile the index is from.
            self.assertIn(f"TB_PROFILE={self.profile}", server._build["outcome"]["error"])
            found = server.search_email("wombat", semantic=False, deduplicate_threads=False)
            self.assertEqual(found["count"], 2)
            self.assertIn("no downloaded mail folders", found["freshness"]["error"])
            self.assertNotIn("current", found["freshness"])
            with self.assertRaisesRegex(index.ProfileChanged, "tbmail reindex --full"):
                server.reindex()
            # The indexed profile off disk as well: its mail stays, and the result says why.
            away = self.root / "profile.away"
            self.profile.rename(away)
            kept = server.reindex()
            self.assertEqual((kept["folders_kept"], kept["messages_kept"]), (2, 2))
            self.assertIn("set TB_PROFILE", kept["notice"])
            self.assertIn("tbmail reindex --full", kept["notice"])
            away.rename(self.profile)
        found = server.search_email("wombat", semantic=False, deduplicate_threads=False)
        self.assertEqual((found["count"], found["freshness"]["current"]), (2, True))

    def test_no_refresh_at_start_where_indexing_is_not_permitted(self):
        self.downgrade_to_version_3()
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "search_email"}), \
                patch.object(server, "_start_background_build") as started:
            server.main([])
        started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
