#!/usr/bin/env python3
"""Measures what mcp-nap saves: resident memory with N sessions open, and the delay it adds.

    python3 bench/measure.py [--sessions 1,3,5] [--reps 3] [--skip-uv]

A session here is what Claude Code does at startup: spawn every configured stdio
server, send initialize, notifications/initialized and tools/list, then resources/list
and prompts/list to a server that declares them, then sit idle.
Each mode runs the same four npx servers, pinned so no run waits on the registry:

    bare     npx -y <server>
    tool     mcp-nap <name> -- npx -y <server>, from `uv tool install <wheel>` into a temp dir
    python3  python3 mcp_nap.py <name> -- npx -y <server>
    uvx      uvx --from <wheel> mcp-nap <name> -- npx -y <server>

The wheel is built from this checkout by `uv build`; tool and uvx need uv.

Memory is RSS summed over the process trees this script started, read from
`ps -axo pid=,ppid=,rss=` with the wrapper caches already warm, so a wrapped server is
asleep, the state every session after the first sees. RSS counts shared pages (the
node binary, libc) once per process, so absolute numbers run high for every mode;
the difference between modes is the part to read. Pages the kernel has compressed
under memory pressure do not count, so on macOS the script also reads how much the
compressor grew while each row was measured and flags the row if it did.

No command line of any process is read or printed; only pid, ppid and rss.
"""

import argparse
import glob
import json
import os
import platform
import queue
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAP = os.path.join(REPO, "mcp_nap.py")

# The probe is a call that returns at once without side effects: missing required
# arguments, or closing a browser that was never opened. list_pages would open Chrome.
SERVERS = [
    ("mui", ["npx", "-y", "@mui/mcp@0.1.9"], "fetchDocs", {}),
    ("shadcn", ["npx", "-y", "@jpisnice/shadcn-ui-mcp-server@3.0.0"], "get_component", {}),
    ("playwright", ["npx", "-y", "@playwright/mcp@0.0.84"], "browser_close", {}),
    ("chrome-devtools", ["npx", "-y", "chrome-devtools-mcp@1.12.0"], "navigate_page", {}),
]

ENV_NOTE = {
    "npm_config_prefer_offline": "true",
    "npm_config_update_notifier": "false",
    "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS": "1",
    "CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1",
}

INIT_PARAMS = {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "mcp-nap-bench", "version": "0"}}


class Conn:
    """One stdio connection, the way a client holds it."""

    def __init__(self, argv, env):
        self.started = time.monotonic()
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, env=env,
                                     start_new_session=True)
        self.replies = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "id" in msg and "method" not in msg:
                self.replies.put(msg)

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params, timeout=120):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            msg = self.replies.get(timeout=max(0.1, deadline - time.monotonic()))
            if msg["id"] == self.next_id:
                return msg

    def open_session(self):
        """Seconds from spawn to the last list, as Claude Code waits for them."""
        init = self.request("initialize", INIT_PARAMS)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = self.request("tools/list", {})
        if "result" not in tools:
            raise RuntimeError("tools/list failed: %s" % tools.get("error"))
        # Claude Code asks for these too, so a wrapper that forwards them pays for it here.
        declared = init.get("result", {}).get("capabilities", {})
        for capability in ("resources", "prompts"):
            if capability in declared:
                self.request(capability + "/list", {})
        return time.monotonic() - self.started

    def call(self, tool, args):
        began = time.monotonic()
        self.request("tools/call", {"name": tool, "arguments": args})
        return time.monotonic() - began

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(self.proc.pid, 9)
        except OSError:
            pass
        self.proc.wait()


def process_table():
    rows = subprocess.run(["ps", "-axo", "pid=,ppid=,rss="], capture_output=True,
                          text=True, check=True).stdout.split("\n")
    rss, children = {}, {}
    for row in rows:
        parts = row.split()
        if len(parts) != 3:
            continue
        pid, ppid, kb = map(int, parts)
        rss[pid] = kb
        children.setdefault(ppid, []).append(pid)
    return rss, children


def tree(root, children):
    found, todo = [], [root]
    while todo:
        pid = todo.pop()
        found.append(pid)
        todo.extend(children.get(pid, []))
    return found


def available_mb():
    if sys.platform == "darwin":
        stats = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
        page = int(stats.split("page size of ")[1].split()[0])
        pages = 0
        for line in stats.splitlines():
            if line.split(":")[0] in ("Pages free", "Pages inactive", "Pages speculative",
                                      "Pages purgeable"):
                pages += int(line.split(":")[1].strip().rstrip("."))
        return pages * page // 2**20
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    return None


def compressed_mb():
    """MB held by the macOS memory compressor; None elsewhere."""
    if sys.platform != "darwin":
        return None
    stats = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    page = int(stats.split("page size of ")[1].split()[0])
    for line in stats.splitlines():
        if line.startswith("Pages occupied by compressor:"):
            return int(line.split(":")[1].strip().rstrip(".")) * page // 2**20
    return None


