//! Freefall client for Windows.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Windows backends:
//!
//! - capture: Windows.Graphics.Capture. Full screen (the default): one
//!   monitor item. Private mode (opt-in): one item per top-level window of
//!   the bound process (pid plus creation time), composited on black; no
//!   window, no frame ([`frame`], [`winlist`], `win::capture`).
//! - accessibility: UI Automation, one cache request on the target's own
//!   windows; password fields are never read ([`uia`], `win::ax`).
//! - input: UIA patterns (Invoke, Toggle, Select, Value, SetFocus) for
//!   element lines and posted window messages for raw lines in background
//!   mode, never moving the pointer ([`background`]); SendInput tagged with
//!   EVENT_TAG only in drive mode, refused while a modifier is held ([`keys`]).
//! - user monitor: low-level keyboard and mouse hooks; Esc twice stops
//!   everything, user input takes over ([`hooks`], `win::monitor`).
//!
//! Everything that decides something is OS-neutral and tested on any OS.
//! The `win` module only calls the Windows APIs and is compiled on Windows
//! (checked from a Mac with `make check-windows`).

pub mod background;
pub mod brain;
pub mod frame;
pub mod hooks;
pub mod keys;
pub mod uia;
pub mod winlist;

#[cfg(windows)]
pub mod win;

use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};

