"""Synthetic mail stores exercise index stability without reading personal mail."""

import mailbox
import json
import os
import sqlite3
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import index, search, status


def mail(mid="one", subject="Project update", body="A synthetic project message.", **headers):
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.test>"
    msg["To"] = "Reader <reader@example.test>"
    msg["Subject"] = subject
    msg["Date"] = "Mon, 02 Nov 2026 10:00:00 +0000"
    if mid is not None:
        msg["Message-ID"] = f"<{mid}@example.test>"
    for name, value in headers.items():
        if name in msg:
            msg.replace_header(name, value)
        else:
            msg[name] = value
    msg.set_content(body)
    return msg


class FakeClock:
    """Stands in for time.monotonic; only a test's simulated slow step moves it.

    Patch it over ``time.monotonic`` itself, so every module reads the same
    clock: a time budget is then spent exactly where the test says, however
    slow the machine. SQLite's lock waits still take real time.
    """

    def __init__(self):
        self.now = time.monotonic()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class MailFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # Resolved, as the index records a profile: macOS temp directories are symlinked.
        self.root = Path(self.temporary.name).resolve()
        self.profile = self.root / "profile"
        self.account = self.profile / "ImapMail" / "example.test"
        self.account.mkdir(parents=True)
        self.db = self.root / "index.sqlite"

    def folder(self, name, messages):
        path = self.account / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        box = mailbox.mbox(path)
        try:
            for msg in messages:
                box.add(msg)
            box.flush()
        finally:
            box.close()
        Path(str(path) + ".msf").touch()
        return path

    def refresh(self, **kwargs):
        return index.reindex(db_path=self.db, profile=self.profile, **kwargs)

    def rows(self):
        conn = index.connect(self.db, read_only=True)
        try:
            return [dict(row) for row in conn.execute("SELECT * FROM emails ORDER BY id")]
        finally:
            conn.close()


