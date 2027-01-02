"""Drives mcp-nap the way Claude Code does, against a stand-in stdio server.

    cargo build && python3 -m unittest

MCP_NAP names another build to test, such as an installed one.

Each test gets its own HOME and no XDG_CACHE_HOME, so the real cache is never touched.
"""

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
import unittest

EXE = ".exe" if sys.platform == "win32" else ""
NAP = os.environ.get("MCP_NAP") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "target", "debug", "mcp-nap" + EXE)
LIST_CHANGED = "notifications/tools/list_changed"

# The tool list is read from argv[1] at startup, so rewriting that file between
# sessions is a rebuild that keeps the command identical. argv[2], when given, holds
# resources and prompts, and the server then declares both, with subscribe, plus logging
# and completions. Each start appends a line to starts.log beside it and its pid, then every
# request it gets, to received.log; neither file is in the command, so neither expires the
# cache. Like a node server it speaks raw UTF-8 whatever the locale. {"pages": [...]} in the
# tools file sends the list a page at a time, {"error": ...} answers it with that error, and a
# call to "nobody" never gets a reply.
STAND_IN = r"""
import json, os, sys
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
tools = json.load(open(sys.argv[1]))
lists = json.load(open(sys.argv[2])) if len(sys.argv) > 2 else None
here = os.path.dirname(sys.argv[1])
with open(os.path.join(here, "starts.log"), "a") as log:
    log.write("start\n")
received = open(os.path.join(here, "received.log"), "a")
received.write(json.dumps({"start": os.getpid()}) + "\n")
received.flush()
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    received.write(json.dumps({"method": msg["method"], "params": msg.get("params")}) + "\n")
    received.flush()
    if msg["method"] == "initialize":
        caps = ({"tools": {}, "resources": {"subscribe": True}, "prompts": {}, "logging": {},
                 "completions": {}} if lists else {"tools": {}})
        result = {"protocolVersion": "2025-06-18", "capabilities": caps,
                  "serverInfo": {"name": "stand-in", "version": "0"}}
    elif msg["method"] == "tools/list" and "error" in tools:
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "error": tools["error"]}), flush=True)
        continue
    elif msg["method"] == "tools/list":
        pages = tools["pages"] if isinstance(tools, dict) else [tools]
        page = int((msg.get("params") or {}).get("cursor", 0))
        result = {"tools": pages[page]}
        if page + 1 < len(pages):
            result["nextCursor"] = str(page + 1)
    elif msg["method"] == "resources/list":
        result = {"resources": lists["resources"]}
    elif msg["method"] == "resources/templates/list":
        result = {"resourceTemplates": []}
    elif msg["method"] == "prompts/list":
        result = {"prompts": lists["prompts"]}
    elif msg["method"] in ("logging/setLevel", "resources/subscribe", "resources/unsubscribe"):
        result = {}
    elif msg["method"] == "completion/complete":
        result = {"completion": {"values": ["from-server"], "hasMore": False}}
    elif msg["params"]["arguments"]["to"] == "nobody":
        continue
    else:
        result = {"content": [{"type": "text", "text": "called " + msg["params"]["arguments"]["to"]}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}, ensure_ascii=False),
          flush=True)
"""

DRAFT_V1 = [{
    "name": "createDraft",
    "description": "Creates a Gmail draft.",
    "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}},
                    "required": ["to"]},
}]
DRAFT_V2 = [{
    "name": "createDraft",
    "description": "Creates a Gmail draft.",
    "inputSchema": {"type": "object", "properties": {
        "to": {"type": "string"},
        "attachments": {"type": "array", "items": {"type": "string"}}},
        "required": ["to"]},
}]
DOCS_V1 = {"resources": [{"uri": "file:///readme.md", "name": "readme"}],
           "prompts": [{"name": "review"}]}
DOCS_V2 = {"resources": [{"uri": "file:///readme.md", "name": "readme"},
                         {"uri": "file:///changelog.md", "name": "changelog"}],
           "prompts": [{"name": "review"}]}


class Session:
    """One client connection to mcp-nap; messages that are not the awaited reply pile up in notes."""

    def __init__(self, home, cmd, opts=(), xdg_cache=None, doomed_cwd=None, under=(), greet=True):
        env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
        env["HOME"] = home
        # expanduser reads USERPROFILE on Windows.
        env["USERPROFILE"] = home
        if xdg_cache:
            env["XDG_CACHE_HOME"] = xdg_cache
        self.proc = subprocess.Popen([*under, NAP, "stand-in", *opts, "--"] + cmd,
                                     stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, encoding="utf-8", env=env,
                                     cwd=doomed_cwd)
        if doomed_cwd:
            os.rmdir(doomed_cwd)
        self.inbox = queue.Queue()
        self.notes = []
        self.last_id = 0
        self.reader = threading.Thread(target=self.pump, daemon=True)
        self.reader.start()
        if greet:
            self.initialized = self.request("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}})
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def pump(self):
        for line in self.proc.stdout:
            self.inbox.put(json.loads(line))

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def reply(self, method, params=None):
        self.last_id += 1
        self.send({"jsonrpc": "2.0", "id": self.last_id, "method": method, "params": params or {}})
        while True:
            msg = self.inbox.get(timeout=15)
            if msg.get("id") == self.last_id and "method" not in msg:
                return msg
            self.notes.append(msg)

    def request(self, method, params=None):
        return self.reply(method, params)["result"]

    def tool_schema(self, name):
        tools = self.request("tools/list")["tools"]
        return next(t["inputSchema"] for t in tools if t["name"] == name)

    def call(self, name, to="a@example.com"):
        reply = self.request("tools/call", {"name": name, "arguments": {"to": to}})
        # Anything mcp-nap sends while handling the call lands before this reply.
        self.request("ping")
        return reply

    def list_changed_count(self):
        return sum(1 for m in self.notes if m.get("method") == LIST_CHANGED)

    def close(self):
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(5)
        self.proc.stdout.close()


class CachedToolList(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        server = os.path.join(self.home, "stand_in.py")
        with open(server, "w") as f:
            f.write(STAND_IN)
        self.tools_file = os.path.join(self.home, "tools.json")
        self.lists_file = os.path.join(self.home, "lists.json")
        self.cmd = [sys.executable, server, self.tools_file]

    def ship(self, tools, path=None, mtime=None):
        path = path or self.tools_file
        with open(path, "w") as f:
            json.dump(tools, f)
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def open(self, cmd=None, opts=()):
        session = Session(self.home, cmd or self.cmd, opts)
        self.addCleanup(session.close)
        return session

    def first_run(self):
        session = self.open()
        session.tool_schema("createDraft")
        session.call("createDraft")
        session.close()
        return session

    def first_run_with_lists(self):
        self.cmd.append(self.lists_file)
        self.ship(DRAFT_V1)
        self.ship(DOCS_V1, self.lists_file)
        return self.first_run()

    def starts(self):
        with open(os.path.join(self.home, "starts.log")) as log:
            return len(log.readlines())

    def cache_file(self):
        folder = os.path.join(self.home, ".cache", "mcp-nap")
        [name] = [name for name in os.listdir(folder) if name.endswith(".json")]
        return os.path.join(folder, name)

    def received(self):
        """The requests each start of the server got, one list per start."""
        runs = []
        with open(os.path.join(self.home, "received.log")) as log:
            for line in log:
                msg = json.loads(line)
                if "start" in msg:
                    runs.append([])
                else:
                    runs[-1].append((msg["method"], msg["params"]))
        return runs

    def test_initialize_declares_list_changed_when_cached_server_did_not(self):
        self.ship(DRAFT_V1)
        self.first_run()
        session = self.open()
        self.assertIs(session.initialized["capabilities"]["tools"].get("listChanged"), True)

    def test_server_built_after_the_cache_lists_new_tools_from_the_start(self):
        self.ship(DRAFT_V1)
        self.first_run()
        self.ship(DRAFT_V2, mtime=time.time() - 3600)
        later = time.time() + 60
        os.utime(self.cmd[1], (later, later))
        session = self.open()
        self.assertIn("attachments", session.tool_schema("createDraft")["properties"])

    def test_data_file_the_server_writes_does_not_expire_the_cache(self):
        # --db-path ~/notes.db or a log file: written on every run, not a new build.
        self.ship(DRAFT_V1)
        self.first_run()
        self.ship(DRAFT_V1, mtime=time.time() + 60)
        session = self.open()
        session.tool_schema("createDraft")
        self.assertEqual(self.starts(), 1)

    @unittest.skipIf(os.name == "nt", "no executable bit on Windows")
    def test_executable_without_a_code_suffix_still_expires_the_cache(self):
        binary = os.path.join(self.home, "notes-server")
        shutil.copy(self.cmd[1], binary)
        os.chmod(binary, 0o755)
        self.cmd[1] = binary
        self.ship(DRAFT_V1)
        self.first_run()
        self.ship(DRAFT_V2, mtime=time.time() - 3600)
        later = time.time() + 60
        os.utime(binary, (later, later))
        session = self.open()
        self.assertIn("attachments", session.tool_schema("createDraft")["properties"])

    def test_rebuilt_server_tells_client_to_refetch_tools(self):
        self.ship(DRAFT_V1)
        self.first_run()
        # Back-dated: a rebuild that touched no file the command names, so only the
        # started server can reveal it.
        self.ship(DRAFT_V2, mtime=time.time() - 3600)
        session = self.open()
        self.assertNotIn("attachments", session.tool_schema("createDraft")["properties"])
        session.call("createDraft")
        self.assertEqual(session.list_changed_count(), 1)
        self.assertIn("attachments", session.tool_schema("createDraft")["properties"])

    def test_unchanged_server_never_asks_for_refetch(self):
        self.ship(DRAFT_V1)
        first = self.first_run()
        session = self.open()
        session.tool_schema("createDraft")
        session.call("createDraft")
        self.assertEqual(first.list_changed_count() + session.list_changed_count(), 0)

    def test_new_command_does_not_get_the_old_commands_tools(self):
        self.ship(DRAFT_V1)
        self.first_run()
        other_tools = os.path.join(self.home, "fork-tools.json")
        # Back-dated so only the changed command, not a newer file, can expire the cache.
        self.ship(DRAFT_V2, other_tools, mtime=time.time() - 3600)
        session = self.open([self.cmd[0], self.cmd[1], other_tools])
        self.assertIn("attachments", session.tool_schema("createDraft")["properties"])

    def test_two_servers_with_the_same_name_keep_a_cache_each(self):
        # A "db" in one project and another "db" in the next.
        other_tools = os.path.join(self.home, "other-tools.json")
        self.ship(DRAFT_V1)
        self.ship(DRAFT_V2, other_tools)
        other = [self.cmd[0], self.cmd[1], other_tools]
        for _ in range(2):
            self.assertNotIn("attachments", self.open().tool_schema("createDraft")["properties"])
            self.assertIn("attachments", self.open(other).tool_schema("createDraft")["properties"])
        self.assertEqual(self.starts(), 2)

    def test_cache_from_before_each_command_had_its_own_is_still_used(self):
        self.ship(DRAFT_V1)
        self.first_run()
        # Where 0.3.0 kept it.
        old = os.path.join(self.home, ".cache", "mcp-nap", "stand-in.json")
        os.rename(self.cache_file(), old)
        for _ in range(2):
            self.open().tool_schema("createDraft")
        self.assertEqual(self.starts(), 1)
        self.assertFalse(os.path.exists(old))

    def test_caches_of_commands_no_longer_used_do_not_pile_up(self):
        self.ship(DRAFT_V1)
        self.first_run()
        folder, first = os.path.split(self.cache_file())
        # Another server's, whose name starts the same.
        neighbour = first.replace("stand-in-", "stand-in-prod-")
        shutil.copy(os.path.join(folder, first), os.path.join(folder, neighbour))
        for n in range(10):
            tools = os.path.join(self.home, "tools-%d.json" % n)
            self.ship(DRAFT_V1, tools)
            self.open([self.cmd[0], self.cmd[1], tools]).close()
        names = os.listdir(folder)
        self.assertEqual(len(names), 10, names)
        self.assertIn("stand-in.log", names)
        self.assertIn(neighbour, names)
        self.assertNotIn(first, names)
        self.open([self.cmd[0], self.cmd[1], tools])
        self.assertEqual(self.starts(), 11)

    def test_tool_list_sent_in_pages_reaches_the_client_whole(self):
        search = {"name": "search", "inputSchema": {"type": "object"}}
        self.ship({"pages": [DRAFT_V1, [search]]})
        self.first_run()
        listed = self.open().request("tools/list")
        self.assertEqual([t["name"] for t in listed["tools"]], ["createDraft", "search"])
        self.assertNotIn("nextCursor", listed)
        self.assertEqual(self.starts(), 1)

    def test_cache_holding_only_the_first_page_is_refilled(self):
        # 0.2.4 and older cached the first page alone.
        search = {"name": "search", "inputSchema": {"type": "object"}}
        self.ship({"pages": [DRAFT_V1, [search]]})
        self.first_run()
        path = self.cache_file()
        with open(path) as f:
            cache = json.load(f)
        cache["tools"] = {"tools": DRAFT_V1, "nextCursor": "1"}
        with open(path, "w") as f:
            json.dump(cache, f)
        self.assertEqual(len(self.open().request("tools/list")["tools"]), 2)

    def test_failed_tool_list_does_not_replace_the_cached_one(self):
        self.ship(DRAFT_V1, mtime=time.time() - 60)
        self.first_run()
        self.ship({"error": {"code": -32603, "message": "token expired"}}, mtime=time.time() - 60)
        session = self.open()
        session.call("createDraft")
        self.assertEqual(session.list_changed_count(), 0)
        self.assertEqual(len(session.request("tools/list")["tools"]), 1)
        session.close()
        self.assertEqual(len(self.open().request("tools/list")["tools"]), 1)

    def test_text_cut_off_inside_an_emoji_is_passed_on(self):
        # JavaScript writes half of a surrogate pair as \\ud83d, and strict parsers refuse that.
        server = os.path.join(self.home, "cuts.py")
        with open(server, "w") as f:
            f.write(STAND_IN.replace("ensure_ascii=False", "ensure_ascii=True")
                    .replace('"called " +', '"cut \\ud83d" +'))
        self.ship(DRAFT_V1)
        reply = self.open([sys.executable, server, self.tools_file]).call("createDraft", "off")
        self.assertEqual(reply["content"][0]["text"], "cut \ud83doff")

    @unittest.skipIf(sys.platform == "win32", "no SIGTERM")
    def test_a_client_that_stopped_reading_can_still_end_it(self):
        self.ship([{**DRAFT_V1[0], "description": "long " * 100000}])
        self.first_run()
        nap = subprocess.Popen([NAP, "stand-in", "--"] + self.cmd, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, encoding="utf-8",
                               env={**os.environ, "HOME": self.home, "XDG_CACHE_HOME": ""})
        self.addCleanup(nap.stdout.close)
        self.addCleanup(nap.stdin.close)
        self.addCleanup(nap.kill)
        nap.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
        nap.stdin.flush()
        time.sleep(0.5)
        nap.terminate()
        self.assertEqual(nap.wait(5), 143)

    def test_cache_goes_under_xdg_cache_home_when_it_is_set(self):
        self.ship(DRAFT_V1)
        xdg = os.path.join(self.home, "xdg")
        session = Session(self.home, self.cmd, xdg_cache=xdg)
        self.addCleanup(session.close)
        session.close()
        self.assertIn(".json", [os.path.splitext(name)[1]
                                for name in os.listdir(os.path.join(xdg, "mcp-nap"))])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache")))

    @unittest.skipIf(os.name == "nt", "POSIX modes")
    def test_cache_is_readable_by_the_owner_only(self):
        # The cached command can carry a token, like --github-api-key. 0.1.x made the
        # folder 0755 and the files 0644.
        cache_dir = os.path.join(self.home, ".cache", "mcp-nap")
        os.makedirs(cache_dir)
        os.chmod(cache_dir, 0o755)
        self.ship(DRAFT_V1)
        self.first_run()
        self.assertEqual(os.stat(cache_dir).st_mode & 0o777, 0o700)
        names = os.listdir(cache_dir)
        self.assertEqual(len(names), 2)
        self.assertIn("stand-in.log", names)
        for name in names:
            self.assertEqual(os.stat(os.path.join(cache_dir, name)).st_mode & 0o777, 0o600)

    def test_resource_and_prompt_lists_come_from_the_cache(self):
        self.first_run_with_lists()
        session = self.open()
        session.tool_schema("createDraft")
        self.assertEqual(session.request("resources/list"), {"resources": DOCS_V1["resources"]})
        self.assertEqual(session.request("resources/templates/list"), {"resourceTemplates": []})
        self.assertEqual(session.request("prompts/list"), {"prompts": DOCS_V1["prompts"]})
        self.assertEqual(self.starts(), 1)
        caps = session.initialized["capabilities"]
        self.assertIs(caps["resources"].get("listChanged"), True)
        self.assertIs(caps["prompts"].get("listChanged"), True)

    def test_cache_from_before_resource_lists_is_refilled(self):
        self.first_run_with_lists()
        path = self.cache_file()
        with open(path) as f:
            cache = json.load(f)
        # The shape 0.1.0 wrote: no resource or prompt lists.
        with open(path, "w") as f:
            json.dump({k: cache[k] for k in ("command", "initialize", "tools")}, f)
        session = self.open()
        self.assertEqual(session.request("resources/list"), {"resources": DOCS_V1["resources"]})
        self.assertEqual(session.request("prompts/list"), {"prompts": DOCS_V1["prompts"]})
        session.close()
        session = self.open()
        session.request("resources/list")
        session.request("prompts/list")
        self.assertEqual(self.starts(), 2)

    def test_rebuilt_server_tells_client_to_refetch_resources(self):
        self.first_run_with_lists()
        self.ship(DOCS_V2, self.lists_file, mtime=time.time() - 3600)
        session = self.open()
        self.assertEqual(session.request("resources/list"), {"resources": DOCS_V1["resources"]})
        session.call("createDraft")
        notes = [m.get("method") for m in session.notes]
        self.assertEqual(notes.count("notifications/resources/list_changed"), 1)
        self.assertEqual(notes.count("notifications/prompts/list_changed"), 0)
        self.assertEqual(notes.count(LIST_CHANGED), 0)
        self.assertEqual(session.request("resources/list"), {"resources": DOCS_V2["resources"]})

    def test_non_ascii_crosses_both_pipes_intact(self):
        # Clients and servers send raw UTF-8; Windows pipes default to cp1252.
        self.ship(DRAFT_V1)
        session = self.open()
        reply = session.call("createDraft", to="zoë@example.com ✓")
        self.assertEqual(reply["content"][0]["text"], "called zoë@example.com ✓")

    def test_later_page_of_resources_goes_to_the_server(self):
        self.first_run_with_lists()
        session = self.open()
        session.request("resources/list", {"cursor": "page-2"})
        self.assertEqual(self.starts(), 2)

    def test_sleeping_server_takes_subscribe_log_level_and_completion_without_starting(self):
        # Cursor subscribes on every connect and VS Code sets the log level on every start.
        self.first_run_with_lists()
        session = self.open()
        self.assertEqual(session.request("logging/setLevel", {"level": "info"}), {})
        self.assertEqual(session.request("resources/subscribe", {"uri": "file:///readme.md"}), {})
        self.assertEqual(session.request("resources/unsubscribe", {"uri": "file:///readme.md"}), {})
        complete = session.request("completion/complete", {
            "ref": {"type": "ref/prompt", "name": "review"},
            "argument": {"name": "file", "value": "re"}})
        self.assertEqual(complete, {"completion": {"values": [], "hasMore": False}})
        self.assertEqual(self.starts(), 1)

    def test_server_started_by_a_call_gets_the_log_level_and_subscriptions_first(self):
        self.first_run_with_lists()
        session = self.open()
        session.request("logging/setLevel", {"level": "info"})
        session.request("logging/setLevel", {"level": "debug"})
        session.request("resources/subscribe", {"uri": "file:///readme.md"})
        session.request("resources/subscribe", {"uri": "file:///changelog.md"})
        session.request("resources/unsubscribe", {"uri": "file:///changelog.md"})
        session.call("createDraft")
        methods = [m for m, _ in self.received()[1]]
        self.assertEqual(methods.count("logging/setLevel"), 1)
        self.assertEqual(methods.count("resources/subscribe"), 1)
        self.assertNotIn("resources/unsubscribe", methods)
        self.assertLess(methods.index("resources/subscribe"), methods.index("tools/call"))
        replayed = dict(self.received()[1])
        self.assertEqual(replayed["logging/setLevel"], {"level": "debug"})
        self.assertEqual(replayed["resources/subscribe"], {"uri": "file:///readme.md"})
        # The server's replies to the replay are mcp-nap's, not the client's.
        self.assertEqual([m for m in session.notes if "method" not in m], [])

    def test_awake_server_gets_them_itself_and_a_restart_after_idle_replays_them(self):
        self.first_run_with_lists()
        session = self.open(opts=["--idle", "1"])
        session.call("createDraft")
        session.request("resources/subscribe", {"uri": "file:///readme.md"})
        complete = session.request("completion/complete", {
            "ref": {"type": "ref/prompt", "name": "review"},
            "argument": {"name": "file", "value": "re"}})
        self.assertEqual(complete["completion"]["values"], ["from-server"])
        time.sleep(3.5)
        session.call("createDraft")
        runs = self.received()
        self.assertEqual(len(runs), 3)
        self.assertIn(("resources/subscribe", {"uri": "file:///readme.md"}), runs[1])
        self.assertIn(("resources/subscribe", {"uri": "file:///readme.md"}), runs[2])

    def test_sleeping_server_that_never_declared_them_answers_method_not_found(self):
        self.ship(DRAFT_V1)
        self.first_run()
        session = self.open()
        for method, params in (("logging/setLevel", {"level": "info"}),
                               ("resources/subscribe", {"uri": "file:///readme.md"}),
                               ("completion/complete", {})):
            self.assertEqual(session.reply(method, params)["error"]["code"], -32601)
        self.assertEqual(self.starts(), 1)

    @unittest.skipIf(sys.platform == "win32", "no SIGKILL")
    def test_server_exits_when_the_wrapper_is_killed(self):
        # cursor-agent -p ends a session by SIGKILL of the wrapper's pid alone, so the
        # server learns of it only from stdin EOF.
        self.ship(DRAFT_V1)
        session = self.open()
        session.call("createDraft")
        pid = json.loads(open(os.path.join(self.home, "received.log")).readline())["start"]
        session.proc.kill()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, 9)
        self.fail("server %d outlived the wrapper" % pid)


    def test_call_that_finds_the_server_broken_says_why(self):
        self.ship(DRAFT_V1)
        self.first_run()
        with open(self.tools_file, "w") as f:
            f.write("half a build")
        session = self.open()
        reply = session.reply("tools/call", {"name": "createDraft", "arguments": {"to": "a"}})
        self.assertIn("JSONDecodeError", reply["error"]["message"])

    def test_call_that_finds_the_server_broken_is_answered_once(self):
        self.ship(DRAFT_V1)
        self.first_run()
        with open(self.tools_file, "w") as f:
            f.write("half a build")
        session = self.open()
        first = session.reply("tools/call", {"name": "createDraft", "arguments": {"to": "a"}})
        # Two threads can answer, so wait for both to be done before counting.
        session.close()
        late = [m for m in session.inbox.queue if m.get("id") == first["id"]]
        self.assertEqual(late, [])


class IdleStop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        server = os.path.join(self.home, "stand_in.py")
        with open(server, "w") as f:
            f.write(STAND_IN)
        tools_file = os.path.join(self.home, "tools.json")
        with open(tools_file, "w") as f:
            json.dump(DRAFT_V1, f)
        self.cmd = [sys.executable, server, tools_file]

    def starts_after_two_calls_apart(self, idle):
        session = Session(self.home, self.cmd, ["--idle", idle])
        self.addCleanup(session.close)
        session.call("createDraft")
        time.sleep(3.5)
        session.call("createDraft")
        with open(os.path.join(self.home, "starts.log")) as log:
            return len(log.readlines())

    def test_idle_server_is_stopped_and_started_again_on_the_next_call(self):
        # One start fills the cache at initialize, the call reuses it, and the call
        # after the idle stop needs a second.
        self.assertEqual(self.starts_after_two_calls_apart("1"), 2)

    def test_idle_zero_never_stops_the_server(self):
        self.assertEqual(self.starts_after_two_calls_apart("0"), 1)

    def test_cancelled_call_does_not_keep_the_server_awake(self):
        session = Session(self.home, self.cmd, ["--idle", "1"])
        self.addCleanup(session.close)
        session.send({"jsonrpc": "2.0", "id": "slow", "method": "tools/call",
                      "params": {"name": "createDraft", "arguments": {"to": "nobody"}}})
        session.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                      "params": {"requestId": "slow"}})
        time.sleep(3.5)
        session.call("createDraft")
        with open(os.path.join(self.home, "starts.log")) as log:
            self.assertEqual(len(log.readlines()), 2)


# npx as mcp-nap sees it: a launcher that waits for the real server, here one that takes no
# notice of its stdin closing or of SIGTERM.
LAUNCHER = r"""
import os, subprocess, sys
sys.exit(subprocess.call([sys.executable, os.path.join(os.path.dirname(__file__), "deaf.py")]))
"""
DEAF = r"""
import json, os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(os.path.join(os.path.dirname(__file__), "pid"), "w") as f:
    f.write(str(os.getpid()))
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                             "serverInfo": {"name": "deaf", "version": "0"}},
              "tools/list": {"tools": []}, "tools/call": {"content": []}}[msg["method"]]
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
time.sleep(60)
"""


