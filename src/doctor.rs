//! Lists the server copies running now, per client, and changes nothing.
//!
//! People paste this output in public, and command lines hold tokens. So a process is only ever
//! named by its server's name in the config, and no part of its command line is printed.

use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

use serde_json::value::RawValue;
use serde_json::{Map, Value};

use crate::config::{CLAUDE, CURSOR, VSCODE, choose, load, outdated_copies, runner, say, stdio_words};
use crate::look::{self, Eye, mark};
use crate::process::home;

struct Proc {
    parent: u32,
    kb: u64,
    /// The command line as one string, which is all that macOS and Windows give. Empty for
    /// another user's process: it keeps its place in the tree, but is no copy of ours.
    line: String,
    /// Windows only, in FILETIME ticks.
    started: Option<u64>,
}

type Table = BTreeMap<u32, Proc>;

struct Server {
    client: &'static str,
    name: String,
    /// The server's own command, without a wrapper. Empty for an entry that makes no sense.
    own: Vec<String>,
    wrapped: bool,
    /// setup would wrap it.
    wrappable: bool,
    /// Shown even when it isn't running. A project's servers are not, or thirty projects would
    /// print thirty idle lines.
    listed: bool,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Place {
    Under(&'static str),
    Left,
    Elsewhere,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum State {
    Bare,
    Asleep,
    Awake,
}

#[derive(Debug, PartialEq)]
struct Copy {
    place: Place,
    /// Its index in Facts::servers.
    server: usize,
    state: State,
    kb: u64,
    pid: u32,
}

struct Section {
    title: &'static str,
    /// The config's path, or what is wrong with it.
    config: String,
    restart: &'static str,
}

struct Facts {
    sections: Vec<Section>,
    servers: Vec<Server>,
    copies: Vec<Copy>,
    /// What outdated_copies says.
    outdated: Vec<String>,
}

pub fn run(args: Vec<String>) -> Result<(), String> {
    if let Some(extra) = args.first() {
        return Err(format!("doctor takes no arguments, not {extra}"));
    }
    let mut table = process_table().map_err(|why| format!("could not read the process table: {why}"))?;
    if table.is_empty() {
        return Err("could not read the process table: it came back empty".into());
    }
    table.remove(&std::process::id());
    for proc in table.values_mut() {
        if let Some(packages) = npx_packages(&proc.line) {
            proc.line = format!("{} {packages}", proc.line);
        }
    }
    let (sections, servers) = configured();
    let copies = copies(&table, &servers);
    look::logo();
    say(&report(&Facts { sections, servers, copies, outdated: outdated_copies() }));
    Ok(())
}

#[cfg(target_os = "linux")]
fn process_table() -> Result<Table, String> {
    proc_table(Path::new("/proc"), unsafe { libc::geteuid() }).map_err(|err| err.to_string())
}

#[cfg(all(unix, not(target_os = "linux")))]
fn process_table() -> Result<Table, String> {
    let mut ps = std::process::Command::new("/bin/ps");
    // In the C locale, which an app started from the Dock has, ps spells out every byte of ü.
    ps.env("LC_ALL", "en_US.UTF-8").args(["-axww", "-o", "pid=,ppid=,uid=,rss=,args="]);
    let table = ps_table(&output(&mut ps)?, unsafe { libc::geteuid() });
    #[cfg(target_os = "macos")]
    let table = table
        .into_iter()
        .map(|(pid, proc)| (pid, Proc { kb: footprint(pid).unwrap_or(proc.kb), ..proc }))
        .collect();
    Ok(table)
}

/// The Memory column of Activity Monitor. ps only has the resident size, which leaves out what
/// macOS compressed, often more than half of a server nobody calls. None for another user's process.
#[cfg(target_os = "macos")]
fn footprint(pid: u32) -> Option<u64> {
    let mut usage: libc::rusage_info_v0 = unsafe { std::mem::zeroed() };
    let failed = unsafe { libc::proc_pid_rusage(pid.try_into().ok()?, libc::RUSAGE_INFO_V0, (&raw mut usage).cast()) };
    (failed == 0).then_some(usage.ri_phys_footprint / 1024)
}

#[cfg(windows)]
fn process_table() -> Result<Table, String> {
    let windows = std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into());
    let shell = Path::new(&windows).join("System32\\WindowsPowerShell\\v1.0\\powershell.exe");
    let mut shell = std::process::Command::new(shell);
    // Both modules by path, or PowerShell goes through every installed one to find the commands,
    // which took 25 s on Windows ARM.
    shell.args(["-NoProfile", "-NonInteractive", "-Command"]).arg(
        "Import-Module $PSHOME\\Modules\\Microsoft.PowerShell.Utility\\Microsoft.PowerShell.Utility.psd1,\
         $PSHOME\\Modules\\CimCmdlets\\CimCmdlets.psd1; \
         [Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-CimInstance Win32_Process | \
         Select-Object ProcessId,ParentProcessId,WorkingSetSize,CommandLine,@{n='Started';\
         e={if ($_.CreationDate) {$_.CreationDate.ToFileTimeUtc()} else {0}}} | \
         ConvertTo-Json -Compress",
    );
    windows_table(&output(&mut shell)?)
}

#[cfg(not(target_os = "linux"))]
fn output(command: &mut std::process::Command) -> Result<String, String> {
    let program = command.get_program().to_string_lossy().into_owned();
    let done = command
        .stdin(std::process::Stdio::null())
        .output()
        .map_err(|err| format!("could not run {program}: {err}"))?;
    if !done.status.success() {
        return Err(format!("{program} failed ({})", done.status));
    }
    Ok(String::from_utf8_lossy(&done.stdout).into_owned())
}

#[cfg(any(test, all(unix, not(target_os = "linux"))))]
fn ps_table(text: &str, user: u32) -> Table {
    let user = user.to_string();
    let row = |line: &str| {
        let mut rest = line;
        let mut column = || {
            let (word, after) = rest.trim_start().split_once(' ')?;
            rest = after;
            Some(word)
        };
        let (pid, parent, owner, kb) = (column()?, column()?, column()?, column()?);
        let line = if owner == user { rest.trim() } else { "" };
        let proc = Proc { parent: parent.parse().ok()?, kb: kb.parse().ok()?, line: line.into(), started: None };
        Some((pid.parse().ok()?, proc))
    };
    text.lines().filter_map(row).collect()
}

/// /proc and not ps, which slim Docker images don't have.
#[cfg(any(test, target_os = "linux"))]
fn proc_table(root: &Path, user: u32) -> std::io::Result<Table> {
    let user = user.to_string();
    let read = |folder: &Path| {
        // Either read fails when the process exits before it.
        let status = fs::read(folder.join("status")).ok()?;
        let line = fs::read(folder.join("cmdline")).ok()?;
        let status = String::from_utf8_lossy(&status);
        let field = |name| status.lines().find_map(|line| line.strip_prefix(name))?.split_whitespace().next();
        let line = if field("Uid:")? == user { String::from_utf8_lossy(&line).replace('\0', " ") } else { String::new() };
        // Kernel threads have no VmRSS.
        let kb = field("VmRSS:").and_then(|kb| kb.parse().ok()).unwrap_or(0);
        Some(Proc { parent: field("PPid:")?.parse().ok()?, kb, line: line.trim().into(), started: None })
    };
    let folders = fs::read_dir(root)?.flatten();
    Ok(folders.filter_map(|entry| Some((entry.file_name().to_str()?.parse().ok()?, read(&entry.path())?))).collect())
}

#[cfg(any(test, windows))]
fn windows_table(text: &str) -> Result<Table, String> {
    let rows: Vec<&RawValue> = serde_json::from_str(text.trim_start_matches('\u{feff}').trim())
        .map_err(|_| "PowerShell did not answer in JSON")?;
    let row = |raw: &&RawValue| {
        let row: Value = serde_json::from_str(raw.get()).ok()?;
        let number = |name| row.get(name).and_then(Value::as_u64);
        let proc = Proc {
            parent: number("ParentProcessId")?.try_into().ok()?,
            kb: number("WorkingSetSize").unwrap_or(0) / 1024,
            line: row.get("CommandLine").and_then(Value::as_str).unwrap_or_default().into(),
            started: number("Started").filter(|ticks| *ticks > 0),
        };
        Some((number("ProcessId")?.try_into().ok()?, proc))
    };
    Ok(rows.iter().filter_map(row).collect())
}

/// The packages npx installed in the cache folder a command line runs from. npx can die before
/// the node it started, whose line has the name of a bin, and that is often not the package's.
fn npx_packages(line: &str) -> Option<String> {
    let (before, after) = line.split_once("_npx/").or_else(|| line.split_once("_npx\\"))?;
    let folder = after.split(['/', '\\']).next()?;
    let start = before.rfind(" /").max(before.rfind('"')).map_or(0, |at| at + 1);
    let cache = &before[start..];
    if !on_a_local_disk(cache) {
        return None;
    }
    let noted = fs::read_to_string(format!("{cache}_npx/{folder}/package.json")).ok()?;
    let noted: Value = serde_json::from_str(&noted).ok()?;
    let packages = noted.get("_npx")?.get("packages")?.as_array()?;
    Some(packages.iter().filter_map(Value::as_str).collect::<Vec<_>>().join(" "))
}

/// Any program can put a path on its command line. Opening \\host\share would make Windows log in
/// to that host.
pub fn on_a_local_disk(path: &str) -> bool {
    let shared = path.len() > 1 && path.chars().take(2).all(|c| matches!(c, '/' | '\\'));
    Path::new(path).is_absolute() && !shared
}

fn configured() -> (Vec<Section>, Vec<Server>) {
    let (mut sections, mut servers) = (Vec::new(), Vec::new());
    for client in [CLAUDE, CURSOR, VSCODE] {
        let path = client.path();
        let config = if !path.exists() {
            format!("no {}", path.file_name().unwrap_or_default().to_string_lossy())
        } else if let Ok(config) = load(&client) {
            let wrappable = choose("wrap", &client, &config, &[], None).changed;
            let listed = config.servers.iter().map(|(name, entry)| (name, entry, true));
            let projects = if client.title == CLAUDE.title { project_servers(&config.text) } else { Vec::new() };
            let projects: Vec<_> = projects.into_iter().map(|(_, servers)| servers).collect();
            let unlisted = projects.iter().flatten().map(|(name, entry)| (name, entry, false));
            for (name, entry, listed) in listed.chain(unlisted) {
                let remote = entry.get("url").is_some() || entry.get("type").is_some_and(|kind| kind != "stdio");
                if remote {
                    continue;
                }
                let words = stdio_words(entry).unwrap_or_default();
                let own = runner(&words).map(|(_, own)| own.to_vec());
                servers.push(Server {
                    client: client.title,
                    name: name.clone(),
                    wrapped: own.is_some(),
                    own: own.unwrap_or(words),
                    wrappable: listed && wrappable.iter().any(|(known, _)| known == name),
                    listed,
                });
            }
            short(&path)
        } else {
            // Not load's own words: they can quote the file.
            format!("{} is not plain JSON, so its servers are not listed", short(&path))
        };
        sections.push(Section { title: client.title, config, restart: client.restart });
    }
    (sections, servers)
}

/// What `claude mcp add` keeps for one project each, in the same file as the user's servers, with
/// the project's folder.
pub fn project_servers(text: &str) -> Vec<(String, Map<String, Value>)> {
    // Read a level at a time, because a prompt saved beside them can be JSON that serde_json
    // refuses.
    type Level<'a> = BTreeMap<String, &'a RawValue>;
    let whole: Level = serde_json::from_str(text).unwrap_or_default();
    let projects: Level = whole.get("projects").and_then(|raw| serde_json::from_str(raw.get()).ok()).unwrap_or_default();
    let servers = |(folder, project): (String, &RawValue)| {
        let project: Level = serde_json::from_str(project.get()).ok()?;
        Some((folder, serde_json::from_str(project.get("mcpServers")?.get()).ok()?))
    };
    projects.into_iter().filter_map(servers).collect()
}

fn short(path: &Path) -> String {
    match path.strip_prefix(home()) {
        Ok(rest) => Path::new("~").join(rest).display().to_string(),
        Err(_) => path.display().to_string(),
    }
}

const LAUNCHERS: [&str; 14] = [
    "npx", "npm", "pnpm", "pnpx", "yarn", "bun", "bunx", "node", "deno", "uv", "uvx", "python", "py", "cmd",
];
const SHELLS: [&str; 5] = ["sh", "bash", "zsh", "dash", "fish"];

fn base(word: &str) -> &str {
    word.rsplit(['/', '\\']).next().unwrap_or_default()
}

/// python for /usr/bin/python3.12, npx for C:\nodejs\npx.cmd.
pub fn stem(word: &str) -> String {
    let name = base(word).to_lowercase();
    let name = name.strip_suffix(".exe").or(name.strip_suffix(".cmd")).unwrap_or(&name);
    name.trim_end_matches(|c: char| c.is_ascii_digit() || c == '.').to_owned()
}

/// Splits at spaces outside double quotes, which is how Windows keeps a path with spaces whole.
pub fn split(line: &str) -> Vec<String> {
    let mut quoted = false;
    line.split(|c: char| {
        quoted ^= c == '"';
        c.is_whitespace() && !quoted
    })
    .filter(|word| !word.is_empty())
    .map(|word| word.replace('"', ""))
    .collect()
}

/// The words that tell one server's command line from another's. The launchers in front go,
/// since `npx -y` shows up as `npm exec`, and options go because launchers drop their own.
fn telling_words(own: &[String]) -> Vec<&str> {
    let leads = |word: &&String| {
        LAUNCHERS.contains(&stem(word).as_str())
            || ["run", "exec", "dlx", "tool", "x", "/c"].contains(&word.as_str())
            || word.starts_with('-')
    };
    own.iter()
        .skip_while(leads)
        // The client fills in ${VAR}, so only what follows it is known here.
        .map(|word| match word.rsplit_once('}') {
            Some((var, rest)) if var.contains("${") => rest.trim_start_matches(['/', '\\']),
            _ => word,
        })
        .filter(|word| !word.is_empty() && !word.starts_with('-') && !word.contains(['"', '\n']))
        .collect()
}

/// Whether word is in line and not only as a part of a longer one: files is not in profiles,
/// nor @scope/files in @scope/files-extra.
fn holds(line: &str, word: &str) -> bool {
    line.match_indices(word).any(|(at, _)| {
        let before = line[..at].chars().next_back();
        let after = line[at + word.len()..].chars().next();
        before.is_none_or(|c| c.is_whitespace() || "/\\\"".contains(c))
            && after.is_none_or(|c| c.is_whitespace() || c == '"')
    })
}

/// A process as the matching sees it.
struct Seen<'a> {
    words: Vec<String>,
    /// The command line, from the server's own command on when a wrapper runs it.
    text: &'a str,
    wrapper: bool,
}

impl Seen<'_> {
    fn of(proc: &Proc) -> Seen<'_> {
        let words = split(&proc.line);
        let wrapper = runner(&words).is_some();
        let own = proc.line.split_once(" -- ").filter(|_| wrapper).map(|(_, own)| own);
        Seen { words, text: own.unwrap_or(&proc.line), wrapper }
    }

    fn program(&self) -> String {
        self.words.first().map(|word| stem(word)).unwrap_or_default()
    }

    fn runs(&self, server: &Server) -> bool {
        let telling = telling_words(&server.own);
        // Inline code leaves no word to go by, but a wrapper also carries the server's name.
        let Some(package) = telling.first() else { return server.wrapped && self.names(server) };
        if !self.wrapper && !self.could_run(&server.own) {
            return false;
        }
        let unversioned = package.rfind('@').filter(|at| *at > 0).map(|at| &package[..at]);
        let named = holds(self.text, package) || unversioned.is_some_and(|name| holds(self.text, name));
        // npm puts *** in its process title for what looks like a secret.
        let hides = self.text.starts_with("npm ") && self.text.contains("***");
        named && (hides || telling[1..].iter().all(|word| holds(self.text, word)))
    }

    /// Whether this is a wrapper started under the server's name.
    fn names(&self, server: &Server) -> bool {
        self.wrapper && self.words.iter().take_while(|word| *word != "--").any(|word| *word == server.name)
    }

    /// An editor or a grep with the server's name in its arguments is not a copy, and neither is
    /// a shell command an agent runs.
    fn could_run(&self, own: &[String]) -> bool {
        let program = self.program();
        let inline = self.words.get(1).filter(|word| ["-c", "-lc", "-e"].contains(&word.as_str()));
        if inline.is_some() && inline != own.get(1) {
            return false;
        }
        LAUNCHERS.contains(&program.as_str())
            || SHELLS.contains(&program.as_str())
            || program == stem(&own[0])
            || own[0].contains(' ') && self.text.trim_start_matches('"').starts_with(&own[0])
    }

    fn client(&self) -> Option<&'static str> {
        // The paths of the Mac apps have spaces in them, which nothing in ps marks.
        if let Some((bundle, _)) = self.text.split_once(".app/Contents/")
            && bundle.starts_with('/')
            && !bundle.contains(" /")
        {
            match base(bundle) {
                "Cursor" => return Some(CURSOR.title),
                "Visual Studio Code" => return Some(VSCODE.title),
                // The Claude Code inside the desktop app, which is Claude.app itself.
                "claude" => return Some(CLAUDE.title),
                _ => {}
            }
        }
        let first = self.words.first()?.replace('\\', "/");
        let script = self.words.get(1).map(|word| word.replace('\\', "/")).unwrap_or_default();
        let desktop = first.contains("/AnthropicClaude/") || first.contains("/WindowsApps/Claude_");
        let is_claude = |path: &str| ["claude", "claude.exe"].contains(&base(path)) || path.contains("/claude/versions/");
        match self.program().as_str() {
            "cursor" => Some(CURSOR.title),
            "code" => Some(VSCODE.title),
            "node" | "bun" if is_claude(&script) || script.contains("/@anthropic-ai/claude-") => Some(CLAUDE.title),
            _ if is_claude(&first) && !desktop => Some(CLAUDE.title),
            _ => None,
        }
    }
}

