//! The logo, the eye marks and the colours, for people at a terminal. Anything that reads the
//! output through a pipe gets the plain text and nothing from here.

use std::io::{self, IsTerminal};
use std::sync::OnceLock;

use crate::config::say;

/// The word around the eye. The last two rows of the eye are its lashes: no cell holds both lid
/// and lash, so each cell needs one colour only.
const LOGO: [(&str, &str, &str); 4] = [
    ("██▀██▀█▄ ▄█▀▀█▄ ██▀▀█▄", "██▄▄      ▄▄██", "██▀▀█▄  ▀▀▀█▄ ██▀▀█▄"),
    ("██ ██ ██ ██     ██  ██", " ▀▀████████▀▀ ", "██  ██ ▄█▀▀██ ██  ██"),
    ("██ ██ ██ ▀█▄▄█▀ ██▄▄█▀", " ▄█   ██   █▄ ", "██  ██ ▀█▄▄██ ██▄▄█▀"),
    ("                ██    ", "      ▀▀      ", "              ██    "),
];
const LOGO_WIDTH: u16 = 60;

/// A server's state, as an eye.
#[derive(Clone, Copy)]
pub enum Eye {
    Asleep,
    Awake,
    /// Runs without mcp-nap.
    Bare,
}

impl Eye {
    /// The pupil apart from what is around it. The shapes differ, so they work without colour.
    fn parts(self) -> (&'static str, &'static str, &'static str) {
        match self {
            Eye::Asleep => ("╰┬┬┬╯", "", ""),
            Eye::Awake => ("( ", "●", " )"),
            Eye::Bare => ("  ○  ", "", ""),
        }
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Ink {
    /// Text only: a pipe, a dumb terminal or a console that would print the escape codes.
    Plain,
    Mono,
    Indexed,
    True,
}

fn ink() -> Ink {
    static INK: OnceLock<Ink> = OnceLock::new();
    *INK.get_or_init(|| {
        let set = |name| std::env::var(name).unwrap_or_default();
        if !io::stdout().is_terminal() || set("TERM") == "dumb" || !takes_escapes() {
            Ink::Plain
        } else if std::env::var_os("NO_COLOR").is_some_and(|value| !value.is_empty()) {
            Ink::Mono
        } else if matches!(set("COLORTERM").as_str(), "truecolor" | "24bit") {
            Ink::True
        } else {
            Ink::Indexed
        }
    })
}

/// Prints the logo and an empty line, or on a narrow terminal the name on one line.
pub fn logo() {
    if ink() == Ink::Plain {
        return;
    }
    if columns() < LOGO_WIDTH {
        say(&format!("mcp {}nap", mark(Eye::Asleep)));
    } else {
        for (row, (mcp, eye, nap)) in LOGO.into_iter().enumerate() {
            let eye = if row < 2 { eye.into() } else { amber(eye) };
            say(&format!("{mcp}  {eye}  {nap}"));
        }
    }
    say("");
}

/// The eye and the space after it, or nothing where only text belongs.
pub fn mark(eye: Eye) -> String {
    if ink() == Ink::Plain {
        return String::new();
    }
    let (left, pupil, right) = eye.parts();
    format!("{left}{}{right} ", amber(pupil))
}

pub fn dim(text: &str) -> String {
    paint("2", text)
}

fn amber(text: &str) -> String {
    paint(if ink() == Ink::True { "38;2;255;184;77" } else { "38;5;215" }, text)
}

fn paint(code: &str, text: &str) -> String {
    if text.is_empty() || matches!(ink(), Ink::Plain | Ink::Mono) {
        return text.into();
    }
    format!("\x1b[{code}m{text}\x1b[0m")
}

#[cfg(unix)]
fn takes_escapes() -> bool {
    true
}

/// How wide the terminal is, 0 when it does not say.
#[cfg(unix)]
fn columns() -> u16 {
    let mut size: libc::winsize = unsafe { std::mem::zeroed() };
    unsafe { libc::ioctl(libc::STDOUT_FILENO, libc::TIOCGWINSZ, &mut size) };
    size.ws_col
}

/// Consoles before Windows Terminal print escape codes as text until asked not to.
#[cfg(windows)]
fn takes_escapes() -> bool {
    use std::os::windows::io::{AsRawHandle, RawHandle};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetConsoleMode(console: RawHandle, mode: *mut u32) -> i32;
        fn SetConsoleMode(console: RawHandle, mode: u32) -> i32;
    }
    const ENABLE_VIRTUAL_TERMINAL_PROCESSING: u32 = 4;
    let console = io::stdout().as_raw_handle();
    let mut mode = 0;
    unsafe {
        GetConsoleMode(console, &mut mode) != 0
            && SetConsoleMode(console, mode | ENABLE_VIRTUAL_TERMINAL_PROCESSING) != 0
    }
}

#[cfg(windows)]
fn columns() -> u16 {
    use std::os::windows::io::{AsRawHandle, RawHandle};
    // CONSOLE_SCREEN_BUFFER_INFO: buffer size, cursor, colours, then the window's left, top,
    // right and bottom, and its largest size. The buffer can be wider than the window.
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetConsoleScreenBufferInfo(console: RawHandle, info: *mut [i16; 11]) -> i32;
    }
    let mut info = [0i16; 11];
    if unsafe { GetConsoleScreenBufferInfo(io::stdout().as_raw_handle(), &mut info) } == 0 {
        return 0;
    }
    (info[7] - info[5] + 1) as u16
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_marks_differ_and_take_the_same_room() {
        let marks = [Eye::Asleep, Eye::Awake, Eye::Bare].map(|eye| {
            let (left, pupil, right) = eye.parts();
            format!("{left}{pupil}{right}")
        });
        assert!(marks.iter().all(|mark| mark.chars().count() == 5), "{marks:?}");
        assert!(marks[0] != marks[1] && marks[1] != marks[2] && marks[0] != marks[2]);
    }

    #[test]
    fn the_logo_fits_the_width_it_asks_for() {
        for (mcp, eye, nap) in LOGO {
            assert_eq!(format!("{mcp}  {eye}  {nap}").chars().count(), usize::from(LOGO_WIDTH));
        }
    }
}