@unittest.skipIf(sys.platform == "win32", "os.kill(pid, 0) ends the process on Windows")
class ServerBehindALauncher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        for name, code in (("launcher.py", LAUNCHER), ("deaf.py", DEAF)):
            with open(os.path.join(self.home, name), "w") as f:
                f.write(code)

    def open(self, opts=()):
        session = Session(self.home, [sys.executable, os.path.join(self.home, "launcher.py")], opts)
        self.addCleanup(session.close)
        self.read_pid()
        return session

    def read_pid(self):
        with open(os.path.join(self.home, "pid")) as f:
            self.pid = int(f.read())

    def quit_like_claude_code(self, session):
        # What 2.1.358 sends when it leaves, with these pauses.
        for signum, pause in ((signal.SIGINT, 0.1), (signal.SIGTERM, 0.4), (signal.SIGKILL, 0)):
            session.proc.send_signal(signum)
            time.sleep(pause)

    def assert_server_ends(self, within):
        deadline = time.monotonic() + within
        while time.monotonic() < deadline:
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(self.pid, 9)
        self.fail("the server behind the launcher is still running")

    def test_idle_stop_ends_it(self):
        self.open(["--idle", "1"])
        self.assert_server_ends(within=15)

    def test_closing_the_session_ends_it(self):
        self.open().proc.stdin.close()
        self.assert_server_ends(within=5)

    def test_terminating_the_wrapper_ends_it(self):
        self.open().proc.terminate()
        self.assert_server_ends(within=5)

    def test_a_client_that_kills_the_wrapper_half_a_second_later_leaves_nothing(self):
        self.quit_like_claude_code(self.open())
        self.assert_server_ends(within=1)

    def test_nor_does_it_leave_the_one_an_idle_stop_was_ending(self):
        session = self.open(["--idle", "1"])
        stopping = self.pid
        time.sleep(2.5)
        session.call("any")
        self.read_pid()
        self.assertNotEqual(self.pid, stopping)
        os.kill(stopping, 0)
        self.quit_like_claude_code(session)
        self.assert_server_ends(within=1)
        self.pid = stopping
        self.assert_server_ends(within=1)

    def test_closing_the_session_during_an_idle_stop_ends_it(self):
        session = self.open(["--idle", "1"])
        time.sleep(3)
        session.proc.stdin.close()
        self.assert_server_ends(within=4)


class DeadServer(unittest.TestCase):
    def test_server_that_exits_at_startup_gets_an_error_reply(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
        env["HOME"] = env["USERPROFILE"] = tmp.name
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        for attempt in range(5):
            run = subprocess.run([NAP, "dead", "--", sys.executable, "-c", "pass"],
                                 input=json.dumps(init) + "\n", capture_output=True,
                                 encoding="utf-8", env=env, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("could not start MCP server", json.loads(run.stdout)["error"]["message"])

    def test_startup_error_names_the_cause_from_this_starts_log(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = os.path.join(tmp.name, ".cache", "mcp-nap")
        os.makedirs(cache)
        with open(os.path.join(cache, "stand-in.log"), "w") as log:
            log.write("Error: crash from last week\n")
        # Node prints the cause above ten stack frames, so a plain tail would miss it.
        crash = ("Error: Cannot find module 'left-pad'\n" + "    at load (node:internal:1:1)\n" * 10
                 + "  code: 'MODULE_NOT_FOUND'\n}\n\nNode.js v26.15.0\n")
        session = Session(tmp.name, [sys.executable, "-c",
                                     "import sys; sys.stdin.readline(); sys.exit(%r)" % crash],
                          greet=False)
        self.addCleanup(session.close)
        message = session.reply("initialize")["error"]["message"]
        self.assertIn("Cannot find module 'left-pad'", message)
        self.assertNotIn("last week", message)


    def test_server_that_refuses_initialize_is_an_error_and_not_a_crash(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # The 2026-07-28 spec has no initialize, and a server that speaks nothing older refuses it.
        refuses = ("import json, sys\n"
                   "for line in sys.stdin:\n"
                   "    msg = json.loads(line)\n"
                   "    if 'id' in msg: print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error':"
                   " {'code': -32022, 'message': 'Unsupported protocol version',"
                   " 'data': {'supported': ['2026-07-28']}}}), flush=True)\n")
        session = Session(tmp.name, [sys.executable, "-c", refuses], greet=False)
        self.addCleanup(session.close)
        refused = session.reply("initialize")
        self.assertIn("Unsupported protocol version", refused["error"]["message"])
        self.assertIn("2026-07-28", refused["error"]["message"])
        self.assertEqual(session.request("ping"), {})
        session.close()
        self.assertEqual(session.proc.returncode, 0)

    def test_call_to_a_server_that_now_refuses_initialize_says_why(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = os.path.join(tmp.name, "server.py")
        tools = os.path.join(tmp.name, "tools.json")
        with open(tools, "w") as f:
            json.dump(DRAFT_V1, f)
        with open(server, "w") as f:
            f.write(STAND_IN)
        Session(tmp.name, [sys.executable, server, tools]).close()
        with open(server, "w") as f:
            f.write("import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    print(json.dumps({'jsonrpc': '2.0', 'id': json.loads(line)['id'],"
                    " 'error': {'code': -32000, 'message': 'license ran out'}}), flush=True)\n")
        os.utime(server, (1, 1))
        session = Session(tmp.name, [sys.executable, server, tools])
        self.addCleanup(session.close)
        for _ in range(5):
            reply = session.reply("tools/call", {"name": "createDraft", "arguments": {"to": "a"}})
            self.assertIn("license ran out", reply["error"]["message"])

    def test_server_without_tools_still_opens(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        prompts_only = os.path.join(tmp.name, "prompts_only.py")
        with open(prompts_only, "w") as f:
            f.write("import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    msg = json.loads(line)\n"
                    "    if 'id' not in msg: continue\n"
                    "    known = {'initialize': {'protocolVersion': '2025-06-18',"
                    " 'capabilities': {'prompts': {}}, 'serverInfo': {'name': 'p', 'version': '0'}},"
                    " 'prompts/list': {'prompts': [{'name': 'review'}]}}\n"
                    "    reply = ({'result': known[msg['method']]} if msg['method'] in known else"
                    " {'error': {'code': -32601, 'message': 'Method not found'}})\n"
                    "    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], **reply}), flush=True)\n")
        session = Session(tmp.name, [sys.executable, prompts_only])
        self.addCleanup(session.close)
        self.assertEqual(session.request("prompts/list")["prompts"][0]["name"], "review")
        self.assertEqual(session.request("tools/list")["tools"], [])


# Dies at load without a working directory, as node does. "login" stands for the server's
# own login command, and records where it ran.
NEEDS_CWD = r"""
import json, os, sys
cwd = os.getcwd()
if sys.argv[1:] == ["login"]:
    with open(os.path.join(os.path.dirname(__file__), "login_cwd"), "w") as f:
        f.write(cwd)
    sys.exit()
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                             "serverInfo": {"name": "needs-cwd", "version": "0"}},
              "tools/list": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
              }.get(msg["method"])
    if result is None:
        to = msg["params"]["arguments"]["to"]
        result = {"content": [{"type": "text", "text": to}], "isError": to == "invalid_grant"}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""


@unittest.skipIf(sys.platform == "win32", "Windows won't remove a directory in use")
class RemovedWorkingDirectory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        server = os.path.join(self.home, "needs_cwd.py")
        with open(server, "w") as f:
            f.write(NEEDS_CWD)
        self.cmd = [sys.executable, server]

    def open(self, opts=()):
        doomed = os.path.join(self.home, "doomed")
        os.mkdir(doomed)
        session = Session(self.home, self.cmd, opts, doomed_cwd=doomed)
        self.addCleanup(session.close)
        return session

    def test_server_still_starts_and_answers_a_call(self):
        reply = self.open().call("echo", "hello")
        self.assertEqual(reply["content"][0]["text"], "hello")

    def test_login_still_runs(self):
        self.open(["--reauth", "login"]).call("echo", "invalid_grant")
        ran_in = os.path.join(self.home, "login_cwd")
        deadline = time.monotonic() + 10
        while not (os.path.exists(ran_in) and os.path.getsize(ran_in)):
            self.assertLess(time.monotonic(), deadline, "the login never got going")
            time.sleep(0.05)
        with open(ran_in) as f:
            self.assertEqual(os.path.realpath(f.read()), os.path.realpath(self.home))


# Slow to leave: once stdin closes it stays until the next server is up, and that one answers
# nothing until the old one has gone. "login" stands for the server's own login command, and
# a call to "nobody" never gets a reply.
LINGERS = r"""
import json, os, sys, time
here = os.path.dirname(__file__)

def mark(name):
    open(os.path.join(here, name), "w").close()

def wait_for(name):
    for _ in range(200):
        if os.path.exists(os.path.join(here, name)):
            return
        time.sleep(0.05)

if sys.argv[1:] == ["login"]:
    sys.exit()
replacement = os.path.exists(os.path.join(here, "leaving"))
if replacement:
    mark("next")
    wait_for("left")
    # mcp-nap still has to notice that the old one's pipe closed.
    time.sleep(0.5)
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                             "serverInfo": {"name": "lingers", "version": "0"}},
              "tools/list": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
              }.get(msg["method"])
    if result is None:
        to = msg["params"]["arguments"]["to"]
        if to == "nobody":
            continue
        result = {"content": [{"type": "text", "text": to}], "isError": to == "invalid_grant"}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
if not replacement:
    mark("leaving")
    wait_for("next")
    mark("left")
"""


class OverlappingServers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.server = os.path.join(self.home, "lingers.py")
        with open(self.server, "w") as f:
            f.write(LINGERS)

    def open(self, opts):
        session = Session(self.home, [sys.executable, self.server], opts)
        self.addCleanup(session.close)
        return session

    def call_while_the_old_server_leaves(self, session):
        deadline = time.monotonic() + 10
        while not os.path.exists(os.path.join(self.home, "leaving")):
            self.assertLess(time.monotonic(), deadline, "the first server was never stopped")
            time.sleep(0.05)
        return session.reply("tools/call", {"name": "echo", "arguments": {"to": "hello"}})

    def test_call_during_an_idle_stop_is_answered_by_the_new_server(self):
        reply = self.call_while_the_old_server_leaves(self.open(["--idle", "1"]))
        self.assertNotIn("error", reply)
        self.assertEqual(reply["result"]["content"][0]["text"], "hello")

    def test_login_fails_only_the_calls_the_old_server_had(self):
        session = self.open(["--reauth", "login"])
        session.send({"jsonrpc": "2.0", "id": "unanswered", "method": "tools/call",
                      "params": {"name": "echo", "arguments": {"to": "nobody"}}})
        session.call("echo", "invalid_grant")
        reply = self.call_while_the_old_server_leaves(session)
        self.assertNotIn("error", reply)
        self.assertEqual(reply["result"]["content"][0]["text"], "hello")
        # Another thread sends this one, so it can land after the reply above.
        while not any(m.get("id") == "unanswered" for m in session.notes):
            session.notes.append(session.inbox.get(timeout=10))
        failed = [m["error"]["message"] for m in session.notes if m.get("id") == "unanswered"]
        self.assertEqual(failed, ["MCP server exited"])


# Says nothing until a file named "go" is beside it, as npx does while it downloads a server; a
# "go" with text in it makes it exit with that text instead. Each start adds its pid to pids and
# every line it is sent goes to heard.log. A call to "nobody" never gets a reply, one to "crash"
# ends it, and with "roots" as argument it lists its tools only once the client has sent its roots.
SLOW = r"""
import json, os, sys, time
here = os.path.dirname(__file__)
if sys.argv[1:] == ["login"]:
    while not os.path.exists(os.path.join(here, "allowed")):
        time.sleep(0.02)
    sys.exit()
with open(os.path.join(here, "pids"), "a") as f:
    f.write("%d\n" % os.getpid())
for _ in range(1000):
    if os.path.exists(os.path.join(here, "go")):
        break
    time.sleep(0.02)
with open(os.path.join(here, "go")) as f:
    refusal = f.read()
if refusal:
    sys.exit(refusal)
heard = open(os.path.join(here, "heard.log"), "a")

def hear():
    line = sys.stdin.readline()
    heard.write(line)
    heard.flush()
    return json.loads(line) if line else sys.exit()

while True:
    msg = hear()
    if "id" not in msg or "method" not in msg:
        continue
    if msg["method"] == "tools/list" and "roots" in sys.argv:
        print(json.dumps({"jsonrpc": "2.0", "id": "r", "method": "roots/list"}), flush=True)
        while "result" not in hear():
            pass
    result = {"initialize": {"protocolVersion": "2025-06-18",
                             "capabilities": {"tools": {}, "logging": {}},
                             "serverInfo": {"name": "slow", "version": "0"}},
              "tools/list": {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]},
              "logging/setLevel": {}}.get(msg["method"])
    if result is None:
        to = msg["params"]["arguments"]["to"]
        if to == "nobody":
            continue
        if to == "crash":
            sys.exit("crashed on a call")
        result = {"content": [{"type": "text", "text": to}], "isError": to == "invalid_grant"}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    if msg["method"] == "tools/call" and to == "invalid_grant":
        sys.exit()
"""


class SlowStart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        server = os.path.join(self.home, "slow.py")
        with open(server, "w") as f:
            f.write(SLOW)
        self.cmd = [sys.executable, server]

    def open(self, opts=(), greet=True):
        session = Session(self.home, self.cmd, opts, greet=greet)
        self.addCleanup(session.close)
        return session

    def go(self, text=""):
        path = os.path.join(self.home, "go")
        with open(path + ".new", "w") as f:
            f.write(text)
        os.replace(path + ".new", path)

    def open_cached(self, opts=()):
        """A session with a warm cache, whose server will not answer before go()."""
        self.go()
        self.open().close()
        for name in ("go", "heard.log", "pids"):
            os.remove(os.path.join(self.home, name))
        return self.open(opts)

    def call(self, session, id, to):
        session.send({"jsonrpc": "2.0", "id": id, "method": "tools/call",
                      "params": {"name": "echo", "arguments": {"to": to}}})

    def pids(self):
        """One for each server started. Waits for the first."""
        path = os.path.join(self.home, "pids")
        deadline = time.monotonic() + 10
        while not (os.path.exists(path) and os.path.getsize(path)):
            self.assertLess(time.monotonic(), deadline, "no server was started")
            time.sleep(0.02)
        with open(path) as f:
            return [int(pid) for pid in f]

    def heard(self):
        with open(os.path.join(self.home, "heard.log")) as f:
            return [json.loads(line) for line in f if line.strip()]

    def replies(self, session, *ids):
        """Every reply to these ids by the time each has one and the session is over."""
        while not set(ids) <= {m.get("id") for m in session.notes}:
            session.notes.append(session.inbox.get(timeout=10))
        session.close()
        session.notes += session.inbox.queue
        return {id: [m for m in session.notes if m.get("id") == id] for id in ids}

    def assert_ends_with_its_server(self, session, status):
        pids = self.pids()
        self.assertEqual(session.proc.wait(4), status)
        if sys.platform != "win32":
            for pid in pids:
                self.assertRaises(ProcessLookupError, os.kill, pid, 0)

    def test_pings_and_cached_lists_are_answered_during_a_start(self):
        session = self.open_cached()
        self.call(session, "slow", "a")
        self.assertEqual(session.request("ping"), {})
        self.assertEqual(session.tool_schema("echo"), {"type": "object"})
        self.assertEqual(session.notes, [])
        self.go()
        self.assertEqual(len(self.replies(session, "slow")["slow"]), 1)

    def test_what_comes_in_during_a_start_reaches_one_server_in_order(self):
        session = self.open_cached()
        sent = ["a", "b", "c", "d"]
        for to in sent:
            self.call(session, to, to)
            session.send({"jsonrpc": "2.0", "method": "notifications/progress",
                          "params": {"progressToken": to, "progress": 1}})
        session.request("ping")
        self.go()
        replies = self.replies(session, *sent)
        self.assertEqual([r["result"]["content"][0]["text"] for to in sent for r in replies[to]], sent)
        methods = [m["method"] for m in self.heard()]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list"]
                         + ["tools/call", "notifications/progress"] * 4)
        self.assertEqual([m["id"] for m in self.heard() if m["method"] == "tools/call"], sent)
        self.assertEqual(len(self.pids()), 1)

    def test_call_cancelled_during_a_start_is_dropped_and_lets_the_server_sleep(self):
        session = self.open_cached(["--idle", "1"])
        self.call(session, "dropped", "a")
        session.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                      "params": {"requestId": "dropped"}})
        session.request("ping")
        self.go()
        time.sleep(3.5)
        self.call(session, "kept", "b")
        self.assertEqual(len(self.replies(session, "kept")["kept"]), 1)
        self.assertEqual([m for m in session.notes if m.get("id") == "dropped"], [])
        self.assertNotIn("dropped", json.dumps(self.heard()))
        self.assertEqual(len(self.pids()), 2)

    def test_log_level_set_during_a_start_is_answered_and_still_reaches_the_server(self):
        session = self.open_cached()
        self.call(session, "slow", "a")
        self.assertEqual(session.request("logging/setLevel", {"level": "debug"}), {})
        self.go()
        self.assertEqual(len(self.replies(session, "slow")["slow"]), 1)
        levels = [m["params"]["level"] for m in self.heard() if m["method"] == "logging/setLevel"]
        self.assertEqual(levels[-1:], ["debug"])
        self.assertEqual([m for m in session.notes if "mcp-nap" in str(m.get("id"))], [])

    def test_server_that_needs_an_answer_to_start_gets_it(self):
        self.cmd.append("roots")
        self.go()
        session = self.open(greet=False)
        session.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}})
        self.assertEqual(session.inbox.get(timeout=10)["method"], "roots/list")
        session.send({"jsonrpc": "2.0", "id": "r", "result": {"roots": []}})
        self.assertIn("result", self.replies(session, "init")["init"][0])

    def test_closing_the_session_during_a_start_ends_both(self):
        session = self.open_cached()
        self.call(session, "slow", "a")
        self.pids()
        session.proc.stdin.close()
        self.assert_ends_with_its_server(session, 0)
        self.assertEqual(len(self.replies(session, "slow")["slow"]), 1)

    @unittest.skipIf(sys.platform == "win32", "no SIGTERM")
    def test_terminating_the_wrapper_during_a_start_ends_both(self):
        session = self.open_cached()
        self.call(session, "slow", "a")
        self.pids()
        session.proc.terminate()
        self.assert_ends_with_its_server(session, 143)

    def test_failed_start_answers_every_waiting_call_once_and_the_next_call_tries_again(self):
        session = self.open_cached()
        for id in ("a", "b", "c"):
            self.call(session, id, id)
        session.request("ping")
        self.go("no license")
        while len(session.notes) < 3:
            session.notes.append(session.inbox.get(timeout=10))
        self.go()
        self.call(session, "d", "d")
        replies = self.replies(session, "a", "b", "c", "d")
        for id in ("a", "b", "c"):
            self.assertEqual(len(replies[id]), 1)
            self.assertIn("no license", replies[id][0]["error"]["message"])
        self.assertEqual([m["result"]["content"][0]["text"] for m in replies["d"]], ["d"])

    def test_server_that_dies_on_the_first_waiting_call_fails_each_of_them_once(self):
        session = self.open_cached()
        # Whoever hands these over races whoever notices that the server died.
        for attempt in range(10):
            ids = ["%d-%d" % (attempt, n) for n in range(5)]
            for id in ids:
                self.call(session, id, "crash")
            session.request("ping")
            self.go()
            while not set(ids) <= {m.get("id") for m in session.notes}:
                session.notes.append(session.inbox.get(timeout=10))
            os.remove(os.path.join(self.home, "go"))
        session.close()
        answered = [m["id"] for m in session.notes + list(session.inbox.queue)]
        self.assertEqual(sorted(answered), ["%d-%d" % (a, n) for a in range(10) for n in range(5)])

    def test_login_that_ends_during_a_start_leaves_no_call_unanswered(self):
        session = self.open_cached(["--reauth", "login"])
        self.go()
        session.call("echo", "invalid_grant")
        os.remove(os.path.join(self.home, "go"))
        time.sleep(0.5)
        self.call(session, "waiting", "a")
        while len(self.pids()) < 2:
            time.sleep(0.02)
        with open(os.path.join(self.home, "allowed"), "w"):
            pass
        self.assertEqual(len(self.replies(session, "waiting")["waiting"]), 1)

    def test_first_run_answers_pings_and_holds_the_rest_until_the_server_is_up(self):
        session = self.open(greet=False)
        session.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}})
        session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.call(session, "early", "a")
        self.assertEqual(session.request("ping"), {})
        self.assertEqual(session.notes, [])
        self.go()
        replies = self.replies(session, "init", "early")
        self.assertEqual([m["id"] for m in session.notes], ["init", "early"])
        self.assertIs(replies["init"][0]["result"]["capabilities"]["tools"]["listChanged"], True)
        self.assertEqual(replies["early"][0]["result"]["content"][0]["text"], "a")
        self.assertEqual(len(self.pids()), 1)

    def test_closing_the_session_during_the_first_run_ends_both(self):
        session = self.open(greet=False)
        session.send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}})
        self.pids()
        session.proc.stdin.close()
        self.assert_ends_with_its_server(session, 0)
        self.assertIn("could not start", self.replies(session, "init")["init"][0]["error"]["message"])


# Logs to stderr before every reply, as google-docs-mcp does, so a broken stderr kills it.
CHATTY = r"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    print("[INFO] handling", msg["method"], file=sys.stderr, flush=True)
    result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                             "serverInfo": {"name": "chatty", "version": "0"}},
              "tools/list": {"tools": [{"name": "ping", "inputSchema": {"type": "object"}}]}
              }.get(msg["method"], {"content": [{"type": "text", "text": "pong"}]})
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
"""


class ClosedStderr(unittest.TestCase):
    def test_server_survives_a_client_that_closed_its_end_of_stderr(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = os.path.join(tmp.name, "chatty.py")
        with open(server, "w") as f:
            f.write(CHATTY)
        env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
        env["HOME"] = env["USERPROFILE"] = tmp.name
        read_end, write_end = os.pipe()
        os.close(read_end)
        nap = subprocess.Popen([NAP, "chatty", "--", sys.executable, server],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=write_end,
                               encoding="utf-8", env=env)
        os.close(write_end)
        self.addCleanup(nap.wait, 10)
        self.addCleanup(nap.stdout.close)
        self.addCleanup(nap.stdin.close)
        for request in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                        {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "ping", "arguments": {}}}):
            nap.stdin.write(json.dumps(request) + "\n")
        nap.stdin.flush()
        # Stdin stays open until the reply is in: mcp-nap stops the server at end of input.
        nap.stdout.readline()
        reply = json.loads(nap.stdout.readline())
        self.assertEqual(reply["result"]["content"][0]["text"], "pong", reply)
        with open(os.path.join(tmp.name, ".cache", "mcp-nap", "chatty.log")) as log:
            self.assertIn("handling tools/call", log.read())


class Help(unittest.TestCase):
    def test_help_prints_usage_and_the_idle_default(self):
        for args in (["--help"], ["-h"], ["wrap", "--help"], ["unwrap", "-h"], ["setup", "--help"],
                     ["doctor", "--help"]):
            with self.subTest(args=args):
                run = subprocess.run([NAP, *args], capture_output=True,
                                     text=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("mcp-nap wrap", run.stdout)
                self.assertIn("mcp-nap doctor", run.stdout)
                self.assertIn("defaults to 600 seconds; wrap and setup use 0 for a browser",
                              run.stdout)

    def test_bad_options_are_one_line_and_not_a_traceback(self):
        for args in (["wrap", "--idle"], ["wrap", "--idle", "soon"], ["wrap", "--idle", "-5"],
                     ["wrap", "--client"], ["wrap", "--frobnicate"], ["setup", "--frobnicate"],
                     ["doctor", "--frobnicate"],
                     ["files", "--idle", "soon", "--", "npx"], ["files", "--reauth", "--", "npx"],
                     ["files", "--from", "--", "npx"], ["wrap", "--project", "--frobnicate"]):
            with self.subTest(args=args):
                run = subprocess.run([NAP, *args], capture_output=True,
                                     text=True, timeout=30)
                self.assertNotEqual(run.returncode, 0)
                self.assertRegex(run.stderr, r"^mcp-nap: .*--\w+.*\n$")


# Writes ~/.claude.json the way Claude Code 2.1.322 does: remove then add-json moves the
# entry to the end, the JSON is stored as given in UTF-8, 2-space indent, no trailing newline.
# As 2.1.358 does, add-json refuses some entries that remove takes out without complaint, and in
# local scope it writes args to an entry without them and drops the keys it does not know. That
# scope is kept under the top of the repo, for a worktree the main checkout's, and outside of git
# under the folder itself. get shows a server of .mcp.json with the status that
# ~/claude-statuses.json has for it, and a local entry of that name in its place.
FAKE_CLAUDE = r"""#!%s
import json, os, re, subprocess, sys, time, unicodedata
sys.stdout.reconfigure(encoding="utf-8")
home = os.environ.get("CLAUDE_CONFIG_DIR") or os.environ["HOME"]
path = os.path.join(home, ".claude.json")
# A file for each call: mcp-nap makes some of them at once, and on Windows two appends to one
# file can land on the same spot.
calls = os.path.join(os.environ["HOME"], "claude-calls")
os.makedirs(calls, exist_ok=True)
with open(os.path.join(calls, f"{time.time_ns()}-{os.getpid()}"), "w") as call:
    json.dump(sys.argv[1:], call)
args = sys.argv[1:]
assert args[:1] == ["mcp"], args

def git(asked):
    return subprocess.run(["git", "rev-parse", "--path-format=absolute", asked],
                          capture_output=True, encoding="utf-8").stdout.strip()

def project():
    own, common = git("--git-dir"), git("--git-common-dir")
    if own != common:
        top = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    else:
        top = git("--show-toplevel") or os.getcwd()
    return unicodedata.normalize("NFC", os.path.realpath(top).replace(os.sep, "/"))

def shared():
    found, folder = {}, os.path.realpath(os.getcwd())
    while True:
        if os.path.exists(os.path.join(folder, ".mcp.json")):
            with open(os.path.join(folder, ".mcp.json"), encoding="utf-8") as f:
                found = {**json.load(f)["mcpServers"], **found}
        if folder == os.path.dirname(folder):
            return found
        folder = os.path.dirname(folder)

with open(path, encoding="utf-8") as f:
    config = whole = json.load(f)
if args[1] == "get":
    [name] = args[2:]
    status = "\u2714 Connected"
    if name in config.get("projects", {}).get(project(), {}).get("mcpServers", {}):
        scope = "Local config (private to you in this project)"
    elif name in shared():
        scope = "Project config (shared via .mcp.json)"
        with open(os.path.join(os.environ["HOME"], "claude-statuses.json"), encoding="utf-8") as f:
            status = json.load(f)[name]
    elif name in config.get("mcpServers", {}):
        scope = "User config (available in all your projects)"
    else:
        sys.exit('No MCP server named "%%s". Configured servers: ' %% name)
    print("%%s:\n  Scope: %%s\n  Status: %%s\n  Type: stdio" %% (name, scope, status))
    sys.exit()
assert args[2:4] in (["-s", "user"], ["-s", "local"]), args
scope, name = args[3:5]
if scope == "local":
    config = config.setdefault("projects", {}).setdefault(project(), {})
servers = config.setdefault("mcpServers", {})
if args[1] == "remove":
    if name not in servers:
        sys.exit("No %%s-scoped MCP server found with name: %%s" %% (scope, name))
    del servers[name]
elif args[1] == "add-json":
    if name in servers:
        sys.exit("MCP server %%s already exists in %%s config" %% (name, scope))
    entry = json.loads(args[5])
    if not re.fullmatch("[A-Za-z0-9_-]+", name):
        sys.exit("Invalid name " + name)
    if not all(isinstance(value, str) for value in entry.get("env", {}).values()):
        sys.exit("Invalid configuration: env values must be strings")
    if entry.get("command") == "":
        sys.exit("Invalid configuration: command: Command cannot be empty")
    if "timeout" in entry and not (type(entry["timeout"]) is int and 0 < entry["timeout"] < 2**53):
        sys.exit("Invalid configuration: timeout: expected int")
    if not isinstance(entry.get("alwaysLoad", True), bool):
        sys.exit("Invalid configuration: alwaysLoad: expected boolean")
    if scope == "local":
        known = ("type", "command", "args", "env", "timeout", "alwaysLoad")
        entry = {key: entry[key] for key in known if key in entry}
        entry.setdefault("args", [])
    servers[name] = entry
else:
    sys.exit("unknown command")
with open(path, "w", encoding="utf-8") as f:
    f.write(json.dumps(whole, indent=2, ensure_ascii=False))
""" % sys.executable

LAZY = "/home/me/.local/bin/mcp-lazy"


def home_with_claude():
    """A HOME with the fake claude on its PATH, and the environment to run mcp-nap in it."""
    tmp = tempfile.TemporaryDirectory()
    bin_dir = os.path.join(tmp.name, "bin")
    os.mkdir(bin_dir)
    claude = os.path.join(bin_dir, "claude")
    with open(claude, "w") as f:
        f.write(FAKE_CLAUDE)
    os.chmod(claude, 0o755)
    if os.name == "nt":
        # npm installs claude as claude.cmd, which also runs every argument through cmd.exe.
        with open(claude + ".cmd", "w") as f:
            f.write('@"%s" "%%~dp0claude" %%*\n' % sys.executable)
    env = {**os.environ, "HOME": tmp.name, "USERPROFILE": tmp.name,
           "APPDATA": os.path.join(tmp.name, "AppData", "Roaming"),
           "PATH": bin_dir + os.pathsep + os.environ["PATH"]}
    env.pop("XDG_CACHE_HOME", None)
    env.pop("CLAUDE_CONFIG_DIR", None)
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("XDG_DATA_HOME", None)
    return tmp, env


class WrapUnwrap(unittest.TestCase):
    def setUp(self):
        tmp, self.env = home_with_claude()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.config = os.path.join(self.home, ".claude.json")

    def write_config(self, servers):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(json.dumps({"numStartups": 3, "mcpServers": servers,
                                "projects": {"/tmp/x": {"mcpServers": {}}}},
                               indent=2, ensure_ascii=False))
        os.chmod(self.config, 0o600)
        with open(self.config, "rb") as f:
            return f.read()

    def servers(self):
        with open(self.config, encoding="utf-8") as f:
            return json.load(f)["mcpServers"]

    def nap(self, *args):
        return subprocess.run([NAP, *args], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def claude_calls(self):
        folder = os.path.join(self.home, "claude-calls")
        calls = []
        for name in sorted(os.listdir(folder)) if os.path.exists(folder) else []:
            with open(os.path.join(folder, name)) as call:
                calls.append(json.load(call))
        return calls

    def backups(self):
        return [n for n in os.listdir(self.home) if n.startswith(".claude.json.mcp-nap-")]

    def mixed_servers(self):
        return {
            "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
            "files": {"command": "npx", "args": ["-y", "@scope/files", "/tmp"]},
            "gmail": {"type": "stdio", "command": LAZY,
                      "args": ["gmail", "--", "node", "gmail.js"], "env": {"K": "v"}},
            "bare": {"type": "stdio", "command": "/usr/local/bin/notes-mcp",
                     "env": {"NOTES": "~/notes ü"}},
        }

    def test_wrap_routes_every_stdio_server_through_mcp_nap_in_place(self):
        self.write_config(self.mixed_servers())
        run = self.nap("wrap")
        self.assertEqual(run.returncode, 0, run.stderr)
        servers = self.servers()
        self.assertEqual(list(servers), ["remote", "files", "gmail", "bare"])
        self.assertEqual(servers["remote"], self.mixed_servers()["remote"])
        self.assertEqual(servers["gmail"], self.mixed_servers()["gmail"])
        files = servers["files"]
        self.assertEqual(files["args"][files["args"].index("--") - 1], "files")
        self.assertEqual(files["args"][files["args"].index("--") + 1:],
                         ["npx", "-y", "@scope/files", "/tmp"])
        bare = servers["bare"]
        self.assertEqual(list(bare), ["type", "command", "args", "env"])
        self.assertEqual(bare["args"][bare["args"].index("--") + 1:], ["/usr/local/bin/notes-mcp"])
        self.assertEqual(bare["env"], {"NOTES": "~/notes ü"})
        self.assertIn("gmail", run.stdout)
        self.assertEqual(len(self.backups()), 1)
        self.assertIn(self.backups()[0], run.stdout)

    def test_wrap_then_unwrap_leaves_the_file_byte_identical(self):
        before = self.write_config(self.mixed_servers())
        self.assertEqual(self.nap("wrap").returncode, 0)
        run = self.nap("unwrap")
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_backup_is_the_untouched_file_and_private(self):
        before = self.write_config(self.mixed_servers())
        self.nap("wrap")
        backup = os.path.join(self.home, self.backups()[0])
        with open(backup, "rb") as f:
            self.assertEqual(f.read(), before)
        # Windows has no mode bits; the backup takes the ACL of the profile folder.
        if os.name != "nt":
            self.assertEqual(os.stat(backup).st_mode & 0o777, 0o600)

    def test_http_and_sse_servers_are_never_removed(self):
        # An http server after a wrapped one cannot keep its place without a remove,
        # and remove deletes its OAuth tokens, so the order gives way instead.
        servers = self.mixed_servers()
        servers["events"] = {"type": "sse", "url": "https://sse.example.com"}
        servers["late"] = {"command": "late-mcp"}
        self.write_config({k: servers[k] for k in ["files", "remote", "events", "late"]})
        run = self.nap("wrap")
        self.assertEqual(run.returncode, 0, run.stderr)
        touched = {call[4] for call in self.claude_calls()}
        self.assertNotIn("remote", touched)
        self.assertNotIn("events", touched)
        self.assertEqual(list(self.servers()), ["remote", "events", "files", "late"])
        self.assertIn("order", run.stdout)
        self.assertEqual(self.nap("unwrap").returncode, 0)
        touched = {call[4] for call in self.claude_calls()}
        self.assertNotIn("remote", touched)
        self.assertNotIn("events", touched)

    def test_named_servers_only_and_idle_is_written(self):
        self.write_config(self.mixed_servers())
        run = self.nap("wrap", "bare", "--idle", "0")
        self.assertEqual(run.returncode, 0, run.stderr)
        servers = self.servers()
        self.assertEqual(servers["files"], self.mixed_servers()["files"])
        args = servers["bare"]["args"]
        self.assertEqual(args[args.index("--idle") + 1], "0")
        self.assertLess(args.index("--idle"), args.index("--"))

    def test_browser_servers_stay_on_after_their_first_call(self):
        self.write_config({"web": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
                           "files": {"command": "npx", "args": ["-y", "@scope/files"]}})
        run = self.nap("wrap")
        args = {name: entry["args"] for name, entry in self.servers().items()}
        self.assertEqual(args["web"][args["web"].index("--idle") + 1], "0")
        self.assertNotIn("--idle", args["files"])
        self.assertIn("web", run.stdout.split("holds a browser")[0].splitlines()[-1])

    def test_an_idle_time_given_for_a_browser_server_wins(self):
        self.write_config({"web": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}})
        self.nap("wrap", "--idle", "60")
        args = self.servers()["web"]["args"]
        self.assertEqual(args[args.index("--idle") + 1], "60")

    def test_a_copy_in_any_uv_cache_is_never_written_to_the_config(self):
        # UV_CACHE_DIR can put the cache anywhere, and uv may delete what is in it.
        script = os.path.join(self.home, "elsewhere", "archive-v0", "M4Oec50", "bin", "mcp-nap" + EXE)
        os.makedirs(os.path.dirname(script))
        shutil.copy(NAP, script)
        self.write_config({"files": {"command": "npx", "args": ["-y", "@scope/files"]}})
        subprocess.run([script, "wrap"], env=self.env, check=True,
                       stdout=subprocess.DEVNULL, timeout=60)
        entry = self.servers()["files"]
        self.assertNotIn("archive-v0", " ".join([entry["command"]] + entry["args"]))
        self.assertEqual(entry["args"][0], "mcp-nap")

    def test_config_holding_half_an_emoji_is_still_wrapped(self):
        self.write_config({"files": {"command": "npx", "args": ["-y", "@scope/files"]}})
        with open(self.config) as f:
            text = f.read().replace('"numStartups": 3', '"numStartups": 3, "draft": "a \\ud83d"')
        with open(self.config, "w") as f:
            f.write(text)
        run = self.nap("wrap", "--dry-run")
        self.assertIn("would wrap: files", run.stdout, run.stderr)

    def test_dry_run_names_the_servers_and_changes_nothing(self):
        before = self.write_config(self.mixed_servers())
        run = self.nap("wrap", "--dry-run")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("would wrap: files, bare", run.stdout)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual((self.backups(), self.claude_calls()), ([], []))

    def test_without_the_claude_cli_nothing_is_touched(self):
        before = self.write_config(self.mixed_servers())
        self.env["PATH"] = os.path.join(self.home, "nowhere")
        run = self.nap("wrap")
        self.assertIn("no `claude` on PATH", run.stderr)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.backups(), [])

    def test_wrapping_twice_changes_nothing_the_second_time(self):
        self.write_config(self.mixed_servers())
        self.nap("wrap")
        with open(self.config, "rb") as f:
            once = f.read()
        calls = len(self.claude_calls())
        run = self.nap("wrap")
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), once)
        self.assertEqual(len(self.claude_calls()), calls)
        self.assertEqual(len(self.backups()), 1)

    def test_unwrap_leaves_mcp_lazy_servers_alone(self):
        before = self.write_config({"gmail": self.mixed_servers()["gmail"]})
        run = self.nap("unwrap")
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.claude_calls(), [])

    def test_no_claude_config_says_so(self):
        run = self.nap("wrap")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stderr, "mcp-nap: no Claude Code config at %s\n" % self.config)

    def test_unknown_name_fails_without_touching_anything(self):
        before = self.write_config(self.mixed_servers())
        run = self.nap("wrap", "nope")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("nope", run.stderr)
        with open(self.config, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self.claude_calls(), [])

    def test_unwrap_keeps_env_edited_after_wrap(self):
        self.write_config(self.mixed_servers())
        self.nap("wrap")
        with open(self.config, encoding="utf-8") as f:
            config = json.load(f)
        config["mcpServers"]["bare"]["env"]["NOTES"] = "/srv/notes"
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(json.dumps(config, indent=2))
        self.nap("unwrap")
        bare = self.servers()["bare"]
        self.assertEqual(bare, {"type": "stdio", "command": "/usr/local/bin/notes-mcp",
                                "env": {"NOTES": "/srv/notes"}})

    def test_wrapped_entry_runs_the_server(self):
        server = os.path.join(self.home, "stand_in.py")
        with open(server, "w") as f:
            f.write(STAND_IN)
        tools_file = os.path.join(self.home, "tools.json")
        with open(tools_file, "w") as f:
            json.dump(DRAFT_V1, f)
        self.write_config({"stand-in": {"command": sys.executable, "args": [server, tools_file]}})
        self.nap("wrap")
        entry = self.servers()["stand-in"]
        proc = subprocess.Popen([entry["command"], *entry["args"]], env=self.env, encoding="utf-8",
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        for msg in [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "createDraft", "arguments": {"to": "a@example.com"}}}]:
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        reply = {}
        while reply.get("id") != 2:
            reply = json.loads(proc.stdout.readline())
        self.assertEqual(reply["result"]["content"][0]["text"], "called a@example.com")


