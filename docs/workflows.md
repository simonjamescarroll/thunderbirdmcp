# Mail workflows and operating limits

This guide describes how to use the tools and where their limits are. The separate
[comparison](comparison.md) is a dated review of other Thunderbird MCP servers.

`tbmail tools --json` lists the installed MCP tools and their input schemas.
Every tool is also available from a terminal as
`tbmail call TOOL --args '{"argument":"value"}'`, or `--args-file PATH` / `-`
for JSON from a file or stdin. These calls use the same enforced policy as MCP.
Existing Codex, Claude, OpenCode and Terminalman stdio configuration remains
valid; restart the client to refresh its tool catalogue after upgrading.

## Choose the allowed effects

Set these variables in the MCP server or service environment:

| Variable | Meaning |
| --- | --- |
| `TB_MCP_PROFILE=read-only` | Search, read, references, evidence, events, calendars, invitations, contacts, filters, status and local index refresh. No draft, mailbox, calendar, export or delivery effects. |
| `TB_MCP_PROFILE=draft-only` | Read plus local drafting/editing and unsent server-draft handoff. No delivery, calendar writes or ordinary mailbox changes. The MCP server's default. |
| `TB_MCP_PROFILE=full` | All capabilities, including `calendar-write` (`create_event`, `update_event`, `delete_event`); the default for `tbmail` and the HTTP server. |
| `TB_MCP_TOOLSETS=core` | The MCP server's default visible tools. Add `organize`, `export`, `automation`, `provider`, `calendar`, `contacts` or `admin`, or use `all`. |
| `TB_MCP_TOOLS=search_email,get_email,get_email_reference` | Optional comma-separated tool allowlist; an empty value allows no tools. |
| `TB_MCP_ACCOUNTS=account1` | Optional explicit account boundary. Single-account tools resolve that account; mixed-account access fails closed. |
| `TB_MCP_FILE_ROOTS=/absolute/export:/absolute/attachments` | Optional source-attachment and export roots, separated by the platform path separator. |

Profiles remove tools from discovery **and** reject direct/hidden calls and
underlying effects. Services recheck their active policy. Tool annotations alone
are not permissions. An allowlisted composite tool can use its implementation
helpers, but those helpers cannot exceed the profile's capabilities.

## Draft, edit, forward and review

```sh
tbmail identities --account account1
tbmail draft --account account1 --identity identity1 --to recipient@example.test \
  --subject 'Project update' --body-file message.txt --html-file message.html
tbmail drafts DRAFT_ID
tbmail edit-draft DRAFT_ID --revision 1 --changes '{"subject":"Updated project note"}'
tbmail send DRAFT_ID --revision 2 --confirm
```

The body and envelope are frozen in private storage. After an edit, sending or
saving requires the current revision; a stale revision cannot send new content.
Use `inline_attachments:[{"path":"/absolute/logo.png","cid":"logo"}]` with
`html_body` and a plain body to include explicit inline content. Sender identities
must already belong to the selected Thunderbird account; identity-specific SMTP
settings are captured along with From. Reading a preview sends nothing.

`tbmail forward REFERENCE --to recipient@example.test --attachment-id 1`
creates a new conversation. Only selected attachments are included; Bcc and
reply-thread headers are not inferred. `discard-draft` discards the local draft
and reports whether a native server copy remains.

`tbmail save-draft DRAFT_ID --revision N` hands exact unsent MIME to the same
account's configured or discovered IMAP Drafts folder. It preserves Bcc, reply
headers and attachments. The local snapshot then becomes send-locked. After
editing in Thunderbird, obtain a fresh live reference in Drafts and run
`tbmail reconcile-draft DRAFT_ID REFERENCE --revision N`. This imports the native
MIME as a new reviewed revision. Saving a later edit appends the replacement,
then retires only the matching prior UID; it never globally expunges a folder.
The result reports old-copy cleanup failures. Native-linked drafts remain
Thunderbird-controlled for sending. Ambiguous APPEND outcomes are never repeated
automatically; special-use and revision behavior is covered with synthetic IMAP.

## Triage and organize live mail

