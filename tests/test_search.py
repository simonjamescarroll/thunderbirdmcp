"""Search filtering, vector cache invalidation, and model failure recovery."""

import json
import shutil
import os
import tempfile
import unittest
from pathlib import Path

import numpy as np
from unittest.mock import patch

from thunderbird_mcp import index, search
from test_index import MailFixture, mail


class SearchTests(MailFixture):
    def setUp(self):
        super().setUp()
        self.folder("INBOX", [mail("one", body="alpha quasar", **{"To": "reader@example.test", "Date": "Mon, 02 Nov 2026 10:00:00 +0000"}),
                              mail("two", body="beta nebula", **{"To": "other@example.test", "Date": "Sun, 01 Nov 2026 10:00:00 +0000"})])
        self.refresh()

    def find(self, query, **kwargs):
        return search.search(query, use=("fts",), db_path=self.db, **kwargs)

    def test_attachment_content_filename_and_presence_filters(self):
        message = mail("attachment", body="ordinarybody")
        message.add_attachment(b"quasarbudget costs 42", maintype="text", subtype="plain", filename="lunar-budget.txt")
        message.add_attachment(b"synthetic image", maintype="image", subtype="png", filename="diagram.png")
        self.folder("INBOX", [message, mail("plain", body="plainbody")])
        self.refresh()
        found = self.find("quasarbudget")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["match_source"], "attachment")
        self.assertIn("quasarbudget", found[0]["snippet"])
        self.assertEqual(found[0]["attachment_count"], 2)
        self.assertEqual(found[0]["attachments"][1]["status"], "unsupported")
        self.assertEqual(len(self.find("ordinarybody quasarbudget")), 1)
        self.assertEqual(self.find("ordinarybody quasarbudget")[0]["match_source"], "message_and_attachment")
        self.assertEqual(len(self.find("lunar-budget")), 1)
        self.assertEqual(len(self.find("has:attachment attachment:budget.txt")), 1)
        self.assertEqual(len(self.find("", has_attachment=False)), 1)
        self.assertEqual(len(self.find("", has_attachment=True, attachment=".png")), 1)
        self.assertEqual(self.find("", attachment="%"), [])
        for query in ("has:unknown", "attachment:", 'attachment:"unfinished'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.find(query)
        with self.assertRaises(ValueError):
            self.find("has:attachment", has_attachment=False)

    def conversation(self):
        """Five messages in three conversations: a starter with two replies, and two on their own."""
        reply = {"In-Reply-To": "<start@example.test>", "References": "<start@example.test>"}
        self.folder("INBOX", [
            mail("start", subject="Budget", body="pangolin figures", Date="Mon, 02 Nov 2026 10:00:00 +0000"),
            mail("reply1", subject="Re: Budget", body="pangolin reply", Date="Tue, 03 Nov 2026 10:00:00 +0000", **reply),
            mail("reply2", subject="Re: Budget", body="pangolin again", Date="Wed, 04 Nov 2026 10:00:00 +0000", **reply),
            mail("alone", subject="Lunch", body="pangolin lunch", Date="Thu, 05 Nov 2026 10:00:00 +0000"),
            mail("other", subject="Rota", body="nothing to see", Date="Fri, 06 Nov 2026 10:00:00 +0000")])
        self.refresh()

    def test_a_plain_listing_shows_every_message_and_a_ranked_search_counts_what_it_folds(self):
        self.conversation()
        listed = self.find("", folder="INBOX")
        # No search words: someone listing a folder expects each of its messages.
        self.assertEqual(len(listed), 5)
        self.assertEqual(listed.diagnostics["grouping"], {"by": "message", "folded_messages": 0})
        self.assertTrue(listed.diagnostics["listing"])
        ranked = self.find("pangolin")
        # Whichever message ranks first stands for its conversation.
        self.assertEqual(sorted(row.get("more_in_conversation", 0) for row in ranked), [0, 2])
        self.assertEqual([row["message_id"] for row in ranked if "more_in_conversation" not in row],
                         ["<alone@example.test>"])
        grouping = ranked.diagnostics["grouping"]
        self.assertEqual((grouping["by"], grouping["folded_messages"]), ("conversation", 2))
        self.assertIn("deduplicate_threads=false", grouping["note"])
        self.assertFalse(ranked.diagnostics["listing"])

    def test_grouping_can_be_forced_either_way(self):
        self.conversation()
        grouped = self.find("folder:INBOX", deduplicate_threads=True)
        self.assertEqual((len(grouped), grouped.diagnostics["grouping"]["folded_messages"]), (3, 2))
        every = self.find("pangolin", deduplicate_threads=False)
        self.assertEqual(len(every), 4)
        self.assertNotIn("more_in_conversation", every[0])
        self.assertEqual(every.diagnostics["grouping"], {"by": "message", "folded_messages": 0})

    def test_folding_counts_only_the_results_returned(self):
        self.conversation()
        first = self.find("pangolin", limit=1)
        self.assertEqual(first.diagnostics["grouping"]["folded_messages"], first[0].get("more_in_conversation", 0))

    def test_a_folder_filter_says_which_folders_it_matched_and_counts_copies(self):
        self.folder("INBOX", [mail("one"), mail("two"), mail("two")])
        self.folder("INBOX.sbd/Receipts", [mail("three")])
        self.folder("Archive", [mail("four")])
        self.refresh()
        listed = self.find("", folder="inbox")
        self.assertEqual(listed.diagnostics["folders_searched"], {"count": 2, "folders": [
            {"folder": "example.test/INBOX", "messages": 3}, {"folder": "example.test/INBOX/Receipts", "messages": 1}]})
        # Two copies with one Message-ID are one result; the count says so.
        self.assertEqual((len(listed), listed.diagnostics["duplicate_copies"]), (3, 1))
        self.assertNotIn("folders_searched", self.find("").diagnostics)
        with patch.object(search, "FOLDERS_LISTED", 1):
            capped = self.find("", folder="inbox").diagnostics["folders_searched"]
        self.assertEqual((capped["count"], len(capped["folders"])), (2, 1))

    def test_account_prefix_is_exact_and_wildcards_are_literal(self):
        self.folder("INBOX", [mail("one", body="scopequasar")])
        self.refresh()
        conn = index.connect(self.db)
        try:
            conn.execute("INSERT INTO emails(folder,subject,body,stable_key,message_id,date_ts) VALUES (?,?,?,?,?,?)",
                         ("example.test.extra/INBOX", "Other account", "scopequasar", "mid:<other@test>", "<other@test>", 0))
            conn.commit()
        finally:
            conn.close()
        for query in ("", "scopequasar"):
            with self.subTest(query=query):
                self.assertEqual(len(self.find(query, account_prefix="example.test")), 1)
                self.assertEqual(self.find(query, account_prefix="example%"), [])
        with self.assertRaises(ValueError):
            self.find("", account_prefix="")

    def test_attachment_updates_invalidate_embeddings_and_change_document_hash(self):
        conn = index.connect(self.db)
        search._embedding_schema(conn, "embeddings")
        key = self.rows()[0]["stable_key"]
        conn.execute("INSERT INTO embeddings(key,vec) VALUES (?,?)", (key, np.ones(2, dtype=np.float32).tobytes()))
        conn.commit()
        conn.execute("UPDATE emails SET attachment_text='new attachment' WHERE stable_key=?", (key,))
        self.assertEqual(conn.execute("SELECT count(*) FROM embeddings").fetchone()[0], 0)
        conn.close()
        self.assertNotEqual(search._doc("subject", "sender", "body"), search._doc("subject", "sender", "body", "new attachment"))

    def test_date_and_recipient_filters(self):
        self.assertEqual(len(self.find("", since="2026-11-02", until="2026-11-02")), 1)
        self.assertEqual(len(self.find("", recipient="reader@")), 1)
        self.assertEqual(len(self.find('to:"reader@example.test" before:2026-11-03')), 1)
        for query in ("before:invalid", "after:2026-99-99", "folder:", 'folder:"unfinished', "from:a from:b"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.find(query)
        with self.assertRaises(ValueError):
            self.find("", since="2026-11-03", until="2026-11-01")

    def test_filter_like_wildcards_are_literal(self):
        self.assertEqual(self.find("", folder="%"), [])
        self.assertEqual(self.find("", sender="_"), [])

    def test_same_subject_unrelated_messages_not_collapsed(self):
        result = self.find("Project")
        self.assertEqual(len(result), 2)
        self.assertTrue(all(r["reference"].startswith("thunderbird://message/") for r in result))

    def test_limits_reject_zero_negative_and_huge_values(self):
        for limit in (0, -1, 201, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.find("", limit=limit)

    def test_empty_vector_table_does_not_fail(self):
        conn = index.connect(self.db)
        search._embedding_schema(conn, "embeddings")
        self.assertEqual(search._VectorCache().get(conn)[0], [])
        conn.close()

    def test_vector_cache_reloads_same_count_updates_and_separate_databases(self):
        conn = index.connect(self.db)
        search._embedding_schema(conn, "embeddings")
        conn.execute("INSERT INTO embeddings(key,vec) VALUES (?,?)", ("a", np.array([1, 0], dtype=np.float32).tobytes()))
        conn.commit()
        cache = search._VectorCache()
        self.assertEqual(cache.get(conn)[1].tolist(), [[1.0, 0.0]])
        conn.execute("UPDATE embeddings SET vec=?", (np.array([0, 1], dtype=np.float32).tobytes(),))
        conn.commit()
        self.assertEqual(cache.get(conn)[1].tolist(), [[0.0, 1.0]])
        conn.close()
        other = index.connect(self.root / "other.sqlite")
        search._embedding_schema(other, "embeddings")
        other.execute("INSERT INTO embeddings(key,vec) VALUES (?,?)", ("b", np.array([1, 0], dtype=np.float32).tobytes()))
        other.commit()
        self.assertEqual(cache.get(other)[0], ["b"])
        other.close()

    def test_model_error_keeps_keyword_results(self):
        with patch.object(search._cache, "get", return_value=(["<one@example.test>"], np.ones((1, 2)))), \
             patch.object(search, "_embedder", side_effect=RuntimeError("model missing")):
            result = search.search("quasar", use=("fts", "vec"), db_path=self.db)
        self.assertEqual(len(result), 1)
        self.assertEqual(result.diagnostics["semantic"], "unavailable")
        self.assertTrue(result.diagnostics["warnings"])

    def test_no_result_does_not_load_reranker(self):
        with patch.object(search, "_cross_encoder") as model:
            self.assertEqual(search.search("unfindablewordxyz", use=("fts", "rerank"), db_path=self.db), [])
            model.assert_not_called()

    def test_missing_message_id_vectors_can_find_message(self):
        self.folder("INBOX", [mail(None, body="a distinct body")])
        self.refresh()
        key = self.rows()[0]["stable_key"]
        class FakeModel:
            def embed(self, documents):
                return iter([np.array([1, 0], dtype=np.float32)])
        with patch.object(search._cache, "get", return_value=([key], np.array([[1, 0]], dtype=np.float32))), \
             patch.object(search, "_embedder", return_value=FakeModel()):
            result = search.search("distinct meaning", use=("vec",), db_path=self.db)
        self.assertEqual(len(result), 1)
        self.assertIn("sha256", result[0]["reference"])

    def test_embeddings_are_invalidated_when_message_content_changes(self):
        conn = index.connect(self.db)
        search._embedding_schema(conn, "embeddings")
        key = self.rows()[0]["stable_key"]
        conn.execute("INSERT INTO embeddings(key,vec) VALUES (?,?)", (key, np.ones(2, dtype=np.float32).tobytes()))
        conn.commit()
        conn.execute("UPDATE emails SET body='revised synthetic body' WHERE stable_key=?", (key,))
        self.assertEqual(conn.execute("SELECT count(*) FROM embeddings").fetchone()[0], 0)
        conn.close()


class ModelCacheTests(unittest.TestCase):
    """Where models are kept: decided in one place, and never downloaded here."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.persistent = self.root / "cache" / "thunderbird-mcp" / "models"
        self.earlier = self.root / "tmp" / "fastembed_cache"
        for context in (patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.root / "cache"), "HOME": str(self.root)}, clear=True),
                        patch.object(search.tempfile, "gettempdir", return_value=str(self.root / "tmp")),
                        patch.object(search.sys, "platform", "linux")):
            context.start()
            self.addCleanup(context.stop)

    def model(self, cache, repository=None, *, complete=True, metadata=True):
        """A model as fastembed lays it out: files under snapshots/<revision>, listed with sizes in files_metadata.json."""
        directory = cache / ("models--" + (repository or search.MODEL_REPOSITORY).replace("/", "--"))
        snapshot = directory / "snapshots" / "0123abcd"
        (snapshot / "onnx").mkdir(parents=True, exist_ok=True)
        files = {"onnx/model.onnx": b"weights" * 200_000, "tokenizer.json": b"{}", "config.json": b"{}"}
        for name, data in files.items():
            (snapshot / name).write_bytes(data if complete or name != "onnx/model.onnx" else data[:5])  # cut off
        if metadata:
            (directory / "files_metadata.json").write_text(json.dumps(
                {f"snapshots/0123abcd/{name}": {"size": len(data), "blob_id": "x"} for name, data in files.items()}))
        return directory

    def test_per_user_directory_unless_only_the_temp_directory_holds_the_model(self):
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.persistent, False))
        self.assertFalse(self.persistent.exists())  # asking where creates nothing
        # A model an earlier version downloaded is not downloaded again.
        self.model(self.earlier)
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.earlier, True))
        # Once the per-user directory has it, that is the place, whatever the temp directory holds.
        self.model(self.persistent)
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.persistent, True))
        with patch.dict(os.environ, {"FASTEMBED_CACHE_PATH": str(self.root / "chosen")}):
            self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.root / "chosen", False))

    def test_only_the_complete_files_of_the_requested_model_make_a_directory_the_place(self):
        whole = self.model(self.earlier)
        # In the per-user directory: nothing usable, in each of the ways a download can leave it.
        for name, leftover in (
                ("an empty entry", lambda: (self.persistent / whole.name).mkdir(parents=True)),
                ("another model", lambda: self.model(self.persistent, "qdrant/some-other-model")),
                ("a file cut off", lambda: self.model(self.persistent, complete=False)),
                ("a listed file missing", lambda: (self.model(self.persistent) / "snapshots/0123abcd/tokenizer.json").unlink()),
                ("no listing and no weights", lambda: (self.model(self.persistent, metadata=False)
                                                       / "snapshots/0123abcd/onnx/model.onnx").unlink()),
                ("a listing that is not one", lambda: (self.model(self.persistent) / "files_metadata.json").write_text("[1"))):
            with self.subTest(leftover=name):
                shutil.rmtree(self.persistent, ignore_errors=True)
                leftover()
                # The earlier version loaded the model from the temp directory offline: so does this one.
                self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.earlier, True))
        # Each model is looked for by itself: the reranker is not there, so it goes to the per-user directory.
        self.assertEqual(search.model_cache_dir(search.RERANK_REPOSITORY), self.persistent)
        self.model(self.earlier, search.RERANK_REPOSITORY)
        self.assertEqual(search.model_cache_dir(search.RERANK_REPOSITORY), self.earlier)

    def test_without_fastembeds_listing_only_an_older_cache_in_the_temp_directory_counts(self):
        # The per-user directory is only ever written by a fastembed that lists what it downloaded:
        # files without the listing there are a download that did not finish, whatever they look like.
        whole = self.model(self.earlier)
        cut = self.model(self.persistent, metadata=False)
        (cut / "snapshots/0123abcd/onnx/model.onnx").write_bytes(b"x")
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.earlier, True))
        shutil.rmtree(self.persistent)
        self.model(self.persistent, metadata=False)  # even with every file at full size
        self.assertEqual(search.model_cache_dir(), self.earlier)
        # In the temp directory a cache from before the listing still counts, so that it is not downloaded again...
        (whole / "files_metadata.json").unlink()
        shutil.rmtree(self.persistent)
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.earlier, True))
        # ...unless it shows the marks of an interrupted download: a blob still being written, or weights cut short.
        (whole / "blobs").mkdir()
        (whole / "blobs" / "0a7abaa9.incomplete").write_bytes(b"part")
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.persistent, False))
        (whole / "blobs" / "0a7abaa9.incomplete").unlink()
        self.assertEqual(search.model_cache_dir(), self.earlier)
        (whole / "snapshots/0123abcd/onnx/model.onnx").write_bytes(b"x")
        self.assertEqual((search.model_cache_dir(), search.models_cached()), (self.persistent, False))

    def test_repository_names_are_those_fastembed_stores_the_models_under(self):
        from fastembed import TextEmbedding
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        self.assertEqual(TextEmbedding._get_model_description(search.MODEL).sources.hf, search.MODEL_REPOSITORY)
        self.assertEqual(TextCrossEncoder._get_model_description(search.RERANK_MODEL).sources.hf, search.RERANK_REPOSITORY)

    def test_other_systems_and_a_home_without_xdg(self):
        del os.environ["XDG_CACHE_HOME"]
        self.assertEqual(search.model_cache_dir(), self.root / ".cache/thunderbird-mcp/models")
        with patch.object(search.sys, "platform", "darwin"):
            self.assertEqual(search.model_cache_dir(), self.root / "Library/Caches/thunderbird-mcp/models")
        with patch.object(search.sys, "platform", "win32"), patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "Local")}):
            self.assertEqual(search.model_cache_dir(), self.root / "Local/thunderbird-mcp/models")

    def test_both_models_are_loaded_from_that_directory(self):
        import fastembed
        from fastembed.rerank import cross_encoder
        with patch.object(search, "_model", None), patch.object(search, "_reranker", None), \
                patch.object(fastembed, "TextEmbedding") as embedding, patch.object(cross_encoder, "TextCrossEncoder") as reranker:
            search._embedder()
            search._cross_encoder()
        for loaded in (embedding, reranker):
            self.assertEqual(loaded.call_args.kwargs["cache_dir"], str(self.persistent))
        # Each from where its own files are.
        self.model(self.earlier, search.RERANK_REPOSITORY)
        with patch.object(search, "_model", None), patch.object(search, "_reranker", None), \
                patch.object(fastembed, "TextEmbedding") as embedding, patch.object(cross_encoder, "TextCrossEncoder") as reranker:
            search._embedder()
            search._cross_encoder()
        self.assertEqual((embedding.call_args.kwargs["cache_dir"], reranker.call_args.kwargs["cache_dir"]),
                         (str(self.persistent), str(self.earlier)))


class FakeModel:
    def embed(self, documents):
        return iter([np.array([1, 0], dtype=np.float32)])


def unit(cosine):
    """A unit vector whose cosine to FakeModel's query vector is the given value."""
    return [cosine, (1 - cosine ** 2) ** .5]


class MatchTests(MailFixture):
    """Exact and related tiers, hard requirements, and what is left out."""

    def setUp(self):
        super().setUp()
        self.folder("INBOX", [
            mail("phrase", subject="Rota", body="Thank you for covering my shift on Saturday."),
            mail("apart", subject="Shift notes", body="On Saturday I am covering the late shift. Thank you for my rota."),
            mail("subject", subject="Parking permit renewal", body="Passes run out in August."),
            mail("body", subject="Lunch", body="Did you sort out the parking permit renewal?"),
            mail("glacier", subject="Norway", body="We need a glacier hiking licence."),
            mail("memo", subject="Memo", body="Send the note to: all staff."),
            mail("both", subject="Airship", body="The weekly zeppelin report is late."),
            *[mail(f"zeppelin{i}", subject=f"Flight {i}", body="The zeppelin leaves at noon.") for i in range(3)],
            *[mail(f"report{i}", subject=f"Bulletin {i}", body="The weekly bulletin is attached.") for i in range(6)],
            *[mail(f"acta{i}", subject=f"Acta {i}", body="Acta de la reunión del martes.") for i in range(3)],
        ])
        self.refresh()

    def find(self, query, use=("fts",), **kwargs):
        return search.search(query, use=use, db_path=self.db, deduplicate_threads=False, **kwargs)

    def names(self, results):
        return sorted(row["message_id"][1:].split("@")[0] for row in results)

    def vectors(self, **cosines):
        """Patch the embeddings: each named message gets the given cosine to any query."""
        keys = {row["message_id"][1:].split("@")[0]: row["stable_key"] for row in self.rows()}
        matrix = np.array([unit(value) for value in cosines.values()], dtype=np.float32)
        patches = (patch.object(search._cache, "get", return_value=([keys[name] for name in cosines], matrix)),
                   patch.object(search, "_embedder", return_value=FakeModel()))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_quoted_phrase_is_required_word_for_word(self):
        self.assertEqual(self.names(self.find("covering my shift")), ["apart", "phrase"])
        found = self.find('"covering my shift"')
        self.assertEqual(self.names(found), ["phrase"])
        self.assertEqual(found.diagnostics["phrases"], ["covering my shift"])
        self.assertEqual(found.diagnostics["tier"], "exact")
        self.assertEqual(self.names(self.find('rota "covering my shift"')), ["phrase"])
        self.assertEqual(self.names(self.find('"note to: all staff"')), ["memo"])
        # No prefix expansion and no spelling correction inside quotes.
        self.assertEqual(self.names(self.find("zeppelni")), ["both", "zeppelin0", "zeppelin1", "zeppelin2"])
        for query in ('"cover my shift"', '"zeppelni"', '"shift my covering"'):
            with self.subTest(query=query):
                self.assertEqual(self.find(query), [])

    def test_phrase_is_not_relaxed_in_any_mode(self):
        for mode in search.MATCH_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self.find('"late shift" zeppelin noon', match=mode), [])
                self.assertEqual(self.names(self.find('"late shift" rota', match=mode)), ["apart"])

    def test_unclosed_or_empty_quotes_are_rejected(self):
        for query in ('"unclosed phrase', 'word "unclosed', '""', '"?"', 'subject:"unclosed', "subject:", "subject:?"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                self.find(query)
        self.assertEqual(self.find('15" zeppelin "leaves at noon"').diagnostics["phrases"], ["leaves at noon"])

    def test_query_is_read_left_to_right_so_each_quote_closes_what_opened_it(self):
        parse = search.parse_query
        self.assertEqual(parse('subject:"Re: " from:"alice"'), ("", [], {"subject": ['"Re: "'], "from": "alice"}))
        self.assertEqual(parse('subject:"Re: " "please review" rota'),
                         ("rota", ["please review"], {"subject": ['"Re: "']}))
        # An operator inside a phrase is part of the phrase.
        self.assertEqual(parse('"note to: all staff" is:unread'), ("", ["note to: all staff"], {"is": ["unread"]}))
        self.assertEqual(parse('"see folder:Saved today" "status is:read now"'),
                         ("", ["see folder:Saved today", "status is:read now"], {}))
        self.assertEqual(parse('the budget is: 15" wide from:"a b"'), ('the budget is: 15" wide', [], {"from": "a b"}))
        self.account = self.profile / "ImapMail" / "other.test"
        self.account.mkdir()
        self.folder("INBOX", [
            mail("bob", subject="Re:  alice", body="A note from: bob", From="Bob <bob@example.test>"),
            mail("alice", subject="Re: rota", body="Please review the rota", From="Alice <alice@example.test>")])
        self.refresh()
        self.assertEqual(self.names(self.find('subject:"Re: " from:"alice"')), ["alice"])
        self.assertEqual(self.names(self.find('subject:"Re: " "please review"')), ["alice"])
        self.assertEqual(self.names(self.find('"note from: bob"')), ["bob"])

    def test_subject_operator_requires_the_words_in_the_subject(self):
        self.assertEqual(self.names(self.find("parking permit renewal")), ["body", "subject"])
        found = self.find("subject:parking subject:permit")
        self.assertEqual(self.names(found), ["subject"])
        self.assertEqual(found.diagnostics["filters"]["subject"], ["parking", "permit"])
        self.assertIn("subject", found.diagnostics["supported_filters"])
        self.assertEqual(self.names(self.find('subject:"permit renewal"')), ["subject"])
        self.assertEqual(self.find('subject:"renewal permit"'), [])
        self.assertEqual(self.names(self.find("subject:lunch renewal")), ["body"])
        self.assertEqual(self.find("subject:lunch glacier", match="any"), [])
        # A bare word is matched like any other term: by prefix from four letters, and with its correction.
        self.assertEqual(self.names(self.find("subject:park")), ["subject"])
        self.assertEqual(self.find("subject:par"), [])
        self.assertEqual(self.names(self.find("subject:bulletni")), [f"report{i}" for i in range(6)])
        self.assertEqual(self.find('subject:"park"'), [])

    def test_match_modes_choose_the_tiers(self):
        auto = self.find("zeppelin weekly")
        self.assertEqual(self.names(auto), ["both"])
        self.assertEqual((auto.diagnostics["tier"], auto.diagnostics["related_withheld"]), ("exact", 3))
        self.assertEqual(auto[0]["match_type"], "all_terms")
        both = self.find("zeppelin weekly", match="any")
        self.assertEqual([row["match_type"] for row in both], ["all_terms", "some_terms", "some_terms", "some_terms"])
        self.assertEqual(self.names(both[1:]), ["zeppelin0", "zeppelin1", "zeppelin2"])
        self.assertEqual((both.diagnostics["tier"], both.diagnostics["related_withheld"]), ("exact+related", 0))
        self.assertEqual(both.diagnostics["keyword_matched"], 4)
        # No message has all three words: auto falls back to the related tier, all does not.
        fallback = self.find("zeppelin noon weekly")
        self.assertEqual(self.names(fallback), ["both", "zeppelin0", "zeppelin1", "zeppelin2"])
        self.assertEqual({row["match_type"] for row in fallback}, {"some_terms"})
        self.assertEqual(fallback.diagnostics["tier"], "related")
        strict = self.find("zeppelin noon weekly", match="all")
        self.assertEqual(strict, [])
        self.assertEqual(strict.diagnostics["tier"], "none")
        self.assertNotIn("related_withheld", strict.diagnostics)  # "all" does not look for related messages
        with self.assertRaises(ValueError):
            self.find("zeppelin", match="some")

    def test_tier_diagnostics_describe_the_results_within_the_limit(self):
        # One exact match and three related ones.
        cut = self.find("zeppelin weekly", match="any", limit=1)
        self.assertEqual(([row["match_type"] for row in cut], cut.diagnostics["tier"]), (["all_terms"], "exact"))
        self.assertEqual(self.find("zeppelin weekly", match="any", limit=2).diagnostics["tier"], "exact+related")
        # What match="any" would add to this answer: nothing when the exact match fills it.
        for limit, withheld in ((1, 0), (2, 1), (3, 2), (4, 3), (40, 3)):
            with self.subTest(limit=limit):
                auto = self.find("zeppelin weekly", limit=limit)
                self.assertEqual(auto.diagnostics["related_withheld"], withheld)
                self.assertEqual(len(self.find("zeppelin weekly", match="any", limit=limit)) - len(auto), withheld)
        whole = self.find("zeppelin weekly", limit=1, _return_all=True)
        self.assertEqual((len(whole), whole.diagnostics["related_withheld"]), (1, 3))

    def test_related_messages_are_looked_for_only_where_they_can_be_returned_or_counted(self):
        class Recorded:
            """The search's connection, noting the parameters of every statement."""
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, parameters=()):
                asked.extend(value for value in parameters if isinstance(value, str))
                return self.conn.execute(sql, parameters)

        connect = index.connect
        # One message has both words. "all" never returns the others; "auto" would
        # count them as withheld, unless the exact match already fills the answer.
        for mode, limit, any_term_pass in (("all", 40, False), ("auto", 40, True), ("auto", 1, False), ("any", 1, True)):
            with self.subTest(mode=mode, limit=limit):
                asked = []
                with patch.object(search._index, "connect", side_effect=lambda *a, **k: Recorded(connect(*a, **k))):
                    found = self.find("zeppelin weekly", match=mode, limit=limit)
                self.assertEqual(self.names(found), ["both"])
                self.assertEqual(any(") OR (" in value for value in asked), any_term_pass)
        self.vectors(glacier=.95)
        found = self.find("zeppelin weekly", use=("fts", "vec"), match="all")
        self.assertEqual((self.names(found), found.diagnostics["keyword_matched"]), (["both"], 1))
        self.assertFalse(found.diagnostics["candidate_coverage_limited"])

    def test_reranker_reads_only_what_is_returned_and_exact_matches_first(self):
        class Reranker:
            def rerank(self, text, documents, batch_size):
                read.append([document.splitlines()[0] for document in documents])
                return [1.0] * len(documents)

        read = []
        every = ("fts", "vec", "rerank")
        # An old message with both words, and newer ones with one word that are closer in meaning.
        self.folder("Animals", [mail("old", subject="Old exact", body="quokka marmot", Date="Sat, 02 Nov 2019 10:00:00 +0000"),
                                *[mail(f"new{i}", subject=f"New related {i}", body="quokka") for i in range(3)]])
        self.refresh()
        self.vectors(new0=.9, new1=.9, new2=.9)
        with patch.object(search, "_cross_encoder", return_value=Reranker()), patch.object(search, "RERANK_TOP", 1):
            both = self.find("quokka marmot", use=every, match="any")
            self.assertEqual([row["match_type"] for row in both], ["all_terms", "meaning", "meaning", "meaning"])
            self.assertEqual(read, [["Old exact"]])
            del read[:]
            self.assertEqual(self.names(self.find("quokka marmot", use=every)), ["old"])
            self.assertEqual(read, [["Old exact"]])
            # Nothing to return: nothing to read.
            del read[:]
            for query, options in (("quokka marmot xylophone", {"use": every, "match": "all"}),
                                   ("xylophone", {"use": ("fts", "rerank")})):
                found = self.find(query, **options)
                self.assertEqual((list(found), read), ([], []))
                self.assertNotIn("rerank", " ".join(found.diagnostics["warnings"]))
        with patch.object(search, "_cross_encoder", return_value=Reranker()):
            self.find("quokka marmot", use=every)
        self.assertEqual(read, [["Old exact"]])  # not the three that are withheld

    def test_results_are_not_padded_to_the_limit(self):
        found = self.find("glacier hiking", limit=10)
        self.assertEqual(self.names(found), ["glacier"])
        self.assertEqual(found.diagnostics["ranked_candidates"], 1)
        self.assertEqual(found.diagnostics["omitted_ranked_candidates"], 0)
        self.assertFalse(found.diagnostics["candidate_coverage_limited"])
        cut = self.find("weekly", limit=2)
        self.assertEqual(len(cut), 2)
        self.assertEqual((cut.diagnostics["keyword_matched"], cut.diagnostics["omitted_ranked_candidates"]), (7, 5))
        capped = self.find("weekly", _candidate_limit=3)
        self.assertTrue(capped.diagnostics["candidate_coverage_limited"])

    def test_keyword_search_returns_nothing_for_what_is_not_there(self):
        # A common word does not carry a query whose other word occurs nowhere.
        for query in ("xylophone", "weekly xylophone", "xylophone marimba", "zeppelin xylophone"):
            with self.subTest(query=query):
                found = self.find(query)
                self.assertEqual(found, [])
                self.assertEqual(found.diagnostics["tier"], "none")
                self.assertIn("xylophone", found.diagnostics["unmatchable_keyword_terms"])
        # Two rare words out of three are most of the query.
        related = self.find("avalanche hiking licence")
        self.assertEqual((self.names(related), related.diagnostics["tier"]), (["glacier"], "related"))

    def test_an_empty_answer_says_why_and_what_to_change(self):
        def why(query, **kwargs):
            found = self.find(query, **kwargs)
            self.assertEqual(found, [])
            return found.diagnostics["warnings"]
        # One word that occurs nowhere outweighs a word that does: name it.
        self.assertEqual(why("zeppelin xylophone"),
                         ["These search words occur in no searched mail: xylophone. Search again without them."])
        self.assertEqual(why("xylophone marimba"),
                         ['No search word occurs in the searched mail (common words such as "the" are not counted).'])
        # Every word occurs, in different messages.
        self.assertEqual(why("glacier zeppelin", match="all"), ["No message has every search word. Try fewer words."])
        self.assertEqual(why("glacier zeppelin bulletin acta parking"),
                         ["No message has every search word, or enough of them to count as related. Try fewer words."])
        self.assertEqual(why("glacier", folder="Sent"),
                         ["No message has the search word within the filters. Try wider filters."])
        phrase = "A quoted phrase must occur word for word; without the quotes its words may be anywhere in the message."
        subject = "A subject: term must be in the subject; without subject: the word may be anywhere in the message."
        # The words are there: it is the phrase or the subject: term that nothing meets.
        self.assertEqual(why('"covering the shift"'), ["No message has the quoted phrase.", phrase])
        self.assertEqual(why("subject:xylophone"), ["No message has the subject: term.", subject])
        self.assertEqual(why("zeppelin weekly subject:xylophone"),
                         ["No message has the subject: term together with the other search words.", subject])
        self.assertEqual(why('glacier "covering the shift" subject:xylophone'), [
            "No message has the quoted phrase and the subject: term together with the other search words.", phrase, subject])
        # A phrase that does occur is not what to change when a word occurs nowhere.
        self.assertEqual(why('"covering my shift" xylophone'),
                         ["These search words occur in no searched mail: xylophone. Search again without them."])
        # Where search by meaning could have added nothing, embeddings are not mentioned.
        for query, options in (("xylophone", {}), ("zeppelin xylophone", {"match": "all"}), ('"covering the shift"', {}),
                               ("zeppelin", {"folder": "Sent"})):
            with self.subTest(query=query):
                self.assertNotIn("embeddings", " ".join(why(query, use=("fts", "vec"), **options)))
        # An answer with results needs no explanation.
        self.assertEqual(self.find("zeppelin", use=("fts", "vec")).diagnostics["warnings"], [])
        # A filter that leaves mail, but none with the word: only words were compared, and it says so.
        self.folder("Sent", [mail("sent", body="Nothing of note.")])
        self.refresh()
        self.assertEqual(why("glacier", use=("fts", "vec"), folder="Sent"), [
            "No message has the search word within the filters. Try wider filters.",
            "Search by meaning is off because no embeddings are stored: `tbmail reindex --embeddings` (reindex with "
            "embeddings=True) builds them, and the first run downloads a local model (about 250 MB); only the words "
            "were compared."])

    def test_default_search_without_usable_meaning_falls_back_to_messages_sharing_a_word(self):
        default = ("fts", "vec")
        # No embeddings are stored, as after setup and a plain reindex: 0.6.0 found these by any word.
        found = self.find("zeppelin xylophone", use=default)
        self.assertEqual(self.names(found), ["both", "zeppelin0", "zeppelin1", "zeppelin2"])
        self.assertEqual({row["match_type"] for row in found}, {"any_term"})
        self.assertEqual((found.diagnostics["tier"], found.diagnostics["keyword_matched"]), ("last_resort", 4))
        self.assertEqual(found.diagnostics["warnings"], [
            "No message has every search word, or enough of them to count as related (xylophone: in no searched "
            "mail). Search by meaning could not help, because no embeddings are stored: `tbmail reindex --embeddings` "
            "(reindex with embeddings=True) builds them, and the first run downloads a local model (about 250 MB). "
            "These are the closest messages that share at least one search word."])
        # Few, like results by meaning alone, and one per conversation counts once.
        capped = self.find("weekly xylophone", use=default, limit=50)
        self.assertEqual((len(capped), capped.diagnostics["keyword_matched"]), (search.MEANING_RESULTS, 7))
        self.assertEqual(len(search.search("weekly xylophone", use=default, db_path=self.db, _return_all=True)),
                         search.MEANING_RESULTS)
        # Filters and phrases still hold, and a query that shares no word with the mail finds nothing.
        for query, options in (("zeppelin xylophone", {"folder": "Sent"}), ('"weekly bulletin" zeppelin xylophone', {}),
                               ("xylophone marimba", {}), ("zeppelin xylophone", {"match": "all"})):
            with self.subTest(query=query, options=options):
                self.assertEqual(self.find(query, use=default, **options), [])
        # Explicit keyword search stays strict.
        strict = self.find("zeppelin xylophone", use=("fts",))
        self.assertEqual((strict, strict.diagnostics["tier"]), ([], "none"))
        # Exact and related answers are not diluted.
        self.assertEqual({row["match_type"] for row in self.find("weekly zeppelin", use=default)}, {"all_terms"})
        self.assertEqual({row["match_type"] for row in self.find("avalanche hiking licence", use=default, match="any")},
                         {"some_terms"})

    def test_last_resort_also_covers_a_model_that_cannot_be_loaded_but_not_usable_embeddings(self):
        keys = [row["stable_key"] for row in self.rows()]
        with patch.object(search._cache, "get", return_value=(keys, np.ones((len(keys), 2), dtype=np.float32))), \
                patch.object(search, "_embedder", side_effect=RuntimeError("model missing")):
            found = self.find("zeppelin xylophone", use=("fts", "vec"))
        self.assertEqual((len(found), found.diagnostics["semantic"], found.diagnostics["tier"]), (4, "unavailable", "last_resort"))
        self.assertIn("Semantic search is unavailable", found.diagnostics["warnings"][0])
        self.assertIn("Search by meaning could not help. These are the closest messages", found.diagnostics["warnings"][1])
        # With embeddings that work, nothing close in meaning means nothing is returned.
        self.vectors(both=.2, zeppelin0=.1)
        usable = self.find("zeppelin xylophone", use=("fts", "vec"))
        self.assertEqual((usable, usable.diagnostics["semantic"], usable.diagnostics["tier"]), ([], "used", "none"))

    def test_reply_found_by_meaning_alone_is_counted_in_its_conversation(self):
        reply = {"In-Reply-To": "<pangolin@example.test>", "References": "<pangolin@example.test>"}
        self.folder("Threads", [mail("pangolin", subject="Pangolin", body="The pangolin census."),
                                mail("answer", subject="Re: census", body="Counting scaly anteaters went well.", **reply)])
        self.refresh()
        self.vectors(answer=.9)
        every = search.search("pangolin", use=("fts", "vec"), db_path=self.db, match="any", deduplicate_threads=False)
        self.assertEqual(sorted(row["match_type"] for row in every), ["all_terms", "meaning"])
        grouped = search.search("pangolin", use=("fts", "vec"), db_path=self.db, match="any", deduplicate_threads=True)
        self.assertEqual([(row["message_id"], row["match_type"], row.get("more_in_conversation"))
                          for row in grouped], [("<pangolin@example.test>", "all_terms", 1)])
        self.assertEqual(grouped.diagnostics["grouping"]["folded_messages"], 1)
        # match="auto" lists no related results beside an exact one, so none is folded into it.
        exact = search.search("pangolin", use=("fts", "vec"), db_path=self.db, deduplicate_threads=True)
        self.assertEqual((len(exact), exact.diagnostics["grouping"]["folded_messages"]), (1, 0))

    def test_a_listing_counts_every_message_in_any_match_mode(self):
        for match in ("auto", "all", "any"):
            with self.subTest(match=match):
                listed = self.find("", match=match, limit=5)
                self.assertEqual((len(listed), listed.diagnostics["listing"], listed.diagnostics["keyword_matched"]),
                                 (5, True, len(self.rows())))

    def test_message_with_exactly_half_of_the_weight_is_related(self):
        # Two pairs of equally rare words in 100 messages: one message has one word of each pair.
        self.account = self.profile / "ImapMail" / "half.test"
        self.account.mkdir()
        self.folder("INBOX", [mail("half", body="alphaword betaword"), mail("less", body="gammaword"),
                              *[mail(f"beta{i}", body="betaword") for i in range(6)],
                              *[mail(f"delta{i}", body="deltaword") for i in range(7)],
                              *[mail(f"filler{i}", body="nothing") for i in range(85)]])
        self.refresh()
        found = self.find("alphaword betaword gammaword deltaword", account_prefix="half.test")
        self.assertEqual([(row["message_id"], row["match_type"]) for row in found], [("<half@example.test>", "some_terms")])

    def test_typo_is_corrected_inside_the_exact_tier(self):
        found = self.find("zeppelni noon")
        self.assertEqual(self.names(found), ["zeppelin0", "zeppelin1", "zeppelin2"])
        self.assertEqual({row["match_type"] for row in found}, {"all_terms"})
        self.assertEqual(found.diagnostics["spelling_corrections"], {"zeppelni": "zeppelin"})
        self.assertEqual(found.diagnostics["tier"], "exact")
        self.assertEqual(self.find("zeppelin noon").diagnostics["spelling_corrections"], {})

    def test_misspelling_of_a_rare_word_is_corrected_when_nothing_else_matches(self):
        # "glacier" is in one message: too rare to be offered as a correction, unless
        # the typed word finds nothing and is a single edit away.
        found = self.find("glaceir hiking")
        self.assertEqual((self.names(found), found.diagnostics["tier"]), (["glacier"], "exact"))
        self.assertEqual(found.diagnostics["spelling_corrections"], {"glaceir": "glacier"})
        for query in ("glaceirr", "glaxiar"):  # two edits away
            with self.subTest(query=query):
                missed = self.find(query)
                self.assertEqual((missed, missed.diagnostics["spelling_corrections"]), ([], {}))
        # A common word is still preferred, at up to two edits for a long word.
        self.assertEqual(self.find("zeppeilnn").diagnostics["spelling_corrections"], {"zeppeilnn": "zeppelin"})
        # The start of an indexed word already matches it and is left alone.
        self.assertEqual(self.find("glaci").diagnostics["spelling_corrections"], {})
        self.assertEqual(self.find("glaceir", account_prefix="example.test"), [])

    def test_vocabulary_is_reloaded_when_message_text_changes_and_not_when_flags_do(self):
        self.assertEqual(self.find("zeppelni").diagnostics["spelling_corrections"], {"zeppelni": "zeppelin"})
        loaded = search._vocab_cache["doc"]
        conn = index.connect(self.db)
        # The index as this version builds it: its revision counts only writes to message text.
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], index.SCHEMA_VERSION)
        self.assertIn("UPDATE OF", conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='emails_revision_au'").fetchone()[0])
        for write in ("UPDATE folders SET indexed_at=indexed_at+1",  # a refresh that found nothing new
                      "UPDATE emails SET unread=1, starred=0"):  # a state refresh
            with self.subTest(write=write):
                stamp = search._database_token(conn)
                conn.execute(write)
                conn.commit()
                self.assertNotEqual(search._database_token(conn), stamp)  # the file did change
                self.assertEqual(self.find("zeppelni").diagnostics["spelling_corrections"], {"zeppelni": "zeppelin"})
                self.assertIs(search._vocab_cache["doc"], loaded)
        conn.execute("UPDATE emails SET unread=1, starred=0")
        conn.commit()
        conn.close()
        self.assertEqual(self.find("zeppelni").diagnostics["spelling_corrections"], {"zeppelni": "zeppelin"})
        for body, typo, word in (("The gondola is late.", "gondloa", "gondola"), ("The funicular is late.", "funiculra", "funicular")):
            # New mail, then the same number of messages with other words.
            self.folder("Transport", [mail(f"transport{i}", body=body) for i in range(3)])
            self.refresh()
            self.assertEqual(self.find(typo).diagnostics["spelling_corrections"], {typo: word})
        self.assertEqual(self.find("gondloa").diagnostics["spelling_corrections"], {})

    def test_accents_are_not_misspellings(self):
        for query in ("reunión martes", "reunion martes", "REUNIÓN"):
            with self.subTest(query=query):
                found = self.find(query)
                self.assertEqual(self.names(found), ["acta0", "acta1", "acta2"])
                self.assertEqual(found.diagnostics["spelling_corrections"], {})
                self.assertEqual(found.diagnostics["unmatchable_keyword_terms"], [])
        self.assertEqual(self.find("reunóin").diagnostics["spelling_corrections"], {"reunóin": "reunion"})

    def test_account_scope_keeps_corrections_and_statistics_inside_the_account(self):
        home, self.account = self.account, self.profile / "ImapMail" / "other.test"
        self.account.mkdir()
        self.folder("INBOX", [mail(f"other{i}", subject="Concert", body="The xylophone weekly rehearsal.") for i in range(9)])
        self.account = home
        self.refresh()
        scoped = self.find("zeppelni", account_prefix="example.test")
        self.assertEqual(scoped, [])
        self.assertEqual(scoped.diagnostics["spelling_correction"], "disabled_for_account_scope")
        self.assertEqual(scoped.diagnostics["spelling_corrections"], {})
        self.assertEqual(self.names(self.find("zeppelin noon", account_prefix="example.test")), ["zeppelin0", "zeppelin1", "zeppelin2"])
        # Across accounts "xylophone" is the commoner word, so "bulletin" alone is most of the query;
        # inside this account it occurs nowhere, and a word found nowhere outweighs the rest.
        self.assertEqual(len(self.find("bulletin xylophone", match="all")), 0)
        self.assertEqual(len(self.find("bulletin xylophone")), 6)
        self.assertEqual(self.find("bulletin xylophone", account_prefix="example.test"), [])
        self.assertEqual(len(self.find("bulletin", account_prefix="example.test")), 6)

    def test_semantic_neighbours_need_to_be_close(self):
        # Three embedded messages are too few to say what stands out, so only the absolute floor applies.
        # "weekly" is in other messages: the query shares a word with the mailbox.
        self.vectors(glacier=.9, phrase=.3, zeppelin0=.2)
        found = self.find("icy mountain walk weekly", use=("fts", "vec"))
        self.assertEqual(self.names(found), ["glacier"])
        self.assertEqual(found[0]["match_type"], "meaning")
        self.assertEqual((found.diagnostics["tier"], found.diagnostics["semantic"]), ("related", "used"))
        self.assertEqual(self.find("icy mountain walk weekly", use=("fts", "vec"), match="all"), [])

    def test_a_shared_word_ranks_a_semantic_neighbour_first(self):
        # "licence" alone is too little of the query to make the message related by
        # keywords, but among the neighbours by meaning it puts that message first.
        self.vectors(phrase=.9, glacier=.6, zeppelin0=.2)
        found = self.find("licence xylophone marimba", use=("fts", "vec"))
        self.assertEqual([row["message_id"] for row in found], ["<glacier@example.test>", "<phrase@example.test>"])
        self.assertEqual({row["match_type"] for row in found}, {"meaning"})
        self.assertIn("licence", found[0]["snippet"])
        self.assertEqual(self.find("licence xylophone marimba"), [])

    def test_related_messages_are_listed_beyond_the_candidate_cut(self):
        # Seven messages have the commoner word; the one with the rarer word is
        # the related one, and a cut of two keyword candidates must not lose it.
        found = self.find("weekly licence", _candidate_limit=2)
        self.assertEqual(self.names(found), ["glacier"])
        self.assertEqual((found.diagnostics["tier"], found.diagnostics["keyword_matched"]), ("related", 1))
        self.assertFalse(found.diagnostics["candidate_coverage_limited"])

    def test_semantic_search_returns_nothing_for_what_is_not_there(self):
        self.vectors(glacier=.4, phrase=.3, zeppelin0=.2)
        for query in ("zxqvlorptk", "icy mountain walk", "weekly xylophone"):
            with self.subTest(query=query):
                found = self.find(query, use=("fts", "vec"))
                self.assertEqual(found, [])
                self.assertEqual((found.diagnostics["tier"], found.diagnostics["semantic"]), ("none", "used"))

    def test_semantic_neighbours_stay_behind_the_exact_tier(self):
        self.vectors(glacier=.95, zeppelin0=.1, zeppelin1=.1, zeppelin2=.1)
        auto = self.find("zeppelin noon", use=("fts", "vec"))
        self.assertEqual(self.names(auto), ["zeppelin0", "zeppelin1", "zeppelin2"])
        self.assertEqual(auto.diagnostics["related_withheld"], 1)
        both = self.find("zeppelin noon", use=("fts", "vec"), match="any")
        self.assertEqual([row["match_type"] for row in both], ["all_terms"] * 3 + ["meaning"])
        self.assertEqual(self.names(both[3:]), ["glacier"])
        # A requirement the neighbour does not meet keeps it out altogether.
        self.assertEqual(self.names(self.find('zeppelin "leaves at noon"', use=("fts", "vec"), match="any")),
                         ["zeppelin0", "zeppelin1", "zeppelin2"])

    def test_semantic_candidate_is_the_copy_that_meets_the_requirements(self):
        # The same Message-ID twice: a draft without the sentence the sent copy has.
        self.folder("Drafts", [mail("phrase", subject="Draft", body="Thank you, see you at the depot gate.")])
        self.refresh()
        self.vectors(phrase=.9)
        for query, folder in (('"covering my shift" xylophone', "INBOX"), ('"depot gate" xylophone', "Drafts"),
                              ("subject:rota xylophone", "INBOX"), ("subject:draft xylophone", "Drafts")):
            with self.subTest(query=query):
                found = self.find(query, use=("fts", "vec"))
                self.assertEqual([(row["folder"], row["match_type"]) for row in found], [(folder, "meaning")])

    def test_semantic_list_does_not_take_the_snippet_from_a_keyword_match(self):
        report = mail("ledger", subject="Ledger", body="See the attachment.")
        report.add_attachment(b"quasarbudget costs 42", maintype="text", subtype="plain", filename="ledger.txt")
        self.folder("Archive-1", [report])  # a name like Thunderbird's stale "-1" directories
        self.refresh()
        self.vectors(ledger=.9)
        found = self.find('"quasarbudget costs"', use=("fts", "vec"))
        self.assertEqual([(row["folder"], row["match_source"]) for row in found], [("Archive-1", "attachment")])
        self.assertIn("quasarbudget", found[0]["snippet"])

    def test_reindex_during_a_search_does_not_change_what_the_search_reads(self):
        def reindex_folder():
            # What a refresh of the folder does to a message: the same content under a new row id.
            conn = index.connect(self.db)
            columns = ",".join(row[1] for row in conn.execute("PRAGMA table_info(emails)") if row[1] != "id")
            old = conn.execute("SELECT id FROM emails WHERE message_id='<both@example.test>'").fetchone()[0]
            conn.execute(f"INSERT INTO emails({columns}) SELECT {columns} FROM emails WHERE id=?", (old,))
            conn.execute("DELETE FROM emails WHERE id=?", (old,))
            conn.commit()
            conn.close()

        class Interleaved:
            """The search's connection, with a reindex committed just before it counts the matches."""
            def __init__(self, conn):
                self.conn, self.pending = conn, True

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, *args):
                if self.pending and "COUNT(DISTINCT e.stable_key)" in sql:
                    self.pending = False
                    reindex_folder()
                return self.conn.execute(sql, *args)

        connect = index.connect
        with patch.object(search._index, "connect", side_effect=lambda *args, **kwargs: Interleaved(connect(*args, **kwargs))):
            found = self.find("zeppelin weekly")
        self.assertEqual([(row["message_id"], row["match_type"]) for row in found], [("<both@example.test>", "all_terms")])
        self.assertEqual(found.diagnostics["keyword_matched"], 1)
        self.assertEqual(self.names(self.find("zeppelin weekly")), ["both"])