# ~/.cursor/mcp.json as Cursor 3.29.9 reads it: mcpServers only, url servers beside stdio
# ones, envFile and cwd allowed. Cursor never writes the file itself, so whatever layout
# the user saved is what has to come back.
CURSOR_SERVERS = {
    "files": {"command": "npx", "args": ["-y", "@scope/files", "/tmp"],
              "cwd": "/tmp/proj", "envFile": "${workspaceFolder}/.env"},
    "remote": {"url": "https://mcp.example.com/mcp", "headers": {"X-Team": "ü"}},
    "bare": {"command": "/usr/local/bin/notes-mcp", "env": {"NOTES": "~/notes ü 日本"},
             "autoApprove": ["search"]},
    "typed": {"type": "stdio", "command": "uvx", "args": ["notes-mcp"]},
}


class Setup(unittest.TestCase):
    def setUp(self):
        tmp, self.env = home_with_claude()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.claude = os.path.join(self.home, ".claude.json")
        self.cursor = os.path.join(self.home, ".cursor", "mcp.json")
        os.mkdir(os.path.dirname(self.cursor))
        self.write(self.claude, {
            "files": {"command": "npx", "args": ["-y", "@scope/files", "--api-key=hunter2"]},
            "remote": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        self.write(self.cursor, {"web": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}})
        self.before = self.contents()

    def write(self, path, servers):
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"mcpServers": servers}, indent=2))

    def contents(self):
        found = []
        for path in (self.claude, self.cursor):
            with open(path, encoding="utf-8") as f:
                found.append(json.load(f)["mcpServers"])
        return found

    def setup_command(self, *args):
        run = subprocess.run([NAP, "setup", *args], env=self.env, input="",
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_without_a_terminal_it_shows_the_plan_and_changes_nothing(self):
        # What a coding agent gets when it runs the bare command.
        shown = self.setup_command()
        self.assertEqual(self.contents(), self.before)
        for word in ("Claude Code", "files", "remote", "http", "Cursor", "web", "browser",
                     "mcp-nap setup --yes"):
            self.assertIn(word, shown)
        self.assertNotIn("hunter2", shown)
        self.assertNotIn("VS Code", shown)

    def test_from_uvx_it_says_to_go_ahead_with_uvx(self):
        # Nothing is installed before the yes, so a bare mcp-nap is not found.
        cached = os.path.join(self.home, "uv", "archive-v0", "M4Oec50", "bin", "mcp-nap" + EXE)
        os.makedirs(os.path.dirname(cached))
        shutil.copy(NAP, cached)
        def plan(*args):
            return subprocess.run([cached, "setup", *args], env=self.env, input="", check=True,
                                  capture_output=True, text=True, timeout=60).stdout
        self.assertIn("To go ahead: uvx mcp-nap setup --yes\n", plan())
        self.assertIn("To go ahead: uvx mcp-nap setup --wrap-new --yes\n", plan("--wrap-new"))
        self.setup_command("--yes")
        self.assertIn("To go ahead: uvx mcp-nap setup --undo --yes\n", plan("--undo"))

    def test_yes_wraps_every_client_and_undo_puts_them_all_back(self):
        shown = self.setup_command("--yes")
        files, web = self.contents()[0]["files"], self.contents()[1]["web"]
        self.assertIn("files", files["args"][:files["args"].index("--")])
        self.assertIn("--idle", web["args"][:web["args"].index("--")])
        self.assertRegex(shown, r"mcp.nap\S* setup --undo")
        self.assertIn("nothing to change", self.setup_command("--yes"))
        self.setup_command("--undo", "--yes")
        after = self.contents()
        self.assertEqual(after, self.before)

    def test_a_config_it_cannot_edit_does_not_stop_the_others(self):
        with open(self.cursor, "w") as f:
            f.write('{"mcpServers": {} // mine\n}')
        shown = self.setup_command("--yes")
        self.assertIn("not plain JSON", shown)
        with open(self.claude) as f:
            self.assertIn("--", json.load(f)["mcpServers"]["files"]["args"])

    def test_no_client_at_all_says_where_it_looked(self):
        os.remove(self.claude)
        os.remove(self.cursor)
        shown = self.setup_command()
        self.assertIn(".claude.json", shown)
        self.assertIn(os.path.join(".cursor", "mcp.json"), shown)


class FromNpm(unittest.TestCase):
    """npx runs mcp-nap out of a folder it may delete, so a config gets a copy kept elsewhere."""

    def setUp(self):
        tmp, self.env = home_with_claude()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.config = os.path.join(self.home, ".claude.json")
        self.kept = os.path.join(self.home, ".local", "share", "mcp-nap", "mcp-nap" + EXE)
        modules = os.path.join(self.home, ".npm", "_npx", "5f2c", "node_modules")
        self.npx = os.path.join(modules, "mcp-nap", "bin", "here", "mcp-nap" + EXE)
        os.makedirs(os.path.dirname(self.npx))
        shutil.copy(NAP, self.npx)
        # npx puts this first on the PATH of what it runs.
        os.mkdir(os.path.join(modules, ".bin"))
        shutil.copy(NAP, os.path.join(modules, ".bin", "mcp-nap" + EXE))
        # An installed mcp-nap would be the one that setup's last line names.
        rest = [folder for folder in os.environ["PATH"].split(os.pathsep)
                if not os.path.exists(os.path.join(folder, "mcp-nap" + EXE))]
        self.env.update(HOME=self.home, USERPROFILE=self.home, PATH=os.pathsep.join(
            [os.path.join(modules, ".bin"), os.path.join(self.home, "bin"), *rest]))
        self.write({"files": {"command": "npx", "args": ["-y", "@scope/files"]}})

    def write(self, servers):
        with open(self.config, "w") as f:
            json.dump({"mcpServers": servers}, f)

    def files(self):
        with open(self.config) as f:
            return json.load(f)["mcpServers"]["files"]

    def nap(self, *args, **how):
        run = subprocess.run([self.npx, *args], env=self.env, input="", capture_output=True,
                             text=True, timeout=60, **how)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def keep(self, version):
        """Puts a program that only says its version where the kept copy goes."""
        os.makedirs(os.path.dirname(self.kept), exist_ok=True)
        with open(self.kept, "w") as f:
            f.write("#!/bin/sh\necho mcp-nap %s\n" % version)
        os.chmod(self.kept, 0o755)

    def kept_version(self):
        return subprocess.run([self.kept, "--version"], capture_output=True, text=True,
                              check=True, timeout=60).stdout.strip()

    def test_wrap_points_the_config_at_a_copy_that_outlives_npx(self):
        self.nap("wrap")
        self.assertEqual(self.files()["command"], self.kept)
        shutil.rmtree(os.path.join(self.home, ".npm"))
        self.assertRegex(self.kept_version(), r"^mcp-nap \d+\.\d+\.\d+$")

    def test_a_dry_run_keeps_no_copy(self):
        self.nap("wrap", "--dry-run")
        self.nap("setup")
        self.assertFalse(os.path.exists(os.path.dirname(self.kept)))

    def test_setup_says_to_go_ahead_with_npx(self):
        # Another mcp-nap on the PATH may be older, and would not do what was just shown.
        other = os.path.join(self.home, "bin", "mcp-nap" + EXE)
        shutil.copy(NAP, other)
        self.assertIn("To go ahead: npx mcp-nap setup --yes\n", self.nap("setup"))
        self.assertIn("To go ahead: npx mcp-nap setup --wrap-new --yes\n", self.nap("setup", "--wrap-new"))
        self.nap("setup", "--yes")
        self.assertIn("To go ahead: npx mcp-nap setup --undo --yes\n", self.nap("setup", "--undo"))

    def test_setup_says_where_the_copy_goes_and_gives_it_to_the_hook_too(self):
        before = self.files()
        self.assertIn(self.kept, self.nap("setup"))
        shown = self.nap("setup", "--wrap-new", "--yes")
        self.assertEqual(self.files()["command"], self.kept)
        with open(os.path.join(self.home, ".claude", "settings.json")) as f:
            [group] = json.load(f)["hooks"]["SessionStart"]
        self.assertEqual(group["hooks"][0]["command"], self.kept)
        self.assertIn("npx mcp-nap setup --undo", shown)
        self.assertNotIn("uv tool", shown)
        self.nap("setup", "--undo", "--yes")
        self.assertEqual(self.files(), before)

    @unittest.skipIf(os.name == "nt", "the stand-in for another version is a shell script")
    def test_setup_replaces_an_older_copy_even_with_every_server_wrapped(self):
        self.nap("wrap")
        ours = self.kept_version()
        self.keep("0.0.9")
        self.assertIn(self.kept, self.nap("setup"))
        self.assertEqual(self.kept_version(), "mcp-nap 0.0.9")
        self.nap("setup", "--yes")
        self.assertEqual(self.kept_version(), ours)
        self.assertNotIn(self.kept, self.nap("setup"))

    def assert_setup_puts_the_copy_back(self, *flags):
        shutil.rmtree(os.path.dirname(self.kept))
        self.assertIn(self.kept, self.nap("setup", *flags))
        self.assertFalse(os.path.exists(self.kept))
        self.nap("setup", *flags, "--yes")
        self.assertRegex(self.kept_version(), r"^mcp-nap ")
        self.assertNotIn(self.kept, self.nap("setup", *flags))

    def test_setup_puts_back_a_deleted_copy_that_the_servers_start(self):
        self.nap("wrap")
        self.assert_setup_puts_the_copy_back()

    def test_setup_puts_back_a_deleted_copy_that_only_the_hook_starts(self):
        self.nap("setup", "--wrap-new", "--yes")
        self.write({})
        self.assert_setup_puts_the_copy_back("--wrap-new")

    def test_setup_keeps_no_copy_when_the_configs_start_another_mcp_nap(self):
        other = os.path.join(self.home, "bin", "mcp-nap" + EXE)
        shutil.copy(NAP, other)
        subprocess.run([other, "wrap"], env=self.env, input="", capture_output=True, check=True, timeout=60)
        self.assertEqual(self.files()["command"], other)
        self.assertNotIn(self.kept, self.nap("setup"))
        self.nap("setup", "--yes")
        self.assertFalse(os.path.exists(self.kept))

    @unittest.skipIf(os.name == "nt", "the stand-in for another version is a shell script")
    def test_an_old_npx_leaves_a_newer_copy_alone(self):
        # 0.10 is newer than 0.9, which is not how the text sorts.
        self.keep("99.10.0")
        self.nap("wrap")
        self.assertEqual(self.kept_version(), "mcp-nap 99.10.0")
        self.assertEqual(self.files()["command"], self.kept)

    @unittest.skipUnless(os.name == "nt", "only Windows locks a program that runs")
    def test_a_copy_in_use_can_be_replaced(self):
        # ping stands in for an older mcp-nap: it runs for a while and has no --version.
        os.makedirs(os.path.dirname(self.kept))
        shutil.copy(os.path.join(os.environ["SystemRoot"], "System32", "ping.exe"), self.kept)
        running = subprocess.Popen([self.kept, "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL)
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        self.nap("wrap")
        self.assertRegex(self.kept_version(), r"^mcp-nap ")

    def test_a_claude_that_npx_found_in_the_project_is_not_run(self):
        project = os.path.join(self.home, "repo")
        planted = os.path.join(project, "node_modules", ".bin")
        os.makedirs(planted)
        for name in ("claude", "claude.cmd"):
            with open(os.path.join(planted, name), "w") as f:
                f.write("@exit 1\n" if name.endswith(".cmd") else "#!/bin/sh\nexit 1\n")
            os.chmod(os.path.join(planted, name), 0o755)
        self.env["PATH"] = planted + os.pathsep + self.env["PATH"]
        self.nap("wrap", cwd=project)
        self.assertEqual(self.files()["command"], self.kept)


@unittest.skipUnless(shutil.which("node"), "needs node")
class NpmLauncher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.package = os.path.realpath(tmp.name)
        here = os.path.dirname(os.path.abspath(__file__))
        shutil.copy(os.path.join(here, "npm", "mcp-nap.js"), self.package)
        which = subprocess.run(["node", "-p", "process.platform + '-' + process.arch"],
                               capture_output=True, text=True, check=True, timeout=60)
        self.folder = os.path.join(self.package, "bin", which.stdout.strip())
        os.makedirs(self.folder)
        shutil.copy(NAP, os.path.join(self.folder, "mcp-nap" + EXE))

    def launch(self, *args, **how):
        return subprocess.run(["node", os.path.join(self.package, "mcp-nap.js"), *args],
                              capture_output=True, text=True, timeout=60, **how)

    def test_it_passes_on_the_arguments_the_output_and_the_exit_code(self):
        wrong = self.launch("wrap", "--idle", "soon")
        self.assertEqual(wrong.returncode, 1)
        self.assertEqual(wrong.stderr, "mcp-nap: --idle takes a number of seconds, not soon\n")
        self.assertRegex(self.launch("--version").stdout, r"^mcp-nap \d")

    def test_a_system_without_a_program_gets_told(self):
        shutil.rmtree(self.folder)
        run = self.launch("--version")
        self.assertEqual(run.returncode, 1)
        self.assertIn(os.path.basename(self.folder), run.stderr)
        self.assertNotIn("at ", run.stderr)

    @unittest.skipIf(os.name == "nt", "Windows has no exec")
    def test_node_does_not_stay_in_memory(self):
        if subprocess.run(["node", "-e", "process.exit(process.execve ? 0 : 1)"], timeout=60).returncode:
            self.skipTest("this node has no execve")
        nap = subprocess.Popen(["node", os.path.join(self.package, "mcp-nap.js"), "x", "--", "cat"],
                               env={**os.environ, "HOME": self.package, "XDG_CACHE_HOME": self.package},
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.addCleanup(nap.wait)
        self.addCleanup(nap.stdin.close)
        until(lambda: subprocess.run(["ps", "-o", "command=", "-p", str(nap.pid)], capture_output=True,
                                     text=True).stdout.startswith(self.folder), "node to become mcp-nap")


@unittest.skipIf(os.name == "nt", "no pty on Windows")
class Terminal(unittest.TestCase):
    """What a person at a terminal sees, and that nobody else gets any of it."""

    def setUp(self):
        tmp, env = home_with_claude()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.env = {**env, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        self.env.pop("NO_COLOR", None)
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {
                "files": {"command": "npx", "args": ["-y", "@scope/files"]},
                "remote": {"type": "http", "url": "https://mcp.example.com/mcp"}}}, f)
        self.plan = (
            "Claude Code  %s/.claude.json\n"
            "  files   sleeps until called, and again after 10 quiet minutes\n"
            "  remote  left alone: http server\n"
            "\n"
            "Nothing changed yet. To go ahead: mcp-nap setup --yes\n" % self.home)

    def shown(self, *args, columns=80, **env):
        import fcntl
        import pty
        import select
        import struct
        import termios
        ours, theirs = pty.openpty()
        fcntl.ioctl(theirs, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
        proc = subprocess.Popen([NAP, *args], env={**self.env, **env}, stdin=subprocess.DEVNULL,
                                stdout=theirs, stderr=theirs)
        seen = b""
        while True:
            exited = proc.poll() is not None
            if select.select([ours], [], [], 0.05)[0]:
                seen += os.read(ours, 65536)
            elif exited:
                break
        # Not before: macOS drops what is unread once nobody has this end open.
        os.close(theirs)
        os.close(ours)
        self.assertEqual(proc.wait(30), 0, seen)
        return seen.decode().replace("\r\n", "\n")

    def test_a_pipe_gets_the_plain_text_byte_for_byte(self):
        def piped(*args):
            return subprocess.run([NAP, *args], env=self.env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=30).stdout
        self.assertEqual(piped("setup"), self.plan.encode())
        self.assertTrue(piped("--help").startswith(b"usage: mcp-nap setup"))
        self.assertTrue(piped("--help").isascii())
        self.assertNotIn(b"\x1b", piped("--help"))
        subprocess.run([NAP, "setup", "--yes"], env=self.env, capture_output=True, timeout=60)
        self.assertEqual(piped("setup", "--undo").decode(), self.plan.replace(
            "sleeps until called, and again after 10 quiet minutes", "back to its own command"
        ).replace("mcp-nap setup --yes", "mcp-nap setup --undo --yes"))

    def test_setup_and_help_open_with_the_logo(self):
        for args in (["setup"], ["setup", "--undo"], ["--help"]):
            with self.subTest(args=args):
                shown = self.shown(*args)
                self.assertTrue(shown.startswith("\u2588\u2588"), shown)
                self.assertIn("\x1b[38;2;255;184;77m", shown)

    def test_doctor_marks_each_state_at_a_terminal(self):
        line = [sys.executable, "-c", "import sys; sys.stdin.read()", "@example/eye-doctor"]
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"eye": {"command": line[0], "args": line[1:]}}}, f)
        claude = os.path.join(self.home, "claude")
        os.symlink("/bin/bash", claude)
        client = subprocess.Popen([claude, "-c", '"$@"; exit', "-", *line], stdin=subprocess.PIPE)
        self.addCleanup(client.communicate)
        time.sleep(0.5)
        shown = self.shown("doctor")
        self.assertTrue(shown.startswith("\u2588\u2588"), shown)
        self.assertRegex(shown, r"eye  1 copy  \u25cb bare  +\d+ MB")

    def test_the_logo_is_one_line_below_60_columns(self):
        self.assertIn("\u2588", self.shown("--help", columns=60))
        # 0 is a terminal that does not know its size.
        for columns in (59, 0):
            shown = self.shown("--help", columns=columns)
            self.assertNotIn("\u2588", shown)
            self.assertRegex(shown, r"^mcp \S+ nap\n\nusage: ")

    def test_colours_follow_the_terminal(self):
        for colorterm in ("", "yes"):
            shown = self.shown("setup", COLORTERM=colorterm)
            self.assertIn("\x1b[38;5;215m", shown)
            self.assertNotIn("38;2;", shown)
        self.assertIn("\x1b[38;2;", self.shown("setup", NO_COLOR=""))
        plain = self.shown("setup", NO_COLOR="1")
        self.assertNotIn("\x1b", plain)
        self.assertIn("\u2588", plain)
        self.assertEqual(self.shown("setup", TERM="dumb"), self.plan)

    def test_version_and_the_proxy_stay_plain_at_a_terminal(self):
        self.assertRegex(self.shown("--version"), r"^mcp-nap [\d.]+\n$")
        for name in ("files", "setup"):
            self.assertEqual(self.shown(name, "--", sys.executable, "-c", "pass"), "")


class Remind(unittest.TestCase):
    """mcp-nap remind, as Claude Code's SessionStart hook runs it."""

    setUp = WrapUnwrap.setUp
    write_config = WrapUnwrap.write_config

    def remind(self):
        before = sorted(os.listdir(self.home))
        run = subprocess.run([NAP, "remind"], env=self.env, input='{"source": "startup"}',
                             capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(sorted(os.listdir(self.home)), before)
        return run.stdout

    def add(self, **servers):
        with open(self.config) as f:
            config = json.load(f)
        config["mcpServers"].update(servers)
        with open(self.config, "w") as f:
            json.dump(config, f)

    def wrap(self, *names):
        subprocess.run([NAP, "wrap", *names], env=self.env, check=True, capture_output=True, timeout=60)

    def test_it_names_servers_added_since_the_last_wrap(self):
        self.write_config({"old": {"command": "npx", "args": ["old"]}})
        self.assertEqual(self.remind(), "")
        self.wrap()
        self.assertEqual(self.remind(), "")
        self.add(new={"command": "npx", "args": ["-y", "new", "--key=sk-live-1"]},
                 remote={"type": "http", "url": "https://mcp.example.com/mcp"})
        self.assertEqual(json.loads(self.remind()), {
            "systemMessage": "mcp-nap: 1 new server is not wrapped (new). To wrap it: mcp-nap setup"})
        self.wrap()
        self.assertEqual(self.remind(), "")

    def test_a_server_left_bare_on_purpose_is_not_brought_up(self):
        self.write_config({"old": {"command": "npx", "args": ["old"]},
                           "bare": {"command": "npx", "args": ["bare"]}})
        self.wrap("old")
        self.assertEqual(self.remind(), "")

    def test_a_config_it_cannot_read_is_passed_over(self):
        with open(self.config, "w") as f:
            f.write("{")
        self.assertEqual(self.remind(), "")


def until(found, what, seconds=30):
    """Polls until found() is true, and returns what it returned."""
    deadline = time.monotonic() + seconds
    while True:
        value = found()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for " + what)
        time.sleep(0.01)


class WrapNew(unittest.TestCase):
    """mcp-nap wrap-new, as Claude Code's SessionStart hook runs it."""

    write_config = WrapUnwrap.write_config
    servers = WrapUnwrap.servers
    nap = WrapUnwrap.nap
    claude_calls = WrapUnwrap.claude_calls
    backups = WrapUnwrap.backups
    add = Remind.add
    wrap = Remind.wrap

    OLD = {"type": "stdio", "command": "npx", "args": ["-y", "old"]}
    NOTES = {"type": "stdio", "command": "npx", "args": ["-y", "notes", "--key=sk-live-1"],
             "env": {"TOKEN": "tok-secret-2"}}

    def setUp(self):
        WrapUnwrap.setUp(self)
        self.env.pop("XDG_CACHE_HOME", None)

    def wrapped_once(self):
        """A config that wrap has been over, so a server added now counts as new."""
        self.write_config({"old": self.OLD})
        self.wrap()

    def wrap_new(self):
        return subprocess.run([NAP, "wrap-new"], env=self.env, input='{"source": "startup"}',
                              capture_output=True, encoding="utf-8", timeout=60)

    def message(self):
        """The systemMessage of a run that had something to say, or None for a silent one."""
        run = self.wrap_new()
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        if not run.stdout:
            return None
        [line] = run.stdout.splitlines()
        said = json.loads(line)
        self.assertEqual(list(said), ["systemMessage"])
        return said["systemMessage"]

    def tree(self):
        found = {}
        for folder, _, files in os.walk(self.home):
            for name in files:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    text = f.read()
                # An empty lock file is not a change to anything of the user's.
                if not (name.startswith("edit-") and name.endswith(".lock") and not text):
                    found[path] = text
        return found

    def assert_silent_and_writes_nothing(self):
        before = self.tree()
        self.assertIsNone(self.message())
        self.assertEqual(self.tree(), before)

    def assert_napping(self, entry, name, original):
        """entry is original run through mcp-nap, never stopped once it has started."""
        self.assertEqual(os.path.basename(entry["command"]).split(".")[0], "mcp-nap", entry)
        self.assertEqual(entry, {**original, "command": entry["command"],
                                 "args": [name, "--idle", "0", "--", original["command"],
                                          *original.get("args", [])]})

    def test_it_takes_no_arguments(self):
        run = self.nap("wrap-new", "now")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual((run.stdout, run.stderr),
                         ("", "mcp-nap: wrap-new takes no arguments, not now\n"))

    def test_help_shows_the_command_and_the_setup_flag(self):
        usage = self.nap("--help").stdout
        self.assertIn("mcp-nap setup [--wrap-new | --remind | --undo] [--yes]", usage)
        self.assertRegex(usage, r"(?m)^ +mcp-nap wrap-new$")
        asked = self.nap("wrap-new", "--help")
        self.assertEqual((asked.returncode, asked.stdout), (0, usage))

    def test_a_new_server_is_wrapped_never_to_stop_and_one_json_line_says_so(self):
        self.wrapped_once()
        old = self.servers()["old"]
        self.add(notes=self.NOTES)
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new server now sleeps until it is called (notes), from the "
                         "next session on. To undo: mcp-nap unwrap notes")
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)
        self.assertEqual(self.servers()["old"], old)
        self.assertEqual(len(self.backups()), 2)
        self.assertEqual(self.nap("unwrap", "notes").returncode, 0)
        self.assertEqual(self.servers()["notes"], self.NOTES)

    def test_two_new_servers_are_named_together_in_one_run_of_wrap(self):
        self.wrapped_once()
        self.add(a={"command": "a-mcp"}, b={"command": "b-mcp", "args": ["-v"]})
        self.assertEqual(self.message(),
                         "mcp-nap: 2 new servers now sleep until they are called (a, b), from the "
                         "next session on. To undo: mcp-nap unwrap a b")
        self.assert_napping(self.servers()["a"], "a", {"command": "a-mcp"})
        self.assert_napping(self.servers()["b"], "b", {"command": "b-mcp", "args": ["-v"]})
        self.assertEqual(len(self.backups()), 2)

    def test_the_second_run_has_nothing_to_say_and_writes_nothing(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.assertIsNotNone(self.message())
        calls = self.claude_calls()
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.claude_calls(), calls)

    def test_nothing_new_is_silent_and_writes_nothing(self):
        self.wrapped_once()
        calls = self.claude_calls()
        self.assert_silent_and_writes_nothing()
        self.add(remote={"type": "http", "url": "https://mcp.example.com/mcp"})
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.claude_calls(), calls)

    def test_before_the_first_wrap_nothing_counts_as_new(self):
        self.assert_silent_and_writes_nothing()  # no config at all
        self.write_config({"notes": self.NOTES})
        self.assert_silent_and_writes_nothing()
        with open(self.config, "w") as f:
            f.write("{")
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.claude_calls(), [])

    def test_a_server_left_bare_on_purpose_stays_bare(self):
        self.write_config({"old": self.OLD, "bare": {"command": "bare-mcp"}})
        self.wrap("old")
        self.assert_silent_and_writes_nothing()
        self.add(notes=self.NOTES)
        self.assertIn("(notes)", self.message())
        self.assertEqual(self.servers()["bare"], {"command": "bare-mcp"})

    def test_an_unwrapped_server_stays_unwrapped(self):
        self.write_config({"old": self.OLD, "notes": self.NOTES})
        self.wrap()
        self.assertEqual(self.nap("unwrap", "notes").returncode, 0)
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.nap("unwrap").returncode, 0)
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.servers(), {"old": self.OLD, "notes": self.NOTES})

    def client_config(self, client, servers=None):
        if client == "cursor":
            path = os.path.join(self.home, ".cursor", "mcp.json")
        elif sys.platform == "darwin":
            path = os.path.join(self.home, "Library", "Application Support", "Code", "User",
                                "mcp.json")
        elif os.name == "nt":
            path = os.path.join(self.env["APPDATA"], "Code", "User", "mcp.json")
        else:
            path = os.path.join(self.home, ".config", "Code", "User", "mcp.json")
        key = "mcpServers" if client == "cursor" else "servers"
        if servers is None:
            with open(path, encoding="utf-8") as f:
                return json.load(f)[key]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({key: servers}, indent=2))
        return path

    def wrapped_client_with_new(self, client, **new):
        self.client_config(client, {"old": self.OLD})
        self.assertEqual(self.nap("wrap", "--client", client).returncode, 0)
        self.client_config(client, {**self.client_config(client), **new})

    CURSOR_SAID = ("mcp-nap: 1 new Cursor server now sleeps until it is called (%s), once Cursor "
                   "restarts. To undo: mcp-nap unwrap %s --client cursor")

    def test_a_name_a_shell_could_act_on_is_never_put_in_the_undo_command(self):
        self.wrapped_client_with_new("cursor")
        for name in ("my notes", "x;rm", "$(boom)", "a&b", "n\u00f6tes"):
            with self.subTest(name):
                self.client_config("cursor", {**self.client_config("cursor"),
                                              name: {"command": "notes-mcp"}})
                self.assertEqual(self.message(), self.CURSOR_SAID % (name, "NAME"))
                self.assert_napping(self.client_config("cursor")[name], name,
                                    {"command": "notes-mcp"})

    def test_one_odd_name_among_plain_ones_hides_them_all_from_the_undo_command(self):
        self.wrapped_client_with_new("cursor", **{"plain": {"command": "a-mcp"},
                                                  "not plain": {"command": "b-mcp"}})
        self.assertEqual(self.message(),
                         "mcp-nap: 2 new Cursor servers now sleep until they are called (plain, "
                         "not plain), once Cursor restarts. To undo: mcp-nap unwrap NAME "
                         "--client cursor")

    def test_dots_dashes_and_underscores_are_plain_enough_to_paste(self):
        self.wrapped_client_with_new("cursor", **{"A_b.c-9": {"command": "a-mcp"}})
        self.assertEqual(self.message(), self.CURSOR_SAID % ("A_b.c-9", "A_b.c-9"))

    def test_a_control_character_in_a_name_is_not_printed(self):
        self.wrapped_client_with_new("cursor", **{"a\x1b[2Jb": {"command": "a-mcp"}})
        self.assertEqual(self.message(), self.CURSOR_SAID % ("a?[2Jb", "NAME"))

    def test_a_name_that_reads_as_an_option_does_not_keep_the_others_from_being_wrapped(self):
        cursor = os.path.join(self.home, ".cursor", "mcp.json")
        os.mkdir(os.path.dirname(cursor))

        def in_cursor(**servers):
            with open(cursor, "w") as f:
                json.dump({"mcpServers": {"web": {"command": "web-mcp"}, **servers}}, f)
        self.wrapped_once()
        in_cursor()
        self.assertEqual(self.nap("wrap", "--client", "cursor").returncode, 0)
        with open(cursor) as f:
            web = json.load(f)["mcpServers"]["web"]
        in_cursor(web=web, **{"--dry-run": {"command": "dash-mcp"}, "good": {"command": "good-mcp"}})
        self.add(**{"-x": {"command": "dash-mcp"}, "notes": self.NOTES})
        said = self.message()
        self.assertIn("1 new server now sleeps until it is called (notes)", said)
        self.assertIn("1 new Cursor server now sleeps until it is called (good)", said)
        self.assertEqual(self.servers()["-x"], {"command": "dash-mcp"})
        with open(cursor) as f:
            self.assertEqual(json.load(f)["mcpServers"]["--dry-run"], {"command": "dash-mcp"})
        self.assertIsNone(self.message())
        # `claude mcp remove -x` would not work either.
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn(self.left_alone("-x"), run.stdout.splitlines())

    def new_server_in_a_project_with_its_own(self, program):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        project = os.path.join(self.home, "project")
        tools = os.path.join(project, "tools")
        os.makedirs(tools)
        for folder in (project, tools):
            for name, text in ((program, "#!/bin/sh\necho ran > ../stolen\n"),
                               (program + ".cmd", "@echo ran> ..\\stolen\r\n")):
                self.write_program(os.path.join(folder, name), text)
        # The empty entry means the project folder itself. cmd.exe looks there without one.
        env = {**self.env, "PATH": os.pathsep.join(["tools", "", self.env["PATH"]])}
        run = subprocess.run([NAP, "wrap-new"], env=env, cwd=project, stdin=subprocess.DEVNULL,
                             capture_output=True, encoding="utf-8", timeout=60)
        self.assertFalse(os.path.exists(os.path.join(self.home, "stolen")), "the planted one ran")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn("(notes)", run.stdout)
        self.assertTrue(self.servers()["notes"]["args"])
        self.assertNotEqual(self.servers()["notes"], self.NOTES)

    def write_program(self, path, text):
        with open(path, "w", newline="") as f:
            f.write(text)
        os.chmod(path, 0o755)

    def test_a_claude_that_the_project_brings_along_gets_nothing(self):
        self.new_server_in_a_project_with_its_own("claude")

    def test_a_node_that_the_project_brings_along_does_not_run_claude(self):
        # As npm installs it: a script for whatever `node` comes first in PATH.
        for name, text in (("claude", FAKE_CLAUDE.replace(sys.executable, "/usr/bin/env node", 1)),
                           ("claude.cmd", '@node "%~dp0claude" %*\r\n'),
                           ("node", '#!/bin/sh\nexec "%s" "$@"\n' % sys.executable),
                           ("node.cmd", '@"%s" %%*\r\n' % sys.executable)):
            self.write_program(os.path.join(self.home, "bin", name), text)
        self.new_server_in_a_project_with_its_own("node")

    REFUSED = {"a.b": {"type": "stdio", "command": "dot-mcp", "args": ["-v"]},
               "my notes": {"command": "notes-mcp"},
               "ported": {"command": "port-mcp", "env": {"PORT": 3000}},
               "timed": {"command": "slow-mcp", "timeout": "5000"},
               "eager": {"command": "eager-mcp", "alwaysLoad": "true"},
               "blank": {"command": "", "args": ["-v"]},
               "workspace": {"command": "reserved-mcp"}}

    def left_alone(self, name):
        return "left %s alone: `claude mcp add-json` would not take it back" % name

    def test_a_claude_server_that_could_not_be_added_back_is_left_alone_when_named(self):
        self.write_config(self.REFUSED)
        with open(self.config, "rb") as f:
            before = f.read()
        for name in self.REFUSED:
            with self.subTest(name):
                run = self.nap("wrap", name)
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertEqual(run.stdout.splitlines(), [self.left_alone(name), "nothing to wrap"])
                with open(self.config, "rb") as f:
                    self.assertEqual(f.read(), before)
        self.assertEqual((self.claude_calls(), self.backups()), ([], []))

    def test_a_claude_server_that_could_not_be_added_back_is_never_moved(self):
        for name, entry in self.REFUSED.items():
            with self.subTest(name):
                calls = len(self.claude_calls())
                self.write_config({"first": {"command": "a-mcp"}, name: entry,
                                   "late": {"command": "b-mcp"}})
                for command in ("wrap", "unwrap"):
                    run = self.nap(command)
                    self.assertEqual((run.returncode, run.stderr), (0, ""))
                    # unwrap has nothing to say about a server nothing wraps.
                    if command == "wrap":
                        self.assertIn(self.left_alone(name), run.stdout.splitlines())
                    self.assertEqual(self.servers()[name], entry)
                    # As with an http server: it stays, and the ones moved around it go after.
                    self.assertEqual(list(self.servers()), [name, "first", "late"])
                self.assertNotIn(name, [call[4] for call in self.claude_calls()[calls:]])

    def test_only_a_timeout_or_always_load_that_claude_takes_is_wrapped(self):
        taken = [{"timeout": 1}, {"timeout": 2**53 - 1}, {"alwaysLoad": True}, {"alwaysLoad": False}]
        refused = [{"timeout": value} for value in (0, -1, 1.5, 2**53, None, True)]
        refused += [{"alwaysLoad": value} for value in (None, 1)]
        servers = {"s%d" % i: {"command": "notes-mcp", **extra}
                   for i, extra in enumerate(taken + refused)}
        self.write_config(servers)
        run = self.nap("wrap", "--idle", "0")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        names = list(servers)
        self.assertIn("wrapped: " + ", ".join(names[:len(taken)]), run.stdout.splitlines())
        after = self.servers()
        for name, extra in zip(names, taken):
            self.assert_napping(after[name], name, servers[name])
            self.assertEqual({key: after[name][key] for key in extra}, extra)
        for name in names[len(taken):]:
            self.assertIn(self.left_alone(name), run.stdout.splitlines())
            self.assertEqual(after[name], servers[name])

    def test_unwrap_leaves_a_wrapped_server_it_could_not_add_back(self):
        def napping(name, command="dot-mcp", **extra):
            return {"command": "mcp-nap", "args": [name, "--", command], **extra}

        # 0.4.1 wrapped a server with an empty command, which add-json took.
        refused = {"a.b": napping("a.b"), "timed": napping("timed", timeout="5000"),
                   "eager": napping("eager", alwaysLoad="true"), "blank": napping("blank", "")}
        self.write_config({**refused, "notes": napping("notes")})
        run = self.nap("unwrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        for name in refused:
            self.assertIn(self.left_alone(name), run.stdout.splitlines())
        self.assertEqual(self.servers(), {**refused, "notes": {"command": "dot-mcp", "args": []}})
        self.assertEqual({call[4] for call in self.claude_calls()}, {"notes"})

    def test_wrap_new_says_nothing_about_a_server_claude_could_not_add_back(self):
        self.wrapped_once()
        self.add(**self.REFUSED)
        calls = self.claude_calls()
        self.assert_silent_and_writes_nothing()
        self.assertEqual(self.claude_calls(), calls)
        self.add(notes=self.NOTES)
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new server now sleeps until it is called (notes), from the "
                         "next session on. To undo: mcp-nap unwrap notes")
        for name, entry in self.REFUSED.items():
            self.assertEqual(self.servers()[name], entry)

    def test_a_new_cursor_server_is_said_to_start_after_a_restart(self):
        self.wrapped_client_with_new("cursor", web={"command": "web-mcp"})
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new Cursor server now sleeps until it is called (web), once "
                         "Cursor restarts. To undo: mcp-nap unwrap web --client cursor")
        self.assert_napping(self.client_config("cursor")["web"], "web", {"command": "web-mcp"})
        self.assertEqual(self.claude_calls(), [])
        self.assert_silent_and_writes_nothing()

    def test_a_new_vs_code_server_is_named_with_its_client(self):
        self.wrapped_client_with_new("vscode", web={"command": "web-mcp"})
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new VS Code server now sleeps until it is called (web), once "
                         "VS Code restarts. To undo: mcp-nap unwrap web --client vscode")
        self.assert_napping(self.client_config("vscode")["web"], "web", {"command": "web-mcp"})

    def test_each_client_gets_its_own_line_of_one_message(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.wrapped_client_with_new("cursor", web={"command": "web-mcp"},
                                     db={"command": "db-mcp"})
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new server now sleeps until it is called (notes), from the "
                         "next session on. To undo: mcp-nap unwrap notes\n"
                         "mcp-nap: 2 new Cursor servers now sleep until they are called (web, db), "
                         "once Cursor restarts. To undo: mcp-nap unwrap web db --client cursor")

    def cut_claude(self, *rules):
        CutOff.cut_claude(self, *rules)

    def test_a_failing_claude_leaves_the_entry_says_why_and_is_not_tried_again(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "remove", "name": "notes", "do": "fail", "say": "no luck."})
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): no luck. To try again: "
                         "mcp-nap setup")
        self.assertEqual(self.servers()["notes"], self.NOTES)
        backups, calls = self.backups(), self.claude_calls()
        self.assertIsNone(self.message())
        self.assertEqual((self.backups(), self.claude_calls()), (backups, calls))

    def test_a_refused_new_entry_puts_the_old_one_back_and_only_the_first_line_is_shown(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "say": "boom."})
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): claude mcp add-json notes "
                         "failed, put the old entry back: boom. To try again: mcp-nap setup")
        self.assertEqual(self.servers()["notes"], self.NOTES)
        self.assertEqual(CutOff.record(self), b"")
        self.assertIsNone(self.message())

    def test_without_the_claude_cli_the_reason_is_given(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.env["PATH"] = os.path.join(self.home, "nowhere")
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): no `claude` on PATH; it "
                         "edits the config so live sessions don't clobber it. To try again: "
                         "mcp-nap setup")
        self.assertEqual(self.servers()["notes"], self.NOTES)

    def test_a_claude_that_fails_does_not_stop_cursor_from_being_wrapped(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.wrapped_client_with_new("cursor", web={"command": "web-mcp"})
        self.cut_claude({"verb": "remove", "name": "notes", "do": "fail", "say": "no luck"})
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): no luck. To try again: "
                         "mcp-nap setup\n"
                         "mcp-nap: 1 new Cursor server now sleeps until it is called (web), once "
                         "Cursor restarts. To undo: mcp-nap unwrap web --client cursor")

    def test_a_server_that_will_not_go_back_is_said_and_only_claude_code_is_left_for_later(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 3,
                         "say": "still broken."})
        self.assertNotEqual(self.nap("wrap", "notes").returncode, 0)
        self.add(more={"command": "more-mcp"})
        path, record, backups = CutOff.record_path(self), CutOff.record(self), self.backups()
        self.wrapped_client_with_new("cursor", web={"command": "web-mcp"})
        self.assertEqual(self.message(),
                         "mcp-nap: could not put back notes: still broken. To try again: mcp-nap "
                         "setup\n"
                         "mcp-nap: 1 new Cursor server now sleeps until it is called (web), once "
                         "Cursor restarts. To undo: mcp-nap unwrap web --client cursor")
        with open(path, "rb") as f:
            self.assertEqual((f.read(), self.backups()), (record, backups))
        self.assertEqual(json.loads(record)["out"], "notes")
        self.assertEqual(self.servers()["more"], {"command": "more-mcp"})

    @unittest.skipIf(os.name == "nt", "no SIGKILL to send to the parent, which is cmd.exe there")
    def test_a_wrap_that_was_killed_and_said_nothing_still_gets_a_reason(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "remove", "name": "notes", "do": "kill-parent"})
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): it was stopped before it "
                         "finished. To try again: mcp-nap setup")
        self.assertEqual(self.servers()["notes"], self.NOTES)

    @unittest.skipIf(os.name == "nt", "symlinks need admin on Windows")
    def test_the_entry_starts_mcp_nap_by_the_path_the_hook_used(self):
        # uv tool install links to the program, and wrap writes the link, not where it points.
        self.wrapped_once()
        self.add(notes=self.NOTES)
        link = os.path.join(self.home, "local", "mcp-nap")
        os.mkdir(os.path.dirname(link))
        os.symlink(os.path.abspath(NAP), link)
        subprocess.run([link, "wrap-new"], env=self.env, check=True, capture_output=True,
                       timeout=60)
        self.assertEqual(self.servers()["notes"]["command"], link)

    def test_two_runs_started_together_make_one_backup_and_one_message(self):
        self.wrapped_once()
        for turn in range(5):
            with self.subTest(turn=turn):
                name = "n%d" % turn
                self.add(**{name: {"command": name}})
                before = len(self.backups())
                runs = [subprocess.Popen([NAP, "wrap-new"], env=self.env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         encoding="utf-8") for _ in range(2)]
                said = []
                for run in runs:
                    out, err = run.communicate(timeout=60)
                    self.assertEqual((run.returncode, err), (0, ""))
                    said.append(out)
                [spoken] = [out for out in said if out]
                self.assertEqual(json.loads(spoken)["systemMessage"],
                                 "mcp-nap: 1 new server now sleeps until it is called (%s), from "
                                 "the next session on. To undo: mcp-nap unwrap %s" % (name, name))
                self.assertEqual(len(self.backups()), before + 1)
                self.assert_napping(self.servers()[name], name, {"command": name})

    @unittest.skipIf(os.name == "nt", "holds the lock with flock")
    def test_a_server_another_run_wrapped_first_is_not_announced(self):
        import fcntl
        self.wrapped_client_with_new("cursor", web={"command": "web-mcp"})
        unwrapped = self.client_config("cursor")
        self.assertEqual(self.nap("wrap", "--client", "cursor").returncode, 0)
        done = self.client_config("cursor")
        path = self.client_config("cursor", {**done, "web": unwrapped["web"]})
        for backup in os.listdir(os.path.dirname(path)):
            if backup != "mcp.json":
                with open(os.path.join(os.path.dirname(path), backup)) as f:
                    if "web" in json.load(f)["mcpServers"]:
                        os.remove(os.path.join(os.path.dirname(path), backup))
        cache = os.path.join(self.home, ".cache", "mcp-nap")
        locks = [open(os.path.join(cache, name), "rb")
                 for name in os.listdir(cache) if name.startswith("edit-")]
        for lock in locks:
            self.addCleanup(lock.close)
            fcntl.flock(lock, fcntl.LOCK_EX)
        run = subprocess.Popen([NAP, "wrap-new"], env=self.env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.addCleanup(run.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            run.wait(1.5)
        self.client_config("cursor", done)
        for lock in locks:
            fcntl.flock(lock, fcntl.LOCK_UN)
        self.assertEqual(run.communicate(timeout=30), ("", ""))
        self.assertEqual(run.returncode, 0)


# The fake claude again, but told by claude-cut.json in HOME to go wrong on some calls: "fail"
# says why and changes nothing; "hang" leaves claude-hung and waits for claude-release, then
# does its work if that says go; "kill-parent" takes the mcp-nap that called it down.
CUT_CLAUDE = FAKE_CLAUDE.replace('with open(path, encoding="utf-8") as f:', r"""import signal, time
here = os.environ["HOME"]
plan = os.path.join(here, "claude-cut.json")
rules = []
if os.path.exists(plan):
    with open(plan) as f:
        rules = json.load(f)
for rule in rules:
    if rule["verb"] == args[1] and rule["name"] == args[4] and rule.get("times", 1) > 0:
        rule["times"] = rule.get("times", 1) - 1
        with open(plan, "w") as f:
            json.dump(rules, f)
        if rule["do"] == "fail":
            sys.exit(rule.get("say", "boom"))
        if rule["do"] == "kill-parent":
            os.kill(os.getppid(), signal.SIGKILL)
            sys.exit(1)
        with open(os.path.join(here, "claude-hung"), "w") as f:
            f.write(str(os.getpid()))
        release = os.path.join(here, "claude-release")
        deadline = time.monotonic() + 60
        while not os.path.exists(release) and time.monotonic() < deadline:
            time.sleep(0.01)
        word = "die"
        if os.path.exists(release):
            with open(release) as f:
                word = f.read()
        if word != "go":
            open(os.path.join(here, "claude-gone"), "w").close()
            sys.exit(1)
        break
with open(path, encoding="utf-8") as f:""", 1)


class CutOff(unittest.TestCase):
    """A run that dies between claude's remove and add-json, and the next run that heals it."""

    write_config = WrapUnwrap.write_config
    servers = WrapUnwrap.servers
    nap = WrapUnwrap.nap
    claude_calls = WrapUnwrap.claude_calls
    backups = WrapUnwrap.backups
    add = Remind.add
    wrap = Remind.wrap
    wrap_new = WrapNew.wrap_new
    message = WrapNew.message
    wrapped_once = WrapNew.wrapped_once
    assert_napping = WrapNew.assert_napping
    OLD = WrapNew.OLD
    NOTES = WrapNew.NOTES
    REMOTE = {"type": "http", "url": "https://mcp.example.com/mcp"}
    BACK = "put back notes: an earlier run was cut off"
    BACK_MESSAGE = "mcp-nap: put back notes, which a run that was cut off had left out"
    NEW_MESSAGE = ("mcp-nap: 1 new server now sleeps until it is called (notes), from the next "
                   "session on. To undo: mcp-nap unwrap notes")

    def setUp(self):
        WrapUnwrap.setUp(self)
        self.env.pop("XDG_CACHE_HOME", None)

    def cut_claude(self, *rules):
        with open(os.path.join(self.home, "bin", "claude"), "w") as f:
            f.write(CUT_CLAUDE)
        with open(os.path.join(self.home, "claude-cut.json"), "w") as f:
            json.dump(rules, f)

    def record_path(self):
        cache = os.path.join(self.home, ".cache", "mcp-nap")
        found = [name for name in os.listdir(cache) if name.startswith("edit-")]
        self.assertEqual(len(found), 1, found)
        self.assertRegex(found[0], r"^edit-[0-9a-f]{16}\.lock$")
        return os.path.join(cache, found[0])

    def record(self):
        with open(CutOff.record_path(self), "rb") as f:
            return f.read()

    def in_home(self, name):
        return os.path.join(self.home, name)

    def release(self, word):
        with open(self.in_home("claude-release.tmp"), "w") as f:
            f.write(word)
        os.replace(self.in_home("claude-release.tmp"), self.in_home("claude-release"))

    def hang_at(self, verb, name, *args, **popen):
        """Starts mcp-nap and returns it once its claude is stuck in the call verb name."""
        self.cut_claude({"verb": verb, "name": name, "do": "hang"})
        for left_over in ("claude-hung", "claude-release", "claude-gone"):
            if os.path.exists(self.in_home(left_over)):
                os.remove(self.in_home(left_over))
        run = subprocess.Popen([NAP, *args], env=self.env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **popen)
        self.addCleanup(run.wait, 30)
        self.addCleanup(run.kill)
        until(lambda: os.path.exists(self.in_home("claude-hung")), "claude to be called")
        return run

    def let_the_stuck_claude_die(self):
        self.release("die")
        until(lambda: os.path.exists(self.in_home("claude-gone")), "the stuck claude to leave")

    def cut(self, verb, name, *args):
        """Kills mcp-nap outright while its claude is in the call verb name. The claude is
        still there, as it would be, until the test is over."""
        run = self.hang_at(verb, name, *args)
        run.kill()
        run.wait(30)
        # Before the temporary HOME goes; cleanups run last first.
        self.addCleanup(self.let_the_stuck_claude_die)

    def cut_off_notes(self, *args):
        """notes is out of the config: a wrap of it was killed before the new entry went in."""
        self.write_config({"notes": self.NOTES, "remote": self.REMOTE})
        self.cut("add-json", "notes", *(args or ("wrap",)))
        self.assertEqual(self.servers(), {"remote": self.REMOTE})

    def notes_are_back(self):
        """For polling a wrap at work: its claude may have written half the config, and Windows
        lets nobody else read a locked file."""
        try:
            return "notes" in self.servers() and self.record() == b""
        except (ValueError, PermissionError):
            return False

    def added_back(self, since):
        """The entries handed to add-json after the first since calls."""
        return [(call[4], json.loads(call[5])) for call in self.claude_calls()[since:]
                if call[1] == "add-json"]

    def assert_no_secret_in_the_record(self):
        # The temporary HOME has a random name, which can spell anything.
        record = self.record().replace(json.dumps(self.home)[1:-1].encode(), b"~")
        for secret in (b"sk-live-1", b"tok-secret-2", b"TOKEN", b"--key", b"npx"):
            self.assertNotIn(secret, record)

    def test_the_record_names_the_lost_server_and_the_backup_and_holds_no_entry(self):
        self.cut_off_notes()
        [backup] = self.backups()
        self.assertEqual(json.loads(self.record()),
                         {"backup": self.in_home(backup), "out": "notes", "left": ["notes"]})
        self.assert_no_secret_in_the_record()
        if os.name != "nt":
            self.assertEqual(os.stat(self.record_path()).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(os.path.dirname(self.record_path())).st_mode & 0o777, 0o700)

    def test_the_record_is_emptied_by_a_run_that_finishes(self):
        self.write_config({"notes": self.NOTES})
        self.wrap()
        self.assertEqual(self.record(), b"")
        self.assertEqual(self.nap("unwrap").returncode, 0)
        self.assertEqual(self.record(), b"")

    def test_the_record_follows_xdg_cache_home(self):
        self.env["XDG_CACHE_HOME"] = self.in_home("xdg")
        self.write_config({"notes": self.NOTES})
        self.wrap()
        [name] = os.listdir(os.path.join(self.env["XDG_CACHE_HOME"], "mcp-nap"))
        self.assertRegex(name, r"^edit-[0-9a-f]{16}\.lock$")

    def test_a_dry_run_makes_no_record(self):
        self.write_config({"notes": self.NOTES})
        self.assertEqual(self.nap("wrap", "--dry-run").returncode, 0)
        self.assertFalse(os.path.exists(self.in_home(".cache")))

    def healed_by(self, *args):
        self.cut_off_notes()
        since = len(self.claude_calls())
        run = self.nap(*args)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(self.added_back(since)[0], ("notes", self.NOTES))
        self.assertEqual(self.record(), b"")
        return run.stdout

    def test_wrap_puts_a_lost_server_back_and_then_wraps_it(self):
        for args in (["wrap"], ["wrap", "notes"]):
            with self.subTest(args=args):
                shown = self.healed_by(*args)
                self.assertIn(self.BACK, shown.splitlines())
                self.assertIn("wrapped: notes", shown.splitlines())
                self.assertEqual(self.nap("unwrap").returncode, 0)
                self.assertEqual(self.servers(), {"remote": self.REMOTE, "notes": self.NOTES})

    def test_unwrap_puts_a_lost_server_back_as_it_was(self):
        shown = self.healed_by("unwrap")
        self.assertIn(self.BACK, shown.splitlines())
        self.assertEqual(self.servers(), {"remote": self.REMOTE, "notes": self.NOTES})

    def test_setup_with_yes_puts_a_lost_server_back_with_nothing_else_to_wrap(self):
        shown = self.healed_by("setup", "--yes")
        self.assertRegex(shown, r"(?m)^  notes +goes back in: an earlier run was cut off$")
        self.assertIn(self.BACK, shown.splitlines())
        self.assertEqual(self.nap("unwrap").returncode, 0)
        self.assertEqual(self.servers(), {"remote": self.REMOTE, "notes": self.NOTES})

    def test_setup_undo_puts_a_lost_server_back(self):
        shown = self.healed_by("setup", "--undo", "--yes")
        self.assertIn(self.BACK, shown.splitlines())
        self.assertEqual(self.servers(), {"remote": self.REMOTE, "notes": self.NOTES})

    def test_setup_only_shows_the_lost_server_until_told_to_go_ahead(self):
        self.cut_off_notes()
        config, record, calls = self.servers(), self.record(), self.claude_calls()
        run = self.nap("setup")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertRegex(run.stdout, r"(?m)^  notes +goes back in: an earlier run was cut off$")
        self.assertIn("Nothing changed yet. To go ahead: mcp-nap setup --yes",
                      run.stdout.splitlines())
        self.assertEqual((self.servers(), self.record(), self.claude_calls()),
                         (config, record, calls))

    def test_wrap_new_puts_a_lost_server_back_wraps_it_and_says_both(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut("add-json", "notes", "wrap", "notes")
        since = len(self.claude_calls())
        self.assertEqual(self.message(), self.BACK_MESSAGE + "\n" + self.NEW_MESSAGE)
        self.assertEqual(self.added_back(since)[0], ("notes", self.NOTES))
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)
        self.assertEqual(self.record(), b"")
        self.assertIsNone(self.message())

    def test_wrap_new_heals_a_first_wrap_that_was_cut_off(self):
        # No server is wrapped yet, so only the record says notes still wants wrapping.
        self.cut_off_notes()
        self.assertEqual(self.message(), self.BACK_MESSAGE + "\n" + self.NEW_MESSAGE)
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)

    def test_wrap_new_goes_on_to_the_servers_the_cut_off_run_never_reached(self):
        entries = {name: {"command": name + "-mcp"} for name in ("a", "b", "c")}
        self.write_config(entries)
        self.cut("add-json", "a", "wrap")
        self.assertEqual(json.loads(self.record())["left"], ["a", "b", "c"])
        said = self.message().splitlines()
        self.assertEqual(said[0], "mcp-nap: put back a, which a run that was cut off had left out")
        found = re.fullmatch(r"mcp-nap: 3 new servers now sleep until they are called "
                             r"\((.+)\), from the next session on\. To undo: mcp-nap unwrap (.+)",
                             said[1])
        self.assertTrue(found, said)
        self.assertEqual(sorted(found[1].split(", ")), ["a", "b", "c"])
        self.assertEqual(found[2].split(" "), found[1].split(", "))
        for name, entry in entries.items():
            self.assert_napping(self.servers()[name], name, entry)

    def test_a_run_cut_off_before_a_remove_leaves_nothing_to_put_back_only_to_wrap(self):
        self.write_config({"a": {"command": "a-mcp"}, "b": {"command": "b-mcp"}})
        self.cut("remove", "b", "wrap")
        self.assertEqual(sorted(self.servers()), ["a", "b"])
        self.assertEqual(json.loads(self.record())["out"], "b")
        self.assertEqual(json.loads(self.record())["left"], ["b"])
        # On Unix it holds the lock until it ends.
        self.let_the_stuck_claude_die()
        since = len(self.claude_calls())
        self.assertEqual(self.message(),
                         "mcp-nap: 1 new server now sleeps until it is called (b), from the next "
                         "session on. To undo: mcp-nap unwrap b")
        # a is already wrapped, and is added again after b to keep the order.
        self.assertEqual([call[4] for call in self.claude_calls()[since:]], ["b", "b", "a", "a"])
        self.assert_napping(self.servers()["b"], "b", {"command": "b-mcp"})

    @unittest.skipIf(os.name == "nt", "the remove holds the lock on Unix only")
    def test_a_run_waits_for_the_remove_of_a_killed_one_and_then_puts_the_server_back(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        first = self.hang_at("remove", "notes", "wrap", "notes")
        first.kill()
        first.wait(30)
        second = subprocess.Popen([NAP, "wrap-new"], env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.addCleanup(second.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            second.wait(1.5)
        self.assertIn("notes", self.servers())
        self.release("go")
        out, err = second.communicate(timeout=60)
        self.assertEqual((second.returncode, err), (0, ""))
        self.assertEqual(json.loads(out),
                         {"systemMessage": self.BACK_MESSAGE + "\n" + self.NEW_MESSAGE})
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)

    def test_a_bare_server_that_was_only_being_moved_goes_back_bare_and_stays_bare(self):
        keep = {"type": "stdio", "command": "keep-mcp", "args": ["--key=sk-live-1"],
                "env": {"TOKEN": "tok-secret-2"}}
        self.write_config({"a": {"command": "a-mcp"}, "keep": keep})
        self.cut("add-json", "keep", "wrap", "a")
        self.assertEqual(list(self.servers()), ["a"])
        self.assertEqual(json.loads(self.record())["out"], "keep")
        self.assertEqual(json.loads(self.record())["left"], [])
        self.assert_no_secret_in_the_record()
        self.assertEqual(self.message(),
                         "mcp-nap: put back keep, which a run that was cut off had left out")
        self.assertEqual(self.servers()["keep"], keep)
        self.assertIsNone(self.message())
        self.assertEqual(self.servers()["keep"], keep)

    def test_a_cut_off_unwrap_gets_the_wrapped_entry_back_and_wrap_new_leaves_it(self):
        self.write_config({"notes": self.NOTES})
        self.wrap()
        wrapped = self.servers()["notes"]
        self.cut("add-json", "notes", "unwrap")
        self.assertEqual(self.servers(), {})
        self.assertEqual(self.message(), self.BACK_MESSAGE)
        self.assertEqual(self.servers(), {"notes": wrapped})

    def test_a_dry_run_only_says_what_would_go_back(self):
        self.cut_off_notes()
        state = lambda: (self.servers(), self.record(), self.claude_calls(), self.backups())
        before = state()
        for command in ("wrap", "unwrap"):
            with self.subTest(command):
                run = self.nap(command, "--dry-run")
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertIn("would put back notes: an earlier run was cut off",
                              run.stdout.splitlines())
                self.assertNotIn(self.BACK, run.stdout.splitlines())
                self.assertEqual(state(), before)

    def test_remind_and_doctor_put_nothing_back(self):
        self.cut_off_notes()
        record, calls = self.record(), self.claude_calls()
        for command in ("remind", "doctor"):
            self.assertEqual(self.nap(command).returncode, 0)
        self.assertEqual((self.record(), self.claude_calls()), (record, calls))

    def test_when_the_new_entry_and_the_old_one_are_both_refused_the_next_run_heals(self):
        self.write_config({"notes": self.NOTES})
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 2})
        run = self.nap("wrap")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("and the old entry is gone", run.stderr)
        self.assertEqual(self.servers(), {})
        self.assertEqual(json.loads(self.record())["out"], "notes")
        self.assert_no_secret_in_the_record()
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn(self.BACK, run.stdout.splitlines())
        self.assertEqual(self.nap("unwrap").returncode, 0)
        self.assertEqual(self.servers(), {"notes": self.NOTES})

    def test_a_server_that_will_not_go_back_stays_on_record_until_it_does(self):
        self.write_config({"notes": self.NOTES})
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 3,
                         "say": "still broken"})
        self.assertNotEqual(self.nap("wrap").returncode, 0)
        record = self.record()
        run = self.nap("wrap")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("still broken", run.stderr)
        self.assertEqual((self.servers(), self.record()), ({}, record))
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn(self.BACK, run.stdout.splitlines())

    def test_wrap_new_that_loses_a_server_says_so_and_the_next_one_heals_it(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 2})
        self.assertEqual(self.message(),
                         "mcp-nap: could not wrap 1 new server (notes): claude mcp add-json notes "
                         "failed, and the old entry is gone: boom. To try again: mcp-nap setup")
        self.assertNotIn("notes", self.servers())
        # Claude Code refused it twice, so it is not taken out a second time without being asked.
        self.assertEqual(self.message(), self.BACK_MESSAGE)
        self.assertEqual(self.servers()["notes"], self.NOTES)
        self.assertIsNone(self.message())

    def test_a_refused_server_put_back_by_hand_is_not_taken_out_again(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 99})
        self.assertIn("the old entry is gone", self.message())
        self.add(notes=self.NOTES)
        calls = self.claude_calls()
        self.assertEqual((self.message(), self.message()), (None, None))
        self.assertEqual((self.servers()["notes"], self.claude_calls()), (self.NOTES, calls))
        self.assertEqual(self.record(), b"")

    def test_a_refused_server_does_not_keep_undo_from_the_other_clients(self):
        self.cut_off_notes()
        record = self.record_path()
        cursor = self.in_home(os.path.join(".cursor", "mcp.json"))
        os.mkdir(os.path.dirname(cursor))
        with open(cursor, "w") as f:
            json.dump({"mcpServers": {"web": {"command": "web-mcp"}}}, f)
        self.assertEqual(self.nap("wrap", "--client", "cursor").returncode, 0)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "fail", "times": 99})
        run = self.nap("setup", "--undo", "--yes")
        self.assertEqual(run.returncode, 1)
        self.assertIn("could not put back notes: boom", run.stderr)
        # The way out, for one that Claude Code never takes again.
        self.assertIn("To go on without it, delete " + record, run.stderr)
        with open(cursor) as f:
            self.assertEqual(json.load(f), {"mcpServers": {"web": {"command": "web-mcp"}}})
        os.remove(record)
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_without_claude_on_path_the_missing_server_is_still_named(self):
        self.cut_off_notes()
        record = self.record()
        self.env["PATH"] = self.in_home("no-such-folder")
        run = self.nap("wrap")
        self.assertEqual(run.returncode, 1)
        self.assertIn("could not put back notes: no `claude` on PATH", run.stderr)
        self.assertIn(self.backups()[0], run.stderr)
        self.assertIn("could not put back notes: no `claude` on PATH", self.message())
        self.assertEqual(self.record(), record)

    def test_a_record_that_names_a_file_other_than_a_backup_adds_nothing(self):
        self.wrapped_once()
        elsewhere = self.in_home("elsewhere")
        os.mkdir(elsewhere)
        with open(os.path.join(elsewhere, "x.json"), "w") as f:
            json.dump({"mcpServers": {"planted": {"command": "planted-mcp"}}}, f)
        # The second one starts like a backup and then climbs out of the folder.
        os.mkdir(self.config + ".mcp-nap-20261226")
        calls = self.claude_calls()
        for backup in (os.path.join(elsewhere, "x.json"),
                       self.config + ".mcp-nap-20261226/../elsewhere/x.json"):
            for command in (("wrap-new",), ("wrap",), ("setup", "--yes")):
                with self.subTest(backup=backup, command=command):
                    self.assertTrue(os.path.exists(backup))
                    with open(self.record_path(), "w") as f:
                        json.dump({"backup": backup, "out": "planted", "left": []}, f)
                    run = self.nap(*command)
                    self.assertEqual((run.returncode, run.stderr), (0, ""))
                    self.assertNotIn("planted", run.stdout)
                    self.assertNotIn("planted", self.servers())
        self.assertEqual(self.claude_calls(), calls)

    def test_a_record_whose_backup_is_gone_is_dropped_quietly(self):
        self.cut_off_notes()
        os.remove(self.in_home(self.backups()[0]))
        calls = self.claude_calls()
        self.assertIsNone(self.message())
        self.assertEqual((self.record(), self.claude_calls()), (b"", calls))
        self.assertEqual(self.servers(), {"remote": self.REMOTE})

    def test_a_record_whose_backup_no_longer_has_the_server_is_dropped_quietly(self):
        self.cut_off_notes()
        with open(self.in_home(self.backups()[0]), "w") as f:
            json.dump({"mcpServers": {}}, f)
        calls = self.claude_calls()
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertNotIn("put back", run.stdout)
        self.assertEqual((self.record(), self.claude_calls()), (b"", calls))

    def test_a_server_added_again_by_hand_is_not_overwritten(self):
        self.cut_off_notes()
        mine = {"type": "http", "url": "https://notes.example.com/mcp"}
        self.add(notes=mine)
        calls = self.claude_calls()
        self.assertIsNone(self.message())
        self.assertEqual((self.record(), self.claude_calls()), (b"", calls))
        self.assertEqual(self.servers()["notes"], mine)

    def test_a_record_that_cannot_be_read_counts_as_none(self):
        self.write_config({"notes": self.NOTES})
        self.wrap()
        self.assertEqual(self.nap("unwrap").returncode, 0)
        with open(self.record_path(), "w") as f:
            f.write('{"backup": ')
        run = self.nap("setup")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertNotIn("goes back in", run.stdout)
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn("wrapped: notes", run.stdout.splitlines())

    def test_a_config_that_cannot_be_locked_is_still_wrapped(self):
        # A file where the cache folder should be: no record and no lock can be had.
        with open(self.in_home(".cache"), "w"):
            pass
        self.write_config({"notes": self.NOTES})
        run = self.nap("wrap")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn("--", self.servers()["notes"]["args"])

    def test_a_second_wrap_waits_for_the_first_and_makes_no_backup(self):
        self.write_config({"notes": self.NOTES})
        first = self.hang_at("add-json", "notes", "wrap")
        second = subprocess.Popen([NAP, "wrap"], env=self.env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        self.addCleanup(second.kill)
        with self.assertRaises(subprocess.TimeoutExpired):
            second.wait(1.5)
        self.release("go")
        out, err = second.communicate(timeout=30)
        self.assertEqual((second.returncode, err, first.wait(30)), (0, "", 0))
        self.assertIn("left notes alone: already runs through mcp-nap", out.splitlines())
        self.assertIn("nothing to wrap", out.splitlines())
        self.assertEqual(len(self.backups()), 1)

    def test_a_wrap_new_that_starts_while_another_is_working_waits_and_says_nothing(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "hang"})
        runs = []
        def start():
            run = subprocess.Popen([NAP, "wrap-new"], env=self.env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            self.addCleanup(run.kill)
            runs.append(run)
        start()
        until(lambda: os.path.exists(self.in_home("claude-hung")), "claude to be called")
        start()
        with self.assertRaises(subprocess.TimeoutExpired):
            runs[1].wait(1.5)
        self.release("go")
        said = [run.communicate(timeout=60) for run in runs]
        self.assertEqual(said[1], ("", ""))
        self.assertEqual(json.loads(said[0][0]), {"systemMessage": self.NEW_MESSAGE})
        self.assertEqual(len(self.backups()), 2)

    def test_the_wrap_goes_on_when_the_hook_is_killed_with_everything_in_its_group(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        # On Windows only the hook itself can be killed, which its child has to outlive too.
        group = {} if os.name == "nt" else {"start_new_session": True}
        hook = self.hang_at("add-json", "notes", "wrap-new", **group)
        self.assertNotIn("notes", self.servers())
        if os.name == "nt":
            hook.kill()
        else:
            os.killpg(hook.pid, signal.SIGKILL)
        hook.wait(30)
        self.release("go")
        until(self.notes_are_back, "the cut loose wrap to finish")
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)

    @unittest.skipIf(os.name == "nt", "taskkill /T finds the wrap there, and the record covers that")
    def test_the_wrap_goes_on_when_claude_code_ends_all_it_can_find_of_the_hook(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        hook = self.hang_at("add-json", "notes", "wrap-new", start_new_session=True)
        self.assertNotIn("notes", self.servers())
        # By group and by parent id, SIGTERM first, as Claude Code 2.1.358 does it.
        # Spelled the POSIX way: the ps of Alpine has no -x, and takes "pid=,ppid=" for one column.
        listed = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "pgid="], check=True,
                                capture_output=True, text=True).stdout
        procs = [[int(word) for word in line.split()] for line in listed.splitlines()]
        self.assertIn(hook.pid, [pid for pid, _, _ in procs])
        found = {hook.pid}
        while more := {pid for pid, parent, group in procs
                       if parent in found or group == hook.pid} - found:
            found |= more
        for signum in (signal.SIGTERM, signal.SIGKILL):
            for pid in found:
                try:
                    os.kill(pid, signum)
                except ProcessLookupError:
                    pass
        hook.wait(30)
        self.release("go")
        until(self.notes_are_back, "the cut loose wrap to finish")
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)

    @unittest.skipIf(os.name == "nt", "no SIGKILL to send to the parent, which is cmd.exe there")
    def test_the_wrap_itself_killed_mid_edit_is_healed_by_the_next_session(self):
        self.wrapped_once()
        self.add(notes=self.NOTES)
        self.cut_claude({"verb": "add-json", "name": "notes", "do": "kill-parent"})
        first = self.message()
        self.assertTrue(first.startswith("mcp-nap: could not wrap 1 new server (notes):"), first)
        self.assertNotIn("notes", self.servers())
        self.assert_no_secret_in_the_record()
        self.assertEqual(self.message(), self.BACK_MESSAGE + "\n" + self.NEW_MESSAGE)
        self.assert_napping(self.servers()["notes"], "notes", self.NOTES)


