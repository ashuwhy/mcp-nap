//! The stand-in. Claude Code starts every configured stdio server with each session, so three
//! open sessions meant three copies of a 250 MB node server nobody was calling. This answers
//! initialize, tools/list and the resource and prompt lists from a cache written the last time
//! the real server ran, takes resource subscriptions and the log level itself and hands them to
//! the server when it starts, starts the server on the first other request, and stops it after
//! `idle` seconds with nothing in flight; 0 never stops it. The first run has no cache, so it
//! starts the server once to fill it.
//!
//! The cache belongs to one command, and a file that command names (the server's entry script)
//! being newer means a rebuild or upgrade, so either change starts the server at initialize to
//! refill it. A change no named file shows still turns up when the server next starts: the new
//! lists replace the cache and the client is sent list_changed for each one that differs.
//!
//! With --reauth, a failed tool call whose reply says invalid_grant runs `<command> ARG` (the
//! server's own login, e.g. `google-docs-mcp auth`), opens the first https URL it prints in the
//! browser, and restarts the server once that login exits cleanly so it reads the new token.
//! google-docs needs this because its OAuth app is in Testing mode, where Google kills the
//! refresh token 7 days after every login.

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{ChildStdout, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use serde_json::value::RawValue;
use serde_json::{Value, json};

use crate::config::replace_file;
use crate::process::{Proc, executable, home, lock, on_path, on_stop_signal};

const START_TIMEOUT: Duration = Duration::from_secs(60);
const LOGIN_TIMEOUT: Duration = Duration::from_secs(600);
const ID_PREFIX: &str = "mcp-nap-";
// Claude Code asks for these right after tools/list when the server declares the capability.
const LISTS: [(&str, &str); 3] = [
    ("resources/list", "resources"),
    ("resources/templates/list", "resources"),
    ("prompts/list", "prompts"),
];
const CODE_SUFFIXES: [&str; 6] = [".js", ".mjs", ".cjs", ".ts", ".py", ".exe"];
const LOGIN_NOTE: &str = "mcp-nap: the OAuth login expired, so the sign-in page is now open in \
                          the browser. Click Allow there, then retry this call.";

/// One JSON-RPC message, or any object, with its values left as text. A 16 MB screenshot is
/// passed on without being built up in memory, and in the bytes the server chose.
type Object<'a> = BTreeMap<String, &'a RawValue>;

fn object(text: &str) -> Option<Object<'_>> {
    serde_json::from_str(text).ok()
}

fn string(raw: Option<&&RawValue>) -> Option<String> {
    serde_json::from_str(raw?.get()).ok()
}

/// The same id can come back spelled another way.
fn id_key(raw: &RawValue) -> String {
    serde_json::from_str::<Value>(raw.get()).map_or_else(|_| raw.get().into(), |id| id.to_string())
}

fn same_json(a: &str, b: &str) -> bool {
    let value = |text| serde_json::from_str::<Value>(text).ok();
    a == b || value(a).is_some_and(|a| Some(a) == value(b))
}

struct Server {
    proc: Proc,
    in_flight: Mutex<HashSet<String>>,
    ready: AtomicBool,
}

enum Internal {
    Reply { id: String, line: String },
    Exited { log_tail: String },
}

/// What the server said last time, as JSON text. A list keeps its whole reply, result or error.
struct Cache {
    initialize: String,
    tools: String,
    lists: BTreeMap<String, String>,
}

struct State {
    cache: Option<Cache>,
    server: Option<Arc<Server>>,
    // Every server not yet known to be gone, for close().
    servers: Vec<Arc<Server>>,
    /// Set by close(), so that nothing starts behind its back.
    closing: bool,
    client_init: Option<String>,
    log_level: Option<Value>,
    subscribed: Vec<String>,
    last_used: Instant,
    login: Option<Arc<Proc>>,
    login_url: Option<String>,
    login_opened: Option<Instant>,
}

struct Nap {
    cache_path: PathBuf,
    log_path: PathBuf,
    command: Vec<String>,
    program: PathBuf,
    idle: Duration,
    reauth: Option<String>,
    state: Mutex<State>,
}

