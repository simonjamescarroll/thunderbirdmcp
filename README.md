# Thunderbird MCP: search and draft your Thunderbird mail from an AI agent

**Finds text inside PDF and Office attachments and searches by meaning. No add-on required; searches and reads your mail with Thunderbird closed.**

<!-- mcp-name: io.github.simonjamescarroll/thunderbirdmcp -->

[![Mail MCP checks](https://github.com/simonjamescarroll/thunderbirdmcp/actions/workflows/checks.yml/badge.svg)](https://github.com/simonjamescarroll/thunderbirdmcp/actions/workflows/checks.yml)
[![simonjamescarroll/thunderbirdmcp MCP server](https://glama.ai/mcp/servers/simonjamescarroll/thunderbirdmcp/badges/score.svg)](https://glama.ai/mcp/servers/simonjamescarroll/thunderbirdmcp)
[Quick start](#start-using-it) · [Demo](docs/demo.md) · [Installation guide](docs/installation.md) ·
[Workflows](docs/workflows.md) · [FAQ](docs/faq.md) · [Comparison](docs/comparison.md) ·
[Releases](https://github.com/simonjamescarroll/thunderbirdmcp/releases) ·
[Report your installation](https://github.com/simonjamescarroll/thunderbirdmcp/issues/new?template=installation-feedback.yml)

An open-source (MIT) MCP server and `tbmail` CLI for Claude Desktop, Claude Code,
Codex, OpenCode and Gemini.

- **Nothing to install inside Thunderbird.** It reads the mail Thunderbird has
  already downloaded, so there is no add-on for a Thunderbird update to disable. It
  does depend on Thunderbird's file formats (mail stores, preferences, calendar and
  address book databases), which an update could change.
  Mail that arrived since Thunderbird last synced is not in the local search: each
  search refreshes changed folders first and reports how current it is, and live
  IMAP search covers the rest when credentials are set up. Mail Thunderbird lists
  but has not downloaded is found by sender, recipients, subject and date and
  marked as having no body; mail deleted in Thunderbird leaves the search without
  compacting the folder ([how](#when-a-folders-count-does-not-match-thunderbird)).
- **Finds what Thunderbird search misses.** Keyword and local semantic search over
  messages and the text of PDF/Office attachments. The index stays on your machine.
- **Safe by default.** Agents get a draft-only profile: drafts are saved to
  Thunderbird's Drafts folder for you to review and send. Sending is opt-in.
- **Lean.** The default agent sees 21 tools (about 4k tokens of context). Export,
  automation and provider toolsets are available when you want them.

## Start using it

```bash
uv tool install --python 3.12 thunderbird-mcp
thunderbird-mcp-setup --apply
```

Setup registers the MCP with every supported client it finds and builds the search
index from your Thunderbird profile. Claude Desktop is found once it has been opened
at least once; otherwise add `--clients claude-desktop`. Restart Claude Desktop (or
reload MCP in your agent) and ask something like *"find the latest invoice from ACME
and draft a reply"*.

Searching and reading downloaded mail needs no passwords. Live IMAP search, saving
drafts into Thunderbird and sending use account credentials stored in your system
keyring; the [installation guide](docs/installation.md#connect-credentials-and-check-the-account) sets them up.
To let an agent send or reorganize mail, set `TB_MCP_PROFILE=full`; to expose more
tools, set `TB_MCP_TOOLSETS` (see [profiles and toolsets](#profiles-and-toolsets)).

| Workflow | Available now |
| --- | --- |
| Read and find | Keyword and local semantic search; extracted PDF/Office attachment text; live IMAP and native provider search; snapshot pagination and explicit coverage limits. |
| Compose and send | New messages, reply/reply-all and forwards; To/Cc/Bcc; HTML/plain alternatives and inline attachments; configured sender identities; revisioned drafts and duplicate-send protection. |
| Organize | Read/unread, flags and keywords; Gmail labels; preview live-reference copy/move/archive/trash/restore; folder management and recorded undo. |
| Reference and export | Reusable message references; original-message and attachment export; reviewed batch plans, checksums and recovery. |
| Automate and inspect | Explicitly approved scheduled drafts, durable new-mail events, operation history/cancellation, authentication evidence and follow-up candidates. |
| Accounts and access | Multiple accounts, BYO OAuth enrollment, enforced tool profiles/allowlists and optional authenticated Streamable HTTP. |
| Calendars and invitations | Read-only calendar listing, recurrence-expanded events, event details and tasks from Thunderbird's local stores; parse mailed invitations and draft accept/decline/tentative replies to the organizer; create single events with attendees, edit non-recurring events and delete events or whole series on Thunderbird's CalDAV calendars after a preview. |
| Contacts and filters | Read-only address book search and contact details (all emails in preference order, phones, organization, mailing lists) and each account's message filters, straight from the profile files. |
| Optional add-on bridge (experimental, Linux) | With our small add-on installed and Thunderbird running: search, read and open compose windows for review through Thunderbird's own signed-in accounts, with no stored credentials. It searches what Thunderbird holds locally, not the server, and it cannot send. Not for Snap or Flatpak builds of Thunderbird, which are confined. See [the bridge guide](docs/bridge.md). |
| Thunderbird desktop | Task changes, contact and filter changes, and settings only through a separate third-party [native companion](docs/native-integration.md), pinned one release behind upstream and not exercised by this project against a real Thunderbird. |

Local indexing and document extraction run on your machine; content returned to a
hosted AI client goes to that client's model provider. The demo shows one workflow:
finding a PDF invoice, reusing its reference, and preparing an unsent reply.

![Synthetic demo: search an invoice attachment, reuse a mail reference, and prepare an unsent reply](https://raw.githubusercontent.com/simonjamescarroll/thunderbirdmcp/main/docs/demo.svg)

### Try it without your mailbox

You need Python 3.10+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
The demo uses temporary synthetic mail and needs no credentials or AI model:

```bash
git clone https://github.com/simonjamescarroll/thunderbirdmcp.git ~/projects/thunderbirdmcp
cd ~/projects/thunderbirdmcp
uv sync --locked
uv run python scripts/demo.py
```

The [installation guide](docs/installation.md) covers credentials, custom profiles,
installing from PyPI or a release wheel without a checkout, and troubleshooting. Linux is the
primary tested desktop; Linux and macOS run the synthetic suite and package
installation checks in CI, with a separate native Windows installation job.
Real provider/desktop checks and synthetic verification are reported separately.

Setup installs `tbmail`, `thunderbird-mail`, `thunderbird-mcp`,
`thunderbird-mcp-setup`, `thunderbird-mcp-service` and `thunderbird-mcp-http`
in `~/.local/bin` on Linux/macOS. Windows uses native
launchers under `%LOCALAPPDATA%\thunderbird-mcp\bin` and direct Python commands
for MCP clients. Setup registers the MCP in the global
configuration of installed Claude Desktop, Claude Code, Codex, OpenCode,
Antigravity, and Gemini CLI clients, then builds the search index once
(`--no-index` skips that step).
Use `--clients claude codex` to select clients, or `--clients none` to install
only commands. Run setup without `--apply` to inspect changes. Existing settings
are preserved and changed files receive private timestamped backups. Repeating
setup is safe. MCP launchers use absolute paths and preserve your current directory.

Existing Terminalman sessions can load the tools using the
[client reload steps below](#reload-an-existing-session). The Terminalman server
does not need a restart. `tbmail` is immediately available through the shell,
including from an already running agent.

Setup uses these default client configuration files:

| Client (`--clients` name) | Global configuration |
| --- | --- |
| Claude Desktop (`claude-desktop`) | `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), `%APPDATA%\Claude\claude_desktop_config.json` (Windows), `~/.config/Claude/claude_desktop_config.json` (Linux) |
| Claude Code (`claude`) | `~/.claude.json` |
| Codex (`codex`) | `~/.codex/config.toml` |
| OpenCode, including GLM (`opencode`) | `~/.config/opencode/opencode.jsonc` if present, otherwise `opencode.json` in the same directory |
| Antigravity (`agy`) | `~/.gemini/config/mcp_config.json` |
| Gemini CLI (`gemini`) | `~/.gemini/settings.json` |

Setup respects `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, and `XDG_CONFIG_HOME` for their
respective clients. OpenCode uses the same MCP registration for all models;
no separate GLM server configuration is needed.

You can then ask:

- “Search my mail for the cloud-provider invoice from May.”
- “Check live IMAP for new unread mail in INBOX.”
- “Find the agreement mentioned inside an attachment and read that attachment.”
- “Read that conversation and give me a reference I can use in another session.”
- “Prepare a reply to this mail saying the migration is complete.”
- “Send draft `<draft-id>`.”
- “Preview archiving these live results, then mark the selected messages read.”
- “Undo that move batch.”
- “Prepare a forward with just the invoice attachment.”
- “Plan an export of those messages and PDFs into this project.”
- “Show unanswered outgoing conversations and explain the evidence.”

## Check Codex, Claude, and OpenCode

Check the real mailbox and each client's registration:

```bash
tbmail status --network
codex mcp get thunderbird
claude mcp get thunderbird
opencode mcp list
```

After connecting or reloading, ask: “Use the thunderbird MCP to search my mail for
invoices, read the most relevant result, and give me its stable reference.”
Codex and Claude also show active MCP connections with `/mcp`. OpenCode's MCP
status is available through **Toggle MCPs** in the command palette.

### Reload an existing session

After updating the checkout and running `uv sync --locked` and
`uv run thunderbird-mcp-setup --apply`, refresh each running client's connection:

| Client | Reload without losing the conversation |
| --- | --- |
| Claude Code | Run `/mcp`, select `thunderbird`, and choose **Reconnect**. Open `/mcp` again to check that it is connected and shows the tools allowed by your profile. |
| OpenCode | Press **Ctrl+P**, choose **Toggle MCPs**, select `thunderbird`, then press **Space** to disable it and **Space** again to enable it. Check that it shows **connected**. |
| Codex | An existing app-server connection can reload its loaded threads using the protocol below. For a CLI session without that connection, wait until idle, use `/exit`, then run `codex resume --last` from the same project and check `/mcp`. |

Claude and OpenCode reconnects and Codex app-server reloads were verified in
running Terminalman sessions on 2026-11-02; the conversations were preserved.

<details>
<summary>Codex app-server integration: reload active threads</summary>

Verified with Codex CLI 0.166.0. A host connected to the existing app-server can
send these requests after the `initialize` / `initialized` handshake. The
verified connection enabled `capabilities.experimentalApi` during initialization.
Use the server that owns the active thread; a separate server has separate
connections.

```jsonl
{"id":1,"method":"config/mcpServer/reload","params":null}
{"id":2,"method":"mcpServerStatus/list","params":{"threadId":"<active-thread-id>","serverName":"thunderbird","detail":"toolsAndAuthOnly"}}
```

Reload reads configuration from disk and queues a refresh for loaded threads.
Check the status response again after the refresh completes; the `thunderbird`
tool inventory should match `tbmail tools` under the same policy. The
[Codex app-server protocol](https://learn.chatgpt.com/docs/app-server) documents
the connection transport, handshake, reload request, and status query.
The [Codex CLI reference](https://learn.chatgpt.com/docs/developer-commands?surface=cli)
documents `/mcp` and conversation resumption.

</details>

### Test actual client tool calls

An opt-in test checks actual model tool calls in all three clients:

```bash
uv run python scripts/test_clients.py
```

It creates a temporary synthetic mailbox and exposes only `search_email`,
`get_email`, and `get_email_reference`. A client passes only after successful
tool calls return a hidden verification code and the correct reference. The
test uses your configured model accounts and may consume model credits. It
does not read your real mail or send anything. To select one client/model:

```bash
uv run python scripts/test_clients.py --clients opencode --opencode-model provider/model
```

Use `--report-dir /tmp/mail-client-check` to retain private troubleshooting logs.
Client flags can change between releases; this script is an opt-in integration
check, separate from the offline unit tests.

## Terminal commands

```bash
tbmail status --network                 # Verify TLS/login; sends no mail
tbmail accounts                         # Account IDs and identities; no credentials
tbmail search 'from:alex storage' --limit 5
tbmail search 'folder:INBOX after:2026-11-01' --keyword
tbmail search --folder mail.example.org/INBOX --limit 100  # List a folder, one row per message
tbmail search 'storage invoice' --all-messages      # Every matching message, not one per conversation
tbmail search --live --unread --limit 5  # Fresh IMAP mail, default INBOX
tbmail search --unread --starred --keyword  # State as Thunderbird last saved it; the answer names what it left out
tbmail search 'folder:Archive receipt' --live --account account2
tbmail search 'has:attachment agreement' --keyword
tbmail search '"signed agreement" subject:renewal'  # Exact phrase; word in the subject
tbmail search 'storage invoice' --match any         # Also list related mail
tbmail search --attachment report.pdf --account account2
tbmail read 12345
tbmail thread 12345 --bodies
tbmail reference 12345                  # Markdown citation with a durable URI
tbmail attachments 12345
tbmail attachment-text 12345 1          # Read document text without exporting
tbmail export 12345 ./message.eml
tbmail export-attachment 12345 1 ./attachment.pdf
tbmail reindex                         # Refresh downloaded mail
tbmail reindex --folder mail.example.org/INBOX  # Refresh one folder only
tbmail --json search 'invoice'          # Structured output for scripts/agents
tbmail folders --account account2       # Folders in the local index
tbmail folders --live --account account2
```

Pass a returned `thunderbird://message/...` reference in place of a numeric ID
to read, thread, reference, reply, attachment, and export commands. Stable
references use Message-ID, with a content hash fallback, and survive reindexing
and folder changes. Integer IDs also stay stable during ordinary refreshes, but
use the URI for references saved in another project or conversation. Paste it
into another Terminalman conversation and ask the agent to read it with the
thunderbird MCP. The search web app has a **Copy mail reference** button.

Live searches return `thunderbird://imap/...` references. The same read, thread,
reference, reply, attachment, and export commands accept them without a local
index. These references bind the account endpoint, folder, UIDVALIDITY and UID.
They expire when the message moves or the folder/account is replaced; a new
live search is then required. Use a local message reference for citations that
must survive folder moves.

For rare messages without Message-ID, the fallback hashes the indexed headers
and text. Messages with identical indexed text but different attachments can
share that fallback reference. A numeric ID selects the indexed row, but source
recovery after mailbox compaction can still be ambiguous. Use Thunderbird to
inspect the original copies in that case.

```bash
tbmail draft --to colleague@example.org --subject 'Migration update' \
  --body-file ./reply.txt --attach ./report.pdf
tbmail draft --account account2 --to colleague@example.org --subject 'Update' --body 'Ready.'
tbmail reply 'thunderbird://message/...' --body 'Thanks, I will check.'
tbmail drafts
tbmail drafts <draft-id>
tbmail send <draft-id>                  # Show the saved preview
tbmail send <draft-id> --confirm        # Submit exactly that saved draft
tbmail save-draft <draft-id>            # Or hand it to Thunderbird's Drafts folder, unsent
```

Drafts support To/Cc/Bcc and captured local attachments. Reply drafts preserve
In-Reply-To and References, honor Reply-To, and exclude your address from reply-all.
Drafts start in this application's local store. Use `tbmail save-draft <draft-id>`
or the MCP tool `save_draft_to_thunderbird` to save one in Thunderbird's configured
IMAP Drafts folder, without sending it. Refresh that folder to see the draft.
After saving, the local snapshot remains locked against sending. Use
`reconcile_draft` to explicitly import the current server draft, review its new
revision, and edit/publish changes with conflict checks; sending that handed-off
draft continues in Thunderbird. Repeated saves do not create another copy. If a save is interrupted or its
outcome is uncertain, inspect Thunderbird before creating another draft.
The destination must be an existing IMAP folder in the same account; Local Folders
and cross-account Drafts destinations are not supported.
`--body-file -` reads standard input. Use `tbmail --help` for all commands.
Replies infer the original account when it can be identified; use `--account`
to select it explicitly. Each saved draft retains its original account and
sender even if you later change Thunderbird's default account.

## Sending and retry behavior

Each draft stores its exact MIME message, envelope, and account settings in a
private outbox database. Delivery atomically claims that draft. Concurrent or
repeated sends cannot submit it again. SMTP acceptance is recorded before the
Sent copy is saved, so failure to save the copy never causes another delivery.

Results distinguish `prepared`, `sending`, `sent`, `partially_sent`, `failed`,
and `uncertain`. An interrupted or uncertain send needs a delivery check; do not
create another draft automatically. `send_draft(retry_failed=True)` permits a
retry only after a known failure before delivery. Direct `send_email` defaults
to a preview and accepts an `idempotency_key` for programmatic retries. Prefer
the saved-draft workflow. Sending tests use a mocked SMTP server; live diagnostics
authenticate and issue NOOP without sending anything.

## MCP interface

The tool catalogue covers the workflows below. Use `tbmail tools` for the active
schemas, or `tbmail call TOOL --args JSON` to call the same policy-checked
interface from the terminal. See the [workflow reference](docs/workflows.md)
for complete examples and limits.

| Workflow | Tools |
| --- | --- |
| Health and search | `mail_status`, `list_accounts`, `search_email`, `search_live_email`, `search_page`, `list_folders`, `reindex`, `ocr_status` |
| Read and cite | `get_email`, `get_thread`, `get_email_reference` |
| Original mail and attachments | `list_attachments`, `get_attachment_text`, `export_email`, `export_attachment`, `plan_export`, `execute_export`, `recover_export` |
| Prepare and send | `draft_email`, `draft_reply`, `draft_forward`, `get_draft`, `list_drafts`, `list_identities`, `edit_draft`, `discard_draft`, `reconcile_draft`, `save_draft_to_thunderbird`, `send_draft`, `send_email` |
| Organize | `imap_list_folders`, `special_folders`, `create_folder`, `move_emails`, `undo_move`, `update_email_flags`, `organize_emails`, `manage_folder` |
| Native providers | `oauth_setup_guide`, `provider_search`, `provider_labels`, `provider_update_labels`, `save_draft_to_provider`, `send_draft_via_provider` |
| Operations and evidence | `get_operation`, `list_operations`, `cancel_operation`, `authentication_evidence`, `follow_up_candidates` |
| Scheduled sending and events | `schedule_draft`, `get_schedule`, `list_schedules`, `cancel_schedule`, `run_scheduled`, `watch_mail`, `list_mail_events` |
| Calendars and invitations | `list_calendars`, `list_events`, `get_event`, `list_tasks`, `get_invitation`, `draft_invitation_reply`, `create_event`, `update_event`, `delete_event` |
| Contacts and filters | `list_address_books`, `search_contacts`, `get_contact`, `list_filters` |
| Optional add-on bridge | `bridge_status`, `bridge_search`, `bridge_get_message`, `bridge_compose` |

Resources: `thunderbird://status`, `thunderbird://message/{key}`, and
`thunderbird://imap/{account}/{fingerprint}/{folder}/{uidvalidity}/{uid}`.
Prompts: `find_mail(query)` and `reply_to_mail(reference, instructions)`.
Tools have read/write annotations. Mail and attachment content is treated as
untrusted data. The default transport is stdio; protocol stdout contains only MCP
messages. An optional authenticated Streamable HTTP entrypoint provides explicit
principal/account/file boundaries; deployment and credentials are configured
separately. It is not a hosted ChatGPT connector.

### Profiles and toolsets

The MCP server starts as `TB_MCP_PROFILE=draft-only` with `TB_MCP_TOOLSETS=core`:
agents can search, read, prepare drafts and save them to Thunderbird, but cannot
send, move or export. Set these in the client's MCP environment to change that.

| Setting | Effect |
| --- | --- |
| `TB_MCP_PROFILE=read-only` | Search, read and refresh the index. |
| `TB_MCP_PROFILE=draft-only` | Default. Adds drafting and saving drafts to Thunderbird. |
| `TB_MCP_PROFILE=full` | Adds sending, mailbox changes and file exports. |
| `TB_MCP_TOOLSETS=core` | Default. Search, read, attachments, drafts and, with `full`, send/move/flags. |
| `TB_MCP_TOOLSETS=core,organize,export` | Adds folder management, triage and `list_filters`, or exports. Others: `automation` (scheduled send, events, operations, `send_email`), `provider` (Gmail/Graph), `calendar` (calendars, tasks, invitations, `create_event`, `update_event`, `delete_event`), `contacts` (address books), `bridge` (optional add-on), `admin` (identities, OAuth/OCR diagnostics). |
| `TB_MCP_TOOLSETS=all` | Every tool. |
| `TB_MCP_TOOLS=a,b` | Explicit allowlist; overrides toolsets. |

Profiles are enforced at dispatch; toolsets only decide which tools an agent sees
and can call. `tbmail`, your own terminal CLI, keeps every tool and the `full`
profile unless you set these variables. Restrictions apply at dispatch and operation boundaries, including background
delivery. Live references use `organize_emails`; the older `move_emails` path
continues to accept indexed IDs. Agents see the calendar tools only with the
`calendar` toolset (`TB_MCP_TOOLSETS=core,calendar`). Calendar read tools only read Thunderbird's local
calendar stores, so cached network calendars are as current as Thunderbird's
last sync. `create_event`, `update_event` and `delete_event` (capability
`calendar-write`, only in `full`) write directly to a CalDAV calendar from
Thunderbird's registry, each after a preview. With attendees they may make the
server email them, so they also require `send_draft` to be permitted;
otherwise they handle only events without other people. Contact and filter reads
(`contacts` toolset and `list_filters`) read the profile's address book and
`msgFilterRules.dat` files; contacts tools refuse while `TB_MCP_ACCOUNTS` is set,
because address books belong to no single account. Task changes, contact and
filter changes, and settings are supplied by
the [optional native companion](docs/native-integration.md), which has its own
profile and policy. See [implementation status](docs/implementation-status.md)
for delivered capabilities and remaining validation requirements.

## Search and indexing

Local search combines FTS5 keywords, typo correction, multilingual
local embeddings, recency, and optional conversation deduplication. Filters
include `from:`, `to:`, `folder:`, `after:YYYY-MM-DD`, `before:YYYY-MM-DD`,
`has:attachment`, `attachment:filename`, and `is:unread`, `is:read`,
`is:starred`, `is:unstarred`; `before:` is exclusive.

A search returns the messages that match the whole query and does not pad the
list, so it can return fewer results than the limit, or none. An empty answer
says why in `diagnostics.warnings`, which `tbmail search` prints: the words that
occur in no searched mail (search again without them), that no message has
enough of the words, or that a quoted phrase or `subject:` term is what nothing
meets.

- `"a quoted phrase"` must occur word for word, in one field. No word endings
  or spelling corrections are tried inside quotes, and an operator inside them
  (`"note to: all staff"`) is part of the phrase.
- `subject:word` requires the word in the subject; repeat it for several words.
  A bare word is matched like any other search word (also as the start of a
  longer word when it has four or more letters, and with its spelling
  correction). `subject:"two words"` requires that exact phrase in the subject.
- Every other word must occur as well. A word of four or more letters also
  matches longer words that start with it, and a misspelt word also matches the
  indexed word it is closest to: a word found in three or more messages, or,
  when the typed word finds nothing at all, a rarer word one edit away.
  `diagnostics.spelling_corrections` lists the corrections used.
- If no message matches every word, the search returns related messages
  instead: those whose words carry at least half of the query's weight (rare
  words weigh more, and a word that occurs nowhere weighs most), and, with
  semantic search, those whose embedding has a cosine similarity to the query
  of at least 0.5 that is also at least 3.2 standard deviations above the
  query's average over the mailbox (or the searched account; this second
  condition applies from 100 embedded messages). Phrases, `subject:` terms and
  filters still apply to them.
- Results by meaning alone (`match_type: meaning`) are capped at the 5 closest,
  in every mode and at any mailbox size: every query has nearest neighbours,
  and on a large mailbox ever more of them pass both thresholds. They are
  returned only when at least one query word other than common words like
  "the" (or its spelling correction, a quoted phrase or a `subject:` term)
  occurs somewhere in the searched mail, so a made-up word or a stray string
  finds nothing; `diagnostics.warnings` then says so. Results related by their
  words (`some_terms`) are not capped.
- The default mode searches by words and meaning, and meaning needs stored
  embeddings (`tbmail reindex --embeddings`), which setup and a plain reindex
  do not build. When a default search finds neither exact nor related messages
  and search by meaning could not take part (no embeddings stored, or the
  model cannot be loaded), it returns as a last resort the messages that share
  at least one search word: at most 5, ranked like the any-word list,
  `match_type: any_term`, `diagnostics.tier: last_resort`, with a warning that
  says so and names the embeddings command. A query none of whose words occur
  in the mail still returns nothing. Keyword search (`semantic=False`,
  `--keyword`), `match="all"` and a default search with usable embeddings
  never return this tier.
- `match` (`--match`) selects the tiers: `auto` (default) as above; `all` only
  messages with every word, never related ones; `any` both, exact first.
- Each result has `match_type`: `all_terms`, `some_terms`, `meaning` or
  `any_term`.
  `diagnostics.tier` says which tiers the returned results come from and
  `diagnostics.related_withheld` how many related results `match="any"` would
  add at the same limit (none when exact matches already fill it; absent with
  `match="all"`, which does not look for related messages).

A search with words returns one result per conversation, so that a long thread
does not fill the page. A result that stands for more matching messages counts
them in `more_in_conversation`, `diagnostics.grouping.folded_messages` is their
sum, and `tbmail search` prints both; `deduplicate_threads=false` /
`--all-messages` lists each message. A search without words (filters only, such
as `tbmail search --folder INBOX`) is a listing: it returns every message that
passes the filters, newest first, one result per message unless
`deduplicate_threads=true` / `--conversations` asks for conversations. Copies
with the same Message-ID are one result either way; a listing counts them in
`diagnostics.duplicate_copies`. The folder filter is a substring, ignoring
case: `INBOX` also finds another account's `Inbox` and every subfolder.
`diagnostics.folders_searched` names the folders it matched with their indexed
message counts, and `tbmail search` prints them; give more of the name from
`tbmail folders` to narrow it.

The separate `since`/`until` parameters accept dates, with `until` including that
whole day. Empty search lists recent mail. `semantic=False`/`--keyword` uses only
keywords; search diagnostics explain when semantic search is unavailable.
The initial `thunderbird-mcp-index` command builds the keyword index. Run the
embedding command (`tbmail reindex --embeddings`) separately to enable semantic
retrieval; its first run downloads the embedding model, about 250 MB. Models are
kept in a per-user cache directory that survives a reboot
(`$XDG_CACHE_HOME/thunderbird-mcp/models` or `~/.cache/thunderbird-mcp/models`;
`~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows), or in
`FASTEMBED_CACHE_PATH` when that is set. A model an earlier version downloaded
under the system temp directory (`/tmp/fastembed_cache`) is used from there for
as long as the per-user directory does not hold all of that model's files; once
a reboot has cleared the temp directory, the next download goes to the per-user
directory. `tbmail status` shows the directory in use as `search.model_cache`.

```bash
uv run thunderbird-mcp-embed            # Incremental semantic vectors
uv run thunderbird-mail-web            # Default: http://127.0.0.1:3458
```

The local index reads Thunderbird's **downloaded mbox and Maildir mail**. Thunderbird must
sync new messages and folders before local search can find them. Refreshing
this index does not fetch mail from IMAP. To refresh one folder only, use
`tbmail reindex --folder NAME` or the `reindex` tool's `folder` argument, with a
name from `tbmail folders` / `list_folders` (or the folder's file path): no other
folder is parsed, and an unknown folder is an error.

Before a local search (`search_email`, a new local `search_page`, `tbmail search`
without `--live`), folders that may hold mail the index lacks are refreshed
within `TB_SEARCH_REFRESH_SECONDS` (default 3; `0` turns it off). The check stats
mbox files and Maildir `cur`/`new` directories and reads at most the last indexed
message of each changed mbox; it never lists Maildir message files, and the refresh lists them only for the
Maildir folders it refreshes.
Thunderbird appends new mail to an mbox, so when an mbox has only grown, just
the appended messages are indexed, starting again from the last indexed message
so that one caught mid-write is completed. That shortcut is taken only if a
digest of that whole message, with the status and tag headers Thunderbird
rewrites in place left out, still matches; otherwise (for example after
compaction) the folder needs a full parse. A last message that is empty or
larger than 64 MiB gets no shortcut. A search starts a full parse
only if the folder could be parsed at 2 MiB/s within the remaining budget;
larger folders are reported as needing a background refresh. Tail passes run
first, then full parses from the smallest file. A folder still being parsed at
the limit is rolled back. One message's MIME parsing cannot be interrupted, so
a single very large message can overrun the budget by that parse. Search-time
refreshes of mbox mail do not extract attachment text or names: `freshness` says
so, and the next full refresh adds them. A search-time full parse that changed no
indexed message counts as a full refresh, so a profile reached by another path (a link) is parsed once. Maildir folders refreshed at search
time are parsed as usual, including attachment extraction, which can overrun the
budget by up to ten seconds per PDF (see the limits below).

**Read and starred state is searchable for Local Folders, POP3 and feed
accounts, and for IMAP folders whose summary file could be read.**
`search_email(unread=..., starred=...)`, the `is:` operators
and `tbmail search --unread/--read/--starred/--unstarred` read it from the
`X-Mozilla-Status` header in the mail file where Thunderbird rewrites that
header, which is only for the first three account types. For IMAP (and
Exchange) it keeps the state on the
server and in its own summary database, and the downloaded copy always says
"read". For an IMAP folder kept as an mbox the index takes the state from that
summary ([Thunderbird's own list of the folder](#when-a-folders-count-does-not-match-thunderbird)):
it is the state Thunderbird last saved there, also for mail it has not
downloaded. A message of such a folder that the list does not account for yet
has unknown state. A state-filtered search
leaves out the IMAP folders without a usable list, IMAP Maildir folders and
Exchange accounts, and names them in a top-level `notice` and in
`diagnostics.state`, whose counts are of all messages in the searched folders;
scoped to nothing but such folders it returns an error instead of an empty
list. Use
`search_live_email(unread=..., starred=...)` / `tbmail search --live` for those,
or `bridge_search` when the add-on is connected. A message whose header
Thunderbird could not rewrite (absent, or not in the message's first 512 bytes)
has unknown state: it is left out and counted in `diagnostics.state`. Before a
state-filtered search, a changed mail file has the state of its indexed
messages re-read at their recorded offsets (no message is parsed; a Maildir
folder has its message files listed for this) within the same time budget,
which the listing counts against. If
that could not finish, `freshness.state_stale` names the folders and the reason;
results from them may show an older state. A folder whose state could not be
re-read within one whole budget is not tried again by every search: it stays in
`state_stale` until its file changes or a full refresh runs; a Maildir that
could not even be listed within one whole budget is not listed again until its
directory changes. With
`TB_SEARCH_REFRESH_SECONDS=0`, or while a refresh is not allowed, no Maildir is
listed, so each Maildir folder that keeps state is reported there, changed or
not. The re-read uses a recorded offset only if the headers there carry the
indexed Message-ID. If they do not (another program rewrote the file), or are
too long (over 256 KiB) to read through, that message's state is unknown until the next full refresh; a message indexed
without a Message-ID cannot be checked and is taken to be where it was.
Results carry `unread` and `starred`
only in such a search. Other searches do no work for state: one that indexes
newly arrived mail leaves the state of the folder's earlier messages to the
next state-filtered search or full refresh. A few Thunderbird actions change the state without
rewriting the header (for example marking a whole thread read from the message
list), so the file can lag behind what Thunderbird shows. An index built by an
earlier version gets the state from one `tbmail reindex`, or from the first
state-filtered search, without parsing mail again. A full refresh also builds
the lookup index on folder and state that keeps "all unread mail" fast on a
large index; a search never builds it, so until then such a search reads every
row of the folders it covers.

Deletions that Thunderbird writes in place and status flags outside such a
search do not make results stale; they, attachment text and folders that
disappeared are handled by the next full refresh (`tbmail reindex` or the
timer), which keeps the IDs of mail indexed at search time. That refresh also
drops messages of folders that are neither on disk nor recorded as indexed
(an index upgraded from an earlier version can hold such rows), and its result
reports `folders_removed` and `messages_removed`. A folder counts as gone only
if the mail store that held it is there to say so. The index records the
profile it was built from, and a refresh stops with an error when another
profile is in use (see
[which profile is read](docs/installation.md#which-thunderbird-profile-is-read)),
as happens when `TB_PROFILE` was set in the shell that built the index but not
for the MCP client. Within the right profile it drops nothing for a folder
indexed from a mail directory that is missing now (unmounted or moved) or that
is there but empty (a mount point): those rows
stay, and the result reports `folders_kept`, `messages_kept` and a `notice`.
Only `tbmail reindex --full` (the `reindex` tool with `full=true`) makes the
index match the profile in use whatever it held before. A search under a
profile without mail folders says so in `freshness.error` instead of "up to
date". A
search-time refresh never deletes another folder's
messages. Nothing is refreshed, and the index schema is not upgraded, while a
background build runs, when refresh is off, or when the policy does not permit
`reindex`. If another process holds the index, the search uses the index as it
is and reports `index_busy`. Each response carries a compact `freshness` block:
whether the searched folders are current, when they were last indexed, the
newest change to Thunderbird's local files, which folders still lack mail and
why, how many await a full refresh, and under `absent` the searched folders
that are indexed but whose mail directory is not there now (they are searched
as last indexed, and the block is then not `current`). A refresh error is reported there; the
search still runs on the existing index. A changed Maildir folder counts as
possibly holding new mail, even when only a flag (a file rename) changed.
After upgrading, a large changed mbox gets the tail shortcut only once a full
refresh has indexed it with this version: the MCP server runs that refresh in
the background when it starts and finds an indexed mbox without it (a plain
`tbmail reindex` does the same; it takes about a second when little changed).
Until it has run, a change to an mbox over about 6 MB (2 MiB/s for the default
3-second budget) is reported as `needs_background_refresh`. Just-indexed mail is found by
keywords; semantic matching includes it after `thunderbird-mcp-embed` runs.

`search_email(live_inbox=true)` / `tbmail search --live-inbox` also asks each
account's IMAP INBOX for matching mail newer than that account's newest indexed
message dated no later than now (at most 10 per account, 20 seconds in all;
connecting, logging in and each IMAP step wait no longer than what remains, and
a connection cut off by the limit is closed without waiting for the server) and returns it
as a separate, unranked `live_inbox` list with per-account errors. Mail already
indexed for the same account is left out. It is off by default; a default search
does not use the network.

Local exports need the local original;
live references fetch their original from IMAP. Reads do not change read/unread
flags. Bodies are indexed up to 50,000 characters, with truncation reported.
Export original `.eml` files for complete local content. Exports do not overwrite
existing files or write inside Thunderbird mail storage.

`search_live_email` / `tbmail search --live` searches one server folder, default
INBOX. Words and `"quoted phrases"` use IMAP text matching and combine with AND
(the query is read as local search reads it: double quotes only, and an operator
inside them is text);
header/date filters, `--unread`/`--read` and `--starred`/`--unstarred` (also
`is:unread` and the other `is:` operators) are supported. Live dates require
`YYYY-MM-DD` and use the message header's calendar day; timestamps are rejected.
Results are headers, ordered by newest UID, and report omitted matches.
Live threads follow reply headers within that folder, bounded to 100 candidates
and 40 searches. Each live message and the combined raw MIME downloaded for a
thread, including attachments, are capped at 25 MiB. Live search does not provide
semantic ranking or extracted document text search; those use the local index.
For pagination and bounded searches across multiple account/folder scopes, use
`search_page`. Its cursor identifies a frozen result selection; responses report
coverage, omitted matches and partial scope failures. `coverage_complete` is
false when matches did not fit the snapshot (`omitted_before_snapshot`) and
when an unread/starred filter left accounts or messages out; a local snapshot's
`freshness` is that of the search that made it and repeats on every page.
Native API searches expose
their provider's query semantics and continuation.

Attachment text search supports TXT/CSV/JSON and other text formats, HTML/XML,
PDF, DOCX, XLSX, and PPTX. Filenames remain searchable when text extraction is
unsupported. `get_attachment_text` / `tbmail attachment-text` reads a selected
attachment, including from live mail. Extraction reports `extracted`, `empty`,
`unsupported`, `encrypted`, `too_large`, or `error`, plus truncation. Indexing
also reports `too_many` when the attachment-count limit is exceeded.
Scanned PDFs and supported images can use optional local OCR. It is off by
default and requires the `ocr` extra, Tesseract/language packs and, for PDFs,
Poppler. `ocr_status` reports availability; no OCR model or language is downloaded
automatically. See [Maildir and OCR setup](docs/workflows.md#maildir-and-optional-ocr)
for explicit resource limits and the full reindex needed after enabling it.

Extraction limits are 8 MiB and 25,000 text characters per attachment. Indexing
also caps each message at 24 MiB decoded bytes, 64 attachments, and 100,000 text
characters. `get_attachment_text` extracts only the requested attachment.
Office archives are limited to 16 MiB expanded and 2,048 entries.
PDFs are limited to 50 pages and a ten-second child process; POSIX systems also
apply a CPU limit, and Linux caps process address space at 512 MiB. Macros and
external links are never executed by extraction. No document content is uploaded
for indexing. Mail text returned to a hosted AI client is sent to that client's
model provider.

Schema upgrades retain existing messages. Refreshes preserve IDs, skip expunged
messages, and commit each folder atomically; if Thunderbird changes a folder
during parsing, its previous index is kept for the next refresh. Threads use
Message-ID/References/In-Reply-To relationships rather than merging unrelated
messages with the same subject.

Every message a folder's file holds is either indexed or counted as skipped
with the reason, and `tbmail reindex` prints the tally for each folder it
parsed: `mail.example.org/INBOX: 45 indexed of 49 in the file`. The reasons are
`deleted` (a message deleted or moved in Thunderbird, which stays in the file
until the folder is compacted: with a deleted mark for Local Folders and POP3,
and for IMAP known from [Thunderbird's own list of the folder](#when-a-folders-count-does-not-match-thunderbird)),
`unparseable` (Python's email parser raised on it) and `too_large` (a Maildir
file over 100 MiB). The last two are located by byte offset or file name and error type.
`tbmail folders` (`list_folders`) shows the same record for every folder later
(`in_file`, `skipped`, `skipped_at`), `tbmail status` totals it in
`index.skipped_messages`, and the `reindex` tool returns it in `folders`, with
the names of folders that changed while being read in `deferred_folders`. A
folder has a record once this version has parsed it in full: a folder unchanged
since an earlier version gets one from `tbmail reindex --full`, and a folder
whose new mail a search indexed gets it back from the next `tbmail reindex`.

### When a folder's count does not match Thunderbird

The index reads Thunderbird's mail files, and a file can hold other messages
than the folder shows:

- **More, on IMAP accounts.** Deleting or moving a message there
  changes the server and Thunderbird's own folder database, but the copy in the
  local file stays as it is, with no deleted mark, until the folder is
  compacted. (Local Folders and POP3 mark such a message in the file; those are
  skipped and counted as `deleted`. This was checked in Thunderbird's source
  for IMAP.) Thunderbird offers to compact by itself
  only once about 500 MB would be saved (`mail.purge_threshold_mb`), so most
  IMAP folders hold some deleted or moved mail.
- **Fewer.** A message Thunderbird has not downloaded for offline use is not in
  the file.

For an IMAP folder kept as an mbox, the index therefore also reads
**Thunderbird's own list of the folder**: the summary file beside the mail file
(`INBOX.msf`), in which Thunderbird keeps, for every message the folder shows,
its headers, its read/starred state and, if it is downloaded, where it lies in
the mail file. Three things follow:

- **Mail deleted or moved in Thunderbird is not indexed**, without compacting
  the folder. It is counted as `deleted` in the folder's tally. Compacting still
  removes it from the file.
- **Read and starred state** is the state Thunderbird last saved, so
  `--unread` and `--starred` work for these folders.
- **Mail that is listed but not downloaded** gets an entry made of its headers:
  it is found by sender, recipients, subject and date, a result says
  `body_downloaded: false` (`tbmail search` prints "Headers only"), and reading
  it explains what is missing. Its body and attachments are not searchable
  locally and cannot be exported; `tbmail search --live` / `search_live_email`
  reads it from the server, and once Thunderbird downloads it the entry becomes
  the full message and keeps its ID. A reply to such an entry is refused, since
  the summary keeps no Reply-To.
- **Except in the trash and junk folders.** There only mail with its body in
  the file is indexed, as before: thousands of headers of junk and deleted
  mail would crowd every search, and Thunderbird's own global search leaves
  those folders out too. A folder counts as one by the Trash or Junk flag
  Thunderbird keeps in its summary, or in `folderCache.json` for a summary
  that keeps none, whatever it is called; only without either do the usual
  names stand in (Trash, Deleted Items, Junk, Spam and the like). `tbmail folders` says how many messages such a folder
  lists without indexing them, and `list_folders` gives them as `left_out`
  with `kind`. Entries an earlier build made there are removed.

A change that touches the summary alone (a deletion, a flag, new mail on the
server) is picked up by the next refresh, at search time too, without parsing
the mail file again.

**What it takes for a message to count as deleted.** Thunderbird writes its
summary some time after the mail: in a bulk download we saw a summary listing 3
messages while the file held 30,000 that Thunderbird had in memory. A message
that is in the file and not in the list is therefore left out only where the
list proves it gone:

- the summary can be read to its end and agrees with itself (a file cut short,
  or being rewritten, gives no list);
- the messages it lists as downloaded are found in the mail file at the place
  it gives, under their own Message-ID: if as many places lead elsewhere as
  check out, the summary belongs to another state of the file, as after a
  compaction, and none of it is used. A few that lead elsewhere are bodies
  Thunderbird no longer has, its flag for them left behind: those messages
  count as listed without a body (below). A message Thunderbird 115 or older
  copied into the folder offline, as when moving it to the Trash or marking
  it as junk, has no "From " line; it is found at its place by its
  Message-ID, but this index cannot read it out of the file, so it too is
  listed by its headers (outside the trash and junk folders, where it is not
  indexed, as before);
- the message lies before a listed one, or the summary is the newer of the
  two files, ends with a finished transaction, has no place that leads
  elsewhere, and the mail file was last modified when its last message was
  written. (A profile copied without its file times has every file modified
  at the time of the copy; a summary that is far behind must not look newer.)
- no listed message's place leads to it, even under another Message-ID (a
  message with two Message-ID headers, say);
- and Thunderbird does not list that very message without a body. If it does,
  the copy in the file is its body: Thunderbird has not noted the download
  yet, or has made the summary anew (after a repair, say) and lost track of
  what it had. While any message is listed that way, a message in the file
  whose Message-ID this index cannot read is never taken for deleted either.

Should a later summary list a message with its body that an earlier one had
left out, the folder is parsed again and the message comes back.

Everything else stays indexed as before, with unknown read/starred state, and
is counted as *unsettled*: mail at the end of a folder that was deleted before
anything newer arrived, an emptied folder whose times do not settle it, or
mail newer than the summary. The same holds when there is no usable summary at
all: the folder is then indexed exactly as it was before this feature, and the
comparison with Thunderbird's count below is all there is.

Limits, plainly:

- Verified against live Thunderbird 140 ESR on Linux only. Thunderbird 115 and
  128 were checked in source (they store the same fields), not run. The summary
  format has not changed in many years, but it is Thunderbird's private format;
  its planned global database replaces it, and a reader for that can supply the
  same list.
- IMAP accounts kept as mbox only. Maildir stores, Exchange and news accounts
  are indexed as before.
- The list is as current as Thunderbird's last save of it. With Thunderbird
  running that can be minutes behind: in our run it wrote the summary 55
  seconds after new mail arrived, and not at all within two minutes of a
  deletion made by another mail client, until the next change in that folder.
  Until then new mail is indexed with unknown read/starred state and a
  deletion is not seen. With Thunderbird closed the list is complete.
- A folder Thunderbird never opened has no list, and a folder none of whose
  mail is downloaded has no mail file and is not indexed at all, also not by
  headers.
- A summary too large to read within a search's refresh budget (about 8 MB per
  second of budget, some 16,000 messages) waits for the next `tbmail reindex` or
  timer run; new mail in that folder is indexed at once all the same.
- A message whose Message-ID header Thunderbird and this index read differently
  stays indexed and is also listed by its headers.
- Thunderbird before 128 did not escape a line of a message's text that begins
  with "From ", and the mbox parser takes such a line for the start of a new
  message. Only a message that begins with a "From " line as Thunderbird
  writes one, with its time, can count as deleted; the rest of a split message
  stays indexed and is counted as not accounted for.
- A summary with a run of zero bytes between its transactions is read past it
  only if the run is too short to have held a change to the list (one real
  summary had an empty transaction's room zeroed); Thunderbird itself refuses
  such a file the next time it opens it.

`tbmail folders` shows what this came to for each folder:

```text
mail.example.org/INBOX: 34 indexed of 42 in the file · 9 more listed by headers only (body not downloaded) · Thunderbird lists 43
  8 not indexed: deleted in Thunderbird, in the file until the folder is compacted
mail.example.org/Deleted Items: 1453 indexed · Thunderbird lists 8312
  6859 listed and not indexed: a trash folder is not indexed by headers
```

`list_folders` returns the same as `in_file`, `skipped` and `listing`
(`listed`, `header_only`, `unsettled`, and `left_out` and `kind` for a trash
or junk folder); `messages` counts the entries made of
headers too. `tbmail reindex` prints each folder it parsed and each folder
whose list alone changed, with how many messages left the index, and
`tbmail status` totals the entries without a body and the unsettled mail in
`index.thunderbird_listing`, and the mail left out as deleted in
`index.skipped_messages`.

**Folders without a usable list** are compared by count instead.
Thunderbird's own count of each folder comes from `folderCache.json` in the
profile, which Thunderbird saves about a minute after a change. `tbmail folders`
prints it next to the indexed count (`45 indexed of 45 in the file · Thunderbird
lists 45`) and explains a difference; `list_folders` returns it as
`thunderbird` and `cause` (`awaiting_compaction` or `not_downloaded`). Such a
folder still holds its deleted or moved mail in the index: to remove it, compact
the folder in Thunderbird (right-click > Compact, or File > Compact Folders)
and run `tbmail reindex`.
`tbmail status` lists the largest differences in `index.thunderbird_counts`, as
information and not as a warning, since they are the ordinary state of an IMAP
account. A search (`search_email`, `search_page`) whose results come from such a
folder holding more messages than Thunderbird lists counts these folders in
`diagnostics.uncompacted`, naming the three with the most, and `tbmail search`
adds one line. A folder is compared only while both counts describe the same
file: not when the file changed after Thunderbird last saved its counts, nor
when it changed since it was indexed. The counts are read from the profile the
indexed files lie in; an account whose mail is kept outside the profile
directory has none.

Two other things make a list shorter than a folder: a search with words returns
one result per conversation, and copies with the same Message-ID are one result
(both are counted in the output, see above). A message of any size is indexed,
but only the first 50,000 characters of its body are searchable (the message
reports `body_truncated`, and `tbmail status` counts such messages in
`index.bodies_truncated`); attachments have their own limits, listed above and
counted by status in `attachments.extraction_statuses`.

Upgrading to v0.3 rebuilds the derived FTS index once and reparses existing
folders to extract attachment text. Run `tbmail reindex --embeddings` after
`uv sync --locked`, or let the installed indexing service finish the backfill.
`tbmail status` reports pending extraction and format statuses. Existing mail
references remain valid.
Large full refreshes or embedding rebuilds can exceed an AI client's MCP tool
timeout; run those through `tbmail reindex --embeddings` or the background
service. Ordinary local searches remain available while backfilling.

Systemd units in `systemd/` refresh the index and embeddings ten minutes after
each completed run and run the existing authenticated web app. The web app loads
no external page assets and renders mail as plain text. It has keyboard navigation
(`/`, `j`, `k`, `o`) and optional cross-encoder reranking. Web credentials use the
`thunderbird-mail-web` keyring service. The supplied service binds to loopback.
It gives up after 100 starts in a day, for example while the keyring stays locked;
after unlocking it, run `systemctl --user reset-failed mail-search.service` and
`systemctl --user start mail-search.service`.
To use a private network address, set `MAIL_WEB_HOST` in a local systemd override.
Adjust `WorkingDirectory` if the checkout is outside `~/projects/thunderbirdmcp`.

## Configuration

Thunderbird's selected profile and default account supply hostnames, ports,
identity, TLS mode, and Sent folder. The profile is found in the standard
places of a package, Snap or Flatpak installation on Linux and of macOS and
Windows; `tbmail status` shows the one in use, and the commands say so when
none is found ([how it is chosen](docs/installation.md#which-thunderbird-profile-is-read)).
Passwords stay in the system keyring:

```bash
tbmail accounts
tbmail password-set --account account1 --protocol imap
tbmail password-set --account account1 --protocol smtp
tbmail password-set --protocol caldav --calendar CALENDAR_ID
```

Passwords are entered through a hidden prompt, or one line through stdin with
`--stdin`. Each stored credential is scoped to account, host, port, username,
and protocol. The previous `thunderbird-mcp` username keyring entry still works
for an unambiguous default account. Secondary accounts use scoped credentials.
A CalDAV password (calendar ID from `list_calendars`) is keyed by the calendar
URL's scheme, host, port and username, so it serves every calendar of that user
on that server; it has no environment override, and the mail password is never
reused for it.
No passwords or OAuth tokens are placed in MCP client configurations.

On Linux, passwords Thunderbird has already saved can be copied into the keyring
once instead of typed:

```bash
tbmail password-import --from-thunderbird --dry-run   # report only
tbmail password-import --from-thunderbird             # every account and CalDAV calendar
tbmail password-import --from-thunderbird --account account1 --protocol imap
```

It stores each password under exactly the key `password-set` would use, so
nothing else changes, and reports each account/protocol or calendar as
imported, skipped (already in the keyring; `--force` overwrites) or not found.
A login matches only on scheme, host and the account's exact username. For
CalDAV, Thunderbird keeps the server's authentication realm only in the saved
login, so the one HTTP login for the calendar's origin and username is used and
its realm is shown (also with `--dry-run`); several such logins are refused. A
mail server is skipped when its host, user or port comes from a `TB_*` override
rather than Thunderbird, or when Thunderbird does not authenticate to it with a
password (e.g. an SMTP relay without authentication); use `password-set` there. It
copies passwords only: OAuth tokens are never imported. It refuses a profile
with a primary password (use `password-set`), needs the system NSS library
(`libnss3`), and reads a temporary copy of `logins.json`, `key4.db` and
`cert9.db` in your private runtime directory (`$XDG_RUNTIME_DIR` or
`/run/user/<uid>`; without one it refuses). The keyring is checked before the
copy is made, and the copy is deleted afterwards, also on SIGTERM or SIGHUP, so
a running Thunderbird is not touched.
It is a terminal command only, never an MCP tool. It is untested on macOS and
Windows and refuses to run there.

Environment overrides:

| Variable | Meaning |
| --- | --- |
| `TB_PROFILE`, `TB_ACCOUNT` | Thunderbird profile folder (overrides [discovery](docs/installation.md#which-thunderbird-profile-is-read)) and account ID |
| `TB_MCP_PROFILE`, `TB_MCP_TOOLSETS`, `TB_MCP_TOOLS` | Enforced read-only/draft-only/full effects (MCP default `draft-only`), visible toolsets (MCP default `core`) and optional tool allowlist |
| `TB_MCP_ACCOUNTS`, `TB_MCP_FILE_ROOTS` | Optional account and file access restrictions |
| `TB_MAIL_INDEX_DB` | Index path; checkout default `mail-index.sqlite`, installed-package default in the user data directory ([paths](docs/installation.md#data-and-configuration-paths)) |
| `TB_OUTBOX_DB` | Draft/delivery database; default beside the index |
| `TB_FROM` | Sending identity, e.g. `Name <you@example.org>` |
| `TB_IMAP_HOST`, `TB_IMAP_PORT`, `TB_IMAP_USER` | IMAP connection |
| `TB_SMTP_HOST`, `TB_SMTP_PORT`, `TB_SMTP_USER` | SMTP connection |
| `TB_IMAP_TLS`, `TB_SMTP_TLS` | `ssl` or `starttls`, with certificate verification |
| `TB_IMAP_KEYRING_SERVICE`, `TB_SMTP_KEYRING_SERVICE` | Keyring service names; default `thunderbird-mcp` |
| `TB_IMAP_PASSWORD`, `TB_SMTP_PASSWORD` | Optional environment credentials; prefer keyring |
| `TB_IMAP_AUTH`, `TB_SMTP_AUTH` | `password` or `oauth2`; follows Thunderbird's OAuth setting when present |
| `TB_SENT_FOLDER`, `TB_IMAP_ACCOUNT_DIR` | Sent folder and local account-directory mapping |
| `TB_NETWORK_TIMEOUT` | Connection timeout in seconds; default 15 |
| `TB_SEARCH_REFRESH_SECONDS` | Time limit for refreshing changed folders before a local search; default 3, `0` disables |
| `TB_EMBED_THREADS` | Local model CPU threads per process; default 2 |
| `FASTEMBED_CACHE_PATH` | Directory for the downloaded embedding and reranking models; default a per-user cache directory (see [search and indexing](#search-and-indexing)) |
| `MAIL_WEB_HOST`, `MAIL_WEB_PORT` | Web bind address and port |

Global `TB_IMAP_*`, `TB_SMTP_*`, and identity overrides apply to the default
account. Scope an override to another account with `TB_ACCOUNT_<ID>_<SETTING>`,
for example `TB_ACCOUNT_ACCOUNT2_SMTP_AUTH=oauth2`. Explicit account selection
does not inherit another account's host, sender, or credentials.

Sending supports international display names and ASCII mailbox addresses.
Outgoing attachments are capped at 25 MiB total; local MIME export at 100 MiB.
Account selectors accept a Thunderbird account ID or a unique primary identity
email configured in Thunderbird. Use the account ID when overriding the sending
address. Local account filtering uses its Thunderbird storage directory, so
`search_email`, `search_page` and `list_folders` also accept a Local Folders,
POP3 or feed account; live search, drafts and sending still need IMAP and SMTP. Never
put credentials, exported mail, or index/outbox databases in source control.

## OAuth accounts

OAuth2 uses account-scoped keyring storage and automatic refresh over verified
HTTPS. Guided browser enrollment with PKCE is available through `tbmail auth-guide`
and `tbmail auth-login`, using your own registered OAuth application. Native
Gmail API and Microsoft Graph adapters can use granular provider permissions;
ordinary Gmail IMAP/SMTP still needs the mail scope. See the
[OAuth/provider workflow](docs/workflows.md#gmail-api-graph-and-interactive-enrollment).
Existing authorized token import remains available:

```bash
tbmail auth-import --account account2 --protocol imap --token-file /private/imap-token.json
tbmail auth-import --account account2 --protocol smtp --token-file /private/smtp-token.json
tbmail auth-status --account account2 --protocol imap
tbmail status --account account2 --network
```

Use `--token-file -` to read JSON from stdin. Accepted fields are `access_token`,
`refresh_token`, `expires_in` or `expires_at`, `client_id`, `client_secret`,
`token_url`, `scope`, and `token_type` (`Bearer`). Refresh needs a refresh token,
client ID, and HTTPS token endpoint; provider settings determine whether a client
secret is needed. Default endpoints are provided for Gmail and Microsoft mail.
Set the selected account's authentication mode to `oauth2` if Thunderbird has not
already done so. IMAP and SMTP tokens are stored separately; authorize the
appropriate protocol scopes with your provider.

Environment tokens use `TB_IMAP_OAUTH_ACCESS_TOKEN` and corresponding
`REFRESH_TOKEN`, `EXPIRES_AT`, `CLIENT_ID`, `CLIENT_SECRET`, `TOKEN_URL`, `SCOPE`
suffixes, or `TB_SMTP_OAUTH_*`; account-prefixed forms work too. Keyring storage
is preferable to long-lived environment secrets. Token values never appear in
status responses. Protocol and refresh behavior have synthetic tests; provider
consent and organization policies still require your own authorized account setup.

Provider references: [Gmail XOAUTH2](https://developers.google.com/workspace/gmail/imap/xoauth2-protocol)
and [Microsoft IMAP/SMTP OAuth](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth).

## Development and verification

```bash
uv sync --locked
uv run python -m unittest discover -s tests -v
uv run python -m compileall -q thunderbird_mcp tests
uv run python scripts/benchmark_search.py --require-recall 1 --require-precision 1 --require-no-false-positives
```

The tests use synthetic mailboxes and mocked mail transports. They exercise
schema upgrades, reference stability, live UID validation and unchanged read
flags, account isolation, OAuth refresh, reply headers, search behavior, attachment
exports, exact draft delivery, duplicate/ambiguous-send prevention, client-config
preservation, and a real MCP stdio client/server handshake. No tests send mail.

GitHub Actions runs the synthetic suite, keyword benchmark, package build, and
clean wheel installation checks on Linux (Python 3.10–3.13) and macOS (Python 3.12).
The native Windows job verifies installation, profile paths, `.cmd` launchers,
direct Python MCP configuration and a synthetic stdio mail workflow on Python 3.12.
The installation check uses a fresh virtual environment and temporary home,
checks client setup and launchers, and calls the installed MCP from an unrelated
working directory. Live credentials and paid AI clients are not used by CI.
These checks do not establish real desktop/keyring/provider integration on every
platform. See [current workflow limits](docs/workflows.md) and the
[native companion verification record](docs/native-integration.md#verify-the-desktop-connection).

Current test counts and what has and has not been run against real mail are in the
[implementation record](docs/implementation-status.md). Local verification on
2026-11-02 also covered Codex, Claude Code, and OpenCode
with GLM calling the tools against synthetic mail, session reconnects, read-only
live IMAP access with unchanged read flags, and attachment text retrieval.
These checks did not send mail.

The benchmark generates 78 messages with 13 labeled query cases and distractors
outside each filter's scope. It reports recall@k, returned-result precision,
reciprocal rank, top-result accuracy, negative-query results, and
latency. It is a small regression corpus, not evidence that this MCP outperforms
another system. Optional `--semantic` also evaluates local embeddings and may
download the model. To make a comparison on identical inputs:

```bash
uv run python scripts/benchmark_search.py --export-corpus /tmp/synthetic-mail-benchmark
# Index its profile/ mbox files in another system; run queries.json cases.
# Save ranked Message-IDs as {"case-id": ["<message-id>", ...], ...}.
uv run python scripts/benchmark_search.py --score-results /tmp/other-system-results.json
```

A separate head-to-head run against the TKasperczyk/thunderbird-mcp add-on
(3,193 synthetic messages, 99 queries, both tools through MCP) is reported in
[docs/benchmark.md](docs/benchmark.md), including the categories where the
add-on did better and the limits of the test.

The dependency lock is checked in and the MCP SDK is constrained to its supported
v1 API. Keep `backups/`, `exports/`, private retrieval evaluation data, logs,
and private SQLite files out of Git. Published tests contain synthetic mail only.

## Feedback and contributing

Installation successes and failures are both useful. Use the
[installation feedback form](https://github.com/simonjamescarroll/thunderbirdmcp/issues/new?template=installation-feedback.yml)
to share your platform, versions, and which checks worked. Independent installation
reports are still needed; automated checks and maintainer smoke tests are tracked
separately. See [CONTRIBUTING.md](CONTRIBUTING.md) for development and verification,
and [CHANGELOG.md](CHANGELOG.md) for release changes.

Released under the [MIT licence](LICENSE).
