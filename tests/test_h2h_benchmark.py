"""Check the head-to-head corpus labels and scoring, so neither side can be handed credit."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


corpus = _load("h2h_corpus")  # first: the harness imports it by name
benchmark = _load("h2h_benchmark")
MAILS = corpus.corpus()
CASES = corpus.cases(MAILS)


class CorpusTests(unittest.TestCase):
    def test_size_accounts_and_attachment_kinds(self):
        self.assertGreaterEqual(len(MAILS), 3000)
        self.assertEqual({mail.account for mail in MAILS}, set(corpus.ACCOUNTS))
        self.assertEqual(len({(mail.account, mail.folder) for mail in MAILS}), 10)
        suffixes = {Path(name).suffix for mail in MAILS for name, _ in mail.attachments}
        self.assertLessEqual({".pdf", ".docx", ".xlsx"}, suffixes)
        self.assertTrue(any(mail.references for mail in MAILS))
        self.assertTrue(all(address.endswith(".example.test") for mail in MAILS
                            for _, address in [mail.sender, *mail.to, *mail.cc]))

    def test_generation_is_deterministic(self):
        again = corpus.corpus()
        self.assertEqual([corpus.to_bytes(mail) for mail in MAILS[::97]], [corpus.to_bytes(mail) for mail in again[::97]])
        self.assertEqual(CASES, corpus.cases(again))

    def test_categories_are_balanced_and_labelled(self):
        for category in corpus.CATEGORIES:
            group = [case for case in CASES if case["category"] == category]
            self.assertGreaterEqual(len(group), 10, category)
            for case in group:
                if category == "negative":
                    self.assertEqual(case["expected"], [])
                else:
                    self.assertTrue(1 <= len(case["expected"]) <= corpus.K, case["id"])

    def test_phrase_rule_rejects_the_same_words_apart(self):
        spec = next(case for case in CASES if case["id"] == "phrase-spare-key")
        by_key = {mail.key: mail for mail in MAILS}
        self.assertTrue(corpus.relevant(spec, by_key["n-phrase-neighbour"]))
        self.assertFalse(corpus.relevant(spec, by_key["n-phrase-neighbour-foil"]))

    def test_state_and_folder_conditions_narrow_the_answer(self):
        by_id = {case["id"]: case for case in CASES}
        sender = {**by_id["state-unread-sender"]}
        del sender["unread"]
        self.assertGreater(sum(corpus.relevant(sender, mail) for mail in MAILS), len(by_id["state-unread-sender"]["expected"]))
        scoped = {key: value for key, value in by_id["state-folder-keyword"].items() if key not in {"account", "folder"}}
        self.assertGreater(sum(corpus.relevant(scoped, mail) for mail in MAILS), len(by_id["state-folder-keyword"]["expected"]))

    def test_attachments_are_readable_documents(self):
        from thunderbird_mcp import attachments
        text = "Wall thermostat model TR-4410. Año de garantía (dos)."
        for name, build in (("a.pdf", corpus.make_pdf), ("a.docx", corpus.make_docx), ("a.xlsx", corpus.make_xlsx)):
            extracted = attachments.extract_text(build(text), name)["text"]
            self.assertIn("TR-4410", extracted, name)
            self.assertIn("garantía", extracted, name)

    def test_written_profile_matches_the_corpus(self):
        with tempfile.TemporaryDirectory() as temporary:
            summary = corpus.write_corpus(Path(temporary), MAILS)
            inbox = Path(summary["profile"]) / "Mail" / corpus.ACCOUNTS["work"] / "Inbox"
            self.assertEqual(inbox.read_bytes().count(b"\nFrom - ") + 1, summary["folders"][f"{corpus.ACCOUNTS['work']}/Inbox"])
            self.assertEqual(summary["messages"], len(MAILS))
            self.assertEqual(benchmark.load_cases(Path(temporary)), CASES)


class ScoreTests(unittest.TestCase):
    def _results(self, answer):
        return {case["id"]: {"ids": answer(case), "latency_ms": [1.0, 3.0]} for case in CASES}

    def test_perfect_answers(self):
        table = benchmark.summarise(CASES, self._results(lambda case: [benchmark._bare(i) for i in case["expected"]]))
        self.assertEqual(table["all"]["recall_at_k"], 1)
        self.assertEqual(table["all"]["precision"], 1)
        self.assertEqual(table["all"]["mrr"], 1)
        self.assertEqual(table["negative"]["negative_cases_with_false_positives"], 0)
        self.assertNotIn("recall_at_k", table["negative"])

    def test_wrong_duplicate_and_late_answers_earn_nothing_extra(self):
        case = next(case for case in CASES if len(case["expected"]) == 2)
        first = benchmark._bare(case["expected"][0])
        self.assertEqual(benchmark.score_case(case, [first] * 5)["recall"], .5)
        self.assertEqual(benchmark.score_case(case, [first] * 5)["precision"], .2)
        late = ["x"] * corpus.K + [first]
        self.assertEqual(benchmark.score_case(case, late)["recall"], 0)
        self.assertEqual(benchmark.score_case(case, ["x", first])["reciprocal_rank"], .5)
        self.assertEqual(benchmark.score_case(case, [])["precision"], 0)

    def test_any_result_on_a_negative_case_is_counted(self):
        table = benchmark.summarise(CASES, self._results(lambda case: ["x"]))
        self.assertEqual(table["negative"]["negative_cases_with_false_positives"], table["negative"]["negative_cases"])
        self.assertEqual(table["all"]["recall_at_k"], 0)

    def test_paired_difference_is_zero_for_equal_systems(self):
        results = self._results(lambda case: [benchmark._bare(i) for i in case["expected"]])
        difference = benchmark.paired_difference(CASES, results, results, resamples=50)
        self.assertEqual(difference["all"]["difference"], 0)
        self.assertNotIn("negative", difference)


class CallTests(unittest.TestCase):
    FOLDERS = {(account, folder): f"mailbox://x@{directory}/{folder}"
               for account, directory in corpus.ACCOUNTS.items() for folder in corpus.BACKGROUND[account]}

    def _case(self, name):
        return next(case for case in CASES if case["id"] == name)

    def test_each_side_gets_its_documented_operators(self):
        case = self._case("header-sender-dates")
        ours = benchmark.ours_call(case, semantic=False)
        self.assertEqual(ours["arguments"]["sender"], case["sender"])
        self.assertEqual((ours["arguments"]["since"], ours["arguments"]["until"]), ("2026-03-01", "2026-03-31"))
        theirs = benchmark.theirs_calls(case, self.FOLDERS)
        self.assertEqual(theirs[0]["arguments"]["query"], "from:" + case["sender"])
        self.assertNotIn("searchBody", theirs[0]["arguments"])

    def test_body_text_uses_gloda_and_state_filters_reach_both_sides(self):
        case = self._case("state-unread-keywords")
        theirs = benchmark.theirs_calls(case, self.FOLDERS)[0]["arguments"]
        self.assertTrue(theirs["searchBody"] and theirs["unreadOnly"])
        ours = benchmark.ours_call(case, semantic=True)
        self.assertEqual(ours["unsupported"], [])
        self.assertIs(ours["arguments"]["unread"], True)
        self.assertNotIn("starred", ours["arguments"])
        self.assertFalse(ours["arguments"]["deduplicate_threads"])
        starred = benchmark.ours_call(self._case("state-flagged-dates"), semantic=False)
        self.assertIs(starred["arguments"]["starred"], True)
        self.assertEqual(starred["unsupported"], [])

    def test_message_id_and_attachment_name_calls(self):
        case = self._case("header-message-id")
        self.assertEqual(benchmark.ours_call(case, semantic=True)["tool"], "get_email")
        self.assertTrue(benchmark.theirs_calls(case, self.FOLDERS)[0]["arguments"]["query"].startswith("mid:<"))
        calls = benchmark.theirs_calls(self._case("attname-floorplan"), self.FOLDERS)
        self.assertEqual({call["tool"] for call in calls}, {"searchAttachments"})
        self.assertEqual(len(calls), len(self.FOLDERS))
        self.assertEqual(benchmark.ours_call(self._case("attname-floorplan"), semantic=False)["arguments"]["attachment"], "floorplan")

    def test_result_ids_are_merged_newest_first_and_cut(self):
        payloads = [[{"id": "a", "date": "2026-01-01"}], {"messages": [{"id": "<b>", "date": "2026-02-01"}]}, {"error": "x"}]
        self.assertEqual(benchmark.theirs_ids(payloads, 10), ["b", "a"])
        self.assertEqual(benchmark.theirs_ids(payloads, 1), ["b"])
        self.assertEqual(benchmark.ours_ids("search_email", {"results": [{"message_id": "<a>"}]}), ["a"])
        self.assertEqual(benchmark.ours_ids("get_email", {"error": "not found"}), [])


if __name__ == "__main__":
    unittest.main()