/// Why a request did not reach a server, and whether it is still owed a reply. Whoever takes a
/// call out of in_flight answers it, and that can be pump(), when the server dies.
struct Failed {
    why: String,
    owed: bool,
}

pub fn run(name: &str, command: Vec<String>, idle: u64, reauth: Option<String>) -> Result<(), String> {
    let nap = Arc::new(Nap::new(name, command, idle, reauth));
    let stopped = nap.clone();
    on_stop_signal(move |signum| {
        stopped.close();
        std::process::exit(128 + signum);
    });
    // --idle 0 keeps a server that holds state, such as a browser, running once started.
    if idle > 0 {
        let nap = nap.clone();
        thread::spawn(move || nap.reap_idle());
    }
    let mut lines = BufReader::new(io::stdin());
    let mut buffer = Vec::new();
    while let Some(line) = next_line(&mut lines, &mut buffer) {
        if let Some(msg) = object(&line) {
            nap.handle(&line, &msg);
        }
    }
    nap.close();
    std::process::exit(0);
}

fn next_line(from: &mut impl BufRead, buffer: &mut Vec<u8>) -> Option<String> {
    buffer.clear();
    buffer.shrink_to(64 << 10);
    match from.read_until(b'\n', buffer) {
        Ok(0) | Err(_) => None,
        Ok(_) => Some(String::from_utf8_lossy(buffer).trim().to_owned()),
    }
}

fn send(line: &str) {
    let mut out = io::stdout().lock();
    // A client that is gone also closes stdin, and that ends the session.
    let _ = out.write_all(line.as_bytes()).and_then(|()| out.write_all(b"\n")).and_then(|()| out.flush());
}