class StandoutTests(MailFixture):
    """A semantic neighbour must be close to the query and stand out from the rest of the mailbox."""

    def setUp(self):
        super().setUp()
        self.folder("INBOX", [mail("target", subject="Norway", body="We need a glacier hiking licence."),
                              *[mail(f"filler{i}", subject=f"Note {i}", body="Routine note.") for i in range(110)]])
        home, self.account = self.account, self.profile / "ImapMail" / "other.test"
        self.account.mkdir()
        self.folder("INBOX", [mail(f"other{i}", subject=f"Trip {i}", body="Quiet trip.") for i in range(200)])
        self.account = home
        self.refresh()

    def find(self, *, filler, other, **kwargs):
        """Search with the target at cosine 0.6 and each group of messages spread over 0.2 from the given cosine."""
        cosines = {"target": .6, **{f"filler{i}": filler + i / 550 for i in range(110)},
                   **{f"other{i}": other + i / 1000 for i in range(200)}}
        keys = {row["message_id"][1:].split("@")[0]: row["stable_key"] for row in self.rows()}
        matrix = np.array([unit(value) for value in cosines.values()], dtype=np.float32)
        with patch.object(search._cache, "get", return_value=([keys[name] for name in cosines], matrix)), \
             patch.object(search, "_embedder", return_value=FakeModel()):
            return search.search("icy mountain walk routine", use=("fts", "vec"), db_path=self.db, **kwargs)

    def test_neighbour_far_above_the_rest_is_related(self):
        found = self.find(filler=0, other=0)
        self.assertEqual([(row["message_id"], row["match_type"]) for row in found], [("<target@example.test>", "meaning")])

    def test_neighbour_is_not_related_when_the_whole_mailbox_is_about_as_close(self):
        # Most messages are above the absolute floor here; none of them stands out.
        self.assertGreater(.6, search.SEMANTIC_FLOOR)
        self.assertEqual(self.find(filler=.45, other=.45), [])
        self.assertEqual(self.find(filler=.45, other=.45, match="any"), [])

    def test_what_is_ordinary_is_judged_inside_the_searched_account(self):
        # The other account is full of close messages; this account has one.
        self.assertEqual(self.find(filler=0, other=.45), [])
        scoped = self.find(filler=0, other=.45, account_prefix="example.test")
        self.assertEqual([row["message_id"] for row in scoped], ["<target@example.test>"])

    def test_vectors_of_deleted_messages_neither_set_the_bar_nor_take_candidate_places(self):
        target = next(row["stable_key"] for row in self.rows() if row["message_id"] == "<target@example.test>")

        def find(deleted):
            keys = [target, *(f"mid:<deleted{i}@example.test>" for i in range(len(deleted)))]
            matrix = np.array([unit(.85), *map(unit, deleted)], dtype=np.float32)
            with patch.object(search._cache, "get", return_value=(keys, matrix)), \
                 patch.object(search, "_embedder", return_value=FakeModel()):
                return search.search("icy mountain walk routine", use=("fts", "vec"), db_path=self.db)
        # Embeddings outlive their messages until the next embedding run. 110 of
        # them just below the one message that exists would raise the bar above it.
        found = find([.80 + i / 2750 for i in range(110)])
        self.assertEqual([(row["message_id"], row["match_type"]) for row in found], [("<target@example.test>", "meaning")])
        # More of them than the semantic list is long, all closer than that message.
        found = find([.99 - i / 10000 for i in range(450)])
        self.assertEqual([row["message_id"] for row in found], ["<target@example.test>"])
        self.assertFalse(found.diagnostics["candidate_coverage_limited"])


