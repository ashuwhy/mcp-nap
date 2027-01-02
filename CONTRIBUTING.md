# Contributing

Bug reports, fixes and numbers from your machine are all welcome. For a new feature, open an issue first so we can agree on it before you write it.

## Run it from a checkout

```bash
git clone https://github.com/ashuwhy/mcp-nap
cd mcp-nap
cargo test
cargo build && python3 -m unittest
```

You need [Rust](https://rustup.rs) and Python 3.9 or newer. The Python tests drive the built program from outside, the way a client does. They take about two minutes, talk to a stand-in server, and give each test its own home folder, so your real config and cache are not touched. The ones for the npm launcher need Node and are skipped without it.

To use your checkout as the installed `mcp-nap`:

```bash
uv tool install --force --reinstall --refresh .
```

## Keep in mind

- `src/proxy.rs` stands in for a server, `src/config.rs` edits the clients' configs, `src/process.rs` starts and ends programs, `src/doctor.rs` lists what runs now, `src/look.rs` has the logo and marks for a terminal. `npm/` has the launcher that npx starts and `pack.py`, which makes the npm package out of the wheels. Every wrapped server costs one of these processes, so a dependency or a buffer that adds memory needs a good reason.
- A bug fix comes with a test that fails without it.
- `wrap` edits config files people care about. Anything that touches them needs a backup first and an `unwrap` that gives the same bytes back.
- CI runs the tests on Linux, macOS and Windows.

## Good places to start

- Wrap a server on Windows or Linux, call one of its tools from a signed-in Claude Code, and say what happened. So far tools were only called there with a stand-in for the Claude API, without a login.
- Run `python3 bench/measure.py` on Linux or Windows and post the output in an issue.
- Try a client the README doesn't cover and write down what it starts, and when.
