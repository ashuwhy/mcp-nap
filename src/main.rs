//! Stand-in for a stdio MCP server that starts the real one only when a tool is called.
//!
//!     mcp-nap <name> [--idle SECONDS] [--reauth ARG] -- <command> [args...]
//!
//! proxy.rs is that stand-in, config.rs edits the clients' configs to run through it, process.rs
//! starts and ends programs for both, and doctor.rs lists the servers running now. look.rs is
//! what a person at a terminal sees on top of the text.

mod config;
mod doctor;
mod look;
mod process;
mod proxy;

use std::io::Write;

const USAGE: &str = "\
usage: mcp-nap setup [--wrap-new | --remind | --undo] [--yes]
       mcp-nap wrap [NAME...] [--idle SECONDS] [--client cursor|vscode] [--dry-run]
       mcp-nap unwrap [NAME...] [--client cursor|vscode] [--dry-run]
       mcp-nap wrap --project [NAME...] [--idle SECONDS] [--dry-run]
       mcp-nap unwrap --project [NAME...] [--dry-run]
       mcp-nap doctor
       mcp-nap wrap-new
       mcp-nap remind
       mcp-nap <name> [--idle SECONDS] [--reauth ARG] -- <command> [args...]

doctor lists the MCP servers running now and the memory they hold, and changes nothing.
wrap-new and remind are for a Claude Code SessionStart hook: wrap-new wraps the servers added
since the last wrap, remind only names them. setup shows what it would wrap in Claude Code,
Cursor and VS Code, and asks first. With --wrap-new or --remind it also adds that hook to
Claude Code's settings.json; --undo takes it all back, except the copies --project made.
--idle defaults to 600 seconds; wrap and setup use 0 for a browser server. 0 never stops it.
Without --client, wrap and unwrap edit Claude Code's user servers through `claude mcp`.
--project is for the servers in a repo's .mcp.json that you have approved in Claude Code. The
file stays as it is: wrap gives you a private copy of each that runs through mcp-nap, and
unwrap takes the copies out again. When a copy in the repo you are in is out of date, doctor,
wrap-new and remind say so and change nothing about it.";

fn main() {
    let args: Vec<String> =
        std::env::args_os().skip(1).map(|arg| arg.to_string_lossy().into_owned()).collect();
    if let Err(why) = run(args) {
        let _ = writeln!(std::io::stderr(), "{why}");
        std::process::exit(1);
    }
}

fn run(mut args: Vec<String>) -> Result<(), String> {
    let first = args.first().map_or("", String::as_str);
    let asks_help = |arg: Option<&String>| arg.is_some_and(|a| a == "--help" || a == "-h");
    let split = args.iter().position(|arg| arg == "--");
    let is_command =
        matches!(first, "setup" | "wrap" | "unwrap" | "doctor" | "wrap-new" | "remind") && split.is_none();
    if first == "--version" {
        config::say(&format!("mcp-nap {}", env!("CARGO_PKG_VERSION")));
        return Ok(());
    }
    if asks_help(args.first()) || is_command && asks_help(args.get(1)) {
        look::logo();
        config::say(USAGE);
        return Ok(());
    }
    if is_command {
        let command = args.remove(0);
        let done = match command.as_str() {
            "setup" => config::setup(args),
            "doctor" => doctor::run(args),
            "wrap-new" => config::wrap_new(args),
            "remind" => config::remind(args),
            _ => config::rewrite(&command, args),
        };
        return done.map_err(|why| format!("mcp-nap: {why}"));
    }
    let Some(split) = split else { return Err(USAGE.into()) };
    let command = args.split_off(split + 1);
    args.pop();
    let prefixed = |why| format!("mcp-nap: {why}");
    let idle = seconds(&mut args).map_err(prefixed)?.unwrap_or(600);
    let reauth = option(&mut args, "--reauth").map_err(prefixed)?;
    // Only a mark for wrap and unwrap, see FROM in config.rs.
    option(&mut args, "--from").map_err(prefixed)?;
    if args.is_empty() || command.is_empty() {
        return Err(USAGE.into());
    }
    proxy::run(&args[0], command, idle, reauth)
}

/// Takes flag and its value out of args.
fn option(args: &mut Vec<String>, flag: &str) -> Result<Option<String>, String> {
    let Some(at) = args.iter().position(|arg| arg == flag) else { return Ok(None) };
    if at + 1 == args.len() {
        return Err(format!("{flag} needs a value"));
    }
    args.remove(at);
    Ok(Some(args.remove(at)))
}

fn seconds(args: &mut Vec<String>) -> Result<Option<u64>, String> {
    let Some(value) = option(args, "--idle")? else { return Ok(None) };
    match value.parse() {
        Ok(idle) if !value.starts_with('+') => Ok(Some(idle)),
        _ => Err(format!("--idle takes a number of seconds, not {value}")),
    }
}