fn parent(table: &Table, pid: u32) -> Option<u32> {
    let child = table.get(&pid)?;
    let parent = table.get(&child.parent)?;
    // Windows keeps the pid of a parent that has exited, and can give it to another program.
    let reused = parent.started.zip(child.started).is_some_and(|(parent, child)| parent > child);
    (!reused && child.parent != pid).then_some(child.parent)
}

/// Every process above pid, nearest first.
fn ancestors(table: &Table, pid: u32) -> Vec<u32> {
    let (mut above, mut met, mut at) = (Vec::new(), BTreeSet::from([pid]), pid);
    while let Some(next) = parent(table, at).filter(|next| met.insert(*next)) {
        above.push(next);
        at = next;
    }
    above
}

fn copies(table: &Table, servers: &[Server]) -> Vec<Copy> {
    let seen: BTreeMap<u32, Seen> = table.iter().map(|(pid, proc)| (*pid, Seen::of(proc))).collect();
    let running: BTreeMap<u32, Vec<usize>> = seen
        .iter()
        .map(|(pid, seen)| (*pid, (0..servers.len()).filter(|i| seen.runs(&servers[*i])).collect::<Vec<_>>()))
        .filter(|(_, matches)| !matches.is_empty())
        .collect();
    // `claude mcp serve` is a server when it is in a config.
    let client = |pid: &u32| if running.contains_key(pid) { None } else { seen[pid].client() };
    let mut children: BTreeMap<u32, Vec<u32>> = BTreeMap::new();
    for pid in table.keys() {
        if let Some(parent) = parent(table, *pid) {
            children.entry(parent).or_default().push(*pid);
        }
    }
    let mut copies = Vec::new();
    for (pid, matches) in &running {
        let above = ancestors(table, *pid);
        let under = above.iter().position(|pid| client(pid).is_some());
        // npx, the shell it starts and the server can all match. The top one stands for them.
        if above[..under.unwrap_or(above.len())].iter().any(|pid| running.contains_key(pid)) {
            continue;
        }
        let place = match (under.and_then(|at| client(&above[at])), above.first()) {
            (Some(client), _) => Place::Under(client),
            (None, None | Some(1)) => Place::Left,
            (None, Some(parent)) if ["systemd", "init"].contains(&seen[parent].program().as_str()) => Place::Left,
            _ => Place::Elsewhere,
        };
        let fit = |i: &usize| {
            let (seen, server) = (&seen[pid], &servers[*i]);
            let named = seen.names(server);
            let words = server.own.iter().filter(|word| holds(seen.text, word)).count();
            (place == Place::Under(server.client), named, words, Reverse(*i))
        };
        let Some(server) = matches.iter().copied().max_by_key(fit) else { continue };
        let (mut state, mut kb) = (State::Bare, 0);
        let (mut todo, mut met) = (vec![(*pid, false)], BTreeSet::new());
        while let Some((at, woken)) = todo.pop() {
            if !met.insert(at) {
                continue;
            }
            kb += table[&at].kb;
            let wrapper = seen[&at].wrapper;
            if wrapper {
                state = state.max(State::Asleep);
            } else if woken && seen[&at].program() != "conhost" {
                // Windows puts a conhost.exe under any console program, a sleeping wrapper too.
                state = State::Awake;
            }
            let below = children.get(&at).into_iter().flatten().filter(|pid| client(pid).is_none());
            todo.extend(below.map(|pid| (*pid, woken || wrapper)));
        }
        copies.push(Copy { place, server, state, kb, pid: *pid });
    }
    copies
}

