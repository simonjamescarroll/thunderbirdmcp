# Optional Thunderbird add-on bridge (experimental)

The server works without any add-on and with Thunderbird closed. That does not
change. The bridge is an optional extra for the cases where a running
Thunderbird can do something the server otherwise needs separate credentials
for: it lets four tools go through Thunderbird's own signed-in sessions, so no
password or OAuth token is given to this project.

It is a first slice. It is verified on Linux with Thunderbird 140 ESR only, the
add-on is unsigned and not published, and existing tools do not use it yet.

## What it does

A small add-on in [`addon/`](../addon) runs inside Thunderbird and uses only
official MailExtension APIs (Manifest V3, no Experiment APIs). The tools are in
the `bridge` toolset, which is off by default:

| Tool | Capability | What it does |
| --- | --- | --- |
| `bridge_status` | read | Whether the add-on is connected, Thunderbird and add-on versions, visible accounts and identities. |
| `bridge_search` | read | Header rows for messages Thunderbird lists, newest first, filtered by words, account, folder, dates, unread, flagged (starred), sender or recipient. |
| `bridge_get_message` | read | One message: headers, plain-text body and attachment list. Does not mark it read. |
| `bridge_compose` | draft | Opens a compose window (new, reply, reply all, forward) for the user to review, or saves it as a draft. |

Nothing sends mail. The add-on does not request Thunderbird's `compose.send`
permission and has no send operation, so this holds even for a caller that
bypasses the server.

Profiles (`TB_MCP_PROFILE`), toolsets, `TB_MCP_TOOLS` and `TB_MCP_ACCOUNTS`
apply to these tools as to any other: they are checked in the server before a
request is forwarded, and answers naming another account are dropped. The
add-on has no permission model of its own; it executes what it is asked or
reports that it cannot. Account IDs are Thunderbird's account keys
(`account1`, ...), the same IDs `list_accounts` uses.

When the add-on is not connected, each tool returns
`"error": "bridge_not_connected"` with the steps below instead of failing.
`reason` says why (for example `no_endpoint` when no session is advertised,
`no_runtime_dir` when there is no usable runtime directory, `untrusted_endpoint`
when whatever answers cannot prove it belongs to the session), and `searched`
lists the directories that were looked in, as paths only.

## Install (Linux)

**Not for Snap or Flatpak builds of Thunderbird.** Ubuntu installs Thunderbird
as a Snap by default; its profile is then under `~/snap/thunderbird/`. Those
builds are confined: they are not expected to find a native-messaging manifest
under `~/.mozilla` or to start a program outside their sandbox, and the bridge
has not been made to work with them. `thunderbird-mcp-setup --bridge` says so
when it finds such a directory. Everything else in this project reads the
profile files directly and works with those builds without the bridge.

1. Register the native-messaging host. Preview first; `--apply` writes it:

   ```sh
   thunderbird-mcp-setup --bridge            # preview
   thunderbird-mcp-setup --bridge --apply
   ```

   This adds two files: the launcher `~/.local/bin/thunderbird-mcp-bridge-host`
   and the manifest
   `~/.mozilla/native-messaging-hosts/thunderbird_mcp_bridge.json`, which allows
   only this add-on to start the launcher. `--remove-bridge --apply` deletes
   both and keeps backups. Either flag does only this: it leaves the other
   commands, the MCP client configurations and the search index alone, unless
   `--clients` is given as well.

2. Install the add-on from the `addon/` directory of a source checkout (it is
   not in the wheel). Either load it until the next restart: Add-ons and Themes
   > gear menu > Debug Add-ons > Load Temporary Add-on, and choose
   `addon/manifest.json`. Or pack and install it permanently:

   ```sh
   (cd addon && zip -r ../thunderbird-mcp-bridge.xpi .)
   ```

   then Add-ons and Themes > gear menu > Install Add-on From File. The add-on
   requests these permissions: see accounts, identities and folders; read
   messages; read and modify messages being composed; save drafts; exchange
   messages with other programs (the native host); and alarms, for reconnecting.

