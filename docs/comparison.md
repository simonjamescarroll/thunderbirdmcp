# Thunderbird MCP servers compared

Reviewed **16 December 2026**. This page compares the public MCP servers that
give an AI assistant access to Mozilla Thunderbird mail, each at its latest
release on that date, with every source link pinned to a commit. It is written
by the maintainers of [simonjamescarroll/thunderbirdmcp](https://github.com/simonjamescarroll/thunderbirdmcp)
("this project" below), so read it as an interested party's review and check the
linked sources. Corrections are welcome; see [how to report an error](#how-this-comparison-was-made).

## Which one should I choose?

- **You want the most widely used and field-tested option:**
  [TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp).
  It has 514 GitHub stars, 31 contributor accounts, 19 releases and 111 closed
  issues. The next most-starred project has 80 stars; this project has 2.
- **You want sending to happen in Thunderbird's own compose window, after you
  review it:** TKasperczyk opens a compose window by default and refuses direct
  sends until you change a setting. vitalio-sh/thunderbird-cli and
  U-C4N/Thunderbird-MCP can also open a compose window. This project has no
  compose window: it saves a draft into Thunderbird's Drafts folder, where you
  open, edit and send it.
- **You want an agent to change contacts, calendar events, tasks or message
  filters inside Thunderbird:** TKasperczyk or U-C4N. Both do this through
  Thunderbird's own APIs. U-C4N has the largest catalogue (126 tools), but its
  `event_list` calendar tool fails on every call at v1.5.0 (see
  [verification](#verification-status)).
- **You use OAuth accounts (Gmail, Microsoft 365) and want no credential
  setup:** the add-on projects (TKasperczyk, vitalio-sh, U-C4N) act through
  Thunderbird's signed-in accounts. localai-org/thunderbird-mcp reuses
  Thunderbird's saved passwords and Gmail OAuth grants without an add-on.
  This project needs its own credentials for anything live: keyring passwords
  (on Linux, copyable once from Thunderbird's saved passwords), or OAuth tokens
  from an application you register.
- **You want a terminal CLI as well as MCP:** vitalio-sh/thunderbird-cli
  (44 CLI commands, 12 MCP tools) or this project (`tbmail`).
- **You cannot or will not install a Thunderbird add-on, or want to search with
  Thunderbird closed:** this project or localai-org/thunderbird-mcp. They are
  the only two reviewed here that read the profile directly.
- **You need to search inside the text of PDF or Office attachments, use
  semantic (meaning-based) search, or OCR scanned documents:** this project.
  No other project reviewed has any of the three. Note its limits: it is new
  (first GitHub release 2 November 2026), has 2 stars and no independent user reports,
  and most of its write paths are tested only against synthetic mail.

## Projects and snapshots

Adoption figures were read from the GitHub API on 16 December 2026. Issue
counts exclude pull requests. Contributors are GitHub accounts in the
contributor list; the figure in brackets includes commit authors without an
account.

| Project | Pinned commit | Latest release | Stars | Forks | Contributors | Open issues / PRs | Architecture |
| --- | --- | --- | ---: | ---: | ---: | --- | --- |
| [TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp) | [`7aa2573`](https://github.com/TKasperczyk/thunderbird-mcp/tree/7aa257345dfdfe8f62064630d428bb859b0ce40e) | v0.11.0, 3 Dec 2026 | 514 | 140 | 31 (38) | 6 / 10 | Thunderbird add-on with an embedded HTTP server, plus a Node stdio bridge |
| [vitalio-sh/thunderbird-cli](https://github.com/vitalio-sh/thunderbird-cli) | [`1810a00`](https://github.com/vitalio-sh/thunderbird-cli/tree/1810a005638bc8d1c2ac3d4260099b806725222b) | v1.3.0, 3 Dec 2026 | 80 | 18 | 5 (6) | 0 / 4 | Add-on, local bridge daemon, CLI and MCP server |
| [U-C4N/Thunderbird-MCP](https://github.com/U-C4N/Thunderbird-MCP) | [`1476d94`](https://github.com/U-C4N/Thunderbird-MCP/tree/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3) | v1.5.0, 12 Dec 2026 | 7 | 10 | 1 | 6 / 12 | Add-on plus a Python broker and MCP server |
| [localai-org/thunderbird-mcp](https://github.com/localai-org/thunderbird-mcp) (formerly mudler/thunderbird-mcp) | [`aecbc7e`](https://github.com/localai-org/thunderbird-mcp/tree/aecbc7e1234bcfeb290998aedcc57e42b15055d3) | v0.5.0, 14 Nov 2026 | 6 | 3 | 2 + 1 bot | 0 / 0 | Go binary that reads profile files directly, IMAP/SMTP for live actions; no add-on |
| [bb1/thunderbird-mcp](https://github.com/bb1/thunderbird-mcp) | [`9e93dd1`](https://github.com/bb1/thunderbird-mcp/tree/9e93dd160addb593165ae9857ae8a461af143eff) | none; last commit 8 Apr 2026 | 15 | 1 | 1 | 1 / 0 | Experimental add-on with an HTTP JSON-RPC server; **marked unmaintained** |
| [simonjamescarroll/thunderbirdmcp](https://github.com/simonjamescarroll/thunderbirdmcp) (this project) | [v0.7.2](https://github.com/simonjamescarroll/thunderbirdmcp/tree/v0.7.2) | v0.7.2, 18 Dec 2026 | 2 | 2 | 3 | 0 / 0 | Python MCP server and `tbmail` CLI with its own index of Thunderbird's downloaded mail; IMAP/SMTP, CalDAV, Gmail API and Graph for live actions; no add-on |

Notes on the snapshots:

- **TKasperczyk:** `7aa2573` is both the v0.11.0 tag and the tip of `main`. Its
  README badge still says 49 tools; the source registers 53 (see the matrix).
- **vitalio-sh:** the later `main` commit `ee7a0a1` (3 Dec 2026) only bumps two
  dependencies.
- **U-C4N:** the repository description says 112 tools and v1.4.0 said 124; the
  v1.5.0 source registers 126.
- **localai-org:** the old `mudler/thunderbird-mcp` URL redirects here. Its
  README still links badges and install URLs under `mudler`.
- **bb1:** the README opens with "This project is no longer maintained" and
  points to TKasperczyk ([README][bb-readme]). Its four tools include `sendMail`,
  which sends at once with no review ([background.js][bb-send]). It is not in the
  matrix.
- **This project:** v0.7.0 is the published release. It added read-only
  contacts and filters, task reads, CalDAV event edits and deletions,
  refresh-on-search with a freshness report, exact-first search and an
  optional add-on bridge ([changelog](../CHANGELOG.md)). Cells that name those
  features link to the file in this repository. The add-on bridge is
  **optional and experimental** (Linux, Thunderbird 140) and is not counted in
  any cell.

## Capability matrix

"Not established" means we could not settle the point from the pinned source
and documentation. A capability in the source is not proof that it works; see
[verification status](#verification-status).

| Capability | This project | TKasperczyk | vitalio-sh | U-C4N | localai-org |
| --- | --- | --- | --- | --- | --- |
| Needs a Thunderbird add-on | No. An optional add-on bridge is experimental. Changing contacts, filters, tasks and settings uses the optional U-C4N companion, which needs U-C4N's add-on ([native integration](native-integration.md)) | Yes; Experiment API, Thunderbird 128 to 200.* ([manifest][tk-manifest]) | Yes; Thunderbird 128+ ([manifest][vc-manifest]) | Yes; unsigned, Thunderbird 128+ ([manifest][uc-manifest]) | No ([README][la-noaddon]) |
| Works with Thunderbird closed | Yes for local search and reads; live actions need network and credentials ([README][ours-readme]) | No; the bridge needs the running add-on ([bridge][tk-closed]) | No ([setup][vc-closed]) | No; calls fail with NOT_CONNECTED ([daemon][uc-closed]) | Yes; reads of IMAP-account messages go to the IMAP server ([README][la-noaddon], [handlers][la-get]) |
| Separate credentials for live access | Yes: keyring passwords per account, or OAuth tokens from your own registered app; on Linux, saved passwords (not OAuth tokens) can be copied into the keyring once with `tbmail password-import`; never read at run time ([oauth][ours-oauth]) | No; uses Thunderbird's accounts ([README][tk-accounts]) | No; "all IMAP/SMTP stays in Thunderbird" ([README][vc-creds]) | No ([README][uc-creds]) | No for passwords: decrypts Thunderbird's saved logins; Gmail is the only OAuth provider; a master password blocks this ([README][la-creds], [limits][la-limits]) |
| Keyword search | SQLite FTS5 over its own index of downloaded mbox/Maildir mail; IMAP SEARCH in one folder per call ([search][ours-search], [live][ours-live]). After v0.7.2, not yet released: for IMAP folders kept as mbox, mail Thunderbird lists but has not downloaded is found by its headers only (not in the trash and junk folders, which Thunderbird's own search leaves out too), and mail deleted in Thunderbird is left out, both from Thunderbird's folder summaries ([summary](../thunderbird_mcp/summary.py)) | Scan of Thunderbird's message headers and preview, 20 s budget; optional body search via Gloda ([api.js][tk-search]) | `messages.query`; full text via Thunderbird's Gloda index ([background.js][vc-search]) | `messages.query` and Gloda, 200 per page ([mail.py][uc-search]) | SQL `LIKE` over Thunderbird's Gloda database (body, subject, people), newest first ([gloda.go][la-search]) |
| Semantic search | Yes; local multilingual embeddings, built by a separate command ([search][ours-search]) | No (none in source) | No (none in source) | No (none in source) | No (none in source) |
| Search inside attachment text (PDF/Office) | Yes: PDF, DOCX, XLSX, PPTX, text, HTML, XML, with size limits ([attachments][ours-attach]) | No; filename and content type only ([api.js][tk-attach]) | No; attachments listed or downloaded only ([background.js][vc-attach]) | No; "not PDF contents" ([attachments.py][uc-attach]) | No; PDF is "not converted to text" ([tools.md][la-attach]) |
| OCR | Opt-in, local Tesseract/Poppler ([ocr][ours-ocr]) | No | No | No | No |
| Search freshness model | Own index. Each search first indexes changed folders within 3 s and returns a `freshness` block; opt-in live INBOX top-up ([freshness](../thunderbird_mcp/freshness.py)) | Thunderbird's live store; scoped IMAP searches wait up to 5 s for folder sync ([README][tk-fresh]) | Thunderbird's live store and Gloda; cannot trigger a sync ([background.js][vc-sync]) | Thunderbird's live store; full text is Gloda-indexed mail only ([mail.py][uc-fresh]) | Thunderbird's Gloda database as Thunderbird last indexed it; a locked database is copied and reused for 60 s ([README][la-lock]) |
| Read without marking read | Yes; local reads don't touch mail, live reads use read-only SELECT and `BODY.PEEK` ([live][ours-live]) | Read path sets no flag; whether an online IMAP fetch sets `\Seen` is not established ([api.js][tk-read]) | Read path sets no flag; Thunderbird's own behaviour not established ([background.js][vc-read]) | Read path sets no flag ([messages.js][uc-read]) | Yes; IMAP fetch uses `Peek` ([imap.go][la-peek]) |
| Drafts and review before send | Local revisioned drafts with exact previews; `save_draft_to_thunderbird` puts one in Thunderbird's Drafts folder for you to send. No compose window ([README][ours-readme]) | Compose window by default; `saveDraft`, `updateDraft`; direct send refused unless you turn off "Block skipReview" ([README][tk-compose]) | Saves a draft by default; `open` mode opens a compose window ([tools.js][vc-compose]) | Saves a draft by default; compose window tool; the model may send with `mode="send"` and consent ([compose.py][uc-compose]) | `save_draft` by IMAP APPEND, only when sending is enabled; no compose window ([handlers][la-draft]) |
| Send safety and duplicate-send protection | Sending needs the `full` profile (default `draft-only`); atomic draft claims, recorded uncertain outcomes, optional idempotency key ([outgoing][ours-outgoing]) | Review window by default; no idempotency key found; reports unknown outcome after a lost connection ([README][tk-safety], [bridge][tk-unknown]) | Direct send off by default, enabled only in add-on options; no duplicate guard found ([settings.js][vc-send]) | `confirm=true` or elicitation, read-only guard, request keys with 7-day duplicate detection ([safety.py][uc-safety], [operations.py][uc-dedup]) | Sending off by default (`THUNDERBIRD_ALLOW_SEND`); when on, sends at once; no confirmation or idempotency found ([README][la-safety], [handlers][la-send]) |
| Flags, move, archive, delete | Yes in `full`: flags, keywords, Gmail labels, copy/move/archive/trash/restore/delete with previews and undo ([mailbox][ours-mailbox]) | Yes: read, flag, tags, move, copy, trash, delete; no archive action ([README][tk-mail]) | Yes: mark, archive, move, delete ([tools.js][vc-mark]) | Yes: mark, move, copy, archive, delete, batch with undo ([mail.py][uc-mail]) | IMAP accounts only: flags, tags, move, delete; no archive ([tools.md][la-tools]) |
| Folders | List; create, rename, delete in `organize` ([mailbox][ours-mailbox]) | Create, rename, delete, move, repair ([api.js][tk-folders]) | MCP: list only; CLI/HTTP: create, rename, delete ([background.js][vc-folders]) | Create, rename, move, copy, delete ([folders.py][uc-folders]) | List only ([tools.md][la-tools]) |
| Contacts | Read: opt-in `contacts` toolset ([contacts](../thunderbird_mcp/contacts.py)). Write: only via the U-C4N companion | Read and write; writes off by default ([README][tk-contacts]) | Read; CLI/HTTP only, not MCP ([background.js][vc-contacts]) | Read and write; toolset off by default ([contacts.py][uc-contacts]) | Read only ([README][la-limits]) |
| Calendar | Read, CalDAV event create, and edit and delete of non-recurring events; recurring edits refused ([calendars][ours-cal], [caldav](../thunderbird_mcp/caldav.py)) | Read, create, update, delete; review dialog by default ([README][tk-cal]) | No | Read and write; `event_list` crashes (issue #19) ([calendar.py][uc-cal]) | Read only ([README][la-limits]) |
| Tasks | Read ([calendars](../thunderbird_mcp/calendars.py)). Write: only via the U-C4N companion | List, create, update; no delete ([api.js][tk-tasks]) | No | List, create, update ([calendar.py][uc-tasks]) | No (none found in [calendar.go][la-cal]) |
| Message filters | Read ([filters](../thunderbird_mcp/filters.py)). Write: only via the U-C4N companion | List, create, update, delete, reorder, apply ([api.js][tk-filters]) | No | List, create, update, enable, reorder, delete, run; off by default ([filters.py][uc-filters]) | No (none in source) |
| Tool count and default surface | 73 tools. Agents see 21 by default (`core` toolset, `draft-only`) ([policy][ours-policy]) | 53 (54 with opt-in `saveMessage`), all enabled by default ([api.js][tk-tools], [README][tk-count]) | 12 MCP tools, all always listed; 44 CLI commands ([server.js][vc-tools]) | 126; 64 in the default toolsets by our count ([config.py][uc-toolsets], [README][uc-count]) | 3 tools with 17 actions; write actions appear only when allowed ([README][la-actions]) |
| Enforced permission profiles and account restrictions | `read-only`, `draft-only`, `full` enforced at dispatch and effect boundaries; account and file-root restrictions; tool allowlist ([policy][ours-policy]) | Per-account allowlist and per-tool disabling in add-on settings, which the MCP client cannot change; no single read-only mode ([README][tk-access]) | Per-account allowlist and send block in the add-on; no read-only mode ([settings.js][vc-access]) | `--read-only` leaves write tools unregistered; preference allow/deny lists; no per-account restriction ([server.py][uc-readonly]) | `THUNDERBIRD_READ_ONLY`, `THUNDERBIRD_ALLOW_SEND`, tool allowlist; no account restriction documented ([README][la-config]) |
| Transport | stdio; optional authenticated Streamable HTTP ([remote][ours-remote]) | stdio bridge to the add-on's localhost HTTP server with a per-session bearer token ([README][tk-transport]) | stdio to a localhost bridge (HTTP 7700, WebSocket 7701); bridge token optional and off by default ([bridge.js][vc-bridge]) | stdio, or Streamable HTTP on localhost with no auth; token-checked WebSocket to the add-on ([cli.py][uc-transport]) | stdio, or Streamable HTTP with a required bearer token ([README][la-config]) |
| Platforms | Linux (primary); macOS and Windows installation checks in CI; Python 3.10+ ([checks][ours-ci]) | Windows, macOS, Linux incl. Snap/Flatpak; Node 18+ ([README][tk-platforms]) | Node 20+, Thunderbird 128+; OS support not established ([README][vc-platforms]) | Windows, macOS, Linux; Python 3.11+ ([README][uc-platforms]) | Binaries for Linux, macOS, Windows (amd64/arm64); Docker ([goreleaser][la-platforms]) |
| Licence | MIT | MIT (bundled `httpd.sys.mjs` MPL-2.0) ([LICENSE][tk-license]) | MIT ([LICENSE][vc-license]) | MIT ([LICENSE][uc-license]) | MIT ([LICENSE][la-license]) |
| Test evidence the project reports | 917 unit and protocol tests on synthetic mail and mocked servers (run 21 Dec 2026, 7 skips; 852 at v0.7.2); CI on Linux, macOS, Windows install ([implementation record](implementation-status.md)) | 74 test files with Thunderbird services stubbed; CI installs real Thunderbird but only checks the add-on loads ([CONTRIBUTING][tk-tests], [compat workflow][tk-compat]) | "235 tests" (README) vs "80-test suite" (same README); mock bridge and extension ([README][vc-tests], [CONTRIBUTING][vc-tests2]) | 473 Python + 220 add-on tests against fakes; 100 live checks on Thunderbird 162 for Windows ([WORKFLOWS-1.5][uc-live]) | 31 Go test files; CI runs `go test -race`; real NSS credential fixture ([ci.yml][la-ci], [README][la-tests]) |

## Verification status

What each project says it has checked against real Thunderbird and real mail
servers, as opposed to unit tests. These are the projects' own reports; we did
not reproduce them.

**TKasperczyk.** The unit tests run production code with Thunderbird services
stubbed ([CONTRIBUTING][tk-tests]). CI downloads real Thunderbird (stable, beta,
ESR) and checks that the add-on is active, but calls no tool
([compat workflow][tk-compat]). The README reports it working on 140.16.0esr and
153.3.1esr ([README][tk-platforms2]). The strongest evidence is use: 514 stars,
140 forks, 111 closed issues and 31 contributors. Open issues include
`getMessage` withholding ordinary mail whose attachment name uses RFC 2231
encoding ([#298](https://github.com/TKasperczyk/thunderbird-mcp/issues/298)) and
a request to audit for data loss ([#305](https://github.com/TKasperczyk/thunderbird-mcp/issues/305)).
Its add-on updates itself; the README notes that the integrity of that channel
depends on the author's repository, CI token and domain ([README][tk-update]).

**vitalio-sh.** Tests use a mock bridge and a mocked extension; "no Thunderbird
needed" ([CONTRIBUTING][vc-tests2]). The README reports use with "22 accounts,
249,000+ messages" ([README][vc-scale]), which we could not verify. Its stated
test count is inconsistent (235 and 80 in the same README). Its SECURITY.md says
its prompt-injection defences are "a design proposal", not shipped code
([SECURITY][vc-security]). The bridge token is off by default, so any local
process can call every bridge route, including deletes ([bridge.js][vc-bridge]).

**U-C4N.** CI runs a three-OS, three-Python matrix against fakes, with no real
Thunderbird ([ci.yml][uc-ci]). The v1.5.0 notes report 100 live checks on
Thunderbird 162.0 for Windows, with fresh profiles, synthetic messages and
loopback servers: drafts 33/33, workflows 41/41, search 26/26. Calendar is in no
live suite ([WORKFLOWS-1.5][uc-live]). At the pinned commit `event_list` calls
`clamp()` without its required `field` argument, so it raises on every call
([calendar.py][uc-clamp], [#19](https://github.com/U-C4N/Thunderbird-MCP/issues/19), fix
PR #20 unmerged). Other open correctness issues: date-filtered search failing or
hanging ([#22](https://github.com/U-C4N/Thunderbird-MCP/issues/22)), draft
updates reporting false conflicts ([#23](https://github.com/U-C4N/Thunderbird-MCP/issues/23)),
the model-visible `confirm=true` consent gate
([#26](https://github.com/U-C4N/Thunderbird-MCP/issues/26)) and an add-on install
failure on Ubuntu ([#27](https://github.com/U-C4N/Thunderbird-MCP/issues/27)).
It has one contributor.

**localai-org.** Go tests use seeded SQLite fixtures and a credential store
generated by the real NSS library ([README][la-tests]). No test against a running
Thunderbird or a real mail server is reported.

**This project.** Taken from the [implementation record](implementation-status.md)
and the [changelog](../CHANGELOG.md):

- **Tested only with synthetic mail and mocked or loopback servers:** sending
  and duplicate-send protection, flags, moves, folder changes, IDLE events,
  scheduled sending, Gmail API and Graph adapters, browser OAuth enrollment,
  authenticated HTTP, contacts and filter reads, task reads, CalDAV event edits
  and deletions, and refresh-on-search. No edit or deletion has touched a real
  calendar server.
- **Checked by the maintainer against real systems:** on Linux, actual Codex,
  Claude Code and OpenCode tool calls against synthetic mail, and read-only
  live IMAP access with read flags unchanged (2 November 2026). One event with
  one attendee was written to a real SOGo server (17 November 2026); whether the
  attendee was notified is unconfirmed. OCR was checked with real Tesseract and
  Poppler on synthetic images and PDFs.
- **Checked against a running Thunderbird, with generated mail only:** the
  reading of Thunderbird's folder summaries (deleted mail, read/starred state,
  mail not downloaded; after v0.7.2, not yet released) was run on 21 December
  2026 against Thunderbird 140.7.1 ESR on Linux with a scratch profile and a
  throwaway local IMAP server. The [implementation record](implementation-status.md)
  has what was observed.
- **Not verified:** real-provider OAuth consent and delivery; flags, folders and
  IDLE on real servers; native Windows desktop use (CI checks installation only);
  Apple Silicon (macOS CI runs on Intel); the optional U-C4N companion's desktop
  operations; the reading of folder summaries on more than one real mailbox
  (one was checked read-only), on Thunderbird 115 or 128 (checked in source
  only), and on macOS or Windows.
- **Independent reports:** no installation or bug reports from users. Two outside
  contributors have supplied code: a fix for accounts stored outside the profile
  ([#5](https://github.com/simonjamescarroll/thunderbirdmcp/pull/5)) and the
  folder-scoped reindex they requested in
  [#6](https://github.com/simonjamescarroll/thunderbirdmcp/issues/6).

## Frequently asked questions

**Is there a Thunderbird MCP server that works without an add-on?**
Yes, two of those reviewed: this project and
[localai-org/thunderbird-mcp](https://github.com/localai-org/thunderbird-mcp).
Both read Thunderbird's profile files directly. localai-org reuses Thunderbird's
saved passwords (and Gmail OAuth grants) for IMAP/SMTP; this project needs its own
credentials for live access, though on Linux it can copy Thunderbird's saved
passwords into the keyring once. TKasperczyk, vitalio-sh, U-C4N and bb1 all need
an add-on.

**Which Thunderbird MCP works with Thunderbird closed?**
This project and localai-org/thunderbird-mcp. The add-on projects need
Thunderbird running.

**Which Thunderbird MCP can search inside PDF attachments?**
Of the projects reviewed, only this project. It extracts and indexes text from
PDF, DOCX, XLSX and PPTX attachments. The others match attachment file names
and types, not their contents.

**Which Thunderbird MCP has semantic search?**
Only this project, using local embeddings. The others use keyword matching,
mostly through Thunderbird's Gloda index.

**Which is the most popular Thunderbird MCP?**
[TKasperczyk/thunderbird-mcp](https://github.com/TKasperczyk/thunderbird-mcp),
with 514 stars on 16 December 2026, against 80 for vitalio-sh/thunderbird-cli,
15 for bb1, 7 for U-C4N, 6 for localai-org and 2 for this project.

**Which Thunderbird MCP can manage message filters?**
TKasperczyk and U-C4N can create, edit and delete filters. This project only
reads them; it changes them only through the optional U-C4N
companion.

**Which Thunderbird MCP can add contacts or calendar events?**
TKasperczyk and U-C4N write contacts, events and tasks through Thunderbird.
This project creates CalDAV events directly on the server (and
edits and deletes non-recurring ones) but does not write contacts or tasks
itself. vitalio-sh and localai-org do not write either.

**Can the AI send email without my review?**
Not by default in any of the maintained projects. TKasperczyk opens a compose
window and refuses direct sends until you change a setting. vitalio-sh refuses
sends unless enabled in the add-on options. U-C4N saves a draft by default but
lets the model send with `mode="send"` and a consent step. localai-org's send
actions are hidden unless `THUNDERBIRD_ALLOW_SEND=true`, after which they send
immediately. This project's default `draft-only` profile cannot send; with
`full`, it sends a saved draft exactly as previewed. bb1's `sendMail` sends
immediately.

**Does reading mail mark it as read?**
None of the five maintained projects changes the read flag in its read path. This project and
localai-org explicitly use IMAP `PEEK`. For the add-on projects, whether
Thunderbird marks an online IMAP fetch as read is not established.

**Does it work with Gmail or Microsoft 365?**
The add-on projects use whatever accounts Thunderbird has signed in.
localai-org supports Gmail OAuth only, through Thunderbird's saved grant. This
project needs an OAuth application you register, or imported tokens.

## How this comparison was made

- **Method.** On 16 December 2026 we read each project's README, documentation,
  manifest, MCP tool registration, relevant source, CI workflows and latest
  release notes through the GitHub API at the pinned commits above. Tool counts
  are our counts of registrations in the source, not the README figures.
  Stars, forks, contributors, releases and issue counts were read from the API
  the same day.
- **This project** is described at its v0.7.0 release of 18 December 2026. Its
  test count comes from running its suite that day. The other projects were
  read on 16 December 2026 and not re-read for this update.
- **Not done here.** For this page we ran no competitor code and installed no
  competitor add-on, and nothing on it ranks search quality, speed or
  reliability. A separate [search benchmark](benchmark.md) did run the
  TKasperczyk add-on against this project on synthetic mail; its results,
  including the categories where the add-on was ahead, are reported there.
- **Bias.** We maintain one of the projects compared. Where a competitor is the
  better choice for a need, the summary says so.
- **Report an error.** Open an issue at
  [simonjamescarroll/thunderbirdmcp](https://github.com/simonjamescarroll/thunderbirdmcp/issues/new?template=bug-report.yml)
  with the cell, the correct statement and a source link. Maintainers of the
  compared projects are especially welcome to do so.

## Other mail MCP servers

These are general mail servers, not Thunderbird servers: they connect to IMAP,
Gmail or Microsoft Graph and do not read a Thunderbird profile. They were
reviewed on 2 November 2026 and have not been rechecked since.

- [marlinjai/email-mcp](https://github.com/marlinjai/email-mcp): Gmail API,
  Microsoft Graph and IMAP, browser enrollment, server drafts.
- [codefuturist/email-mcp](https://github.com/codefuturist/email-mcp): IMAP/SMTP
  with a SQLite cache, scheduling, watcher notifications and HTTP transport.
- [honest-magic/mail-mcp](https://github.com/honest-magic/mail-mcp): IMAP/SMTP
  with tool restrictions and server drafts.
- [GongRzhe/Gmail-MCP-Server](https://github.com/GongRzhe/Gmail-MCP-Server):
  Gmail API; archived on 3 March 2026.

## Appendix: v0.3.1 issue evidence (2 November 2026)

This is the historical review that defined [roadmap](../ROADMAP.md) items
R01–R20. It compared this project's v0.3.1 (23 tools) with U-C4N and the four
general mail MCPs above. Its findings describe those snapshots, not the current
projects; the U-C4N rows are superseded by the sections above.

| Tracker | Snapshot | Non-PR issues at review |
| --- | --- | --- |
| U-C4N | [`cddefb8`](https://github.com/U-C4N/Thunderbird-MCP/tree/cddefb8010fa39ac85bf4787c3449dca45de2770) | 3: 2 open, 1 closed |
| GongRzhe | [`a890d19`](https://github.com/GongRzhe/Gmail-MCP-Server/tree/a890d19189bbc1325b8728fab830fc278cfd8804) | 48: 38 open, 10 closed |
| marlinjai | [`3261b81`](https://github.com/marlinjai/email-mcp/tree/3261b81221b395801cff30fa7a18484f80fd7b1b) | 6: 3 open, 3 closed |
| codefuturist | [`7d31cd5`](https://github.com/codefuturist/email-mcp/tree/7d31cd5eac8788bd69237c18e3ee1e1fe2816ab7) | 33: 30 open, 3 closed |
| honest-magic | [`3621ef9`](https://github.com/honest-magic/mail-mcp/tree/3621ef92e96a1387dbff797c28d630259991b5a4) | 0 |

| Evidence | State then | Finding and roadmap item |
| --- | --- | --- |
| [Gong #80](https://github.com/GongRzhe/Gmail-MCP-Server/issues/80): enabled-tools option | Open | Smaller tool surfaces; led to enforced profiles (R01). |
| [codefuturist #79](https://github.com/codefuturist/email-mcp/issues/79): read-only still starts scheduled sending | Open | Background work must obey the same policy as tools (R01, R13). |
| [codefuturist #62](https://github.com/codefuturist/email-mcp/issues/62): ambiguous retries | Open | Duplicate-send protection; already present in v0.3.1. |
| [marlin #1](https://github.com/marlinjai/email-mcp/issues/1), [#10](https://github.com/marlinjai/email-mcp/issues/10): Google app verification, BYO credentials | Open; closed/completed | Guided BYO OAuth enrollment (R06). |
| [marlin #3](https://github.com/marlinjai/email-mcp/issues/3), [codefuturist #96](https://github.com/codefuturist/email-mcp/issues/96): Drafts folder, Unicode subjects | Closed; open | Draft handoff tests (R02). |
| [Gong #24](https://github.com/GongRzhe/Gmail-MCP-Server/issues/24), [#66](https://github.com/GongRzhe/Gmail-MCP-Server/issues/66): HTML composition, send-as | Closed; open | Rich composition and identities (R07). |
| [codefuturist #17](https://github.com/codefuturist/email-mcp/issues/17): notification identity | Open | Durable new-mail events (R12). |
| [codefuturist #69](https://github.com/codefuturist/email-mcp/issues/69): SPF/DKIM/DMARC signals | Open | Authentication evidence (R14). |
| [marlin #43](https://github.com/marlinjai/email-mcp/issues/43): remote HTTP | Open | Authenticated HTTP transport (R17). |
| [U-C4N #8](https://github.com/U-C4N/Thunderbird-MCP/issues/8), [#19](https://github.com/U-C4N/Thunderbird-MCP/issues/19): Windows console, calendar validation | Open | Windows testing (R09) and calendar tool-path tests (R20). Both still open on 16 December 2026. |

Gmail IMAP/SMTP OAuth requires the full `https://mail.google.com/` scope;
narrower Gmail API scopes need an API transport, which is why R16 added native
adapters ([Google XOAUTH2 scopes](https://developers.google.com/workspace/gmail/imap/xoauth2-protocol#oauth_20_scopes)).

<!-- This project: v0.7.0 (tag) -->
[ours-readme]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/README.md
[ours-oauth]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/oauth.py
[ours-search]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/search.py
[ours-live]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/live.py#L150-L183
[ours-attach]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/attachments.py
[ours-ocr]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/ocr.py
[ours-outgoing]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/outgoing.py
[ours-mailbox]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/mailbox.py
[ours-cal]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/calendars.py
[ours-policy]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/policy.py
[ours-remote]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/thunderbird_mcp/remote.py
[ours-ci]: https://github.com/simonjamescarroll/thunderbirdmcp/blob/16af9750487967fa962f2dee4eed4a83473ba60f/.github/workflows/checks.yml

<!-- TKasperczyk/thunderbird-mcp v0.11.0 at 7aa257345dfdfe8f62064630d428bb859b0ce40e -->
[tk-manifest]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/manifest.json#L7-L12
[tk-closed]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/mcp-bridge.cjs#L2015-L2030
[tk-accounts]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L73
[tk-search]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L7385-L7393
[tk-attach]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L2946-L2955
[tk-fresh]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L117-L119
[tk-read]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L15706-L15711
[tk-compose]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L145-L152
[tk-safety]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L319-L341
[tk-unknown]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/mcp-bridge.cjs#L1850-L1858
[tk-mail]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L61-L71
[tk-folders]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L3476-L3643
[tk-contacts]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L255
[tk-cal]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L263-L266
[tk-tasks]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L3176-L3237
[tk-filters]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L3644-L3795
[tk-tools]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/extension/mcp_server/api.js#L2784-L3816
[tk-count]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L21
[tk-access]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L307-L309
[tk-transport]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L29-L35
[tk-platforms]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L389-L399
[tk-platforms2]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L500-L502
[tk-license]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/LICENSE
[tk-tests]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/CONTRIBUTING.md#L24
[tk-compat]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/.github/workflows/tb-compat-test.yml#L15-L26
[tk-update]: https://github.com/TKasperczyk/thunderbird-mcp/blob/7aa257345dfdfe8f62064630d428bb859b0ce40e/README.md#L477

<!-- vitalio-sh/thunderbird-cli v1.3.0 at 1810a005638bc8d1c2ac3d4260099b806725222b -->
[vc-manifest]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/manifest.json#L7-L12
[vc-closed]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/docs/SETUP.md#L181-L186
[vc-creds]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/README.md#L17-L23
[vc-search]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L277-L336
[vc-attach]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L488-L503
[vc-sync]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L821-L824
[vc-read]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L446-L468
[vc-compose]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/mcp/src/tools.js#L368-L373
[vc-send]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/settings.js#L39-L57
[vc-mark]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/mcp/src/tools.js#L488-L603
[vc-folders]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L252-L271
[vc-contacts]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/background.js#L771-L819
[vc-tools]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/mcp/src/server.js#L57-L65
[vc-access]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/extension/src/settings.js#L1-L37
[vc-bridge]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/bridge/bridge.js#L6-L20
[vc-platforms]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/README.md#L7-L8
[vc-license]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/LICENSE
[vc-tests]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/README.md#L30
[vc-tests2]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/CONTRIBUTING.md#L50-L54
[vc-scale]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/README.md#L19
[vc-security]: https://github.com/vitalio-sh/thunderbird-cli/blob/1810a005638bc8d1c2ac3d4260099b806725222b/SECURITY.md#L104-L112

<!-- U-C4N/Thunderbird-MCP v1.5.0 at 1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3 -->
[uc-manifest]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/addon/manifest.json#L7-L11
[uc-closed]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/daemon.py#L905-L911
[uc-creds]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/README.md#L10-L13
[uc-search]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/mail.py#L43-L136
[uc-attach]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/attachments.py#L19-L24
[uc-fresh]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/mail.py#L145-L156
[uc-read]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/addon/background/handlers/messages.js#L288-L324
[uc-compose]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/compose.py#L49-L58
[uc-safety]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/safety.py#L71-L127
[uc-dedup]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/operations.py#L627-L649
[uc-mail]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/mail.py#L303-L407
[uc-folders]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/folders.py#L166-L260
[uc-contacts]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/contacts.py#L58-L231
[uc-cal]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/calendar.py#L118-L426
[uc-clamp]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/calendar.py#L221
[uc-tasks]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/calendar.py#L464-L576
[uc-filters]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/tools/filters.py#L160-L366
[uc-toolsets]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/config.py#L19-L34
[uc-count]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/README.md#L142
[uc-readonly]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/server.py#L98-L100
[uc-transport]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/src/tbmcp/cli.py#L84-L97
[uc-platforms]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/README.md#L392
[uc-license]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/LICENSE
[uc-ci]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/.github/workflows/ci.yml#L17-L85
[uc-live]: https://github.com/U-C4N/Thunderbird-MCP/blob/1476d94054b55bcc9e829fa3fe8cc7e1a90a77a3/docs/WORKFLOWS-1.5.md#L105-L116

<!-- localai-org/thunderbird-mcp v0.5.0 at aecbc7e1234bcfeb290998aedcc57e42b15055d3 -->
[la-noaddon]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L16
[la-creds]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L150-L153
[la-limits]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L158-L163
[la-lock]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L29
[la-actions]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L31-L44
[la-safety]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L50-L55
[la-config]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L59-L70
[la-tests]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/README.md#L165-L173
[la-search]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/gloda.go#L46-L100
[la-peek]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/imap.go#L157
[la-get]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/handlers.go#L200-L225
[la-send]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/handlers.go#L467-L479
[la-draft]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/handlers.go#L568-L577
[la-tools]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/docs/tools.md#L8-L32
[la-attach]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/docs/tools.md#L46-L49
[la-cal]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/calendar.go
[la-platforms]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/.goreleaser.yaml#L17-L18
[la-license]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/LICENSE
[la-ci]: https://github.com/localai-org/thunderbird-mcp/blob/aecbc7e1234bcfeb290998aedcc57e42b15055d3/.github/workflows/ci.yml

<!-- bb1/thunderbird-mcp at 9e93dd160addb593165ae9857ae8a461af143eff -->
[bb-readme]: https://github.com/bb1/thunderbird-mcp/blob/9e93dd160addb593165ae9857ae8a461af143eff/README.md#L2-L3
[bb-send]: https://github.com/bb1/thunderbird-mcp/blob/9e93dd160addb593165ae9857ae8a461af143eff/extension/background.js#L60-L66