pub const CLIENT_NAME: &str = concat!(
    "freefall-windows/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown before the first frame: what is shared, with whom, and how to stop.
pub fn disclosure(a: &Args) -> String {
    let what = match &a.private {
        Some(name) => format!("only the windows of {name} (Private mode)"),
        None => "your full screen (display 1)".into(),
    };
    format!(
        "Freefall is sharing {what} with the brain at {} until this run ends. \
         Windows draws a yellow border around what is shared. Press Esc twice to stop everything. \
         Esc twice may not reach Freefall while a window running as administrator has focus; \
         click another window first, or close this terminal to stop.",
        a.brain
    )
}

/// One-shot helpers for Freefall for Claude Desktop, run instead of a session.
#[derive(Debug, Clone, PartialEq)]
pub enum Helper {
    /// `--list-windows`: the app windows as JSON on stdout.
    ListWindows,
    /// `--dialog TEXT`: a Yes/No question; exit 0 for Yes, 1 for No (or no
    /// answer within `DIALOG_TIMEOUT_MS`), 2 where there is no dialog.
    Dialog(String),
}

/// A question unanswered this long is a No (the brain waits 60 s).
pub const DIALOG_TIMEOUT_MS: u32 = 55_000;
/// The longest question a dialog shows.
pub const DIALOG_MAX_CHARS: usize = 600;

/// `Some` when the arguments ask for a helper (alone: no other flags).
pub fn helper(args: &[String]) -> Option<Result<Helper, String>> {
    match args.first().map(String::as_str) {
        Some("--list-windows") if args.len() == 1 => Some(Ok(Helper::ListWindows)),
        Some("--list-windows") => Some(Err("--list-windows takes no other arguments".into())),
        Some("--dialog") => Some(match args {
            [_, text] if !text.trim().is_empty() => Ok(Helper::Dialog(dialog_text(text))),
            _ => Err("--dialog takes one non-empty question".into()),
        }),
        _ => None,
    }
}

/// The question as shown: at most `DIALOG_MAX_CHARS` characters.
pub fn dialog_text(text: &str) -> String {
    let text = text.trim();
    if text.chars().count() <= DIALOG_MAX_CHARS {
        return text.to_string();
    }
    let mut cut: String = text.chars().take(DIALOG_MAX_CHARS - 1).collect();
    cut.push('…');
    cut
}

/// What a confirmation dialog says for the brain's `summary`.
pub fn confirm_text(summary: &str) -> String {
    dialog_text(&format!(
        "O Claude quer fazer isto no seu computador:\n\n{}\n\nPermitir? Sem resposta em {} segundos, a resposta é Não.",
        summary.trim(),
        DIALOG_TIMEOUT_MS / 1000
    ))
}

/// The windows as `--list-windows` prints them.
pub fn windows_json(windows: &[winlist::Listed]) -> String {
    use freefall_client_core::serde_json::{Value, json};
    let list: Vec<Value> = windows
        .iter()
        .map(|w| {
            json!({"exe": w.exe, "title": w.title, "pid": w.pid,
                   "minimized": w.minimized, "elevated": w.elevated})
        })
        .collect();
    Value::Array(list).to_string()
}

fn run_helper(h: Helper) -> i32 {
    #[cfg(windows)]
    {
        match h {
            Helper::ListWindows => {
                println!("{}", windows_json(&win::list_windows()));
                0
            }
            Helper::Dialog(text) => {
                if win::dialog::ask(&text, DIALOG_TIMEOUT_MS) {
                    0
                } else {
                    1
                }
            }
        }
    }
    #[cfg(not(windows))]
    {
        let _ = h;
        eprintln!("this helper runs on Windows only");
        2
    }
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Windows backends (Windows only).
pub fn main() -> i32 {
    let args: Vec<String> = std::env::args().skip(1).collect();
    match helper(&args) {
        Some(Ok(h)) => return run_helper(h),
        Some(Err(e)) => {
            eprintln!("{e}");
            return 2;
        }
        None => {}
    }
    let a = match runner::parse_args(&args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let print = |line: String| println!("{line}");
    let result = if a.fake {
        // --fake never starts a brain: it is the Start menu entry's check
        // for one that already answers.
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print).map_err(explain)
    } else {
        run_real(&a, print)
    };
    runner::exit_code(result)
}

/// A real run, with the bundled brain started first when none listens
/// (public #1213), before anything is shared.
fn run_real(a: &Args, print: impl FnMut(String)) -> Result<(), String> {
    let exe = std::env::current_exe().unwrap_or_default();
    let ensured = brain::ensure(&a.brain, &exe, brain::START_WAIT)?;
    let mut started = ensured.started;
    if let Some(b) = &started {
        for note in b.notes() {
            eprintln!("brain: {note}");
        }
    }
    // The brain may listen on the next free port (another program held the asked one).
    let a = &Args {
        brain: ensured.url,
        ..a.clone()
    };
    let owner_token = ensured.owner_token;
    // A run without --text (and without --stay) only checks the connection:
    // no capture backend, no input hooks; the fake ones stand in and no frame
    // is sent. It still proves the token of the brain this run started. A
    // staying client captures for real: the brain's agent drives it.
    let result = if connection_check_only(a) {
        let backends = fakes::backends(None).0;
        let hooks = RunHooks {
            owner_token,
            ..RunHooks::fake()
        };
        runner::run_with_output(CLIENT_NAME, a, backends, hooks, print)
    } else {
        real(a, owner_token, print)
    };
    match &mut started {
        // The brain this run started: if it died, its own output says why.
        Some(b) => result.map_err(|e| match b.exited() {
            Some(why) => format!("{e}\n{why}"),
            None => e,
        }),
        None => result.map_err(explain),
    }
}

/// A bare launch (no request, not staying) only checks the connection.
pub fn connection_check_only(a: &Args) -> bool {
    a.text.is_none() && a.stay.is_none()
}

/// "cannot reach the brain" alone does not say what to do: add how to start
/// one. Only for a brain this run did not start.
pub fn explain(error: String) -> String {
    if error.starts_with("cannot reach the brain:") {
        format!("{error}\n{}", brain::START_HINT)
    } else {
        error
    }
}

#[cfg(windows)]
fn real(a: &Args, owner_token: Option<String>, output: impl FnMut(String)) -> Result<(), String> {
    win::init()?;
    let target = a.private.as_deref().map(win::find_target).transpose()?;
    let backends = win::backends(target, a.mode == freefall_client_core::protocol::Mode::Background)?;
    let monitor = win::monitor::Monitor::start()?;
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: target.unwrap_or(FAKE_TARGET),
        // The session owns the monitor; the hooks come off when it ends.
        user_events: Box::new(move || monitor.drain()),
        // What is shared, printed once the user said yes.
        consent: Some(Gate::terminal(a.yes).sharing(disclosure(a))),
        owner_token,
        // --confirm ask: a Yes/No dialog that defaults to No.
        confirmer: Some(Box::new(|summary: &str| {
            win::dialog::ask(&confirm_text(summary), DIALOG_TIMEOUT_MS)
        })),
    };
    runner::run_with_output(CLIENT_NAME, a, backends, hooks, output)
}

#[cfg(not(windows))]
fn real(a: &Args, owner_token: Option<String>, _: impl FnMut(String)) -> Result<(), String> {
    let _ = RunHooks {
        target: FAKE_TARGET,
        user_events: Box::new(Vec::new),
        consent: Some(Gate::terminal(a.yes)),
        owner_token,
        confirmer: None,
    };
    Err("the real Windows backends run on Windows only; use --fake here".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn helpers_run_alone() {
        let v = |args: &[&str]| args.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert_eq!(helper(&v(&["--list-windows"])), Some(Ok(Helper::ListWindows)));
        assert!(matches!(helper(&v(&["--list-windows", "--fake"])), Some(Err(_))));
        assert_eq!(
            helper(&v(&["--dialog", "Retomar?"])),
            Some(Ok(Helper::Dialog("Retomar?".into())))
        );
        assert!(matches!(helper(&v(&["--dialog"])), Some(Err(_))));
        assert!(matches!(helper(&v(&["--dialog", "  "])), Some(Err(_))));
        assert!(matches!(helper(&v(&["--dialog", "a", "b"])), Some(Err(_))));
        assert_eq!(helper(&v(&["--fake", "--stay"])), None, "a session, not a helper");
        assert_eq!(helper(&v(&[])), None);
    }

    #[test]
    fn dialog_text_is_bounded_and_names_the_timeout() {
        let long = "x".repeat(2000);
        let shown = dialog_text(&long);
        assert_eq!(shown.chars().count(), DIALOG_MAX_CHARS);
        assert!(shown.ends_with('…'));
        let q = confirm_text("press #3 (button \"Send\")");
        assert!(q.contains("press #3 (button \"Send\")") && q.contains("55 segundos") && q.contains("Não"));
    }

    #[test]
    fn the_window_list_is_json_python_reads() {
        let w = winlist::Listed {
            exe: "notepad".into(),
            title: "Sem título \"x\"".into(),
            pid: 7,
            minimized: false,
            elevated: true,
        };
        let v: freefall_client_core::serde_json::Value =
            freefall_client_core::serde_json::from_str(&windows_json(&[w])).unwrap();
        assert_eq!(v[0]["exe"], "notepad");
        assert_eq!(v[0]["title"], "Sem título \"x\"");
        assert_eq!(v[0]["elevated"], true);
        assert_eq!(windows_json(&[]), "[]");
    }

    #[test]
    fn only_a_bare_launch_is_a_connection_check() {
        let args = |v: &[&str]| runner::parse_args(&v.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap();
        assert!(connection_check_only(&args(&[])));
        assert!(!connection_check_only(&args(&["--text", "hi"])));
        assert!(
            !connection_check_only(&args(&["--stay"])),
            "a staying client must use the real capture, not the fake one"
        );
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-windows/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn the_disclosure_names_what_is_shared() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen"));
        assert!(disclosure(&full).contains("Esc twice"));
        assert!(
            disclosure(&full).contains("running as administrator has focus"),
            "the hooks' known gap is said"
        );
        let private = runner::parse_args(&["--private".to_string(), "notepad".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the windows of notepad"));
    }

    #[test]
    fn a_refused_brain_says_how_to_start_one() {
        let refused = "cannot reach the brain: connection refused (os error 10061)".to_string();
        let explained = explain(refused.clone());
        assert!(explained.starts_with(&refused));
        assert!(explained.contains("freefall-brain.cmd"), "{explained}");
        assert!(explained.contains("--port"), "{explained}");
        let other = "handshake failed: bad response".to_string();
        assert_eq!(explain(other.clone()), other);
    }

    #[test]
    fn real_backends_say_where_they_run() {
        #[cfg(not(windows))]
        assert!(
            real(&runner::parse_args(&[]).unwrap(), None, |_| {})
                .unwrap_err()
                .contains("Windows only")
        );
    }
}