3. Enable the tools for your MCP client by adding the toolset, for example
   `TB_MCP_TOOLSETS=core,bridge`, and reload the server. `bridge_status` shows
   whether the add-on is connected. After starting Thunderbird or installing
   the host, the add-on connects within a minute.

The bridge is implemented for Linux only: on macOS and Windows the setup
refuses and the tools report that the bridge is not connected.

## How it is connected

```
MCP server --Unix socket, mutual proof--> native host --native messaging--> add-on
```

- The add-on opens a native-messaging port. Thunderbird starts the host
  program for it and stops it when Thunderbird exits, so there is no daemon,
  no network port and nothing running while Thunderbird is closed.
- The host listens on a Unix socket, never on a network address. The socket
  and `endpoint.json` live in `<runtime>/thunderbird-mcp/bridge/`, where
  `<runtime>` is the user's private runtime directory, which systemd-logind
  creates at login and clears at logout. The candidates are
  `$XDG_RUNTIME_DIR` if set, then `/run/user/<uid>`; one qualifies if it
  exists, belongs to the user and is closed to group and others. The host
  publishes in the first that qualifies; the client looks in each, in the same
  order. The host inherits Thunderbird's environment and the MCP server its
  client's, so both must end up in the same directory: with the usual session
  setup both are `/run/user/<uid>`. If no candidate qualifies (for example in
  a container or a session without logind), the bridge is unavailable: the
  host does not start and the tools report `reason: no_runtime_dir`. There is
  no fallback under the home directory.
- `TB_MCP_BRIDGE_DIR` replaces the location; it must then be set to the same
  absolute path, without `..`, for both Thunderbird and the MCP server.
- The bridge directory must be the user's own with mode 0700, and every
  directory on the path to it must belong to root or the user and must not be
  writable by group or others, unless it is a sticky directory owned by root
  such as `/tmp`. A directory writable by the user's own group is refused too,
  since group bits do not show who can write when ACLs are in use. Otherwise
  the host does not start and the client reports the bridge as not connected.
  The host checks the existing part of the path before it creates anything,
  then creates each missing directory (mode 0700) through its parent's open
  descriptor. Both sides open the directory once and reach the endpoint file
  and the socket through that open directory, so a path swapped afterwards
  changes nothing.
- `endpoint.json` (mode 0600) holds a random token for that session. The token
  is never sent. The host first proves it knows the token and then the client
  does, each with an HMAC over fresh random values from both sides, and each
  checks that the other end of the socket runs as the same user. A stale or
  forged endpoint therefore reads as "bridge not connected".
- Every message is length-prefixed JSON of at most 1 MiB in each direction (1
  KiB before authentication). Requests carry an ID and answers are matched to
  it. A call has one deadline for everything from connecting to the last byte
  of the answer (30 seconds by default, 120 at most), and the handshake has its
  own of 5 seconds, however slowly a peer sends.
- If Thunderbird stops reading from the host, waiting requests fail at their
  deadline, the host withdraws its endpoint and exits at once, without waiting
  for the blocked pipe; the add-on reconnects. It also exits this way on
  SIGTERM.
- The add-on returns account names, identities, folders, message headers and
  text. Thunderbird's MailExtension APIs do not expose passwords or OAuth
  tokens, and the add-on makes no network connections.

### What this does not protect against

Mail content crosses from Thunderbird to the server process on the same
machine; that is the feature.

The profile, tool and account restrictions are enforced by the MCP server, not
by the host or the add-on. **Any program running as the same user can read
`endpoint.json` and talk to the host directly, with no restriction applied.**
What it can then do is exactly what the add-on implements: list accounts,
search and read mail in every account, open compose windows and save drafts.
It cannot send, move, delete or flag mail, because the add-on has neither the
operations nor the permissions. Such a program could usually read the mail
store on disk as well. If an agent with shell access under your own user must
be kept away from some accounts, do not install the bridge.

## Limits

These come from Thunderbird's APIs and were observed on 140.7.1:

- **It is not a server-side search.** `messages.query` scans Thunderbird's own
  message lists folder by folder. That includes mail whose body has not been
  downloaded, so it is fresher than the local index, but it is only as current
  as Thunderbird's last check of each folder.
