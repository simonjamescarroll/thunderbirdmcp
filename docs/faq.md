# Thunderbird email MCP: frequently asked questions

These answers describe **simonjamescarroll/thunderbirdmcp**, the MIT-licensed Python
mail MCP and `tbmail` terminal client. Start with the
[installation guide](installation.md), [synthetic demo](demo.md), or
[workflow reference](workflows.md). The [changelog](../CHANGELOG.md) identifies
which release contains each feature.

## What does Thunderbird MCP do?

It lets compatible AI clients search and read mail, retrieve attachments, cite
messages, prepare and send drafts, and organize mailboxes. It combines a local
search index with live IMAP/SMTP and optional Gmail API/Microsoft Graph paths.
It also provides explicit scheduled sending, new-mail events, export plans and
operation history. All exposed MCP tools can be called with `tbmail call`.

## Does it work with Codex, Claude Code, OpenCode and GLM?

Yes. The setup command registers local MCP entries for Codex, Claude Code and
OpenCode. OpenCode's MCP configuration applies to GLM and its other supported
models. Terminalman sessions use those clients' existing MCP connections or the
`tbmail` shell command. The repository includes an opt-in
[actual client test](../README.md#test-actual-client-tool-calls); it uses synthetic
mail but may consume your model account's credits.

## Can I connect ChatGPT directly to my local mailbox?

Finding this project through ChatGPT search does not grant access to mail.
Local Codex and other terminal clients launch its stdio MCP on your machine.
The project also offers [authenticated Streamable HTTP](workflows.md#authenticated-http)
for compatible remote clients, using provisioned bearer tokens and explicit
account/file boundaries. It does not publish a hosted ChatGPT app or provide an
OAuth authorization server for automatic ChatGPT connector enrollment. Direct
ChatGPT web integration has not been verified.

## Can it search PDF attachments and Office documents?

Yes. The local index searches extracted text from supported PDF, DOCX, XLSX,
PPTX, text, HTML and XML attachments. You can also read an attachment's text
without exporting the file. Filenames remain searchable when extraction is
unsupported. Size, page, archive and time limits are reported; encrypted or
unsupported files are not silently treated as successfully extracted. See
[search and indexing](../README.md#search-and-indexing) for the current limits.
Scanned PDFs and images can use optional local Tesseract OCR; install its engine,
language packs and the documented Python/PDF dependencies explicitly. OCR is off
by default and does not download models. `ocr_status` reports availability.

## Does mail leave my computer?

The index, draft store, semantic retrieval and document extraction are local.
Live mail operations communicate with the selected mail provider. Message text
returned to a hosted AI client is then processed by that client's model
provider. Optional model downloads and OAuth consent also require network
access. Local storage does not make a hosted model session offline.

## Can I use it in read-only mode?

Yes. Set `TB_MCP_PROFILE=read-only` in the server environment. `draft-only` adds
draft preparation/editing and unsent draft handoff and is the MCP server's
default; `full` adds sending, mailbox changes and exports. `TB_MCP_TOOLSETS`
controls which tools an agent sees (default `core`). Tool allowlists, account restrictions and file roots are also
available. These are enforced restrictions, including for scheduled work;
read/write annotations alone are not the access control.

## Will reading a message mark it as read?

Ordinary message reads leave read/unread flags unchanged. IMAP reads use
read-only selection and `BODY.PEEK`. Changing read/unread, starred state,
keywords or supported Gmail labels is an explicit mutation through the triage
tools. Preview a change before applying it.

## Can it find unread or starred mail?

Yes. `search_email` takes `unread` and `starred` and the operators `is:unread`,
`is:read`, `is:starred`, `is:unstarred`. For Local Folders and POP3 accounts
Thunderbird writes that state into the mail file. For IMAP it stays on the
server and in Thunderbird's own summary of each folder, which the index reads
for IMAP folders kept as mbox: the answer is then the state Thunderbird last
saved, which with Thunderbird running can be a minute or more behind.
`search_live_email(unread=true)` or `(starred=true)` asks the IMAP server and
is always current. A local state search leaves out the folders it has no state
for (an IMAP folder whose summary could not be used, IMAP Maildir stores,
Exchange), names them in its notice and diagnostics, and returns an error
rather than an empty list when nothing it searched has the state. With the
optional add-on,
`bridge_search` filters on Thunderbird's own state for every account.

## Can it send replies, forwards and scheduled email?

Yes. Prepare and inspect a saved draft, then explicitly send the reviewed
revision. Drafts support To/Cc/Bcc, attachments, HTML with a plain alternative,
inline content and configured sender identities. Forwards require selected
recipients and attachments. Scheduling requires an approved saved revision,
due time and an explicitly running scheduler. Delivery claims prevent concurrent
resends; an uncertain result requires investigation rather than an automatic
retry. See [draft workflows](workflows.md#draft-edit-forward-and-review).

## Can I continue editing a draft in Thunderbird?

`save_draft_to_thunderbird` saves an unsent draft into the same account's IMAP
Drafts folder. Its local snapshot becomes send-locked. After editing in
Thunderbird, explicit reconciliation imports the current server version for
review and checked updates. Sending a handed-off native draft remains in
Thunderbird. Local Folders and cross-account draft destinations are unsupported.

## Does it support Gmail, Outlook and multiple accounts?

Configured Thunderbird IMAP accounts can use the standard mail path. Native
Gmail API and Microsoft Graph adapters offer provider-specific searches and
permissions, with separate credential namespaces. Bring your own OAuth app;
provider consent, tenant policy and app verification still apply. Select the
Thunderbird account ID for each operation. Native adapter tests use mocked
provider contracts, so provider authentication/delivery is not claimed verified
for every account. See [provider enrollment](workflows.md#gmail-api-graph-and-interactive-enrollment).

## Can I reuse an email reference in another coding session?

Yes. Local `thunderbird://message/...` references can be pasted into another
project or Terminalman conversation using the same index. They survive ordinary
reindexing and folder changes. IMAP references contain account, endpoint,
folder, UIDVALIDITY and UID; search again after a move or folder replacement.
References are identifiers, not public links or permission to access mail.

## Why does a folder list more or fewer messages than Thunderbird shows?

Run `tbmail folders`: for each folder it prints what was indexed, what the
folder's file holds and what Thunderbird lists.

- **Mail you deleted or moved in Thunderbird**, on an IMAP account, stays in
  the folder's local file until the folder is compacted. For IMAP folders kept
  as mbox the index reads Thunderbird's own list of the folder (its summary
  file) and leaves such mail out; `tbmail folders` counts it as "not indexed:
  deleted in Thunderbird". Two cases remain. Mail the list does not prove
  deleted stays indexed and is counted as not accounted for: typically the
  newest messages of a folder, deleted before anything newer arrived, while
  Thunderbird has not yet saved its list. And a folder whose summary cannot be
  used is indexed with everything its file holds: compact it in Thunderbird
  (right-click > Compact), then run `tbmail reindex`; a search says when its
  results come from such a folder.
- **Mail Thunderbird has not downloaded** for offline use is not in the file.
  In those IMAP folders it is listed by its headers: you find it by sender,
  recipients, subject and date, the result is marked "Headers only", and its
  text is not searchable until Thunderbird downloads it. `tbmail search --live`
  searches the server.
- **A deletion made a moment ago** may still show: Thunderbird saves its list
  some time after a change, and immediately when it exits.

The [README](../README.md#when-a-folders-count-does-not-match-thunderbird)
has the rules and the limits. Other reasons for a different count:

- **Fewer rows than messages in a search**: a search with words returns one
  result per conversation and says how many messages that folds; add
  `--all-messages` (`deduplicate_threads=false`). A listing without search
  words, such as `tbmail search --folder INBOX`, shows every message.
- **Messages from another folder**: the folder filter is a substring, so
  `INBOX` also matches another account's Inbox and subfolders. The search
  prints the folders it matched; use the full name from `tbmail folders`.
- **A message is missing**: `tbmail reindex` and `tbmail folders` count every
  message that was not indexed, with the reason, and locate one that could not
  be parsed.

## Does local indexing support Thunderbird Maildir storage?

Yes. It reads downloaded mbox and Maildir mail beneath the selected profile's
mail directories. Maildir indexing handles `cur`/`new` files incrementally and
ignores `tmp`; it does not rename or change files in Thunderbird's store. Live
IMAP and native provider search are available when a message is not downloaded.

## Can it manage contacts, calendars, tasks and Thunderbird settings?

Calendar reads and invitation replies are built in. `list_calendars`,
`list_events` and `get_event` read Thunderbird's local calendar stores, so a
network calendar is only as current as Thunderbird's last sync.
`draft_invitation_reply` prepares a reviewable reply to an emailed invitation's
organizer; it does not change your own calendar. `create_event` creates one
event, optionally with attendees, on a writable CalDAV calendar that Thunderbird
syncs, after a preview and explicit confirmation. With attendees the calendar
server may email them as soon as it is written, so attendees are accepted only
when `send_draft` is permitted too. Its password is stored with
`tbmail password-set --protocol caldav --calendar CALENDAR_ID`, or copied once
from Thunderbird's saved passwords with
`tbmail password-import --from-thunderbird --calendar CALENDAR_ID` (Linux). Whether the
server emails the attendees depends on the server and is reported only when
the server says so; `invite_by_mail` instead prepares an invitation draft that
only `send_draft` sends. Real-server use so far is one accepted write to a SOGo
calendar; attendee notification is unconfirmed. See the
[workflow guide](workflows.md#calendars-and-invitations).

Changing or deleting events, tasks, contacts, filters and settings use the optional
[native companion integration](native-integration.md).
That separately maintained add-on/broker runs in its own environment and uses
the MCP name `thunderbird-native`. The helper pins its source, preserves this
project's `thunderbird` entry and defaults to native read-only tools. Native
desktop behavior has a different verification scope from our mail tools.

## How does it compare with other email MCP servers?

Its main combination is local mail and document retrieval, reusable references,
reviewable outgoing mail, multiple transports and a terminal interface.
The [comparison](comparison.md) reviews the Thunderbird MCP servers at their
releases of 16 December 2026, with pinned source links, and says where each one
is the better choice. The [implementation record](implementation-status.md)
tracks what this project has verified. One
[head-to-head search benchmark](benchmark.md) against the TKasperczyk add-on has
been run twice on synthetic mail, before and after this project changed its
search in response to the first run. On the query types both tools support the
second run is a tie; this project is ahead where the add-on has no feature
(attachment text, typos, paraphrases) and the add-on is faster than this
project's default mode. The second run is not a blind test, and it does not
establish either as the most accurate, fastest or “best” MCP. The
smaller synthetic benchmark in the README is a regression test.

## Is this the same project as U-C4N/Thunderbird-MCP?

No. This repository is **simonjamescarroll/thunderbirdmcp**, importing
`thunderbird_mcp`. U-C4N's native bridge imports `tbmcp` and is an optional
companion. Both use the distribution name `thunderbird-mcp`; follow the explicit
GitHub checkout/release instructions and keep their environments separate.
Neither project is implied to be an official Mozilla or AI-client product.

## What does it cost, and where can I report a problem?

The source is available under [MIT](../LICENSE). Your mail provider, hosting or
AI model account can have its own charges. Report reproducible issues through
the [GitHub issue forms](https://github.com/simonjamescarroll/thunderbirdmcp/issues/new/choose),
using synthetic examples and sanitized errors. Never attach private mailbox
databases, tokens, client configuration or real mail to a public issue.
