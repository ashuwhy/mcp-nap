# Changelog

## Unreleased

- New `wrap --project` makes the servers in a repo's `.mcp.json` sleep too. The file stays as it is, you get a private copy of each server you approved in Claude Code, and `unwrap --project` takes the copies out again.
- `doctor`, `wrap-new` and `remind` say when such a copy is out of date because `.mcp.json` changed, and which command to run.
- `setup` names the servers in the repo's `.mcp.json` that it leaves alone, and `setup --undo` lists the folders that still have copies.
- mcp-nap is on npm too, so `npx mcp-nap setup` works without uv. npm may delete the copy that npx runs, so `setup` and `wrap` keep one in `~/.local/share/mcp-nap`, and your configs start that.
- When `setup` run with `uvx` can't ask its question, the command it prints for going ahead is now `uvx mcp-nap setup --yes`. It was `mcp-nap setup --yes` before, which only works if mcp-nap is already installed.

## 0.5.3 - 2026-12-27

- A server that is slow to exit no longer stays behind when you leave Claude Code on macOS or Linux. Claude Code kills mcp-nap half a second after asking it to stop, and mcp-nap waited a whole second before it ended the server.

## 0.5.2 - 2026-12-27

- `doctor` on macOS counts memory the way Activity Monitor does. It used the resident size before, which leaves out what macOS has compressed, so idle servers read far too low.
- The Playwright example for other clients in the README has `--idle 0`, and `--help` says that `wrap` and `setup` pick 0 for a browser server. In the direct form you set it yourself.

## 0.5.1 - 2026-12-26

- Only the README changes. 0.5.0 was run against a real Claude Code on Windows and Linux, and the README says what that showed: on Windows, leaving Claude Code while a new server is being wrapped can cut the wrap off, and the next session puts the server back.

## 0.5.0 - 2026-12-26

- `setup` asks whether to wrap servers you add later by itself, and Enter is yes. `setup --wrap-new --yes` turns it on without questions, and `setup --undo` takes it out.
- New `wrap-new` command, for a Claude Code hook, wraps the servers added since the last wrap and says which.
- A run cut off while a Claude Code server was out of the config is healed: the next `setup`, `wrap`, `unwrap` or `wrap-new` puts it back.
- 0.4.1 could lose a Claude Code server that `claude mcp add-json` refuses to take back, for its name, `env`, `timeout`, `alwaysLoad` or an empty command. Now `wrap` and `unwrap` leave it alone and say so.
- Two runs editing the same config wait for each other.
- `setup` goes on to the other clients when one fails, and still ends with an error.
- `claude`, and the `node` it runs on, only come from absolute folders in PATH, so a project can't bring its own.
- Building from source needs Rust 1.89.

## 0.4.1 - 2026-12-25

- `setup` asks whether Claude Code should remind you when a new server isn't wrapped, and adds the hook to `settings.json` on yes. `setup --remind --yes` does it without questions, and `setup --undo` takes it out.

## 0.4.0 - 2026-12-25

- New `doctor` command lists the MCP servers running now, how many copies, and the memory they hold. It changes nothing.
- New `remind` command, for a Claude Code hook, says when a server was added since the last wrap.
- Pings, cancels and cached lists are answered while a server is starting, and closing the client during a start ends it promptly.
- Two servers with the same name and different commands keep a cache each.
- `setup`, `doctor` and `--help` show the logo at a terminal. Piped output has none of it.
- The source package no longer picks up README and LICENSE files from other folders.

## 0.3.0 - 2026-12-24

- mcp-nap is now a native program. A sleeping server costs about 2 MB instead of 22, and Python is no longer needed to run it.
- New `setup` command wraps the servers of Claude Code, Cursor and VS Code in one go. It shows the changes and asks first. `setup --undo` puts them back.
- `wrap` and `unwrap` take `--dry-run`.
- Browser servers stay on after their first call.
- Stopping a server now stops everything it started.
- A cancelled call no longer keeps its server awake for good.
- Tool lists that come in several pages arrive whole, and a list that fails once no longer replaces the cached one.
- A server that refuses to start says why.
- Text cut off inside an emoji no longer loses a message or stops `wrap`.
- A mistyped option gets a one-line error.
- Installing with a custom `UV_CACHE_DIR` no longer saves a path that uv later deletes.
- Wheels for macOS, Linux (glibc and musl) and Windows, on x86-64 and arm64.

## 0.2.4 - 2026-12-23

- Stopping an idle server, or logging in again, no longer fails calls meant for the server that replaces it.

## 0.2.3 - 2026-12-23

- Windows: a server's log is appended to, not written over at each start.
- A call that wakes a server which then dies at startup gets one error reply, not two.

## 0.2.2 - 2026-12-23

- A server's stderr goes to `~/.cache/mcp-nap/<name>.log`. Some clients close their end of the pipe, which killed node servers in the middle of a call.
- When a server exits, the error ends with the last lines it logged.
- A server no longer dies when mcp-nap is started in a folder that has been removed.

## 0.2.0 - 2026-11-13

First release.

- Answers a client's startup requests from a cache, starts the server on the first call and stops it after 10 idle minutes. `--idle` changes that.
- `wrap` and `unwrap` for Claude Code, Cursor and VS Code, with a backup before each change.
- `--reauth` runs a server's login again when its token expires.
- Runs on macOS, Linux and Windows.
