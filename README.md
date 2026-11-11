# mcp-nap

Claude Code starts every stdio MCP server with every session, so five open sessions hold five idle copies of each server. mcp-nap stands in for each server, answers the tool list from a cache, and starts the real server only when one of its tools is called.

```bash
uv tool install mcp-nap && mcp-nap wrap
```

Then restart open Claude Code sessions. `wrap` rewrites every stdio server in your user config (`~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`) to run through mcp-nap, and prints where it saved a backup first. Name servers to wrap only those: `mcp-nap wrap playwright shadcn`.

To try it without installing:

```bash
uvx mcp-nap wrap
```

That works, but uvx stays running as the parent of every wrapped server, so each one costs about 56 MB instead of 22 MB. With four servers that is 223 MB per session instead of 89 MB. Install it with `uv tool install` (or `pipx install mcp-nap`) once you keep it.

## What it saves

Measured on my laptop with four npx servers (mui, shadcn, playwright, chrome-devtools) per session. A session here is what Claude Code does at startup: spawn every server, initialize, list tools, then sit idle.

```
machine: Darwin arm64, 16 GB RAM, 6026 MB free at start, Python 3.15.2, node v22.16.0
uv 0.10.2, uv tool install picked Python 3.13.5
env: npm_config_prefer_offline=true npm_config_update_notifier=false CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS=1 CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS=1
```

Resident memory, 4 servers per session, wrapper cache warm:

| sessions | bare | mcp-nap (uv tool install) | mcp-nap (python3 mcp_nap.py) | mcp-nap (uvx) |
|---|---|---|---|---|
| 1 | 948 MB (948 MB/session) | 89 MB (89 MB/session) | 75 MB (75 MB/session) | 222 MB (222 MB/session) |
| 3 | 2635 MB (878 MB/session) | 268 MB (89 MB/session) | 228 MB (76 MB/session) | 668 MB (223 MB/session) |
| 5 | 3836 MB (767 MB/session) | 447 MB (89 MB/session) | 379 MB (76 MB/session) | 1115 MB (223 MB/session) |

- mcp-nap (uv tool install) wrapper: 22.4 MB per wrapped server
- mcp-nap (python3 mcp_nap.py) wrapper: 19.0 MB per wrapped server
- mcp-nap (uvx) wrapper: 55.7 MB per wrapped server, uvx stayed as parent in 20 of 20
- memory pressure at 3 sessions, bare: the compressor grew 486 MB while measuring, so that cell reads up to that much low
- memory pressure at 5 sessions, bare: the compressor grew 826 MB while measuring, so that cell reads up to that much low

Delay, median of 3 runs (nap = python3 mcp_nap.py; cold = no mcp-nap cache yet, asleep = warm cache, server not started):

| server | bare start | nap start cold | nap start warm | uv tool start warm | uvx start warm | bare call | nap call asleep |
|---|---|---|---|---|---|---|---|
| mui | 515 ms | 517 ms | 34 ms | 33 ms | 73 ms | 6 ms | 541 ms |
| shadcn | 536 ms | 531 ms | 33 ms | 28 ms | 69 ms | 8 ms | 504 ms |
| playwright | 523 ms | 532 ms | 34 ms | 29 ms | 72 ms | 927 ms | 1.1 s |
| chrome-devtools | 593 ms | 600 ms | 33 ms | 28 ms | 68 ms | 12 ms | 568 ms |

The bare cells at 3 and 5 sessions were measured while macOS was compressing pages, so they read low and the saving there is larger than shown. The 1-session row had no pressure.

The delay is paid on the first call to a server after it went to sleep, then calls run at the bare speed until it idles out. Startup gets faster, because the tool list comes from the cache instead of a fresh node process.

To rerun it on your machine (needs uv and node, about 5 minutes):

```bash
python3 bench/measure.py
```

It builds the wheel from the checkout, installs it with `uv tool install` into a temp dir, uses its own temp cache, and skips a session count when there isn't free memory for it. `--sessions 1,3` and `--reps 1` make it shorter; `--skip-uv` runs only bare and `python3 mcp_nap.py`.

RSS counts shared pages (the node binary, libc) once per process, so every column reads high. Read the difference between columns, not the absolute numbers.

## How it works

The first time a wrapped server runs, mcp-nap starts it, passes everything through, and saves its `initialize` and `tools/list` replies under `~/.cache/mcp-nap` (`$XDG_CACHE_HOME` if set). After that, a new session gets those replies from the cache and the server stays off. The first other request, usually a tool call, starts it. It stops again after 10 minutes with nothing in flight.

If the server's command or its entry script changes, the cache is refilled on the next start. If the tool list changes anyway, mcp-nap sends `notifications/tools/list_changed` and the client refetches.

## Servers that keep state

A server that holds state between calls loses it when it stops. Playwright's open browser is the common one. Keep those running for the life of the session with `--idle 0`:

```bash
mcp-nap unwrap playwright && mcp-nap wrap playwright --idle 0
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

## Other clients

`wrap` only edits Claude Code's config. mcp-nap is a plain stdio server, so any client that runs stdio servers can use it. Put it in front of the server's command:

```json
"playwright": {
  "command": "mcp-nap",
  "args": ["playwright", "--", "npx", "-y", "@playwright/mcp@latest"]
}
```

The first argument names the cache file, so give each server its own. If the client doesn't see your shell's PATH, use the full path that `command -v mcp-nap` prints.

## Undo

```bash
mcp-nap unwrap
```

That puts every wrapped server back as it was, keeping any env changes made since. Or close all sessions and copy the backup back over the config. `wrap` printed its path; it sits next to the config as `.claude.json.mcp-nap-<date>-<time>`.

## http and sse servers

They are left alone. mcp-nap edits the config through `claude mcp remove` and `claude mcp add-json`, because live sessions write `~/.claude.json` too, and removing an http or sse server would also delete its OAuth login. Re-adding a server moves it to the end of the list, so if an http server sits between stdio servers, the stdio servers after it end up after it in the file. `wrap` prints a note when that happens. The order doesn't change how Claude Code runs them.

## Limits

- macOS, Linux and Windows. The tables above are from macOS. On Linux (a Debian container, node 22, Python 3.11) the tests pass and one `bench/measure.py --sessions 1 --reps 1` run gave 841 MB bare against 42 MB with `uv tool install`.
- On Windows 11 (arm64, Python 3.9 and 3.13, node 22) the tests pass, and a wrapped `npx` filesystem server starts on the first tool call and leaves no `cmd.exe` or `node.exe` behind after the idle stop, after the session closes, or after the wrapper is killed. Not yet tried there: `wrap` against a real Claude Code install, and Claude Code starting the `mcp-nap` console script. If `claude` is npm's `claude.cmd`, cmd.exe may expand a `%NAME%` inside an env value as `wrap` passes it through.
- Stdio servers only.
- `wrap` needs the `claude` CLI on PATH.
- `wrap` and `unwrap` pass each server's entry, env values included, to `claude mcp add-json` as a command-line argument. For about a second per server, another user on the same machine can read it in `ps`.

MIT licence.
