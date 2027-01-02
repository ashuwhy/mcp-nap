<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ashuwhy/mcp-nap/main/assets/wordmark-dark.svg">
    <img src="https://raw.githubusercontent.com/ashuwhy/mcp-nap/main/assets/wordmark-light.svg" alt="mcp-nap" width="400">
  </picture>
</h1>

Your MCP servers sleep until you call a tool.

[![PyPI](https://img.shields.io/pypi/v/mcp-nap)](https://pypi.org/project/mcp-nap/)
[![npm](https://img.shields.io/npm/v/mcp-nap)](https://www.npmjs.com/package/mcp-nap)
[![tests](https://github.com/ashuwhy/mcp-nap/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/ashuwhy/mcp-nap/actions/workflows/test.yml)
[![MIT license](https://img.shields.io/pypi/l/mcp-nap)](https://github.com/ashuwhy/mcp-nap/blob/main/LICENSE)

<img src="https://raw.githubusercontent.com/ashuwhy/mcp-nap/main/assets/demo.webp" alt="Six MCP servers all running. mcp-nap sweeps across and puts them to sleep, then wakes only the one being used. Five sessions of four servers go from 3984 MB to 42 MB." width="800">

Claude Code, Cursor and VS Code each start their own copies of every stdio MCP server long before anything calls one, and keep them running. mcp-nap stands in for each server, answers the client's startup requests from a cache, and starts the real server only when one of its tools is called. After 10 quiet minutes it stops it again.

It saves memory, not tokens: the model sees the same tool list either way. It's one 800 KB program that holds about 2 MB per sleeping server.

## Check first

```bash
uvx mcp-nap doctor
```

It lists the server copies running right now and the memory they hold, and changes nothing. If you have Node and no uv, `npx mcp-nap doctor` is the same program. An example, with made-up numbers:

```text
Claude Code  ~/.claude.json
  playwright  3 copies  bare               612 MB
  shadcn      3 copies  2 asleep, 1 awake  131 MB
  mui         not running
Cursor  ~/.cursor/mcp.json
  playwright  1 copy  bare  204 MB
VS Code  no mcp.json

Left by closed sessions: 2 copies, 380 MB
  playwright  pids 4121 5550
Total: 9 copies, 1327 MB
```

`bare` runs without mcp-nap, `asleep` is a wrapper with no server under it, `awake` has one. It prints server names but never a command line or an env value, so you can paste it in an issue.

## Install

```bash
uvx mcp-nap setup
```

It finds your Claude Code, Cursor and VS Code servers, shows what would change and asks before it touches anything. On yes it installs mcp-nap with `uv tool install`, backs up each config and wraps every stdio server in it. Then restart the client, the exact step is under [Clients](#clients). `mcp-nap setup --undo` puts it all back.

No uv? [Install it](https://docs.astral.sh/uv/getting-started/installation/), or use `pipx install mcp-nap && mcp-nap setup`, or npm:

```bash
npx mcp-nap setup
```

This needs Node 18 or newer. npm may delete the copy that npx runs, so `setup` keeps one in `~/.local/share/mcp-nap` and your configs start that. It doesn't put `mcp-nap` on your PATH, so type `npx mcp-nap` wherever this page says `mcp-nap`. To update, run `npx mcp-nap@latest setup`.

### Let Claude do it

Paste this into Claude Code, Cursor or VS Code chat:

```text
Set up mcp-nap for me: https://github.com/ashuwhy/mcp-nap
It keeps my MCP servers asleep until one is needed, so they stop using my RAM.

1. Run `uv tool install mcp-nap`. If I don't have uv, install it first from https://docs.astral.sh/uv. If mcp-nap is not found afterwards, run `uv tool update-shell` and open a new shell.
2. Run `mcp-nap setup`. It only shows what would change. Show me that and ask if I want all of it, and whether servers I add later should be wrapped automatically. Never print any keys or env values, and don't edit the config files yourself.
3. If I want all of it, run `mcp-nap setup --wrap-new --yes` if I said yes to automatic wrapping, `mcp-nap setup --yes` if I didn't. If I want only some, run `mcp-nap wrap NAME...`, with `--client cursor` or `--client vscode` for those two. Automatic wrapping is turned on by `setup`, which wraps everything, so if I want both, run `mcp-nap setup --wrap-new --yes` and then `mcp-nap unwrap` the ones I left out.
4. Tell me in simple words what changed, what I have to restart, and that `mcp-nap setup --undo` puts it all back.
```

### Added a server later?

`setup` asks `Wrap servers you add later automatically?` and Enter means yes. To turn it on without the questions:

```bash
mcp-nap setup --wrap-new --yes
```

That wraps what isn't wrapped yet and adds a `SessionStart` hook to `~/.claude/settings.json` (or `$CLAUDE_CONFIG_DIR/settings.json`), after a backup. When a session starts, the hook runs `mcp-nap wrap-new`. It wraps the servers added since the last wrap, in any client you have wrapped before, and tells you which. The ones you left out of `wrap`, or unwrapped, stay as they are.

In the session that does the wrapping, the first prompt waits, about 1.3 s for each new Claude Code server here. These servers get `--idle 0`, so each stays on after its first call. For the stop after 10 quiet minutes, wrap it again by hand (add `--client` for Cursor or VS Code):

```bash
mcp-nap unwrap X && mcp-nap wrap X
```

If you only want to be told, run `mcp-nap setup --remind --yes`. That hook, `mcp-nap remind`, says when a server isn't wrapped or when your copy of a [`.mcp.json` server](#servers-in-a-repos-mcpjson) is out of date, and changes nothing. `mcp-nap setup --undo` takes out either one. Both need Claude Code 2.1.139 or newer. Without a hook, run `mcp-nap setup` again after adding a server.

### One client or a few servers

```bash
mcp-nap wrap                         # every Claude Code server
mcp-nap wrap playwright shadcn       # only these
mcp-nap wrap --client cursor         # or --client vscode
mcp-nap wrap --dry-run               # say what would change, and stop
```

A server that looks like it drives a browser (Playwright, Puppeteer, Chrome DevTools) is wrapped with `--idle 0`: it still sleeps until its first call, then stays on so it keeps its page. Other servers that hold state need that flag from you, see [Servers that keep state](#servers-that-keep-state).

### Servers in a repo's `.mcp.json`

A repo can bring its own servers in a `.mcp.json`, and Claude Code starts those in every session too. `setup` and plain `wrap` leave them alone, so to make them sleep, run this from anywhere in the repo:

```bash
mcp-nap wrap --project               # every server in it that you approved
mcp-nap wrap --project postgres      # only this one
mcp-nap unwrap --project             # take your copies out again
```

The file itself stays as it is, so nothing changes for your team. You get a private copy of each server that runs through mcp-nap, and Claude Code uses your copy instead of the shared one with the same name, in the whole repo and in its worktrees. Claude Code never asks you to approve a private server, so `wrap --project` first asks it which ones you have approved, which starts each of those once, and it leaves the rest alone. `--idle` and `--dry-run` work here too.

Your copy doesn't follow `.mcp.json` by itself. When somebody changes a server there or takes it out, `mcp-nap doctor` and [the hook](#added-a-server-later) tell you which of your copies is out of date and which command to run, and they change nothing about it themselves. They only look at the repo they run in, so you hear about another repo when you start a session there.

Two things can surprise you:

- `claude mcp list` warns about "Conflicting scopes" for every copy, because the name is now there twice, and Claude Code's docs say that `/mcp` does the same. You can ignore the warning, but don't run the `claude mcp remove NAME -s project` that it suggests, because that takes the server out of the `.mcp.json` your team shares.
- A subfolder can have a `.mcp.json` of its own, and your copy also hides a server with the same name in there. If you run `wrap --project` from that subfolder it sees the file and leaves the server alone, but from the root of the repo it can't see it.

## What it saves

Four `npx` servers (mui, shadcn, playwright, chrome-devtools), sitting idle on a 16 GB Mac:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ashuwhy/mcp-nap/main/assets/chart-dark.svg">
  <img src="https://raw.githubusercontent.com/ashuwhy/mcp-nap/main/assets/chart-light.svg" alt="Memory one session holds while idle with 4 MCP servers: 1124 MB bare, 8 MB with mcp-nap" width="800">
</picture>

| open sessions | without | with mcp-nap |
|---|---|---|
| 1 | 1124 MB | 8 MB |
| 3 | 3365 MB | 25 MB |
| 5 | 3984 MB | 42 MB |

The price is the first call to a sleeping server: 0.6 to 1.1 s for three of these, and 2.6 s for playwright, whose first call takes 0.7 s anyway. macOS was compressing memory during the 3 and 5 session runs, so the "without" numbers there read low. The full tables, the method and how to rerun it are in [bench/README.md](https://github.com/ashuwhy/mcp-nap/blob/main/bench/README.md).

## Clients

Checked against Claude Code 2.1, Cursor 3.35 and VS Code 1.146 on macOS. All three change how they run servers often.

### Claude Code

Every session starts every stdio server and keeps it until the session ends, so five open sessions hold five idle copies of each. `mcp-nap wrap` edits the user servers in `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`) through `claude mcp`, because live sessions write that file too. The servers in a repo's `.mcp.json` need [`--project`](#servers-in-a-repos-mcpjson), and one you added with plain `claude mcp add`, without `-s user`, can't be wrapped yet, because Claude Code keeps it in its local scope. Then:

> Restart open Claude Code sessions to pick this up.

Changing a server there means removing it and adding it back, so one that `claude mcp add-json` would refuse is left alone, and `wrap` says which. In Claude Code 2.1.358 that is:

- a name that starts with `-` or has anything but letters, digits, `-` and `_`, or one of the reserved names `claude-in-chrome`, `computer-use` and `workspace`
- an empty command, or an `env` value that isn't a string
- a `timeout` that isn't a whole number above 0, or an `alwaysLoad` that isn't `true` or `false`

### Cursor

As soon as a signed-in window opens, Cursor starts every enabled server, before any chat, and keeps it until you quit. A second window or workspace can add more copies. `mcp-nap wrap --client cursor` edits `~/.cursor/mcp.json` (`%USERPROFILE%\.cursor\mcp.json` on Windows). Then:

> Cursor starts the new command by itself, but copies already running keep the old one: toggle each changed server off and on in Cursor Settings > Tools & MCP, or quit and reopen Cursor.

Project `.cursor/mcp.json` files are not touched.

### VS Code

Chat in VS Code 1.146 runs on the Copilot agent host, which starts a full set of servers for every chat session and keeps it until you delete the chat or quit. Archiving a chat doesn't stop its set. Opening an empty new chat starts one more, dropped after 5 minutes if you never type. Wrapped, every one of those copies is a sleeping 2 MB wrapper, and the real server runs only around a tool call.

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
  "args": ["playwright", "--idle", "0", "--", "npx", "-y", "@playwright/mcp@latest"]
}
```

`--idle 0` keeps the browser on between calls. `wrap` and `setup` add it for you, here you add it yourself.

The first argument names the log and the cache, so give each server its own. If the client doesn't see your shell's PATH, use the full path that `command -v mcp-nap` prints. (`wrap` already writes the full path.) With npx that is `~/.local/share/mcp-nap/mcp-nap`, written out in full, and the file is there once `setup` or `wrap` has wrapped a server.

## How it works

The first time a wrapped server runs, mcp-nap starts it, passes everything through, and saves its `initialize`, `tools/list`, resource and prompt list replies under `~/.cache/mcp-nap` (`$XDG_CACHE_HOME` if set). After that, a new session gets those replies from the cache and the server stays off. Resource subscriptions and the log level, which Cursor and VS Code send on connect, are taken by mcp-nap and handed to the server when it starts. The first other request, usually a tool call, starts it. It stops again after 10 minutes with nothing in flight.

If the server's command or its entry script changes, the cache is refilled on the next start. If the lists change anyway, mcp-nap sends `list_changed` and the client refetches. A changed env value does not refill the cache, because mcp-nap can't tell the variables in your config from the rest of its environment: a new session starts with the old lists, and they are corrected when the server next starts.

## What sleeping costs

- The first call after a stop waits for the server to start: 0.6 to 1.1 s for three of the npx servers above, 2.6 s for playwright.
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
mcp-nap unwrap --project         # your copies for one repo, run it in there
```

That gives every wrapped server its own command back, and `setup --undo` also takes the `SessionStart` hook out. It leaves the copies that `wrap --project` made, but it lists the folders that still have some, so you can run the last line in each. If you used npx, those copies still start the program in `~/.local/share/mcp-nap` (or under `$XDG_DATA_HOME`), so `setup --undo` leaves it there, and you can delete that folder when no server uses it any more. Env edits you made to a wrapped entry after `wrap` are kept. Or quit the client and copy the backup back over the config. `wrap` printed its path; it sits next to the config as `.claude.json.mcp-nap-<date>-<time>` or `mcp.json.mcp-nap-<date>-<time>`.

For Claude Code, changing a server means removing it and adding it back, so a run killed in between leaves it out of the config. mcp-nap notes which one, and the next `setup`, `wrap` or `unwrap` for Claude Code, or the next session start with the `wrap-new` hook, puts it back. The backup has it too.

`claude mcp add-json` keeps only the keys Claude Code knows. If you wrote others into an entry by hand, such as `description` or `cwd`, they are gone after `wrap`, and `unwrap` doesn't bring them back. The backup has them.

## http and sse servers

They are left alone in every client. For Claude Code, mcp-nap edits the config through `claude mcp remove` and `claude mcp add-json`, because live sessions write `~/.claude.json` too, and removing an http or sse server would also delete its OAuth login. Re-adding a server moves it to the end of the list, so if an http server sits between stdio servers, the stdio servers after it end up after it in the file. `wrap` prints a note when that happens. The order doesn't change how Claude Code runs them.

## Limits

- macOS, Linux and Windows, each on x86-64 and arm64. The numbers above are from macOS.
- On Windows and Linux, `setup`, `wrap-new` and `setup --undo` were run against a real Claude Code 2.1.358 on x86-64: the native install on both, and npm's on Windows. Tools were called through wrapped servers there too, and on arm64, but a small stand-in on the same machine answered in place of the Claude API. Nobody was signed in, so a normal signed-in session on Windows or Linux is still untried.
- On Windows, leaving Claude Code while the hook is still wrapping a new server can cut the wrap off. The server is then out of the config until the next session starts and the hook puts it back. On macOS and Linux the wrap finishes by itself.
- `--client cursor` and `--client vscode` were run against the real apps on macOS only. Their tests pass on Linux and Windows too.
- `wrap --project` was run against a real Claude Code 2.1.358 on macOS only so far.
- `npx mcp-nap setup` and its `--undo` were run on macOS only so far.
- Stdio servers only.
- Without `--client`, `wrap` needs the `claude` CLI on PATH.
- For Claude Code, `wrap`, `unwrap`, `setup` and `wrap-new` pass each server's entry, env values included, to `claude mcp add-json` as a command-line argument. For about a second per server, another user on the same machine can read it in `ps`.

## Contributing

`cargo build && python3 -m unittest` runs the tests. [CONTRIBUTING.md](https://github.com/ashuwhy/mcp-nap/blob/main/CONTRIBUTING.md) has the rest, with a few good places to start. If something broke, [open an issue](https://github.com/ashuwhy/mcp-nap/issues/new/choose).

## License

[MIT](https://github.com/ashuwhy/mcp-nap/blob/main/LICENSE)