class IndexTests(MailFixture):
    def test_attachment_text_stays_separate_and_refresh_removes_old_terms(self):
        message = mail(None, body="Ordinary body")
        message.add_attachment(b"attachmentonlyquasar", maintype="text", subtype="plain", filename="budget.txt")
        self.folder("INBOX", [message])
        self.refresh()
        before = self.rows()[0]
        self.assertEqual(before["body"].strip(), "Ordinary body")
        self.assertIn("attachmentonlyquasar", before["attachment_text"])
        self.assertEqual(json.loads(before["attachments_json"])[0]["status"], "extracted")
        self.assertEqual(before["attachment_count"], 1)
        self.assertEqual(before["attachments_indexed"], 1)
        plain = mail(None, body="Ordinary body")
        self.folder("INBOX", [plain])
        self.refresh()
        after = self.rows()[0]
        self.assertEqual(after["stable_key"], before["stable_key"])
        self.assertEqual(after["id"], before["id"])
        self.assertEqual(after["attachment_text"], "")
        conn = index.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'attachmentonlyquasar'").fetchone()[0], 0)
            conn.execute("INSERT INTO emails_fts(emails_fts,rank) VALUES('integrity-check',1)")
        finally:
            conn.close()

    def test_identity_parse_can_skip_attachment_extraction(self):
        message = mail()
        message.add_attachment(b"synthetic", maintype="text", subtype="plain", filename="note.txt")
        with patch.object(index, "summarise_message", side_effect=AssertionError("must not extract")):
            parsed = index.parse_message(message, extract_attachments=False)
        self.assertEqual(parsed.attachments_indexed, 0)
        self.assertEqual(parsed.attachment_count, 1)

    def test_v2_fts_migration_preserves_content_ids_and_refreshes_attachments(self):
        self.folder("INBOX", [mail("one", body="existingquasar")])
        self.refresh()
        original = self.rows()[0]
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            DROP TRIGGER emails_ai; DROP TRIGGER emails_ad; DROP TRIGGER emails_au;
            DROP TABLE emails_vocab; DROP TABLE emails_fts;
            CREATE VIRTUAL TABLE emails_fts USING fts5(subject,sender,recipients,body,content='emails',content_rowid='id');
            INSERT INTO emails_fts(emails_fts) VALUES('rebuild');
            CREATE VIRTUAL TABLE emails_vocab USING fts5vocab(emails_fts,'row');
            UPDATE folders SET schema_version=2;
            PRAGMA user_version=2;
        """)
        conn.close()
        conn = index.connect(self.db)
        try:
            row = dict(conn.execute("SELECT * FROM emails").fetchone())
            self.assertEqual(row, original)
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'existingquasar'").fetchone()[0], 1)
            self.assertIn("attachment_text", {r[1] for r in conn.execute("PRAGMA table_info(emails_fts)")})
            conn.execute("INSERT INTO emails_fts(emails_fts,rank) VALUES('integrity-check',1)")
        finally:
            conn.close()
        self.assertEqual(self.refresh().folders_indexed, 1)
        self.assertEqual(self.rows()[0]["id"], original["id"])

    def test_failed_fts_migration_rolls_back_search_index(self):
        self.folder("INBOX", [mail(body="retainedquasar")])
        self.refresh()
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            DROP TRIGGER emails_ai; DROP TRIGGER emails_ad; DROP TRIGGER emails_au;
            DROP TABLE emails_vocab; DROP TABLE emails_fts;
            CREATE VIRTUAL TABLE emails_fts USING fts5(subject,sender,recipients,body,content='emails',content_rowid='id');
            INSERT INTO emails_fts(emails_fts) VALUES('rebuild');
            CREATE VIRTUAL TABLE emails_vocab USING fts5vocab(emails_fts,'row');
            PRAGMA user_version=2;
        """)
        conn.close()

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql.startswith("CREATE TRIGGER emails_ai"):
                    raise sqlite3.OperationalError("Synthetic interrupted migration")
                return super().execute(sql, *args, **kwargs)

        conn = sqlite3.connect(self.db, factory=FailingConnection)
        conn.row_factory = sqlite3.Row
        with self.assertRaises(sqlite3.OperationalError):
            index._migrate(conn)
        conn.close()
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'retainedquasar'").fetchone()[0], 1)
            self.assertNotIn("attachment_text", {r[1] for r in conn.execute("PRAGMA table_info(emails_fts)")})
        finally:
            conn.close()

    def test_incremental_and_full_refresh_keep_ids_and_references(self):
        self.folder("INBOX", [mail("one"), mail(None, body="No Message-ID")])
        self.refresh()
        before = {r["stable_key"]: r["id"] for r in self.rows()}
        self.folder("INBOX", [mail("one"), mail(None, body="No Message-ID"), mail("two")])
        self.refresh()
        self.assertTrue(before.items() <= {r["stable_key"]: r["id"] for r in self.rows()}.items())
        self.refresh(full=True)
        self.assertTrue(before.items() <= {r["stable_key"]: r["id"] for r in self.rows()}.items())
        self.assertEqual(self.refresh().folders_skipped, 1)

    def test_removed_ids_are_never_reused(self):
        self.folder("INBOX", [mail("one"), mail("two")])
        self.refresh()
        deleted_id = self.rows()[-1]["id"]
        self.folder("INBOX", [mail("one")])
        self.refresh()
        self.folder("INBOX", [mail("one"), mail("three")])
        self.refresh()
        self.assertGreater(self.rows()[-1]["id"], deleted_id)

    def test_body_changes_update_fts_without_changing_identity(self):
        self.folder("INBOX", [mail(body="beforetoken")])
        self.refresh()
        before = self.rows()[0]
        self.folder("INBOX", [mail(body="aftertoken")])
        self.refresh()
        self.assertEqual(self.rows()[0]["id"], before["id"])
        conn = index.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'beforetoken'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'aftertoken'").fetchone()[0], 1)
            conn.execute("INSERT INTO emails_fts(emails_fts,rank) VALUES('integrity-check',1)")
        finally:
            conn.close()

    def test_parse_failure_preserves_previous_folder_transaction(self):
        self.folder("INBOX", [mail()])
        self.refresh()
        original = self.rows()
        with patch.object(index, "_iter_messages", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                self.refresh(full=True)
        self.assertEqual(self.rows(), original)

    def test_changing_folder_is_deferred(self):
        path = self.folder("INBOX", [mail()])
        self.refresh()
        original = self.rows()
        parser = index._iter_messages
        def changing(source, **options):
            yield from parser(source, **options)
            with path.open("ab") as stream:
                stream.write(b"\n")
        with patch.object(index, "_iter_messages", side_effect=changing):
            self.assertEqual(self.refresh(full=True).folders_deferred, 1)
        self.assertEqual(self.rows(), original)

    def test_deleted_thunderbird_messages_are_not_indexed(self):
        self.folder("INBOX", [mail("one"), mail("two", **{"X-Mozilla-Status": "0008"})])
        self.refresh()
        self.assertEqual(len(self.rows()), 1)

    def audits(self):
        conn = index.connect(self.db, read_only=True)
        try:
            return status.folder_audits(conn)
        finally:
            conn.close()

    def break_parsing_of(self, subject):
        """Make the email parser fail on one message, as it does on some malformed headers."""
        real = index.parse_message

        def parse(message, **options):
            if message["subject"] == subject:
                raise IndexError("string index out of range: " + subject)
            return real(message, **options)
        return patch.object(index, "parse_message", side_effect=parse)

    def test_each_parsed_folder_reports_what_its_file_holds_and_what_was_skipped(self):
        self.folder("INBOX", [mail("one"), mail("two", **{"X-Mozilla-Status": "0008"}),
                              mail("three", **{"X-Mozilla-Status": "0009"})])
        self.folder("Sent", [mail("four")])
        stats = self.refresh()
        inbox = stats.audits["example.test/INBOX"]
        self.assertEqual((inbox.found, inbox.skipped, inbox.examples), (3, {"deleted": 2}, []))
        self.assertEqual(self.audits(), {"example.test/INBOX": {"in_file": 3, "skipped": {"deleted": 2}},
                                         "example.test/Sent": {"in_file": 1}})
        # An unchanged folder is not parsed again and keeps its record.
        self.assertEqual(self.refresh().audits, {})
        self.assertEqual(len(self.audits()), 2)

    def test_a_message_the_parser_fails_on_is_skipped_and_located_without_stopping_the_refresh(self):
        path = self.folder("INBOX", [mail("one"), mail("bad", subject="Broken"), mail("three")])
        self.folder("Sent", [mail("four")])
        with self.break_parsing_of("Broken"):
            stats = self.refresh()
        # The folder's other messages and the folders after it are indexed.
        self.assertEqual(sorted(row["message_id"] for row in self.rows()),
                         ["<four@example.test>", "<one@example.test>", "<three@example.test>"])
        audit = stats.audits["example.test/INBOX"]
        self.assertEqual((audit.found, audit.skipped), (3, {"unparseable": 1}))
        [where] = audit.examples
        # Located by position and error type only: an error's text can quote the message.
        self.assertEqual(set(where), {"reason", "offset", "bytes", "error"})
        self.assertEqual((where["reason"], where["error"]), ("unparseable", "IndexError"))
        data = path.read_bytes()
        self.assertIn(b"Subject: Broken", data[where["offset"]:where["offset"] + where["bytes"]])
        self.assertNotIn(b"Subject: Project update", data[where["offset"]:where["offset"] + where["bytes"]])

    def test_attachments_that_cannot_be_read_do_not_cost_the_message(self):
        from thunderbird_mcp import attachments, status
        message = mail("report", subject="Report", body="Quarterly numbers")
        message.add_attachment(b"figures", maintype="text", subtype="plain", filename="figures.txt")
        self.folder("INBOX", [message])
        # At search time attachments are not extracted, so the message is indexed without them.
        with patch.object(attachments, "extract_message", side_effect=TypeError("a defect, or a part it cannot describe")):
            self.refresh(deadline=time.monotonic() + 30)
            before = self.rows()
            # The full refresh that follows extracts, and fails: the message stays, marked.
            stats = self.refresh(full=True)
        [row] = self.rows()
        self.assertEqual((row["id"], row["subject"], row["attachment_count"]), (before[0]["id"], "Report", 1))
        self.assertEqual(stats.audits["example.test/INBOX"].skipped, {})
        self.assertEqual([entry["status"] for entry in json.loads(row["attachments_json"])], ["error"])
        with patch.dict(os.environ, {"TB_MAIL_INDEX_DB": str(self.db), "TB_PROFILE": str(self.profile)}):
            self.assertEqual(status.mail_status()["attachments"]["extraction_statuses"], {"error": 1})
        # Extraction works again: the next full parse reads the attachment.
        self.refresh(full=True)
        self.assertIn("figures", self.rows()[0]["attachment_text"])

    def test_only_what_the_parser_raises_skips_a_message(self):
        self.folder("INBOX", [mail("one"), mail("two")])
        self.refresh()
        before = self.rows()
        Path(self.account / "INBOX").touch()
        # Out of memory, a failing disk, a defect: not a property of the message. The folder stops as it was.
        for error in (MemoryError(), OSError("disk trouble"), RuntimeError("defect"), AssertionError("defect")):
            with self.subTest(error=type(error).__name__):
                self.folder("INBOX", [mail("one"), mail("two"), mail("three")])
                with patch.object(index, "parse_message", side_effect=error), self.assertRaises(type(error)):
                    self.refresh()
                self.assertEqual(self.rows(), before)
        self.assertEqual(self.refresh().messages_added, 3)

    def test_skipped_messages_count_against_the_time_a_search_may_spend(self):
        self.folder("INBOX", [mail("one")])
        self.refresh()
        before = self.rows()
        self.folder("INBOX", [mail(f"bad{n}", subject="Broken") for n in range(3)])
        clock = FakeClock()
        real = index.parse_message

        def slow(message, **options):  # each failing message takes two seconds to fail
            clock.advance(2)
            return real(message, **options)
        with patch.object(time, "monotonic", clock), self.break_parsing_of("Broken"), \
                patch.object(index, "parse_message", side_effect=slow) as parsed:
            stats = self.refresh(deadline=clock() + 3)
        self.assertEqual(parsed.call_count, 2)  # the third is not started after the budget is spent
        self.assertEqual(stats.unrefreshed, ["example.test/INBOX"])
        self.assertEqual(self.rows(), before)  # and nothing was committed

    def test_only_the_first_skipped_messages_are_located_and_all_are_counted(self):
        self.folder("INBOX", [mail(f"bad{n}", subject="Broken") for n in range(4)])
        with self.break_parsing_of("Broken"), patch.object(index, "SKIP_EXAMPLES", 2):
            audit = self.refresh().audits["example.test/INBOX"]
        self.assertEqual((audit.skipped, len(audit.examples)), ({"unparseable": 4}, 2))

    def test_a_file_that_cannot_be_read_still_stops_the_refresh(self):
        self.folder("INBOX", [mail("one")])
        with patch.object(index, "parse_message", side_effect=OSError("disk trouble")), self.assertRaises(OSError):
            self.refresh()

    def test_parse_record_follows_its_folder(self):
        inbox = self.folder("INBOX", [mail("one")])
        sent = self.folder("Sent", [mail("two")])
        self.refresh()
        # A writer that does not know the record (an older version) re-parses
        # the folder: the record no longer belongs to the folder's row.
        conn = index.connect(self.db)
        try:
            conn.execute("UPDATE folders SET size=size+1 WHERE folder='example.test/INBOX'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(list(self.audits()), ["example.test/Sent"])
        sent.unlink()
        self.refresh()
        conn = index.connect(self.db, read_only=True)
        try:
            self.assertEqual([row[0] for row in conn.execute("SELECT folder FROM folder_audit")], ["example.test/INBOX"])
        finally:
            conn.close()
        self.assertEqual(self.audits(), {"example.test/INBOX": {"in_file": 1}})

    def test_missing_message_id_fallback_distinguishes_bodies(self):
        self.folder("INBOX", [mail(None, body="first"), mail(None, body="second")])
        self.refresh()
        self.assertEqual(len({r["stable_key"] for r in self.rows()}), 2)

    def test_new_database_has_private_permissions(self):
        self.folder("INBOX", [mail()])
        self.refresh()
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_legacy_schema_migrates_without_losing_id(self):
        conn = sqlite3.connect(self.db)
        conn.executescript("""CREATE TABLE emails(id INTEGER PRIMARY KEY,folder TEXT,sender TEXT,
            recipients TEXT,subject TEXT,date_ts INTEGER,message_id TEXT,body TEXT);
            CREATE TABLE folders(folder TEXT PRIMARY KEY,path TEXT,size INTEGER,mtime REAL,count INTEGER,indexed_at INTEGER);
            INSERT INTO emails VALUES(42,'example/INBOX','sender','reader','Legacy',0,'<legacy@example.test>','old body');""")
        conn.close()
        conn = index.connect(self.db)
        try:
            row = conn.execute("SELECT * FROM emails").fetchone()
            self.assertEqual(row["id"], 42)
            self.assertEqual(row["stable_key"], "mid:<legacy@example.test>")
            self.assertEqual(conn.execute("SELECT count(*) FROM emails_fts WHERE emails_fts MATCH 'Legacy'").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], index.SCHEMA_VERSION)
        finally:
            conn.close()


class FolderScopedReindexTests(MailFixture):
    def subjects(self):
        return sorted((row["folder"], row["subject"]) for row in self.rows())

    def test_scoped_run_parses_only_the_chosen_folder_and_keeps_the_rest(self):
        self.folder("INBOX", [mail("in1", "Inbox one")])
        self.folder("Archive", [mail("ar1", "Archive one")])
        self.refresh()
        inbox = self.folder("INBOX", [mail("in1", "Inbox one"), mail("in2", "Inbox two")])
        self.folder("Archive", [mail("ar1", "Archive one"), mail("ar2", "Archive two")])
        parsed = []
        original = index._iter_messages

        def recording(path, **options):
            parsed.append(path)
            return original(path, **options)

        with patch.object(index, "_iter_messages", side_effect=recording):
            stats = self.refresh(folder="example.test/INBOX")
        self.assertEqual(parsed, [inbox])
        self.assertEqual((stats.folders_indexed, stats.folders_skipped), (1, 0))
        self.assertEqual(self.subjects(), [
            ("example.test/Archive", "Archive one"),
            ("example.test/INBOX", "Inbox one"), ("example.test/INBOX", "Inbox two")])
        self.assertEqual(self.refresh().folders_indexed, 1)
        self.assertIn(("example.test/Archive", "Archive two"), self.subjects())

    def test_folder_can_be_selected_by_path(self):
        inbox = self.folder("INBOX", [mail("in1", "Inbox one")])
        self.folder("Archive", [mail("ar1", "Archive one")])
        self.assertEqual(self.refresh(folder=str(inbox)).folders_indexed, 1)
        self.assertEqual(self.subjects(), [("example.test/INBOX", "Inbox one")])
        self.assertEqual(self.refresh(folder=os.path.relpath(inbox)).folders_skipped, 1)

    def test_unknown_folder_is_an_error_and_changes_nothing(self):
        self.folder("INBOX", [mail("in1", "Inbox one")])
        self.refresh()
        self.folder("INBOX", [mail("in1", "Inbox one"), mail("in2", "Inbox two")])
        with self.assertRaisesRegex(ValueError, "example.test/Missing"):
            self.refresh(folder="example.test/Missing")
        self.assertEqual(self.subjects(), [("example.test/INBOX", "Inbox one")])

    def test_unknown_folder_does_not_create_an_index(self):
        self.folder("INBOX", [mail("in1", "Inbox one")])
        with self.assertRaises(ValueError):
            self.refresh(folder="example.test/Missing")
        self.assertFalse(self.db.exists())

    def test_emptied_folder_is_dropped_rather_than_unknown(self):
        inbox = self.folder("INBOX", [mail("in1", "Inbox one")])
        self.folder("Archive", [mail("ar1", "Archive one")])
        self.refresh()
        inbox.write_bytes(b"")
        self.assertEqual(self.refresh(folder="example.test/INBOX").folders_indexed, 0)
        self.assertEqual(self.subjects(), [("example.test/Archive", "Archive one")])
        with self.assertRaises(ValueError):
            self.refresh(folder="example.test/INBOX")

    def test_scoped_first_run_leaves_the_build_marked_incomplete(self):
        self.folder("INBOX", [mail("in1", "Inbox one")])
        self.folder("Archive", [mail("ar1", "Archive one")])
        self.refresh(folder="example.test/INBOX")
        self.assertTrue(index.build_incomplete(self.db))
        self.refresh()
        self.assertFalse(index.build_incomplete(self.db))


class OrphanedRowsTests(MailFixture):
    """Rows whose folder has neither a folder record nor a file, as an upgraded index can hold."""

    def setUp(self):
        super().setUp()
        self.folder("INBOX", [mail("in1", "Inbox one")])
        self.archive = self.folder("Archive", [mail("ar1", "Archive one", **{"In-Reply-To": "<in1@example.test>"})])
        self.refresh()
        self.forget("example.test/Archive")

    def forget(self, name):
        conn = index.connect(self.db)
        conn.execute("DELETE FROM folders WHERE folder=?", (name,))
        conn.commit()
        conn.close()

    def links(self):
        conn = index.connect(self.db, read_only=True)
        try:
            return conn.execute("SELECT count(*) FROM message_links").fetchone()[0]
        finally:
            conn.close()

    def folders(self):
        return sorted({row["folder"] for row in self.rows()})

    def test_full_refresh_removes_rows_of_a_folder_with_no_record_and_no_file(self):
        self.archive.unlink()
        Path(str(self.archive) + ".msf").unlink()
        self.assertEqual(self.links(), 1)
        # Not at search time.
        self.refresh(deadline=time.monotonic() + 30)
        self.assertEqual(self.folders(), ["example.test/Archive", "example.test/INBOX"])
        # Its state cannot be read: the note says what a reindex does about it.
        found = search.search("", use=("fts",), db_path=self.db, unread=True)
        self.assertIn("1 are in folders the index has no record of", found.diagnostics["state"]["note"])
        self.assertNotIn("has not visited yet", found.diagnostics["state"]["note"])
        # A missing profile is an error, not a profile without folders.
        with patch.dict(os.environ, {"TB_PROFILE": str(self.root / "missing")}), self.assertRaises(FileNotFoundError):
            index.reindex(db_path=self.db)
        self.assertEqual(self.folders(), ["example.test/Archive", "example.test/INBOX"])
        stats = self.refresh(folder="example.test/INBOX")
        self.assertEqual((stats.folders_removed, stats.messages_removed), (1, 1))
        self.assertEqual(self.folders(), ["example.test/INBOX"])
        self.assertEqual(self.links(), 0)
        self.assertEqual(self.refresh().folders_removed, 0)

    def test_rows_of_a_folder_still_on_disk_are_kept_and_reindexed(self):
        # A run limited to other folders must not take an unlisted folder for a gone one.
        stats = self.refresh(only={"example.test/INBOX"})
        self.assertEqual((stats.folders_removed, stats.messages_removed), (0, 0))
        self.assertEqual(self.folders(), ["example.test/Archive", "example.test/INBOX"])
        archive_id = next(row["id"] for row in self.rows() if row["folder"] == "example.test/Archive")
        self.assertEqual(self.refresh().folders_indexed, 1)
        self.assertEqual(next(row["id"] for row in self.rows() if row["folder"] == "example.test/Archive"), archive_id)


class AbsentStoreTests(MailFixture):
    """A folder that is not on disk is gone only if the mail store that held it is there to say so."""

    def setUp(self):
        super().setUp()
        self.folder("INBOX", [mail("in1", "Inbox one"), mail("in2", "Inbox two")])
        self.folder("Archive", [mail("ar1", "Archive one")])
        self.imap, self.account = self.account, self.profile / "Mail" / "Local Folders"
        self.account.mkdir(parents=True)
        self.folder("Notes", [mail("note", "A note")])
        self.account = self.imap
        self.refresh()

    def folders(self):
        return sorted({row["folder"] for row in self.rows()})

    def outcome(self, stats):
        return stats.folders_removed, stats.messages_removed, stats.folders_kept, stats.messages_kept

    def test_another_profile_without_mail_removes_nothing(self):
        # TB_PROFILE set in the shell that built the index but not for this process,
        # and auto-detection finds an empty profile.
        other = self.root / "stub.default"
        other.mkdir()
        before = self.rows()
        with self.assertRaisesRegex(index.ProfileChanged, f"TB_PROFILE={self.profile}"):
            index.reindex(db_path=self.db, profile=other)
        # The indexed profile is not on disk either (unmounted, say): still not the empty profile's index.
        away = self.root / "profile.away"
        self.profile.rename(away)
        with self.assertRaisesRegex(index.ProfileChanged, "not on disk now"):
            index.reindex(db_path=self.db, profile=other)
        self.assertEqual(self.rows(), before)
        away.rename(self.profile)
        # The right profile again: nothing to re-parse, nothing lost.
        stats = self.refresh()
        self.assertEqual((stats.folders_indexed, stats.messages_added, *self.outcome(stats)), (0, 0, 0, 0, 0, 0))
        # Not even a full rebuild trades the index for a profile without mail.
        with self.assertRaisesRegex(FileNotFoundError, "No mail folders were found"):
            index.reindex(db_path=self.db, profile=other, full=True)
        self.assertEqual(self.rows(), before)

    def test_another_profile_with_mail_replaces_the_index_only_in_a_full_rebuild(self):
        other = self.root / "other.default"
        self.account = other / "ImapMail" / "elsewhere.test"
        self.account.mkdir(parents=True)
        self.folder("INBOX", [mail("new", "Other profile")])
        before = self.rows()
        with self.assertRaises(index.ProfileChanged):
            index.reindex(db_path=self.db, profile=other)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.outcome(index.reindex(db_path=self.db, profile=other, full=True)), (3, 4, 0, 0))
        self.assertEqual(self.folders(), ["elsewhere.test/INBOX"])

    def test_missing_mail_directory_keeps_its_folders_and_a_deleted_folder_still_goes(self):
        away = self.profile / "ImapMail.away"
        (self.profile / "ImapMail").rename(away)  # unmounted, or moved for a moment
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 2, 3))
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.outcome(self.refresh(folder="Local Folders/Notes")), (0, 0, 2, 3))  # a scoped run too
        away.rename(self.profile / "ImapMail")
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 0, 0))
        # Thunderbird deleted the folder: its file is gone, its mail directory is not.
        (self.imap / "Archive").unlink()
        self.assertEqual(self.outcome(self.refresh()), (1, 1, 0, 0))
        self.assertEqual(self.folders(), ["Local Folders/Notes", "example.test/INBOX"])

    def test_account_directory_named_by_the_profile_but_absent_keeps_its_folders(self):
        prefs = self.profile / "prefs.js"
        prefs.write_text('user_pref("mail.server.server1.directory-rel", "[ProfD]ImapMail/example.test");\n')
        away = self.profile / "example.test.away"
        self.imap.rename(away)
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 2, 3))
        # The account was removed from Thunderbird, mail included: nothing names its directory any more.
        # With another account's directory beside it, ImapMail is plainly there and the folders go.
        prefs.write_text("")
        (self.profile / "ImapMail" / "other.test").mkdir()
        self.assertEqual(self.outcome(self.refresh()), (2, 3, 0, 0))
        self.assertEqual(self.folders(), ["Local Folders/Notes"])

    def test_removing_the_only_account_of_a_store_leaves_what_an_unmounted_volume_leaves(self):
        # ImapMail is there with nothing in it: the last account removed with its mail, or a mount
        # point. The index cannot tell, so it keeps the folders and says how to drop them.
        self.imap.rename(self.profile / "example.test.away")
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 2, 3))
        self.assertEqual(self.outcome(self.refresh(full=True)), (2, 3, 0, 0))

    def test_moved_profile_with_a_stale_absolute_directory_still_drops_a_deleted_folder(self):
        # prefs.js names the account's directory twice; after a move only the relative entry is right.
        (self.profile / "prefs.js").write_text(
            'user_pref("mail.server.server1.directory-rel", "[ProfD]ImapMail/example.test");\n'
            f'user_pref("mail.server.server1.directory", "{self.profile}/ImapMail/example.test");\n')
        moved = self.root / "moved"
        self.profile.rename(moved)
        with self.assertRaises(index.ProfileChanged):  # a moved profile is another directory
            index.reindex(db_path=self.db, profile=moved)
        index.reindex(db_path=self.db, profile=moved, full=True)
        # The old place in prefs.js is absent for good: it must not hold a deleted folder's rows back.
        (moved / "ImapMail" / "example.test" / "Archive").unlink()
        self.assertEqual(self.outcome(index.reindex(db_path=self.db, profile=moved)), (1, 1, 0, 0))
        self.assertEqual(self.folders(), ["Local Folders/Notes", "example.test/INBOX"])

    def test_mail_directory_that_cannot_be_looked_at_counts_as_absent_and_raises_nothing(self):
        (self.profile / "prefs.js").write_text(
            f'user_pref("mail.server.server9.directory", "{self.root}/unreadable/acct");\n')
        (self.imap / "Archive").unlink()

        def is_dir(path):
            if "unreadable" in str(path):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)
        real = Path.is_dir
        with patch.object(Path, "is_dir", is_dir):
            self.assertEqual(self.outcome(self.refresh()), (1, 1, 0, 0))
        self.assertFalse(index.build_incomplete(self.db))

    def test_account_directory_that_is_an_empty_mount_point_keeps_its_folders(self):
        # An account with its own directory on another volume (Server Settings > Local Directory).
        mount = self.root / "volume" / "acct"
        self.account = mount
        mount.mkdir(parents=True)
        self.folder("INBOX", [mail("ext", "On the other volume")])
        (mount / "msgFilterRules.dat").touch()
        prefs = self.profile / "prefs.js"
        prefs.write_text(f'user_pref("mail.server.server5.directory", "{mount}");\n')
        self.assertEqual(self.refresh().messages_added, 1)
        # Unmounted: the directory is still there, with nothing in it.
        away = self.root / "volume" / "acct.away"
        mount.rename(away)
        mount.mkdir()
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 1, 1))
        mount.rmdir()
        away.rename(mount)
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 0, 0))
        # The folder deleted in Thunderbird while the volume is mounted goes as before.
        (mount / "INBOX").unlink()
        self.assertEqual(self.outcome(self.refresh()), (1, 1, 0, 0))

    def test_folder_that_is_the_unavailable_directory_itself_is_kept(self):
        # An account directory outside the profile can itself be the folder: a Maildir with no folder above it.
        volume = self.root / "volume"
        direct, inner, boxes = volume / "direct", volume / "nested", volume / "boxes"
        for folder in (direct, inner / "INBOX"):
            for part in ("cur", "new", "tmp"):
                (folder / part).mkdir(parents=True)
            (folder / "cur" / "1.M1.host:2,S").write_bytes(mail(folder.parent.name + folder.name).as_bytes())
        self.account = boxes
        boxes.mkdir()
        self.folder("INBOX", [mail("boxed", "In an mbox on the volume")])
        (self.profile / "prefs.js").write_text("".join(
            f'user_pref("mail.server.server{number}.directory", "{directory}");\n'
            for number, directory in enumerate((direct, inner, boxes), 5)))
        self.assertEqual(self.refresh().messages_added, 3)
        external = sorted(name for name in self.folders() if not name.startswith(("example.test", "Local Folders")))
        self.assertEqual(external, ["boxes/INBOX", "direct", "nested/INBOX"])
        before = self.rows()
        away = self.root / "volume.away"
        volume.rename(away)  # not mounted
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 3, 3))
        self.assertEqual(self.rows(), before)
        # Mounted elsewhere, its mount points left empty: the same.
        for directory in (direct, inner, boxes):
            directory.mkdir(parents=True)
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 3, 3))
        self.assertEqual(self.rows(), before)

    def test_profiles_own_mail_root_that_is_an_empty_mount_point_keeps_its_folders(self):
        # Mail is a volume of its own; its account directory there is named by no preference.
        self.account = self.profile / "Mail" / "old"
        self.account.mkdir()
        self.folder("INBOX", [mail("old", "On the Mail volume")])
        self.refresh()
        mail_root, away = self.profile / "Mail", self.profile / "Mail.away"
        mail_root.rename(away)
        mail_root.mkdir()  # the mount point, with the volume not mounted
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 2, 2))
        mail_root.rmdir()
        away.rename(mail_root)
        self.assertEqual(self.outcome(self.refresh()), (0, 0, 0, 0))

    def test_emptied_profile_drops_its_own_folders(self):
        # Every folder of this very profile is gone while its mail directories remain.
        for path in (self.imap / "INBOX", self.imap / "Archive", self.profile / "Mail" / "Local Folders" / "Notes"):
            path.unlink()
        self.assertEqual(self.outcome(self.refresh()), (3, 4, 0, 0))
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