class MeaningOnlyTests(MailFixture):
    """Results by meaning alone need a query the mail shares a word with, and are few at any mailbox size."""

    def setUp(self):
        super().setUp()
        self.folder("INBOX", [*[mail(f"near{i}", subject=f"Fjord {i}", body="Kayak trip along the coast.")
                                for i in range(8)],
                              *[mail(f"filler{i}", subject=f"Note {i}", body="Routine note.") for i in range(110)]])
        self.refresh()

    def find(self, query, **kwargs):
        """Eight messages far above the rest by meaning, nearest first; the rest spread low."""
        cosines = {**{f"near{i}": .9 - i / 100 for i in range(8)}, **{f"filler{i}": i / 550 for i in range(110)}}
        keys = {row["message_id"][1:].split("@")[0]: row["stable_key"] for row in self.rows()}
        matrix = np.array([unit(cosines[name]) for name in cosines if name in keys], dtype=np.float32)
        with patch.object(search._cache, "get", return_value=([keys[name] for name in cosines if name in keys], matrix)), \
             patch.object(search, "_embedder", return_value=FakeModel()):
            return search.search(query, use=("fts", "vec"), db_path=self.db, deduplicate_threads=False, **kwargs)

    def names(self, results):
        return [row["message_id"][1:].split("@")[0] for row in results]

    def test_a_query_no_searched_message_shares_a_word_with_finds_nothing_by_meaning(self):
        for query in ("zxqv blorptak", "the and of", "qqq 9481"):
            for match in ("auto", "any"):
                with self.subTest(query=query, match=match):
                    found = self.find(query, match=match)
                    self.assertEqual(found, [])
                    self.assertEqual((found.diagnostics["tier"], found.diagnostics["related_withheld"]), ("none", 0))
                    self.assertFalse(found.diagnostics["candidate_coverage_limited"])
                    self.assertIn("No search word occurs in the searched mail", " ".join(found.diagnostics["warnings"]))
        # Inside an account it is that account's mail that has to share the word.
        self.account = self.profile / "ImapMail" / "other.test"
        self.folder("INBOX", [mail("elsewhere", subject="Elsewhere", body="Blorptak inventory.")])
        self.refresh()
        self.assertEqual(len(self.find("zxqv blorptak")), 5)
        self.assertEqual(self.find("zxqv blorptak", account_prefix="example.test"), [])

    def test_only_the_nearest_few_are_returned_by_meaning(self):
        for match in ("auto", "any"):
            with self.subTest(match=match):
                found = self.find("zxqv routine", match=match)
                self.assertEqual(self.names(found), [f"near{i}" for i in range(search.MEANING_RESULTS)])
                self.assertEqual({row["match_type"] for row in found}, {"meaning"})
                self.assertEqual((found.diagnostics["ranked_candidates"], found.diagnostics["related_withheld"]),
                                 (search.MEANING_RESULTS, 0))
                self.assertEqual(found.diagnostics["warnings"], [])
        # Behind exact matches, the withheld count is of what match="any" would add.
        self.folder("Other", [mail("exact", subject="Exact", body="zxqv routine")])
        self.refresh()
        auto = self.find("zxqv routine")
        self.assertEqual((self.names(auto), auto.diagnostics["related_withheld"]), (["exact"], search.MEANING_RESULTS))
        both = self.find("zxqv routine", match="any")
        self.assertEqual(len(both), 1 + search.MEANING_RESULTS)

    def test_results_related_by_keywords_are_not_capped(self):
        found = self.find("kayak trip coast zxqv")
        self.assertEqual(sorted(self.names(found)), sorted(f"near{i}" for i in range(8)))
        self.assertEqual({row["match_type"] for row in found}, {"some_terms"})