def build_wheel(out):
    if not shutil.which("uv"):
        return None
    subprocess.run(["uv", "build", "--wheel", "-q", "--out-dir", out], cwd=REPO, check=True)
    return glob.glob(os.path.join(out, "mcp_nap-*.whl"))[0]


def install_tool(wheel, root):
    """`uv tool install` into root, the way a user installs it; returns the mcp-nap path."""
    env = {**os.environ, "UV_TOOL_DIR": os.path.join(root, "tools"),
           "UV_TOOL_BIN_DIR": os.path.join(root, "bin")}
    subprocess.run(["uv", "tool", "install", "-q", wheel], env=env, check=True)
    python = os.path.join(root, "tools", "mcp-nap", "bin", "python")
    version = subprocess.run([python, "-c", "import platform; print(platform.python_version())"],
                             capture_output=True, text=True).stdout.strip()
    return os.path.join(root, "bin", "mcp-nap"), version


def mode_argv(mode, wheel, name, cmd):
    if mode == "bare":
        return cmd
    if mode == "python3":
        return [sys.executable, NAP, name, "--"] + cmd
    if mode == "tool":
        return [TOOL_BIN, name, "--"] + cmd
    return ["uvx", "--from", wheel, "mcp-nap", name, "--"] + cmd


TOOL_BIN = None


def open_all(mode, wheel, env, sessions):
    conns = [Conn(mode_argv(mode, wheel, name, cmd), env)
             for _ in range(sessions) for name, cmd, _, _ in SERVERS]
    failed = []

    def ready(conn):
        try:
            conn.open_session()
        except Exception as err:
            failed.append(err)

    threads = [threading.Thread(target=ready, args=(c,)) for c in conns]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if failed:
        for conn in conns:
            conn.close()
        raise RuntimeError("%s: %d of %d servers did not start: %s"
                           % (mode, len(failed), len(conns), failed[0]))
    return conns


def memory(mode, wheel, env, sessions):
    """Total MB for all trees, the wrapper processes' MB, how often uvx stayed a parent,
    and MB the compressor grew by meanwhile."""
    squeezed = compressed_mb()
    conns = open_all(mode, wheel, env, sessions)
    try:
        time.sleep(3)
        rss, children = process_table()
        if squeezed is not None:
            squeezed = compressed_mb() - squeezed
        total = wrapper = 0
        uvx_parent = 0
        for conn in conns:
            pids = tree(conn.proc.pid, children)
            total += sum(rss.get(p, 0) for p in pids)
            if mode in ("python3", "tool"):
                wrapper += rss.get(conn.proc.pid, 0)
            elif mode == "uvx":
                # uvx either execs mcp-nap or stays as its parent; count both layers.
                kids = children.get(conn.proc.pid, [])
                wrapper += rss.get(conn.proc.pid, 0) + sum(rss.get(k, 0) for k in kids
                                                           if not children.get(k))
                uvx_parent += bool(kids)
        return total / 1024, wrapper / 1024, uvx_parent, squeezed
    finally:
        for conn in conns:
            conn.close()


def latency(mode, wheel, env, cache, name, cmd, tool, args, cold):
    """Seconds to the tool list, and to the reply of the first tool call."""
    if cold:
        for path in glob.glob(os.path.join(cache, "mcp-nap", name + ".json")):
            os.remove(path)
    conn = Conn(mode_argv(mode, wheel, name, cmd), env)
    try:
        start = conn.open_session()
        if mode == "bare":
            # Claude Code calls a tool well after startup; let the server finish settling.
            time.sleep(1)
        return start, conn.call(tool, args)
    finally:
        conn.close()


