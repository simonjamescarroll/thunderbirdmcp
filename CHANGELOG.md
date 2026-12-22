# Changelog

## 0.8.1 — 2026-12-22

### Fixed

- **A locked keyring no longer makes the web app restart without end.** Every
  failed start could leak a file descriptor in `gnome-keyring-daemon`, which
  after about a thousand of them filled the system log. The systemd unit now
  waits 30 seconds between starts and stops after 100 in a day, and the web app
  says that the keyring is locked instead of printing a traceback. Copy the
  updated `systemd/mail-search.service` to install it.

## 0.8.0 — 2026-12-21

Mail deleted in Thunderbird leaves the search without compacting the folder,
read and starred filters work for IMAP, and mail Thunderbird has not downloaded
is found by its headers: for IMAP folders kept as mbox the index now reads
Thunderbird's own list of each folder.

### Added

- **Thunderbird's folder summaries are read** (#12). An IMAP account's mail file
  keeps mail deleted or moved in Thunderbird, unmarked, until the folder is
  compacted, says "read" for every message, and holds nothing of mail that was
  not downloaded. The summary beside it (`INBOX.msf`) lists what the folder
  really shows. A new reader for that format (`summary.py`, behind one
  `folder_listing()` call that a reader for Thunderbird's planned global
  database can also answer) gives the index, per message, its flags, its
  headers and its place in the mail file.
- **Deleted and moved IMAP mail is no longer indexed.** A message the list
  proves deleted is left out and counted as `deleted` in the folder's tally,
  without compacting. It counts as deleted only if the summary reads to its end
  and agrees with itself, the messages it lists as downloaded are found in the
  mail file under their own Message-ID (fewer that are not count as listed
  without a body; as many as the rest make the summary unusable), the
  message lies before a listed one
  or the summary is the newer file, ends with a finished transaction, has no
  place that leads elsewhere and the mail file was last modified when its
  last message was written, no listed message's place leads to it, it begins
  with a "From " line as Thunderbird writes one, and Thunderbird does not
  list that message without a body. Thunderbird writes
  its summary well after the mail (we saw one list 3 messages while the file
  held 30,000), so anything the list does not settle stays indexed and is
  counted as `unsettled`; and if a later summary lists a message with its body
  that an earlier one had left out, the folder is parsed again.
- **Read and starred state for IMAP.** `unread`/`starred`, the `is:` operators
  and `tbmail search --unread/--starred` now cover IMAP folders that have a
  usable list, with the state Thunderbird last saved. The notice that points to
  live search remains for folders without one and names them as part of an
  account when the rest of it was searched.
- **Mail that is listed but not downloaded is findable.** It gets an entry made
  of the headers Thunderbird keeps (sender, recipients, subject with encoded
  words read, date, references, state), found by those and marked
  `body_downloaded: false` in `search_email`, `search_page`, `get_email`,
  `get_thread` and the reference; `tbmail search` prints "Headers only" and the
  web page says so. Its body and attachments are not searchable locally and
  cannot be exported, and a reply to it is refused because the summary keeps no
  Reply-To. When Thunderbird downloads the message the entry becomes the full
  message and keeps its ID. Not in the trash and junk folders, known by the
  Trash or Junk flag Thunderbird keeps in the summary or folderCache.json
  (by the usual names only where neither has it): there only mail with its body in the file is
  indexed, as Thunderbird's own global search leaves those folders out, and
  `tbmail folders` and `list_folders` (`left_out`, `kind`) say how many
  messages are listed there without being indexed. A copy of the message
  that has its body, in any folder, stands for it in results, by reference, in a conversation and for its
  embedding.
- **A change to the summary alone is picked up** (a deletion, a flag, new mail
  on the server) by full and search-time refreshes without parsing the mail
  file again, the way read/starred state of local folders already is. A summary
  too large for a search's budget waits for the next full refresh; new mail in
  that folder is indexed at once all the same.

### Changed

- **Folder reports say what the list yields instead of a net difference.**
  `tbmail folders`, `tbmail reindex` and `list_folders` show, for such a folder,
  `34 indexed of 42 in the file · 9 more listed by headers only (body not
  downloaded) · Thunderbird lists 43` with `8 not indexed: deleted in
  Thunderbird` below, where 0.7.2 said "Thunderbird lists 43 (1 more: not
  downloaded)". `list_folders` returns `listing` (`listed`, `header_only`,
  `unsettled`, and `left_out` and `kind` for a trash or junk folder); `messages` includes the entries made of headers. `reindex`
  also reports folders whose list alone changed (`folders_listing_applied`,
  `removed`), and `tbmail status` has `index.thunderbird_listing`. Folders
  without a usable list keep the comparison with Thunderbird's count
  (`thunderbird`, `cause`) and `diagnostics.uncompacted`, unchanged.
- The index gains a `folder_listing` table and an index over the message table,
  both added in place by the first refresh; there is no schema migration and
  message IDs and references are kept. An entry without a body is stored with
  `body_truncated = 2`, so that a 0.7.2 process sharing the index reports its
  body as incomplete rather than empty; a folder such a process parses again
  gets its list applied again by the next refresh of this version.

### Limits

- Verified against a running Thunderbird 140.7.1 ESR on Linux with generated
  mail, and read-only on one real mailbox of 29 IMAP folders (54,309
  messages) with Thunderbird 140 running; Thunderbird 115 and 128 in source
  only; no macOS or Windows yet.
- A message Thunderbird 115 or older copied into a folder offline has no
  "From " line. In the trash and junk folders it is not indexed, as before;
  elsewhere it is indexed by its headers only and said to have no body
  downloaded, though its body is in the file.
- IMAP accounts kept as mbox only. Maildir stores, Exchange and news are
  indexed as before, and so is any folder whose summary cannot be used.
- The list is as current as Thunderbird's last save of it: with Thunderbird
  running, new mail has unknown state and a deletion is not seen until it
  writes the summary, which took 55 seconds in one case and more than two
  minutes in another. With Thunderbird closed it is complete.
- A folder none of whose mail is downloaded has no mail file and is not
  indexed, also not by headers.

## 0.7.2 — 2026-12-18

Thunderbird profiles are found wherever a Snap, Flatpak or classic install keeps them;
an index belongs to the profile it was built from and is never replaced without
`--full`; folder counts, listings and skipped messages are reported; and search
still answers when no embeddings are stored.

### Added

