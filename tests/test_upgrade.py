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
        # Nothing to record: no refresh at the next start.
        server._build.clear()
        with patch.object(server, "_start_background_build") as started:
            server.main([])
        started.assert_not_called()

    def test_no_refresh_at_start_where_indexing_is_not_permitted(self):
        self.downgrade_to_version_3()
        with patch.dict(os.environ, {"TB_MCP_TOOLS": "search_email"}), \
                patch.object(server, "_start_background_build") as started:
            server.main([])
        started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
