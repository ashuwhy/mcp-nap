//! Finding, starting and ending the programs mcp-nap runs.

use std::ffi::OsStr;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, ExitStatus};
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

pub fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn home() -> PathBuf {
    std::env::home_dir().unwrap_or_else(|| PathBuf::from("."))
}

/// A started program and everything it starts in turn. npx is node running the server as a
/// child, and ending npx alone leaves that running, so on Unix each one gets a process group.
pub struct Proc {
    child: Mutex<Child>,
    stdin: Mutex<Option<ChildStdin>>,
    pid: u32,
    /// Set once nothing of it is left. Its id may belong to another program after that.
    #[cfg(unix)]
    over: std::sync::atomic::AtomicBool,
}

impl Proc {
    pub fn spawn(command: &mut Command) -> io::Result<(Proc, Option<std::process::ChildStdout>)> {
        // Claude Code can start mcp-nap in a directory that has since been removed, and node
        // dies at load when it inherits one.
        if std::env::current_dir().is_err() {
            command.current_dir(home());
        }
        #[cfg(unix)]
        std::os::unix::process::CommandExt::process_group(command, 0);
        let mut child = command.spawn()?;
        let (stdin, stdout, pid) = (child.stdin.take(), child.stdout.take(), child.id());
        let proc = Proc {
            child: Mutex::new(child),
            stdin: Mutex::new(stdin),
            pid,
            #[cfg(unix)]
            over: false.into(),
        };
        Ok((proc, stdout))
    }

    pub fn write_line(&self, line: &str) -> io::Result<()> {
        match lock(&self.stdin).as_mut() {
            Some(stdin) => stdin.write_all(format!("{line}\n").as_bytes()),
            None => Err(io::Error::other("the server was stopped")),
        }
    }

    pub fn exited(&self) -> bool {
        !matches!(lock(&self.child).try_wait(), Ok(None))
    }

