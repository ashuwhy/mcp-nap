#!/usr/bin/env python3
"""Stand-in for a stdio MCP server that starts the real one only when a tool is called.

    mcp-nap <name> [--idle SECONDS] [--reauth ARG] -- <command> [args...]

Claude Code starts every configured stdio server with each session, so three open
sessions meant three copies of a 250 MB node server nobody was calling. This answers
initialize, tools/list and the resource and prompt lists from a cache written the last
time the real server ran, takes resource subscriptions and the log level itself and hands
them to the server when it starts, starts the server on the first other request, and
stops it after --idle seconds
(default 600) with nothing in flight; --idle 0 never stops it. The first run has no cache, so it starts the
server once to fill it.

The cache belongs to one command, and a file that command names (the server's entry
script) being newer means a rebuild or upgrade, so either change starts the server
at initialize to refill it. A change no named file shows still turns up when the
server next starts: the new lists replace the cache and the client is sent
list_changed for each one that differs.

With --reauth, a failed tool call whose reply says invalid_grant runs `<command> ARG`
(the server's own login, e.g. `google-docs-mcp auth`), opens the first https URL it
prints in the browser, and restarts the server once that login exits cleanly so it
reads the new token. google-docs needs this because its OAuth app is in Testing
mode, where Google kills the refresh token 7 days after every login.
"""

import glob
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                         "mcp-nap")
INIT_ID = "mcp-nap-init"
TOOLS_ID = "mcp-nap-tools"
# Claude Code asks for these right after tools/list when the server declares the capability.
LISTS = {"resources/list": "resources", "resources/templates/list": "resources",
         "prompts/list": "prompts"}
# Clients send these on connect (Cursor subscribes, VS Code sets the log level), so a
# sleeping server answers them itself, as far as its cached capabilities say it can.
ASLEEP = {"resources/subscribe": ("resources", "subscribe"),
          "resources/unsubscribe": ("resources", "subscribe"),
          "logging/setLevel": ("logging", None), "completion/complete": ("completions", None)}
REPLAYED = ("logging/setLevel", "resources/subscribe")
INTERNAL_IDS = (INIT_ID, TOOLS_ID) + tuple("mcp-nap-" + method for method in (*LISTS, *REPLAYED))
CODE_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".py", ".exe")
__version__ = "0.2.4"

LOGIN_URL = re.compile(r"https://\S+")
LOGIN_NOTE = ("mcp-nap: the OAuth login expired, so the sign-in page is now open in the "
              "browser. Click Allow there, then retry this call.")