- **Per-folder tally of what was indexed and what was not.** Every message a
  folder's file holds is now indexed or counted as skipped with its reason:
  `deleted` (marked deleted by Thunderbird, in the file until the folder is
  compacted), `unparseable` or `too_large`. `tbmail reindex` prints, for each
  folder it parsed, `NAME: 45 indexed of 49 in the file` and the skipped
  counts; `tbmail folders` / `list_folders` report the same record afterwards
  (`in_file`, `skipped`, `skipped_at`), `tbmail status` totals it in
  `index.skipped_messages` and warns when a message could not be indexed, and
  the `reindex` tool returns `folders` and `deferred_folders` (folders that
  changed while being read, previously only counted). The record lives in a
  new `folder_audit` table, added in place without a schema migration; a
  folder gets one when this version parses it in full (`tbmail reindex --full`
  for folders that have not changed since an earlier version) (#12).

- **Thunderbird's own message count next to the indexed one.** On IMAP
  accounts Thunderbird leaves a deleted or moved message in the
  folder's local file, unmarked, until the folder is compacted, so the index
  holds mail the folder no longer shows (#12). It cannot tell which messages
  those are, but Thunderbird's `folderCache.json` says how many messages each
  folder has. `tbmail folders` / `list_folders` and `tbmail reindex` now show
  that count beside the indexed one with the `cause` of a difference
  (`awaiting_compaction` or `not_downloaded`), and `tbmail folders` says what
  to do; `tbmail status` lists the largest differences in
  `index.thunderbird_counts`, as information, not as a warning; and a search
  (`search_email`, `search_page`) whose results come from a folder with more
  messages than Thunderbird lists counts such folders in
  `diagnostics.uncompacted` (one line in `tbmail search`). Counts are compared
  only while both describe the same file. README and FAQ have a new section on
  counts that do not match.
  A cause is named only where the evidence settles it: for an mbox folder of
  an account known not to mark deletions in its files, more indexed than
  listed is `awaiting_compaction`, and fewer is `not_downloaded` only when the
  last full parse counted fewer messages in the file than Thunderbird lists,
  so messages this index skipped itself (unparseable, too large) are never
  called undownloaded. A Maildir folder, a folder of an index that does not
  record the account kind yet, and a folder whose file is gone get no cause;
  the two numbers then stand alone. `tbmail folders`/`list_folders` also list
  a folder none of whose messages could be indexed, with what its file holds.
- **`index.bodies_truncated` in `tbmail status` / `mail_status`:** how many
  messages have a body longer than the 50,000 characters that are indexed.

### Changed

- **Profile discovery reads every standard location and no longer takes the
  first one.** Added: `$XDG_CONFIG_HOME/thunderbird` (Thunderbird 154 and
  later), `~/snap/thunderbird/current/.config/thunderbird` and the Flatpak IDs
  `org.mozilla.thunderbird` and `org.mozilla.thunderbird_esr`, beside the
  classic, Snap and `org.mozilla.Thunderbird` Flatpak locations that were
  already read. A profile with mail is preferred to one without, and among
  profiles with mail in different locations the one Thunderbird wrote to most
  recently is used, so a copy left behind by a move from the `.deb` package
  to the Snap is not read. Within one location the choice is as before: the
  profile with the largest mail store. `TB_PROFILE` still overrides all of
  it. "With mail" means a mail folder that holds something, in the profile's
  `ImapMail` or `Mail` or in an account directory prefs.js names elsewhere:
  the empty directories Thunderbird creates at first start are not mail. The
  choice is made from directory entries at the top of each account directory
  (bounded, never a folder's messages or subfolders), and stores are sized
  only when several profiles of one location have mail, once per process;
  0.7.x walked the whole mail store on every command.
  See [which profile is read](docs/installation.md#which-thunderbird-profile-is-read).
- **A refresh no longer replaces the index of another profile.** The index
  records the profile it was built from (a new `index_origin` table, added in
  place; no mail is parsed again), and only that record decides whose index it
  is. When the profile in use is another one, `reindex` (command and tool),
  `thunderbird-mcp-index`, the refresh at server start and the refresh before
  a search stop with a message that names both; searches keep reading the
  existing index and `status` shows `index.built_from`. Set `TB_PROFILE` to
  the first profile to keep the index, or run `tbmail reindex --full`
  (`reindex(full=true)`) to rebuild it. This can appear once after upgrading,
  where the wider discovery above now finds a profile used more recently than
  the indexed one.
  - Nothing is inferred from where mail is kept or from folder names: a
    profile that shares an account directory with the indexed one is refused,
    a profile on a volume that is not mounted is not replaced by another, and
    moving an account's own directory is not a change of profile. A profile
    folder that was moved or renamed is refused like any other directory and
    needs `tbmail reindex --full` once. The recorded and the current folder
    are compared as directories, so a link or another letter case of the same
    path is the same profile.
  - The check and the record are one transaction, and every later write of a
    refresh confirms the owner after it holds the write lock, so two processes
    with different profiles cannot both write and a refresh overtaken by a
    rebuild stops.
  - `tbmail reindex --full` for another profile discards the old profile's
    index and records the new owner in one step before it indexes; interrupted,
    it leaves an incomplete index of the new profile that a plain refresh
    completes. Embeddings of the discarded mail are ignored by search and
    removed at the next embedding run.
  - An index from 0.7.1 or earlier, which has no record, is taken over at its
    first refresh by the profile that reads the very files it was built from,
    judged folder by folder: each indexed folder is, by file identity, the
    folder that profile finds under that name, or is gone from one of that
    profile's own mail directories, or is the empty file it would find under
    that name, and at least one is the first.
    An unchanged profile is taken over silently; anything else is refused,
    including an index with messages but no folder records.
  - A refresh settles the profile's directory once, when it starts, and reads
    every folder from there.
  - Not covered, and said so in the installation guide: a refresh does not
    check again, while it runs, that the directory it started with is still
    the same profile, and an index file copied to another machine where a
    different profile has the recorded path is not told apart.
- **The chosen profile is shown.** `mail_status`/`tbmail status` add
  `profile.source` and, when another profile was passed over,
  `profile.also_found` with a warning; `list_accounts`, `reindex` and the
  setup report add `profile`. When the profile read is not the one
  Thunderbird opens by default (`[Install…] Default=`, else `Default=1`),
  status adds `profile.thunderbird_default` and a warning, and
  `list_accounts`, `reindex` and setup say so in `profile_note` (`note` in
  the setup report). Remote principals still receive no paths.
  Setup notes when `TB_PROFILE` is set only in the calling shell.
- **`tbmail reindex` and `tbmail folders` print a summary, not JSON.** As with
  every command, `--json` gives the structured result; scripts that read the
  output of these two without `--json` need to add it.
- **A folder listing shows every message.** A search without search words
  (filters only, such as `tbmail search --folder INBOX`) returned one result per
  conversation, like a ranked search, and said nothing about it: a folder of 45
  messages in 35 conversations listed as "35 matches" (#12). It now returns one
  result per message. `deduplicate_threads` (`search_email`, `search_page`)
  defaults to "conversations for a search with words, messages for a listing";
  `true`/`false` and `tbmail search --conversations`/`--all-messages` force
  either.
- **The embedding model is kept where a reboot does not delete it.** fastembed
  caches models under the system temp directory by default, so search by
  meaning could need its download again after every reboot. The models now go
  to a per-user cache directory (`$XDG_CACHE_HOME/thunderbird-mcp/models` or
  `~/.cache/thunderbird-mcp/models`; `~/Library/Caches` on macOS,
  `%LOCALAPPDATA%` on Windows); `FASTEMBED_CACHE_PATH` still decides when set.
  Nobody who could search offline has to download: each model is taken from
  the per-user directory only when all of its files are there (as fastembed
  lists them in `files_metadata.json`), and otherwise from the temp directory
  when that holds them all; an empty, partial or unrelated entry does not
  count, and in the per-user directory files without that listing are an
  unfinished download. `tbmail status` shows
  `search.model_cache` and `search.model_cached`, and `thunderbird-mcp-setup`
  ends with the note that search by meaning needs `tbmail reindex
  --embeddings`, the size of that download (about 250 MB) and where it goes.
- The `search_email` tool description stays short for clients with small local
  models: 1,660 characters with everything this release adds to it (grouping,
  the last-resort tier, uncompacted folders), against 1,328 in 0.7.1 and 1,693
  in 0.7.0. `diagnostics.folders_searched` is left to the README. No tool,
  argument or default changed.

### Fixed

- **A missing or empty Thunderbird profile is no longer silent** (#13).
  `tbmail reindex` built an empty index and reported 0 messages, and
  `tbmail accounts` listed a blank `environment` account, when the profile in
  use held no mail: typically an unused `~/.thunderbird` beside the profile of
  a Snap installation, which was read first. Now `reindex` and
  `thunderbird-mcp-index` fail with "No mail folders were found in the
  Thunderbird profile …", `accounts` fails when there is neither a profile
  account nor a `TB_*` one, and local search reports an empty profile in
  `freshness`. When no profile is found at all, `accounts`, `reindex`,
  `status` and the MCP tools list every place that was searched and how to
  set `TB_PROFILE`; `thunderbird-mcp-setup` prints the same as a warning
  after its report and still installs the commands and client entries. An
  unreadable `profiles.ini` no longer stops the search of other locations and
  is named in the result.
- **One malformed message no longer stops indexing.** Python's email parser
  raises on some malformed `Content-Type` and `Content-Disposition` headers.
  `tbmail reindex` then ended with `Error: string index out of range`, and that
  folder and every folder after it stayed unindexed on every later run. Such a
  message is now skipped, counted as `unparseable` and located by byte offset
  (file name in a Maildir) and error type, and the rest is indexed. A Maildir
  message over 100 MiB, which stopped the refresh the same way, is skipped and
  reported as `too_large` (#12).
  Only what the email parser raises on malformed input skips a message. An
  I/O error, exhausted memory or a defect stops the folder and leaves it as it
  was indexed, so it is read again when the cause is gone. Attachments that
  cannot be read do not cost the message: it is indexed without attachment
  text, with an attachment entry of status `error` that `mail_status` counts.
  Skipped messages count against the time a search may spend refreshing.
- **Search says what its count leaves out.** A result that stands for further
  matching messages of its conversation has `more_in_conversation`, and
  `diagnostics.grouping` has the sum and how to list them all. With a folder
  filter, `diagnostics.folders_searched` names the folders the filter matched
  (it is a substring, so `INBOX` also takes in other accounts' inboxes and
  subfolders), and a listing counts copies with the same Message-ID in
  `diagnostics.duplicate_copies`. `tbmail search` prints all of it in its first
  lines, and says when a listing shows only the newest of more messages (#12).
  A reply found by meaning alone in a conversation that a keyword result
  stands for is counted there too, a listing reports its number of messages
  in every `match` mode, and a `search_page` snapshot's grouping counts
  describe the results the snapshot holds, not ones it cut off.
- **A default search finds mail again when search by meaning cannot take
  part.** The default mode searches by words and meaning, but setup and a plain
  `tbmail reindex` store no embeddings, and since 0.7.0 one word that occurs in
  no mail outweighs the rest of a short query: `dentist appointment` returned
  nothing where 0.6.0 listed the dentist's message, also when the embedding
  model could not be loaded ("keyword results are shown", and none were). When
  search by meaning was asked for and no embeddings are stored or the model
  cannot be loaded, and no message is exact or related, the search now returns
  the messages that share at least one search word as a last resort: at most
  5, ranked like the any-word list, with `match_type: any_term`,
  `diagnostics.tier: last_resort` and a warning that says so, names the words
  found nowhere and gives the embeddings command. A query none of whose words
  occur in the mail still returns nothing. Keyword search (`semantic=False`,
  `--keyword`), `match="all"`, and a default search with usable embeddings are
  as strict as before; `search_page(semantic=true)` follows the same rule and
  reports such a snapshot as incomplete when more messages share a word.
- **One rule for what a refresh may remove.** 0.7.1 keeps the mail of a folder
  whose mail store is absent, and this release refuses to refresh an index
  built from another profile (above). Together: a refresh at server start,
  before a search or by `tbmail reindex` stops when the index belongs to
  another profile, and within its own profile drops a folder that is not on
  disk only if the mail store that held it is there to say so. It keeps the
  rows, and reports `folders_kept`, `messages_kept` and a `notice`, when the
  folder was indexed from a mail directory of the profile that is missing now,
  or from a mail directory (`Mail`, `ImapMail`, or an account's own) that is
  there but holds nothing at all
  (the mount point of a volume that is not mounted), also when that directory
  is itself the folder, as a Maildir account directory can be. Only `tbmail reindex
  --full` makes the index match the profile in use whatever it held; in 0.7.1
  it kept such folders too. A search under a profile without mail folders, or
  under another profile than the indexed one, reports that as its one
  freshness message instead of "up to date" or a list of "changed folders".
- `tbmail search --conversations` without search words did not say how many
  conversations the limit left out; `tbmail reindex` printed the last
  background build as a raw dictionary; and `tbmail search --live
  --conversations` ignored the flag, where it now says that grouping applies
  to a local search.
- A `profiles.ini` with a repeated key or section, which Thunderbird accepts,
  was rejected as unreadable, and an `[Install…]` section without a default
  was ignored when another named one, so that profile was reported as
  Thunderbird's default although the installations disagree.
- A `folderCache.json` nested deeper than the JSON parser takes (a few
  hundred kilobytes of brackets are enough) raised through `search_email`,
  `mail_status` and `list_folders`. The file is optional: it is now ignored on
  any such error, as it already was when unreadable, oversized or not JSON.
- A remote principal (HTTP transport) could read directories of the server in
  the error of a failed background build, through `search_email` on an index
  that was never built and through `reindex` (`previous_error`,
  `last_background_build`), and in a refresh that failed on a file. Those
  callers now get a message without paths; a local caller reads the error in
  full.
- `thunderbird-mcp-setup --apply` reports what its index build kept
  (`folders_kept`, `messages_kept` and the notice) and repeats the notice
  after the JSON report, as it does for a profile problem.
- A search no longer reports "up to date" for indexed folders whose mail
  directory is missing while another store of the profile has folders: the
  `freshness` block lists them under `absent`, is not `current`, and `tbmail
  search` says that they are searched as last indexed.
- The refresh the MCP server runs at its first start after an upgrade was
  announced to a search as "The search index is still being built … results
  may be incomplete". For an index that is already complete the notice now
  says it is being refreshed and that results come from the index as it was.
- A live search or a send without a stored password named "its scoped
  environment variable or system keyring". The error now gives the commands:
  `tbmail password-set --account ID --protocol imap`, and on Linux `tbmail
  password-import --from-thunderbird` for the password Thunderbird saved.

## 0.7.1 — 2026-12-18

Fixes for upgrading from 0.6.0. Most important: starting the MCP server or refreshing
no longer removes indexed mail when the mail store it came from is not found.

### Fixed

- A local search that finds nothing says why, in `diagnostics.warnings` and in
  `tbmail search`. Since 0.7.0 one word that occurs in no mail outweighs the
  rest of a short query, so `dentist appointment` returned nothing where 0.6.0
  listed the dentist's message, with no hint, also when the embedding model
  could not be loaded ("keyword results are shown", and none were). The answer
  now names the words that occur in no searched mail and says to search again
  without them, or that no message has enough of the words, or that a quoted
  phrase is exact. When no embeddings are stored, which is the state after
  `thunderbird-mcp-setup` and a plain `tbmail reindex`, it adds that only words
  were compared and that `tbmail reindex --embeddings` builds them. A keyword
  search (`--keyword`, `semantic=False`) or `match="all"` whose words occur
  nowhere says so as well. Results are unchanged.
- Starting the MCP server after upgrading no longer empties the index when the
  server sees another profile than the one that was indexed. 0.7.0 runs one
  refresh at server start on an upgraded index; with `TB_PROFILE` set only in
  the shell that built the index, and an empty profile found by the MCP
  client's process, that refresh took every indexed folder for deleted and
  removed all messages and embeddings without a word. `tbmail reindex` and
  `thunderbird-mcp-setup --apply` did the same in that situation, as in 0.6.0.
  A refresh now drops a folder that is not on disk only if the mail store that
  held it is there: not when the profile in use has no mail folders and the
  folder was indexed from elsewhere, and not when the folder was indexed from a
  mail directory of the profile (ImapMail, Mail, or an account's own
  directory in prefs.js) that is missing now, for example unmounted. The rows
  stay, `reindex` reports `folders_kept`, `messages_kept` and a `notice` naming
  `TB_PROFILE`, and a search reports a profile without mail folders in
  `freshness.error` instead of "up to date". A folder deleted in Thunderbird,
  an account removed with its mail, and a deliberate change to another profile
  that has mail are handled as before.
- `thunderbird-mcp-setup --bridge` no longer points an installed package's
  user to an `addon` directory that does not exist (the add-on is only in a
  source checkout) or to a `docs/bridge.md` they do not have: it says where the
  add-on is and links the guide. Where it finds a Snap or Flatpak Thunderbird
  directory (`~/snap/thunderbird`, the default on Ubuntu, or
  `~/.var/app/org.mozilla.Thunderbird`) it adds that those builds are confined,
  are not expected to reach the native-messaging host, and that the bridge has
  not been made to work with them. The bridge guide says so before its install
  steps instead of after them, and so do the README and the steps
  `bridge_status` returns when the add-on is not connected.
- `tbmail search --unread` (or `--read`, `--starred`, `--unstarred`) on an IMAP
  account pointed to the MCP tool call `search_live_email(unread=True)` only;
  the notice now also gives the terminal command, `tbmail search --live
  --unread`.
- `tbmail search` says in plain words why a changed folder was not refreshed
  and what to do, instead of a reason code: `needs_background_refresh` reads
  "too large to refresh during a search; run `tbmail reindex`". An index built
  by 0.6.0 reports that for every new message in a mailbox file over about
  6 MB until `tbmail reindex` has run once or the MCP server has started, and
  any index does after such a folder is compacted. The codes in `freshness`
  (JSON and MCP) are unchanged.
- `tbmail search` shows a spelling correction it used ("Also searched for
  "booking", the closest word in the mail to "cooking"."). It was only in
  `diagnostics.spelling_corrections`. Since 0.7.0 a word that finds nothing is
  also matched to a word one edit away that occurs in just one or two messages,
  and in a small mailbox most words do, so a correctly spelt word could return
  mail about something else with nothing to say why.

### Changed

- The `search_email` tool description is shorter: 1,328 characters instead of
  1,693 (0.6.0: 728), for clients with small local models, and it now says that
  an empty answer explains itself in `diagnostics.warnings`. Left to the README:
  the cap of five results by meaning, `diagnostics.related_withheld`, and that
  changed folders are refreshed before a search. No tool, argument or default
  changed.

## 0.7.0 — 2026-12-18

Exact-first search with phrases, `subject:` and unread/starred filters; search that
refreshes changed folders first; read-only contacts, filters and tasks; CalDAV event
edits and deletions; a one-time import of Thunderbird's saved passwords; and an
optional, experimental add-on bridge.

### Added

- **`tbmail password-import --from-thunderbird`.** A one-time, opt-in copy of
  the IMAP, SMTP and CalDAV passwords Thunderbird saved into the system keyring,
  under the keys `password-set` uses. Narrow with `--account`, `--protocol`
  and `--calendar`; `--dry-run` stores nothing and `--force` overwrites an
  existing keyring entry. Logins match on scheme, host (ASCII case only) and
  exact username; a CalDAV login must be the only HTTP-auth login for the
  calendar's origin and user, and its realm is shown. Mail servers whose host,
  user or port come from a `TB_*` override, or that Thunderbird does not reach
  with a password, are skipped. Passwords only: OAuth tokens are never
  imported. It refuses a profile with a primary password, decrypts with the
  system NSS library (`libnss3`) from a copy of the key database kept in the
  private runtime directory and deleted afterwards (also on SIGTERM/SIGHUP),
  and never prints a password. Terminal only, not an MCP tool; Linux only for
  now.

- **Exact phrases, subject terms and match modes in local search.**
  `"a quoted phrase"` must occur word for word and `subject:word` /
  `subject:"a phrase"` must match in the subject (the operator can be repeated;
  `search_live_email` maps it to IMAP `SUBJECT`). `search_email`, `search_page`
  and `tbmail search --match` take `match`: `auto` (default) returns the
  messages with every query word, or related ones when there are none; `all`
  never falls back; `any` returns both, exact first. Each result has a
  `match_type` (`all_terms`, `some_terms`, `meaning`), and `diagnostics` gains
  `tier`, `related_withheld`, `spelling_corrections` and `phrases`.
  `scripts/h2h_corpus.py` adds 59 calibration queries over the benchmark
  mailbox (`h2h_benchmark.py ours --dev`, `summary`); the two thresholds below
  were tuned on them, not on the 99 published queries.
- **Unread and starred filters.** `search_email` and local `search_page` take
  `unread` and `starred`, the query takes `is:unread`, `is:read`, `is:starred`
  and `is:unstarred`, and `tbmail search` takes `--unread/--read` without
  `--live` plus `--starred/--unstarred`. `search_live_email` and live
  `search_page` gain `starred` (IMAP `FLAGGED`/`UNFLAGGED`) and the same
  operators, and report `starred` per result; `bridge_search` gains `flagged`
  and refuses the answer of an add-on too old to apply it.
  **Limit:** the local index knows this state only for Local Folders, POP3 and
  feed accounts, where Thunderbird writes it into the mail file
  (`X-Mozilla-Status`). For IMAP and Exchange accounts Thunderbird keeps it on
  the server and in its summary database, so a local state search leaves those
  accounts out, names them in a top-level `notice` (joined with any index-build
  notice; `tbmail search` prints it) and in `diagnostics.state`, and returns an
  error instead of an empty list when nothing it searched keeps the state; use
  `search_live_email` there. Messages whose header Thunderbird could not have
  rewritten are left out and counted. `search_page` then also reports
  `coverage_complete: false`. Before such a search a changed mail file
  has only the status headers of its indexed messages re-read, within
  `TB_SEARCH_REFRESH_SECONDS`; `freshness.state_stale` says where that could
  not finish, and a folder that took a whole budget waits until its file
  changes (a Maildir that could not be listed in one, until its directory
  changes). With a budget of `0` or no permission to refresh, nothing is
  inspected and Maildir folders that keep state are listed there unchecked. A
  message whose headers at its indexed offset carry another Message-ID, or
  are too long to read through, gets unknown state instead of that message's. Searches without a state filter do
  none of this work. The index
  schema (version 6) gains `emails.unread`, `emails.starred`, three `folders`
  columns and an index on `(folder, unread, starred)`. The columns are added in
  place: an existing index gets the state from the next `tbmail reindex` or the
  first state-filtered search, without parsing any message again, and stays
  searchable meanwhile. The new index is built by a full refresh, never by a
  search.
- **Head-to-head search benchmark.** `scripts/h2h_corpus.py` generates a
  deterministic synthetic mailbox (3,193 messages, two accounts, PDF/DOCX/XLSX
  attachments) with 99 labelled queries in nine categories, and
  `scripts/h2h_benchmark.py` runs them through MCP against this project and
  against the TKasperczyk/thunderbird-mcp add-on in a throwaway, network-less
  Thunderbird. Results, including the categories this project loses, are in
  [docs/benchmark.md](docs/benchmark.md). It was run twice: before the search
  changes listed here (`docs/benchmark-results-before.json`) and after them
  (`docs/benchmark-results.json`); the page reports both and what was changed
  after results were seen. The 78-message regression benchmark is unchanged.
- **Folder-scoped reindex.** `tbmail reindex --folder NAME` and the `reindex` tool's
  `folder` argument refresh one folder; no other folder is parsed. Proposed and
  implemented by D Povesma (@povesma, #6).
- **Read-only contacts.** `list_address_books`, `search_contacts` and
  `get_contact`, in a new opt-in `contacts` toolset, read the profile's local
  and CardDAV address books from private snapshots: every email in preference
  order, names, organization, phones and mailing lists with members. They refuse
  while `TB_MCP_ACCOUNTS` is set, since address books belong to no account.
- **Read-only message filters.** `list_filters` (in the `organize` toolset)
  parses each account's `msgFilterRules.dat` as Thunderbird does and reports
  unparseable rules with their raw text instead of dropping them.
- **Tasks.** `list_tasks` reads to-dos from Thunderbird's local calendar stores,
  filtered by calendar, state (open, completed or all) and due range, with due
  and start times, completion, percent and priority. Recurring tasks are listed
  once.
- **CalDAV event edits and deletions.** `update_event` changes the title, time,
  location or description of a non-recurring event; `delete_event` deletes an
  event or a whole recurring series. Both follow `create_event`'s preview and
  digest-bound confirm, read the server's current copy (located through
  Thunderbird's cached path or a UID search) and write with `If-Match`, so a
  concurrent change is reported as a conflict instead of overwritten. Edits keep
  every property, alarm and timezone they do not change. Events involving other
  people (any address other than the calendar's own identity) also need
  `send_draft` to be permitted. Editing recurring events, single occurrences,
  attendee lists and invitations organized by someone else is refused. Their
  digests expire after 15 minutes. On servers that ignore `If-Match` on
  DELETE, such as SOGo, a deletion is not protected against a concurrent
  change, and the result says so. Capability `calendar-write`, `calendar`
  toolset.
- **Fresh local search.** `search_email`, new local `search_page` searches and
  `tbmail search` first index mail Thunderbird has added since the last refresh,
  within `TB_SEARCH_REFRESH_SECONDS` (default 3, `0` disables). An mbox that has
  only grown is indexed from its last indexed message onwards, after checking a
  digest of that whole message, so new mail in a large INBOX is searchable at once.
  Full parses that cannot finish in time, in-place flag changes, deletions,
  attachment text of mail indexed at search time and removed folders wait for
  the next full refresh, which keeps the new messages' IDs; a search-time full
  parse that changed no message counts as one. The check stats files and
  directories and reads at most the last indexed message of a changed mbox. Searches skip the refresh while a background build
  runs, when it is off, or when the policy does not permit `reindex`, report a
  busy index once the budget is spent waiting for it (all lock waits together),
  and never fail because of the refresh.
  Responses carry a compact `freshness` block (also one line in `tbmail
  search`); every page of a `search_page` snapshot repeats the block of the
  search that made it. The index schema gains `folders` columns, added in place without
  re-parsing mail.
- **Opt-in live INBOX top-up.** `search_email(live_inbox=true)` / `tbmail search
  --live-inbox` lists matching server INBOX mail newer than that account's
  indexed mail as a separate, unranked list with per-account errors, within a
  20-second limit that also bounds token refresh, connecting, logging in and
  logging out. Off by default.
- **Optional Thunderbird add-on bridge (experimental).** A small add-on in
  `addon/` (official MailExtension APIs, Manifest V3, no Experiment APIs)
  connects a running Thunderbird to the server through native messaging, so
  `bridge_status`, `bridge_search`, `bridge_get_message` and `bridge_compose`
  work through Thunderbird's own sessions without stored credentials.
  `bridge_compose` opens a compose window for review or saves a draft; nothing
  in the bridge can send. The tools are in a new opt-in `bridge` toolset and
  obey profiles, `TB_MCP_TOOLS` and `TB_MCP_ACCOUNTS`.
  `thunderbird-mcp-setup --bridge` registers the native-messaging host on Linux
  and `--remove-bridge` removes it; either touches only those two files. The
  host listens on a Unix socket in `<runtime>/thunderbird-mcp/bridge`, where
  the runtime directory is `$XDG_RUNTIME_DIR` or else `/run/user/<uid>` and
  must be private to the user (as systemd-logind provides); without one the
  bridge is unavailable and reports `no_runtime_dir`, with no fallback under
  the home directory. `TB_MCP_BRIDGE_DIR` overrides the location. Client and
  host authenticate each other without sending the session token. The server is
  unchanged when the add-on is absent. Verified end to end on Linux with Thunderbird 140 ESR only; existing
  tools do not use the bridge yet. See [docs/bridge.md](docs/bridge.md).

### Changed

- **Local search no longer pads its results.** It used to rank every message
  that had any query word, plus the 400 nearest by meaning, and fill the list
  up to the limit. It now returns the messages that have every word, and only
  when there are none the related ones: messages whose words carry at least
  half of the query's weight (rarer words weigh more; a word that occurs
  nowhere weighs most), and semantic neighbours with a cosine similarity of at
  least 0.5 that is also 3.2 standard deviations above the query's average
  similarity to the mailbox. A search can therefore return fewer results than
  the limit, or
  none; quotes, which were ignored, now require the phrase. Use `match="any"`
  to see related messages next to exact ones. `diagnostics.keyword_matched`
  now counts the messages matched by keywords in the returned tiers.
- `search_live_email` reads its query with the parser local search uses. An
  operator inside a `"quoted phrase"` is now text (it used to be applied, or
  rejected as a malformed filter), only double quotes make a phrase (single
  quotes and backslash escapes no longer do), and a word with an apostrophe no
  longer fails as an unclosed quote.
- `search_page`: `known_matching_messages` also counts results found by
  meaning, and a local snapshot that could not hold every ranked result says so
  in `omitted_before_snapshot` and `coverage_complete`.
- A search word that differs from an indexed word only by accents is no longer
  handled as a misspelling.
- Spelling correction also reaches words that occur in only one or two
  messages: when a search word finds nothing, not even as the start of a word,
  it also matches such a word one edit away. Corrections towards words in three
  or more messages are unchanged.
- Local search returns at most 5 results by meaning alone (`match_type:
  meaning`), the closest by cosine, in `auto` and `any`, and only for a query
  at least one of whose words (other than common words, or its spelling
  correction, a quoted phrase or a `subject:` term) occurs in the searched
  mail; otherwise `diagnostics.warnings` says that no search word occurs there.
  On a real mailbox of tens of thousands of messages most nonsense strings
  returned 1–20 results by meaning: the closest of that many messages stands
  several standard deviations above the mean even for noise, so the two
  thresholds alone let more through as a mailbox grows. Related results by
  keywords are not capped.
- `search_email`, `search_page` and `list_folders` accept a Local Folders, POP3
  or feed account as `account`; they raised "Selected account is not an IMAP
  account". Live search, drafts and sending still require IMAP and SMTP.
- Upgrading: the MCP server records the tail state an upgraded index lacks by
  running one refresh without a deadline in the background at startup, when an
  indexed mbox has none. Until then (and with `tbmail` alone, which never
  starts it) a change to an mbox over about 6 MB is reported as
  `needs_background_refresh`; `tbmail reindex` records it at once.
- Event edits and deletions and task reads no longer need the native companion;
  task changes still do.
- `create_event` limits the description to what fits one iCalendar line after
  escaping (16,372 characters, counting newlines, commas, semicolons and
  backslashes twice) instead of 20,000, so every event it writes can be read
  back, edited and deleted.

### Fixed

- A full refresh also removes messages of folders that are neither on disk nor
  recorded as indexed, which an index upgraded from schema 3 could keep: they
  were still found by search and counted as `unknown_messages` by state
  filters. It removes them under the same conditions as missing folders (never
  at search time; a run limited to some folders still judges every discovered
  folder), and `reindex` reports `folders_removed` and `messages_removed`. The
  state note no longer says a reindex reads their state: it says which unknown
  messages are in folders not visited yet and which in folders the index has no
  record of.
- `list_calendars` gives a calendar read from a local `.ics` file, with no
  copy in Thunderbird's calendar store, its own reason instead of "no offline
  copy of this network calendar".

## 0.6.0 — 2026-12-14

Calendars and invitations, as an opt-in `calendar` toolset.

### Added

- Read-only calendars: `list_calendars`, `list_events` and `get_event` read
  snapshots of Thunderbird's local calendar stores, expand recurrences with
  EXDATE/RDATE and modified occurrences within Thunderbird's own rule limits
  and per-call time limits, and report each store file's `store_modified` time.
  Cached network calendars are only as current as Thunderbird's last sync.
- Invitations: `get_invitation` parses bounded `text/calendar`/`.ics` parts;
  `draft_invitation_reply` prepares an iMIP accept/decline/tentative reply to the
  organizer as an ordinary reviewable draft. It never sends by itself and does
  not update the user's own calendar. An ORGANIZER matching neither From nor
  Sender needs explicit `allow_organizer_mismatch`.
- CalDAV event creation: `create_event` writes one non-recurring event, with
  optional attendees, to a writable CalDAV calendar from Thunderbird's registry
  after a preview and `confirm=true`. The confirm `uid` is a digest of the
  previewed content and expires after 24 hours, so only a freshly previewed
  event can be written; an existing event is reported, not rewritten.
  Invitation delivery is reported as unknown unless the server states it;
  `invite_by_mail` asks the server not to send and prepares a `METHOD:REQUEST`
  draft for `send_draft`. Attendees require `send_draft` to be permitted. New
  capability `calendar-write` (only in `full`) and
  `tbmail password-set --protocol caldav --calendar ID`. Limits are in the
  [workflow guide](docs/workflows.md#calendars-and-invitations).
- New `calendar` toolset holding all six calendar and invitation tools. It is
  opt-in, so agents see them with `TB_MCP_TOOLSETS=core,calendar` (or `all`).

### Changed

- Calendar reads and invitation replies no longer need the native companion,
  which remains responsible for event edits and deletions, tasks, contacts,
  filters and settings. Under `TB_MCP_ACCOUNTS`, only calendars whose explicit invitation
  identity maps to one permitted account are visible.
- New runtime dependency: `python-dateutil` for recurrence rules. Embedded
  VTIMEZONE definitions are evaluated by a bounded built-in parser, after any
  known IANA TZID.
- Invitation reply drafts cannot be edited (prepare a new reply) and are not
  handed to Thunderbird or provider Drafts, whose composers may drop the
  calendar part.

### Fixed

- Accounts whose Local Directory lies outside the profile (Account Settings >
  Server Settings) are indexed. Their store comes from `mail.server.<id>.directory`
  or `directory-rel` in prefs.js, and their folders are named
  `<directory name>/<folder>`, the account's existing IMAP prefix. Before, only
  `<profile>/ImapMail` and `<profile>/Mail` were scanned and such accounts were
  silently left out of search. Contributed by Maxime Lefrançois
  (@maximelefrancois86, #5).
- `draft_forward` (and the new `draft_invitation_reply`) now authorize reading
  the original message against the account that owns it. Previously an explicit
  `account` was used for that check; under `TB_MCP_ACCOUNTS` the index's
  row-level account scope still refused other accounts' messages, so this is
  hardening rather than a reachable bypass.

Validated with synthetic stores, mail and a loopback CalDAV server. One real
event with an attendee was written to a SOGo server; whether the server
notified the attendee is unconfirmed. No real mail client has processed a
generated invitation reply.

## 0.5.0 — 2026-11-26

Focused on first-run experience and safer, leaner agent defaults.

### Changed

- **The MCP server now starts as `draft-only`.** Agents can search, read, draft and
  save drafts to Thunderbird; set `TB_MCP_PROFILE=full` to allow sending, mailbox
  changes and exports. `tbmail` and the HTTP server keep `full`.
- **Agents see a lean `core` toolset by default**: 21 tools (about 4k tokens of
  schema) instead of 56 (about 10k). `TB_MCP_TOOLSETS` adds `organize`, `export`,
  `automation`, `provider` and `admin`, or `all`. `TB_MCP_TOOLS` still overrides.
- `get_email` returns up to 8,000 body characters by default (was 50,000);
  `body_truncated` reports a cut and `max_body_chars` raises the limit.
- Refreshing the local index is allowed in every profile; it never changes mail.

### Added

- `thunderbird-mcp-setup` registers Claude Desktop (`claude-desktop`) and builds the
  search index once after `--apply` (`--no-index` skips it).
- The MCP `reindex` tool builds a missing index, or a `full=True` rebuild, in the
  background and reports progress; search explains an unbuilt, building, failed or
  incomplete index, and an interrupted first build resumes on the next `reindex`.
- `thunderbird-mcp --help` and `--version`.

## 0.4.1 — 2026-11-17

Distribution only; the mail server and its 56 tools are unchanged from 0.4.0.

### Added

- Published on [PyPI](https://pypi.org/project/thunderbird-mcp/) as `thunderbird-mcp`:
  `uv tool install --python 3.12 thunderbird-mcp`, then `thunderbird-mcp-setup --apply`.
- Listed in the official [MCP Registry](https://registry.modelcontextprotocol.io/) as
  `io.github.simonjamescarroll/thunderbirdmcp` (`server.json`).
- Tag-driven release workflow: tests and a clean wheel install, PyPI trusted publishing,
  MCP Registry publication through GitHub OIDC, and a GitHub release with `SHA256SUMS`.

### Changed

- Project links follow the GitHub owner rename to `simonjamescarroll`.

## 0.4.0 — 2026-11-02

This release implements the twenty-item [roadmap](ROADMAP.md), with **56 mail
MCP tools** and the same stdio integrations. See the [workflow guide](docs/workflows.md)
for configuration requirements and bounded behavior. Native desktop features
use a separately configured companion; they are not counted in these 56 tools.

### Added

- Enforced read-only/draft-only/full profiles, tool allowlists, account/file
  boundaries and direct-call protection. The same rules govern services.
- Revision-checked draft editing/discard/reconciliation, forwards with explicit
  recipients/attachments, HTML/plain alternatives, inline parts and configured
  sender/SMTP identities. Existing exact-MIME delivery claims remain shared.
- Bounded live read/star/keyword/Gmail-label changes; copy/move/archive/trash/
  restore and explicitly confirmed scoped permanent deletion; special-use
  discovery and ordinary-folder rename/empty deletion. Previews and per-item
  uncertain outcomes remain visible, including when cancellation is requested.
- Stable search continuation snapshots, omitted-match and filter/term
  diagnostics, bounded live multi-scope search and partial-failure reporting.
- Reviewed batch exports with frozen bytes, collision-free filenames,
  checksums, no overwrite and explicit resume/recovery.
- Durable operation history, cancellation before mail effects, new-mail
  events with resume cursors and optional bounded IMAP IDLE. Explicit foreground
  service commands are installed without enabling background activity.
- Approved revision-bound delivery scheduling through SMTP, Gmail or Graph,
  with timezones, persistent claims and no automatic uncertain-delivery retry.
- BYO browser OAuth enrollment with PKCE, separate Gmail/Graph credentials and
  API adapters for search/read/threads/triage/draft handoff/sending. API scopes
  remain distinct from Gmail's broad IMAP/SMTP scope.
- Authenticated stateless Streamable HTTP, private hash-only bearer config,
  principal-owned persisted state, explicit account/file roots and loopback
  default. Host/Origin and request-size checks apply before dispatch.
- Bounded authentication-header evidence and header-based follow-up candidates;
  neither automatically trusts a sender nor sends reminders.
- Incremental read-only Maildir indexing retaining existing references and IDs.
  Optional Tesseract OCR supports images/scanned PDFs with explicit installed
  languages, no automatic downloads and byte/page/pixel/time limits.
- Native Windows profile/data discovery and launchers, plus a Windows installed
  wheel/stdio CI job. A pinned separate native Thunderbird bridge covers
  contacts, calendars/tasks, filters and settings in an isolated environment.
- `tbmail call` exposes the same typed MCP tools from terminal sessions;
  friendly draft/forward/triage/auth commands and service/HTTP entrypoints are
  included. Documentation now separates capabilities from verification scope.

- Add `save_draft_to_thunderbird` and `tbmail save-draft <draft-id>` to save a local
  draft in the account's Thunderbird IMAP Drafts folder without sending. Bcc,
  captured attachments, and reply threading are preserved. Repeat or interrupted
  saves cannot append automatically again, and the local snapshot cannot be sent
  after it is handed to Thunderbird for editing. Local and cross-account Drafts
  destinations are rejected.

### Verification scope

Regression tests use generated messages, isolated homes and mocked transports.
Actual MCP stdio/HTTP protocol checks cover restrictive profiles, account and
file isolation, draft revisions and cross-session references. Native Windows
CI exercises a wheel installation, command launchers and synthetic mail through
the real stdio protocol. An isolated real Tesseract/Poppler smoke extracted text
from synthetic PNG and image-only PDF documents. The companion's pinned
catalogue/stdio and configuration were checked separately.

Real provider consent, deliveries, mailbox mutations/IDLE and interactive
Thunderbird-addon operations were not performed with the user's mail. Provider
application/tenant consent, installed OCR engines/languages and native addon
installation remain explicit configuration requirements.

## 0.3.1 — 2026-11-02

This release improves installation and makes the mail workflows easier to
evaluate independently. The mail features introduced in 0.3.0 remain available.

### Added

- An MIT license, package metadata, and links to documentation, source, issues,
  and release history. Source archives explicitly include project code,
  documentation, tests, and the dependency lock.
- An offline [synthetic mail demo](docs/demo.md) that runs separate terminal
  processes through attachment search, a reusable reference, message and thread
  reads, attachment text extraction, reply drafting, and an unsent preview.
  Its generated SVG shows selected fields from verified command output.
- A clean-install runner for both a fresh virtual environment and `uv tool
  install`. It exercises packaged commands, configuration setup, user data paths,
  and an actual MCP stdio workflow with generated mail. CI now includes this
  package check using dependencies constrained by the lockfile.
- A dedicated [installation guide](docs/installation.md) covering checkout and
  wheel installation, credentials, data locations, and troubleshooting.
- Contribution guidance and public issue forms for successful installations,
  partial installations, and reproducible bugs. Reports request software
  versions and sanitized steps rather than private mail or credentials.

### Fixed

- Setup works from an installed wheel without requiring a source checkout's
  `.venv`. Existing entrypoint links managed by `uv tool` are preserved, and
  setup remains idempotent.
- Installed packages keep private index and outbox data in the user's data
  directory rather than `site-packages`. Source checkouts retain their existing
  default data location, and explicit database overrides remain available.
- Thunderbird profile discovery includes macOS and accepts literal percent signs
  in profile paths. Missing or malformed profiles produce actionable guidance.
- Package console entrypoints initialize the desktop session environment used
  for keyring access, as the generated launchers already did.

### Verification scope

The demo and installed-package checks use generated mail and isolated homes;
mail application processes block network access and use a disabled keyring.
They do not establish provider authentication or an actual desktop installation.
The v0.3.1 wheel passed both fresh-venv and `uv tool` installation checks on
Linux/Python 3.11, including client setup and an actual MCP search/read/reference,
attachment-search, and unsent-draft workflow with synthetic mail.
The [CI workflow](https://github.com/simonjamescarroll/thunderbirdmcp/actions/workflows/checks.yml)
runs synthetic tests, the keyword benchmark, builds, and clean-install checks on
Linux and macOS. The release's CI result is separate from the v0.3.0 results
recorded below.

Independent installation reports are invited through the new issue form; no
external testers or their results are implied. A complete macOS desktop
integration, native Windows deployment, and provider browser OAuth consent
remain outside the verified scope. Actual Codex/Claude/OpenCode smoke checks
are opt-in checks with model accounts, not part of synthetic CI.

## 0.3.0 — 2026-11-02

### Added

- Live IMAP search, message and conversation reads, references, and attachment
  access without waiting for Thunderbird's local download. Reads use readonly
  selection and `BODY.PEEK`; references check the account, folder, UIDVALIDITY,
  and UID before returning mail.
- Local text extraction and search for PDF, DOCX, XLSX, PPTX, text, HTML, and XML
  attachments, with explicit unsupported/encrypted/error statuses and resource
  limits. `get_attachment_text` and `tbmail attachment-text` read one attachment
  without exporting it.
- Account selection for search, mail operations, and drafts; scoped password
  storage; and OAuth2 token import, refresh, and XOAUTH2 authentication.
- A synthetic retrieval benchmark and Linux/macOS CI covering the unit suite,
  keyword benchmark, and package build.
- Documentation for reconnecting Claude Code and OpenCode in existing sessions
  and reloading Codex app-server MCP connections while preserving conversations.

### Changed

- Index schema v3 stores attachment extraction metadata and text. Upgrades
  preserve indexed messages and references, rebuild derived search data, and
  backfill attachment text during reindexing.
- Reply drafts infer the original account when possible and reject ambiguous
  account selection. Saved drafts retain the account used when prepared.
- Live references work with the existing read, citation, thread, reply, and
  export tools. They expire if a message moves or its mailbox/account identity
  changes; local references remain the choice for citations across moves.

### Verified

- The 162-test synthetic suite, keyword benchmark, and package builds passed
  the Linux Python 3.10–3.12 and macOS Python 3.12 matrix in
  [GitHub Actions](https://github.com/simonjamescarroll/thunderbirdmcp/actions/runs/41479433495).
- Maintainer checks on Linux exercised actual Codex, Claude Code, and OpenCode
  with GLM tool calls against synthetic mail, existing-session reconnects,
  readonly live IMAP access with unchanged read flags, and attachment retrieval.
  These checks did not send mail.

### Known boundaries

- macOS CI is synthetic coverage, not verification of a complete Thunderbird
  desktop installation. Windows deployment is unverified.
- OAuth imports tokens from an application you authorize. There is no browser
  consent flow or reuse of Thunderbird's OAuth client registration. Provider
  policies and consent have not been established by mocked protocol tests.
- Live search uses server text filters in one folder; local search supplies
  semantic ranking and extracted attachment text. The small synthetic benchmark
  does not establish superiority over other mail MCPs.
- Messages without Message-ID use a fallback based on indexed headers and
  text. Identical text with different attachments can share a reference;
  numeric IDs do not remove all ambiguity after mailbox compaction.