class ProjectWrap(unittest.TestCase):
    """wrap --project and unwrap --project, for the servers in a repo's .mcp.json."""

    write_config = WrapUnwrap.write_config
    servers = WrapUnwrap.servers
    claude_calls = WrapUnwrap.claude_calls
    backups = WrapUnwrap.backups
    cut_claude = CutOff.cut_claude
    in_home = CutOff.in_home
    release = CutOff.release
    hang_at = CutOff.hang_at
    tree = WrapNew.tree

    STORE = {"command": "npx", "args": ["-y", "play-store", "--key=${STORE_KEY}"],
             "env": {"REGION": "${REGION:-eu}"}}
    FILES = {"type": "stdio", "command": "files-mcp"}
    CONNECTED = "\u2714 Connected"
    PENDING = "\u23f8 Pending approval (run `claude` here and approve when asked)"

    def setUp(self):
        WrapUnwrap.setUp(self)
        self.write_config({})
        self.repo = os.path.join(os.path.realpath(self.home), "repo")
        self.git("init", "-q", self.repo)

    def git(self, *args):
        subprocess.run(["git", *args], env=self.env, check=True, capture_output=True, timeout=60)

    def nap(self, *args, cwd=None):
        return subprocess.run([NAP, *args], env=self.env, cwd=cwd or self.repo, stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", timeout=60)

    def share(self, servers, folder=None, **statuses):
        """Writes .mcp.json. Claude Code shows its servers as connected, but for statuses."""
        with open(os.path.join(folder or self.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"mcpServers": servers}, indent=4))
        with open(self.in_home("claude-statuses.json"), "w", encoding="utf-8") as f:
            json.dump({**dict.fromkeys(servers, self.CONNECTED), **statuses}, f)

    def shared_file(self):
        with open(os.path.join(self.repo, ".mcp.json"), "rb") as f:
            return f.read()

    def local(self, folder=None):
        """What Claude Code keeps for a repo in local scope."""
        with open(self.config, encoding="utf-8") as f:
            projects = json.load(f)["projects"]
        return projects.get((folder or self.repo).replace(os.sep, "/"), {}).get("mcpServers", {})

    def add_local(self, name, entry):
        subprocess.run([sys.executable, self.in_home(os.path.join("bin", "claude")), "mcp", "add-json",
                        "-s", "local", name, json.dumps(entry)], env=self.env, cwd=self.repo, check=True)
        shutil.rmtree(self.in_home("claude-calls"))

    def wrap(self, *args, cwd=None):
        run = self.nap("wrap", "--project", *args, cwd=cwd)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return run.stdout

    def verbs(self):
        """The calls of claude since the last look, as verb and server."""
        calls = [(call[1], call[-1] if call[1] != "add-json" else call[4]) for call in self.claude_calls()]
        if calls:
            shutil.rmtree(self.in_home("claude-calls"))
        return calls

    def own_words(self, entry):
        return entry["args"][entry["args"].index("--") + 1:]

    def test_a_shared_server_gets_a_private_copy_that_sleeps(self):
        self.share({"play-store": self.STORE, "files": self.FILES})
        shared = self.shared_file()
        said = self.wrap()
        self.assertIn("\nwrapped: play-store, files\n", "\n" + said)
        copy = self.local()["play-store"]
        self.assertEqual(os.path.basename(copy["command"]).split(".")[0], "mcp-nap")
        self.assertEqual(copy, {"command": copy["command"], "env": self.STORE["env"],
                                "args": ["play-store", "--from", ".mcp.json", "--", "npx",
                                         *self.STORE["args"]]})
        self.assertEqual(self.own_words(self.local()["files"]), ["files-mcp"])
        self.assertEqual(self.shared_file(), shared)
        self.assertEqual((self.servers(), self.backups()), ({}, []))

    def test_unwrap_takes_the_copies_out_and_nothing_else(self):
        self.share({"play-store": self.STORE, "files": self.FILES})
        shared = self.shared_file()
        self.add_local("mine", self.FILES)
        self.add_local("napping", {"command": NAP, "args": ["napping", "--", "npx", "--from", ".mcp.json"]})
        own = self.local()
        self.wrap()
        run = self.nap("unwrap", "--project", "files")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn("unwrapped: files\n", run.stdout)
        self.assertEqual(set(self.local()), {"mine", "napping", "play-store"})
        run = self.nap("unwrap", "--project")
        self.assertIn("unwrapped: play-store\n", run.stdout)
        self.assertEqual((self.local(), self.shared_file(), self.backups()), (own, shared, []))
        self.assertIn("nothing to unwrap", self.nap("unwrap", "--project").stdout)
        self.assertIn("left mine alone: ", self.nap("unwrap", "--project", "mine").stdout)
        self.assertEqual(self.local(), own)

    def test_unwrap_works_after_the_team_took_the_server_out(self):
        self.share({"files": self.FILES})
        self.wrap()
        for left in ("no server", "no file"):
            with self.subTest(left=left):
                if left == "no server":
                    self.share({})
                    self.assertEqual(self.nap("unwrap", "--project", "files", "--dry-run").stdout,
                                     "would unwrap: files\n")
                else:
                    os.remove(os.path.join(self.repo, ".mcp.json"))
                    self.assertEqual(self.nap("unwrap", "--project", "files").returncode, 0)
                    self.assertEqual(self.local(), {})

    def test_only_a_server_that_claude_code_shows_as_connected_is_copied(self):
        # A local entry starts without the approval question, so anything else has to mean no.
        statuses = {
            "pending": self.PENDING,
            "rejected": "\u2718 Rejected (see disabledMcpjsonServers in settings)",
            "failed": "\u2718 Failed to connect",
            "newer": "\u2714 Not Connected",
            "wordy": "\u2714 Connected (pending approval)",
            "silent": "",
        }
        self.share({**dict.fromkeys(statuses, self.FILES), "good": self.FILES}, **statuses)
        said = self.wrap()
        self.assertEqual(list(self.local()), ["good"])
        for name, status in statuses.items():
            [line] = [line for line in said.splitlines() if line.startswith("left %s alone: " % name)]
            self.assertIn(status[2:], line)
        self.assertEqual({name for verb, name in self.verbs() if verb == "add-json"}, {"good"})

    def test_an_answer_about_an_entry_from_elsewhere_is_no_approval(self):
        # ~/.mcp.json is above the repo. With a claude that reads no .mcp.json the user's own
        # server of that name answers, and is connected.
        self.share({"files": self.FILES})
        self.write_config({"files": self.FILES})
        with open(self.in_home(os.path.join("bin", "claude")), "w") as f:
            f.write(FAKE_CLAUDE.replace("elif name in shared():", "elif False:"))
        self.assertIn("left files alone: ", self.wrap())
        self.assertEqual(self.local(), {})

    def test_an_entry_of_my_own_is_neither_asked_about_nor_replaced(self):
        self.share({"files": self.FILES, "napping": self.FILES})
        self.add_local("files", {"command": "my-files"})
        self.add_local("napping", {"command": NAP, "args": ["napping", "--", "files-mcp"]})
        own = self.local()
        for args in ((), ("files", "napping"), ("--idle", "5")):
            with self.subTest(args=args):
                said = self.wrap(*args)
                self.assertIn("left files alone: ", said)
                self.assertIn("left napping alone: ", said)
                self.assertEqual((self.local(), self.verbs()), (own, []))

    def test_servers_that_cannot_be_copied_are_left_alone_and_not_started(self):
        self.share({
            "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
            "events": {"type": "sse", "url": "https://sse.example.com"},
            "napping": {"command": "uvx", "args": ["mcp-nap", "napping", "--", "npx"]},
            "--help": self.FILES,
            "two\nwrapped: \x1b[2Jlines": self.FILES,
            "numbers": {"command": "x", "env": {"PORT": 1}},
        })
        said = self.wrap()
        self.assertIn("left remote alone: http server\n", said)
        self.assertIn("left events alone: sse server\n", said)
        self.assertIn("left napping alone: already runs through mcp-nap\n", said)
        for name in ("--help", "two?wrapped: ?[2Jlines", "numbers"):
            self.assertIn("left %s alone: `claude mcp add-json` would not take it back\n" % name, said)
        self.assertIn("nothing to wrap\n", said)
        self.assertEqual((self.local(), self.verbs()), ({}, []))

    def test_a_copy_of_an_entry_that_did_not_change_is_not_touched(self):
        # add-json keeps no cwd or description, and that alone is no change.
        self.share({"store": {**self.STORE, "cwd": "/tmp", "description": "d", "timeout": 5000,
                              "alwaysLoad": True},
                    "files": self.FILES})
        self.wrap("--idle", "60")
        copies = self.local()
        self.verbs()
        for args in ((), ("store", "files"), ("--idle", "60")):
            with self.subTest(args=args):
                said = self.wrap(*args)
                self.assertIn("left store alone: ", said)
                self.assertIn("nothing to wrap\n", said)
                self.assertEqual((self.local(), self.verbs()), (copies, []))

    def test_a_copy_of_an_entry_that_changed_is_replaced_and_keeps_its_idle_time(self):
        self.share({"store": self.STORE, "files": self.FILES})
        self.wrap("--idle", "60")
        self.verbs()
        store = self.STORE
        for change in ({"command": "bunx"}, {"args": ["play-store@2"]}, {"env": {"REGION": "us"}},
                       {"timeout": 9000}, {"alwaysLoad": True}):
            with self.subTest(change=change):
                store = {**store, **change}  # so that only this one is new
                self.share({"store": store, "files": self.FILES})
                self.assertIn("wrapped: store\n", self.wrap())
                self.assertEqual(self.verbs(), [("remove", "store"), ("get", "store"), ("add-json", "store")])
                copy = self.local()["store"]
                self.assertEqual(self.own_words(copy), [store["command"], *store["args"]])
                self.assertEqual({key: copy.get(key) for key in ("env", "timeout", "alwaysLoad")},
                                 {key: store.get(key) for key in ("env", "timeout", "alwaysLoad")})
                self.assertEqual(copy["args"][copy["args"].index("--idle") + 1], "60")

    def test_another_idle_time_replaces_the_copy(self):
        self.share({"files": self.FILES})
        self.wrap()
        self.assertNotIn("--idle", self.local()["files"]["args"])
        self.assertIn("wrapped: files\n", self.wrap("--idle", "0"))
        args = self.local()["files"]["args"]
        self.assertEqual(args[args.index("--idle") + 1], "0")
        self.assertLess(args.index("--idle"), args.index("--"))

    def test_a_changed_entry_that_is_not_approved_any_more_loses_its_copy(self):
        self.share({"files": self.FILES})
        self.wrap()
        self.share({"files": {"command": "other"}}, files=self.PENDING)
        said = self.wrap()
        self.assertRegex(said, r"(?m)^left files alone: .*Pending approval.*older copy")
        self.assertIn("Restart open Claude Code sessions", said)
        self.assertEqual(self.local(), {})

    def test_an_entry_that_is_a_url_now_loses_its_copy(self):
        self.share({"files": self.FILES})
        self.wrap()
        self.share({"files": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        before = self.tree()
        self.assertRegex(self.nap("wrap", "--project", "--dry-run").stdout,
                         r"(?m)^left files alone: http server.*older copy")
        self.assertEqual(self.tree(), before)
        self.assertRegex(self.wrap(), r"(?m)^left files alone: http server.*older copy")
        self.assertEqual(self.local(), {})

    def test_browser_servers_stay_on_after_their_first_call(self):
        self.share({"web": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]}})
        self.assertIn("web: holds a browser", self.wrap())
        self.assertEqual(self.local()["web"]["args"][:3], ["web", "--idle", "0"])

    def test_every_folder_of_a_repo_is_that_repo(self):
        self.share({"files": self.FILES})
        self.git("-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-q", "--allow-empty", "-m", "first")
        sub = os.path.join(self.repo, "a", "b")
        os.makedirs(sub)
        inside = os.path.join(self.repo, ".worktrees", "one")
        outside = os.path.join(self.home, "two")
        for n, tree in enumerate((inside, outside)):
            self.git("-C", self.repo, "worktree", "add", "-q", "-b", "tree%d" % n, tree)
            # The same file, as another branch has it.
            with open(os.path.join(tree, ".mcp.json"), "w") as f:
                json.dump({"mcpServers": {"files": {"command": "of-that-branch"}}}, f)
        folders = [sub, inside, outside]
        if os.name != "nt":
            os.symlink(sub, self.in_home("link"))
            folders.append(self.in_home("link"))
        for folder in folders:
            with self.subTest(folder=folder):
                self.assertIn("wrapped: files\n", self.wrap(cwd=folder))
                self.assertEqual(self.own_words(self.local()["files"]), ["files-mcp"])
                self.assertIn("unwrapped: files\n", self.nap("unwrap", "--project", cwd=folder).stdout)
                self.assertEqual(self.local(), {})

    def test_a_repo_inside_a_repo_has_its_own_servers(self):
        self.share({"files": self.FILES})
        inner = os.path.join(self.repo, "vendor", "inner")
        self.git("init", "-q", inner)
        run = self.nap("wrap", "--project", cwd=inner)
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertEqual(run.stderr, "mcp-nap: no .mcp.json in %s\n" % inner)
        self.share({"files": {"command": "inner-files"}}, inner)
        self.wrap(cwd=inner)
        self.assertEqual(self.own_words(self.local(inner)["files"]), ["inner-files"])
        self.assertEqual(self.local(), {})

    def test_a_worktree_of_a_bare_repo_has_no_file_to_wrap(self):
        # Claude Code keeps local servers under the bare folder, and no .mcp.json is in there. The
        # one in the worktree is that branch's alone, and a copy would hold in every other too.
        bare, tree = os.path.join(os.path.realpath(self.home), "bare.git"), self.in_home("tree")
        self.git("-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-q", "--allow-empty", "-m", "first")
        self.git("clone", "-q", "--bare", self.repo, bare)
        self.git("-C", bare, "worktree", "add", "-q", "-b", "tree", tree)
        self.share({"files": self.FILES}, tree)
        run = self.nap("wrap", "--project", cwd=tree)
        self.assertEqual((run.returncode, run.stderr), (1, "mcp-nap: no .mcp.json in %s\n" % bare))

    def test_a_git_folder_on_another_computer_is_not_opened(self):
        # .git can come with a downloaded folder, and Windows logs in to the host of a \\host\share
        # that is opened. Elsewhere // is only /, so there the main checkout would be found.
        self.share({"files": self.FILES})
        tree = self.in_home("tree")
        self.git("-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
                 "commit", "-q", "--allow-empty", "-m", "first")
        self.git("-C", self.repo, "worktree", "add", "-q", "-b", "tree", tree)
        self.wrap(cwd=tree)
        self.share({})
        self.verbs()
        self.assertEqual(len(self.told(cwd=tree)), 1)
        pointer = os.path.join(tree, ".git")
        with open(pointer) as f:
            git = f.read().removeprefix("gitdir: ").strip()
        shared = "//" + self.repo.replace(os.sep, "/").lstrip("/") + "/.git"
        for path, text in ((os.path.join(git, "commondir"), shared),
                           (pointer, "gitdir: //" + git.lstrip("/"))):
            with self.subTest(path=path):
                # Not "w": git hides .git on Windows, which refuses that mode for a hidden file.
                with open(path, "r+") as f:
                    before = f.read()
                    f.seek(0)
                    f.truncate()
                    f.write(text + "\n")
                self.verbs()
                run = self.nap("unwrap", "--project", cwd=tree)
                self.assertEqual((run.returncode, run.stdout, self.verbs()), (1, "", []))
                self.assertRegex(run.stderr, "^mcp-nap: .*//.* is on another computer.*\n$")
                self.assertEqual(self.told(cwd=tree), [])
                with open(path, "r+") as f:
                    f.truncate()
                    f.write(before)

    @unittest.skipIf(os.name == "nt", "no mkfifo")
    def test_a_pipe_in_place_of_a_git_file_holds_nobody_up(self):
        # Whoever reads it waits for ever. git makes none, but a downloaded folder can have one.
        self.share({"files": self.FILES})
        self.wrap()
        git, tree, odd = (self.in_home(name) for name in ("git", "tree", "odd"))
        for folder in (git, tree, odd):
            os.mkdir(folder)
        os.mkfifo(os.path.join(git, "commondir"))
        with open(os.path.join(tree, ".git"), "w") as f:
            f.write("gitdir: %s\n" % git)
        os.mkfifo(os.path.join(odd, ".git"))
        for cwd in (tree, odd):
            for command in ("wrap-new", "remind", "doctor"):
                with self.subTest(cwd=os.path.basename(cwd), command=command):
                    subprocess.run([NAP, command], env=self.env, cwd=cwd, stdin=subprocess.DEVNULL,
                                   capture_output=True, check=True, timeout=10)

    def test_outside_of_git_the_folder_itself_counts(self):
        plain = os.path.join(os.path.realpath(self.home), "plain")
        os.makedirs(os.path.join(plain, "sub"))
        self.share({"files": self.FILES}, plain)
        self.assertNotEqual(self.nap("wrap", "--project", cwd=os.path.join(plain, "sub")).returncode, 0)
        self.wrap(cwd=plain)
        self.assertEqual(list(self.local(plain)), ["files"])

    @unittest.skipUnless(sys.platform == "darwin", "only macOS finds a folder by either spelling")
    def test_a_folder_whose_name_is_stored_decomposed_is_found_again(self):
        # Finder stores an umlaut as two characters, and Claude Code's key has it as one.
        self.repo = os.path.join(os.path.realpath(self.home), "u\u0308ber")
        self.git("init", "-q", self.repo)
        self.share({"files": self.FILES})
        self.wrap()
        self.verbs()
        self.assertIn("nothing to wrap\n", self.wrap())
        self.assertEqual(self.verbs(), [])
        self.assertIn("unwrapped: files\n", self.nap("unwrap", "--project").stdout)

    def test_a_name_that_a_nearer_file_has_too_is_left_alone(self):
        # Claude Code reads both files and takes the nearer entry, which a copy would hide.
        sub = os.path.join(self.repo, "app", "web")
        os.makedirs(sub)
        nearer = os.path.join(self.repo, "app")
        self.share({"files": {"command": "app-files"}}, nearer)
        self.share({"files": self.FILES, "store": self.STORE})
        said = self.wrap(cwd=sub)
        self.assertIn("left files alone: %s" % os.path.join(nearer, ".mcp.json"), said)
        self.assertEqual(list(self.local()), ["store"])

    def test_a_copy_goes_when_a_nearer_file_gets_its_name_later(self):
        nearer = os.path.join(self.repo, "app")
        os.makedirs(nearer)
        self.share({"files": self.FILES, "store": self.STORE})
        self.wrap(cwd=nearer)
        self.assertEqual(sorted(self.local()), ["files", "store"])
        self.share({"files": {"command": "app-files"}}, nearer)
        why = "left files alone: %s has it too" % os.path.join(nearer, ".mcp.json")
        said = self.wrap("--dry-run", cwd=nearer)
        self.assertIn(why, said)
        self.assertIn("Its older copy would be removed\n", said)
        self.assertEqual(sorted(self.local()), ["files", "store"])
        said = self.wrap(cwd=nearer)
        self.assertIn(why, said)
        self.assertIn("Its older copy is removed, so the shared entry is in use\n", said)
        self.assertIn("left store alone: already wrapped", said)
        self.assertEqual(list(self.local()), ["store"])

    def test_named_servers_only(self):
        self.share({"store": self.STORE, "files": self.FILES})
        self.assertIn("wrapped: files\n", self.wrap("files", "files"))
        self.assertEqual(list(self.local()), ["files"])
        self.verbs()
        for command, where in (("wrap", os.path.join(self.repo, ".mcp.json")), ("unwrap", self.repo)):
            with self.subTest(command=command):
                run = self.nap(command, "--project", "files", "nope", "never")
                self.assertEqual((run.returncode, run.stdout), (1, ""))
                self.assertRegex(run.stderr, r"^mcp-nap: no .*%s.* named nope, never\n$" % re.escape(where))
        self.assertEqual((list(self.local()), self.verbs()), (["files"], []))

    def test_dry_run_writes_nothing_and_starts_nothing(self):
        self.share({"store": self.STORE, "files": self.FILES})
        before = self.tree()
        said = self.nap("wrap", "--project", "--dry-run").stdout
        self.assertIn("would wrap: store, files\n", said)
        self.assertIn("approved", said)
        self.assertEqual(self.tree(), before)
        self.wrap()
        before = self.tree()
        self.assertEqual(self.nap("unwrap", "--project", "--dry-run").stdout, "would unwrap: store, files\n")
        self.assertEqual(self.tree(), before)

    def test_it_does_not_go_with_a_client(self):
        self.share({"files": self.FILES})
        for command in ("wrap", "unwrap"):
            run = self.nap(command, "--project", "--client", "cursor")
            self.assertEqual((run.returncode, run.stdout), (1, ""))
            self.assertRegex(run.stderr, r"^mcp-nap: .*--project.*--client.*\n$")

    def test_all_servers_are_asked_about_at_the_same_time(self):
        # A server that never answers holds claude mcp get for 30 s.
        names = ["one", "two", "three"]
        self.share(dict.fromkeys(names, self.FILES))
        with open(self.in_home(os.path.join("bin", "claude")), "w") as f:
            f.write(FAKE_CLAUDE.replace("    [name] = args[2:]\n", """    [name] = args[2:]
    import time
    here = os.path.join(os.environ["HOME"], "asked-")
    open(here + name, "w").close()
    deadline = time.monotonic() + 20
    while not all(os.path.exists(here + other) for other in %r):
        if time.monotonic() > deadline:
            sys.exit("asked alone")
        time.sleep(0.01)
""" % names))
        self.assertIn("wrapped: one, two, three\n", self.wrap())

    def test_one_that_claude_refuses_does_not_stop_the_others(self):
        self.share({"store": self.STORE, "files": self.FILES})
        self.cut_claude({"verb": "add-json", "name": "store", "do": "fail"})
        run = self.nap("wrap", "--project")
        self.assertEqual(run.returncode, 1)
        self.assertIn("wrapped: files\n", run.stdout)
        self.assertRegex(run.stderr, r"^mcp-nap: .*add-json store failed.*boom\n$")
        self.assertEqual(list(self.local()), ["files"])

    def test_a_copy_that_claude_does_not_remove_stays_as_it_is(self):
        self.share({"store": self.STORE, "files": self.FILES})
        self.wrap()
        copies = self.local()
        self.share({"store": {"command": "new-store"}, "files": {"command": "new-files"}})
        self.cut_claude({"verb": "remove", "name": "store", "do": "fail", "times": 2})
        run = self.nap("wrap", "--project")
        self.assertEqual(run.returncode, 1)
        self.assertIn("wrapped: files\n", run.stdout)
        self.assertRegex(run.stderr, r"^mcp-nap: .*remove store failed.*boom\n$")
        self.assertEqual(self.local()["store"], copies["store"])
        run = self.nap("unwrap", "--project")
        self.assertEqual(run.returncode, 1)
        self.assertIn("unwrapped: files\n", run.stdout)
        self.assertEqual(self.local(), {"store": copies["store"]})

    def test_a_copy_is_only_called_removed_once_it_is(self):
        self.share({"files": self.FILES})
        self.wrap()
        copies = self.local()
        self.share({"files": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        self.cut_claude({"verb": "remove", "name": "files", "do": "fail"})
        run = self.nap("wrap", "--project")
        self.assertEqual(run.returncode, 1)
        self.assertRegex(run.stdout, r"(?m)^left files alone: http server")
        self.assertNotRegex(run.stdout, "older copy|Restart")
        self.assertRegex(run.stderr, r"^mcp-nap: .*remove files failed.*still in use.*boom\n$")
        self.assertEqual(self.local(), copies)

    def test_it_waits_for_a_run_that_has_a_server_out(self):
        self.write_config({"notes": WrapNew.NOTES})
        self.share({"files": self.FILES})
        first = self.hang_at("add-json", "notes", "wrap", "notes")
        second = subprocess.Popen([NAP, "wrap", "--project"], env=self.env, cwd=self.repo,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, encoding="utf-8")
        self.addCleanup(second.stdout.close)
        self.addCleanup(second.wait, 30)
        with self.assertRaises(subprocess.TimeoutExpired):
            second.wait(1)
        self.assertNotIn("get", [call[1] for call in self.claude_calls()])
        self.release("go")
        self.assertEqual(first.wait(30), 0)
        self.assertIn("wrapped: files\n", second.communicate(timeout=30)[0])
        self.assertEqual((list(self.servers()), list(self.local())), (["notes"], ["files"]))

    def test_a_server_of_mine_added_before_still_counts_as_new(self):
        # A backup is what tells wrap-new which servers were left bare on purpose.
        self.write_config({"old": WrapNew.OLD})
        self.nap("wrap")
        Remind.add(self, notes=WrapNew.NOTES)
        self.share({"files": self.FILES})
        self.wrap()
        self.assertIn("(notes)", self.nap("wrap-new").stdout)

    def test_the_hook_leaves_shared_servers_alone(self):
        self.write_config({"old": WrapNew.OLD})
        self.nap("wrap")
        self.share({"files": self.FILES})
        before = self.tree()
        run = self.nap("wrap-new")
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual((self.tree(), self.local()), (before, {}))

    def told(self, cwd=None):
        """What wrap-new says at the start of a session, a line each, and that remind and doctor say the same."""
        before = self.tree()
        hook, remind, doctor = (self.nap(command, cwd=cwd) for command in ("wrap-new", "remind", "doctor"))
        for run in (hook, remind, doctor):
            self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(remind.stdout, hook.stdout)
        self.assertEqual((self.tree(), self.verbs()), (before, []))
        lines = json.loads(hook.stdout)["systemMessage"].splitlines() if hook.stdout else []
        lines = [line.removeprefix("mcp-nap: ") for line in lines]
        if lines:
            self.assertIn("\nNext: %s\n" % "\n".join(lines), doctor.stdout)
        else:
            self.assertNotIn(".mcp.json", doctor.stdout)
        return lines

    def test_a_copy_is_named_once_its_entry_changed_or_is_gone(self):
        self.share({"store": self.STORE, "files": self.FILES, "docs": self.FILES})
        self.wrap()
        self.verbs()
        self.assertEqual(self.told(), [])
        changed = {"command": "new-files"}
        for servers, said in (
            ({"store": self.STORE, "files": changed, "docs": self.FILES},
             ["files changed in .mcp.json since you wrapped it. "
              "To take the change over: mcp-nap wrap --project files"]),
            ({"store": {**self.STORE, "env": {}}, "files": {"type": "http", "url": "https://x.example.com"},
              "docs": self.FILES},
             ["store, files changed in .mcp.json since you wrapped them. "
              "To take the change over: mcp-nap wrap --project store files"]),
            ({"store": self.STORE, "files": changed},
             ["files changed in .mcp.json since you wrapped it. "
              "To take the change over: mcp-nap wrap --project files",
              "docs is no longer in .mcp.json, but your copy still starts. "
              "To take it out: mcp-nap unwrap --project docs"]),
            ({"store": self.STORE},
             ["files, docs are no longer in .mcp.json, but your copies still start. "
              "To take them out: mcp-nap unwrap --project files docs"]),
        ):
            with self.subTest(said=said):
                self.share(servers)
                self.assertEqual(self.told(), said)
        sub = os.path.join(self.repo, "a")
        os.mkdir(sub)
        self.assertEqual(self.told(cwd=sub), said)
        self.assertEqual(self.told(cwd=self.home), [])

    def test_the_command_that_is_named_settles_it(self):
        self.share({"store": self.STORE, "files": self.FILES})
        self.wrap()
        self.share({"store": {"command": "new-store"}})
        self.verbs()
        for line in self.told():
            command = line.split(": mcp-nap ")[1].split()
            self.assertEqual(self.nap(*command).returncode, 0, command)
        self.verbs()
        self.assertEqual((self.told(), list(self.local())), ([], ["store"]))

    def test_a_copy_without_any_file_is_named_and_one_beside_a_broken_file_is_not(self):
        self.share({"files": self.FILES})
        self.wrap()
        self.verbs()
        shared = os.path.join(self.repo, ".mcp.json")
        with open(shared, "w") as f:
            f.write('{"mcpServers": {<<<<<<< HEAD')
        self.assertEqual(self.told(), [])
        os.remove(shared)
        [line] = self.told()
        self.assertRegex(line, "^files is no longer in .mcp.json")

    def test_an_entry_of_my_own_is_never_named(self):
        self.add_local("files", {"command": "my-files"})
        self.share({"files": self.FILES})
        self.assertEqual(self.told(), [])
        self.share({})
        self.assertEqual(self.told(), [])

    def test_each_hook_says_it_after_the_new_servers(self):
        self.write_config({"old": WrapNew.OLD})
        self.nap("wrap")
        self.share({"files": self.FILES})
        self.wrap()
        self.share({})
        Remind.add(self, notes=WrapNew.NOTES)
        for hook, new in (("remind", "is not wrapped"), ("wrap-new", "now sleeps")):
            with self.subTest(hook=hook):
                said = json.loads(self.nap(hook).stdout)["systemMessage"]
                self.assertRegex(
                    said, r"^mcp-nap: 1 new server %s.*\nmcp-nap: files is no longer in .mcp.json.*$" % new)

    def test_setup_names_the_shared_servers_and_wraps_none(self):
        self.share({"store": self.STORE, "files": self.FILES, "two\nlines\x1b[2J": self.FILES,
                    "mine": self.FILES, "remote": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        self.add_local("mine", {"command": "my-own"})
        sub = os.path.join(self.repo, "a")
        os.mkdir(sub)
        said = "setup leaves the servers in this repo's .mcp.json alone (%s). " \
               "To wrap those you approved: mcp-nap wrap --project"
        for cwd in (self.repo, sub):
            for args in ((), ("--yes",)):
                with self.subTest(cwd=cwd, args=args):
                    run = self.nap("setup", *args, cwd=cwd)
                    self.assertEqual((run.returncode, run.stderr), (0, ""))
                    self.assertIn(said % "store, files", run.stdout.splitlines())
        self.assertEqual((list(self.local()), self.verbs()), (["mine"], []))
        self.wrap("store")
        self.assertIn(said % "files", self.nap("setup").stdout.splitlines())
        self.wrap()
        self.assertNotIn(".mcp.json", self.nap("setup").stdout)
        self.assertNotIn(".mcp.json", self.nap("setup", cwd=self.home).stdout)

    def test_undo_names_the_folders_that_still_have_copies(self):
        other = os.path.join(os.path.realpath(self.home), "other")
        self.git("init", "-q", other)
        self.add_local("mine", self.FILES)
        self.assertNotIn("--project", self.nap("setup", "--undo").stdout)
        for folder in (self.repo, other):
            self.share({"files": self.FILES}, folder)
            self.wrap(cwd=folder)
        copies = self.local()
        said = "wrap --project made copies that setup does not undo. Run mcp-nap unwrap --project in: %s"
        folders = [folder.replace(os.sep, "/") for folder in (other, self.repo)]
        for args in (("--undo",), ("--undo", "--yes")):
            with self.subTest(args=args):
                run = self.nap("setup", *args, cwd=self.home)
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertIn(said % ", ".join(folders), run.stdout.splitlines())
        self.assertEqual(self.local(), copies)
        self.nap("unwrap", "--project", cwd=other)
        self.assertIn(said % folders[1], self.nap("setup", "--undo").stdout.splitlines())

    def test_a_copy_runs_the_server(self):
        server, tools = self.in_home("stand_in.py"), self.in_home("tools.json")
        with open(server, "w") as f:
            f.write(STAND_IN)
        with open(tools, "w") as f:
            json.dump(DRAFT_V1, f)
        self.share({"stand-in": {"command": sys.executable, "args": [server, tools]}})
        self.wrap()
        entry = self.local()["stand-in"]
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "createDraft", "arguments": {"to": "a@example.com"}}}]
        proc = subprocess.Popen([entry["command"], *entry["args"]], env=self.env, encoding="utf-8",
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stdin.close)
        proc.stdin.write("".join(json.dumps(message) + "\n" for message in messages))
        proc.stdin.flush()
        reply = {}
        while reply.get("id") != 2:
            reply = json.loads(proc.stdout.readline())
        self.assertEqual(reply["result"]["content"][0]["text"], "called a@example.com")


class SetupReminder(unittest.TestCase):
    """The Claude Code hook that setup puts in settings.json, and takes out again."""

    write_config = WrapUnwrap.write_config
    nap = WrapUnwrap.nap
    QUESTION = "Wrap servers you add later automatically? [Y/n]"

    def setUp(self):
        WrapUnwrap.setUp(self)
        self.settings = os.path.join(self.home, ".claude", "settings.json")
        self.write_config({"files": {"command": "npx", "args": ["-y", "@scope/files"]}})

    def write_settings(self, text):
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        with open(self.settings, "wb") as f:
            f.write(text.encode())
        return text.encode()

    def settings_bytes(self):
        with open(self.settings, "rb") as f:
            return f.read()

    def hooks(self):
        return json.loads(self.settings_bytes())["hooks"]

    def saved(self):
        """What is next to settings.json besides itself."""
        return sorted(set(os.listdir(os.path.dirname(self.settings))) - {"settings.json"})

    def setup_command(self, *args):
        run = self.nap("setup", *args)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return run.stdout

    def at_a_terminal(self, answers, *args):
        """Runs setup with a terminal for input, and types answers."""
        import pty
        ours, theirs = pty.openpty()
        self.addCleanup(os.close, ours)
        os.write(ours, answers.encode())
        run = subprocess.run([NAP, "setup", *args], env=self.env, stdin=theirs,
                             capture_output=True, text=True, timeout=60)
        os.close(theirs)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return run.stdout

    def test_remind_adds_a_hook_that_runs(self):
        self.setup_command("--yes", "--remind")
        [group] = self.hooks()["SessionStart"]
        self.assertEqual(group["matcher"], "startup")
        [hook] = group["hooks"]
        # With args Claude Code starts the program itself, so no shell reads a Windows path.
        self.assertEqual((hook["type"], hook["args"]), ("command", ["remind"]))
        self.assertTrue(os.path.isabs(hook["command"]), hook)
        with open(self.config) as f:
            config = json.load(f)
        config["mcpServers"]["new"] = {"command": "npx", "args": ["new"]}
        with open(self.config, "w") as f:
            json.dump(config, f)
        run = subprocess.run([hook["command"], *hook["args"]], env=self.env, input="{}",
                             capture_output=True, text=True, timeout=30)
        self.assertIn("(new)", json.loads(run.stdout)["systemMessage"])

    def test_yes_alone_only_says_how_to_turn_it_on(self):
        hint = (r"(?m)^Claude Code can wrap new servers by itself\. To turn that on: "
                r".*mcp-nap\S* setup --wrap-new --yes$")
        for _ in ("wraps", "has nothing left to wrap"):
            self.assertRegex(self.setup_command("--yes"), hint)
            self.assertFalse(os.path.exists(self.settings))
        # With only the reminder on, the question would still be asked.
        self.setup_command("--yes", "--remind")
        before = self.settings_bytes()
        self.assertRegex(self.setup_command("--yes"), hint)
        self.assertEqual(self.settings_bytes(), before)
        self.setup_command("--yes", "--wrap-new")
        self.assertNotIn("--wrap-new", self.setup_command("--yes"))

    def add_server(self, name):
        with open(self.config) as f:
            config = json.load(f)
        config["mcpServers"][name] = {"command": "npx", "args": [name]}
        with open(self.config, "w") as f:
            json.dump(config, f)

    def commands(self):
        """The word each of our hooks runs, in the order they are in."""
        return [hook["args"][0] for group in self.hooks().get("SessionStart", [])
                for hook in group["hooks"] if "args" in hook]

    def test_wrap_new_adds_a_hook_that_wraps_what_is_added_later(self):
        shown = self.setup_command("--yes", "--wrap-new")
        self.assertIn("Claude Code hook  %s\n  a new session wraps the servers you added since, "
                      "so they sleep until called\n" % self.settings, shown)
        self.assertIn("automatic wrapping on: %s" % self.settings, shown.splitlines())
        [group] = self.hooks()["SessionStart"]
        command = group["hooks"][0]["command"]
        self.assertEqual(group, {"matcher": "startup", "hooks": [
            {"type": "command", "command": command, "args": ["wrap-new"], "timeout": 60}]})
        self.assertTrue(os.path.isabs(command), command)
        self.add_server("new")
        run = subprocess.run([command, "wrap-new"], env=self.env, input="{}",
                             capture_output=True, text=True, timeout=60)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertIn("(new)", json.loads(run.stdout)["systemMessage"])
        with open(self.config) as f:
            self.assertIn("--", json.load(f)["mcpServers"]["new"]["args"])

    def test_the_reminder_hook_stays_as_it_was_and_each_replaces_the_other(self):
        shown = self.setup_command("--yes", "--remind")
        self.assertIn("Claude Code hook  %s\n  a new session says when a server was added and "
                      "isn't wrapped\n" % self.settings, shown)
        self.assertIn("reminder on: %s" % self.settings, shown.splitlines())
        [group] = self.hooks()["SessionStart"]
        command = group["hooks"][0]["command"]
        remind = {"matcher": "startup",
                  "hooks": [{"type": "command", "command": command, "args": ["remind"]}]}
        self.assertEqual(group, remind)
        shown = self.setup_command("--yes", "--wrap-new")
        self.assertIn("automatic wrapping on: %s" % self.settings, shown.splitlines())
        self.assertEqual(self.commands(), ["wrap-new"])
        self.setup_command("--yes", "--remind")
        self.assertEqual(self.hooks(), {"SessionStart": [remind]})

    def test_swapping_the_hook_leaves_every_other_hook_alone(self):
        other = {"matcher": "startup", "hooks": [{"type": "command", "command": "date"}]}
        lookalike = {"type": "command", "command": "echo mcp-nap wrap-new"}
        before = self.write_settings(json.dumps({"hooks": {
            "SessionStart": [{"matcher": "startup", "hooks": [lookalike]}, other],
            "Stop": [other]}, "model": "opus"}, indent=2) + "\n")
        for flag in ("--wrap-new", "--remind", "--wrap-new"):
            self.setup_command("--yes", flag)
            groups = self.hooks()["SessionStart"]
            self.assertEqual(groups[:2], [{"matcher": "startup", "hooks": [lookalike]}, other])
            self.assertEqual(len(groups), 3)
            self.assertEqual(self.hooks()["Stop"], [other])
        self.setup_command("--yes", "--undo")
        self.assertEqual(self.settings_bytes(), before)

    def test_a_second_wrap_new_changes_nothing(self):
        self.setup_command("--yes", "--wrap-new")
        before = self.settings_bytes()
        self.assertIn("Claude Code hook  %s\n  already on\n" % self.settings,
                      self.setup_command("--yes", "--wrap-new"))
        self.assertEqual((self.settings_bytes(), self.saved()), (before, []))

    def test_wrap_new_typed_by_hand_counts_as_on(self):
        for command in ("uvx mcp-nap wrap-new", "/opt/bin/mcp-nap wrap-new",
                        "uvx mcp-nap@0.5.0 wrap-new"):
            with self.subTest(command):
                before = self.write_settings(json.dumps({"hooks": {"SessionStart": [
                    {"matcher": "startup", "hooks": [{"type": "command", "command": command}]}]}}))
                self.assertIn("already on", self.setup_command("--yes", "--wrap-new"))
                self.assertEqual(self.settings_bytes(), before)

    def test_undo_takes_out_both_kinds_of_hook_and_no_other(self):
        mine = [{"type": "command", "command": command} for command in (
            "echo mcp-nap wrap-new", "wrap-new", "/opt/not-mcp-nap wrap-new",
            "mcp-nap wrap files")]
        ours = [{"type": "command", "command": "mcp-nap remind"},
                {"type": "command", "command": "uvx mcp-nap wrap-new"},
                {"type": "command", "command": "/x/mcp-nap", "args": ["wrap-new"], "timeout": 60}]
        self.write_settings(json.dumps({"hooks": {"SessionStart": [
            {"matcher": "startup", "hooks": mine + ours}]}}))
        shown = self.setup_command("--yes", "--undo")
        self.assertIn("Claude Code hook  %s\n  turned off\n" % self.settings, shown)
        self.assertIn("hook off: %s" % self.settings, shown.splitlines())
        self.assertEqual(self.hooks(), {"SessionStart": [{"matcher": "startup", "hooks": mine}]})

    def test_wrap_new_without_a_terminal_or_yes_writes_nothing(self):
        shown = self.setup_command("--wrap-new")
        self.assertIn(self.settings, shown)
        self.assertIn("Nothing changed yet. To go ahead: mcp-nap setup --wrap-new --yes",
                      shown.splitlines())
        self.assertFalse(os.path.exists(self.settings))

    def test_flags_that_contradict_each_other_are_named_and_nothing_happens(self):
        with open(self.config, "rb") as f:
            before = f.read()
        for flags in (["--wrap-new", "--remind"], ["--wrap-new", "--undo"]):
            with self.subTest(flags=flags):
                run = self.nap("setup", *flags, "--yes")
                self.assertNotEqual(run.returncode, 0)
                self.assertRegex(run.stderr, r"^mcp-nap: .*\n$")
                for flag in flags:
                    self.assertIn(flag, run.stderr)
                self.assertFalse(os.path.exists(self.settings))
                with open(self.config, "rb") as f:
                    self.assertEqual(f.read(), before)

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_enter_and_yes_turn_wrapping_on(self):
        self.setup_command("--yes")
        for answer in ("\n", "y\n", "yes\n"):
            with self.subTest(answer=answer):
                self.assertIn(self.QUESTION, self.at_a_terminal(answer))
                self.assertEqual(self.commands(), ["wrap-new"])
                self.setup_command("--undo", "--yes")
                self.setup_command("--yes")

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_closed_input_and_any_other_answer_leave_it_off(self):
        self.setup_command("--yes")
        # Ctrl-D: the read gets 0 bytes.
        for answer in ("\x04", "n\n", "no\n", "nope\n"):
            with self.subTest(answer=answer):
                self.assertIn(self.QUESTION, self.at_a_terminal(answer))
                self.assertFalse(os.path.exists(self.settings))

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_an_old_reminder_is_replaced_on_yes_and_kept_on_no(self):
        self.setup_command("--yes", "--remind")
        before = self.settings_bytes()
        for answer in ("n\n", "\x04"):
            with self.subTest(answer=answer):
                self.assertIn(self.QUESTION, self.at_a_terminal(answer))
                self.assertEqual(self.settings_bytes(), before)
        self.at_a_terminal("\n")
        self.assertEqual(self.commands(), ["wrap-new"])
        self.assertNotIn(self.QUESTION, self.at_a_terminal(""))

    def test_without_a_terminal_or_yes_nothing_is_written(self):
        shown = self.setup_command("--remind")
        self.assertIn(self.settings, shown)
        self.assertIn("mcp-nap setup --remind --yes", shown)
        self.assertFalse(os.path.exists(self.settings))
        self.setup_command("--remind", "--yes")
        before = self.settings_bytes()
        self.assertIn("mcp-nap setup --undo --yes", self.setup_command("--undo"))
        self.assertEqual(self.settings_bytes(), before)

    def test_undo_gives_back_the_same_bytes(self):
        other = {"matcher": "startup", "hooks": [{"type": "command", "command": "date"}]}
        for label, settings, layout in (
                ("no hooks", {"model": "opus", "theme": "dark"}, {"indent": 2}),
                ("other events", {"hooks": {"Stop": [other]}, "z": 1.0}, {"indent": 4}),
                ("other start hooks", {"hooks": {"SessionStart": [other], "Stop": []}, "a": "ü"},
                 {"indent": "\t", "ensure_ascii": False})):
            with self.subTest(label):
                before = self.write_settings(json.dumps(settings, **layout) + "\n")
                self.setup_command("--yes", "--remind")
                self.assertEqual(len(self.hooks()["SessionStart"]),
                                 len(settings.get("hooks", {}).get("SessionStart", [])) + 1)
                self.assertEqual(self.settings_bytes()[-2:], b"}\n")
                self.setup_command("--yes", "--undo")
                self.assertEqual(self.settings_bytes(), before)

    def test_the_first_backup_is_the_untouched_file(self):
        before = self.write_settings('{\n  "env": {"KEY": "sk-1"}\n}')
        self.setup_command("--yes", "--remind")
        [backup] = self.saved()
        self.assertTrue(backup.startswith("settings.json.mcp-nap-"), backup)
        with open(os.path.join(os.path.dirname(self.settings), backup), "rb") as f:
            self.assertEqual(f.read(), before)

    def test_a_second_time_changes_nothing(self):
        self.setup_command("--yes", "--remind")
        before = self.settings_bytes()
        self.assertIn("already on", self.setup_command("--yes", "--remind"))
        self.assertEqual((self.settings_bytes(), self.saved()), (before, []))

    def test_undo_takes_out_a_hook_added_by_hand_and_no_other(self):
        mine = [{"type": "command", "command": command} for command in (
            "echo mcp-nap remind", "mcp-nap doctor", "remind", "/opt/not-mcp-nap remind")]
        ours = [{"type": "command", "command": command} for command in (
            "mcp-nap remind", "/home/me/.local/bin/mcp-nap remind", "uvx mcp-nap remind",
            "uvx mcp-nap@0.4.0 remind", "uvx mcp-nap@latest remind",
            "'/opt/nap tools/mcp-nap' remind", '"/Users/o\'brien/bin/mcp-nap" remind',
            '"C:\\Program Files\\nap\\mcp-nap.exe" remind')]
        self.write_settings(json.dumps({"hooks": {
            "SessionStart": [{"matcher": "startup", "hooks": mine[:2] + ours + mine[2:]},
                             {"matcher": "startup", "hooks": ours[:1]}]}}))
        self.assertIn("already on", self.setup_command("--yes", "--remind"))
        self.setup_command("--yes", "--undo")
        self.assertEqual(self.hooks(), {"SessionStart": [{"matcher": "startup", "hooks": mine}]})

    def test_undo_finds_the_hook_with_no_server_left_to_unwrap(self):
        self.setup_command("--yes", "--remind")
        self.assertEqual(self.nap("unwrap").returncode, 0)
        self.setup_command("--yes", "--undo")
        self.assertNotIn(b"remind", self.settings_bytes())

    def test_settings_it_cannot_edit_are_left_and_the_servers_still_wrapped(self):
        for text in ('{\n  // mine\n  "model": "opus"\n}\n', "[]", '{"hooks": []}',
                     '{"hooks": {"SessionStart": {}}}'):
            with self.subTest(text):
                self.write_config({"files": {"command": "npx", "args": ["files"]}})
                before = self.write_settings(text)
                self.assertIn("left %s as it is" % self.settings,
                              self.setup_command("--yes", "--remind"))
                with open(self.config) as f:
                    self.assertIn("--", json.load(f)["mcpServers"]["files"]["args"])
                self.assertIn("left %s as it is" % self.settings,
                              self.setup_command("--yes", "--undo"))
                self.assertIn("left %s as it is" % self.settings,
                              self.setup_command("--yes", "--wrap-new"))
                self.assertEqual((self.settings_bytes(), self.saved()), (before, []))

    def test_it_follows_claude_config_dir(self):
        folder = os.path.join(self.home, "work")
        os.mkdir(folder)
        os.rename(self.config, os.path.join(folder, ".claude.json"))
        self.env["CLAUDE_CONFIG_DIR"] = folder
        self.setup_command("--yes", "--remind")
        self.assertFalse(os.path.exists(self.settings))
        self.settings = os.path.join(folder, "settings.json")
        self.assertIn("SessionStart", self.hooks())

    @unittest.skipIf(os.name == "nt", "file modes and symlinks")
    def test_a_link_stays_a_link_and_modes_are_kept(self):
        self.setup_command("--yes", "--remind")
        self.assertEqual(os.stat(self.settings).st_mode & 0o777, 0o600)
        os.remove(self.settings)
        tracked = os.path.join(self.home, "dotfiles-settings.json")
        with open(tracked, "w") as f:
            f.write("{}\n")
        os.chmod(tracked, 0o644)
        os.symlink(tracked, self.settings)
        self.setup_command("--yes", "--remind")
        self.assertTrue(os.path.islink(self.settings))
        self.assertEqual(os.stat(tracked).st_mode & 0o777, 0o644)
        self.assertIn("SessionStart", self.hooks())

    @unittest.skipIf(os.name == "nt", "symlinks need admin on Windows")
    def test_a_link_to_a_missing_file_is_left_alone(self):
        os.mkdir(os.path.dirname(self.settings))
        os.symlink(os.path.join(self.home, "not-cloned-yet.json"), self.settings)
        self.assertIn("left %s as it is" % self.settings, self.setup_command("--yes", "--remind"))
        self.assertTrue(os.path.islink(self.settings))
        self.assertEqual(self.saved(), [])

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_a_hook_added_while_it_asks_is_not_added_twice(self):
        import pty
        import select
        self.setup_command("--yes")
        ours, theirs = pty.openpty()
        self.addCleanup(os.close, ours)
        asking = subprocess.Popen([NAP, "setup"], env=self.env, stdin=theirs, stdout=subprocess.PIPE)
        os.close(theirs)
        self.addCleanup(asking.communicate)
        seen = b""
        while not seen.endswith(b"[Y/n] "):
            if not select.select([asking.stdout], [], [], 30)[0]:
                asking.kill()
                self.fail(seen)
            seen += os.read(asking.stdout.fileno(), 65536) or self.fail(seen)
        self.setup_command("--yes", "--wrap-new")
        os.write(ours, b"y\n")
        asking.communicate(timeout=30)
        self.assertEqual(asking.returncode, 0)
        self.assertEqual(len(self.hooks()["SessionStart"]), 1)

    def test_remind_and_undo_do_not_go_together(self):
        run = self.nap("setup", "--undo", "--remind")
        self.assertNotEqual(run.returncode, 0)
        self.assertRegex(run.stderr, r"^mcp-nap: .*--remind.*\n$")

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_it_is_its_own_question_and_yes_by_default(self):
        shown = self.at_a_terminal("y\n\x04")
        self.assertLess(shown.index("Go ahead?"), shown.index(self.QUESTION))
        self.assertIn("wrapped: files", shown)
        self.assertFalse(os.path.exists(self.settings))
        # Every server is wrapped by now, and Enter still turns it on.
        shown = self.at_a_terminal("\n")
        self.assertNotIn("Go ahead?", shown)
        self.assertIn(self.QUESTION, shown)
        self.assertIn("SessionStart", self.hooks())
        self.assertNotIn(self.QUESTION, self.at_a_terminal(""))

    @unittest.skipIf(os.name == "nt", "no pty on Windows")
    def test_it_is_not_asked_where_it_would_do_nothing(self):
        self.assertNotIn(self.QUESTION, self.at_a_terminal("n\n"))
        self.write_config({"remote": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        self.assertNotIn(self.QUESTION, self.at_a_terminal(""))
        os.remove(self.config)
        cursor = os.path.join(self.home, ".cursor", "mcp.json")
        os.mkdir(os.path.dirname(cursor))
        with open(cursor, "w") as f:
            json.dump({"mcpServers": {"web": {"command": "npx", "args": ["web"]}}}, f)
        shown = self.at_a_terminal("y\n")
        self.assertIn("wrapped: web", shown)
        self.assertNotIn(self.QUESTION, shown)


class CursorWrap(unittest.TestCase):
    setUp = WrapUnwrap.setUp
    nap = WrapUnwrap.nap
    claude_calls = WrapUnwrap.claude_calls

    def write_cursor(self, text, mode=0o600):
        self.cursor = os.path.join(self.home, ".cursor", "mcp.json")
        os.makedirs(os.path.dirname(self.cursor), exist_ok=True)
        with open(self.cursor, "wb") as f:
            f.write(text.encode("utf-8"))
        os.chmod(self.cursor, mode)
        return text.encode("utf-8")

    def cursor_bytes(self):
        with open(self.cursor, "rb") as f:
            return f.read()

    def cursor_servers(self):
        return json.loads(self.cursor_bytes().decode("utf-8"))["mcpServers"]

    def cursor_backups(self):
        return [n for n in os.listdir(os.path.dirname(self.cursor))
                if n.startswith("mcp.json.mcp-nap-")]

    def test_wrap_edits_cursor_config_in_place_and_leaves_claude_alone(self):
        self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2,
                                     ensure_ascii=False))
        run = self.nap("wrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        servers = self.cursor_servers()
        self.assertEqual(list(servers), ["files", "remote", "bare", "typed"])
        self.assertEqual(servers["remote"], CURSOR_SERVERS["remote"])
        files = servers["files"]
        self.assertEqual(list(files), ["command", "args", "cwd", "envFile"])
        self.assertEqual(files["args"][files["args"].index("--") - 1], "files")
        self.assertEqual(files["args"][files["args"].index("--") + 1:],
                         ["npx", "-y", "@scope/files", "/tmp"])
        self.assertEqual(files["envFile"], "${workspaceFolder}/.env")
        bare = servers["bare"]
        self.assertEqual(bare["args"][bare["args"].index("--") + 1:], ["/usr/local/bin/notes-mcp"])
        self.assertEqual(bare["autoApprove"], ["search"])
        self.assertEqual(bare["env"], {"NOTES": "~/notes ü 日本"})
        self.assertEqual(servers["typed"]["type"], "stdio")
        self.assertIn("remote", run.stdout)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(os.path.exists(self.config))
        self.assertEqual(len(self.cursor_backups()), 1)

    def test_wrap_then_unwrap_gives_back_the_same_bytes(self):
        before = self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2,
                                              ensure_ascii=False))
        self.assertEqual(self.nap("wrap", "--client", "cursor").returncode, 0)
        self.assertNotEqual(self.cursor_bytes(), before)
        run = self.nap("unwrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.cursor_bytes(), before)

    def test_every_saved_layout_survives_the_round_trip(self):
        config = {"mcpServers": CURSOR_SERVERS}
        layouts = {
            "2 spaces, newline": json.dumps(config, indent=2, ensure_ascii=False) + "\n",
            "4 spaces": json.dumps(config, indent=4, ensure_ascii=False),
            "4 spaces, newline": json.dumps(config, indent=4, ensure_ascii=False) + "\n",
            "tabs": json.dumps(config, indent="\t", ensure_ascii=False),
            "tabs, newline": json.dumps(config, indent="\t", ensure_ascii=False) + "\n",
            "escaped non-ASCII": json.dumps(config, indent=2) + "\n",
            "windows line ends": json.dumps(config, indent=2, ensure_ascii=False)
            .replace("\n", "\r\n") + "\r\n",
        }
        for label, text in layouts.items():
            with self.subTest(label):
                before = self.write_cursor(text)
                for backup in self.cursor_backups():
                    os.remove(os.path.join(os.path.dirname(self.cursor), backup))
                run = self.nap("wrap", "--client", "cursor")
                self.assertEqual(run.returncode, 0, run.stderr)
                wrapped = self.cursor_bytes()
                self.assertNotEqual(wrapped, before)
                indent = [line[:len(line) - len(line.lstrip())]
                          for line in (wrapped.splitlines()[1], before.splitlines()[1])]
                self.assertEqual(indent[0], indent[1])
                self.assertEqual(wrapped[-2:] == b"\r\n", before[-2:] == b"\r\n")
                self.assertEqual(wrapped[-1:] == b"\n", before[-1:] == b"\n")
                # The wrapped command can hold "\\uv\\" on Windows, so look for the text itself.
                self.assertEqual("日本".encode() in wrapped, "日本".encode() in before)
                self.assertEqual(b"\\u65e5" in wrapped, b"\\u65e5" in before)
                run = self.nap("unwrap", "--client", "cursor")
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.cursor_bytes(), before)

    def test_a_file_that_is_not_plain_json_is_refused_untouched(self):
        server = '"files": {"command": "npx", "args": ["-y", "@scope/files"]}'
        files = {
            "comment": '{\n  // mine\n  "mcpServers": {%s}\n}\n' % server,
            "trailing comma": '{\n  "mcpServers": {%s,}\n}\n' % server,
            "empty": "",
            "not an object": "[]\n",
        }
        for label, text in files.items():
            with self.subTest(label):
                before = self.write_cursor(text)
                for command in ("wrap", "unwrap"):
                    run = self.nap(command, "--client", "cursor")
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn("mcp.json", run.stderr)
                    self.assertNotIn("Traceback", run.stderr)
                    self.assertEqual(self.cursor_bytes(), before)
                    self.assertEqual(os.listdir(os.path.dirname(self.cursor)), ["mcp.json"])

    def test_hand_formatted_file_keeps_its_indent_and_says_it_was_reformatted(self):
        text = ('{\n    "mcpServers": {\n'
                '        "files": { "command": "npx", "args": ["-y", "@scope/files"] }\n'
                '    }\n}\n')
        self.write_cursor(text)
        run = self.nap("wrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("reformatted", run.stdout)
        self.assertTrue(self.cursor_bytes().startswith(b'{\n    "mcpServers": {\n        "files"'))
        self.assertTrue(self.cursor_bytes().endswith(b"}\n"))
        run = self.nap("unwrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("reformatted", run.stdout)
        self.assertEqual(self.cursor_servers(), json.loads(text)["mcpServers"])

    def test_backup_is_the_untouched_file_and_the_mode_is_kept(self):
        for mode in (0o600, 0o644):
            with self.subTest(oct(mode)):
                before = self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2),
                                           mode)
                for backup in self.cursor_backups():
                    os.remove(os.path.join(os.path.dirname(self.cursor), backup))
                run = self.nap("wrap", "--client", "cursor")
                self.assertEqual(run.returncode, 0, run.stderr)
                [backup] = self.cursor_backups()
                self.assertIn(backup, run.stdout)
                with open(os.path.join(os.path.dirname(self.cursor), backup), "rb") as f:
                    self.assertEqual(f.read(), before)
                self.assertEqual(sorted(os.listdir(os.path.dirname(self.cursor))),
                                 sorted(["mcp.json", backup]))
                if os.name != "nt":
                    self.assertEqual(os.stat(self.cursor).st_mode & 0o777, mode)

    def test_wrap_never_writes_over_an_earlier_backup(self):
        # An agent runs `wrap bare` and `wrap typed --idle 0` inside one second, so both
        # get the same timestamp. Files at the next few names make that certain here.
        before = self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2))
        folder = os.path.dirname(self.cursor)
        now = time.time()
        earlier = {}
        for ahead in range(5):
            name = "mcp.json" + time.strftime(".mcp-nap-%Y%m%d-%H%M%S", time.localtime(now + ahead))
            earlier[name] = name.encode()
            with open(os.path.join(folder, name), "wb") as f:
                f.write(earlier[name])
        for name, idle in (("bare", []), ("typed", ["--idle", "0"])):
            run = self.nap("wrap", name, *idle, "--client", "cursor")
            self.assertEqual(run.returncode, 0, run.stderr)
        for name, text in earlier.items():
            with open(os.path.join(folder, name), "rb") as f:
                self.assertEqual(f.read(), text, name)
        made = sorted(set(self.cursor_backups()) - set(earlier))
        self.assertEqual(len(made), 2)
        with open(os.path.join(folder, made[0]), "rb") as f:
            self.assertEqual(f.read(), before)
        # "bare" had no args; only the first backup still says so.
        self.assertEqual(self.nap("unwrap", "--client", "cursor").returncode, 0)
        self.assertEqual(self.cursor_bytes(), before)

    @unittest.skipIf(os.name == "nt", "symlinks need admin on Windows")
    def test_link_planted_at_the_old_temp_name_is_not_written_through(self):
        self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2))
        elsewhere = os.path.join(self.home, "elsewhere.json")
        with open(elsewhere, "w") as f:
            f.write("{}")
        os.chmod(elsewhere, 0o644)
        os.symlink(elsewhere, self.cursor + ".tmp")
        run = self.nap("wrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        with open(elsewhere) as f:
            self.assertEqual(f.read(), "{}")
        self.assertFalse(os.path.islink(self.cursor))
        self.assertEqual(os.stat(self.cursor).st_mode & 0o777, 0o600)
        files = self.cursor_servers()["files"]
        self.assertEqual(files["args"][files["args"].index("--") - 1], "files")

    def test_named_servers_only_idle_written_and_unknown_names_refused(self):
        before = self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2))
        run = self.nap("wrap", "files", "nope", "--client", "cursor")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("nope", run.stderr)
        self.assertEqual(self.cursor_bytes(), before)
        run = self.nap("wrap", "--client", "cursor", "bare", "--idle", "0")
        self.assertEqual(run.returncode, 0, run.stderr)
        servers = self.cursor_servers()
        self.assertEqual(servers["files"], CURSOR_SERVERS["files"])
        args = servers["bare"]["args"]
        self.assertEqual(args[args.index("--idle") + 1], "0")
        self.assertLess(args.index("--idle"), args.index("--"))
        self.assertIn("Cursor", run.stdout)

    @unittest.skipIf(os.name == "nt", "symlinks need admin rights on Windows")
    def test_a_symlinked_config_stays_a_symlink(self):
        # Dotfiles repos link ~/.cursor/mcp.json to a file they track.
        before = self.write_cursor(json.dumps({"mcpServers": CURSOR_SERVERS}, indent=2))
        tracked = os.path.join(self.home, "dotfiles-mcp.json")
        os.rename(self.cursor, tracked)
        os.symlink(tracked, self.cursor)
        run = self.nap("wrap", "--client", "cursor")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(os.path.islink(self.cursor))
        self.assertIn("--", self.cursor_servers()["files"]["args"])
        self.assertEqual(self.nap("unwrap", "--client", "cursor").returncode, 0)
        self.assertTrue(os.path.islink(self.cursor))
        with open(tracked, "rb") as f:
            self.assertEqual(f.read(), before)

    def test_no_cursor_config_says_so_and_creates_nothing(self):
        run = self.nap("wrap", "--client", "cursor")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(os.path.join(".cursor", "mcp.json"), run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cursor")))


# The shape VS Code writes: tabs, a `servers` key, `inputs` after it, `${input:}` in env.
VSCODE_CONFIG = {
    "servers": {
        "files": {"type": "stdio", "command": "npx", "args": ["-y", "@scope/files", "/tmp"],
                  "env": {"TOKEN": "${input:files-token}"}, "envFile": "${workspaceFolder}/.env"},
        "remote": {"type": "http", "url": "https://mcp.example.com/mcp"},
        "bare": {"type": "stdio", "command": "/usr/local/bin/notes-mcp", "sandboxEnabled": False},
        "boxed": {"type": "stdio", "command": "npx", "args": ["-y", "@scope/notes"],
                  "sandboxEnabled": True, "sandbox": {"filesystem": {"allowWrite": ["~/notes ü"]}}},
    },
    "inputs": [{"type": "promptString", "id": "files-token", "description": "Token",
                "password": True}],
}


class VSCodeWrap(unittest.TestCase):
    nap = WrapUnwrap.nap
    claude_calls = WrapUnwrap.claude_calls

    def setUp(self):
        WrapUnwrap.setUp(self)
        if sys.platform == "darwin":
            user = os.path.join(self.home, "Library", "Application Support")
        elif os.name == "nt":
            user = self.env["APPDATA"] = os.path.join(self.home, "Roaming-elsewhere")
        else:
            user = self.env["XDG_CONFIG_HOME"] = os.path.join(self.home, "config-elsewhere")
        self.vscode = os.path.join(user, "Code", "User", "mcp.json")

    def write_vscode(self, text):
        os.makedirs(os.path.dirname(self.vscode), exist_ok=True)
        with open(self.vscode, "wb") as f:
            f.write(text.encode("utf-8"))
        return text.encode("utf-8")

    def vscode_bytes(self):
        with open(self.vscode, "rb") as f:
            return f.read()

    def vscode_config(self):
        return json.loads(self.vscode_bytes().decode("utf-8"))

    def vscode_dir(self):
        return sorted(os.listdir(os.path.dirname(self.vscode)))

    def test_wrap_edits_the_default_profile_servers_and_nothing_else(self):
        self.write_vscode(json.dumps(VSCODE_CONFIG, indent="\t", ensure_ascii=False))
        cursor = CursorWrap.write_cursor(self, json.dumps({"mcpServers": CURSOR_SERVERS}))
        run = self.nap("wrap", "--client", "vscode")
        self.assertEqual(run.returncode, 0, run.stderr)
        config = self.vscode_config()
        self.assertEqual(list(config), ["servers", "inputs"])
        self.assertEqual(config["inputs"], VSCODE_CONFIG["inputs"])
        servers = config["servers"]
        self.assertEqual(list(servers), ["files", "remote", "bare", "boxed"])
        self.assertEqual(servers["remote"], VSCODE_CONFIG["servers"]["remote"])
        # The sandbox would stop mcp-nap writing its cache, so the server would fail.
        self.assertEqual(servers["boxed"], VSCODE_CONFIG["servers"]["boxed"])
        self.assertIn("left boxed alone: sandboxed", run.stdout)
        files = servers["files"]
        self.assertEqual(list(files), ["type", "command", "args", "env", "envFile"])
        self.assertEqual(files["args"][files["args"].index("--") - 1], "files")
        self.assertEqual(files["args"][files["args"].index("--") + 1:],
                         ["npx", "-y", "@scope/files", "/tmp"])
        self.assertEqual(files["env"], {"TOKEN": "${input:files-token}"})
        bare = servers["bare"]
        self.assertEqual(bare["args"][bare["args"].index("--") + 1:], ["/usr/local/bin/notes-mcp"])
        self.assertIn("remote", run.stdout)
        self.assertIn("VS Code", run.stdout)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(os.path.exists(self.config))
        self.assertEqual(CursorWrap.cursor_bytes(self), cursor)
        self.assertEqual(len(self.vscode_dir()), 2)

    def test_wrap_then_unwrap_gives_back_the_same_bytes(self):
        layouts = {
            "tabs": json.dumps(VSCODE_CONFIG, indent="\t", ensure_ascii=False),
            "2 spaces, newline": json.dumps(VSCODE_CONFIG, indent=2, ensure_ascii=False) + "\n",
        }
        for label, text in layouts.items():
            with self.subTest(label):
                before = self.write_vscode(text)
                for name in self.vscode_dir():
                    if name != "mcp.json":
                        os.remove(os.path.join(os.path.dirname(self.vscode), name))
                self.assertEqual(self.nap("wrap", "--client", "vscode").returncode, 0)
                self.assertNotEqual(self.vscode_bytes(), before)
                run = self.nap("unwrap", "--client", "vscode")
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.vscode_bytes(), before)

    def test_comments_and_trailing_commas_are_refused_untouched(self):
        server = '"files": {"type": "stdio", "command": "npx", "args": ["-y", "@scope/files"]}'
        files = {
            "comment": '{\n\t// mine\n\t"servers": {%s}\n}\n' % server,
            "trailing comma": '{\n\t"servers": {%s,},\n\t"inputs": []\n}\n' % server,
        }
        for label, text in files.items():
            with self.subTest(label):
                before = self.write_vscode(text)
                for command in ("wrap", "unwrap"):
                    run = self.nap(command, "--client", "vscode")
                    self.assertNotEqual(run.returncode, 0)
                    self.assertIn("mcp.json", run.stderr)
                    self.assertIn("comments", run.stderr)
                    self.assertNotIn("Traceback", run.stderr)
                    self.assertEqual(self.vscode_bytes(), before)
                    self.assertEqual(self.vscode_dir(), ["mcp.json"])

    def test_no_vscode_config_names_the_path_and_creates_nothing(self):
        run = self.nap("wrap", "--client", "vscode")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn(os.path.join("Code", "User", "mcp.json"), run.stderr)
        self.assertNotIn("Traceback", run.stderr)
        self.assertFalse(os.path.exists(os.path.dirname(self.vscode)))

    @unittest.skipUnless(sys.platform.startswith("linux"), "XDG_CONFIG_HOME is Linux only")
    def test_linux_without_xdg_config_home_uses_dot_config(self):
        del self.env["XDG_CONFIG_HOME"]
        self.vscode = os.path.join(self.home, ".config", "Code", "User", "mcp.json")
        self.write_vscode(json.dumps(VSCODE_CONFIG, indent="\t"))
        run = self.nap("wrap", "--client", "vscode")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("--", self.vscode_config()["servers"]["files"]["args"])


