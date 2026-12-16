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
| `bridge_search` | read | Header rows for messages Thunderbird lists, newest first, filtered by words, account, folder, dates, unread, sender or recipient. |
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

## Install (Linux)

1. Register the native-messaging host. Preview first; `--apply` writes it:

   ```sh
   thunderbird-mcp-setup --bridge            # preview
   thunderbird-mcp-setup --bridge --apply
   ```

   This adds two files: the launcher `~/.local/bin/thunderbird-mcp-bridge-host`
   and the manifest
   `~/.mozilla/native-messaging-hosts/thunderbird_mcp_bridge.json`, which allows
   only this add-on to start the launcher. `--remove-bridge --apply` deletes
   both and keeps backups.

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

Snap and Flatpak builds of Thunderbird confine native programs and have not
been tried. macOS and Windows are not supported by `--bridge` yet: the manifest
locations there were not verified, so setup refuses instead of guessing.

## How it is connected

```
MCP server --Unix socket + token--> native host --native messaging--> add-on
```

- The add-on opens a native-messaging port. Thunderbird starts the host
  program for it and stops it when Thunderbird exits, so there is no daemon,
  no open network port and nothing running while Thunderbird is closed.
- The host listens on a Unix socket in `~/.local/state/thunderbird-mcp/bridge/`
  (mode 0700; `TB_MCP_BRIDGE_DIR` overrides it and must then be set for both
  Thunderbird and the MCP server). It writes `endpoint.json` (mode 0600) with a
  random token for that session. A client must present the token and, on
  Linux, run as the same user. Where Unix sockets are unavailable the host
  falls back to a loopback TCP port with the same token; that path has unit
  tests only.
- Every message is length-prefixed JSON of at most 1 MiB in each direction.
  Requests carry an ID, answers are matched to it, and each request has a time
  limit (30 seconds by default, 120 at most).
- The add-on returns account names, identities, folders, message headers and
  text. Thunderbird's MailExtension APIs do not expose passwords or OAuth
  tokens, and the add-on makes no network connections.

Mail content does cross from Thunderbird to the server process on the same
machine; that is the feature. Anything able to read the user's private files
could read the token, as it could read the mail store itself.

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
- Scans stop after 15 seconds; `complete: false` reports a cut-off result.
- A folder Thunderbird has never opened (no summary file yet) is skipped by
  Thunderbird without an error.
- **References last one Thunderbird session.** Thunderbird's message IDs are
  not stable across restarts, so a `thunderbird://bridge/...` reference from an
  earlier session is refused and the search must be repeated. Rows also carry
  the `message_id` header, which `get_email` accepts once the mail is indexed.
- Compose is plain text. For a reply or forward, the text is placed above the
  quoted original that Thunderbird generates. Attachments are not supported.
- Encrypted messages are not decrypted.
- Flags, tags, moves, deletion and address books are not implemented, although
  official APIs exist for them.

## Folder-change events

The add-on reports new mail and folder changes; the host keeps the latest 1000
of a session in memory. `thunderbird_mcp.bridge.folder_events(after, limit,
session)` returns them with a cursor. Each event names Thunderbird's account
and folder path and, when it can be established, the matching local index
folder (`index_folder`), which is what `reindex(folder=...)` takes.

That mapping is not always derivable. The index names folders after their
files (`<store directory>/<file path>`), while the add-on reports the folder's
path in the account; Thunderbird sometimes stores a folder under a different
file name. So a name is returned only when that exact folder file exists in the
profile the index reads, and `None` otherwise. Nothing uses these events yet.

## What was verified

On Linux with Thunderbird 140.7.1esr, 16 December 2026:

- Unit tests (`tests/test_bridge.py`) run the real host against a fake add-on
  over pipes: framing, the 1 MiB limit in each direction, token and permission
  checks, answer matching, time limits, disconnects, events, setup, and policy
  (read-only cannot compose, account restriction, toolset hidden by default,
  not-connected results).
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