class Lazy:
    def __init__(self, name, cmd, idle, reauth):
        self.cache_path = os.path.join(CACHE_DIR, name + ".json")
        self.log_path = os.path.join(CACHE_DIR, name + ".log")
        self.cmd = cmd
        # Popen on Windows finds npx.exe but not npx.cmd.
        self.argv = [on_path(cmd[0]) or cmd[0]] + cmd[1:]
        self.idle = idle
        self.reauth = reauth
        self.login = None
        self.login_url = None
        self.login_opened = 0.0
        self.child = None
        self.children = set()
        self.client_init = None
        self.log_level = None
        self.subscribed = {}
        self.in_flight = set()
        self.last_used = time.monotonic()
        self.internal = queue.Queue()
        self.out_lock = threading.Lock()
        self.lock = threading.Lock()
        try:
            with open(self.cache_path) as f:
                self.cache = json.load(f)
            written = os.path.getmtime(self.cache_path)
        except (OSError, ValueError):
            self.cache = None
        # A cache from another command lists another server's tools, one older than a
        # code file the command runs predates the last build or upgrade, and one from 0.1.0
        # has no resource or prompt lists. Up to 0.2.4 only the first page of tools was kept,
        # with its cursor. Other files in argv (--db-path, a log) may be
        # written on every run, and counting them would start the server on every connect.
        if self.cache and (self.cache.get("command") != cmd or "lists" not in self.cache
                           or "nextCursor" in self.cache["tools"] or any(
                is_code(arg) and os.path.getmtime(arg) > written for arg in cmd)):
            self.cache = None

    def send_client(self, msg):
        line = json.dumps(msg, separators=(",", ":"))
        with self.out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def send_child(self, child, msg):
        child.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
        child.stdin.flush()

    def await_internal(self, want_id, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            msg = self.internal.get(timeout=max(0.1, deadline - time.monotonic()))
            if msg.get("id") == want_id:
                return msg
            if msg.get("exited"):
                raise OSError("server exited during startup" + msg["log_tail"])

    def start_child(self, calls=()):
        # The server before this one may still be exiting. It keeps its own two, so its exit
        # marker and the calls it fails are never this server's.
        self.internal, self.in_flight = queue.Queue(), set(calls)
        # Not the client's stderr: Claude Code sessions were seen with that pipe closed, and a
        # node server inherits it and dies of EPIPE on its first log line, mid tool call.
        os.makedirs(CACHE_DIR, exist_ok=True)
        os.chmod(CACHE_DIR, 0o700)
        log = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                      | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if os.fstat(log).st_size > 1 << 20:
            os.ftruncate(log, 0)
        # Windows drops O_APPEND when the server inherits the file, and it would write from the top.
        log_start = os.lseek(log, 0, os.SEEK_END)
        # MCP is UTF-8 whatever the locale; Windows pipes would default to cp1252.
        try:
            child = self.child = subprocess.Popen(
                self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                encoding="utf-8", bufsize=1, cwd=live_cwd(), start_new_session=True
            )
        finally:
            os.close(log)
        self.children.add(child)
        threading.Thread(target=self.pump_child, daemon=True,
                         args=(child, self.internal, self.in_flight, log_start)).start()
        try:
            self.send_child(child, {"jsonrpc": "2.0", "id": INIT_ID, "method": "initialize",
                                    "params": self.client_init})
            init = self.await_internal(INIT_ID)
            if "error" in init:
                raise OSError("it refused initialize: " + refusal(init["error"]))
        except (queue.Empty, OSError):
            # A server that exited has already been cleared from self.child by pump_child.
            self.child = None
            self.stop(child, grace=0)
            raise
        self.send_child(child, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        declared = init.get("result", {}).get("capabilities", {})
        # What the client asked of the server while it slept, or of an earlier copy.
        if self.log_level and "logging" in declared:
            self.ask_child(child, "logging/setLevel", {"level": self.log_level})
        if (declared.get("resources") or {}).get("subscribe"):
            for uri in self.subscribed:
                self.ask_child(child, "resources/subscribe", {"uri": uri})
        tools = self.fetch_tools(child)
        lists = {}
        for method, capability in LISTS.items():
            if capability in declared:
                reply = self.ask_child(child, method, {})
                lists[method] = {k: reply[k] for k in ("result", "error") if k in reply}
        served = self.cache
        self.cache = {"command": self.cmd, "initialize": init["result"], "tools": tools,
                      "lists": lists}
        os.makedirs(CACHE_DIR, exist_ok=True)
        # The command can carry a token. 0.1.x left this folder 0755.
        os.chmod(CACHE_DIR, 0o700)
        replace_file(self.cache_path, json.dumps(self.cache), 0o600)
        if served:
            if served["tools"] != tools:
                self.send_client({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            for capability in sorted({LISTS[m] for m in LISTS
                                      if served["lists"].get(m) != lists.get(m)}):
                self.send_client({"jsonrpc": "2.0",
                                  "method": "notifications/%s/list_changed" % capability})
        return child

    def fetch_tools(self, child):
        """The whole tool list in one page. A server without tools may answer with an error."""
        listed, cursor, seen = {"tools": []}, None, set()
        while cursor not in seen:
            seen.add(cursor)
            self.send_child(child, {"jsonrpc": "2.0", "id": TOOLS_ID, "method": "tools/list",
                                    "params": {"cursor": cursor} if cursor else {}})
            page = self.await_internal(TOOLS_ID).get("result")
            if page is None:
                break
            listed = {**page, "tools": listed["tools"] + page.get("tools", [])}
            cursor = listed.pop("nextCursor", None)
        return listed

    def ask_child(self, child, method, params):
        self.send_child(child, {"jsonrpc": "2.0", "id": "mcp-nap-" + method, "method": method,
                         "params": params})
        return self.await_internal("mcp-nap-" + method)

    def answer_asleep(self, msg, method):
        capability, flag = ASLEEP[method]
        declared = self.cache["initialize"].get("capabilities", {}).get(capability)
        if declared is None or (flag and not declared.get(flag)):
            reply = {"error": {"code": -32601, "message": "Method not found"}}
        elif method == "completion/complete":
            # The cost: no completions until something wakes the server.
            reply = {"result": {"completion": {"values": [], "hasMore": False}}}
        else:
            reply = {"result": {}}
        self.send_client({"jsonrpc": "2.0", "id": msg["id"], **reply})

    def log_tail(self, start):
        """The last lines logged since start, as a suffix for an error message."""
        try:
            with open(self.log_path, "rb") as log:
                log.seek(max(start, os.fstat(log.fileno()).st_size - 8192))
                lines = log.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return ""
        # Node prints the cause above its stack frames, which would fill the tail.
        lines = [line.strip() for line in lines if not re.match(r"\s*at |\W*$", line)]
        return ": " + "\n".join(lines[-5:]) if lines else ""

    def pump_child(self, child, internal, in_flight, log_start):
        for line in child.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") in INTERNAL_IDS:
                internal.put(msg)
                continue
            if "method" not in msg:
                with self.lock:
                    in_flight.discard(msg.get("id"))
                    self.last_used = time.monotonic()
                # Only failures count: reading a doc that mentions invalid_grant is fine.
                failed = "error" in msg or msg.get("result", {}).get("isError")
                if self.reauth and failed and "invalid_grant" in line:
                    self.start_login()
                    if "error" in msg:
                        msg["error"]["message"] += ". " + LOGIN_NOTE
                    else:
                        msg["result"].setdefault("content", []).append(
                            {"type": "text", "text": LOGIN_NOTE})
            self.send_client(msg)
        log_tail = self.log_tail(log_start)
        internal.put({"exited": True, "log_tail": log_tail})
        # The server died with requests outstanding; fail them rather than hang the session.
        with self.lock:
            orphans = list(in_flight)
            in_flight.clear()
            died = self.child is child
            if died:
                self.child = None
        for rid in orphans:
            self.send_client({"jsonrpc": "2.0", "id": rid,
                              "error": {"code": -32603, "message": "MCP server exited" + log_tail}})
        if died:
            # Whatever it started may have outlived it.
            self.stop(child)

    def reap_idle(self):
        while True:
            time.sleep(min(15, self.idle))
            with self.lock:
                child = self.child
                quiet = time.monotonic() - self.last_used > self.idle
                if not (child and quiet and not self.in_flight):
                    continue
                self.child = None
            self.stop(child)

    def stop(self, child, grace=5):
        """Closes the server's stdin, which is how MCP asks it to exit, and ends what is left of
        it after grace seconds. It stays in self.children until then, for close()."""
        try:
            child.stdin.close()
        except (OSError, ValueError):
            pass
        if not gone(child, grace):
            if sys.platform != "win32":
                signal_group(child, signal.SIGTERM)
            if sys.platform == "win32" or not gone(child, 0.5):
                kill(child)
                child.wait()
        self.children.discard(child)

    def close(self):
        # Clients give a server about two seconds to go before they kill it.
        for child in list(self.children):
            self.stop(child, grace=1)
        if self.login:
            kill(self.login)

    def start_login(self):
        with self.lock:
            if self.login and self.login.poll() is None:
                # Parallel calls fail together; one tab is enough, but reopen a closed one.
                url = self.login_url
                if not url or time.monotonic() - self.login_opened < 30:
                    return
            else:
                url = None
                self.login_url = None
                self.login = subprocess.Popen(
                    self.argv + [self.reauth], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                    errors="replace", cwd=live_cwd(), start_new_session=True)
                threading.Thread(target=self.watch_login, args=(self.login,), daemon=True).start()
        if url:
            self.open_login(url)

    def open_login(self, url):
        self.login_opened = time.monotonic()
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        try:
            if sys.platform == "win32":
                os.startfile(url)
                return
            # stdout is the MCP channel, so the opener must not write to it.
            subprocess.run([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    def watch_login(self, login):
        # Unanswered after 10 minutes: free the callback port so a later failure can retry.
        timer = threading.Timer(600, kill, (login,))
        timer.start()
        for line in login.stdout:
            found = LOGIN_URL.search(line)
            if found and self.login_url is None:
                self.login_url = found.group(0)
                self.open_login(self.login_url)
        timer.cancel()
        if login.wait() != 0:
            return
        # The running server still holds the dead token; the next call starts a fresh one.
        with self.lock:
            child, self.child = self.child, None
        if child:
            self.stop(child)

    def forward(self, msg):
        calls = [msg["id"]] if "id" in msg and "method" in msg else []
        with self.lock:
            self.last_used = time.monotonic()
            child = self.child
            if child:
                self.in_flight.update(calls)
        self.send_child(child or self.start_child(calls), msg)

    def handle(self, msg):
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "logging/setLevel":
            self.log_level = params.get("level")
        elif method == "resources/subscribe":
            self.subscribed[params.get("uri")] = True
        elif method == "resources/unsubscribe":
            self.subscribed.pop(params.get("uri"), None)
        elif method == "notifications/cancelled":
            # The server owes no reply to a cancelled call, so nothing else would clear it.
            with self.lock:
                self.in_flight.discard(params.get("requestId"))
        if method == "initialize":
            self.client_init = msg.get("params", {})
            if self.cache is None:
                self.start_child()
            init = self.cache["initialize"]
            # Claude Code only listens for list_changed from servers that declare it.
            caps = init.setdefault("capabilities", {})
            caps.setdefault("tools", {})["listChanged"] = True
            for capability in ("resources", "prompts"):
                if capability in caps:
                    caps[capability]["listChanged"] = True
            self.send_client({"jsonrpc": "2.0", "id": msg["id"], "result": init})
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list" and self.cache is not None and "cursor" not in params:
            self.send_client({"jsonrpc": "2.0", "id": msg["id"], "result": self.cache["tools"]})
        elif (method in LISTS and self.cache is not None and method in self.cache["lists"]
              and "cursor" not in params):
            # A cursor asks for a later page, which only the server has.
            self.send_client({"jsonrpc": "2.0", "id": msg["id"], **self.cache["lists"][method]})
        elif method == "ping":
            self.send_client({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
        elif method in ASLEEP and "id" in msg and self.child is None and self.cache is not None:
            self.answer_asleep(msg, method)
        elif method and method.startswith("notifications/") and self.child is None:
            pass
        elif self.client_init is None:
            # Claude Code 2.1.285 probes with server/discover before initialize. Starting
            # the server now would send it initialize with null params, which it drops
            # without a reply, so answer as an initialize-only server and let the client
            # fall back.
            if "id" in msg:
                self.send_client({"jsonrpc": "2.0", "id": msg["id"],
                                  "error": {"code": -32601, "message": "Method not found"}})
        else:
            self.forward(msg)

    def run(self):
        # The servers are in sessions of their own, so a signal for mcp-nap never reaches them.
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), leave)
        # --idle 0 keeps a server that holds state, such as a browser, running once started.
        if self.idle > 0:
            threading.Thread(target=self.reap_idle, daemon=True).start()
        try:
            self.serve()
        finally:
            self.close()

    def serve(self):
        sys.stdin.reconfigure(encoding="utf-8")
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            try:
                self.handle(msg)
            # ValueError: the server was stopped, and its stdin closed, under this write.
            except (OSError, ValueError, queue.Empty) as err:
                if "id" in msg and "method" in msg:
                    with self.lock:
                        # A call that left in_flight was answered by pump_child when the
                        # server died. initialize is never in there.
                        owed = msg["method"] == "initialize" or msg["id"] in self.in_flight
                        self.in_flight.discard(msg["id"])
                    if owed:
                        why = str(err) or "no answer to initialize within 60 seconds"
                        self.send_client({"jsonrpc": "2.0", "id": msg["id"], "error": {
                            "code": -32603, "message": "could not start MCP server: " + why}})


def leave(signum, frame):
    # Once is enough: a client that signals again would cut close() short.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    sys.exit(128 + signum)


def refusal(error):
    supported = (error.get("data") or {}).get("supported") if isinstance(error.get("data"), dict) else None
    if not supported:
        return error.get("message", "no reason given")
    return ("%s. It speaks MCP %s, which mcp-nap cannot put to sleep yet; `mcp-nap unwrap` "
            "puts the server back as it was" % (error.get("message"), ", ".join(supported)))


def is_code(path):
    return os.path.isfile(path) and (path.endswith(CODE_SUFFIXES) or
                                     os.name != "nt" and os.access(path, os.X_OK))


def on_path(name):
    if sys.platform != "win32" or os.path.dirname(name):
        return shutil.which(name)
    # shutil.which on Windows looks in the working directory first, and Claude Code
    # starts servers in the project folder, where a cloned repo could plant npx.cmd.
    pathext = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";") if e]
    exts = [""] if os.path.splitext(name)[1].lower() in pathext else pathext
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if folder in ("", "."):
            continue
        for ext in exts:
            candidate = os.path.join(folder, name + ext)
            if os.path.isfile(candidate):
                return candidate
    return None


def live_cwd():
    # Claude Code can start mcp-nap in a directory that has since been removed, and node
    # dies at load when it inherits one.
    try:
        return os.getcwd()
    except OSError:
        return os.path.expanduser("~")


def signal_group(proc, signum):
    """Signals proc and everything it started: npx is node running the server as a child, and
    ending npx alone leaves that running. False once none of them is left."""
    proc.poll()
    try:
        os.killpg(proc.pid, signum)
    # macOS answers EPERM for a group of zombies.
    except (ProcessLookupError, PermissionError):
        return False
    return True


def gone(proc, within):
    deadline = time.monotonic() + within
    while proc.poll() is None if sys.platform == "win32" else signal_group(proc, 0):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def kill(proc):
    if sys.platform != "win32":
        signal_group(proc, signal.SIGKILL)
        return
    # npx.cmd is cmd.exe running node running the server; kill() would end only cmd.exe.
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


USAGE = """usage: mcp-nap setup [--undo] [--yes]
       mcp-nap wrap [NAME...] [--idle SECONDS] [--client cursor|vscode] [--dry-run]
       mcp-nap unwrap [NAME...] [--client cursor|vscode] [--dry-run]
       mcp-nap <name> [--idle SECONDS] [--reauth ARG] -- <command> [args...]

setup shows what it would wrap in Claude Code, Cursor and VS Code, and asks first.
--idle defaults to 600 seconds, or to 0 for a browser server; 0 never stops it. Without --client, wrap and
unwrap edit Claude Code's user servers through `claude mcp`."""

if sys.platform == "darwin":
    VSCODE_USER = os.path.join("~", "Library", "Application Support", "Code", "User")
elif os.name == "nt":
    VSCODE_USER = os.path.join(os.environ.get("APPDATA") or os.path.join("~", "AppData", "Roaming"),
                               "Code", "User")
else:
    VSCODE_USER = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join("~", ".config"),
                               "Code", "User")

# Clients whose config mcp-nap edits itself: where the file is, the key that holds the
# servers, and how to pick up a change.
# Cursor 3.29 starts a new copy of an edited server at once but leaves the old copy, and
# the one a second window runs, on the old command until a toggle or quit.
# VS Code 1.129 chat reads the default profile's mcp.json, not ~/.copilot/mcp-config.json.
# In 1.146 the Copilot agent host behind chat sees an edit on the next message, drops the
# session and starts every server again on the new command.
CLIENTS = {
    "cursor": (os.path.join("~", ".cursor", "mcp.json"), "mcpServers",
               "Cursor starts the new command by itself, but copies already running keep "
               "the old one: toggle each changed server off and on in Cursor Settings > "
               "Tools & MCP, or quit and reopen Cursor."),
    "vscode": (os.path.join(VSCODE_USER, "mcp.json"), "servers",
               "VS Code picks up the new command in each chat the next time you send a "
               "message in it, or quit and reopen VS Code."),
}


def config_path():
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~"),
                        ".claude.json")


def is_stdio(entry):
    return entry.get("type", "stdio") == "stdio" and "command" in entry


def runner(entry):
    """Which wrapper runs a server (mcp-nap or mcp-lazy) and where its own args start."""
    words = [entry["command"]] + entry.get("args", [])
    # python3 mcp_nap.py, uvx mcp-nap@0.1.0 and a bare mcp-nap all name it in the first two.
    for i, word in enumerate(words[:2]):
        stem = os.path.basename(word).split("@")[0].replace("_", "-")
        if stem.endswith((".py", ".exe")):
            stem = os.path.splitext(stem)[0]
        if stem in ("mcp-nap", "mcp-lazy") and "--" in words[i + 1:]:
            return stem, i
    return None, None


def own_command():
    script = os.path.abspath(sys.argv[0])
    if script.endswith(".py"):
        return [sys.executable, script]
    # A script inside uv's cache is gone after the next `uv cache clean`; go through uvx.
    if os.sep + "archive-v" in script:
        return [on_path("uvx") or "uvx", "mcp-nap"]
    return [script]


def claude_mcp(*args):
    done = subprocess.run([on_path("claude"), "mcp", args[0], "-s", "user", *args[1:]],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise OSError((done.stderr or done.stdout).strip())


def wrap_entry(name, entry, idle):
    nap = own_command() + [name] + (["--idle", idle] if idle is not None else [])
    wrapped = {}
    for key, value in entry.items():
        if key == "command":
            wrapped["command"] = nap[0]
            wrapped["args"] = nap[1:] + ["--", entry["command"]] + entry.get("args", [])
        elif key != "args":
            wrapped[key] = value
    return wrapped


def holds_browser(entry):
    """Stopped after a quiet spell, these would lose the page they have open."""
    return bool(re.search("playwright|puppeteer|selenium|chrome|browser",
                          " ".join([entry["command"]] + entry.get("args", [])).lower()))


def note_browsers(command, idle, changed, servers):
    kept = [name for name in changed if holds_browser(servers[name])]
    if command == "wrap" and idle is None and kept:
        print("%s: holds a browser, so it stays on after its first call (--idle 0)"
              % ", ".join(kept))


def unwrap_entry(entry, start, backups):
    words = [entry["command"]] + entry["args"]
    original = words[words.index("--", start + 1) + 1:]
    unwrapped = {}
    for key, value in entry.items():
        if key == "command":
            unwrapped["command"] = original[0]
        elif key == "args":
            unwrapped["args"] = original[1:]
        else:
            unwrapped[key] = value
    # wrap adds args to a server that had none; only a backup knows it was missing.
    if not original[1:] and any(
            b.get("command") == original[0] and "args" not in b for b in backups):
        del unwrapped["args"]
    return unwrapped


def saved_entries(path, key, name):
    found = []
    for backup in sorted(glob.glob(path + ".mcp-nap-*"), reverse=True):
        try:
            with open(backup, encoding="utf-8") as f:
                found.append(json.load(f)[key][name])
        except (OSError, ValueError, KeyError):
            pass
    return found


def json_layout(text):
    """How text was written: json.dumps arguments, line end, the end of the last line,
    and whether dumping with those gives text back exactly."""
    newline = "\r\n" if "\r\n" in text else "\n"
    body = text.replace("\r\n", "\n")
    end = "\n" if body.endswith("\n") else ""
    config = json.loads(body)
    for indent in (2, 4, "\t"):
        for escaped in (False, True):
            if json.dumps(config, indent=indent, ensure_ascii=escaped) + end == body:
                return {"indent": indent, "ensure_ascii": escaped}, newline, end, True
    first = re.search(r"\n([ \t]+)\S", body)
    indent = 2 if not first else "\t" if first.group(1)[0] == "\t" else len(first.group(1))
    return {"indent": indent, "ensure_ascii": False}, newline, end, False


def replace_file(path, text, mode):
    # Replacing a symlink would cut it loose from the dotfiles repo it points into.
    path = os.path.realpath(path)
    # mkstemp: created 0600 under a fresh name, so the text, tokens and all, is never
    # readable by others and a link planted at a fixed name is never written through.
    # Not path + ".mcp-nap-...": saved_entries reads every file named like that.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=os.path.basename(path) + ".",
                               suffix=".tmp")
    try:
        with open(fd, "w", encoding="utf-8", newline="") as f:
            os.chmod(tmp, mode)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.remove(tmp)
        raise


def option(argv, flag):
    """Takes flag and its value out of argv."""
    if flag not in argv:
        return None
    at = argv.index(flag)
    if at + 1 == len(argv):
        sys.exit("mcp-nap: %s needs a value" % flag)
    value = argv[at + 1]
    del argv[at:at + 2]
    if flag == "--idle" and not value.isdecimal():
        sys.exit("mcp-nap: --idle takes a number of seconds, not " + value)
    return value


def refuse_options(command, words):
    unknown = [word for word in words if word.startswith("-")]
    if unknown:
        sys.exit("mcp-nap: %s has no option %s" % (command, unknown[0]))


def load(client):
    """A client's config file: its path, its servers, and what is needed to write it back."""
    if client is None:
        path = config_path()
        try:
            with open(path, encoding="utf-8") as f:
                return path, json.load(f).get("mcpServers", {}), None, None
        except FileNotFoundError:
            sys.exit("mcp-nap: no Claude Code config at " + path)
    path = os.path.expanduser(CLIENTS[client][0])
    try:
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        config = json.loads(text)
    except FileNotFoundError:
        sys.exit("mcp-nap: no %s config at %s" % (client, path))
    except ValueError as err:
        sys.exit("mcp-nap: left %s as it is: not plain JSON, and any comments or "
                 "trailing commas would be lost on the way back out (%s)" % (path, err))
    if not isinstance(config, dict):
        sys.exit("mcp-nap: left %s as it is: not a JSON object" % path)
    return path, config.get(CLIENTS[client][1], {}), config, text


def choose(command, path, key, servers, names, idle):
    """The new entry of every server that wrap or unwrap would change, and why it would leave
    the others alone."""
    changed, left = {}, {}
    for name in names or servers:
        entry = servers[name]
        if not is_stdio(entry):
            left[name] = "%s server" % entry.get("type", "url")
            continue
        if command == "wrap" and entry.get("sandboxEnabled"):
            # VS Code's sandbox lets a server write only its allowWrite paths, ~/.npm and
            # its cwd, so mcp-nap inside it could not write its cache.
            left[name] = "sandboxed, and the sandbox would not let mcp-nap write its cache"
            continue
        tool, start = runner(entry)
        if command == "wrap" and tool:
            left[name] = "already runs through " + tool
        elif command == "wrap":
            changed[name] = wrap_entry(
                name, entry, "0" if idle is None and holds_browser(entry) else idle)
        elif tool == "mcp-nap":
            changed[name] = unwrap_entry(entry, start, saved_entries(path, key, name))
        elif names:
            left[name] = "not run by mcp-nap"
    return changed, left


def rewrite(command, argv):
    idle = option(argv, "--idle")
    client = option(argv, "--client")
    if client and client not in CLIENTS:
        sys.exit("mcp-nap: --client takes " + " or ".join(CLIENTS))
    dry_run = "--dry-run" in argv
    names = [arg for arg in argv if arg != "--dry-run"]
    refuse_options(command, names)
    path, servers, config, text = load(client)
    missing = [name for name in names if name not in servers]
    if missing:
        where = "user-scoped MCP server" if client is None else "MCP server in " + path
        sys.exit("mcp-nap: no %s named %s" % (where, ", ".join(missing)))
    key = CLIENTS[client][1] if client else "mcpServers"
    changed, left = choose(command, path, key, servers, names, idle)
    for name, why in left.items():
        print("left %s alone: %s" % (name, why))
    if not changed:
        print("nothing to %s" % command)
        return
    if dry_run:
        print("would %s: %s" % (command, ", ".join(changed)))
        return
    if client is None and not on_path("claude"):
        sys.exit("mcp-nap: no `claude` on PATH; it edits the config so live sessions don't clobber it")
    # Two runs inside one second get the same stamp; the first backup may be the only
    # copy of the file as it was, and unwrap reads it.
    stamp = backup = path + time.strftime(".mcp-nap-%Y%m%d-%H%M%S")
    tries = 1
    while os.path.lexists(backup):
        tries += 1
        backup = "%s-%d" % (stamp, tries)
    shutil.copy2(path, backup)
    print("backup: " + backup)
    if client:
        dumps_args, newline, end, exact = json_layout(text)
        config[key] = {**servers, **changed}
        replace_file(path, (json.dumps(config, **dumps_args) + end).replace("\n", newline),
                     os.stat(path).st_mode)
        print("%sped: %s" % (command, ", ".join(changed)))
        note_browsers(command, idle, changed, servers)
        if not exact:
            print("note: %s was laid out by hand, so it was reformatted; the backup has it "
                  "as it was." % path)
        print(CLIENTS[client][2])
        return
    # remove + add-json moves a server to the end, so re-adding every stdio server from
    # the first change on keeps the order. http and sse servers are never removed:
    # remove also deletes their OAuth tokens.
    names = list(servers)
    first = min(names.index(name) for name in changed)
    passed = [n for n in names[first:] if not is_stdio(servers[n])]
    for name in names[first:]:
        if not is_stdio(servers[name]):
            continue
        new = changed.get(name, servers[name])
        claude_mcp("remove", name)
        try:
            claude_mcp("add-json", name, json.dumps(new, ensure_ascii=False))
        except OSError as err:
            claude_mcp("add-json", name, json.dumps(servers[name], ensure_ascii=False))
            sys.exit("mcp-nap: claude mcp add-json %s failed, put the old entry back: %s\n"
                     "The file before this run is %s" % (name, err, backup))
    print("%sped: %s" % (command, ", ".join(changed)))
    note_browsers(command, idle, changed, servers)
    if passed:
        print("note: the servers after %s in %s changed order, because %s cannot be removed "
              "and re-added without losing its login. The order does not change how Claude "
              "Code runs them." % (names[first], path, ", ".join(passed)))
    print("Restart open Claude Code sessions to pick this up.")


def setup(argv):
    """wrap, or with --undo unwrap, for every client found here, after showing what changes."""
    refuse_options("setup", [arg for arg in argv if arg not in ("--yes", "--undo")])
    command = "unwrap" if "--undo" in argv else "wrap"
    ready, looked = [], []
    for client, title in ((None, "Claude Code"), ("cursor", "Cursor"), ("vscode", "VS Code")):
        path = os.path.expanduser(CLIENTS[client][0]) if client else config_path()
        looked.append(path)
        if not os.path.exists(path):
            continue
        print("%s  %s" % (title, path))
        try:
            path, servers, _, _ = load(client)
        except SystemExit as refused:
            print("  " + str(refused))
            continue
        key = CLIENTS[client][1] if client else "mcpServers"
        changed, left = choose(command, path, key, servers, [], None)
        width = max(map(len, [*changed, *left]), default=0)
        for name in changed:
            print("  %-*s  %s" % (width, name, "back to its own command" if command == "unwrap"
                                  else "sleeps until called, then stays on (it holds a browser)"
                                  if holds_browser(servers[name])
                                  else "sleeps until called, and again after 10 quiet minutes"))
        for name, why in left.items():
            print("  %-*s  left alone: %s" % (width, name, why))
        if changed:
            ready.append(client)
        else:
            print("  nothing to change")
    if not any(map(os.path.exists, looked)):
        print("No MCP client config found. Looked for:\n  " + "\n  ".join(looked))
        return
    if not ready:
        return
    print()
    again = "mcp-nap setup --undo" if command == "unwrap" else "mcp-nap setup"
    if "--yes" not in argv:
        if not sys.stdin.isatty():
            print("Nothing changed yet. To go ahead: %s --yes" % again)
            return
        if input("Go ahead? Each file is backed up first. [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing changed.")
            return
    nap = own_command()
    by_uvx = nap[1:] == ["mcp-nap"]
    if by_uvx and command == "wrap":
        # uvx would stay running next to every server, so the config gets an installed copy.
        nap = [install_with_uv()]
    for client in ready:
        args = ["--client", client] if client else []
        if by_uvx and command == "wrap":
            subprocess.run([*nap, command, *args], check=True)
        else:
            rewrite(command, args)
        print(flush=True)
    if command == "wrap":
        # uvx puts its own copy on the PATH of what it runs.
        folders = [f for f in os.environ.get("PATH", "").split(os.pathsep) if "archive-v" not in f]
        found = shutil.which("mcp-nap", path=os.pathsep.join(folders))
        if not found and len(nap) == 1:
            print("mcp-nap is not on your PATH yet: `uv tool update-shell` adds it for new shells.")
        print("To put it all back: %s setup --undo" % ("mcp-nap" if found else " ".join(nap)))


def install_with_uv():
    uv = on_path("uv") or "uv"
    print("installing mcp-nap with uv tool install", flush=True)
    subprocess.run([uv, "tool", "install", "--quiet", "mcp-nap>=" + __version__], check=True)
    folder = subprocess.run([uv, "tool", "dir", "--bin"], capture_output=True, text=True,
                            check=True).stdout.strip()
    return os.path.join(folder, "mcp-nap.exe" if os.name == "nt" else "mcp-nap")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--version"]:
        print("mcp-nap", __version__)
        return
    if argv[:1] in (["--help"], ["-h"]) or (
            argv[:1] in (["setup"], ["wrap"], ["unwrap"]) and {"--help", "-h"} & set(argv[1:2])):
        print(USAGE)
        return
    if argv[:1] in (["setup"], ["wrap"], ["unwrap"]) and "--" not in argv:
        try:
            if argv[0] == "setup":
                setup(argv[1:])
            else:
                rewrite(argv[0], argv[1:])
        except (OSError, subprocess.CalledProcessError) as err:
            sys.exit("mcp-nap: %s" % err)
        return
    if "--" not in argv or len(argv) < 3:
        sys.exit(USAGE)
    split = argv.index("--")
    opts, cmd = argv[:split], argv[split + 1:]
    idle = int(option(opts, "--idle") or 600)
    reauth = option(opts, "--reauth")
    Lazy(opts[0], cmd, idle, reauth).run()


if __name__ == "__main__":
    main()