fn reply(id: &str, body: &str) {
    send(&format!(r#"{{"jsonrpc":"2.0","id":{id},{body}}}"#));
}

fn reply_error(id: &str, code: i32, message: &str) {
    reply(id, &format!(r#""error":{}"#, json!({"code": code, "message": message})));
}

fn is_code(path: &str) -> bool {
    let file = Path::new(path);
    file.is_file() && (CODE_SUFFIXES.iter().any(|s| path.ends_with(s)) || executable(file))
}

fn read_cache(path: &Path, command: &[String]) -> Option<Cache> {
    let text = fs::read_to_string(path).ok()?;
    let written = fs::metadata(path).and_then(|m| m.modified()).ok()?;
    let saved = object(&text)?;
    // A cache from another command lists another server's tools, one older than a code file the
    // command runs predates the last build or upgrade, and one from 0.1.0 has no resource or
    // prompt lists. Up to 0.2.4 only the first page of tools was kept, with its cursor. Other
    // files in the command (--db-path, a log) may be written on every run, and counting them
    // would start the server on every connect.
    let rebuilt = |arg: &String| {
        is_code(arg) && fs::metadata(arg).and_then(|m| m.modified()).is_ok_and(|built| built > written)
    };
    if serde_json::from_str::<Vec<String>>(saved.get("command")?.get()).ok()? != command
        || object(saved.get("tools")?.get())?.contains_key("nextCursor")
        || command.iter().any(rebuilt)
    {
        return None;
    }
    let lists = object(saved.get("lists")?.get())?;
    Some(Cache {
        initialize: saved.get("initialize")?.get().into(),
        tools: saved.get("tools")?.get().into(),
        lists: lists.into_iter().map(|(method, raw)| (method, raw.get().into())).collect(),
    })
}

/// The "result" or "error" member of a saved list, ready to go in a reply.
fn members(object_text: &str) -> &str {
    object_text.trim().trim_start_matches('{').strip_suffix('}').unwrap_or_default()
}

impl Nap {
    fn new(name: &str, command: Vec<String>, idle: u64, reauth: Option<String>) -> Nap {
        let cache_home = std::env::var_os("XDG_CACHE_HOME").filter(|dir| !dir.is_empty());
        let folder = cache_home.map_or_else(|| home().join(".cache"), PathBuf::from).join("mcp-nap");
        let name = name.replace(['/', '\\', ':', '*', '?', '"', '<', '>', '|'], "_");
        let cache_path = folder.join(format!("{name}.json"));
        Nap {
            log_path: folder.join(format!("{name}.log")),
            // On Windows starting "npx" finds npx.exe but not npx.cmd.
            program: on_path(&command[0]).unwrap_or_else(|| PathBuf::from(&command[0])),
            idle: Duration::from_secs(idle),
            reauth,
            state: Mutex::new(State {
                cache: read_cache(&cache_path, &command),
                server: None,
                servers: Vec::new(),
                closing: false,
                client_init: None,
                log_level: None,
                subscribed: Vec::new(),
                last_used: Instant::now(),
                login: None,
                login_url: None,
                login_opened: None,
            }),
            cache_path,
            command,
        }
    }

    fn handle(self: &Arc<Self>, line: &str, msg: &Object) {
        let method = string(msg.get("method"));
        let id = msg.get("id").map(|raw| raw.get());
        let params_text = msg.get("params").map_or("{}", |raw| raw.get());
        let params = object(params_text).unwrap_or_default();
        let mut state = lock(&self.state);
        match method.as_deref() {
            Some("logging/setLevel") => {
                state.log_level = params.get("level").and_then(|v| serde_json::from_str(v.get()).ok());
            }
            Some(asks @ ("resources/subscribe" | "resources/unsubscribe")) => {
                if let Some(uri) = string(params.get("uri")) {
                    state.subscribed.retain(|known| *known != uri);
                    if asks == "resources/subscribe" {
                        state.subscribed.push(uri);
                    }
                }
            }
            // The server owes no reply to a cancelled call, so nothing else would clear it.
            Some("notifications/cancelled") => {
                if let (Some(server), Some(call)) = (&state.server, params.get("requestId")) {
                    lock(&server.in_flight).remove(&id_key(call));
                }
            }
            _ => {}
        }
        let asleep = state.server.is_none();
        let cache = state.cache.as_ref();
        let first_page = !params.contains_key("cursor");
        const DONE: &str = r#""result":{}"#;
        const UNKNOWN: &str = r#""error":{"code":-32601,"message":"Method not found"}"#;
        let answer: String = match (method.as_deref(), cache) {
            (Some("initialize"), _) => {
                let cached = cache.is_some();
                state.client_init = Some(params_text.into());
                drop(state);
                if let Some(id) = id {
                    self.initialize(id, cached);
                }
                return;
            }
            (Some("notifications/initialized"), _) => return,
            (Some("ping"), _) => DONE.into(),
            // A cursor asks for a later page, which only the server has.
            (Some("tools/list"), Some(cache)) if first_page => format!(r#""result":{}"#, cache.tools),
            (Some(method), Some(cache)) if first_page && cache.lists.contains_key(method) => {
                members(&cache.lists[method]).into()
            }
            // Clients send these on connect (Cursor subscribes, VS Code sets the log level), so
            // a sleeping server answers them as far as its cached capabilities say it can.
            (
                Some(
                    method @ ("logging/setLevel" | "resources/subscribe" | "resources/unsubscribe"
                    | "completion/complete"),
                ),
                Some(cache),
            ) if asleep => {
                let declared = capabilities(&cache.initialize);
                match method {
                    "logging/setLevel" if !declared["logging"].is_null() => DONE.into(),
                    // The cost: no completions until something wakes the server.
                    "completion/complete" if !declared["completions"].is_null() => {
                        r#""result":{"completion":{"values":[],"hasMore":false}}"#.into()
                    }
                    "resources/subscribe" | "resources/unsubscribe"
                        if declared["resources"]["subscribe"] == true =>
                    {
                        DONE.into()
                    }
                    _ => UNKNOWN.into(),
                }
            }
            // Notifications, and answers to a server that is no longer there to read them.
            _ if asleep && (id.is_none() || method.is_none()) => return,
            // Claude Code 2.1.285 probes with server/discover before initialize. Starting the
            // server now would send it initialize with null params, which it drops without a
            // reply, so answer as an initialize-only server and let the client fall back.
            _ if state.client_init.is_none() => UNKNOWN.into(),
            _ => {
                drop(state);
                let call = id.filter(|_| method.is_some());
                self.forward(line, call, msg.get("id").map(|raw| id_key(raw)));
                return;
            }
        };
        // Not under the lock: a client that stopped reading would block close() as well.
        drop(state);
        if let Some(id) = id {
            reply(id, &answer);
        }
    }

    fn initialize(self: &Arc<Self>, id: &str, cached: bool) {
        if !cached && let Err(failed) = self.start(None) {
            return reply_error(id, -32603, &format!("could not start MCP server: {}", failed.why));
        }
        let init = lock(&self.state).cache.as_ref().map(|cache| declaring_list_changed(&cache.initialize));
        if let Some(init) = init {
            reply(id, &format!(r#""result":{init}"#));
        }
    }

    fn forward(self: &Arc<Self>, line: &str, call: Option<&str>, key: Option<String>) {
        let key = key.filter(|_| call.is_some());
        let running = {
            let mut state = lock(&self.state);
            state.last_used = Instant::now();
            if let (Some(server), Some(key)) = (&state.server, &key) {
                lock(&server.in_flight).insert(key.clone());
            }
            state.server.clone()
        };
        let sent = match running {
            Some(server) => Ok(server),
            None => self.start(key.clone()),
        }
        .and_then(|server| {
            server.proc.write_line(line).map_err(|err| Failed {
                why: err.to_string(),
                owed: key.is_some_and(|key| lock(&server.in_flight).remove(&key)),
            })
        });
        if let (Err(Failed { why, owed: true }), Some(call)) = (sent, call) {
            reply_error(call, -32603, &format!("could not start MCP server: {why}"));
        }
    }

    fn open_log(&self) -> io::Result<(File, u64)> {
        let folder = self.log_path.parent().unwrap_or(Path::new("."));
        private_folder(folder)?;
        let mut options = OpenOptions::new();
        options.append(true).create(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
        }
        let log = options.open(&self.log_path)?;
        if log.metadata()?.len() > 1 << 20 {
            // Windows gives a file opened for append no right to truncate.
            OpenOptions::new().write(true).open(&self.log_path)?.set_len(0)?;
        }
        let end = log.metadata()?.len();
        Ok((log, end))
    }

    fn start(self: &Arc<Self>, call: Option<String>) -> Result<Arc<Server>, Failed> {
        let mut command = Command::new(&self.program);
        command.args(&self.command[1..]).stdin(Stdio::piped()).stdout(Stdio::piped());
        // Not the client's stderr: Claude Code sessions were seen with that pipe closed, and a
        // node server inherits it and dies of EPIPE on its first log line, mid tool call.
        let log_start = match self.open_log() {
            Ok((log, end)) => {
                command.stderr(log);
                end
            }
            Err(_) => {
                command.stderr(Stdio::null());
                u64::MAX
            }
        };
        // Its own channel and its own calls: the server before this one may still be exiting,
        // and what it leaves behind is never this one's.
        let (tell, told) = mpsc::channel();
        let (server, stdout, client_init) = {
            let mut state = lock(&self.state);
            if state.closing {
                return Err(Failed { why: "mcp-nap is stopping".into(), owed: true });
            }
            let (proc, stdout) = Proc::spawn(&mut command)
                .map_err(|err| Failed { why: format!("{}: {err}", self.command[0]), owed: true })?;
            let in_flight = Mutex::new(call.iter().cloned().collect());
            let server = Arc::new(Server { proc, in_flight, ready: AtomicBool::new(false) });
            state.server = Some(server.clone());
            state.servers.push(server.clone());
            (server, stdout, state.client_init.clone().unwrap_or_else(|| "{}".into()))
        };
        if let Some(stdout) = stdout {
            let (nap, server) = (self.clone(), server.clone());
            thread::spawn(move || nap.pump(&server, stdout, &tell, log_start));
        }
        match self.greet(&Asking { server: &server, told }, &client_init) {
            Ok((fresh, complete)) => {
                self.keep(fresh, complete);
                lock(&self.state).last_used = Instant::now();
                server.ready.store(true, Ordering::Release);
                Ok(server)
            }
            Err(why) => {
                // Taken back before the stop, or pump() answers it with less to say.
                let owed = call.is_none_or(|call| lock(&server.in_flight).remove(&call));
                self.forget(&server);
                self.stop(&server, Duration::ZERO);
                Err(Failed { why, owed })
            }
        }
    }

    /// Opens the session with a server that just started and reads its lists. False when it has
    /// tools and could not list them.
    fn greet(&self, server: &Asking, client_init: &str) -> Result<(Cache, bool), String> {
        let init = server.ask("initialize", client_init)?;
        let init = object(&init).unwrap_or_default();
        let Some(result) = init.get("result") else {
            return Err(format!("it refused initialize: {}", refusal(init.get("error"))));
        };
        server.tell(r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#)?;
        let declared = capabilities(result.get());
        // What the client asked of the server while it slept, or of an earlier copy.
        let (log_level, subscribed) = {
            let state = lock(&self.state);
            (state.log_level.clone(), state.subscribed.clone())
        };
        if let (Some(level), false) = (log_level, declared["logging"].is_null()) {
            server.ask("logging/setLevel", &json!({"level": level}).to_string())?;
        }
        if declared["resources"]["subscribe"] == true {
            for uri in subscribed {
                server.ask("resources/subscribe", &json!({"uri": uri}).to_string())?;
            }
        }
        let (tools, listed) = server.all_tools()?;
        let complete = listed || declared["tools"].is_null();
        let mut lists = BTreeMap::new();
        for (method, capability) in LISTS {
            if !declared[capability].is_null() {
                let answer = server.ask(method, "{}")?;
                let kept = object(&answer).unwrap_or_default();
                let kept: Object =
                    kept.into_iter().filter(|(key, _)| key == "result" || key == "error").collect();
                lists.insert(method.into(), serde_json::to_string(&kept).unwrap_or_default());
            }
        }
        Ok((Cache { initialize: result.get().into(), tools, lists }, complete))
    }

    /// Saves what the server said and tells the client which lists it should fetch again. When
    /// it could not list its tools, what it said last time stands: an empty list, once saved,
    /// would leave the client nothing to call and so nothing to start the server with.
    fn keep(&self, fresh: Cache, complete: bool) {
        if !complete {
            lock(&self.state).cache.get_or_insert(fresh);
            return;
        }
        let quoted: Vec<String> =
            fresh.lists.iter().map(|(method, body)| format!("{}:{body}", json!(method))).collect();
        let text = format!(
            r#"{{"command":{},"initialize":{},"tools":{},"lists":{{{}}}}}"#,
            json!(self.command), fresh.initialize, fresh.tools, quoted.join(",")
        );
        // The command can carry a token. Without a place to save, the next session asks again.
        let folder = self.cache_path.parent().unwrap_or(Path::new("."));
        let _ = private_folder(folder).and_then(|()| replace_file(&self.cache_path, &text, Some(0o600)));
        let mut changed = Vec::new();
        if let Some(served) = &lock(&self.state).cache {
            if !same_json(&served.tools, &fresh.tools) {
                changed.push("tools");
            }
            for (method, capability) in LISTS {
                let same = match (served.lists.get(method), fresh.lists.get(method)) {
                    (Some(old), Some(new)) => same_json(old, new),
                    (old, new) => old.is_none() && new.is_none(),
                };
                if !same && !changed.contains(&capability) {
                    changed.push(capability);
                }
            }
        }
        lock(&self.state).cache = Some(fresh);
        for list in changed {
            send(&format!(r#"{{"jsonrpc":"2.0","method":"notifications/{list}/list_changed"}}"#));
        }
    }

    /// Passes on what the server says until it closes its end.
    fn pump(self: &Arc<Self>, server: &Arc<Server>, stdout: ChildStdout, tell: &Sender<Internal>, log_start: u64) {
        let mut lines = BufReader::new(stdout);
        let mut buffer = Vec::new();
        while let Some(line) = next_line(&mut lines, &mut buffer) {
            let Some(msg) = object(&line) else { continue };
            if msg.contains_key("method") {
                send(&line);
                continue;
            }
            if let Some(id) = string(msg.get("id")).filter(|id| id.starts_with(ID_PREFIX)) {
                drop(msg);
                let _ = tell.send(Internal::Reply { id, line });
                continue;
            }
            if let Some(id) = msg.get("id") {
                let mut state = lock(&self.state);
                state.last_used = Instant::now();
                lock(&server.in_flight).remove(&id_key(id));
            }
            match self.expired_login(&line, &msg) {
                Some(noted) => {
                    self.start_login();
                    send(&noted);
                }
                None => send(&line),
            }
        }
        let log_tail = self.log_tail(log_start);
        let _ = tell.send(Internal::Exited { log_tail: log_tail.clone() });
        // First, so that the next request starts a new server instead of writing to this one.
        let died = self.forget(server);
        // The server died with requests outstanding; fail them rather than hang the session.
        let orphans: Vec<String> = lock(&server.in_flight).drain().collect();
        for id in orphans {
            reply_error(&id, -32603, &format!("MCP server exited{log_tail}"));
        }
        if died {
            // Whatever it started may have outlived it.
            self.stop(server, Duration::from_secs(5));
        }
    }

    /// True when this was the server in use.
    fn forget(&self, server: &Arc<Server>) -> bool {
        let mut state = lock(&self.state);
        let current = state.server.as_ref().is_some_and(|known| Arc::ptr_eq(known, server));
        if current {
            state.server = None;
        }
        current
    }

    fn stop(&self, server: &Arc<Server>, grace: Duration) {
        server.proc.stop(grace);
        lock(&self.state).servers.retain(|known| !Arc::ptr_eq(known, server));
    }

    fn close(&self) {
        let (servers, login) = {
            let mut state = lock(&self.state);
            state.closing = true;
            (state.servers.clone(), state.login.clone())
        };
        // Clients give a server about two seconds to go before they kill it.
        for server in servers {
            self.stop(&server, Duration::from_secs(1));
        }
        if let Some(login) = login {
            login.kill();
        }
    }

    fn reap_idle(&self) {
        loop {
            thread::sleep(self.idle.min(Duration::from_secs(15)));
            let idle_server = {
                let mut state = lock(&self.state);
                let quiet = state.last_used.elapsed() > self.idle;
                let idle = state.server.as_ref().is_some_and(|server| {
                    quiet && server.ready.load(Ordering::Acquire) && lock(&server.in_flight).is_empty()
                });
                if idle { state.server.take() } else { None }
            };
            if let Some(server) = idle_server {
                self.stop(&server, Duration::from_secs(5));
            }
        }
    }

    /// The last lines logged since start, as a suffix for an error message.
    fn log_tail(&self, start: u64) -> String {
        let read = || -> io::Result<Vec<u8>> {
            let mut log = File::open(&self.log_path)?;
            let size = log.metadata()?.len();
            log.seek(SeekFrom::Start(start.max(size.saturating_sub(8192))))?;
            let mut tail = Vec::new();
            log.take(8192).read_to_end(&mut tail)?;
            Ok(tail)
        };
        if start == u64::MAX {
            return String::new();
        }
        let tail = read().unwrap_or_default();
        let tail = String::from_utf8_lossy(&tail);
        // Node prints the cause above its stack frames, which would fill the tail.
        let telling = |line: &&str| {
            !line.starts_with("at ") && line.contains(|c: char| c.is_alphanumeric() || c == '_')
        };
        let lines: Vec<&str> = tail.lines().map(str::trim).filter(telling).collect();
        if lines.is_empty() {
            return String::new();
        }
        format!(": {}", lines[lines.len().saturating_sub(5)..].join("\n"))
    }

    /// A failed reply that says invalid_grant, with a note on what to do. Only failures count:
    /// reading a doc that mentions invalid_grant is fine.
    fn expired_login(&self, line: &str, msg: &Object) -> Option<String> {
        self.reauth.as_ref()?;
        if !line.contains("invalid_grant") {
            return None;
        }
        let mut reply: Value = serde_json::from_str(line).ok()?;
        if msg.contains_key("error") {
            let message = reply["error"]["message"].as_str().unwrap_or_default();
            reply["error"]["message"] = format!("{message}. {LOGIN_NOTE}").into();
        } else if reply["result"]["isError"] == true {
            let note = json!({"type": "text", "text": LOGIN_NOTE});
            match reply["result"]["content"].as_array_mut() {
                Some(content) => content.push(note),
                None => reply["result"]["content"] = json!([note]),
            }
        } else {
            return None;
        }
        Some(reply.to_string())
    }

    fn start_login(self: &Arc<Self>) {
        let Some(argument) = &self.reauth else { return };
        let mut state = lock(&self.state);
        if state.closing {
            return;
        }
        if state.login.as_ref().is_some_and(|login| !login.exited()) {
            // Parallel calls fail together; one tab is enough, but reopen a closed one.
            let lately = state.login_opened.is_some_and(|at| at.elapsed() < Duration::from_secs(30));
            if let Some(url) = state.login_url.clone().filter(|_| !lately) {
                state.login_opened = Some(Instant::now());
                drop(state);
                open_in_browser(&url);
            }
            return;
        }
        state.login_url = None;
        let spawned = io::pipe().and_then(|(output, input)| {
            let mut command = Command::new(&self.program);
            command.args(&self.command[1..]).arg(argument).stdin(Stdio::null());
            command.stdout(input.try_clone()?).stderr(input);
            Ok((Proc::spawn(&mut command)?.0, output))
        });
        let Ok((login, output)) = spawned else { return };
        let login = Arc::new(login);
        state.login = Some(login.clone());
        drop(state);
        let timed = login.clone();
        // Unanswered after 10 minutes: free the callback port so a later failure can retry.
        thread::spawn(move || {
            if !timed.gone(LOGIN_TIMEOUT) {
                timed.kill();
            }
        });
        let nap = self.clone();
        thread::spawn(move || nap.watch_login(&login, output));
    }

    fn watch_login(&self, login: &Proc, output: io::PipeReader) {
        let mut lines = BufReader::new(output);
        let mut buffer = Vec::new();
        while let Some(line) = next_line(&mut lines, &mut buffer) {
            let url = line.find("https://").and_then(|at| line[at..].split_whitespace().next());
            let Some(url) = url.filter(|url| url.len() > "https://".len()) else { continue };
            {
                let mut state = lock(&self.state);
                if state.login_url.is_some() {
                    continue;
                }
                state.login_url = Some(url.into());
                state.login_opened = Some(Instant::now());
            }
            open_in_browser(url);
        }
        if !login.wait().is_some_and(|status| status.success()) {
            return;
        }
        // The running server still holds the dead token; the next call starts a fresh one.
        let server = lock(&self.state).server.take();
        if let Some(server) = server {
            self.stop(&server, Duration::from_secs(5));
        }
    }
}

/// A server that is starting, and the replies to what mcp-nap itself asks of it.
struct Asking<'a> {
    server: &'a Server,
    told: Receiver<Internal>,
}

impl Asking<'_> {
    fn tell(&self, line: &str) -> Result<(), String> {
        self.server.proc.write_line(line).map_err(|err| match self.told.recv_timeout(START_TIMEOUT) {
            // It is gone, and what it logged says more than a broken pipe does.
            Ok(Internal::Exited { log_tail }) => format!("server exited during startup{log_tail}"),
            _ => err.to_string(),
        })
    }

    fn ask(&self, method: &str, params: &str) -> Result<String, String> {
        let wanted = format!("{ID_PREFIX}{method}");
        self.tell(&format!(
            r#"{{"jsonrpc":"2.0","id":"{wanted}","method":"{method}","params":{params}}}"#
        ))?;
        let deadline = Instant::now() + START_TIMEOUT;
        loop {
            match self.told.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
                Ok(Internal::Reply { id, line }) if id == wanted => return Ok(line),
                Ok(Internal::Reply { .. }) => {}
                Ok(Internal::Exited { log_tail }) => {
                    return Err(format!("server exited during startup{log_tail}"));
                }
                Err(RecvTimeoutError::Timeout) => {
                    return Err(format!("no answer to {method} within {} seconds", START_TIMEOUT.as_secs()));
                }
                Err(RecvTimeoutError::Disconnected) => return Err("server exited during startup".into()),
            }
        }
    }

    /// The whole tool list in one page, and whether that is all of it. A server without tools may
    /// answer with an error.
    fn all_tools(&self) -> Result<(String, bool), String> {
        let mut tools: Vec<Box<RawValue>> = Vec::new();
        let mut seen = HashSet::new();
        let mut params = "{}".to_owned();
        let whole = loop {
            let answer = self.ask("tools/list", &params)?;
            let answer = object(&answer).unwrap_or_default();
            let Some(page) = answer.get("result") else { break false };
            let mut fields = object(page.get()).unwrap_or_default();
            let cursor = fields.remove("nextCursor").filter(|c| c.get() != "null").map(|c| c.get().to_owned());
            if cursor.is_none() && tools.is_empty() && fields.contains_key("tools") {
                return Ok((page.get().into(), true));
            }
            let listed = fields.get("tools").map(|raw| serde_json::from_str(raw.get()));
            tools.append(&mut listed.and_then(Result::ok).unwrap_or_default());
            match cursor {
                Some(cursor) if seen.insert(cursor.clone()) => params = format!(r#"{{"cursor":{cursor}}}"#),
                _ => break true,
            }
        };
        let tools = serde_json::to_string(&tools).unwrap_or_else(|_| "[]".into());
        Ok((format!(r#"{{"tools":{tools}}}"#), whole))
    }
}

fn capabilities(initialize: &str) -> Value {
    serde_json::from_str::<Value>(initialize).map_or(Value::Null, |mut init| init["capabilities"].take())
}

/// Claude Code only listens for list_changed from servers that declare it.
fn declaring_list_changed(initialize: &str) -> String {
    let Ok(mut init) = serde_json::from_str::<Value>(initialize) else { return initialize.into() };
    if !init["capabilities"].is_object() {
        init["capabilities"] = json!({});
    }
    for capability in ["tools", "resources", "prompts"] {
        let declared = &mut init["capabilities"];
        if capability == "tools" || !declared[capability].is_null() {
            if !declared[capability].is_object() {
                declared[capability] = json!({});
            }
            declared[capability]["listChanged"] = true.into();
        }
    }
    init.to_string()
}

fn refusal(error: Option<&&RawValue>) -> String {
    let error: Value = error.and_then(|raw| serde_json::from_str(raw.get()).ok()).unwrap_or_default();
    let message = error["message"].as_str().unwrap_or("no reason given");
    let versions: Vec<&str> =
        error["data"]["supported"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
    if versions.is_empty() {
        return message.into();
    }
    format!(
        "{message}. It speaks MCP {}, which mcp-nap cannot put to sleep yet; `mcp-nap unwrap` puts \
         the server back as it was",
        versions.join(", ")
    )
}

/// 0.1.x left this folder readable by others.
fn private_folder(folder: &Path) -> io::Result<()> {
    fs::create_dir_all(folder)?;
    #[cfg(unix)]
    fs::set_permissions(folder, std::os::unix::fs::PermissionsExt::from_mode(0o700))?;
    Ok(())
}

fn open_in_browser(url: &str) {
    let (opener, first): (&str, &[&str]) = if cfg!(target_os = "macos") {
        ("open", &[])
    } else if cfg!(windows) {
        ("rundll32", &["url.dll,FileProtocolHandler"])
    } else {
        ("xdg-open", &[])
    };
    // stdout is the MCP channel, so the opener must not write to it.
    let _ = Command::new(opener)
        .args(first)
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
}
