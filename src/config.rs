//! Edits the clients' configs so their servers run through mcp-nap, and puts them back.

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::{self, IsTerminal, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde::Serialize;
use serde_json::ser::{PrettyFormatter, Serializer};
use serde_json::value::RawValue;
use serde_json::{Deserializer, Map, Value, json};

use crate::doctor::{on_a_local_disk, printable, project_servers, split, stem};
use crate::look;
use crate::process::{cut_loose, find, home, on_path, pathext};
use crate::proxy::{cache_folder, fnv, private_folder};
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
    // Made absolute, because the record of a cut-off edit is read from other folders too.
    std::env::var_os(variable).filter(|v| !v.is_empty()).map(|v| std::path::absolute(&v).unwrap_or(v.into()))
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

fn holds_browser_note(names: &[String]) -> String {
    format!("{}: holds a browser, so it stays on after its first call (--idle 0)", names.join(", "))
}

/// uvx runs a copy in uv's cache, which is gone after the next `uv cache clean`.
fn in_uv_cache(path: &Path) -> bool {
    path.components().any(|part| part.as_os_str().to_string_lossy().starts_with("archive-v"))
}

/// npx, pnpm and bunx run a copy they may delete, and with nvm even `npm install -g` is gone
/// together with the node it was installed for.
fn from_npm(path: &Path) -> bool {
    path.components().any(|part| part.as_os_str() == "node_modules")
}

fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// The path mcp-nap was started by, not the one that is a link to, since an upgrade may move that.
fn own_path() -> PathBuf {
    let started_as = std::env::args_os().next().map(PathBuf::from).unwrap_or_default();
    let named = if started_as.components().count() > 1 {
        std::path::absolute(&started_as).ok()
    } else {
        on_path(&text(&started_as))
    };
    named.filter(|path| path.is_file()).or_else(|| std::env::current_exe().ok()).unwrap_or(started_as)
}

/// How a config should start mcp-nap.
fn own_command() -> Vec<String> {
    let own = own_path();
    if in_uv_cache(&own) {
        return vec![on_path("uvx").map_or("uvx".into(), |uvx| text(&uvx)), "mcp-nap".into()];
    }
    vec![text(&if from_npm(&own) { kept_copy() } else { own })]
}

/// The copy that configs start when mcp-nap came from npm.
fn kept_copy() -> PathBuf {
    let data = std::env::var_os("XDG_DATA_HOME").map(PathBuf::from).filter(|folder| folder.is_absolute());
    let data = data.unwrap_or_else(|| home().join(".local").join("share"));
    data.join("mcp-nap").join(format!("mcp-nap{}", std::env::consts::EXE_SUFFIX))
}

/// Whether the kept copy is missing, broken or older than this one. npx can run an old version out
/// of its cache, and that must not replace a newer copy.
fn copy_is_due() -> bool {
    let number = |version: &str| version.split('.').map(|part| part.parse().ok()).collect::<Option<Vec<u32>>>();
    let kept = || {
        let said = Command::new(kept_copy()).arg("--version").stdin(Stdio::null()).output().ok()?;
        number(String::from_utf8_lossy(&said.stdout).trim().strip_prefix("mcp-nap ")?)
    };
    from_npm(&own_path()) && kept() < number(env!("CARGO_PKG_VERSION"))
}

fn keep_copy() -> Result<(), String> {
    if !copy_is_due() {
        return Ok(());
    }
    let (kept, id) = (kept_copy(), std::process::id());
    let fresh = kept.with_file_name(format!("new-{id}"));
    let done = (|| {
        let folder = kept.parent().unwrap_or(Path::new("."));
        private_folder(folder)?;
        fs::copy(own_path(), &fresh)?;
        if cfg!(windows) && kept.exists() {
            // Windows won't replace a program that is running, but it lets it be renamed.
            for file in fs::read_dir(folder)?.flatten() {
                if file.file_name().to_string_lossy().starts_with("old-") {
                    let _ = fs::remove_file(file.path());
                }
            }
            fs::rename(&kept, kept.with_file_name(format!("old-{id}")))?;
        }
        fs::rename(&fresh, &kept)
    })();
    done.map_err(|err: io::Error| {
        let _ = fs::remove_file(&fresh);
        format!("could not copy mcp-nap to {}: {err}", kept.display())
    })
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
    backups.iter().rev().filter_map(|backup| servers_in(backup, key)).collect()
}

fn servers_in(backup: &Path, key: &str) -> Option<Entry> {
    let text = fs::read_to_string(backup).ok()?;
    let saved: BTreeMap<String, &RawValue> = serde_json::from_str(&text).ok()?;
    serde_json::from_str(saved.get(key)?.get()).ok()
}

/// Claude Code 2.1.358 removes any server, but its `claude mcp add-json` refuses these, so one
/// that was taken out could not go back in.
fn goes_back(name: &str, entry: &Value) -> bool {
    let fits = |key: &str, takes: fn(&Value) -> bool| entry.get(key).is_none_or(takes);
    fits("env", |env| env.as_object().is_some_and(|env| env.values().all(Value::is_string)))
        && fits("command", |command| command != "")
        && fits("timeout", |ms| ms.as_u64().is_some_and(|ms| (1..1 << 53).contains(&ms)))
        && fits("alwaysLoad", Value::is_boolean)
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
        && !name.starts_with('-')
        && !["claude-in-chrome", "computer-use", "workspace"].contains(&name)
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
        let found = runner(&words);
        let changes = if wraps { found.is_none() } else { found.is_some_and(|(tool, _)| tool == "mcp-nap") };
        // 0.4.1 also wrapped an empty command, which cannot go back in as it was.
        let blank = found.is_some_and(|(_, own)| own[0].is_empty());
        if changes && client.name.is_none() && (blank || !goes_back(name, value)) {
            leave("`claude mcp add-json` would not take it back".into());
            continue;
        }
        match found {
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
    let has = |flag: &str| args.iter().any(|arg| arg == flag);
    let (dry_run, project) = (has("--dry-run"), has("--project"));
    args.retain(|arg| arg != "--dry-run" && arg != "--project");
    refuse_options(command, &args)?;
    if project && client.name.is_some() {
        return Err("--project is for Claude Code's .mcp.json, so it does not go with --client".into());
    }
    if project {
        return rewrite_project(command, &args, idle, dry_run);
    }
    // Held to the end, so that of two runs at once the second finds what the first one did.
    let mut record = if dry_run { None } else { open_record(&client, true).filter(|file| file.lock().is_ok()) };
    let mut config = load(&client)?;
    if client.name.is_none() {
        if dry_run {
            if let Some(name) = would_put_back(&mut config) {
                say(&format!("would put back {name}: an earlier run was cut off"));
            }
        } else if let Some((name, _)) = put_back(&mut record, &config)?.out {
            say(&format!("put back {name}: an earlier run was cut off"));
            config = load(&client)?;
        }
    }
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
    let claude = if client.name.is_none() { Some(find_claude()?) } else { None };
    if command == "wrap" {
        keep_copy()?;
    }
    let backup = back_up(&config.path)?;
    let mut notes = Vec::new();
    if !choice.browsers.is_empty() {
        notes.push(holds_browser_note(&choice.browsers));
    }
    match claude {
        Some(claude) => {
            notes.extend(edit_through_claude(&claude, command, &config, &choice, &backup, &mut record)?);
        }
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

/// PATH without its relative folders. `claude` gets the keys, and a hook runs in the project
/// folder: from a relative one it could be a program of the project's own, or run on one. npx
/// adds the node_modules/.bin of that folder and of each one above it.
fn absolute_path() -> OsString {
    let path = std::env::var_os("PATH").unwrap_or_default();
    let here = std::env::current_dir().ok().filter(|_| from_npm(&own_path()));
    let of_project = |folder: &Path| {
        let above = here.iter().flat_map(|here| here.ancestors());
        above.into_iter().any(|above| above.join("node_modules").join(".bin") == folder)
    };
    let folders = std::env::split_paths(&path).filter(|folder| folder.is_absolute() && !of_project(folder));
    std::env::join_paths(folders).unwrap_or_default()
}

fn find_claude() -> Result<PathBuf, String> {
    find("claude", &absolute_path(), pathext().as_deref())
        .ok_or_else(|| "no `claude` on PATH; it edits the config so live sessions don't clobber it".into())
}

/// Runs `claude mcp` in folder, which only matters for a project's servers, and returns what it
/// printed.
fn claude_mcp(claude: &Path, folder: Option<&Path>, args: &[&str], stdin: Stdio) -> Result<String, String> {
    let mut command = Command::new(claude);
    if let Some(folder) = folder {
        command.current_dir(folder);
    }
    if cfg!(windows) {
        // claude.cmd calls plain `node`, which cmd.exe looks for in the working directory first.
        command.env("NoDefaultCurrentDirectoryInExePath", "1");
    }
    let done = command
        .arg("mcp")
        .args(args)
        .env("PATH", absolute_path())
        .stdin(stdin)
        .output()
        .map_err(|err| format!("could not run {}: {err}", claude.display()))?;
    if done.status.success() {
        return Ok(String::from_utf8_lossy(&done.stdout).into_owned());
    }
    let said = if done.stderr.is_empty() { done.stdout } else { done.stderr };
    Err(String::from_utf8_lossy(&said).trim().to_owned())
}

/// remove + add-json moves a server to the end, so re-adding every stdio server from the first
/// change on keeps the order. http and sse servers are never removed: remove also deletes their
/// OAuth tokens.
fn edit_through_claude(
    claude: &Path,
    command: &str,
    config: &Config,
    choice: &Choice,
    backup: &Path,
    record: &mut Option<File>,
) -> Result<Option<String>, String> {
    let changed = |name: &str| choice.changed.iter().find(|(known, _)| known == name).map(|(_, new)| new);
    let from_first: Vec<(&String, &Value)> =
        config.servers.iter().skip_while(|(name, _)| changed(name).is_none()).collect();
    let (mut logins, mut refused) = (Vec::new(), Vec::new());
    for (at, &(name, old)) in from_first.iter().enumerate() {
        if stdio_words(old).is_none() {
            logins.push(name.as_str());
            continue;
        }
        if !goes_back(name, old) {
            refused.push(name.as_str());
            continue;
        }
        // Only for wrap: after a cut-off unwrap, wrap-new would wrap what was just unwrapped.
        let left: Vec<&String> = from_first[at..]
            .iter()
            .filter(|(name, _)| command == "wrap" && changed(name).is_some())
            .map(|(name, _)| *name)
            .collect();
        let note = |left: &[&String]| json!({ "backup": text(backup), "out": name, "left": left }).to_string();
        write_record(record, &note(&left))
            .map_err(|err| format!("could not note which server is being moved, so {name} was not: {err}"))?;
        // With the record as its stdin a remove keeps it locked, even when this run is killed.
        // The next one could otherwise see the server still there just before it goes. Windows
        // unlocks a file with the program that locked it.
        let held = record.as_ref().filter(|_| cfg!(unix)).and_then(|file| file.try_clone().ok());
        let new = changed(name).unwrap_or(old).to_string();
        let failed = match claude_mcp(claude, None, &["remove", "-s", "user", name], held.map_or_else(Stdio::null, Stdio::from)) {
            Err(err) => Some(("remove", err)),
            Ok(_) => claude_mcp(claude, None, &["add-json", "-s", "user", name, &new], Stdio::null())
                .err()
                .map(|err| ("add-json", err)),
        };
        if let Some((step, err)) = failed {
            let restored = restore(claude, name, old).is_ok();
            if restored {
                let _ = write_record(record, "");
                if step == "remove" {
                    return Err(err);
                }
            } else {
                // Refused twice, so wrap-new must not take it out again once it is back.
                let _ = write_record(record, &note(&[]));
            }
            let outcome = if restored { "put the old entry back" } else { "and the old entry is gone" };
            return Err(format!(
                "claude mcp {step} {name} failed, {outcome}: {err}\nThe file before this run is {}",
                backup.display()
            ));
        }
    }
    let _ = write_record(record, "");
    let mut why = Vec::new();
    if !logins.is_empty() {
        why.push(format!("{} cannot be removed and re-added without losing its login", logins.join(", ")));
    }
    if !refused.is_empty() {
        why.push(format!("`claude mcp add-json` would not take {} back", refused.join(", ")));
    }
    Ok((!why.is_empty()).then(|| {
        format!(
            "note: the servers after {} in {} changed order, because {}. The order does not change \
             how Claude Code runs them.",
            from_first[0].0,
            config.path.display(),
            why.join(" and ")
        )
    }))
}

/// Adds a server's old entry again. That it is there already will do too.
fn restore(claude: &Path, name: &str, old: &Value) -> Result<(), String> {
    let added = claude_mcp(claude, None, &["add-json", "-s", "user", name, &old.to_string()], Stdio::null());
    let there = || load(&CLAUDE).is_ok_and(|now| now.servers.contains_key(name));
    added.map(drop).or_else(|err| if there() { Ok(()) } else { Err(err) })
}

/// The file that runs which edit the same config lock, to take turns. While Claude Code's
/// servers are taken out and added again it also says which one is out and which backup has it,
/// so that the next run can put it back if this one is cut off. It never holds an entry, since
/// entries hold keys.
fn open_record(client: &Client, create: bool) -> Option<File> {
    let folder = cache_folder();
    // Fails on a folder of another user, whose record is not to be trusted.
    if create || folder.exists() {
        private_folder(&folder).ok()?;
    }
    let mut options = File::options();
    options.read(true).write(true).create(create).truncate(false);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    options.open(record_path(client)).ok()
}

fn record_path(client: &Client) -> PathBuf {
    cache_folder().join(format!("edit-{:016x}.lock", fnv(&text(&client.path()))))
}

/// Cuts the file to length last: killed in between, it still starts with one whole record.
fn write_record(record: &mut Option<File>, text: &str) -> io::Result<()> {
    let Some(file) = record else { return Ok(()) };
    file.seek(SeekFrom::Start(0))?;
    file.write_all(text.as_bytes())?;
    file.set_len(text.len() as u64)
}

/// What a run that was cut off left behind.
#[derive(Default)]
struct CutOff {
    /// The server that is missing from the config since, and its entry.
    out: Option<(String, Value)>,
    /// The servers it had still to wrap.
    left: Vec<String>,
    backup: String,
}

fn cut_off(record: &mut File, config: &Config) -> Option<CutOff> {
    let mut text = String::new();
    record.read_to_string(&mut text).ok()?;
    let saved: Value = Deserializer::from_str(&text).into_iter().next()?.ok()?;
    // Only a backup next to the config: a server from any other file would be one that someone
    // who can write to the cache folder alone gets Claude Code to start.
    let beside = format!("{}.mcp-nap-", config.path.display());
    let ours = |path: &&str| path.strip_prefix(&beside).is_some_and(|stamp| !stamp.contains(['/', '\\']));
    let backup = saved["backup"].as_str().filter(ours)?.to_owned();
    let out = saved["out"].as_str().filter(|name| !config.servers.contains_key(*name));
    let out = out.and_then(|name| Some((name.into(), servers_in(Path::new(&backup), CLAUDE.key)?.remove(name)?)));
    let left = saved["left"].as_array()?.iter().filter_map(Value::as_str).map(String::from).collect();
    Some(CutOff { out, left, backup })
}

/// Puts back the server a run that was cut off left out of Claude Code's config. For a record
/// that is locked.
fn put_back(record: &mut Option<File>, config: &Config) -> Result<CutOff, String> {
    let Some(found) = record.as_mut().and_then(|file| cut_off(file, config)) else {
        return Ok(CutOff::default());
    };
    if let Some((name, entry)) = &found.out {
        find_claude().and_then(|claude| restore(&claude, name, entry)).map_err(|err| {
            format!(
                "could not put back {name}: {err}\nAn earlier run left it out. Its entry is in {}\n\
                 To go on without it, delete {}",
                found.backup,
                record_path(&CLAUDE).display()
            )
        })?;
    }
    let _ = write_record(record, "");
    Ok(found)
}

/// Adds the server put_back would to config, and to nothing on disk.
fn would_put_back(config: &mut Config) -> Option<String> {
    let mut record = open_record(&CLAUDE, false).filter(|file| file.try_lock().is_ok())?;
    let (name, entry) = cut_off(&mut record, config)?.out?;
    config.servers.insert(name.clone(), entry);
    Some(name)
}

/// In the arguments of a copy that wrap --project made, so that it is known again. A local entry
/// without it is the user's own.
const FROM: [&str; 2] = ["--from", ".mcp.json"];

/// A private copy, in Claude Code's local scope, of a server in .mcp.json.
struct ProjectCopy<'a> {
    entry: &'a Value,
    own: Vec<String>,
    idle: Option<u64>,
}

impl ProjectCopy<'_> {
    /// None for an entry that wrap --project did not make.
    fn of(entry: &Value) -> Option<ProjectCopy<'_>> {
        let words = stdio_words(entry)?;
        let (_, own) = runner(&words).filter(|(tool, _)| *tool == "mcp-nap")?;
        let mut options = words[..words.len() - own.len() - 1].to_vec();
        if !options.windows(2).any(|pair| pair == FROM) {
            return None;
        }
        Some(ProjectCopy { entry, own: own.to_vec(), idle: seconds(&mut options).ok().flatten() })
    }

    /// Compares only what `claude mcp add-json` keeps. A cwd, for one, it drops without a word.
    fn is_up_to_date(&self, shared: &Value) -> bool {
        stdio_words(shared).is_some_and(|words| words == self.own)
            && ["env", "timeout", "alwaysLoad"].iter().all(|key| self.entry.get(key) == shared.get(key))
    }
}

/// The path with its links followed, and without the \\?\ that Windows puts in front: cmd.exe,
/// which runs claude.cmd, does not start in such a folder.
fn real(path: &Path) -> PathBuf {
    let real = fs::canonicalize(path).unwrap_or_else(|_| path.into());
    match real.to_str().and_then(|path| path.strip_prefix(r"\\?\")) {
        Some(plain) if !plain.starts_with("UNC") => plain.into(),
        _ => real,
    }
}

/// The folder under which Claude Code keeps the local servers for the working directory, and the
/// folders from here up to the top of this checkout, without that one.
fn project() -> Result<(PathBuf, Vec<PathBuf>), String> {
    let here = std::env::current_dir().map_err(|err| format!("could not tell the current folder: {err}"))?;
    let here = real(&here);
    let Some(top) = here.ancestors().find(|folder| folder.join(".git").exists()) else {
        return Ok((here, Vec::new()));
    };
    let below = here.ancestors().take_while(|folder| *folder != top).map(PathBuf::from).collect();
    Ok((main_checkout(top)?.unwrap_or_else(|| top.into()), below))
}

/// For the top of a worktree the top of the main checkout, or the bare repo itself. None for
/// anything else: .git is a folder there, or in a submodule names a repo without a commondir.
fn main_checkout(top: &Path) -> Result<Option<PathBuf>, String> {
    // Both may have come with a downloaded folder, and whoever reads a pipe waits.
    let read = |path: PathBuf| if path.is_file() { fs::read_to_string(path).ok() } else { None };
    let pointer = read(top.join(".git")).unwrap_or_default();
    let Some(git) = pointer.strip_prefix("gitdir:") else { return Ok(None) };
    let git = pointed_to(top, git)?;
    let Some(common) = read(git.join("commondir")) else { return Ok(None) };
    let common = real(&pointed_to(&git, &common)?);
    Ok(if common.ends_with(".git") { common.parent().map(PathBuf::from) } else { Some(common) })
}

/// The path in a file of git's, which may have come with a downloaded folder. So one on another
/// computer is an error, unless the folder it is written in is on that same one.
fn pointed_to(from: &Path, path: &str) -> Result<PathBuf, String> {
    let written = path.trim();
    let path = from.join(written);
    let here = text(from);
    let elsewhere = if written.replace('/', "\\").starts_with(r"\\") {
        let there = host(written);
        // canonicalize writes a share as \\?\UNC\host\share.
        on_a_local_disk(&here) || there.is_none() || there != host(&here.replacen(r"\\?\UNC\", r"\\", 1))
    } else {
        on_a_local_disk(&here) && !on_a_local_disk(&text(&path))
    };
    if elsewhere {
        return Err(format!("{} is on another computer, so it was not opened", printable(&text(&path))));
    }
    Ok(path)
}

/// The computer in //host/share. None for //?/UNC/host/share, in which Windows lets a .. go past
/// the host, and for anything else without a plain name in both places.
fn host(path: &str) -> Option<String> {
    let path = path.replace('/', "\\").to_lowercase();
    let mut parts = path.strip_prefix(r"\\")?.split('\\');
    let mut name = || parts.next().filter(|part| !part.trim_matches(['.', '?', ' ']).is_empty());
    let host = name()?;
    name().map(|_| host.into())
}

/// Whether a key under "projects" in Claude Code's config stands for folder.
fn is_key_of(key: &str, folder: &Path) -> bool {
    if cfg!(windows) {
        let plain = |path: &str| path.replace('\\', "/").to_lowercase();
        return plain(key) == plain(&text(folder));
    }
    // Claude Code writes an umlaut as one character, where a name made in Finder has two.
    Path::new(key) == folder || !key.is_ascii() && fs::canonicalize(key).is_ok_and(|real| real == folder)
}

fn shared_config(folder: &Path) -> Result<Config, String> {
    let path = folder.join(".mcp.json");
    let text = fs::read_to_string(&path).map_err(|err| match err.kind() {
        io::ErrorKind::NotFound => format!("no .mcp.json in {}", folder.display()),
        _ => format!("could not read {}: {err}", path.display()),
    })?;
    let mut whole: Value =
        serde_json::from_str(&text).map_err(|err| format!("could not read {}: {err}", path.display()))?;
    let servers = match whole.get_mut("mcpServers").map(Value::take) {
        Some(Value::Object(servers)) => servers,
        _ => Map::new(),
    };
    Ok(Config { path, text, whole: Map::new(), servers })
}

/// wrap and unwrap for the servers in a repo's .mcp.json, which stays as it is. Claude Code takes
/// a local entry before a shared one of the same name, so wrap adds a local copy that runs through
/// mcp-nap. No server is out of a config in between, so there is no record and no backup. A backup
/// would also have wrap-new take every server in it for one that was left bare on purpose.
fn rewrite_project(command: &str, names: &[String], idle: Option<u64>, dry_run: bool) -> Result<(), String> {
    let (root, below) = project()?;
    let _turn = if dry_run { None } else { open_record(&CLAUDE, true).filter(|file| file.lock().is_ok()) };
    let local = local_servers(&load(&CLAUDE)?, &root);
    if command == "wrap" {
        wrap_project(&root, &below, &local, names, idle, dry_run)
    } else {
        unwrap_project(&root, &local, names, dry_run)
    }
}

fn local_servers(claude: &Config, root: &Path) -> Entry {
    let projects = project_servers(&claude.text).into_iter();
    projects.filter(|(key, _)| is_key_of(key, root)).flat_map(|(_, servers)| servers).collect()
}

/// A line each for the copies in this repo whose entry in .mcp.json changed and for those whose
/// entry is gone, with the command that settles it.
pub fn outdated_copies() -> Vec<String> {
    // A hook runs this too, so what it cannot read is not worth a word.
    let Ok(claude) = load(&CLAUDE) else { return Vec::new() };
    let mut entries = project_servers(&claude.text).into_iter().flat_map(|(_, servers)| servers);
    if !entries.any(|(_, entry)| ProjectCopy::of(&entry).is_some()) {
        return Vec::new();
    }
    let Ok((root, _)) = project() else { return Vec::new() };
    let local = local_servers(&claude, &root);
    let copies: Vec<_> = local.iter().filter_map(|(name, entry)| Some((name, ProjectCopy::of(entry)?))).collect();
    if copies.is_empty() {
        return Vec::new();
    }
    let shared = match shared_config(&root) {
        Ok(shared) => shared.servers,
        Err(_) if !root.join(".mcp.json").exists() => Map::new(),
        Err(_) => return Vec::new(),
    };
    let (mut changed, mut gone) = (Vec::new(), Vec::new());
    for (name, copy) in copies {
        match shared.get(name) {
            None => gone.push(name.as_str()),
            Some(entry) if !copy.is_up_to_date(entry) => changed.push(name.as_str()),
            Some(_) => {}
        }
    }
    let mut lines = Vec::new();
    if !changed.is_empty() {
        let it = if changed.len() == 1 { "it" } else { "them" };
        lines.push(format!(
            "{} changed in .mcp.json since you wrapped {it}. To take the change over: mcp-nap wrap --project {}",
            changed.join(", "),
            changed.join(" ")
        ));
    }
    if !gone.is_empty() {
        let (are, copy_starts, it) =
            if gone.len() == 1 { ("is", "copy still starts", "it") } else { ("are", "copies still start", "them") };
        lines.push(format!(
            "{} {are} no longer in .mcp.json, but your {copy_starts}. To take {it} out: mcp-nap unwrap --project {}",
            gone.join(", "),
            gone.join(" ")
        ));
    }
    lines.iter().map(|line| printable(line)).collect()
}

/// What setup says about .mcp.json, which it never changes: the servers here that wrap --project
/// would take, or with --undo the folders that still have copies.
fn project_note(claude: &Config, undo: bool) -> Option<String> {
    if undo {
        let projects = project_servers(&claude.text).into_iter();
        let with_copies = projects.filter(|(_, servers)| servers.values().any(|entry| ProjectCopy::of(entry).is_some()));
        let folders: Vec<String> = with_copies.map(|(folder, _)| folder).collect();
        return (!folders.is_empty()).then(|| {
            format!(
                "wrap --project made copies that setup does not undo. Run mcp-nap unwrap --project in: {}",
                joined(&folders)
            )
        });
    }
    let (root, _) = project().ok()?;
    let shared = shared_config(&root).ok()?;
    let local = local_servers(claude, &root);
    let mut bare = choose("wrap", &CLAUDE, &shared, &[], None).changed;
    bare.retain(|(name, _)| !local.contains_key(name));
    (!bare.is_empty()).then(|| {
        format!(
            "setup leaves the servers in this repo's .mcp.json alone ({}). To wrap those you approved: mcp-nap wrap --project",
            joined(bare.iter().map(|(name, _)| name))
        )
    })
}

fn refuse_missing(names: &[String], servers: &Entry, place: &str) -> Result<(), String> {
    let missing: Vec<&str> = names.iter().filter(|name| !servers.contains_key(*name)).map(String::as_str).collect();
    if missing.is_empty() { Ok(()) } else { Err(format!("no {place} named {}", missing.join(", "))) }
}

/// Names and reasons can come from a file that others wrote.
fn say_left(name: &str, why: &str) {
    say(&printable(&format!("left {name} alone: {why}")));
}

fn wrap_project(
    root: &Path,
    below: &[PathBuf],
    local: &Entry,
    names: &[String],
    idle: Option<u64>,
    dry_run: bool,
) -> Result<(), String> {
    let shared = shared_config(root)?;
    refuse_missing(names, &shared.servers, &format!("MCP server in {}", shared.path.display()))?;
    let nearer: Vec<Config> = below.iter().filter_map(|folder| shared_config(folder).ok()).collect();
    let (mut ready, mut stale, mut unfit, mut browsers) = (Vec::new(), Vec::new(), Vec::new(), Vec::new());
    for (name, entry) in shared.servers.iter().filter(|(name, _)| names.is_empty() || names.contains(name)) {
        let copy = match local.get(name).map(ProjectCopy::of) {
            Some(None) => {
                say_left(name, "you have a local entry of your own with that name");
                continue;
            }
            copy => copy.flatten(),
        };
        let hidden = nearer.iter().find(|config| config.servers.contains_key(name));
        let same = |copy: &ProjectCopy| copy.is_up_to_date(entry) && (idle.is_none() || idle == copy.idle);
        if hidden.is_none() && copy.as_ref().is_some_and(same) {
            say_left(name, "already wrapped, and its entry in .mcp.json is the same as then");
            continue;
        }
        let idle = idle.or(copy.as_ref().and_then(|copy| copy.idle));
        let mut choice = choose("wrap", &CLAUDE, &shared, std::slice::from_ref(name), idle);
        let hides = |config: &Config| format!("{} has it too, and a copy would hide that one", config.path.display());
        let why = choice.left.pop().map(|(_, why)| why).or_else(|| hidden.map(hides));
        if copy.is_some() {
            stale.push(name.as_str());
        }
        match why {
            Some(why) if copy.is_some() && dry_run => say_left(name, &format!("{why}. Its older copy would be removed")),
            Some(why) if copy.is_some() => unfit.push((name, why)),
            Some(why) => say_left(name, &why),
            None => {
                browsers.append(&mut choice.browsers);
                ready.extend(choice.changed);
            }
        }
    }
    if ready.is_empty() && stale.is_empty() {
        say("nothing to wrap");
        return Ok(());
    }
    if dry_run {
        if ready.is_empty() {
            say("nothing to wrap");
        } else {
            say(&format!("would wrap: {}", joined(ready.iter().map(|(name, _)| name))));
            say("Whether you approved them in Claude Code is only checked in the real run, which starts each one once.");
        }
        return Ok(());
    }
    let claude = find_claude()?;
    keep_copy()?;
    let mut failed = Vec::new();
    // First, because `claude mcp get` shows a copy in place of the shared entry.
    stale.retain(|name| {
        let removed = claude_mcp(&claude, Some(root), &["remove", "-s", "local", name], Stdio::null());
        if let Err(err) = &removed {
            failed.push(format!("claude mcp remove {name} failed, so its older copy is still in use: {err}"));
            ready.retain(|(known, _)| known != name);
        }
        removed.is_ok()
    });
    let older = |name: &str| {
        if stale.contains(&name) { ". Its older copy is removed, so the shared entry is in use" } else { "" }
    };
    for (name, why) in unfit {
        say_left(name, &format!("{why}{}", older(name)));
    }
    if !ready.is_empty() {
        say("asking Claude Code which servers you approved, this starts each of those once");
    }
    // All at once: a server that never answers holds this for 30 seconds.
    let answers: Vec<Result<(), String>> = std::thread::scope(|scope| {
        let asked: Vec<_> =
            ready.iter().map(|(name, _)| scope.spawn(|| is_approved(&claude, root, name))).collect();
        asked.into_iter().map(|answer| answer.join().unwrap_or_else(|_| Err("could not ask".into()))).collect()
    });
    let mut wrapped = Vec::new();
    for ((name, mut entry), answer) in ready.into_iter().zip(answers) {
        if let Err(why) = answer {
            say_left(&name, &format!("{why}{}", older(&name)));
            continue;
        }
        if let Some(args) = entry["args"].as_array_mut() {
            let at = args.iter().position(|arg| arg == "--").unwrap_or(args.len());
            args.splice(at..at, FROM.map(Value::from));
        }
        let add = ["add-json", "-s", "local", &name, &entry.to_string()];
        match claude_mcp(&claude, Some(root), &add, Stdio::null()) {
            Ok(_) => wrapped.push(name),
            Err(err) => failed.push(format!("claude mcp add-json {name} failed, so the shared entry is in use: {err}")),
        }
    }
    if wrapped.is_empty() {
        say("nothing to wrap");
    } else {
        say(&format!("wrapped: {}", joined(&wrapped)));
        browsers.retain(|name| wrapped.contains(name));
        if !browsers.is_empty() {
            say(&holds_browser_note(&browsers));
        }
        say(&format!("These are private copies for {}. Its .mcp.json is as it was.", root.display()));
    }
    if !wrapped.is_empty() || !stale.is_empty() {
        say(CLAUDE.restart);
    }
    if failed.is_empty() { Ok(()) } else { Err(failed.join("\n")) }
}

fn joined<'a>(names: impl IntoIterator<Item = &'a String>) -> String {
    names.into_iter().map(String::as_str).collect::<Vec<_>>().join(", ")
}

/// Whether Claude Code would start a server of .mcp.json without a question, which a local entry
/// is never asked about. In 2.1.358 `claude mcp get` starts one that is approved, and only then
/// says so. Any other word means no, also one that a later version brings.
fn is_approved(claude: &Path, root: &Path, name: &str) -> Result<(), String> {
    let said = claude_mcp(claude, Some(root), &["get", name], Stdio::null()).map_err(|err| reason(&err))?;
    // The first ones: what comes after them is the server's own command and env.
    let field = |key: &str| said.lines().find_map(|line| line.trim_start().strip_prefix(key)).unwrap_or_default().trim();
    let (scope, status) = (field("Scope:"), field("Status:"));
    let status = status.trim_start_matches(|c: char| !c.is_alphanumeric());
    if !scope.starts_with("Project config") {
        return Err(format!("Claude Code did not answer for the one in .mcp.json, but: {scope}"));
    }
    if status != "Connected" {
        return Err(format!("Claude Code does not say Connected, but: {status}"));
    }
    Ok(())
}

fn unwrap_project(root: &Path, local: &Entry, names: &[String], dry_run: bool) -> Result<(), String> {
    refuse_missing(names, local, &format!("local MCP server for {}", root.display()))?;
    let mut copies = Vec::new();
    for (name, entry) in local.iter().filter(|(name, _)| names.is_empty() || names.contains(name)) {
        if ProjectCopy::of(entry).is_some() {
            copies.push(name);
        } else if !names.is_empty() {
            say_left(name, "it is not a copy that wrap --project made");
        }
    }
    if copies.is_empty() {
        say("nothing to unwrap");
        return Ok(());
    }
    if dry_run {
        say(&format!("would unwrap: {}", joined(copies)));
        return Ok(());
    }
    let claude = find_claude()?;
    let mut failed = Vec::new();
    copies.retain(|name| {
        let removed = claude_mcp(&claude, Some(root), &["remove", "-s", "local", name], Stdio::null());
        failed.extend(removed.as_ref().err().map(|err| format!("claude mcp remove {name} failed: {err}")));
        removed.is_ok()
    });
    if !copies.is_empty() {
        say(&format!("unwrapped: {}", joined(copies)));
        say(CLAUDE.restart);
    }
    if failed.is_empty() { Ok(()) } else { Err(failed.join("\n")) }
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

/// The commands of mcp-nap that a Claude Code hook can run at the start of a session.
const HOOKS: [&str; 2] = ["wrap-new", "remind"];

/// Claude Code's settings.json, where such a hook goes.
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

    /// Which of HOOKS are on.
    fn on(&self) -> Vec<&'static str> {
        let groups = self.whole.get("hooks").and_then(|hooks| hooks["SessionStart"].as_array());
        let hooks = groups.into_iter().flatten().filter_map(|group| group["hooks"].as_array()).flatten();
        let ours: Vec<&str> = hooks.filter_map(hook_runs).collect();
        HOOKS.into_iter().filter(|command| ours.contains(command)).collect()
    }

    /// Has nap run wanted at the start of a session, and nothing else of HOOKS.
    fn set_hook(mut self, wanted: Option<&str>, nap: &str) -> Result<(), String> {
        let on = self.on();
        if on.iter().copied().eq(wanted) {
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
        groups.retain_mut(|group| {
            let Some(hooks) = group.get_mut("hooks").and_then(Value::as_array_mut) else { return true };
            let before = hooks.len();
            hooks.retain(|hook| hook_runs(hook).is_none_or(|command| Some(command) == wanted));
            hooks.len() == before || !hooks.is_empty()
        });
        if let Some(command) = wanted.filter(|command| !on.contains(command)) {
            // args keeps the path away from a shell: Git Bash would eat a Windows path's backslashes.
            let mut hook = json!({ "type": "command", "command": nap, "args": [command] });
            if command == "wrap-new" {
                // It runs claude, and the first prompt waits for it.
                hook["timeout"] = 60.into();
            }
            groups.push(json!({ "matcher": "startup", "hooks": [hook] }));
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
        let state = match wanted {
            Some("wrap-new") => "automatic wrapping on",
            Some(_) => "reminder on",
            None => "hook off",
        };
        say(&format!("{state}: {}", self.path.display()));
        note.iter().for_each(|note| say(note));
        Ok(())
    }
}

/// Which of HOOKS a hook runs, as setup writes it or as one line for a shell.
fn hook_runs(hook: &Value) -> Option<&'static str> {
    let command = hook["command"].as_str()?;
    let ours = |words: Vec<String>| {
        let own = if words.first().is_some_and(|word| stem(word) == "uvx") { &words[1..] } else { &words };
        let [nap, runs] = own else { return None };
        // uvx takes mcp-nap@0.4.0 as well.
        let is_nap = stem(nap).split('@').next() == Some("mcp-nap");
        HOOKS.into_iter().find(|command| is_nap && command == runs)
    };
    match hook["args"].as_array() {
        Some(args) => {
            ours(std::iter::once(command).chain(args.iter().filter_map(Value::as_str)).map(String::from).collect())
        }
        // split knows double quotes only, and a path in those can hold an apostrophe.
        None => ours(split(command)).or_else(|| ours(split(&command.replace('\'', "\"")))),
    }
}

/// enter is what the Enter key alone means. A closed stdin is a no either way.
fn ask(question: &str, enter: bool) -> bool {
    let _ = write!(io::stdout(), "{question} {} ", if enter { "[Y/n]" } else { "[y/N]" });
    let _ = io::stdout().flush();
    let mut answer = String::new();
    let read = io::stdin().read_line(&mut answer).unwrap_or(0);
    match answer.trim().to_lowercase().as_str() {
        "" => enter && read > 0,
        answer => matches!(answer, "y" | "yes"),
    }
}

/// wrap, or with --undo unwrap, for every client found here, after showing what changes. Also
/// adds one of HOOKS to Claude Code when told to, and --undo takes both out.
pub fn setup(args: Vec<String>) -> Result<(), String> {
    let has = |flag: &str| args.iter().any(|arg| arg == flag);
    let (yes, undo, wrap_new, remind) = (has("--yes"), has("--undo"), has("--wrap-new"), has("--remind"));
    let flags = ["--yes", "--undo", "--wrap-new", "--remind"];
    let others: Vec<String> = args.into_iter().filter(|arg| !flags.contains(&arg.as_str())).collect();
    refuse_options("setup", &others)?;
    if wrap_new && remind {
        return Err("setup takes --wrap-new or --remind, not both: a server that is wrapped needs no reminder".into());
    }
    let mut wanted = if wrap_new { Some("wrap-new") } else { remind.then_some("remind") };
    if let Some(command) = wanted.filter(|_| undo) {
        return Err(format!("setup --undo takes that hook out too, so it does not go with --{command}"));
    }
    if let Some(name) = others.first() {
        return Err(format!("setup takes every server; for {name} alone use `mcp-nap wrap {name}`, without --yes"));
    }
    look::logo();
    let command = if undo { "unwrap" } else { "wrap" };
    let clients = [CLAUDE, CURSOR, VSCODE];
    let present: Vec<&Client> = clients.iter().filter(|client| client.path().exists()).collect();
    let settings = Settings::load();
    let on = settings.as_ref().map_or(Vec::new(), Settings::on);
    if present.is_empty() && (!undo || on.is_empty()) {
        say("No MCP client config found. Looked for:");
        clients.iter().for_each(|client| say(&format!("  {}", client.path().display())));
        return Ok(());
    }
    let mut ready = Vec::new();
    let mut any_wrapped = false;
    let mut note = None;
    // As it stands in a file: servers, the private ones of a project and the hook all start it so.
    let kept = json!(text(&kept_copy())).to_string();
    let mut copy_used = settings.as_ref().is_ok_and(|settings| settings.text.contains(&kept));
    for client in present {
        say(&format!("{}  {}", client.title, client.path().display()));
        match load(client) {
            Ok(mut config) => {
                if client.name.is_none() {
                    note = project_note(&config, undo);
                }
                let back = if client.name.is_none() { would_put_back(&mut config) } else { None };
                let choice = choose(command, client, &config, &[], None);
                any_wrapped |= config.servers.values().any(is_wrapped);
                copy_used |= config.text.contains(&kept);
                if show(&choice, undo, back.as_ref()) {
                    ready.push(client);
                }
            }
            Err(why) => say(&format!("  {why}")),
        }
    }
    let mut switch = settings.is_ok() && (undo || wanted.is_some()) && !on.iter().copied().eq(wanted);
    if switch || wanted.is_some() || undo && settings.is_err() {
        say(&format!("Claude Code hook  {}", Settings::path().display()));
        match &settings {
            Err(why) => say(&format!("  {why}")),
            Ok(_) if undo => say("  turned off"),
            Ok(_) if !switch => say("  already on"),
            Ok(_) if wrap_new => {
                say("  a new session wraps the servers you added since, so they sleep until called");
            }
            Ok(_) => say("  a new session says when a server was added and isn't wrapped"),
        }
    }
    let copy_due = !undo && copy_is_due();
    let replaces = kept_copy().exists();
    let renew = copy_due && (replaces || copy_used);
    if renew || copy_due && (switch || !ready.is_empty()) {
        say(&format!("mcp-nap  {}", kept_copy().display()));
        say(if replaces {
            concat!("  replaced with ", env!("CARGO_PKG_VERSION"))
        } else {
            "  a copy goes here for the configs to start, since npm may delete its own"
        });
    }
    if let Some(note) = note {
        say(&printable(&note));
    }
    // wrap-new keeps quiet until something is wrapped, and only Claude Code runs it.
    let offer = !undo && wanted.is_none() && !on.contains(&"wrap-new") && settings.is_ok()
        && CLAUDE.path().exists() && (any_wrapped || !ready.is_empty());
    let terminal = io::stdin().is_terminal();
    let planned = switch || renew || !ready.is_empty();
    if !planned && !(offer && (yes || terminal)) {
        return Ok(());
    }
    say("");
    if !yes {
        if !terminal {
            let flag = if undo { Some("undo") } else { wanted }.map_or(String::new(), |flag| format!(" --{flag}"));
            // With npx and uvx none may be installed yet, or an older one that would do something else.
            let nap = match own_path() {
                own if from_npm(&own) => "npx mcp-nap",
                own if in_uv_cache(&own) => "uvx mcp-nap",
                _ => "mcp-nap",
            };
            say(&format!("Nothing changed yet. To go ahead: {nap} setup{flag} --yes"));
            return Ok(());
        }
        if planned && !ask("Go ahead? Each file is backed up first.", false) {
            say("Nothing changed.");
            return Ok(());
        }
        if offer && ask("Wrap servers you add later automatically?", true) {
            wanted = Some("wrap-new");
            switch = true;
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
    if !undo && (planned || switch) {
        keep_copy()?;
    }
    if switch {
        // Read again: an open session may have saved a setting since.
        Settings::load()?.set_hook(wanted, &nap[0])?;
        say("");
    }
    let mut failed = Vec::new();
    for client in ready {
        let done = if installed {
            run(Command::new(&nap[0]).arg(command).args(client.option()))
        } else {
            rewrite(command, client.option())
        };
        failed.extend(done.err());
        say("");
    }
    if !failed.is_empty() {
        return Err(failed.join("\n"));
    }
    if undo {
        return Ok(());
    }
    // uvx and npx put their own copy on the PATH of what they run.
    let path = std::env::var_os("PATH").unwrap_or_default();
    let folders = std::env::split_paths(&path).filter(|folder| !in_uv_cache(folder) && !from_npm(folder));
    let path = std::env::join_paths(folders).unwrap_or_default();
    let extensions = cfg!(windows).then_some(".exe;.cmd");
    let found = find("mcp-nap", &path, extensions).is_some();
    let npm = from_npm(&own_path());
    if !found && !npm && nap.len() == 1 {
        say("mcp-nap is not on your PATH yet: `uv tool update-shell` adds it for new shells.");
    }
    let nap = if found { "mcp-nap".into() } else if npm { "npx mcp-nap".into() } else { nap.join(" ") };
    if offer && yes {
        say(&format!("Claude Code can wrap new servers by itself. To turn that on: {nap} setup --wrap-new --yes"));
    }
    if switch || planned {
        say(&format!("To put it all back: {nap} setup --undo"));
    }
    Ok(())
}

/// The servers added since the last wrap. One that a backup already has was left bare on
/// purpose, unless it is one of left, which a run that was cut off had still to wrap.
fn new_servers(client: &Client, left: &[String]) -> Vec<String> {
    // This runs at every session start, so a config it cannot read is not worth a word.
    let Ok(config) = load(client) else { return Vec::new() };
    let saved = saved_servers(&config.path, client.key);
    let in_use = !saved.is_empty() && config.servers.values().any(is_wrapped);
    let is_new = |name: &String| in_use && !saved.iter().any(|servers| servers.contains_key(name));
    let bare = choose("wrap", client, &config, &[], None).changed.into_iter().map(|(name, _)| name);
    bare.filter(|name| left.contains(name) || is_new(name)).collect()
}

/// Names the servers added since the last wrap and the copies that are out of date, and changes
/// nothing.
pub fn remind(args: Vec<String>) -> Result<(), String> {
    if let Some(extra) = args.first() {
        return Err(format!("remind takes no arguments, not {extra}"));
    }
    let mut new: Vec<String> = Vec::new();
    for client in [CLAUDE, CURSOR, VSCODE] {
        for name in new_servers(&client, &[]) {
            if !new.contains(&name) {
                new.push(name);
            }
        }
    }
    let mut parts = Vec::new();
    if !new.is_empty() {
        let (many, them) = if new.len() == 1 { ("server is", "it") } else { ("servers are", "them") };
        let names = printable(&new.join(", "));
        parts.push(format!("{} new {many} not wrapped ({names}). To wrap {them}: mcp-nap setup", new.len()));
    }
    parts.extend(outdated_copies());
    say_in_session(&parts);
    Ok(())
}

/// Prints a line for each part, as a Claude Code hook shows a message to the user.
fn say_in_session(parts: &[String]) {
    if !parts.is_empty() {
        let message: Vec<String> = parts.iter().map(|part| format!("mcp-nap: {part}")).collect();
        say(&json!({ "systemMessage": message.join("\n") }).to_string());
    }
}

/// Wraps the servers that remind would name, for the same hook, after putting back one that a
/// run which was cut off had left out. Says what it did in the one line of JSON a hook may print.
pub fn wrap_new(args: Vec<String>) -> Result<(), String> {
    if let Some(extra) = args.first() {
        return Err(format!("wrap-new takes no arguments, not {extra}"));
    }
    let mut parts = Vec::new();
    for client in [CLAUDE, CURSOR, VSCODE] {
        let mut left = Vec::new();
        if client.name.is_none() {
            let mut record = open_record(&client, false).filter(|file| file.lock().is_ok());
            match load(&client).map_or(Ok(CutOff::default()), |config| put_back(&mut record, &config)) {
                Ok(found) => {
                    left = found.left;
                    if let Some((name, _)) = found.out {
                        let name = printable(&name);
                        parts.push(format!("put back {name}, which a run that was cut off had left out"));
                    }
                }
                Err(why) => {
                    parts.push(format!("{}. To try again: mcp-nap setup", reason(&why)));
                    continue;
                }
            }
        }
        let mut new = new_servers(&client, &left);
        // wrap would take it for an option, and then wrap none of them.
        new.retain(|name| !name.starts_with('-'));
        if new.is_empty() {
            continue;
        }
        let of = if client.name.is_some() { format!("{} ", client.title) } else { String::new() };
        let servers = format!("{} new {of}server{}", new.len(), if new.len() == 1 { "" } else { "s" });
        let names = printable(&new.join(", "));
        match wrap_cut_loose(&client, &new) {
            Ok(false) => {}
            Ok(true) => {
                let sleep = if new.len() == 1 { "sleeps until it is" } else { "sleep until they are" };
                let from = match client.name {
                    None => "from the next session on".into(),
                    Some(_) => format!("once {} restarts", client.title),
                };
                // Names come from a config that others may have written, and this gets pasted.
                let plain = |name: &String| name.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b));
                let mut undo = if new.iter().all(plain) { new } else { vec!["NAME".into()] };
                undo.extend(client.option());
                let undo = undo.join(" ");
                parts.push(format!("{servers} now {sleep} called ({names}), {from}. To undo: mcp-nap unwrap {undo}"));
            }
            Err(why) => parts.push(format!(
                "could not wrap {servers} ({names}): {}. To try again: mcp-nap setup",
                reason(&why)
            )),
        }
    }
    parts.extend(outdated_copies());
    say_in_session(&parts);
    Ok(())
}

/// The first line of an error, to go inside a sentence.
fn reason(why: &str) -> String {
    let line = why.lines().next().unwrap_or_default();
    let line = line.strip_prefix("mcp-nap: ").unwrap_or(line);
    printable(line.strip_suffix('.').unwrap_or(line))
}

/// Runs wrap as a program that finishes even when Claude Code ends this one, since a server is
/// out of the config for part of it. False when another session had wrapped them already.
fn wrap_cut_loose(client: &Client, names: &[String]) -> Result<bool, String> {
    let nap = own_path();
    let mut wrap = Command::new(&nap);
    wrap.arg("wrap").args(names).args(["--idle", "0"]).args(client.option()).stdin(Stdio::null());
    let done = cut_loose(&mut wrap).output().map_err(|err| format!("could not run {}: {err}", nap.display()))?;
    let printed = String::from_utf8_lossy(&done.stdout);
    let has = |start: &str| printed.lines().any(|line| line.starts_with(start));
    if has("wrapped: ") || has("nothing to wrap") {
        return Ok(has("wrapped: "));
    }
    let said = String::from_utf8_lossy(&done.stderr).into_owned();
    Err(if said.is_empty() { "it was stopped before it finished".into() } else { said })
}

/// Prints one client's part of the plan, with the server that goes back in first. False when
/// nothing in it would change.
fn show(choice: &Choice, undo: bool, back: Option<&String>) -> bool {
    let left = || choice.left.iter().filter(|(name, _)| Some(name) != back);
    let names = back.into_iter().chain(choice.changed.iter().map(|(name, _)| name)).chain(left().map(|(name, _)| name));
    let width = names.map(|name| name.chars().count()).max().unwrap_or(0);
    if let Some(name) = back {
        say(&format!("  {name:width$}  goes back in: an earlier run was cut off"));
    }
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
    for (name, why) in left() {
        say(&look::dim(&format!("  {name:width$}  left alone: {why}")));
    }
    let changes = back.is_some() || !choice.changed.is_empty();
    if !changes {
        say("  nothing to change");
    }
    changes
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
    fn a_checkout_on_a_share_can_name_its_own_host_only() {
        for from in ["//nas/work/tree", r"\\nas\work\tree", r"\\?\UNC\nas\work\tree"] {
            for path in ["../repo/.git", "//NAS/work/repo/.git", r"\\nas\other\.git"] {
                assert!(pointed_to(Path::new(from), path).is_ok(), "{from} to {path}");
            }
            for path in [
                "//evil/work/.git",
                "///evil/work/.git",
                "//nas@8080/work/.git",
                "//nas/../evil/work/.git",
                "//?/UNC/evil/work/.git",
                "//?/UNC/nas/../evil/work/.git",
                "//./UNC/nas/../evil/work/.git",
            ] {
                assert!(pointed_to(Path::new(from), path).is_err(), "{from} to {path}");
            }
        }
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
    fn a_record_that_was_not_yet_cut_to_length_is_read() {
        let path = std::env::temp_dir().join(format!("mcp-nap-record-{}", std::process::id()));
        let older = r#"{"backup":"/c.mcp-nap-1","out":"a-longer-name","left":["a-longer-name","web"]}"#;
        let newer = r#"{"backup":"/c.mcp-nap-1","out":"web","left":["web"]}"#;
        fs::write(&path, format!("{newer}{}", &older[newer.len()..])).unwrap();
        let servers = Map::from_iter([("web".into(), json!({"command": "web-mcp"}))]);
        let config = Config { path: "/c".into(), text: String::new(), whole: Map::new(), servers };
        let found = cut_off(&mut File::open(&path).unwrap(), &config).unwrap();
        fs::remove_file(path).unwrap();
        assert_eq!((found.out, found.left), (None, vec!["web".to_owned()]));
    }

    #[test]
    fn a_server_that_only_mentions_mcp_nap_is_not_taken_for_a_wrapped_one() {
        let words = ["node", "server.js", "mcp-nap", "--", "x"].map(String::from);
        assert_eq!(runner(&words), None);
        assert_eq!(stdio_words(&json!({"command": "node", "args": [1]})), None);
    }
}