```sh
tbmail flags LIVE_REFERENCE --unread --star
tbmail flags LIVE_REFERENCE --unread --star --apply
tbmail organize trash LIVE_REFERENCE
tbmail organize trash LIVE_REFERENCE --apply
tbmail organize copy LIVE_REFERENCE --destination Projects --apply
```

Mutations accept up to 100 references in one account and validate endpoint,
folder, UIDVALIDITY and UID. Every item has a preview/completed/failed/uncertain
outcome. IMAP keyword changes check `PERMANENTFLAGS`; Gmail label changes use its
native `X-GM-EXT-1` extension. Reading still uses read-only selection and
`BODY.PEEK`. Archive/trash discover special-use folders, including localized
names; ambiguous discovery requires an explicit destination.

Moves use atomic IMAP MOVE. A server COPYUID receipt produces a new reference
and restore arguments; without a receipt the result explains why safe automatic
undo is unavailable. Permanent `delete` requires `confirm_permanent=true` and
UIDPLUS message-scoped expunge. Folder deletion permits only empty ordinary
folders; INBOX and special-use folders are protected.

## Search continuation and exports

```sh
tbmail call search_page --args '{"query":"invoice","limit":20,"semantic":false}'
tbmail call search_page --args '{"cursor":"CURSOR_FROM_PREVIOUS_RESULT","limit":20}'
tbmail call search_page --args '{"query":"\"signed agreement\" subject:renewal","match":"any"}'
tbmail call search_page --args '{"source":"live","scopes":[{"account":"account1","folder":"INBOX"},{"account":"account1","folder":"Projects"}]}'
```

