# Contributing

Bug reports, fixes and numbers from your machine are all welcome. For a new feature, open an issue first so we can agree on it before you write it.

## Run it from a checkout

```bash
git clone https://github.com/ashuwhy/mcp-nap
cd mcp-nap
python3 -m unittest
```

There is nothing to install for that. The tests take about 20 seconds, talk to a stand-in server, and give each test its own home folder, so your real config and cache are not touched.

To use your checkout as the installed `mcp-nap`:

```bash
uv tool install --force --reinstall --refresh .
```

## Keep in mind

- `mcp_nap.py` is one file, standard library only, and runs on Python 3.9. Every wrapped server costs one of these processes, so an import that adds memory needs a good reason.
- A bug fix comes with a test that fails without it.
- `wrap` edits config files people care about. Anything that touches them needs a backup first and an `unwrap` that gives the same bytes back.
- CI runs the tests on Linux, macOS and Windows.

## Good places to start

- Try `mcp-nap wrap` on Windows against a real Claude Code install and say what happened. That hasn't been done yet.
- Run `python3 bench/measure.py` on Linux or Windows and post the output in an issue.
- Try a client the README doesn't cover and write down what it starts, and when.