fn mb(copies: &[&Copy]) -> String {
    match (copies.iter().map(|copy| copy.kb).sum::<u64>() + 512) / 1024 {
        0 => "<1 MB".into(),
        mb => format!("{mb} MB"),
    }
}

fn count(copies: &[&Copy]) -> String {
    if copies.len() == 1 { "1 copy".into() } else { format!("{} copies", copies.len()) }
}

fn states(copies: &[&Copy]) -> String {
    let of = |state| copies.iter().filter(|copy| copy.state == state).count();
    let all = [
        (of(State::Bare), Eye::Bare, "bare"),
        (of(State::Asleep), Eye::Asleep, "asleep"),
        (of(State::Awake), Eye::Awake, "awake"),
    ];
    let present: Vec<_> = all.into_iter().filter(|(many, ..)| *many > 0).collect();
    match present[..] {
        [(_, eye, only)] => format!("{}{only}", mark(eye)),
        _ => present.iter().map(|(many, eye, state)| format!("{}{many} {state}", mark(*eye))).collect::<Vec<_>>().join(", "),
    }
}

/// A server's name could hold an escape code for the terminal.
pub fn printable(name: &str) -> String {
    name.replace(char::is_control, "?")
}

/// Everything doctor prints.
fn report(facts: &Facts) -> String {
    let Facts { sections, servers, copies, .. } = facts;
    let placed = |place: Place| copies.iter().filter(|copy| copy.place == place).collect::<Vec<_>>();
    let mut lines = Vec::new();
    for section in sections {
        lines.push(format!("{}  {}", section.title, section.config));
        let here = placed(Place::Under(section.title));
        let listed = servers.iter().filter(|server| server.listed && server.client == section.title);
        let mut names: Vec<&String> = Vec::new();
        for server in listed.chain(here.iter().map(|copy| &servers[copy.server])) {
            if !names.contains(&&server.name) {
                names.push(&server.name);
            }
        }
        let mut rows = Vec::new();
        for known in names {
            let of: Vec<&Copy> = here.iter().copied().filter(|copy| servers[copy.server].name == *known).collect();
            let server = servers.iter().find(|server| server.name == *known && server.client == section.title);
            let own = server.map_or(&[][..], |server| &server.own);
            let row = if !of.is_empty() {
                [count(&of), states(&of), mb(&of)]
            } else if own.is_empty() {
                ["not an entry mcp-nap can read".into(), String::new(), String::new()]
            } else if telling_words(own).is_empty() {
                ["cannot be told from other processes".into(), String::new(), String::new()]
            } else {
                ["not running".into(), String::new(), String::new()]
            };
            rows.push((printable(known), row));
        }
        let wide = |text: &String| look::width(text);
        let first = rows.iter().map(|(name, _)| wide(name)).max().unwrap_or(0);
        let running = || rows.iter().filter(|(_, row)| !row[1].is_empty());
        let second = running().map(|(_, row)| wide(&row[0])).max().unwrap_or(0);
        let third = running().map(|(_, row)| wide(&row[1])).max().unwrap_or(0);
        let fourth = running().map(|(_, row)| wide(&row[2])).max().unwrap_or(0);
        for (name, [copies, state, size]) in &rows {
            // format! would count the colour codes of a mark as columns.
            let pad = " ".repeat(third.saturating_sub(wide(state)));
            let row = format!("  {name:first$}  {copies:second$}  {state}{pad}  {size:>fourth$}");
            lines.push(row.trim_end().to_owned());
        }
    }
    let (left, elsewhere) = (placed(Place::Left), placed(Place::Elsewhere));
    lines.push(String::new());
    if !left.is_empty() {
        lines.push(format!("Left by closed sessions: {}, {}", count(&left), mb(&left)));
        let mut pids: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for copy in &left {
            pids.entry(printable(&servers[copy.server].name)).or_default().push(copy.pid.to_string());
        }
        let width = pids.keys().map(|name| name.chars().count()).max().unwrap_or(0);
        lines.extend(pids.iter().map(|(name, pids)| format!("  {name:width$}  pids {}", pids.join(" "))));
    }
    if !elsewhere.is_empty() {
        lines.push(format!("Under other apps: {}, {}", count(&elsewhere), mb(&elsewhere)));
    }
    let all: Vec<&Copy> = copies.iter().collect();
    if !all.is_empty() {
        lines.push(format!("Total: {}, {}", count(&all), mb(&all)));
        let counted = if cfg!(target_os = "macos") {
            "As in Activity Monitor, compressed memory included."
        } else {
            "Resident memory: pages that processes share count in each, compressed or swapped out ones in none."
        };
        lines.push(format!("  {counted}"));
    }
    lines.push("Not counted: Claude Code plugins, and servers only in a project's own config file.".into());
    lines.push(String::new());
    lines.push(format!("Next: {}", next_step(facts)));
    lines.join("\n")
}