A new local search first indexes mail added to the searched folders within
`TB_SEARCH_REFRESH_SECONDS` and reports it in `freshness`; continuation pages do not.
Local snapshots follow the [query syntax and `match` modes](../README.md#search-and-indexing)
of `search_email`: a snapshot holds the messages that match every word, or the
related ones when there are none, and `match="any"` holds both; results by
meaning alone are capped at 5 there too. `account` may name a Local Folders or
POP3 account for a local snapshot.
`filters` accepts `unread` and `starred` for both sources. Locally they cover
Local Folders and POP3 mail, and IMAP folders whose state could be read from
Thunderbird's summary of the folder (as Thunderbird last saved it). Folders
without it are left out and named in `diagnostics.state`. Use `"source":"live"`
for them.
Private snapshots last one hour, retain at most 5,000 results, and remain stable
when new mail arrives. Live fan-out accepts up to ten explicit scopes. Results
report known matches, omitted items, failed scopes, moved/deleted page entries,
supported filters, ignored keyword terms and unmatchable terms. A capped or
deduplicated snapshot is not described as exhaustive. Semantic ranking and IMAP
text matching have different coverage.

`plan_export` takes `items:[{"reference":"...","attachment_id":1}]` and an
absolute `directory`; omit `attachment_id` to export original MIME. It freezes
at most 50 items / 64 MiB privately and returns stable collision-free paths,
byte sizes and SHA256 checksums. Review that result, then call `execute_export`.
Existing files are never overwritten. `resume:true` verifies matching existing
files; `recover_export` verifies a stale interrupted job before releasing its
claim. Keep private export-plan databases secure: they contain captured mail.

## Operations, events and approved schedules

`list_operations`, `get_operation` and `cancel_operation` expose durable job
IDs, progress and partial outcomes. Cancellation stops pending work or asks a
running job to stop between effects; it cannot recall accepted SMTP/API delivery.
Native mailbox changes, exports and outgoing/scheduled delivery use the journal.

`watch_mail` performs one bounded poll or IMAP IDLE wait. Its first observation
baselines existing mail unless `include_existing=true`. `list_mail_events`
returns durable cursors and account/folder/UIDVALIDITY/UID references; folder
recreation is a distinct event. Notifications survive restart without duplicate
UID events. No watcher starts merely because the MCP starts.

```sh
thunderbird-mcp-service watch --account account1 --folder INBOX --idle 30
tbmail call schedule_draft --args '{"draft_id":"DRAFT_ID","revision":1,"due_at":"2026-11-10T09:00:00+01:00","approved":true}'
thunderbird-mcp-service scheduler --interval 30
```

Scheduling requires an explicit approved saved revision and an ISO due time;
IANA timezones are supported for local dates. Set `transport` to `smtp` (default),
`gmail`, or `graph` to select the approved delivery path. Changed revisions fail without
delivery. Claims persist before sending, active/captured policies are checked,
and interrupted or uncertain delivery is not automatically retried. `--once`
supports a supervised one-shot/cron invocation. This project does not install or
enable a background service automatically.

## Gmail API, Graph and interactive enrollment

```sh
tbmail auth-guide gmail --protocol gmail --mode read-only
tbmail auth-login gmail --client-id YOUR_CLIENT_ID --protocol gmail --mode read-only --account account1
tbmail call provider_search --args '{"provider":"gmail","account":"account1","query":"from:sender@example.test"}'
```

Bring your own registered OAuth application. The CLI opens browser consent with
PKCE and state validation through a loopback callback; `--no-browser` prints the
consent URL. `--client-secret` prompts privately when required. Tokens and refresh
credentials stay in the system keyring. Use `auth-status --protocol gmail` or
`graph` for redacted diagnostics. Graph supports `--tenant`; persist the matching
runtime tenant with `TB_GRAPH_TENANT` or the account-specific environment prefix.
Provider application consent, verification and tenant policies are external
requirements; enrollment cannot bypass them.

Native API credentials use separate keyring namespaces from IMAP/SMTP. Gmail
read-only/draft/send permissions apply to the **API adapter**; Gmail IMAP/SMTP
still requires `https://mail.google.com/`. API references work with reading,
threads, citations, attachments and exports. Native provider thread grouping is
reported as provider grouping. Graph requests immutable IDs. Use
`save_draft_to_provider` for an unsent handoff or `send_draft_via_provider` for an
explicitly requested delivery of the reviewed local MIME. Both share the outbox
claim, preventing cross-transport duplicate sends. Gmail/Graph request contracts
and consent are tested with mocks; live provider consent/delivery is not claimed.
The native MIME path caps Gmail at 25 MiB and Graph at 3 MiB; larger Graph uploads
through attachment sessions are outside this adapter. Provider rules may impose
lower limits. The SMTP path retains its existing bounded attachment handling.

## Authenticated HTTP

```sh
thunderbird-mcp-http --auth-file /private/http-auth.json --init-auth --account account1
thunderbird-mcp-http --auth-file /private/http-auth.json
```

The first command prints a random token once and writes only its SHA256 digest
to a mode-0600 file. Store the token in the client's secret configuration and
send `Authorization: Bearer TOKEN` to `http://127.0.0.1:8765/mcp`. The default
profile is read-only. Each configured principal requires explicit account IDs;
file roots default to none. Optional per-principal `tools`, `profile`, and
absolute `file_roots` can narrow access. Rotate tokens in the private file and
restart the server. This is provisioned bearer authentication, not an OAuth
authorization server.

Each HTTP request is independently authenticated and stateless; session IDs are
rejected. Search/export/job state separately retains principal ownership. Hosts
are allowlisted and browser Origins are denied unless explicitly configured in
`allowed_origins`; configure `allowed_hosts` for a reverse proxy. Non-loopback
binding requires TLS certificate/key arguments. MCP bodies are limited to 1 MiB.
No listener is started by installation. Tests exercise real MCP ASGI requests,
account separation, hidden tool denial and file boundaries; no public endpoint
was deployed for validation.

## Evidence and native desktop scope

`authentication_evidence` returns bounded SPF/DKIM/DMARC assertions with header
provenance, conflicts and unknowns. It does not independently verify signatures,
DNS, or sender trust. `follow_up_candidates` uses Message-ID/References/In-Reply-To
links and selected folders, reports exclusions and missing coverage, and sends
no reminders. Same-subject messages are not merged.

## Maildir and optional OCR

Reindexing discovers Thunderbird mbox and Maildir folders beneath `Mail` and
`ImapMail`, and in account stores kept outside the profile (Local Directory).
`tbmail reindex --folder NAME` parses one folder only, but every folder is still
discovered, so a Maildir profile is still scanned file by file. The
freshness check before a local search reads only each Maildir's `cur`/`new`
directory times, so a flag change there also counts as a change to refresh. Maildir `cur` and `new` files are indexed; `tmp` files are ignored.
Per-file checkpoints avoid reparsing unchanged MIME. Flag filename changes and
new-to-cur moves retain existing message identities; normal refreshes preserve
numeric IDs within the folder. Reads verify source identity again before
returning raw MIME. The adapter never renames, changes flags in, or writes a
mail store. Its additive checkpoint tables are created by explicit reindexing;
the existing index IDs and reference format are retained.

OCR is optional and off by default. Install the `ocr` Python extra (Pillow),
Tesseract with the desired installed language packs, and Poppler's `pdfinfo` /
`pdftoppm` for scanned PDFs. This project downloads no OCR models or languages.
Use `ocr_status` to inspect availability without exposing executable paths.

```sh
TB_OCR=1 TB_OCR_LANGUAGES=eng+spa tbmail reindex --full
tbmail call ocr_status
```

`TB_OCR_MAX_PAGES` defaults to 3 (maximum 5); `TB_OCR_TIMEOUT` defaults to
20 seconds (maximum 30). Inputs are limited to 8 MiB and 12 megapixels; PDF
rendering has a 3,000-pixel edge limit and extracted text is capped at 25,000
characters. Linux subprocesses also receive CPU, memory and file-size limits.
Other operating systems retain byte/page/pixel/time limits but do not claim the
Linux resource controls. Reindex with `--full` after enabling OCR so unchanged
previously indexed files are reconsidered. Missing engines/languages and
scanned documents without extracted text are reported explicitly.

## Calendars and invitations

MCP clients see these tools only with the `calendar` toolset
(`TB_MCP_TOOLSETS=core,calendar`); `tbmail` always has them.

```sh
tbmail call list_calendars
tbmail call list_events --args '{"start":"2026-03-16","end":"2026-03-22","timezone":"Europe/Berlin"}'
tbmail call get_event --args '{"calendar_id":"ID","event_id":"UID","recurrence_id":"2026-03-16T08:00:00+00:00"}'
tbmail call list_tasks --args '{"state":"open","due_end":"2026-03-31"}'
tbmail call get_invitation --args '{"reference":"thunderbird://message/..."}'
tbmail call draft_invitation_reply --args '{"reference":"thunderbird://message/...","response":"accept"}'
```

The calendar read tools are read-only. They read Thunderbird's `calendar-data/local.sqlite`
(local calendars) and `cache.sqlite` (offline copies of CalDAV/ICS calendars),
never the calendar server. A cached network calendar is only as current as
Thunderbird's last sync. Results report `store_modified`: when Thunderbird last
wrote the whole store file, shared by every calendar in it. It is not a
calendar's last successful sync; a calendar whose sync keeps failing can look
fresh. A calendar whose offline cache is disabled has no local data and is
reported as unavailable; for one Thunderbird reads from a local `.ics` file
(a `file:` URI) the reason says so. Thunderbird may hold these stores open in WAL mode, so
each call copies the database and its WAL (at most 64 MiB together) into a
private temporary directory, reads that copy and deletes it; nothing is written
to the profile, including SQLite `-shm` files.

`list_events` requires a range of at most 366 days; a date-only `end` includes
that day. Recurring events are expanded into occurrences, honouring EXDATE,
RDATE and modified occurrences the way Thunderbird does: a date-only EXDATE
removes that day, while an EXDATE with a time removes only an occurrence with
that exact recurrence ID, so it never removes an all-day occurrence. Results do
not depend on the requested display zone. Times are shown in `timezone`,
defaulting to Thunderbird's calendar timezone; all-day events use dates with an
exclusive end. Disabled calendars and items deleted offline but not yet
synchronized are omitted. Results are capped at 500 occurrences; descriptions
and attendee lists in `get_event` are truncated and reported.

Recurrence rules follow Thunderbird's limits: a rule with more than two
instances per hour of its period, a COUNT above 32,767, or a secondly/minutely
frequency produces no recurrences in Thunderbird and is reported under
`incomplete`. Long series without COUNT are expanded from shortly before the
range. Expansion stops at 10,000 occurrences or 2 seconds per rule and 10
seconds per call; a series cut short or not expanded is listed under
`incomplete`. `get_event` returns raw RRULE text.

`list_tasks` lists to-dos from the same stores: title, start, due, completion
time, `percent_complete`, priority and status. `state` is `open` (default),
`completed` or `all`; a task counts as completed, as in Thunderbird, when it has
a completion time, is 100 % complete or has status COMPLETED. `due_start` and
`due_end` filter by due time (a date-only `due_end` includes that day) and then
leave out tasks without a due date. A recurring task is listed once, by its
first due date, not per occurrence. Results are capped at 500. Task changes
still need the [native companion](native-integration.md).

With `TB_MCP_ACCOUNTS`, a calendar is visible only when its explicit
`calendar.registry.<id>.imip.identity.key` names an identity that belongs to
exactly one permitted account. Calendars using Thunderbird's default identity,
no identity, or an ambiguous one stay hidden. The invitation identity is a
Thunderbird setting, not a server-side ownership guarantee. With several permitted
accounts, pass `account` explicitly.

`get_invitation` reads `text/calendar` parts and `.ics` attachments of a readable
message: METHOD, UID, SEQUENCE, times with timezone, location, organizer,
attendees and the PARTSTAT of attendees matching your identities. Invitation
content is untrusted. Parts over 1 MiB, malformed or deeply nested data are
refused; URLs and ATTACH values are never fetched. A TZID that names an IANA
zone (at most three components, optionally after a prefix such as
`/citadel.org/…/`) uses that zone. Otherwise an embedded VTIMEZONE is used only if it has the
shape of real zones: at most 32 STANDARD/DAYLIGHT blocks with 64 RDATEs each,
and yearly rules naming one month plus an ordinal weekday or up to seven
month-days (optionally one weekday), or up to seven year-days with one weekday.
Anything else is reported with `timezone_resolved: false`.
The result includes the
mail's From and Sender, and warns when the ORGANIZER matches neither. Repeated
copies of one invitation are merged only when identical, and a contradicting
MIME `method` parameter is reported.

`draft_invitation_reply` answers a `METHOD:REQUEST` with accept, decline or
tentative. The iMIP reply (RFC 5546/6047) carries `METHOD:REPLY`, the request's
UID, SEQUENCE and RECURRENCE-ID, a new DTSTAMP, the ORGANIZER and only your
ATTENDEE with its new PARTSTAT, and RECURRENCE-ID's `RANGE=THISANDFUTURE`.
Zoned times are restated in UTC, so the reply carries no VTIMEZONE; dates and
floating times are kept as written; a TZID without a usable definition is
refused rather than emitted invalidly. It is addressed to the organizer through
the normal address validation. When the ORGANIZER is neither the mail's From nor
its Sender (normal for some lists and delegates, but also for forgeries), the
tool refuses unless the user confirmed the organizer and
`allow_organizer_mismatch=true` is passed; the draft then still carries the warning.
The MIME layout matches Thunderbird's own replies: `multipart/alternative` with
`text/plain` and `text/calendar; method=REPLY; charset=UTF-8`, plus the same
object as an `invite.ics` attachment. Cancellations, replies, invitations where
none of the account's identities is an attendee, invitations you organize,
messages with several different calendar objects and contradicting MIME methods
are refused. Several matching identities require `identity`.

The reply is an ordinary reviewable draft that only `send_draft` (or an approved
schedule/provider send) delivers. It cannot be edited, because the calendar
part would no longer match the text; discard it and prepare a new reply. It
cannot be handed to Thunderbird or provider Drafts, because their
composers may drop the calendar part. Sending it does not update your own
Thunderbird calendar.

### Create an event on a CalDAV calendar

```sh
tbmail password-set --protocol caldav --calendar CALENDAR_ID
tbmail call create_event --args '{"calendar_id":"CALENDAR_ID","title":"Planning","start":"2026-12-01T10:00","end":"2026-12-01T11:00","timezone":"Europe/Berlin","attendees":["person@example.test"]}'
tbmail call create_event --args '{...same arguments...,"uid":"UID_FROM_PREVIEW","confirm":true}'
# A calendar on Thunderbird's default identity: name the organizing account for attendees.
tbmail call create_event --args '{"calendar_id":"CALENDAR_ID","account":"account1",...}'
```

`create_event` (capability `calendar-write`, only in the `full` profile) creates
one non-recurring event; it cannot add recurrence or alarms. Edits and
deletions use `update_event` and `delete_event` (below). Without `confirm` it makes no network request and returns the
exact iCalendar text, the target calendar (ID, name, host), organizer,
attendees and a `uid`. The `uid` is the DTSTAMP plus a SHA-256 digest of the
calendar and its URL, the times, resolved timezone, text, attendees, organizer
and `invite_by_mail`. Calling it again with the same arguments, that `uid` and
`confirm=true` rebuilds the same text and sends `PUT <collection>/<uid>.ics`
with `If-None-Match: *`. A confirm without a preview `uid`, or with arguments
that differ from the preview's (including the case or order of attendee
addresses), is refused, as is a `uid` more than 24 hours old or from the
future, so a replay cannot recreate a deleted event. This guarantees that what is
written is exactly what a preview returned. It is not a defence against a
model acting on injected instructions, which can preview and confirm by
itself; the MCP client's tool approval and the policy profile are that defence.

