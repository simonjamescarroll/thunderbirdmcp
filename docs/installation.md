# Installation

Start with the [synthetic demo](demo.md) if you want to try search, references,
and reply preparation without connecting mail. For a real mailbox, Thunderbird
must already have an account configured. Local indexing reads downloaded **mbox
and Maildir** folders. Live IMAP search reads the server
directly and does not need a local index.

## Requirements

- Python 3.10 or later; CI covers 3.10–3.13 on Linux and 3.12 on macOS,
  with a separate native Windows installation job on 3.12. The commands below
  name 3.12 as an example, not a requirement: on Linux any of 3.10 to 3.13
  is tested.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) for the commands below.
- Thunderbird for account settings and, for local search, downloaded messages.
- A working system keyring for stored IMAP/SMTP credentials.

On **Intel macOS**, use Python 3.10–3.13 (CI uses 3.12). The package selects
ONNX Runtime 1.23.x there because newer releases no longer publish Intel Mac
wheels; Python 3.14+ on Intel macOS is outside the supported dependency set.
Apple Silicon, Linux and Windows retain their normal platform-specific runtime
resolution. The [published wheel files](https://pypi.org/project/onnxruntime/1.23.2/#files)
and lockfile make this boundary explicit.

The current `cryptography` dependency also builds from source on Intel macOS.
Install Xcode Command Line Tools, Rust and OpenSSL before installing the package
(Homebrew: `brew install openssl@3 rust`). These are build-time prerequisites;
see the [upstream macOS source-build instructions](https://cryptography.io/en/latest/installation/#building-cryptography-on-macos).

Linux is the primary tested desktop. macOS has profile discovery and automated
package/setup checks, but a successful CI run does not verify a real Thunderbird
desktop, keychain, and AI-client combination. Current source includes native
Windows profile discovery, terminal launchers and direct Python MCP startup.
Windows CI exercises a synthetic installed-wheel workflow; actual Windows
Thunderbird/provider/client combinations still need independent desktop checks.
Native Windows setup support is included from version 0.4.0.

## Install from a checkout

```bash
git clone https://github.com/simonjamescarroll/thunderbirdmcp.git ~/projects/thunderbirdmcp
cd ~/projects/thunderbirdmcp
uv sync --locked
uv run python scripts/demo.py
uv run tbmail accounts
uv run thunderbird-mcp-index
uv run thunderbird-mcp-setup --apply
```

Keep this checkout and its virtual environment in place: the generated commands
use their absolute paths. If you move the checkout, run setup again. The demo
does not read your real profile, alter client configuration, or send mail.

Setup chooses installed clients automatically, including Claude Desktop when its
settings folder exists. To select clients explicitly:

```bash
uv run thunderbird-mcp-setup --clients claude-desktop claude codex opencode
uv run thunderbird-mcp-setup --clients claude-desktop claude codex opencode --apply
```

The first command previews the change. The second writes it, preserving unrelated
settings and keeping private backups, then builds the search index once if none
exists (`--no-index` skips this). Quit and reopen Claude Desktop afterwards. `--clients none --apply` installs just the
terminal commands. If `tbmail` is not on your shell's PATH, use
`~/.local/bin/tbmail`, add `~/.local/bin` to PATH, or use `uv run tbmail` inside
the checkout. MCP registrations use an absolute command and do not depend on PATH.

## Install from PyPI

The package installs into a separate tool environment; it does not require
keeping a source checkout. Since 0.4.1 it is published on
[PyPI](https://pypi.org/project/thunderbird-mcp/) as `thunderbird-mcp`:

```bash
uv tool install --python 3.12 thunderbird-mcp
uv tool update-shell
```

Open a new shell if `uv tool update-shell` changes your PATH, then run:

```bash
thunderbird-mcp-setup --apply
tbmail accounts
tbmail reindex
```

`uv tool upgrade thunderbird-mcp` updates it later. Each
[GitHub Release](https://github.com/simonjamescarroll/thunderbirdmcp/releases) carries
the same wheel, a source distribution and `SHA256SUMS`; install a downloaded wheel
with `uv tool install --python 3.12 ./thunderbird_mcp-<version>-py3-none-any.whl`.
Dependencies are downloaded during installation. The source distribution includes
the demo, tests, and dependency lock.

## Which Thunderbird profile is read

`TB_PROFILE`, when set, names the profile folder (the one that contains
`prefs.js`) and nothing else is looked at. Otherwise `profiles.ini` is read in
each of these places:

| Installation | Location of `profiles.ini` |
| --- | --- |
| Linux package or tarball | `~/.thunderbird`; `$XDG_CONFIG_HOME/thunderbird` or `~/.config/thunderbird`, which Thunderbird 154 and later use for a new installation when `~/.thunderbird` does not exist; `~/.mozilla-thunderbird` |
| Snap (Ubuntu's default) | `~/snap/thunderbird/common/.thunderbird`; also `~/snap/thunderbird/current/.config/thunderbird` |
| Flatpak | `~/.var/app/<ID>/.thunderbird` for `org.mozilla.Thunderbird`, `org.mozilla.thunderbird` and `org.mozilla.thunderbird_esr` |
| macOS | `~/Library/Thunderbird` |
| Windows | `%APPDATA%\Thunderbird` |

Within one location the profile that holds mail is used, and if several do,
the one with the largest mail store, as in earlier versions. A profile holds
mail when a folder at the top of one of its account directories has something
in it (also an account directory outside the profile that prefs.js names);
empty `Mail` and `ImapMail` directories do not count. Only directory entries
are looked at, so this costs the same for a mail store of any size. That is not
always the profile Thunderbird opens by default (the `Default=` of its
`[Install…]` section when all such sections agree, otherwise the profile
marked `Default=1`). When it is not, `tbmail status` names Thunderbird's
default (`profile.thunderbird_default`) with a warning, and `tbmail accounts`
and `tbmail reindex` carry the same text as `profile_note`; set `TB_PROFILE`
to read that profile instead.

More than one location can hold a profile: a system moved from the `.deb`
package to the Snap can have both the old `~/.thunderbird` and the Snap's
copy. A profile with mail is preferred to one without, and among profiles with mail the one
Thunderbird wrote to most recently (the newer `prefs.js` or `session.json`)
is used, so a copy that Thunderbird no longer opens is not read. Nothing is
chosen silently: `tbmail status` shows the profile in use (`profile.path`),
the `profiles.ini` that listed it (`profile.source`), any other profile that
was passed over (`profile.also_found`) and a warning that says how to choose
another. `tbmail accounts`, `tbmail reindex` and `thunderbird-mcp-setup` show
the profile path as well.

When no profile is found, `tbmail accounts`, `tbmail reindex` and
`tbmail status` say so, list the places above and exit with an error; setup
still installs the commands and client entries and prints the same warning
after its report. `tbmail reindex` also refuses to build an index from a
profile that has no mail folders, and `--full` never replaces an existing index
with one. To choose the profile yourself:

```bash
export TB_PROFILE="$HOME/snap/thunderbird/common/.thunderbird/xxxxxxxx.default"
tbmail status
```

An index belongs to the profile it was built from, and records that profile's
folder. If another profile is in use later (a different `TB_PROFILE`, or
another location that Thunderbird has used more recently), `tbmail reindex`, the
`reindex` tool, the refresh the server runs at start and the refresh before a
search stop instead of replacing the indexed mail, and searches go on reading
the index as it is. Only that record decides. Where the mail is kept does not:
two profiles may share an account directory, and a profile may move its own.
Folder names do not either: every profile has an Inbox. The recorded and the
current folder are compared as directories, so a link to the profile, or
another spelling of its path on a file system that ignores case, is the same
profile. The message names both profiles, and `tbmail status` shows the first
as `index.built_from`. Then either keep the index or rebuild it:

```bash
export TB_PROFILE=/path/to/the/profile/the/index/was/built/from   # keep it
tbmail reindex --full                                             # or rebuild from the profile now in use
```

`tbmail reindex --full` for another profile discards the old profile's index
first, in the step that records the new one, and then indexes; if it is
interrupted, the index is the new profile's, incomplete, and a plain
`tbmail reindex` completes it. Embeddings of the discarded mail are ignored by
search and removed the next time embeddings are built (`tbmail reindex
--embeddings`). A refresh that is running for the old profile at that moment
stops. A full rebuild from a profile without any mail folder leaves an empty
index that belongs to no profile.

A profile folder that was moved or renamed is another directory as far as the
index can tell, so the refresh stops with the same message; run
`tbmail reindex --full` once at the new place.

The guard is against a wrong, missing or decoy profile, a volume that is not
mounted, and an upgrade; it does not follow files that are rearranged under it.
A refresh settles which directory the profile is when it starts (a link pointed
at another profile meanwhile is not followed) and does not check again, while
it runs, that this directory is still the same profile; and an index file
copied to another computer where a different profile has the recorded path is
not told apart from its own, so build the index on the machine it is used on.

An index built before the profile was recorded (0.7.1 and earlier) is taken
over at its first refresh by the profile that reads the files it was built
from, judged folder by folder. Each indexed folder must be, as a file, the
folder the profile in use finds under that name; or be gone from one of that
profile's own mail directories (deleted since, or on a volume that is not
mounted); or be the empty file the profile would find under that name (a bin
emptied since). An account that kept its mail outside the profile and was
removed since therefore needs one `tbmail reindex --full`.
At least one must be the first. A profile that has not changed since the
upgrade is therefore taken over without a word. Otherwise the refresh stops,
names an indexed folder that is not the profile's, and offers the same two
ways out; so does an index that holds messages but no record of their folders.

Notes for confined installations:

- **Snap.** Thunderbird runs with its home set to `~/snap/thunderbird/common`,
  so the profile and all downloaded mail are below that directory. This
  project reads those files as an ordinary program in your account and needs
  no Snap interface. The second Snap location in the table is derived from
  the Snap's packaging for Thunderbird 154 and later and has not been seen on
  a real installation.
- **Flatpak.** Thunderbird's Troubleshooting Information page shows
  `~/.thunderbird/…` because that is the path inside its sandbox. On the host
  the same folder is `~/.var/app/<ID>/.thunderbird/…`; use that for
  `TB_PROFILE`.
- **A confined AI client.** The MCP server runs inside whatever starts it. A
  strictly confined Snap with only the `home` interface cannot read hidden
  directories in your home or another Snap's `~/snap/…` data, so a server
  started by such a client finds no profile even when `tbmail` in a terminal
  does. Compare `tbmail status` with the `mail_status` tool.
- The optional [add-on bridge](bridge.md) has not been tried with Snap or
  Flatpak builds of Thunderbird.

## Connect credentials and check the account

`tbmail accounts` lists Thunderbird account IDs. Replace `account1` below with
the account you want to use. Password accounts use separate IMAP and SMTP
keyring entries:

```bash
tbmail password-set --account account1 --protocol imap
tbmail password-set --account account1 --protocol smtp
tbmail status --account account1 --network
```

The password commands prompt without echoing the value. Use a provider-issued
app password when your provider requires one. Profile discovery reads account
settings; it does not read Thunderbird's password database. On Linux,
`tbmail password-import --from-thunderbird` instead copies passwords Thunderbird
already saved into the keyring once, under the same keys (passwords only, not
OAuth tokens, and not for a profile with a primary password; see the
[README](../README.md#configuration)).
OAuth accounts can use [guided browser enrollment](workflows.md#gmail-api-graph-and-interactive-enrollment)
with a registered app, or the existing [token import setup](../README.md#oauth-accounts).

The network diagnostic verifies TLS, authentication, and SMTP NOOP without sending
mail. Then check local and live search:

```bash
tbmail search --keyword --limit 3
tbmail search --live --account account1 --limit 3
```

Run the following to add local semantic search. Setup does not do it for you.
The first run downloads the embedding model (about 250 MB, kept in
`~/.cache/thunderbird-mcp/models` or `FASTEMBED_CACHE_PATH`) and can take
longer than a client tool timeout. Until then a search compares words only:

```bash
tbmail reindex --embeddings
```

Reload your running AI client using the
[session reload instructions](../README.md#reload-an-existing-session). Ask it to
search with the thunderbird MCP, read a result, and return its reference. The
same reference can be pasted into a later session.

## Data and configuration paths

| Installation | Default local index |
| --- | --- |
| Source checkout | `mail-index.sqlite` in the checkout |
| Installed package on Linux | `$XDG_DATA_HOME/thunderbird-mcp/mail-index.sqlite`, or `~/.local/share/thunderbird-mcp/mail-index.sqlite` |
| Installed package on macOS | `$XDG_DATA_HOME/thunderbird-mcp/mail-index.sqlite` if set, otherwise `~/Library/Application Support/thunderbird-mcp/mail-index.sqlite` |
| Installed package on Windows | An absolute `XDG_DATA_HOME` if set, otherwise `%LOCALAPPDATA%\thunderbird-mcp\mail-index.sqlite` |

`TB_MAIL_INDEX_DB` overrides the index path. The outbox is stored beside the
index unless `TB_OUTBOX_DB` is set. Mail databases contain private mail and drafts;
they are not part of the public release. Moving between a checkout and a wheel
uses different default data directories: set explicit database paths if you want
both installations to use the same existing index and saved drafts. Use absolute
paths for `TB_PROFILE`, `TB_MAIL_INDEX_DB`, and `TB_OUTBOX_DB` when sharing settings
across sessions; relative paths depend on each process's working directory.

Client configuration paths are listed in the [README](../README.md#start-using-it).
Credentials stay in the system keyring and are not written to those files.

## Native Windows setup

In PowerShell, after installing Python and uv:

```powershell
git clone https://github.com/simonjamescarroll/thunderbirdmcp.git
Set-Location thunderbirdmcp
uv sync --locked
uv run thunderbird-mcp-setup --clients codex claude opencode
uv run thunderbird-mcp-setup --clients codex claude opencode --apply
uv run tbmail accounts
uv run tbmail reindex
```

Profile discovery uses `%APPDATA%\Thunderbird\profiles.ini`, as described in
[Thunderbird's profile documentation](https://support.mozilla.org/en-US/kb/profiles-where-thunderbird-stores-user-data).
For a different profile, set `$env:TB_PROFILE = 'C:\path\to\profile'` before
starting the CLI or client. Windows setup puts terminal `.cmd` launchers and
Python entry scripts in `%LOCALAPPDATA%\thunderbird-mcp\bin`; add that folder to
PATH or use `uv run tbmail` in the checkout. MCP entries execute the chosen
Python interpreter directly, preserving argument boundaries and the caller's
working directory. They do not depend on a shell or a `.cmd` file association.

Installed-wheel data defaults to
`%LOCALAPPDATA%\thunderbird-mcp\mail-index.sqlite`; the fallback is
`%USERPROFILE%\AppData\Local`. An absolute `XDG_DATA_HOME` or `TB_MAIL_INDEX_DB`
still takes precedence. Source checkouts retain their existing index path.
Config files and backups use the Windows user directory's inherited ACL;
POSIX permission bits do not represent Windows ACL guarantees.

The existing `password-set` and OAuth commands use Python keyring's
[Windows Credential Locker backend](https://keyring.readthedocs.io/en/latest/).
Run them under the same logged-in Windows account as your AI client. CI imports
the native backend but uses a null keyring for application checks; it does not
prove that a particular desktop login can access its credentials.

`scripts/test_windows_install.py --wheel PATH --constraints REQUIREMENTS`
creates a fresh environment, discovers a synthetic Windows profile, exercises
the native launcher and real stdio MCP search/read/reference/draft workflow, and
checks that the source profile is unchanged. Dependency installation can access
the package index; subsequent application checks block external connections.
No live message is sent.

If [automatic profile discovery](#which-thunderbird-profile-is-read) selects the
wrong profile, set `TB_PROFILE` to
the directory containing Thunderbird's `prefs.js`. Thunderbird's Troubleshooting
Information page shows its profile directory. Keep that environment setting when
starting both terminal commands and your AI client; setting it in one shell does
not change other already-running processes. Some clients filter inherited
variables: add nonsecret path settings such as `TB_PROFILE` and `TB_MAIL_INDEX_DB`
to the `thunderbird` server's environment configuration when needed, using your
client's supported format. `TB_ACCOUNT` selects a default account; individual
commands can use `--account`.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Profile not found | The message lists the [places that were searched](#which-thunderbird-profile-is-read). Set `TB_PROFILE` to the profile directory and run `tbmail status`. |
| `tbmail reindex` says no mail folders were found, or `tbmail accounts` says no accounts are configured | The profile in use is empty. `tbmail status` shows which one it is; if Thunderbird uses another (Snap, Flatpak, a second profile), set `TB_PROFILE` to it. |
| `tbmail reindex` says the index was built from another profile | Discovery now finds a different profile than the one indexed. Set `TB_PROFILE` to the profile named first to keep the index, or run `tbmail reindex --full` to rebuild it from the one in use ([details](#which-thunderbird-profile-is-read)). |
| Thunderbird is a Snap or Flatpak | Both are found automatically; see the [notes for confined installations](#which-thunderbird-profile-is-read). |
| `tbmail reindex` reports `folders_kept` | Indexed folders were not found, and neither was the mail directory they came from (unmounted, moved, or another profile is in use). Nothing was removed. Set `TB_PROFILE` for that process too (for an AI client, in the `thunderbird` server's environment); `tbmail status` shows the profile in use. `tbmail reindex --full` drops them instead. |
| Local search has no recent messages | Let Thunderbird download the folders, then run `tbmail reindex`; use `--live` for current server mail. |
| A folder shows more or fewer messages than in Thunderbird | Run `tbmail folders`: it shows what is indexed, what the folder's file holds and what Thunderbird lists. For IMAP folders kept as mbox, mail deleted in Thunderbird is left out and mail not downloaded is listed by its headers. Where a folder's summary cannot be used, deleted or moved mail stays indexed until you compact the folder in Thunderbird and run `tbmail reindex`. See the [FAQ](faq.md#why-does-a-folder-list-more-or-fewer-messages-than-thunderbird-shows). |
| One mailbox must be searchable right away | Run `tbmail reindex --folder NAME` with a name from `tbmail folders`; only that folder is parsed. |
| Maildir profile | Reindex to discover `cur` and `new` files. Temporary files are excluded. |
| Credential or keyring error | Run from your logged-in desktop session and set credentials for the selected account and protocol. |
| OAuth account cannot sign in | Use `tbmail auth-guide` and `tbmail auth-status`; check app registration, scopes, expiry and provider/tenant policy. |
| Agent cannot see mail tools | Check setup selected that client, then reconnect/reload it. A project-specific MCP entry can override the global registration. |
| Agent sees the old tools | Reconnect after upgrading; compare with `tbmail tools` under the same tool profile. |
| Reindex times out inside an agent | Run `tbmail reindex --embeddings` in a shell or the indexing service. |
| Private IMAP reference expires | Search live mail again after folder moves or account changes. Use local message references for durable citations. |

If setup succeeds or a problem remains, file an
[installation report](https://github.com/simonjamescarroll/thunderbirdmcp/issues/new?template=installation-feedback.yml).
Share versions, commands, and sanitized errors. Do not attach mail bodies,
database files, credentials, client configuration files, or private profile paths.