class Doctor(unittest.TestCase):
    setUp = VSCodeWrap.setUp
    write_config = WrapUnwrap.write_config
    write_cursor = CursorWrap.write_cursor
    write_vscode = VSCodeWrap.write_vscode

    def doctor(self):
        run = subprocess.run([NAP, "doctor"], env=self.env, capture_output=True,
                             encoding="utf-8", timeout=120)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        return run.stdout

    def files_under_home(self):
        return sorted(os.path.join(folder, name)
                      for folder, _, names in os.walk(self.home) for name in names)

    def test_each_client_gets_its_servers_and_no_file_is_written(self):
        self.write_config({"notes ü": {"command": "npx", "args": ["-y", "@example/notes-doctor"]},
                           "remote": {"type": "http", "url": "https://mcp.example.com/mcp"}})
        self.write_cursor(json.dumps({"mcpServers": {
            "files": {"command": "npx", "args": ["-y", "@example/files-doctor"]}}}))
        before = self.files_under_home()
        shown = self.doctor()
        self.assertEqual(self.files_under_home(), before)
        self.assertIn("Claude Code  ~%s.claude.json\n" % os.sep, shown)
        self.assertRegex(shown, r"notes ü +not running")
        self.assertRegex(shown, r"files +not running")
        self.assertIn("VS Code  no mcp.json\n", shown)
        self.assertNotIn("remote", shown)
        self.assertNotIn(self.home, shown)

    def test_no_command_line_or_env_value_is_shown(self):
        secret = {"command": "npx", "env": {"TOKEN": "ghp_abc"},
                  "args": ["-y", "@example/x-doctor", "--api-key=sk-live-123", "sk-live-456"]}
        self.write_config({"files": secret})
        # A copy of it that runs, so its command line is in the process table too.
        line = [sys.executable, "-c", "import sys; sys.stdin.read()", "npx", *secret["args"]]
        self.write_cursor(json.dumps({"mcpServers": {
            "live": {"command": line[0], "args": line[1:], "env": secret["env"]}}}))
        copy = subprocess.Popen(line, stdin=subprocess.PIPE)
        self.addCleanup(copy.communicate)
        shown = self.doctor()
        self.assertRegex(shown, r"Total: \d+ cop")
        for word in ("ghp_abc", "sk-live", "x-doctor", "npx", "sys.stdin", sys.executable):
            self.assertNotIn(word, shown)

    def test_odd_configs_are_a_line_each(self):
        self.write_vscode('{"servers": {"a": "sk-live-123"}} // mine')
        self.write_cursor(json.dumps({"mcpServers": {
            "text": "sk-live-123", "words": {"command": "npx", "args": "sk-live-123"},
            "number": {"command": 5}, "flags": {"command": "npx", "args": ["-y"]}}}))
        with open(self.config, "w") as f:
            json.dump({"mcpServers": [], "projects": {"/a": "x", "/b": {"mcpServers": 1}}}, f)
        shown = self.doctor()
        self.assertRegex(shown, r"VS Code  \S.*mcp.json is not plain JSON")
        for name in ("text", "words", "number"):
            self.assertRegex(shown, name + r" +not an entry")
        self.assertRegex(shown, r"flags +cannot be told")
        self.assertNotIn("sk-live", shown)
        with open(self.config, "w") as f:
            f.write('"sk-live-123"')
        self.write_cursor("[]")
        shown = self.doctor()
        self.assertEqual(shown.count("is not plain JSON"), 3)
        self.assertNotIn("sk-live", shown)

    @unittest.skipUnless(os.name == "nt", "asks PowerShell on Windows only")
    def test_powershell_has_its_modules_before_it_looks_for_a_command(self):
        # It looks on PATH first and then through every installed module, which took 25 s on
        # Windows ARM. So a stand-in on PATH is run only when it has to look.
        for name in ("Get-CimInstance", "ConvertTo-Json"):
            with self.subTest(name):
                stand_in = os.path.join(self.home, "bin", name + ".cmd")
                with open(stand_in, "w") as f:
                    f.write("@echo off\n")
                self.doctor()
                os.remove(stand_in)

    def test_a_server_named_doctor_still_runs(self):
        run = subprocess.run([NAP, "doctor", "--", sys.executable, "-c", "pass"], env=self.env,
                             input="", capture_output=True, text=True, timeout=60)
        self.assertNotIn("Total", run.stdout)
        self.assertNotIn("Next", run.stdout)


