//! Edits the clients' configs so their servers run through mcp-nap, and puts them back.

use std::collections::BTreeMap;
use std::fs;
use std::io::{self, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde::Serialize;
use serde_json::ser::{PrettyFormatter, Serializer};
use serde_json::value::RawValue;
use serde_json::{Map, Value, json};

use crate::doctor::{printable, split, stem};
use crate::look;
use crate::process::{find, home, on_path};
use crate::{option, seconds};

type Entry = Map<String, Value>;

pub struct Client {
    name: Option<&'static str>,
    pub title: &'static str,
    key: &'static str,
    pub restart: &'static str,
}

pub const CLAUDE: Client = Client {
    name: None,
    title: "Claude Code",
    key: "mcpServers",
    restart: "Restart open Claude Code sessions to pick this up.",
};
// Clients whose config mcp-nap edits itself.
// Cursor 3.29 starts a new copy of an edited server at once but leaves the old copy, and the one
// a second window runs, on the old command until a toggle or quit.
pub const CURSOR: Client = Client {
    name: Some("cursor"),
    title: "Cursor",
    key: "mcpServers",
    restart: "Cursor starts the new command by itself, but copies already running keep the old one: \
              toggle each changed server off and on in Cursor Settings > Tools & MCP, or quit and \
              reopen Cursor.",
};
// VS Code 1.129 chat reads the default profile's mcp.json, not ~/.copilot/mcp-config.json. In
// 1.146 the Copilot agent host behind chat sees an edit on the next message, drops the session
// and starts every server again on the new command.
pub const VSCODE: Client = Client {
    name: Some("vscode"),
    title: "VS Code",
    key: "servers",
    restart: "VS Code picks up the new command in each chat the next time you send a message in \
              it, or quit and reopen VS Code.",
};

fn set(variable: &str) -> Option<PathBuf> {
    std::env::var_os(variable).filter(|v| !v.is_empty()).map(PathBuf::from)
}

impl Client {
    pub fn path(&self) -> PathBuf {
        match self.name {
            None => set("CLAUDE_CONFIG_DIR").unwrap_or_else(home).join(".claude.json"),
            Some("cursor") => home().join(".cursor").join("mcp.json"),
            Some(_) => {
                let folder = if cfg!(target_os = "macos") {
                    home().join("Library").join("Application Support")
                } else if cfg!(windows) {
                    set("APPDATA").unwrap_or_else(|| home().join("AppData").join("Roaming"))
                } else {
                    set("XDG_CONFIG_HOME").unwrap_or_else(|| home().join(".config"))
                };
                folder.join("Code").join("User").join("mcp.json")
            }
        }
    }

    fn option(&self) -> Vec<String> {
        self.name.map_or(Vec::new(), |name| vec!["--client".into(), name.into()])
    }
}

/// println! panics when the reader is gone, as in `mcp-nap setup | head -1`.
pub fn say(line: &str) {
    let _ = writeln!(io::stdout(), "{line}");
}

/// A client's config file, whole, and as it was written.
pub struct Config {
    path: PathBuf,
    pub text: String,
    whole: Entry,
    pub servers: Entry,
}

pub fn load(client: &Client) -> Result<Config, String> {
    let path = client.path();
    let text = fs::read_to_string(&path).map_err(|err| match (err.kind(), client.name) {
        (io::ErrorKind::NotFound, None) => format!("no Claude Code config at {}", path.display()),
        (io::ErrorKind::NotFound, Some(name)) => format!("no {name} config at {}", path.display()),
        _ => format!("could not read {}: {err}", path.display()),
    })?;
    let unreadable = |err| not_plain_json(&path, err);
    let (whole, servers) = if client.name.is_none() {
        // Claude Code keeps prompts in this file, and one cut off inside an emoji is JSON that
        // serde_json refuses. Its own CLI does the writing, so only the servers are read.
        let whole: BTreeMap<String, &RawValue> = serde_json::from_str(&text).map_err(unreadable)?;
        let servers = whole.get(client.key).map(|raw| serde_json::from_str(raw.get()));
        (Map::new(), servers.transpose().map_err(unreadable)?.unwrap_or(Value::Null))
    } else {
        let whole = json_object(&path, &text)?;
        let servers = whole.get(client.key).cloned().unwrap_or(Value::Null);
        (whole, servers)
    };
    let Value::Object(servers) = servers else {
        return Ok(Config { path, text, whole, servers: Map::new() });
    };
    Ok(Config { path, text, whole, servers })
}

fn not_plain_json(path: &Path, err: serde_json::Error) -> String {
    format!(
        "left {} as it is: not plain JSON, and any comments or trailing commas would be lost \
         on the way back out ({err})",
        path.display()
    )
}

fn json_object(path: &Path, text: &str) -> Result<Entry, String> {
    match serde_json::from_str(text).map_err(|err| not_plain_json(path, err))? {
        Value::Object(whole) => Ok(whole),
        _ => Err(format!("left {} as it is: not a JSON object", path.display())),
    }
}

/// The command and arguments of a stdio server, None for any other kind.
pub fn stdio_words(entry: &Value) -> Option<Vec<String>> {
    if entry.get("type").is_some_and(|kind| kind != "stdio") {
        return None;
    }
    let mut words = vec![entry.get("command")?.as_str()?.to_owned()];
    if let Some(args) = entry.get("args") {
        for arg in args.as_array()? {
            words.push(arg.as_str()?.to_owned());
        }
    }
    Some(words)
}

/// Which wrapper runs a server (mcp-nap or mcp-lazy) and the words of the server's own command.
pub fn runner(words: &[String]) -> Option<(&'static str, &[String])> {
    // python3 mcp_nap.py, uvx mcp-nap@0.1.0 and a bare mcp-nap all name it in the first two.
    for (i, word) in words.iter().take(2).enumerate() {
        let file = word.rsplit(['/', '\\']).next().unwrap_or_default();
        let stem = file.split('@').next().unwrap_or_default().replace('_', "-");
        let stem = stem.strip_suffix(".py").or(stem.strip_suffix(".exe")).unwrap_or(&stem);
        let Some(tool) = ["mcp-nap", "mcp-lazy"].into_iter().find(|tool| *tool == stem) else { continue };
        if let Some(at) = words[i + 1..].iter().position(|word| word == "--") {
            return Some((tool, &words[i + at + 2..])).filter(|(_, own)| !own.is_empty());
        }
    }
    None
}

fn is_wrapped(entry: &Value) -> bool {
    stdio_words(entry).is_some_and(|words| runner(&words).is_some())
}

/// Stopped after a quiet spell, these would lose the page they have open.
fn holds_browser(words: &[String]) -> bool {
    let words = words.join(" ").to_lowercase();
    ["playwright", "puppeteer", "selenium", "chrome", "browser"].iter().any(|b| words.contains(b))
}

/// uvx runs a copy in uv's cache, which is gone after the next `uv cache clean`.
fn in_uv_cache(path: &Path) -> bool {
    path.components().any(|part| part.as_os_str().to_string_lossy().starts_with("archive-v"))
}

fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// How a config should start mcp-nap: the path it was started by, not the one that is a link
/// to, since an upgrade may move that.
fn own_command() -> Vec<String> {
    let started_as = std::env::args_os().next().map(PathBuf::from).unwrap_or_default();
    let named = if started_as.components().count() > 1 {
        std::path::absolute(&started_as).ok()
    } else {
        on_path(&text(&started_as))
    };
    let own = named.filter(|path| path.is_file()).or_else(|| std::env::current_exe().ok()).unwrap_or(started_as);
    if in_uv_cache(&own) {
        return vec![on_path("uvx").map_or("uvx".into(), |uvx| text(&uvx)), "mcp-nap".into()];
    }
    vec![text(&own)]
}

fn wrap_entry(name: &str, entry: &Entry, words: &[String], idle: Option<u64>) -> Value {
    let mut nap = own_command();
    let command = nap.remove(0);
    nap.push(name.into());
    if let Some(idle) = idle {
        nap.extend(["--idle".into(), idle.to_string()]);
    }
    nap.push("--".into());
    nap.extend_from_slice(words);
    let mut wrapped = Map::new();
    for (key, value) in entry {
        if key == "command" {
            wrapped.insert("command".into(), command.clone().into());
            wrapped.insert("args".into(), nap.clone().into());
        } else if key != "args" {
            wrapped.insert(key.clone(), value.clone());
        }
    }
    wrapped.into()
}

fn unwrap_entry(entry: &Entry, own: &[String], backups: &[Value]) -> Value {
    let mut unwrapped = entry.clone();
    unwrapped.insert("command".into(), own[0].clone().into());
    unwrapped.insert("args".into(), own[1..].into());
    // wrap adds args to a server that had none; only a backup knows it was missing.
    if own.len() == 1 && backups.iter().any(|b| b["command"] == *own[0] && b.get("args").is_none()) {
        unwrapped.shift_remove("args");
    }
    unwrapped.into()
}

/// The servers in each backup, newest first.
fn saved_servers(path: &Path, key: &str) -> Vec<Entry> {
    let prefix = format!("{}.mcp-nap-", path.file_name().unwrap_or_default().to_string_lossy());
    let folder = fs::read_dir(path.parent().unwrap_or(Path::new("."))).into_iter().flatten().flatten();
    let mut backups: Vec<PathBuf> = folder
        .filter(|file| file.file_name().to_string_lossy().starts_with(&prefix))
        .map(|file| file.path())
        .collect();
    backups.sort();
    let servers = |backup: &PathBuf| {
        let text = fs::read_to_string(backup).ok()?;
        let saved: BTreeMap<String, &RawValue> = serde_json::from_str(&text).ok()?;
        serde_json::from_str(saved.get(key)?.get()).ok()
    };
    backups.iter().rev().filter_map(servers).collect()
}

/// The new entry of every server that wrap or unwrap would change, and why it would leave the
/// others alone.
pub struct Choice {
    pub changed: Vec<(String, Value)>,
    left: Vec<(String, String)>,
    browsers: Vec<String>,
}

pub fn choose(command: &str, client: &Client, config: &Config, names: &[String], idle: Option<u64>) -> Choice {
    let mut choice = Choice { changed: Vec::new(), left: Vec::new(), browsers: Vec::new() };
    let wraps = command == "wrap";
    let all: Vec<String>;
    let wanted = if names.is_empty() {
        all = config.servers.keys().cloned().collect();
        &all
    } else {
        names
    };
    for name in wanted {
        let mut leave = |why: String| choice.left.push((name.clone(), why));
        let value = &config.servers[name];
        let (Some(words), Some(entry)) = (stdio_words(value), value.as_object()) else {
            let kind = value.get("type").and_then(Value::as_str).unwrap_or("url");
            leave(format!("{kind} server"));
            continue;
        };
        if wraps && entry.get("sandboxEnabled").is_some_and(|on| on == true) {
            // VS Code's sandbox lets a server write only its allowWrite paths, ~/.npm and its
            // cwd, so mcp-nap inside it could not write its cache.
            leave("sandboxed, and the sandbox would not let mcp-nap write its cache".into());
            continue;
        }
        match runner(&words) {
            Some((tool, _)) if wraps => leave(format!("already runs through {tool}")),
            None if wraps => {
                let browser = idle.is_none() && holds_browser(&words);
                if browser {
                    choice.browsers.push(name.clone());
                }
                let idle = if browser { Some(0) } else { idle };
                choice.changed.push((name.clone(), wrap_entry(name, entry, &words, idle)));
            }
            Some(("mcp-nap", own)) => {
                let saved = saved_servers(&config.path, client.key);
                let backups: Vec<Value> = saved.into_iter().filter_map(|mut servers| servers.remove(name)).collect();
                choice.changed.push((name.clone(), unwrap_entry(entry, own, &backups)));
            }
            _ if !names.is_empty() => leave("not run by mcp-nap".into()),
            _ => {}
        }
    }
    choice
}

pub fn rewrite(command: &str, mut args: Vec<String>) -> Result<(), String> {
    let idle = seconds(&mut args)?;
    let client = match option(&mut args, "--client")?.as_deref() {
        None => CLAUDE,
        Some("cursor") => CURSOR,
        Some("vscode") => VSCODE,
        Some(_) => return Err("--client takes cursor or vscode".into()),
    };
    let dry_run = args.iter().any(|arg| arg == "--dry-run");
    args.retain(|arg| arg != "--dry-run");
    refuse_options(command, &args)?;
    let config = load(&client)?;
    let missing: Vec<&str> =
        args.iter().filter(|name| !config.servers.contains_key(*name)).map(String::as_str).collect();
    if !missing.is_empty() {
        let place = match client.name {
            None => "user-scoped MCP server".into(),
            Some(_) => format!("MCP server in {}", config.path.display()),
        };
        return Err(format!("no {place} named {}", missing.join(", ")));
    }
    let choice = choose(command, &client, &config, &args, idle);
    for (name, why) in &choice.left {
        say(&format!("left {name} alone: {why}"));
    }
    if choice.changed.is_empty() {
        say(&format!("nothing to {command}"));
        return Ok(());
    }
    let changed = choice.changed.iter().map(|(name, _)| name.as_str()).collect::<Vec<_>>().join(", ");
    if dry_run {
        say(&format!("would {command}: {changed}"));
        return Ok(());
    }
    let claude = on_path("claude");
    if client.name.is_none() && claude.is_none() {
        return Err("no `claude` on PATH; it edits the config so live sessions don't clobber it".into());
    }
    let backup = back_up(&config.path)?;
    let mut notes = Vec::new();
    if !choice.browsers.is_empty() {
        notes.push(format!(
            "{}: holds a browser, so it stays on after its first call (--idle 0)",
            choice.browsers.join(", ")
        ));
    }
    match claude.filter(|_| client.name.is_none()) {
        Some(claude) => notes.extend(edit_through_claude(&claude, &config, &choice, &backup)?),
        None => notes.extend(edit_file(&client, config, choice)?),
    }
    say(&format!("{command}ped: {changed}"));
    notes.iter().for_each(|note| say(note));
    say(client.restart);
    Ok(())
}

fn edit_file(client: &Client, config: Config, choice: Choice) -> Result<Option<String>, String> {
    let Config { path, text, mut whole, mut servers } = config;
    let layout = Layout::of(&text, &whole);
    for (name, entry) in choice.changed {
        servers.insert(name, entry);
    }
    whole.insert(client.key.into(), servers.into());
    save(&path, &layout, &whole, None)
}

/// Writes a config back. The note is for one that could not keep its layout.
fn save(path: &Path, layout: &Layout, whole: &Entry, mode: Option<u32>) -> Result<Option<String>, String> {
    replace_file(path, &layout.write(whole), mode)
        .map_err(|err| format!("could not write {}: {err}", path.display()))?;
    Ok((!layout.exact).then(|| {
        format!("note: {} was laid out by hand, so it was reformatted; the backup has it as it was.", path.display())
    }))
}

/// remove + add-json moves a server to the end, so re-adding every stdio server from the first
/// change on keeps the order. http and sse servers are never removed: remove also deletes their
/// OAuth tokens.
fn edit_through_claude(claude: &Path, config: &Config, choice: &Choice, backup: &Path) -> Result<Option<String>, String> {
    let mcp = |args: &[&str]| -> Result<(), String> {
        let done = Command::new(claude)
            .args(["mcp", args[0], "-s", "user"])
            .args(&args[1..])
            .stdin(Stdio::null())
            .output()
            .map_err(|err| format!("could not run {}: {err}", claude.display()))?;
        if done.status.success() {
            return Ok(());
        }
        let said = if done.stderr.is_empty() { done.stdout } else { done.stderr };
        Err(String::from_utf8_lossy(&said).trim().to_owned())
    };
    let changed = |name: &str| choice.changed.iter().find(|(known, _)| known == name).map(|(_, new)| new);
    let from_first = config.servers.iter().skip_while(|(name, _)| changed(name).is_none());
    let mut passed = Vec::new();
    let mut first = "";
    for (name, old) in from_first {
        if first.is_empty() {
            first = name;
        }
        if stdio_words(old).is_none() {
            passed.push(name.as_str());
            continue;
        }
        let new = changed(name).unwrap_or(old);
        mcp(&["remove", name])?;
        if let Err(err) = mcp(&["add-json", name, &new.to_string()]) {
            let restored = mcp(&["add-json", name, &old.to_string()]);
            let outcome = if restored.is_ok() { "put the old entry back" } else { "and the old entry is gone" };
            return Err(format!(
                "claude mcp add-json {name} failed, {outcome}: {err}\nThe file before this run is {}",
                backup.display()
            ));
        }
    }
    Ok((!passed.is_empty()).then(|| {
        format!(
            "note: the servers after {first} in {} changed order, because {} cannot be removed and \
             re-added without losing its login. The order does not change how Claude Code runs them.",
            config.path.display(),
            passed.join(", ")
        )
    }))
}

fn refuse_options(command: &str, args: &[String]) -> Result<(), String> {
    match args.iter().find(|arg| arg.starts_with('-')) {
        Some(unknown) => Err(format!("{command} has no option {unknown}")),
        None => Ok(()),
    }
}

/// How a config was written, so that it goes back the same way.
struct Layout {
    indent: String,
    escaped: bool,
    crlf: bool,
    last_newline: bool,
    /// Whether writing it like this gives back the file as it was.
    exact: bool,
}

impl Layout {
    fn of(text: &str, whole: &Entry) -> Layout {
        let last_newline = text.ends_with('\n');
        let mut layout =
            Layout { indent: String::new(), escaped: false, crlf: text.contains("\r\n"), last_newline, exact: true };
        for indent in ["  ", "    ", "\t"] {
            for escaped in [false, true] {
                layout = Layout { indent: indent.into(), escaped, ..layout };
                if layout.write(whole) == text {
                    return layout;
                }
            }
        }
        let first = text.lines().find_map(|line| {
            let indent = &line[..line.len() - line.trim_start_matches([' ', '\t']).len()];
            (!indent.is_empty() && indent.len() < line.trim_end().len()).then_some(indent)
        });
        let indent = match first {
            Some(tabs) if tabs.starts_with('\t') => "\t".into(),
            Some(spaces) => " ".repeat(spaces.len()),
            None => "  ".into(),
        };
        Layout { indent, escaped: false, exact: false, ..layout }
    }

    fn write(&self, whole: &Entry) -> String {
        let mut out = Vec::new();
        let formatter = PrettyFormatter::with_indent(self.indent.as_bytes());
        // Writing a JSON value to memory cannot fail.
        let _ = whole.serialize(&mut Serializer::with_formatter(&mut out, formatter));
        let mut text = String::from_utf8_lossy(&out).into_owned();
        if self.escaped {
            text = escape_non_ascii(&text);
        }
        if self.last_newline {
            text.push('\n');
        }
        if self.crlf { text.replace('\n', "\r\n") } else { text }
    }
}

fn escape_non_ascii(json: &str) -> String {
    let mut escaped = String::with_capacity(json.len());
    for c in json.chars() {
        if c.is_ascii() && c != '\x7f' {
            escaped.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                escaped.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    escaped
}

/// Two runs inside one second get the same stamp; the first backup may be the only copy of the
/// file as it was, and unwrap reads it.
fn back_up(path: &Path) -> Result<PathBuf, String> {
    let stamp = format!("{}.mcp-nap-{}", path.display(), local_time());
    let mut backup = PathBuf::from(&stamp);
    let mut tries = 1;
    while backup.symlink_metadata().is_ok() {
        tries += 1;
        backup = PathBuf::from(format!("{stamp}-{tries}"));
    }
    fs::copy(path, &backup).map_err(|err| format!("could not back up {}: {err}", path.display()))?;
    say(&format!("backup: {}", backup.display()));
    Ok(backup)
}

/// 20261224-101500, by the clock on the wall.
#[cfg(unix)]
fn local_time() -> String {
    let mut parts: libc::tm = unsafe { std::mem::zeroed() };
    unsafe {
        let now = libc::time(std::ptr::null_mut());
        libc::localtime_r(&now, &mut parts);
    }
    format!(
        "{:04}{:02}{:02}-{:02}{:02}{:02}",
        parts.tm_year + 1900, parts.tm_mon + 1, parts.tm_mday, parts.tm_hour, parts.tm_min, parts.tm_sec
    )
}

#[cfg(windows)]
fn local_time() -> String {
    // SYSTEMTIME: year, month, day of the week, day, hour, minute, second, milliseconds.
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetLocalTime(time: *mut [u16; 8]);
    }
    let mut time = [0u16; 8];
    unsafe { GetLocalTime(&mut time) };
    let [year, month, _, day, hour, minute, second, _] = time;
    format!("{year:04}{month:02}{day:02}-{hour:02}{minute:02}{second:02}")
}

/// Writes text to a new file and moves it over path, so no reader sees half of it. mode None
/// keeps the one the file has.
pub fn replace_file(path: &Path, text: &str, mode: Option<u32>) -> io::Result<()> {
    // Replacing a symlink would cut it loose from the dotfiles repo it points into.
    let path = fs::canonicalize(path).unwrap_or_else(|_| path.into());
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    // A fresh name, opened 0600 and only if nothing is there, so the text, tokens and all, is
    // never readable by others and a link planted there is never written through. Not
    // path + ".mcp-nap-...": saved_servers reads every file named like that.
    let (tmp, mut file) = (0u32..)
        .find_map(|n| {
            let nanos = std::time::UNIX_EPOCH.elapsed().map_or(0, |t| t.subsec_nanos());
            let tmp = path.with_file_name(format!("{name}.{}-{nanos}-{n}.tmp", std::process::id()));
            let mut options = fs::OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
            match options.open(&tmp) {
                Err(err) if err.kind() == io::ErrorKind::AlreadyExists && n < 100 => None,
                opened => Some(opened.map(|file| (tmp, file))),
            }
        })
        .unwrap_or_else(|| Err(io::Error::other("no free name for a temporary file")))?;
    let written = (|| {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = match mode {
                Some(mode) => mode,
                None => fs::metadata(&path)?.permissions().mode(),
            };
            file.set_permissions(fs::Permissions::from_mode(mode))?;
        }
        #[cfg(windows)]
        let _ = mode;
        file.write_all(text.as_bytes())?;
        drop(file);
        fs::rename(&tmp, &path)
    })();
    if written.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    written
}

/// Claude Code's settings.json, where the hook that runs remind goes.
struct Settings {
    path: PathBuf,
    text: String,
    whole: Entry,
}

impl Settings {
    fn path() -> PathBuf {
        set("CLAUDE_CONFIG_DIR").unwrap_or_else(|| home().join(".claude")).join("settings.json")
    }

    fn load() -> Result<Settings, String> {
        let path = Settings::path();
        let text = match fs::read_to_string(&path) {
            Err(_) if path.is_symlink() && !path.exists() => {
                return Err(format!("left {} as it is: it links to a file that is not there", path.display()));
            }
            Err(err) if err.kind() == io::ErrorKind::NotFound => "{}\n".into(),
            read => read.map_err(|err| format!("could not read {}: {err}", path.display()))?,
        };
        let whole = json_object(&path, &text)?;
        let expected = whole.get("hooks").is_none_or(|hooks| {
            hooks.is_object() && hooks.get("SessionStart").is_none_or(Value::is_array)
        });
        if !expected {
            return Err(format!("left {} as it is: its hooks are not laid out the way Claude Code reads them", path.display()));
        }
        Ok(Settings { path, text, whole })
    }

    fn remind(&self) -> bool {
        let groups = self.whole.get("hooks").and_then(|hooks| hooks["SessionStart"].as_array());
        let mut hooks = groups.into_iter().flatten().filter_map(|group| group["hooks"].as_array()).flatten();
        hooks.any(runs_remind)
    }

    /// Adds a hook that has nap run remind, or without nap takes every such hook out.
    fn set_remind(mut self, nap: Option<&str>) -> Result<(), String> {
        if self.remind() == nap.is_some() {
            return Ok(()); // another setup got here while this one was asking
        }
        let layout = Layout::of(&self.text, &self.whole);
        let mut hooks = match self.whole.get_mut("hooks").map(Value::take) {
            Some(Value::Object(hooks)) => hooks,
            _ => Map::new(),
        };
        let mut groups = match hooks.get_mut("SessionStart").map(Value::take) {
            Some(Value::Array(groups)) => groups,
            _ => Vec::new(),
        };
        if let Some(nap) = nap {
            // args keeps the path away from a shell: Git Bash would eat a Windows path's backslashes.
            let hook = json!({ "type": "command", "command": nap, "args": ["remind"] });
            groups.push(json!({ "matcher": "startup", "hooks": [hook] }));
        } else {
            groups.retain_mut(|group| {
                let Some(hooks) = group.get_mut("hooks").and_then(Value::as_array_mut) else { return true };
                let before = hooks.len();
                hooks.retain(|hook| !runs_remind(hook));
                hooks.len() == before || !hooks.is_empty()
            });
        }
        // insert keeps the place of a key that is there, so the file keeps its order.
        if groups.is_empty() {
            hooks.shift_remove("SessionStart");
        } else {
            hooks.insert("SessionStart".into(), groups.into());
        }
        if hooks.is_empty() {
            self.whole.shift_remove("hooks");
        } else {
            self.whole.insert("hooks".into(), hooks.into());
        }
        let mode = if self.path.exists() {
            back_up(&self.path)?;
            None
        } else {
            let folder = self.path.parent().unwrap_or(Path::new("."));
            fs::create_dir_all(folder).map_err(|err| format!("could not make {}: {err}", folder.display()))?;
            Some(0o600)
        };
        let note = save(&self.path, &layout, &self.whole, mode)?;
        say(&format!("reminder {}: {}", if nap.is_some() { "on" } else { "off" }, self.path.display()));
        note.iter().for_each(|note| say(note));
        Ok(())
    }
}

/// Whether a hook is mcp-nap remind, as setup writes it or as one line for a shell.
fn runs_remind(hook: &Value) -> bool {
    let Some(command) = hook["command"].as_str() else { return false };
    let ours = |words: Vec<String>| {
        let own = if words.first().is_some_and(|word| stem(word) == "uvx") { &words[1..] } else { &words };
        // uvx takes mcp-nap@0.4.0 as well.
        matches!(own, [nap, remind] if stem(nap).split('@').next() == Some("mcp-nap") && remind == "remind")
    };
    match hook["args"].as_array() {
        Some(args) => {
            ours(std::iter::once(command).chain(args.iter().filter_map(Value::as_str)).map(String::from).collect())
        }
        // split knows double quotes only, and a path in those can hold an apostrophe.
        None => ours(split(command)) || ours(split(&command.replace('\'', "\""))),
    }
}

fn ask(question: &str) -> bool {
    let _ = write!(io::stdout(), "{question} [y/N] ");
    let _ = io::stdout().flush();
    let mut answer = String::new();
    let _ = io::stdin().read_line(&mut answer);
    matches!(answer.trim().to_lowercase().as_str(), "y" | "yes")
}

/// wrap, or with --undo unwrap, for every client found here, after showing what changes. Also
/// turns on the reminder for Claude Code when told to, and --undo turns it off.
pub fn setup(args: Vec<String>) -> Result<(), String> {
    let has = |flag: &str| args.iter().any(|arg| arg == flag);
    let (yes, undo, remind) = (has("--yes"), has("--undo"), has("--remind"));
    let flags = ["--yes", "--undo", "--remind"];
    let others: Vec<String> = args.into_iter().filter(|arg| !flags.contains(&arg.as_str())).collect();
    refuse_options("setup", &others)?;
    if undo && remind {
        return Err("setup --undo turns the reminder off too, so it does not go with --remind".into());
    }
    if let Some(name) = others.first() {
        return Err(format!("setup takes every server; for {name} alone use `mcp-nap wrap {name}`, without --yes"));
    }
    look::logo();
    let command = if undo { "unwrap" } else { "wrap" };
    let clients = [CLAUDE, CURSOR, VSCODE];
    let present: Vec<&Client> = clients.iter().filter(|client| client.path().exists()).collect();
    let settings = Settings::load();
    let reminds = settings.as_ref().is_ok_and(Settings::remind);
    if present.is_empty() && !(undo && reminds) {
        say("No MCP client config found. Looked for:");
        clients.iter().for_each(|client| say(&format!("  {}", client.path().display())));
        return Ok(());
    }
    let mut ready = Vec::new();
    let mut any_wrapped = false;
    for client in present {
        say(&format!("{}  {}", client.title, client.path().display()));
        match load(client) {
            Ok(config) => {
                let choice = choose(command, client, &config, &[], None);
                any_wrapped |= config.servers.values().any(is_wrapped);
                if show(&choice, undo) {
                    ready.push(client);
                }
            }
            Err(why) => say(&format!("  {why}")),
        }
    }
    let mut switch = if undo { reminds } else { remind && !reminds && settings.is_ok() };
    if switch || remind || undo && settings.is_err() {
        say(&format!("Claude Code reminder  {}", Settings::path().display()));
        match &settings {
            Err(why) => say(&format!("  {why}")),
            Ok(_) if undo => say("  turned off"),
            Ok(_) if reminds => say("  already on"),
            Ok(_) => say("  a new session says when a server was added and isn't wrapped"),
        }
    }
    // remind keeps quiet until something is wrapped, and only Claude Code runs it.
    let offer = !undo && !remind && !reminds && settings.is_ok()
        && CLAUDE.path().exists() && (any_wrapped || !ready.is_empty());
    let terminal = io::stdin().is_terminal();
    let planned = switch || !ready.is_empty();
    if !planned && !(offer && (yes || terminal)) {
        return Ok(());
    }
    say("");
    if !yes {
        if !terminal {
            let flag = if undo { " --undo" } else if remind { " --remind" } else { "" };
            say(&format!("Nothing changed yet. To go ahead: mcp-nap setup{flag} --yes"));
            return Ok(());
        }
        if planned && !ask("Go ahead? Each file is backed up first.") {
            say("Nothing changed.");
            return Ok(());
        }
        if offer {
            switch = ask("Remind you in Claude Code when a new server isn't wrapped?");
        }
        if !planned && !switch {
            say("Nothing changed.");
            return Ok(());
        }
    }
    let mut nap = own_command();
    let installed = !undo && nap.len() == 2 && (switch || !ready.is_empty());
    if installed {
        // uvx would stay running next to every server, so the config gets an installed copy.
        nap = vec![install_with_uv()?];
    }
    if switch {
        // Read again: an open session may have saved a setting since.
        Settings::load()?.set_remind((!undo).then_some(nap[0].as_str()))?;
        say("");
    }
    for client in ready {
        if installed {
            run(Command::new(&nap[0]).arg(command).args(client.option()))?;
        } else {
            rewrite(command, client.option())?;
        }
        say("");
    }
    if undo {
        return Ok(());
    }
    // uvx puts its own copy on the PATH of what it runs.
    let path = std::env::var_os("PATH").unwrap_or_default();
    let folders = std::env::split_paths(&path).filter(|folder| !in_uv_cache(folder));
    let path = std::env::join_paths(folders).unwrap_or_default();
    let extensions = cfg!(windows).then_some(".exe;.cmd");
    let found = find("mcp-nap", &path, extensions).is_some();
    if !found && nap.len() == 1 {
        say("mcp-nap is not on your PATH yet: `uv tool update-shell` adds it for new shells.");
    }
    let nap = if found { "mcp-nap".into() } else { nap.join(" ") };
    if offer && yes {
        say(&format!("Claude Code can say when a new server isn't wrapped. To turn that on: {nap} setup --remind --yes"));
    }
    if switch || planned {
        say(&format!("To put it all back: {nap} setup --undo"));
    }
    Ok(())
}

/// Names the servers added since the last wrap, as a Claude Code hook shows a message to the
/// user, and changes nothing. One that a backup already has was left bare on purpose.
pub fn remind(args: Vec<String>) -> Result<(), String> {
    if let Some(extra) = args.first() {
        return Err(format!("remind takes no arguments, not {extra}"));
    }
    let mut new: Vec<String> = Vec::new();
    for client in [CLAUDE, CURSOR, VSCODE] {
        // It runs at every session start, so a config it cannot read is not worth a word.
        let Ok(config) = load(&client) else { continue };
        let saved = saved_servers(&config.path, client.key);
        if saved.is_empty() || !config.servers.values().any(is_wrapped) {
            continue;
        }
        for (name, _) in choose("wrap", &client, &config, &[], None).changed {
            if !new.contains(&name) && !saved.iter().any(|servers| servers.contains_key(&name)) {
                new.push(name);
            }
        }
    }
    if new.is_empty() {
        return Ok(());
    }
    let (many, them) = if new.len() == 1 { ("server is", "it") } else { ("servers are", "them") };
    let message = format!(
        "mcp-nap: {} new {many} not wrapped ({}). To wrap {them}: mcp-nap setup",
        new.len(),
        printable(&new.join(", "))
    );
    say(&serde_json::json!({ "systemMessage": message }).to_string());
    Ok(())
}

/// Prints one client's part of the plan. False when nothing in it would change.
fn show(choice: &Choice, undo: bool) -> bool {
    let names = choice.changed.iter().map(|(name, _)| name).chain(choice.left.iter().map(|(name, _)| name));
    let width = names.map(|name| name.chars().count()).max().unwrap_or(0);
    for (name, _) in &choice.changed {
        let fate = if undo {
            "back to its own command"
        } else if choice.browsers.contains(name) {
            "sleeps until called, then stays on (it holds a browser)"
        } else {
            "sleeps until called, and again after 10 quiet minutes"
        };
        say(&format!("  {name:width$}  {fate}"));
    }
    for (name, why) in &choice.left {
        say(&look::dim(&format!("  {name:width$}  left alone: {why}")));
    }
    if choice.changed.is_empty() {
        say("  nothing to change");
    }
    !choice.changed.is_empty()
}

fn run(command: &mut Command) -> Result<(), String> {
    let program = command.get_program().to_string_lossy().into_owned();
    match command.status() {
        Ok(status) if status.success() => Ok(()),
        Ok(status) => Err(format!("{program} failed ({status})")),
        Err(err) => Err(format!("could not run {program}: {err}")),
    }
}

fn install_with_uv() -> Result<String, String> {
    let uv = on_path("uv").unwrap_or_else(|| "uv".into());
    say("installing mcp-nap with uv tool install");
    let wanted = concat!("mcp-nap>=", env!("CARGO_PKG_VERSION"));
    run(Command::new(&uv).args(["tool", "install", "--quiet", wanted]))?;
    let folder = Command::new(&uv).args(["tool", "dir", "--bin"]).output().map_err(|err| err.to_string())?;
    let folder = String::from_utf8_lossy(&folder.stdout).trim().to_owned();
    Ok(text(&Path::new(&folder).join(if cfg!(windows) { "mcp-nap.exe" } else { "mcp-nap" })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_and_key_order_survive_a_rewrite() {
        let text = "{\n  \"z\": 1.0,\n  \"a\": 1e+21,\n  \"n\": 12345678901234567890123,\n  \"e\": {},\n  \"l\": []\n}\n";
        let Value::Object(whole) = serde_json::from_str(text).unwrap() else { panic!() };
        let layout = Layout::of(text, &whole);
        assert!(layout.exact);
        assert_eq!(layout.write(&whole), text);
    }

    #[test]
    fn older_ways_of_running_mcp_nap_are_recognised() {
        for nap in [
            &["python3", "/src/mcp_nap.py"][..],
            &["uvx", "mcp-nap@0.1.0"],
            &["/home/me/.local/bin/mcp-nap"],
            &["C:\\Users\\me\\.local\\bin\\mcp-nap.exe"],
        ] {
            let words: Vec<String> =
                nap.iter().chain(&["files", "--idle", "0", "--", "npx", "-y"]).map(|w| w.to_string()).collect();
            assert_eq!(runner(&words), Some(("mcp-nap", &["npx".to_owned(), "-y".to_owned()][..])));
        }
    }

    #[test]
    fn a_server_that_only_mentions_mcp_nap_is_not_taken_for_a_wrapped_one() {
        let words = ["node", "server.js", "mcp-nap", "--", "x"].map(String::from);
        assert_eq!(runner(&words), None);
        assert_eq!(stdio_words(&json!({"command": "node", "args": [1]})), None);
    }
}
