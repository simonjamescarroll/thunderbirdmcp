# Search benchmark: thunderbird-mcp and the TKasperczyk/thunderbird-mcp add-on

First run on 16 December 2026; second run on 18 December 2026, after this
project changed its search in response to the first. This page reports both
runs of one head-to-head search test between this project and the most adopted
Thunderbird MCP server,
[TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp)
(about 510 GitHub stars on 16 December).
It was written and run by this project's side, on a synthetic mailbox that this
side authored, and the second run measures code that was changed after its
authors had seen the first run's results on the same queries. Read the
[limits](#limits) and the [changes after results were seen](#changes-after-results-were-seen)
before quoting any number.

## Summary

Second run (18 December 2026), same mailbox, same 99 queries, same add-on
release:

- On the five kinds of query the add-on has a feature for (header lookups,
  exact phrases, keywords, unread/starred/folder filters, attachment file names;
  55 queries), both tools found every expected message, returned nothing else
  and put an expected message first every time.
- For the 10 queries that should match nothing, the add-on returned nothing.
  This project returned nothing in keyword mode and one result for one query in
  its default mode.
- This project found the message for all 12 queries whose words occur only
  inside a PDF, DOCX or XLSX attachment. The add-on found none: it searches
  attachment file names and types, not attachment text.
- With one misspelt word, this project found the messages for 10 of 10 queries
  in both modes. The add-on found none, and all 10 when the same queries were
  spelt correctly.
- For 12 descriptions worded differently from the message, this project found
  6 in default mode and 1 in keyword mode. The add-on found none.
- Median query time over the 89 positive queries was 4 ms for the add-on, 7 ms
  for this project in keyword mode and 24 ms in default mode.
- The add-on needs Thunderbird running with the add-on installed; this project
  reads Thunderbird's files and does not.

First run (16 December 2026), before the search changes: on the same 55
queries the add-on was also perfect, while this project found 83 of the 88
expected messages (94%) and only 22% (default mode) to 26% (keyword mode) of
the results it returned were relevant. Averaged per query, as in the tables,
that is recall 0.98 and precision 0.43 to 0.50. It
returned results for 2 (keyword mode) and 6 (default mode) of the 10 queries
that should match nothing; it put an exact phrase first in 5 of 10 cases; and
it found 5 (keyword mode) and 6 (default mode) of the 12 paraphrases. The
[first-run tables](#first-run-16-december-2026) are kept below.

The second run does not show that the two tools are equal on those 55 queries
in general. It shows that this project now passes the 55 queries it was fixed
against. Which of the differences matters depends on what you search for.

## What was compared

| | This project | Add-on |
|---|---|---|
| Project | [simonjamescarroll/thunderbirdmcp](https://github.com/simonjamescarroll/thunderbirdmcp) | [TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp) |
| Version | second run: 0.6.0 development tree at commit `f8d14dd`; first run: search code at commit `45446e7` (its raw results record `b7dc0b7`, the benchmark commit on top of it) | release `v0.11.0` (3 December 2026), commit `7aa2573`, in both runs |
| Files | this repository | `thunderbird-mcp-v0.11.0.xpi`, SHA-256 `5a0d3798bd811096dbba959beaae18f738d916c5a4a5c73e36fa754c9a13629a`; `mcp-bridge.cjs`, SHA-256 `19d099d0cb99c85e4f0579e1c01cfceb9a193f6cb7fbf2ebdad9de9cbd1b7256` |
| Design | Python. Indexes the mail Thunderbird has downloaded into SQLite (FTS5), with optional local embeddings and extracted attachment text | Thunderbird add-on with a local HTTP server and a Node.js stdio bridge. Header search over Thunderbird's folder databases; body search through Thunderbird's own Gloda index |
| Interface tested | MCP over stdio: `search_email`, `get_email` | MCP over stdio through its bridge: `searchMessages`, `searchAttachments` |
| Modes | keyword (`semantic=false`) and default (`semantic=true`, embeddings built) | one |
| Thunderbird must be running | no | yes |

Machine: Intel Core i7-1365U laptop (12 logical CPUs, 30 GB RAM), Linux 6.8,
Python 3.12.13, Node.js 20.19.5, Thunderbird 140.7.1esr (Ubuntu package).


## Method

### Mailbox

`scripts/h2h_corpus.py` generates the mailbox deterministically (the ten mbox
files hash to SHA-256
`a9f2c4faf3e383fa5fa4c5012098dba00696f140add44034dafb95885cee2479`). Nothing in
it is real mail.

- 3,193 messages in two accounts (work and home) and ten folders.
- 3,000 messages come from sentence templates in English and Spanish, about a
  quarter of them replies that quote their parent. They are the distractors.
- 193 hand-written messages are the answers to the queries and their near
  misses, for example a message that contains every word of a phrase but not
  the phrase.
- 202 attachments: 65 PDF, 39 DOCX, 52 XLSX, 21 TXT and 25 CSV.
- About 15% of received messages are unread and 88 messages are starred.

### Queries

99 queries in nine categories, fixed before either system was run (commit
`b7dc0b7`). No query or expected answer was changed afterwards.

| Category | Queries | What it asks |
|---|---:|---|
| header | 12 | sender, recipient, subject words, date range, Message-ID |
| phrase | 10 | an exact phrase from the body, typed in quotes |
| keywords | 11 | two to four words that must all occur in the subject or body |
| state | 12 | unread, starred or folder-scoped lookups (four of each) |
| attachment_name | 10 | a full or partial attachment file name |
| attachment_text | 12 | words that occur only inside a PDF, DOCX or XLSX (four of each) |
| paraphrase | 12 | a description of one message in words the message does not use |
| typo | 10 | a keyword query with one letter dropped, swapped or replaced |
| negative | 10 | queries that no message satisfies |

Expected answers are computed from the generated mailbox by rule, never from
what a system returned. A message is relevant only if it meets every stated
condition: sender and recipient are substrings of the header; subject words all
occur in the subject; keywords all occur as whole words in the subject or the
unquoted body, ignoring case and accents; a phrase occurs word for word; a
typo query is judged by its correct spelling; a paraphrase has exactly the one
message it was written to describe. The generator refuses a query if its answer
would depend on quoted reply text or on a word ending, if a positive query has
more than 10 answers, or if a paraphrased message contains every content word of
its query. The full rule is in `EXPECTED_ANSWER_RULE` in the script.

Half of the misspelt words occur in three or more messages and half in one or
two, because at the time of the first run this project corrected spelling only
towards words it had seen at least three times.

### Calls

Each system was asked for at most 10 results per query, through its own MCP
stdio interface, with the single most favourable call its documented tools
allow. Every call is recorded per query in the raw results.

This project (`ours_call` in `scripts/h2h_benchmark.py`):

- `search_email` with the query text and the `sender`, `recipient`, `since`,
  `until`, `folder` and `attachment` filters, and `deduplicate_threads=false`
  because answers are counted per message.
- `get_email(reference=<Message-ID>)` for Message-ID lookups.
- Second run: a phrase is sent in double quotes, each subject word as a
  `subject:` operator, and unread or starred state as the `unread` and `starred`
  filters. Results are returned in the default `match="auto"` mode.
- First run: the project had no unread or starred filter, no subject-only
  operator and ignored quotes. Phrases were sent in quotes all the same; the
  other conditions were left out of the call and the answer was still scored
  against them.

Add-on (`theirs_calls`):

- Header lookups: `searchMessages` with the documented `from:`, `to:` or
  `subject:` operator, `mid:` for Message-IDs, and `startDate`, `endDate`,
  `folderPath`, `unreadOnly`, `flaggedOnly`. A query takes one operator, so the
  one case with a sender and a subject word sends both as plain words.
- Body text: `searchMessages` with `searchBody: true`. Phrases are sent in
  double quotes. Gloda requires every word, so natural-language queries are sent
  without function words ("when are they fixing the broken elevator" becomes
  "fixing broken elevator").
- Attachment file names: `searchAttachments` looks at one folder per call, so
  it is called once for each of the ten folders with `maxResults: 200` (it
  inspects four times that many flagged messages per folder) and the answers
  are merged newest first. Latency is the sum of the ten calls.

### Running the add-on

The add-on ran in Thunderbird 140.7.1esr under `xvfb-run`, in a new throwaway
profile with a temporary `HOME`, started with `--no-remote --new-instance`. The
harness, Thunderbird and the Node.js bridge all ran inside `unshare -rn`, a
network namespace with only a loopback interface; the harness checks that no
outside address is reachable before it starts anything.

- The release XPI was copied to `<profile>/extensions/thunderbird-mcp@tkasperczyk.dev.xpi`.
  The contents of the XPI match the `extension/` directory of the tag, plus a
  build-info file and the licence.
- Only `extensions.autoDisableScopes=0` was needed to load the unsigned add-on
  on this Thunderbird build. The run also set `extensions.enabledScopes=15`,
  `extensions.experiments.enabled=true` and `xpinstall.signatures.required=false`,
  which a separate check showed to be unnecessary here.
- The two accounts are declared as POP3 accounts, so their mail is local.
  Thunderbird parsed the mbox files itself (the harness calls the add-on's
  `refreshFolder` on each folder).
- Thunderbird ran in online mode, not with `-offline`: Gloda does not index
  while Thunderbird is offline. The network namespace is what kept it off the
  network.
- The mbox files mark messages that have attachments with Thunderbird's
  attachment flag, which `searchAttachments` relies on.
- `storage.sqlite.exclusiveLock.enabled=false` let the harness read Gloda's
  database while Thunderbird ran.

### Was Gloda's index complete?

Yes, by four checks, all recorded in the raw results:

1. `listFolders` reported the corpus message count for each of the ten folders.
2. Gloda's database held an indexed row with body text for 3,193 of 3,193
   corpus Message-IDs and no folder marked dirty, on three checks 10 seconds
   apart. Queries started only after that.
3. A phrase taken from the newest template message of each folder was found
   through `searchMessages(searchBody: true)` in 10 of 10 folders.
4. The ten typo queries, spelt correctly, each returned all their expected
   messages.

### Metrics

Every score in the tables is the average over the queries of a category, so
a query with one expected message weighs as much as one with six.

- Recall@10: share of the expected messages among the first 10 results.
- Precision: share of the returned results (at most 10) that were expected.
- MRR: 1 / rank of the first expected message, 0 if none.
- Top-1: whether the first result was expected.
- Negative queries: how many returned any result, and how many results.
- Latency: wall time of the MCP `tools/call` round trip, each query asked three
  times after one warm-up call; median and 95th percentile.

## Results

Second run, 18 December 2026. Generated from the raw results with
`uv run python scripts/h2h_benchmark.py tables docs/benchmark-results.json`.

| Category | System | Cases | Recall@10 | Precision | MRR | Top-1 | Median ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| header | this project, keyword | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 6 | 9 |
| header | this project, default | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 19 |
| header | add-on v0.11.0 | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 30 | 43 |
| phrase | this project, keyword | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 5 | 7 |
| phrase | this project, default | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 20 | 38 |
| phrase | add-on v0.11.0 | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 5 | 10 |
| keywords | this project, keyword | 11 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 12 |
| keywords | this project, default | 11 | 1.00 | 1.00 | 1.00 | 1.00 | 29 | 48 |
| keywords | add-on v0.11.0 | 11 | 1.00 | 1.00 | 1.00 | 1.00 | 4 | 7 |
| state | this project, keyword | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 9 |
| state | this project, default | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 13 | 36 |
| state | add-on v0.11.0 | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 15 |
| attachment_name | this project, keyword | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 9 |
| attachment_name | this project, default | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 9 | 19 |
| attachment_name | add-on v0.11.0 | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 145 | 172 |
| attachment_text | this project, keyword | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 10 |
| attachment_text | this project, default | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 28 | 49 |
| attachment_text | add-on v0.11.0 | 12 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 3 |
| paraphrase | this project, keyword | 12 | 0.08 | 0.08 | 0.08 | 0.08 | 9 | 13 |
| paraphrase | this project, default | 12 | 0.50 | 0.43 | 0.50 | 0.50 | 32 | 50 |
| paraphrase | add-on v0.11.0 | 12 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 3 |
| typo | this project, keyword | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 10 |
| typo | this project, default | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 29 | 39 |
| typo | add-on v0.11.0 | 10 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 3 |
| first five categories | this project, keyword | 55 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 9 |
| first five categories | this project, default | 55 | 1.00 | 1.00 | 1.00 | 1.00 | 16 | 39 |
| first five categories | add-on v0.11.0 | 55 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 155 |
| all positive cases | this project, keyword | 89 | 0.88 | 0.88 | 0.88 | 0.88 | 7 | 11 |
| all positive cases | this project, default | 89 | 0.93 | 0.92 | 0.93 | 0.93 | 24 | 46 |
| all positive cases | add-on v0.11.0 | 89 | 0.62 | 0.62 | 0.62 | 0.62 | 4 | 149 |

| Negative queries | System | Cases | Cases with any result | Results returned | Median ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|
| negative | this project, keyword | 10 | 0 | 0 | 6 | 13 |
| negative | this project, default | 10 | 1 | 1 | 23 | 44 |
| negative | add-on v0.11.0 | 10 | 0 | 0 | 3 | 157 |

The "all positive cases" rows average over a category mix that this project
chose. 34 of the 89 queries are in three categories the add-on has no feature
for, so those rows say more about the mix than about either tool. Compare
categories, not totals. Their latency columns, unlike their scores, are over
all 99 queries, the negative ones included.

One of the 10 negative queries is a lookup of a Message-ID that does not exist.
This project answers it with a tool error ("Message is not in the local
index"), the add-on with an empty result; both are counted as no result.

### Setup cost

| | This project | Add-on |
|---|---|---|
| Before the first query | index build 10 s (9 to 22 s across runs; includes extracting text from 202 attachments); embeddings for default mode a further 117 s on CPU, with the model already downloaded | Thunderbird start to add-on ready 1 s; folders parsed by 3 s; Gloda complete 53 s after start |
| First call after start | keyword 0.02 s; default 0.9 s (loads the embedding model) | 0.003 s |
| Thunderbird must be running | no | yes |

The add-on's 1 s does not include installing the add-on, which a user does by
hand once. A first run of this project's default mode also downloads the
embedding model.

### Where the add-on did better

- **Latency against default mode.** Median 4 ms against 24 ms over the positive
  queries. Against keyword mode (7 ms) the difference is inside the noise of
  this machine.
- **Negative queries in default mode.** 0 of 10 against 1 of 10: "minutes of
  the shareholders assembly in Geneva" returned one message by meaning.
- **Setup when Thunderbird is already running.** Gloda indexed 3,193 messages
  in under a minute; this project's default mode needed about two minutes.

### Ties

- **Header, phrase, keyword, state and attachment-name queries**: recall,
  precision, MRR and top-1 are 1.00 on both sides.
- **Attachment file names**: the add-on needed ten calls and 145 ms because
  `searchAttachments` reads one folder at a time; this project needed one call
  and 8 ms. A single default call to the add-on covers only the Inboxes.

### Where this project did better

- **Text inside attachments**: 12 of 12 against 0 of 12. The add-on does not
  index attachment contents, so this is a missing feature, not a ranking
  difference.
- **Typos**: 10 of 10 in both modes against 0 of 10. Gloda needs every word as
  typed and matched none.
- **Paraphrases**: 6 of 12 in default mode and 1 of 12 in keyword mode against
  0 of 12. Half of the paraphrased messages were not found even with
  embeddings. The add-on has no search by meaning.

### Default mode against keyword mode

Default mode (embeddings) found five more paraphrased messages than keyword
mode and was otherwise identical in quality on this test. It returned one
result for one negative query and was about three times slower.

### What the second run cost this project

The search changes traded recall on loosely worded queries for precision.
Keyword mode found 5 of 12 paraphrases in the first run and 1 of 12 in the
second: a message that shares only a minority of a query's words is no longer
returned. Default mode's paraphrase recall is unchanged at 6 of 12.

### How large a difference is meaningful

Each category has 10 to 12 queries, so one query moves a score by 0.08 to 0.10.
A paired bootstrap over queries gives these 95% intervals for the recall
difference in the second run:

| Category | Recall@10 difference: keyword − add-on (95% interval) | default − add-on (95% interval) |
|---|---:|---:|
| header | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| phrase | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| keywords | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| state | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| attachment_name | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| attachment_text | +1.00 (+1.00 to +1.00) | +1.00 (+1.00 to +1.00) |
| paraphrase | +0.08 (+0.00 to +0.25) | +0.50 (+0.25 to +0.75) |
| typo | +1.00 (+1.00 to +1.00) | +1.00 (+1.00 to +1.00) |
| first five categories | +0.00 (+0.00 to +0.00) | +0.00 (+0.00 to +0.00) |
| all positive cases | +0.26 (+0.17 to +0.35) | +0.31 (+0.21 to +0.42) |

- Within a category, treat a difference under about 0.3 (three queries) as
  noise. The gap between this project's keyword mode and the add-on on
  paraphrases is one query.
- The differences that are clear at this size are the ones that come from a
  feature the add-on lacks: attachment text, typos and, in default mode,
  paraphrases.
- The intervals describe these queries on this mailbox. They do not cover how
  the queries were chosen, or that this project was changed after seeing them,
  which are the larger uncertainties.
- Latency was measured on a laptop doing other work, and it is noisy. In the
  five runs of the add-on made while preparing this page its overall median
  was 3 to 11 ms; only the two published runs have raw data in the repository,
  and both are at about 4 ms. Treat latency
  differences under a factor of three as noise. The returned results of the
  add-on were identical in every run.

### First run, 16 December 2026

This project at commit `45446e7`, before the search changes; the add-on at the
same release. Raw results: [`docs/benchmark-results-before.json`](benchmark-results-before.json).

| Category | System | Cases | Recall@10 | Precision | MRR | Top-1 | Median ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| header | this project, keyword | 12 | 1.00 | 0.71 | 1.00 | 1.00 | 8 | 21 |
| header | this project, default | 12 | 1.00 | 0.66 | 0.96 | 0.92 | 25 | 116 |
| header | add-on v0.11.0 | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 29 | 41 |
| phrase | this project, keyword | 10 | 1.00 | 0.15 | 0.75 | 0.50 | 18 | 34 |
| phrase | this project, default | 10 | 1.00 | 0.11 | 0.75 | 0.50 | 97 | 153 |
| phrase | add-on v0.11.0 | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 4 | 10 |
| keywords | this project, keyword | 11 | 1.00 | 0.19 | 1.00 | 1.00 | 12 | 35 |
| keywords | this project, default | 11 | 1.00 | 0.13 | 1.00 | 1.00 | 68 | 124 |
| keywords | add-on v0.11.0 | 11 | 1.00 | 1.00 | 1.00 | 1.00 | 4 | 8 |
| state | this project, keyword | 12 | 0.93 | 0.42 | 0.81 | 0.67 | 9 | 16 |
| state | this project, default | 12 | 0.93 | 0.27 | 0.79 | 0.67 | 37 | 100 |
| state | add-on v0.11.0 | 12 | 1.00 | 1.00 | 1.00 | 1.00 | 8 | 15 |
| attachment_name | this project, keyword | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 10 |
| attachment_name | this project, default | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 15 | 17 |
| attachment_name | add-on v0.11.0 | 10 | 1.00 | 1.00 | 1.00 | 1.00 | 135 | 195 |
| attachment_text | this project, keyword | 12 | 1.00 | 0.81 | 1.00 | 1.00 | 11 | 16 |
| attachment_text | this project, default | 12 | 1.00 | 0.10 | 1.00 | 1.00 | 78 | 117 |
| attachment_text | add-on v0.11.0 | 12 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 3 |
| paraphrase | this project, keyword | 12 | 0.42 | 0.09 | 0.31 | 0.25 | 16 | 32 |
| paraphrase | this project, default | 12 | 0.50 | 0.05 | 0.44 | 0.42 | 87 | 154 |
| paraphrase | add-on v0.11.0 | 12 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 2 |
| typo | this project, keyword | 10 | 0.90 | 0.52 | 0.78 | 0.70 | 9 | 12 |
| typo | this project, default | 10 | 1.00 | 0.21 | 0.93 | 0.90 | 62 | 106 |
| typo | add-on v0.11.0 | 10 | 0.00 | 0.00 | 0.00 | 0.00 | 2 | 2 |
| first five categories | this project, keyword | 55 | 0.98 | 0.50 | 0.91 | 0.84 | 10 | 26 |
| first five categories | this project, default | 55 | 0.98 | 0.43 | 0.90 | 0.82 | 51 | 128 |
| first five categories | add-on v0.11.0 | 55 | 1.00 | 1.00 | 1.00 | 1.00 | 7 | 143 |
| all positive cases | this project, keyword | 89 | 0.90 | 0.49 | 0.83 | 0.76 | 11 | 24 |
| all positive cases | this project, default | 89 | 0.92 | 0.31 | 0.85 | 0.80 | 61 | 128 |
| all positive cases | add-on v0.11.0 | 89 | 0.62 | 0.62 | 0.62 | 0.62 | 4 | 138 |

| Negative queries | System | Cases | Cases with any result | Results returned | Median ms | p95 ms |
|---|---|---:|---:|---:|---:|---:|
| negative | this project, keyword | 10 | 2 | 20 | 8 | 20 |
| negative | this project, default | 10 | 6 | 60 | 53 | 131 |
| negative | add-on v0.11.0 | 10 | 0 | 0 | 2 | 139 |

What the first run showed, and what the second run's changes were made for:

- **Precision.** This project ranked candidates that matched any query word
  (and, in default mode, the nearest messages by meaning) and filled the list
  up to the limit, so one right answer usually arrived with nine wrong ones.
- **Negative queries.** In default mode it returned 10 results for a random
  string, because semantic search always returned its nearest messages.
- **Exact phrases.** It did not treat quotes as a phrase; the near miss with
  the same words apart often ranked first.
- **Unread and starred mail.** `search_email` could not filter on either.
- **Subject-only lookups.** It had no subject operator.

## Reproduce

Linux with user namespaces (`unshare`), `xvfb-run`, Thunderbird, Node.js 18 or
later and `uv`. The harness never opens a profile under `~/.thunderbird` and
stops only the Thunderbird process it started.

```bash
git clone https://github.com/simonjamescarroll/thunderbirdmcp && cd thunderbirdmcp
uv sync --locked

# 1. The mailbox and the 99 labelled queries (prints mbox_sha256 a9f2c4fa...2479)
uv run python scripts/h2h_corpus.py /tmp/h2h-corpus

# 2. This project: index, query in keyword mode, embed, query in default mode
uv run python scripts/h2h_benchmark.py ours --corpus /tmp/h2h-corpus --out /tmp/h2h-ours.json

# 3. The add-on at its pinned release, in a throwaway profile without network
curl -L -o /tmp/thunderbird-mcp-v0.11.0.xpi \
  https://github.com/TKasperczyk/thunderbird-mcp/releases/download/v0.11.0/thunderbird-mcp-v0.11.0.xpi
sha256sum /tmp/thunderbird-mcp-v0.11.0.xpi   # 5a0d3798bd811096dbba959beaae18f738d916c5a4a5c73e36fa754c9a13629a
git clone --depth 1 --branch v0.11.0 https://github.com/TKasperczyk/thunderbird-mcp /tmp/tkasperczyk-thunderbird-mcp
uv run python scripts/h2h_benchmark.py competitor --corpus /tmp/h2h-corpus \
  --xpi /tmp/thunderbird-mcp-v0.11.0.xpi \
  --bridge /tmp/tkasperczyk-thunderbird-mcp/mcp-bridge.cjs \
  --tag v0.11.0 --commit 7aa257345dfdfe8f62064630d428bb859b0ce40e \
  --out /tmp/h2h-addon.json

# 4. Scores and tables
uv run python scripts/h2h_benchmark.py report --ours /tmp/h2h-ours.json \
  --competitor /tmp/h2h-addon.json --out /tmp/h2h-results.json
uv run python scripts/h2h_benchmark.py tables /tmp/h2h-results.json
```

Pass `--thunderbird PATH` if the Thunderbird binary is not at
`/usr/lib/thunderbird/thunderbird`. Step 3 takes about two minutes and step 2
about three.

Raw results: [`docs/benchmark-results.json`](benchmark-results.json) (second run) and
[`docs/benchmark-results-before.json`](benchmark-results-before.json) (first run). For each
query it holds the conditions, the expected Message-IDs, and per system the
exact tool calls, the returned Message-IDs, the three timings and the scores;
plus versions, hashes, the machine, setup timings and the Gloda checks.


## Limits

- **One side wrote the test.** This project chose the categories, wrote the
  mailbox and the queries, and decided which call is the most favourable for
  each tool. Three of the nine categories are things only this project has a
  feature for. A different mix gives a different total.
- **The second run is not a blind test.** This project's search was changed
  because of the first run, by people who had seen which queries failed, and
  the changed code was run against the same 99 queries several times before
  the published run. Its two relevance thresholds were tuned on 59 separate
  calibration queries, but those are over the same mailbox and were written by
  the same side. A perfect score on the 55 shared queries means the reported
  defects are fixed on these queries; expect lower numbers on mail and
  questions this project has not seen.
- **Synthetic mail.** Templated sentences are more repetitive and much shorter
  than real mail. There are no HTML newsletters, long threads, mailing lists,
  signatures, large attachments or scanned PDFs. Hand-written queries about
  hand-written messages are easier than real questions about real mail.
- **Small.** 3,193 messages and 10 to 12 queries per category. Nothing here
  shows how either tool behaves at 100,000 messages.
- **The negative-query result did not carry over to real mail.** After the
  second run, this project's code at that commit was tried on one real mailbox
  of about 59,000 messages (43,600 embedded). In default mode 34 of 40 random
  nonsense strings returned 1 to 20 results by meaning; keyword mode returned
  none. The semantic thresholds had been set on this page's 3,193-message
  mailbox, and the best score among N messages rises with N. The project now
  returns results by meaning alone only when a query word occurs in the mail,
  and at most five of them; on the same real mailbox 2 of 40 nonsense strings
  then returned results, five each. That check is one mailbox, run by this
  project's side, with no raw data published.
- **One machine, one Thunderbird version, one release of each tool**, on
  Linux, with one date. This project ranks newer mail slightly higher, so its
  ranking can shift as the fixed message dates age.
- **One competitor.** Other Thunderbird MCP servers were not tested.
- **Local accounts only.** The mailbox sits in POP3-style local folders.
  With IMAP, the add-on's body search needs folders synchronised for offline
  use and can also read mail from the server; this project sees only what
  Thunderbird has downloaded. Neither was exercised.
  This matters most for the state queries: this project's local unread and
  starred filters work only for Local Folders, POP3 and feed accounts, where
  Thunderbird writes that state into the mail file. For IMAP accounts it
  leaves them out and points to its live server search, which this test does
  not exercise; the add-on reads the state from Thunderbird for every account
  type.
- **One call per query.** A real agent retries with other words, pages through
  results or opens messages. A tool that returns nothing invites a retry; a
  tool that returns ten loosely related messages costs reading time. Neither
  effect is measured.
- **Favourable assumptions for the add-on.** The mailbox sets the attachment
  flag that `searchAttachments` relies on, and attachment lookups were given
  ten calls. A single call would have covered the two Inboxes only.
- **Favourable assumptions for this project.** Thread grouping was turned off,
  and Message-ID lookups used `get_email` rather than search.
- **Precision depends on the result limit.** Both tools were asked for 10. With
  one expected message, a tool that always fills the list cannot score above
  0.10 on that query.
- **Outside the scored queries**, a Gloda phrase search that began with the
  word right after an inverted question mark ("¿Vienes a comer…" searched as
  "Vienes a comer") matched nothing, while the same phrase starting one word
  later matched all 30 messages. No scored query starts that way. Thunderbird's
  source also shows that Gloda drops query terms shorter than three characters.
- **Not measured at all:** installation effort; how quickly new mail becomes
  searchable; searching the server directly; anything that writes (drafts,
  sending, flags, moves, filters); calendars and contacts; the add-on's native
  Thunderbird features and its 53 tools; this project's other tools; memory
  and disk use; behaviour on Windows or macOS.


## Changes after results were seen

Within the first run, no query, expected answer or scored call was changed
after the first results. The call this project receives did change for the
second run, as described below.
Three harness changes were made after the first complete run and do not affect
scores: a warm-up call so that loading the embedding model is not counted as
query latency; the wording of the ten Gloda probe phrases; and the unscored
re-run of the typo queries with correct spelling.

Three choices were made while getting the add-on to run, before any labelled
query was sent to it: running Thunderbird online inside the network namespace
(Gloda indexed nothing offline); asking `searchAttachments` for `maxResults: 200`
instead of 10 (it inspects only four times `maxResults` flagged messages per
folder); and the preference that lets the harness read Gloda's database.
### Between the first and the second run

No query, expected answer or add-on call was changed. The mailbox is
byte-identical (same SHA-256). What changed is this project and the call the
harness makes to it:

- **This project's search** now returns only messages that match every query
  word when there are any, and otherwise related ones above a relevance
  threshold, without filling the list; treats quoted text as a required
  phrase; has a `subject:` operator and unread/starred filters; and corrects
  misspellings towards words that occur in one or two messages when the typed
  word finds nothing.
- **The harness call** for this project sends subject words as `subject:`
  operators and unread/starred conditions as filters. In the first run those
  conditions could not be expressed.
- **Thresholds.** The keyword and semantic relevance thresholds were chosen on
  59 calibration queries (`dev_specs` in `scripts/h2h_corpus.py`) over the same
  mailbox, not on the 99. Four calibration queries share look-alike target
  messages with published ones, because the mailbox could not grow.
- **Runs against the 99 during development.** The changed code was run against
  the published queries at least eight times before the published run, and
  results were read each time. Seven published queries were used as a smoke
  test while implementing, and six words from published queries as timing
  probes.
- **Changes made after seeing results on the 99.** One ranking change (related
  results are ordered by the query words they share) was made after the first
  development run showed a typo query's answer at rank 7. The decision to look
  into correcting rarer words followed two typo failures on the published
  queries and one on the calibration queries; the rule itself was chosen on
  the calibration queries.
- **Add-on side.** It was run again on 18 December with the same release, files
  and settings. Every returned result was identical to the first run.
- **After the published second run.** The change described under
  [Limits](#limits) (results by meaning alone need a query word that occurs in
  the mail, and are capped at five) was made after the published run and after
  its failure on a real mailbox was seen. This project's side was run against
  the 99 queries once more with it: two paraphrase queries return 5 results
  where they returned 8 and 6, and no score in the tables changes at two
  decimals. The published tables and raw results are from before that change
  (commit `f8d14dd`).