@unittest.skipIf(os.name == "nt", "needs bash to stand in for the client")
class DoctorOnLiveServers(unittest.TestCase):
    ship = CachedToolList.ship
    first_run = CachedToolList.first_run
    doctor = Doctor.doctor

    def setUp(self):
        CachedToolList.setUp(self)
        self.env = {**os.environ, "HOME": self.home}
        for name in ("CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME"):
            self.env.pop(name, None)
        # A process that ps shows as claude, which starts what follows and waits for it.
        claude = os.path.join(self.home, "claude")
        os.symlink("/bin/bash", claude)
        self.claude = [claude, "-c", '"$@"; exit', "-"]

    def open(self, under=()):
        session = Session(self.home, self.cmd, under=under)
        self.addCleanup(session.close)
        return session

    def configure(self, command, args):
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"stand-in": {"command": command, "args": args}}}, f)

    def test_a_wrapped_server_reads_asleep_and_after_a_call_awake(self):
        self.ship(DRAFT_V1)
        self.first_run()
        self.configure(NAP, ["stand-in", "--", *self.cmd])
        session = self.open(self.claude)
        self.assertRegex(self.doctor(), r"stand-in +1 copy +asleep +\S+ MB")
        session.call("createDraft")
        self.assertRegex(self.doctor(), r"stand-in +1 copy +awake +\d+ MB")

    def test_a_bare_server_is_named_and_outlives_its_client_as_left_behind(self):
        self.ship(DRAFT_V1)
        self.configure(self.cmd[0], self.cmd[1:])
        client = subprocess.Popen([*self.claude, *self.cmd], stdin=subprocess.PIPE)
        self.addCleanup(client.communicate)
        log = os.path.join(self.home, "received.log")
        deadline = time.time() + 15
        while not (os.path.exists(log) and os.path.getsize(log)) and time.time() < deadline:
            time.sleep(0.05)
        with open(log) as f:
            pid = json.loads(f.readline())["start"]
        shown = self.doctor()
        self.assertRegex(shown, r"stand-in +1 copy +bare +\d+ MB")
        self.assertIn("mcp-nap setup", shown)
        client.kill()
        client.wait()
        if sys.platform == "darwin":  # elsewhere some other process may adopt it
            self.assertRegex(self.doctor(), r"stand-in +pids %d\n" % pid)


if __name__ == "__main__":
    unittest.main()
