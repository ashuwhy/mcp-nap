# What mcp-nap saves, measured

With four servers, one session held 1124 MB bare and 8 MB wrapped.

Measured on my laptop on 24 December 2026 with mcp-nap 0.3.0 and four npx servers (mui, shadcn, playwright, chrome-devtools) per session. A session here is what Claude Code does at startup: spawn every server, initialize, list tools, then sit idle. In Cursor and VS Code, count one session per set of copies the client starts.

```
machine: Darwin arm64, 16 GB RAM, 5426 MB free at start, Python 3.15.3, node v26.15.0
uv 0.10.2
env: npm_config_prefer_offline=true npm_config_update_notifier=false CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS=1 CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS=1
```

Resident memory, 4 servers per session, wrapper cache warm:

| sessions | bare | mcp-nap | mcp-nap (uvx) |
|---|---|---|---|
| 1 | 1124 MB (1124 MB/session) | 8 MB (8 MB/session) | 142 MB (142 MB/session) |
| 3 | 3365 MB (1122 MB/session) | 25 MB (8 MB/session) | 425 MB (142 MB/session) |
| 5 | 3984 MB (797 MB/session) | 42 MB (8 MB/session) | 708 MB (142 MB/session) |

- mcp-nap wrapper: 2.1 MB per wrapped server
- mcp-nap (uvx) wrapper: 35.4 MB per wrapped server, uvx stayed as parent in 20 of 20
- memory pressure at 3 sessions, bare: the compressor grew 159 MB while measuring, so that cell reads up to that much low
- memory pressure at 5 sessions, bare: the compressor grew 1384 MB while measuring, so that cell reads up to that much low

Delay, median of 3 runs (cold = no mcp-nap cache yet, asleep = warm cache, server not started):

| server | bare start | nap start cold | nap start warm | uvx start warm | bare call | nap call asleep |
|---|---|---|---|---|---|---|
| mui | 599 ms | 594 ms | 5 ms | 40 ms | 6 ms | 579 ms |
| shadcn | 1.2 s | 1.1 s | 8 ms | 55 ms | 3 ms | 1.1 s |
| playwright | 1.2 s | 729 ms | 5 ms | 42 ms | 663 ms | 2.6 s |
| chrome-devtools | 671 ms | 734 ms | 4 ms | 40 ms | 2 ms | 719 ms |

The bare cells at 3 and 5 sessions were measured while macOS was compressing pages, so they read low and the saving there is larger than shown. The 1-session row had no pressure.

The delay is paid on the first call to a server after it went to sleep, then calls run at the bare speed until it idles out. Startup gets faster, because the tool list comes from the cache instead of a fresh node process.

mcp-nap 0.2 was written in Python and took 22 MB per wrapped server, 89 MB for the same four.

To rerun it on your machine (needs Rust, uv and node, about 3 minutes):

```bash
python3 bench/measure.py
```

It builds the wheel from the checkout, installs it with `uv tool install` into a temp dir, uses its own temp cache, and skips a session count when there isn't free memory for it. `--sessions 1,3` and `--reps 1` make it shorter; `--skip-uv` measures a `cargo build` instead of the wheel and leaves out uvx.

RSS counts shared pages (the node binary, libc) once per process, so every column reads high. Read the difference between columns, not the absolute numbers.