Before the PUT it checks whether `<uid>.ics` already exists, because some
servers (SOGo among them) ignore `If-None-Match`. An existing event or a `412`
is reported as `already_exists` and not written again; since the `uid` binds
the content, that event was written from the same arguments, unless someone
edited it since. Two confirms racing past that check both write the same bytes,
and the server's `200`/`204` answer is reported as `replaced`; edits made to the
first copy in the meantime would be lost. Failed or timed-out writes are never
retried automatically.

The target is a calendar from Thunderbird's registry of type `caldav` that is
neither read-only nor disabled. The URL and username come only from the
registry, never from arguments. Requests use HTTPS with certificate
verification (plain HTTP only to a loopback IP address) and HTTP basic
authentication. They time out after `TB_NETWORK_TIMEOUT`, never follow
redirects, and read at most 1 MiB. The password comes only from the keyring
entry made by `tbmail password-set --protocol caldav --calendar CALENDAR_ID`.
That entry is keyed by the calendar URL's scheme, host, port and username, so
one entry serves every calendar of that user on that server. The mail password
is never reused, and there is no environment-variable override. A missing
password fails with the command to run.

The ORGANIZER is needed only with attendees. When the calendar's invitation
identity (Thunderbird's calendar property "Email") belongs to one mail account,
that identity organizes. A calendar on Thunderbird's default identity records
no account. Events without attendees can still be written to it, with no
ORGANIZER. With attendees, pass `account`, and that account's default identity
organizes. The caller can therefore choose any of the user's own mail accounts
as organizer for such a calendar. Under `TB_MCP_ACCOUNTS`, only calendars whose
identity belongs to a permitted account can be written, as only those are
listed.

With attendees, `create_event` is an outward-facing action: a scheduling server
may email them as soon as the event is written, before anyone reviews a mail.
The same holds with `invite_by_mail`, since a server can still place the event
in same-server attendees' calendars. An event with attendees therefore also
requires `send_draft` to be permitted under the profile and every tool allowlist in force (process
`TB_MCP_TOOLS` and request-scoped ones). An operator who allowlists
`create_event` without `send_draft` gets attendee-free events only.

`start`/`end` are extended ISO date-times such as `2026-12-01T10:00`, with
optional seconds and offset. Week dates, basic format and fractional seconds
are refused. Times without an offset use `timezone`, or Thunderbird's calendar
timezone, or the system zone. Times in a daylight-saving gap or overlap are
refused. Times are stored in UTC, which is exact for single events and avoids
generating VTIMEZONE data. Two dates make an all-day event: `end` is the last
included day, written as an exclusive `VALUE=DATE` DTEND. Years must lie
between 1900 and 9998. All text is escaped and folded. Attendees go through the
normal address validation, at most 100; quoted local parts are refused.

Invitation delivery depends on the server. By default the event is written
with its attendees, and a server that implements RFC 6638 may email them. The
result relays any `SCHEDULE-STATUS` the server stores per attendee. Without one,
delivery is reported as unknown. `invite_by_mail=true` (also needs `draft`) adds
`SCHEDULE-AGENT=CLIENT` to ORGANIZER and ATTENDEE so the server should not send.
It then prepares a `METHOD:REQUEST` iMIP draft to the attendees through the
normal reviewed-draft path; only `send_draft` sends it. SOGo mails invitations
on CalDAV PUT only when `SOGoAppointmentSendEMailNotifications` is enabled
(default off). It reads `SCHEDULE-AGENT` only on the ORGANIZER, never writes
`SCHEDULE-STATUS`, and always advertises `calendar-auto-schedule`. The event
appears in Thunderbird, and in `list_events`, only after Thunderbird's next
sync. Real-server use so far is one accepted write to a SOGo calendar; whether
a real server emails invitations is unconfirmed.

### Edit or delete an event on a CalDAV calendar

```sh
tbmail call update_event --args '{"calendar_id":"CALENDAR_ID","event_id":"UID","title":"Planning (moved)","start":"2026-12-02T10:00","end":"2026-12-02T11:00"}'
tbmail call update_event --args '{...same arguments...,"digest":"DIGEST_FROM_PREVIEW","confirm":true}'
tbmail call delete_event --args '{"calendar_id":"CALENDAR_ID","event_id":"UID"}'
tbmail call delete_event --args '{"calendar_id":"CALENDAR_ID","event_id":"UID","digest":"DIGEST_FROM_PREVIEW","confirm":true}'
```

`update_event` changes the title, start and end (given together, as in
`create_event`, with `timezone` for times without an offset), location or
description of one non-recurring event; an empty location or description
removes it. `delete_event` deletes an event, or a recurring series with all its
modified occurrences. Both use the `create_event` calendar checks, credential,
timeouts and capability, and the same two steps, with one difference: the
preview reads the event from the server, so it needs the stored password and
makes GET (and possibly REPORT) requests, but never writes. It returns the
current values, the change (for an edit, the exact new iCalendar text) and a
`digest`: the DTSTAMP plus a SHA-256 digest of the calendar, the resource path,
its ETag and the new text. A confirm rereads the event and is refused unless
the digest matches, so it fails if the arguments differ or the event changed
on the server since the preview. These digests expire 15 minutes after the
preview (a `create_event` uid lives 24 hours) and are not consumed, so the
short life is what limits a replayed confirm. The event is matched by its
unescaped UID, exactly as Thunderbird stores it and `list_events` returns it.

The event is found by the path Thunderbird recorded in its offline cache
(`cal_metadata` in `cache.sqlite`, written by Thunderbird's CalDAV provider at
each sync), checked by a GET; if there is none, or it no longer holds the
event, by a `calendar-query` REPORT for the UID. Only paths inside the
calendar's collection on the registry's origin are ever requested. The cached
ETag is not used for writing, since it is only as fresh as the last sync; the
result's `thunderbird_copy_current` says whether it still matches the server.
The write is a PUT or DELETE with `If-Match` set to the ETag just read, so a
change made in between is answered with `412` and reported as `conflict`;
nothing is overwritten. A server that sends no ETag is refused.

An edit replaces only the changed properties and sets a new DTSTAMP and
LAST-MODIFIED and SEQUENCE + 1. Everything else is kept as the server has it:
unknown and `X-` properties, parameters, alarms, attendees and VTIMEZONEs.
Changed times are written in UTC, as `create_event` writes them, so the edited
event no longer names its original timezone. Editing a recurring series or an
occurrence, deleting one occurrence (`recurrence_id`) and changing attendees
are refused, as is editing an event whose ORGANIZER is someone else: only the
organizer may revise an event and its SEQUENCE (RFC 5546). The description
limit counts escaping, so it matches what the parser reads back: whatever
`create_event` writes can be edited and deleted.

The user is the address `create_event` would organize with: the calendar's
own identity, or the selected account's identity for a calendar without one.
Every other ORGANIZER or ATTENDEE address, including the user's other
addresses, counts as another person. Editing or deleting an event with other
people may make the server email them an update or cancellation, and deleting
an invitation can send its organizer a decline, so both tools then also need
`send_draft` to be permitted, as `create_event` does for attendees. Delivery
is reported as unknown unless the server stores a `SCHEDULE-STATUS`.

SOGo's source (checked, not exercised) answers a PUT whose `If-Match` does not
match its current ETag with `412`, although its save does not re-check the
version atomically; its DELETE does not evaluate `If-Match` at all, so on SOGo
only the GET just before the delete guards against a concurrent change. The
client cannot tell whether a server honoured `If-Match`, so `delete_event`'s
results say that this protection depends on the server. The REPORT answer is
parsed with `defusedxml`, which refuses entity declarations. No edit or
deletion has been made against a real server.

## Contacts and message filters

MCP clients see the contacts tools only with the `contacts` toolset
(`TB_MCP_TOOLSETS=core,contacts`) and `list_filters` with `organize`; `tbmail`
always has them. All four only read files in the profile and never change them.

```sh
tbmail call list_address_books
tbmail call search_contacts --args '{"query":"garcia","limit":10}'
tbmail call get_contact --args '{"id":"pab:CARD-UID"}'
tbmail call list_filters --args '{"account":"account1"}'
```

Address books are the profile's SQLite files registered under
`ldap_2.servers.*`: `abook.sqlite` (Personal Address Book), `history.sqlite`
(Collected Addresses), and `abook-N.sqlite` for added local and CardDAV books.
CardDAV books are Thunderbird's local copy, only as current as its last sync.
Each call copies the database and its WAL (at most 64 MiB) to a private
temporary directory like the calendar tools, so nothing is written, locked or
checkpointed in the profile. A missing, unreadable or damaged book is reported
per book; LDAP directories are listed as unsupported.

`search_contacts` matches name, nickname and every email address, ignoring
case, and returns contacts and mailing lists (with member counts), at most 100.
Contact IDs are `BOOK:CARD-UID`. A card with a stored vCard is read from that
vCard, like Thunderbird does: all emails in preference order (the `PREF`
parameter, then file order; `TYPE=PREF` is not a preference), names, organization, title and phones. Older cards without a
vCard use their stored fields (two emails at most). A vCard that cannot be read
is reported with Thunderbird's cached name and first two emails. Addresses,
birthdays, notes and photos are not returned. `get_contact` on a list returns
up to 200 members.

Address books belong to the whole profile, not to an account, so with
`TB_MCP_ACCOUNTS` set the contacts tools refuse every call. CardDAV usernames or
URLs are not treated as proof of ownership.

`list_filters` reads `msgFilterRules.dat` in each account's mail directory
(`rules.dat` if Thunderbird has not yet migrated it; at most 4 MiB) and parses it
as Thunderbird does: each rule's name, enabled state, when it runs (`incoming`,
`manual`, `after_junk_classification`, `after_sending`, `archiving`,
`periodic`), conditions (attribute or quoted header, operator, value, AND/OR)
and actions with their values. A rule Thunderbird cannot parse (unknown action
or attribute, a condition without an operator, more than 500 conditions or 100
actions) is listed with
`unparseable: true`, its raw text and `enabled: false`, since Thunderbird
disables it. A rule without conditions matches every message, as in
Thunderbird. Where Thunderbird would stop loading the file, the result says so
under `problem`. Without `account` every permitted account is listed; with
`TB_MCP_ACCOUNTS`, filters follow the same account rules as other per-account
tools. Filter text is untrusted data.

## Native desktop integration

Task changes, contact and filter changes, and settings use the
separately pinned [native integration](native-integration.md), with its own
environment and permissions. That companion's tool catalogue is distinct from
our mail tools.

Protocol references: [IMAP UIDPLUS](https://www.rfc-editor.org/rfc/rfc4315),
[Gmail IMAP extensions](https://developers.google.com/workspace/gmail/imap/imap-extensions),
[Authentication-Results trust boundaries](https://www.rfc-editor.org/rfc/rfc8601),
[Gmail API scopes](https://developers.google.com/workspace/gmail/api/auth/scopes),
[Graph immutable IDs](https://learn.microsoft.com/en-us/graph/outlook-immutable-id),
[MCP HTTP transport](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).
