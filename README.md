<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/wordmark-dark.svg">
    <img src="assets/wordmark-light.svg" alt="mcp-nap" width="400">
  </picture>
</h1>

Your MCP servers sleep until you call a tool.

[![PyPI](https://img.shields.io/pypi/v/mcp-nap)](https://pypi.org/project/mcp-nap/)
[![tests](https://github.com/ashuwhy/mcp-nap/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/ashuwhy/mcp-nap/actions/workflows/test.yml)
[![MIT license](https://img.shields.io/pypi/l/mcp-nap)](https://github.com/ashuwhy/mcp-nap/blob/main/LICENSE)

<img src="assets/demo.webp" alt="Six MCP servers all running. mcp-nap sweeps across and puts them to sleep, then wakes only the one being used. Five sessions of four servers go from 3836 MB to 447 MB." width="800">

Claude Code, Cursor and VS Code each start their own copies of every stdio MCP server long before anything calls one, and keep them running. mcp-nap stands in for each server, answers the client's startup requests from a cache, and starts the real server only when one of its tools is called. After 10 quiet minutes it stops it again.

It saves memory, not tokens: the model sees the same tool list either way. It's one Python file with no dependencies.

## Install

```bash
uvx mcp-nap setup
```

It finds your Claude Code, Cursor and VS Code servers, shows what would change and asks before it touches anything. On yes it installs mcp-nap with `uv tool install`, backs up each config and wraps every stdio server in it. Then restart the client, the exact step is under [Clients](#clients). `mcp-nap setup --undo` puts it all back.

No uv? [Install it](https://docs.astral.sh/uv/getting-started/installation/), or use `pipx install mcp-nap && mcp-nap setup`.

### Let Claude do it

Paste this into Claude Code, Cursor or VS Code chat:

```text
Set up mcp-nap for me: https://github.com/ashuwhy/mcp-nap
It keeps my MCP servers asleep until one is needed, so they stop using my RAM.

1. Run `uv tool install mcp-nap`. If I don't have uv, install it first from https://docs.astral.sh/uv. If mcp-nap is not found afterwards, run `uv tool update-shell` and open a new shell.
2. Run `mcp-nap setup`. It only shows what would change. Show me that and ask if I want all of it. Never print any keys or env values, and don't edit the config files yourself.
3. If I say yes, run `mcp-nap setup --yes`. If I want only some, run `mcp-nap wrap NAME...`, with `--client cursor` or `--client vscode` for those two.
4. Tell me in simple words what changed, what I have to restart, and that `mcp-nap setup --undo` puts it all back.
```

### One client or a few servers

```bash
mcp-nap wrap                         # every Claude Code server
mcp-nap wrap playwright shadcn       # only these
mcp-nap wrap --client cursor         # or --client vscode
mcp-nap wrap --dry-run               # say what would change, and stop
```

A server that looks like it drives a browser (Playwright, Puppeteer, Chrome DevTools) is wrapped with `--idle 0`: it still sleeps until its first call, then stays on so it keeps its page. Other servers that hold state need that flag from you, see [Servers that keep state](#servers-that-keep-state).

## What it saves

Four `npx` servers (mui, shadcn, playwright, chrome-devtools), sitting idle on a 16 GB Mac:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/chart-dark.svg">
  <img src="assets/chart-light.svg" alt="Memory one session holds while idle with 4 MCP servers: 948 MB bare, 89 MB with mcp-nap" width="800">
</picture>

| open sessions | without | with mcp-nap |
|---|---|---|
| 1 | 948 MB | 89 MB |
| 3 | 2635 MB | 268 MB |
| 5 | 3836 MB | 447 MB |

The price is the first call to a sleeping server: about half a second for three of these, 1.1 s for playwright. macOS was compressing memory during the 3 and 5 session runs, so the "without" numbers there read low. The full tables, the method and how to rerun it are in [bench/README.md](https://github.com/ashuwhy/mcp-nap/blob/main/bench/README.md).

## Clients

Checked against Claude Code 2.1, Cursor 3.29 and VS Code 1.146 on macOS. All three change how they run servers often.

### Claude Code

Every session starts every stdio server and keeps it until the session ends, so five open sessions hold five idle copies of each. `mcp-nap wrap` edits the user servers in `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) through `claude mcp`, because live sessions write that file too. Then:

> Restart open Claude Code sessions to pick this up.

### Cursor

As soon as a signed-in window opens, Cursor starts every enabled server, before any chat, and keeps it until you quit. A second window or workspace can add more copies. `mcp-nap wrap --client cursor` edits `~/.cursor/mcp.json` (`%USERPROFILE%\.cursor\mcp.json` on Windows). Then:

> Cursor starts the new command by itself, but copies already running keep the old one: toggle each changed server off and on in Cursor Settings > Tools & MCP, or quit and reopen Cursor.

Project `.cursor/mcp.json` files are not touched.

### VS Code

Chat in VS Code 1.146 runs on the Copilot agent host, which starts a full set of servers for every chat session and keeps it until you delete the chat or quit. Archiving a chat doesn't stop its set. Opening an empty new chat starts one more, dropped after 5 minutes if you never type. Wrapped, every one of those copies is a sleeping 22 MB wrapper, and the real server runs only around a tool call.

`mcp-nap wrap --client vscode` edits the default profile's `mcp.json`: `~/Library/Application Support/Code/User/mcp.json` on macOS, `%APPDATA%\Code\User\mcp.json` on Windows, `~/.config/Code/User/mcp.json` on Linux (or under `$XDG_CONFIG_HOME`). Then:

> VS Code picks up the new command in each chat the next time you send a message in it, or quit and reopen VS Code.

- A server with `"sandboxEnabled": true` is left alone: the sandbox would not let mcp-nap write its cache.
- On the older Local harness (`chat.defaultToCopilotHarness` off), VS Code already starts servers on first use, so mcp-nap only adds the idle stop. That harness also needs `rg` (ripgrep) on PATH to start any sandboxed server, wrapped or not; without it the server exits with `ripgrep (rg) not found`.
- Other profiles, VS Code Insiders and workspace `.vscode/mcp.json` files are not touched.

### Cursor and VS Code config files

`wrap` and `unwrap` write the file the way it was laid out (indent, line endings, key order), so `unwrap` gives back the same bytes. A file laid out by hand gets reformatted once, with a note that the backup has it as it was. A file with comments or trailing commas is refused and left as it is, since those would be lost.

### Any other client

mcp-nap is a plain stdio server, so any client that runs stdio servers can use it. Put it in front of the server's command:

```json
"playwright": {
  "command": "mcp-nap",
  "args": ["playwright", "--", "npx", "-y", "@playwright/mcp@latest"]
}
```

The first argument names the cache file, so give each server its own. If the client doesn't see your shell's PATH, use the full path that `command -v mcp-nap` prints. (`wrap` already writes the full path.)

## How it works

The first time a wrapped server runs, mcp-nap starts it, passes everything through, and saves its `initialize`, `tools/list`, resource and prompt list replies under `~/.cache/mcp-nap` (`$XDG_CACHE_HOME` if set). After that, a new session gets those replies from the cache and the server stays off. Resource subscriptions and the log level, which Cursor and VS Code send on connect, are taken by mcp-nap and handed to the server when it starts. The first other request, usually a tool call, starts it. It stops again after 10 minutes with nothing in flight.

If the server's command or its entry script changes, the cache is refilled on the next start. If the lists change anyway, mcp-nap sends `list_changed` and the client refetches.

## What sleeping costs

- The first call after a stop waits for the server to start, about half a second for the npx servers above.
- No completions while asleep: `completion/complete` gets an empty list until something wakes the server.
- No resource updates while asleep. Subscriptions are kept and passed on at the next start, but nothing is running to notice a change in between.
- State the server holds dies at the stop, below.

## Servers that keep state

A server that holds state between calls loses it when it stops. `wrap` and `setup` keep browser servers on after their first call. For any other server that holds state, say so with `--idle 0`:

```bash
mcp-nap unwrap notebook && mcp-nap wrap notebook --idle 0
```

`--idle N` sets any other timeout in seconds.

## Servers whose login expires

Some servers keep an OAuth token that dies on a schedule, and every call then fails with `invalid_grant` until you run the server's own login command. `--reauth ARG` does that for you: on such a failure it runs `<command> ARG`, opens the first https URL it prints, and restarts the server once the login exits cleanly. `wrap` doesn't set it, so add it by hand:

```json
"google-docs": {
  "command": "mcp-nap",
  "args": ["google-docs", "--reauth", "auth", "--", "google-docs-mcp"]
}
```

## Undo

```bash
mcp-nap setup --undo             # every client
mcp-nap unwrap                   # Claude Code only, or --client cursor, --client vscode
```

That puts every wrapped server back as it was. Env edits you made to a wrapped entry after `wrap` are kept. Or quit the client and copy the backup back over the config. `wrap` printed its path; it sits next to the config as `.claude.json.mcp-nap-<date>-<time>` or `mcp.json.mcp-nap-<date>-<time>`.

## http and sse servers

They are left alone in every client. For Claude Code, mcp-nap edits the config through `claude mcp remove` and `claude mcp add-json`, because live sessions write `~/.claude.json` too, and removing an http or sse server would also delete its OAuth login. Re-adding a server moves it to the end of the list, so if an http server sits between stdio servers, the stdio servers after it end up after it in the file. `wrap` prints a note when that happens. The order doesn't change how Claude Code runs them.

## Limits

- macOS, Linux and Windows. The numbers above are from macOS. On Linux (a Debian container, node 22, Python 3.11) the tests pass and one `bench/measure.py --sessions 1 --reps 1` run gave 841 MB bare against 42 MB with `uv tool install`.
- On Windows 11 (arm64, Python 3.9 and 3.13, node 22) the tests pass, and a wrapped `npx` filesystem server starts on the first tool call and leaves no `cmd.exe` or `node.exe` behind after the idle stop, after the session closes, or after the wrapper is killed. Not yet tried there: `wrap` against a real Claude Code install, and Claude Code starting the `mcp-nap` console script. If `claude` is npm's `claude.cmd`, cmd.exe may expand a `%NAME%` inside an env value as `wrap` passes it through.
- `--client cursor` and `--client vscode` were run against the real apps on macOS only. Their tests pass on Linux and Windows too.
- Stdio servers only.
- Without `--client`, `wrap` needs the `claude` CLI on PATH.
- Without `--client`, `wrap` and `unwrap` pass each server's entry, env values included, to `claude mcp add-json` as a command-line argument. For about a second per server, another user on the same machine can read it in `ps`.

## Contributing

`python3 -m unittest` runs the tests, nothing to install. [CONTRIBUTING.md](https://github.com/ashuwhy/mcp-nap/blob/main/CONTRIBUTING.md) has the rest, with a few good places to start. If something broke, [open an issue](https://github.com/ashuwhy/mcp-nap/issues/new/choose).

## License

[MIT](https://github.com/ashuwhy/mcp-nap/blob/main/LICENSE)