fn next_step(facts: &Facts) -> String {
    let Facts { sections, servers, copies, outdated } = facts;
    if !outdated.is_empty() {
        return outdated.join("\n");
    }
    let bare = || {
        copies.iter().filter(|copy| copy.state == State::Bare && matches!(copy.place, Place::Under(_)))
    };
    let own = |copy: &&Copy| copy.place == Place::Under(servers[copy.server].client);
    let wrappable: BTreeSet<usize> =
        bare().filter(own).map(|copy| copy.server).filter(|i| servers[*i].wrappable).collect();
    if !wrappable.is_empty() {
        let these = if wrappable.len() == 1 { "the bare server" } else { "the bare servers" };
        return format!(
            "`mcp-nap setup` would wrap {these} above, to sleep until a tool is called.\n\
             A sleeping copy holds about 2 MB. setup shows every change and asks first."
        );
    }
    let stale = |section: &&Section| {
        bare().filter(own).any(|copy| copy.place == Place::Under(section.title) && servers[copy.server].wrapped)
    };
    if let Some(section) = sections.iter().find(stale) {
        return format!("the config already wraps servers that still run bare here.\n{}", section.restart);
    }
    let left: Vec<String> =
        copies.iter().filter(|copy| copy.place == Place::Left).map(|copy| copy.pid.to_string()).collect();
    if !left.is_empty() {
        let kill = if cfg!(windows) {
            format!("taskkill /F /T /PID {}", left.join(" /PID "))
        } else {
            format!("kill {}", left.join(" "))
        };
        return format!("no client is above the copies left by closed sessions. If you don't need them:\n{kill}");
    }
    if bare().next().is_some() {
        return "setup leaves these bare servers alone. To wrap one by hand:\n\
                https://github.com/ashuwhy/mcp-nap#any-other-client"
            .into();
    }
    if servers.is_empty() {
        return "nothing to do, there is no stdio server in these configs.".into();
    }
    if copies.is_empty() {
        return "none of these servers is running. Open a client and run this again.".into();
    }
    "nothing to do, no client here runs a bare copy.".into()
}