    /// Asks again and again, because Child::wait would keep everyone else off the lock.
    pub fn wait(&self) -> Option<ExitStatus> {
        loop {
            match lock(&self.child).try_wait() {
                Ok(None) => {}
                Ok(status) => return status,
                Err(_) => return None,
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    /// Closes stdin, which is how MCP asks a server to exit, and ends what is left after grace.
    pub fn stop(&self, grace: Duration) {
        // Held only by a write the server is not reading. The signals below end that too.
        if let Ok(mut stdin) = self.stdin.try_lock() {
            stdin.take();
        }
        if self.gone(grace) {
            return;
        }
        #[cfg(unix)]
        {
            self.signal(libc::SIGTERM);
            if self.gone(Duration::from_millis(500)) {
                return;
            }
        }
        self.kill();
        self.wait();
    }

    pub fn gone(&self, within: Duration) -> bool {
        let deadline = Instant::now() + within;
        let mut pause = Duration::from_millis(5);
        while self.alive() {
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return false;
            }
            std::thread::sleep(pause.min(left));
            pause = (pause * 2).min(Duration::from_millis(100));
        }
        true
    }

    #[cfg(unix)]
    fn alive(&self) -> bool {
        self.signal(0)
    }

    #[cfg(windows)]
    fn alive(&self) -> bool {
        !self.exited()
    }

    #[cfg(unix)]
    pub fn kill(&self) {
        self.signal(libc::SIGKILL);
    }

    #[cfg(windows)]
    pub fn kill(&self) {
        // npx.cmd is cmd.exe running node running the server; kill() would end only cmd.exe.
        let _ = Command::new("taskkill")
            .args(["/F", "/T", "/PID", &self.pid.to_string()])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .status();
    }

    /// Signals the whole group. False once none of it is left. macOS answers EPERM for a group
    /// of zombies, so any error means that.
    #[cfg(unix)]
    fn signal(&self, signum: i32) -> bool {
        use std::sync::atomic::Ordering::Relaxed;
        if self.over.load(Relaxed) {
            return false;
        }
        let leader_exited = self.exited(); // and is reaped by asking
        let some_left = unsafe { libc::killpg(self.pid as i32, signum) == 0 };
        if leader_exited && !some_left {
            self.over.store(true, Relaxed);
        }
        some_left
    }
}

/// Cuts a program loose from this one, so that it goes on when Claude Code ends a hook. Claude
/// Code 2.1.358 ends the hook's group and every descendant it finds by parent id, so the program
/// gets a session of its own and a parent that is gone, and its exit status with that.
#[cfg(unix)]
pub fn cut_loose(command: &mut Command) -> &mut Command {
    let orphan = || unsafe {
        if libc::setsid() == -1 {
            return Err(io::Error::last_os_error());
        }
        match libc::fork() {
            -1 => Err(io::Error::last_os_error()),
            0 => Ok(()),
            _ => libc::_exit(0),
        }
    };
    unsafe { std::os::unix::process::CommandExt::pre_exec(command, orphan) }
}

#[cfg(windows)]
pub fn cut_loose(command: &mut Command) -> &mut Command {
    const CREATE_NEW_PROCESS_GROUP: u32 = 0x200;
    // Not DETACHED_PROCESS: claude.cmd would then open a console window of its own.
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    std::os::windows::process::CommandExt::creation_flags(command, CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
}

pub fn on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH").unwrap_or_default();
    find(name, &path, pathext().as_deref())
}

#[cfg(unix)]
pub fn pathext() -> Option<String> {
    None
}

#[cfg(windows)]
pub fn pathext() -> Option<String> {
    Some(std::env::var("PATHEXT").unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".into()))
}

/// The usual lookup, but never in the working directory: Claude Code starts servers in the
/// project folder, where a cloned repo could plant npx.cmd. pathext is set on Windows only.
pub fn find(name: &str, path: &OsStr, pathext: Option<&str>) -> Option<PathBuf> {
    let extensions: Vec<String> = match pathext {
        None => vec![String::new()],
        Some(list) => {
            let known: Vec<String> =
                list.to_lowercase().split(';').filter(|e| !e.is_empty()).map(String::from).collect();
            if known.iter().any(|e| name.to_lowercase().ends_with(e.as_str())) {
                vec![String::new()]
            } else {
                known
            }
        }
    };
    let usable = |file: &Path| {
        if pathext.is_some() { file.is_file() } else { file.is_file() && executable(file) }
    };
    let in_folder = |folder: &Path| {
        extensions.iter().map(|e| folder.join(format!("{name}{e}"))).find(|file| usable(file))
    };
    if Path::new(name).components().count() > 1 {
        return in_folder(Path::new(""));
    }
    std::env::split_paths(path)
        .filter(|folder| !folder.as_os_str().is_empty() && folder != Path::new("."))
        .find_map(|folder| in_folder(&folder))
}

#[cfg(unix)]
pub fn executable(file: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    std::ffi::CString::new(file.as_os_str().as_bytes())
        .is_ok_and(|path| unsafe { libc::access(path.as_ptr(), libc::X_OK) == 0 })
}

#[cfg(windows)]
pub fn executable(_file: &Path) -> bool {
    false
}

/// Runs `then` with the signal number once, on a thread of its own, when mcp-nap is told to
/// stop. The servers are in groups of their own, so a signal for mcp-nap never reaches them.
#[cfg(unix)]
pub fn on_stop_signal(then: impl FnOnce(i32) + Send + 'static) {
    use std::io::Read;
    use std::os::fd::IntoRawFd;
    use std::os::unix::net::UnixStream;
    use std::sync::atomic::{AtomicI32, Ordering};

    static WAKE: AtomicI32 = AtomicI32::new(-1);
    extern "C" fn note(signum: i32) {
        let byte = signum as u8;
        unsafe { libc::write(WAKE.load(Ordering::Relaxed), (&raw const byte).cast(), 1) };
    }

    let Ok((mut reader, writer)) = UnixStream::pair() else { return };
    WAKE.store(writer.into_raw_fd(), Ordering::Relaxed);
    for signum in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
        unsafe { libc::signal(signum, note as extern "C" fn(i32) as libc::sighandler_t) };
    }
    std::thread::spawn(move || {
        let mut byte = [0];
        if reader.read_exact(&mut byte).is_ok() {
            then(byte[0].into());
        }
    });
}

#[cfg(windows)]
pub fn on_stop_signal(_then: impl FnOnce(i32) + Send + 'static) {}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn windows_lookup_never_takes_a_program_from_the_working_directory() {
        let tmp = std::env::temp_dir().join(format!("mcp-nap-lookup-{}", std::process::id()));
        let (project, bin) = (tmp.join("project"), tmp.join("bin"));
        for folder in [&project, &bin] {
            fs::create_dir_all(folder).unwrap();
            fs::write(folder.join("npx.cmd"), "").unwrap();
        }
        // Node ships a bash script named plain npx next to npx.cmd; CreateProcess can't run it.
        fs::write(bin.join("npx"), "").unwrap();
        fs::write(project.join("planted.cmd"), "").unwrap();
        let before = std::env::current_dir().unwrap();
        std::env::set_current_dir(&project).unwrap();
        let path = std::env::join_paths([Path::new(""), Path::new("."), &bin]).unwrap();
        // A trailing ";" in PATHEXT is common after installers append to it.
        for pathext in [".COM;.EXE;.BAT;.CMD", ".COM;.EXE;.BAT;.CMD;"] {
            assert_eq!(find("npx", &path, Some(pathext)), Some(bin.join("npx.cmd")));
            assert_eq!(find("npx.cmd", &path, Some(pathext)), Some(bin.join("npx.cmd")));
            assert_eq!(find("planted", &path, Some(pathext)), None);
        }
        std::env::set_current_dir(before).unwrap();
        fs::remove_dir_all(tmp).unwrap();
    }
}