def fmt(seconds):
    return "%.1f s" % seconds if seconds >= 1 else "%d ms" % round(seconds * 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sessions", default="1,3,5")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--skip-uv", action="store_true", help="bare and python3 only")
    opts = parser.parse_args()
    counts = [int(n) for n in opts.sessions.split(",")]

    tmp = tempfile.mkdtemp(prefix="mcp-nap-bench-")
    cache = os.path.join(tmp, "cache")
    env = {**os.environ, **ENV_NOTE, "XDG_CACHE_HOME": cache}
    try:
        wheel = None if opts.skip_uv else build_wheel(os.path.join(tmp, "dist"))
        modes = ["bare", "python3"]
        tool_python = None
        if wheel:
            global TOOL_BIN
            TOOL_BIN, tool_python = install_tool(wheel, os.path.join(tmp, "uv"))
            modes = ["bare", "tool", "python3", "uvx"]

        print("machine: %s %s, %d GB RAM, %s free at start, Python %s, node %s"
              % (platform.system(), platform.machine(), os_ram_gb(), mb(available_mb()),
                 platform.python_version(), node_version()))
        if tool_python:
            print("uv %s, uv tool install picked Python %s" % (uv_version(), tool_python))
        print("env: " + " ".join("%s=%s" % kv for kv in ENV_NOTE.items()))
        print()

        # One untimed pass per mode: npx unpacks the pinned versions, uvx installs the
        # wheel, and each wrapper writes its cache.
        print("warming up...", file=sys.stderr)
        for mode in modes:
            for conn in open_all(mode, wheel, env, 1):
                conn.close()

        lat = {}
        for name, cmd, tool, args in SERVERS:
            for mode in modes:
                for cold in ([False, True] if mode == "python3" else [False]):
                    runs = [latency(mode, wheel, env, cache, name, cmd, tool, args, cold)
                            for _ in range(opts.reps)]
                    lat[name, mode, cold] = (statistics.median(r[0] for r in runs),
                                             statistics.median(r[1] for r in runs))
            print("timed %s" % name, file=sys.stderr)
        # The cold runs deleted caches; refill them before measuring memory.
        for conn in open_all("python3", wheel, env, 1):
            conn.close()

        mem = {}
        for n in counts:
            need = mem.get((counts[0], "bare"), (400 * len(SERVERS),))[0] / counts[0] * n
            free = available_mb()
            if free is not None and free < need:
                print("skipped %d sessions: %s free, about %s needed" % (n, mb(free), mb(need)))
                continue
            for mode in modes:
                mem[n, mode] = memory(mode, wheel, env, n)
                print("measured %s x %d" % (mode, n), file=sys.stderr)

        print("Resident memory, %d servers per session, wrapper cache warm:" % len(SERVERS))
        print()
        print("| sessions | " + " | ".join(label(m) for m in modes) + " |")
        print("|---|" + "---|" * len(modes))
        for n in counts:
            if (n, "bare") not in mem:
                continue
            cells = []
            for mode in modes:
                total = mem[n, mode][0]
                cells.append("%s (%s/session)" % (mb(total), mb(total / n)))
            print("| %d | %s |" % (n, " | ".join(cells)))
        print()
        biggest = max(n for n in counts if (n, "bare") in mem)
        for mode in modes[1:]:
            total, wrapper, parents, _ = mem[biggest, mode]
            wrappers = biggest * len(SERVERS)
            line = "%s wrapper: %.1f MB per wrapped server" % (label(mode), wrapper / wrappers)
            if mode == "uvx":
                line += ", uvx stayed as parent in %d of %d" % (parents, wrappers)
            print("- " + line)
        squeezed = [(n, mode, mem[n, mode][3]) for n, mode in sorted(mem)
                    if (mem[n, mode][3] or 0) > 50]
        for n, mode, grew in squeezed:
            print("- memory pressure at %d sessions, %s: the compressor grew %s while measuring, "
                  "so that cell reads up to that much low" % (n, label(mode), mb(grew)))
        if mem and not squeezed and compressed_mb() is not None:
            print("- no memory pressure: the compressor grew under 50 MB during every measurement")
        print()
        print("Delay, median of %d runs (nap = python3 mcp_nap.py; cold = no mcp-nap cache "
              "yet, asleep = warm cache, server not started):" % opts.reps)
        print()
        head = ["server", "bare start", "nap start cold", "nap start warm"]
        if "uvx" in modes:
            head += ["uv tool start warm", "uvx start warm"]
        head += ["bare call", "nap call asleep"]
        print("| " + " | ".join(head) + " |")
        print("|---|" + "---|" * (len(head) - 1))
        for name, _, _, _ in SERVERS:
            row = [name, fmt(lat[name, "bare", False][0]), fmt(lat[name, "python3", True][0]),
                   fmt(lat[name, "python3", False][0])]
            if "uvx" in modes:
                row += [fmt(lat[name, "tool", False][0]), fmt(lat[name, "uvx", False][0])]
            row += [fmt(lat[name, "bare", False][1]), fmt(lat[name, "python3", False][1])]
            print("| " + " | ".join(row) + " |")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def label(mode):
    return {"bare": "bare", "tool": "mcp-nap (uv tool install)",
            "python3": "mcp-nap (python3 mcp_nap.py)", "uvx": "mcp-nap (uvx)"}[mode]


def mb(value):
    if value is None:
        return "unknown"
    return "%d MB" % round(value) if value < 10240 else "%.1f GB" % (value / 1024)


def os_ram_gb():
    if sys.platform == "darwin":
        out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True)
        return int(out.stdout) // 2**30
    with open("/proc/meminfo") as f:
        return int(f.readline().split()[1]) // 2**20


def uv_version():
    return subprocess.run(["uv", "--version"], capture_output=True,
                          text=True).stdout.split()[1]


def node_version():
    try:
        return subprocess.run(["node", "--version"], capture_output=True,
                              text=True).stdout.strip()
    except OSError:
        return "missing"


if __name__ == "__main__":
    main()