#[cfg(test)]
mod tests {
    use super::*;

    const NPM: &str = "npm exec @playwright/mcp@latest";
    const CURSOR_APP: &str = "/Applications/Cursor.app/Contents/MacOS/Cursor";

    fn server(client: &'static str, name: &str, own: &str) -> Server {
        let own = split(own);
        Server { client, name: name.into(), own, wrapped: false, wrappable: true, listed: true }
    }

    fn playwright() -> Vec<Server> {
        vec![server(CLAUDE.title, "playwright", "npx -y @playwright/mcp@latest")]
    }

    /// pid, parent, kb, command line
    fn table(rows: &[(u32, u32, u64, &str)]) -> Table {
        let proc = |parent, kb, line: &str| Proc { parent, kb, line: line.into(), started: None };
        rows.iter().map(|(pid, parent, kb, line)| (*pid, proc(*parent, *kb, line))).collect()
    }

    fn runs(line: &str, own: &str) -> bool {
        let table = table(&[(1, 0, 0, line)]);
        Seen::of(&table[&1]).runs(&server(CLAUDE.title, "it", own))
    }

    fn client(line: &str) -> Option<&'static str> {
        Seen::of(&table(&[(1, 0, 0, line)])[&1]).client()
    }

    #[test]
    fn ps_rows_keep_their_spaces_and_hide_other_users_lines() {
        let table = ps_table(
            "    1     0     0  20480 /sbin/launchd\n  950   412   501 102400 npm exec notes  --dir /tmp/größe   \n\
             not a row\n  951   412   501      0 \n",
            501,
        );
        assert_eq!(table.keys().copied().collect::<Vec<_>>(), [1, 950, 951]);
        assert_eq!((table[&1].kb, table[&1].line.as_str()), (20480, ""));
        assert_eq!((table[&950].parent, table[&950].kb), (412, 102400));
        assert_eq!(table[&950].line, "npm exec notes  --dir /tmp/größe");
    }

    #[test]
    fn proc_folders_are_read_and_one_that_vanishes_midway_is_skipped() {
        let root = std::env::temp_dir().join(format!("mcp-nap-proc-{}", std::process::id()));
        let status = |uid| format!("Name:\tno) de\nPPid:\t3\nUid:\t{uid}\t0\t0\t0\nVmRSS:\t   20480 kB\n");
        for (pid, status, cmdline) in [
            ("7", Some(status(501)), Some(&b"node\0srv.js\0\xc3\xbc\0\xff\0\0"[..])),
            ("8", Some(status(501)), None),
            ("9", None, None),
            ("10", Some(status(0)), Some(b"node\0theirs.js\0")),
            ("11", Some("Name:\tkthreadd\nPPid:\t0\nUid:\t501\n".into()), Some(b"")),
            ("self", Some(status(501)), Some(b"node\0")),
        ] {
            fs::create_dir_all(root.join(pid)).unwrap();
            if let Some(text) = status {
                fs::write(root.join(pid).join("status"), text).unwrap();
            }
            if let Some(text) = cmdline {
                fs::write(root.join(pid).join("cmdline"), text).unwrap();
            }
        }
        let table = proc_table(&root, 501).unwrap();
        fs::remove_dir_all(&root).unwrap();
        assert_eq!(table.keys().copied().collect::<Vec<_>>(), [7, 10, 11]);
        assert_eq!((table[&7].parent, table[&7].kb, table[&7].line.as_str()), (3, 20480, "node srv.js ü \u{fffd}"));
        assert_eq!((table[&10].kb, table[&10].line.as_str()), (20480, ""));
        assert_eq!(table[&11].kb, 0);
        assert!(proc_table(&root, 501).is_err());
    }

    #[test]
    fn windows_rows_carry_start_times_and_a_bad_row_is_skipped() {
        let table = windows_table(
            "\u{feff}[{\"ProcessId\":0,\"ParentProcessId\":0,\"WorkingSetSize\":8192,\"CommandLine\":null,\"Started\":0},\
             {\"ProcessId\":900,\"ParentProcessId\":4,\"WorkingSetSize\":2097152,\
             \"CommandLine\":\"\\\"C:\\\\Program Files\\\\nodejs\\\\node.exe\\\" ü.js\",\"Started\":133900000000000000},\
             {\"ProcessId\":\"x\"},{\"ProcessId\":901,\"ParentProcessId\":4,\"CommandLine\":\"\\ud83d\"}]\r\n",
        )
        .unwrap();
        assert_eq!(table.keys().copied().collect::<Vec<_>>(), [0, 900]);
        assert_eq!((table[&0].line.as_str(), table[&0].started), ("", None));
        assert_eq!((table[&900].kb, table[&900].started), (2048, Some(133900000000000000)));
        assert_eq!(table[&900].line, "\"C:\\Program Files\\nodejs\\node.exe\" ü.js");
        assert!(windows_table("Get-CimInstance : Access denied").is_err());
    }

    #[test]
    #[cfg(unix)]
    fn the_live_table_has_this_process_under_its_parent() {
        let table = process_table().unwrap();
        let own = &table[&std::process::id()];
        assert_eq!(own.parent, std::os::unix::process::parent_id());
        assert!(own.kb > 0 && !own.line.is_empty());
    }

    #[test]
    #[cfg(target_os = "macos")]
    fn memory_on_macos_is_the_footprint_and_not_the_resident_size() {
        use std::os::fd::AsRawFd;
        const MB: usize = 1 << 20;
        // Pages of a mapped file are resident, but Activity Monitor leaves them out.
        let path = std::env::temp_dir().join(format!("mcp-nap-mapped-{}", std::process::id()));
        let file = fs::File::create_new(&path).unwrap();
        file.set_len(256 * MB as u64).unwrap();
        let file = fs::File::open(&path).unwrap();
        fs::remove_file(&path).unwrap();
        let (read, shared) = (libc::PROT_READ, libc::MAP_SHARED);
        let mapped = unsafe { libc::mmap(std::ptr::null_mut(), 256 * MB, read, shared, file.as_raw_fd(), 0) };
        assert_ne!(mapped, libc::MAP_FAILED);
        for at in (0..256 * MB).step_by(4096) {
            unsafe { mapped.cast::<u8>().add(at).read_volatile() };
        }
        let written = std::hint::black_box(vec![1u8; 64 * MB]);
        let kb = process_table().unwrap()[&std::process::id()].kb;
        unsafe { libc::munmap(mapped, 256 * MB) };
        drop(written);
        assert!((64 << 10..256 << 10).contains(&kb), "{kb} kB");
    }

    #[test]
    fn a_server_is_found_by_whole_words_behind_any_launcher() {
        for (line, own) in [
            (NPM, "npx -y @playwright/mcp@latest --headless"),
            ("npm exec @scope/files /srv/größe", "npx -y @scope/files /srv/größe"),
            ("C:\\WINDOWS\\system32\\cmd.exe /d /s /c \"npx -y @scope/files\"", "cmd /c npx -y @scope/files"),
            ("\"C:\\Program Files\\nodejs\\node.exe\" \"C:\\n\\npx-cli.js\" -y @scope/files", "npx -y @scope/files"),
            ("/x/Python.app/Contents/MacOS/Python -u /srv/notes.py", "/usr/bin/python3.12 -u /srv/notes.py"),
            ("/bin/bash /srv/start.sh", "/srv/start.sh"),
            ("/usr/bin/python3 /home/me/.local/bin/notes-mcp", "uvx notes-mcp@latest"),
            ("node /home/me/srv/index.js", "node ${HOME}/srv/index.js"),
            ("uv --directory /srv/a run main.py", "uv --directory /srv/a run main.py"),
            ("/x/mcp-nap it --idle 0 -- npx -y @scope/files", "npx -y @scope/files"),
        ] {
            assert!(runs(line, own), "{line}");
        }
        for (line, own) in [
            ("npm exec @scope/files-extra", "npx -y @scope/files"),
            ("npm exec @other/scope-files", "npx -y files"),
            ("npm exec @scope/files /srv/b", "npx -y @scope/files /srv/a"),
            ("vim /srv/notes.py", "python3 /srv/notes.py"),
            ("/bin/zsh -c npx -y @scope/files | head", "npx -y @scope/files"),
            ("/x/mcp-nap files -- npx other", "npx files"),
            ("node server.js", "npx"),
            ("", "npx -y @scope/files"),
        ] {
            assert!(!runs(line, own), "{line}");
        }
    }

    #[test]
    fn arguments_npm_hides_in_its_title_still_match() {
        let own = "npx -y mcp-remote https://u:pw@example.com/x npm_abcdefghijklmnopqrstuvwxyz0123456789";
        assert!(runs("npm exec mcp-remote https://u:***@example.com/x npm_***", own));
        assert!(!runs("npm exec other https://u:***@example.com/x npm_***", own));
    }

    #[test]
    fn a_server_that_outlived_npx_is_known_by_the_package_npx_noted() {
        let cache = std::env::temp_dir().join(format!("mcp nap-npx-{}", std::process::id()));
        let folder = cache.join("_npx").join("ab12");
        fs::create_dir_all(&folder).unwrap();
        fs::write(folder.join("package.json"), r#"{"_npx": {"packages": ["@playwright/mcp@latest"]}}"#).unwrap();
        let bin = folder.join("node_modules").join(".bin").join("playwright-mcp");
        let noted = [format!("node {}", bin.display()), format!("node \"{}\" --x", bin.display())].map(|line| npx_packages(&line));
        fs::remove_dir_all(&cache).unwrap();
        // Unquoted, a Windows path has no start to find.
        assert!(cfg!(windows) || noted[0].as_deref() == Some("@playwright/mcp@latest"));
        assert_eq!(noted[1].as_deref(), Some("@playwright/mcp@latest"));
        assert_eq!(npx_packages("node /gone/_npx/ab12/node_modules/.bin/x"), None);
        assert_eq!(npx_packages("node _npx/"), None);
    }

    #[test]
    fn a_path_from_a_command_line_is_opened_on_a_local_disk_only() {
        for path in ["\\\\host\\share\\", "//host/share/", "/\\host\\share\\", "\\\\?\\UNC\\host\\share\\", "npm/", ""] {
            assert!(!on_a_local_disk(path), "{path}");
        }
        assert!(on_a_local_disk(if cfg!(windows) { "C:\\npm\\" } else { "/home/me/.npm/" }));
    }

    #[test]
    fn clients_are_told_from_the_apps_around_them() {
        for line in [
            "claude --resume",
            "/home/me/.local/bin/claude",
            "/home/me/.local/share/claude/versions/2.1.0 -p",
            "/Users/me/Library/Application Support/Claude/claude-code/a/claude.app/Contents/MacOS/claude --x",
            "\"C:\\Users\\J S\\.local\\bin\\claude.exe\"",
            "node C:\\npm\\node_modules\\@anthropic-ai\\claude-code\\cli.js",
        ] {
            assert_eq!(client(line), Some(CLAUDE.title), "{line}");
        }
        for (line, title) in [
            (CURSOR_APP, CURSOR.title),
            ("/usr/share/cursor/cursor --type=utility", CURSOR.title),
            ("/Applications/Visual Studio Code.app/Contents/MacOS/Electron", VSCODE.title),
            ("\"C:\\Program Files\\Microsoft VS Code\\Code.exe\" --type=utility", VSCODE.title),
        ] {
            assert_eq!(client(line), Some(title), "{line}");
        }
        for line in [
            "",
            "/Applications/Claude.app/Contents/MacOS/Claude",
            "/Applications/Claude.app/Contents/Helpers/disclaimer -- /Users/me/x/claude.app/Contents/MacOS/claude",
            "C:\\Users\\me\\AppData\\Local\\AnthropicClaude\\app-1.0\\claude.exe",
            "/Applications/Visual Studio Code - Insiders.app/Contents/MacOS/Electron",
            "vim /Applications/Cursor.app/Contents/Info.plist",
        ] {
            assert_eq!(client(line), None, "{line}");
        }
    }

    #[test]
    fn an_npx_chain_is_one_copy_with_everything_below_it() {
        let table = table(&[
            (1, 0, 0, ""),
            (10, 1, 300_000, "/home/me/.local/bin/claude"),
            (20, 10, 40_000, NPM),
            (21, 20, 1_000, "sh -c playwright-mcp"),
            (22, 21, 90_000, "node /c/_npx/ab/node_modules/.bin/playwright-mcp @playwright/mcp@latest"),
            (23, 22, 200_000, "/x/Chromium --headless"),
            (30, 10, 7, "/bin/zsh -c ls"),
        ]);
        let one = Copy { place: Place::Under(CLAUDE.title), server: 0, state: State::Bare, kb: 331_000, pid: 20 };
        assert_eq!(copies(&table, &playwright()), [one]);
    }

    #[test]
    fn a_wrapper_with_nothing_below_it_sleeps() {
        let wrapped = "mcp-nap playwright --idle 0 -- npx -y @playwright/mcp@latest";
        let (uvx, own) = (format!("uvx {wrapped}"), format!("/home/me/bin/{wrapped}"));
        let cmd = format!("C:\\Windows\\System32\\cmd.exe /d /s /c \"uvx.cmd {wrapped}\"");
        let table = table(&[
            (10, 1, 0, "claude"),
            (30, 10, 9, &uvx),
            (31, 30, 2, &own),
            (40, 10, 9, &uvx),
            (41, 40, 2, &own),
            (42, 41, 5, NPM),
            (50, 10, 1, &cmd),
            (51, 50, 2, &own),
            (52, 51, 1, "\\??\\C:\\Windows\\system32\\conhost.exe 0x4"),
        ]);
        let found: Vec<_> = copies(&table, &playwright()).iter().map(|c| (c.pid, c.state, c.kb)).collect();
        assert_eq!(found, [(30, State::Asleep, 11), (40, State::Awake, 16), (50, State::Asleep, 4)]);
    }

    #[test]
    fn a_wrapper_around_inline_code_is_known_by_its_name() {
        let own = ["python3", "-c", "FastMCP(\"demo\").run()"].map(String::from).to_vec();
        let demo = Server { client: CLAUDE.title, name: "demo".into(), own, wrapped: true, wrappable: false, listed: true };
        let line = "/home/me/.local/bin/mcp-nap demo -- python3 -c FastMCP(\"demo\").run()";
        let other = "/home/me/.local/bin/mcp-nap other -- python3 -c print()";
        let found = copies(&table(&[(10, 1, 9, "claude"), (11, 10, 2000, line), (12, 10, 2000, other)]), &[demo]);
        assert_eq!(found.iter().map(|copy| copy.pid).collect::<Vec<_>>(), [11]);
    }

    #[test]
    fn the_nearest_client_has_the_copy_and_its_config_names_it() {
        let mut servers = playwright();
        servers.push(server(CURSOR.title, "pw", "npx -y @playwright/mcp@latest"));
        servers.push(server(CURSOR.title, "pw-chrome", "npx @playwright/mcp@latest --browser chrome"));
        servers.push(server(CURSOR.title, "pw-again", "npx -y @playwright/mcp@latest"));
        let table = table(&[
            (50, 1, 0, CURSOR_APP),
            (51, 50, 0, "Cursor Helper (Plugin): extension-host"),
            (52, 51, 0, NPM),
            (53, 51, 0, "npm exec @playwright/mcp@latest --browser chrome"),
            (54, 51, 0, "/x/mcp-nap pw-again -- npx -y @playwright/mcp@latest"),
            (61, 50, 0, "/bin/zsh -il"),
            (62, 61, 0, "claude"),
            (63, 62, 0, NPM),
        ]);
        let found = copies(&table, &servers);
        let found: Vec<_> = found.iter().map(|c| (c.pid, c.place, servers[c.server].name.as_str())).collect();
        let (cursor, claude) = (Place::Under(CURSOR.title), Place::Under(CLAUDE.title));
        assert_eq!(found, [(52, cursor, "pw"), (53, cursor, "pw-chrome"), (54, cursor, "pw-again"), (63, claude, "playwright")]);
    }

    #[test]
    fn only_a_copy_without_a_parent_is_left_behind() {
        let mut table = table(&[
            (1, 0, 0, ""),
            (70, 1, 0, NPM),
            (80, 1, 0, "/opt/homebrew/bin/codex"),
            (71, 80, 0, NPM),
            (72, 999, 0, NPM),
            (76, 1, 0, "/usr/lib/systemd/systemd --user"),
            (75, 76, 0, NPM),
            // explorer.exe got the pid of this copy's client after that one ended.
            (90, 1, 0, "C:\\Windows\\explorer.exe"),
            (91, 90, 0, NPM),
        ]);
        table.get_mut(&90).unwrap().started = Some(200);
        table.get_mut(&91).unwrap().started = Some(100);
        let found: Vec<_> = copies(&table, &playwright()).iter().map(|c| (c.pid, c.place)).collect();
        let left = Place::Left;
        assert_eq!(found, [(70, left), (71, Place::Elsewhere), (72, left), (75, left), (91, left)]);
    }

    #[test]
    fn a_loop_of_parents_ends() {
        let table = table(&[(0, 0, 0, ""), (90, 91, 1, "a"), (91, 90, 1, "b"), (92, 90, 1, NPM), (93, 93, 1, NPM)]);
        assert_eq!(ancestors(&table, 92), [90, 91]);
        assert_eq!(copies(&table, &playwright()).len(), 2);
    }

    fn facts(servers: Vec<Server>, copies: Vec<(Place, usize, State, u64, u32)>) -> Facts {
        let copy = |(place, server, state, kb, pid)| Copy { place, server, state, kb, pid };
        let sections = [CLAUDE, CURSOR]
            .map(|client| Section { title: client.title, config: "~/a.json".into(), restart: client.restart });
        Facts { sections: sections.into(), servers, copies: copies.into_iter().map(copy).collect(), outdated: Vec::new() }
    }

    #[test]
    fn the_report_splits_mixed_states_and_gives_pids_for_orphans_only() {
        let claude = Place::Under(CLAUDE.title);
        let mut servers = playwright();
        servers.push(server(CLAUDE.title, "größe\u{1b}[2J", "npx -y sizes"));
        servers.push(server(CLAUDE.title, "mui", "npx -y @mui/mcp"));
        servers.push(server(CLAUDE.title, "odd", ""));
        servers.push(Server { listed: false, ..server(CLAUDE.title, "one-project", "npx -y other") });
        let text = report(&facts(
            servers,
            vec![
                (claude, 1, State::Awake, 70_000, 13),
                (claude, 1, State::Asleep, 200, 12),
                (claude, 1, State::Bare, 31_000, 11),
                (claude, 0, State::Asleep, 200, 14),
                (Place::Left, 0, State::Bare, 190_000, 4121),
                (Place::Left, 0, State::Bare, 190_000, 5550),
                (Place::Elsewhere, 0, State::Bare, 190_000, 77),
            ],
        ));
        let expected = "\
Claude Code  ~/a.json
  playwright  1 copy    asleep                    <1 MB
  größe?[2J   3 copies  1 bare, 1 asleep, 1 awake  99 MB
  mui         not running
  odd         not an entry mcp-nap can read
Cursor  ~/a.json

Left by closed sessions: 2 copies, 371 MB
  playwright  pids 4121 5550
Under other apps: 1 copy, 186 MB
Total: 7 copies, 656 MB
";
        let note = if cfg!(target_os = "macos") { "As in Activity Monitor, compressed" } else { "Resident memory:" };
        let expected = format!("{expected}  {note}");
        let squeezed = |text: &str| {
            text.lines().map(|l| l.split_whitespace().collect::<Vec<_>>().join(" ")).collect::<Vec<_>>().join("\n")
        };
        assert!(squeezed(&text).starts_with(&squeezed(&expected)), "{text}");
        assert!(!text.contains("one-project") && !text.contains("77\n"), "{text}");
    }

    #[test]
    fn the_next_step_follows_from_what_runs() {
        let (claude, wrapped) = (Place::Under(CLAUDE.title), || Server { wrapped: true, wrappable: false, ..playwright().remove(0) });
        let project = || Server { wrappable: false, ..playwright().remove(0) };
        let left = (Place::Left, 0, State::Bare, 1, 4121);
        for (server, copies, says) in [
            (playwright().remove(0), vec![(claude, 0, State::Bare, 1, 5), left], "`mcp-nap setup`"),
            (wrapped(), vec![(claude, 0, State::Bare, 1, 5), left], "Restart open Claude Code sessions"),
            (wrapped(), vec![(claude, 0, State::Asleep, 1, 5), left], "4121"),
            (project(), vec![(claude, 0, State::Bare, 1, 5)], "by hand"),
            (playwright().remove(0), vec![], "Open a client"),
            (wrapped(), vec![(claude, 0, State::Awake, 1, 5)], "nothing to do"),
        ] {
            let step = next_step(&facts(vec![server], copies));
            assert!(step.contains(says), "{step}");
        }
        assert!(next_step(&facts(vec![], vec![])).contains("no stdio server"));
    }
}