- **Word search is on headers.** `bridge_search` matches all query words,
  ignoring case, against subject, sender and recipients. `body=True` hands the
  query to Thunderbird, which matches it as one exact, case-sensitive phrase in
  subject, sender or body and may read or download each message to do so.
- Scans stop after 15 seconds. Thunderbird returns messages in folder order,
  usually oldest first; every match is considered and the newest are kept, so
  a complete scan returns the newest matches of the mailbox. A scan that was
  cut short reports `complete: false`, why (`stopped`) and the folder it had
  reached (`stopped_in`): its results are the newest of what was scanned, and
  folders after that one were not searched.
- A folder Thunderbird has never opened (no summary file yet) is skipped by
  Thunderbird without an error.
- **References last one Thunderbird session.** Thunderbird's message IDs are
  not stable across restarts, so a `thunderbird://bridge/...` reference from an
  earlier session is refused and the search must be repeated. Rows also carry
  the `message_id` header, which `get_email` accepts once the mail is indexed.
- Compose is plain text. For a reply or forward, the text is placed above the
  quoted original that Thunderbird generates. Attachments are not supported.
- **No draft saving under `TB_MCP_ACCOUNTS`.** Thunderbird saves a draft in the
  folder configured for the identity, which is often in another account (Local
  Folders is the default for POP3), and no official API reports that folder
  before the draft is written. With an account restriction `save_as_draft` is
  therefore refused; the compose window for review still works.
- Encrypted messages are not decrypted.
- Flags, tags, moves, deletion and address books are not implemented, although
  official APIs exist for them.

## Folder-change events

The add-on reports new mail and folder changes; the host keeps the latest 500
per account of a session in memory. `thunderbird_mcp.bridge.folder_events(cursor,
limit)` returns the events after an opaque cursor. Each event names
Thunderbird's account and folder path and, when it can be established, the
matching local index folder (`index_folder`), which is what `reindex(folder=...)`
takes. Every account has its own stream and counter: under `TB_MCP_ACCOUNTS`
the events, the cursor and the `reset` flag depend only on the permitted
accounts. `reset` is true when the Thunderbird session changed (every
account's position starts over) or when events an account's cursor had not
seen were dropped (only that account's remaining events are returned; the
other accounts' positions are kept).

That mapping is not always derivable. The index names folders after their
files (`<store directory>/<file path>`), while the add-on reports the folder's
path in the account; Thunderbird sometimes stores a folder under a different
file name. So a name is returned only when that exact folder file exists in the
profile the index reads, and `None` otherwise. Nothing uses these events yet.

## What was verified

On Linux with Thunderbird 140.7.1esr, 16 December 2026:

- Unit tests (`tests/test_bridge.py`) run the real host against a fake add-on
  over pipes, and the client against scripted impostor hosts: framing and size
  limits, mutual authentication (the token never leaves the client), directory
  trust and path swaps, deadlines against slow peers, a stalled Thunderbird
  pipe, overlapping sessions, per-account events, setup, and policy (read-only
  cannot compose, account restriction, toolset hidden by default,
  not-connected results). The add-on's search and draft rules run in Node with
  a scripted `messenger` when Node is installed.
- An opt-in end-to-end test starts the installed Thunderbird and exercises
  status, search, read, compose-as-draft, events and reconnection through the
  real add-on:

  ```sh
  TB_RUN_BRIDGE_SMOKE=1 uv run python -m unittest tests.test_bridge_smoke -v
  ```

  It needs `thunderbird` and `xvfb-run`. It uses a new profile and a new HOME
  in a temporary directory, `--no-remote`, offline mode and its own X server,
  holds only synthetic mail, and stops only the processes it started. It does
  not touch an existing profile or a running Thunderbird.

Not verified: Thunderbird 128 (the declared minimum) and 153, IMAP accounts and
any real mail server, a new-mail event (the test instance is offline; folder
creation and count changes were observed), installing the add-on through the
Add-ons Manager, macOS, Windows, Snap and Flatpak.

The separate [native companion](native-integration.md) is unaffected and is
still what the documentation recommends for contacts, filters and settings.
