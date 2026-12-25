# Security

## Reporting a problem

Report it privately: open the [Security tab](https://github.com/ashuwhy/mcp-nap/security) and click "Report a vulnerability". Please don't open a public issue for it. Leave keys and tokens out of anything you paste.

Fixes go into the latest release only. Update with `uv tool upgrade mcp-nap` or `pipx upgrade mcp-nap`.

## What mcp-nap touches

It makes no network connections of its own. It starts your servers, `claude mcp` when it edits Claude Code, `uv` when `setup` was run through `uvx` (to install mcp-nap), and with `--reauth` your server's login command and your browser.

### Config files

Only `setup`, `wrap` and `unwrap` change these. `doctor` and `remind` read them and write nothing:

- Claude Code: `~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`, through `claude mcp`.
- Cursor: `~/.cursor/mcp.json`.
- The reminder: `settings.json` in `~/.claude`, or in `$CLAUDE_CONFIG_DIR`. Only `setup` changes it, to add the hook that runs `mcp-nap remind` when you say yes or pass `--remind`, and to take it out with `--undo`.
- VS Code: the default profile's `mcp.json`, in `~/Library/Application Support/Code/User` on macOS, `%APPDATA%\Code\User` on Windows, and `$XDG_CONFIG_HOME/Code/User` or `~/.config/Code/User` on Linux.

For Cursor, VS Code and `settings.json` it writes a temporary file next to the config, readable only by you, gives it the config's permissions and moves it into place.

### Backups

Before a change, the whole config is copied next to itself as `<name>.mcp-nap-<date>-<time>`. A backup holds whatever the config held, API keys included, and has the same permissions, so if others can read the config they can read the backup. mcp-nap never deletes backups.

### Cache and logs

Both are in `~/.cache/mcp-nap`, or `$XDG_CACHE_HOME/mcp-nap`. On macOS and Linux the folder is mode 0700 and the files 0600. On Windows mcp-nap sets no permissions, so they get those of the folder they are in.

- `<name>-<hash>.json` is the cache, one for each command: the server's command and arguments, which can carry a token, and its `initialize`, tool, resource and prompt list replies. The entry's `env` is not written to it.
- `<name>.log` is the server's stderr, so it holds whatever the server prints. It is emptied at a server start once it passes 1 MB. When a server exits or fails to start, its last lines go into the error your client shows.

## Known exposure through `ps`

- For Claude Code, `setup`, `wrap` and `unwrap` pass server entries, `env` values included, to `claude mcp add-json` as a command-line argument. For about a second per server, another user on the same machine can read it in `ps`.
- A wrapped server's arguments are also on mcp-nap's own command line, for as long as it runs, asleep or not. A token passed in `args` shows there.
