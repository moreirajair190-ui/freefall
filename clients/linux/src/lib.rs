//! Freefall client for Linux.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Linux backends:
//!
//! - X11 ([`x11`]): full screen from the root window (the default); Private
//!   mode pastes only the bound process's own window pixmaps (Composite,
//!   `_NET_WM_PID` plus the /proc start time) onto a black frame, and fails
//!   closed: a window shows only after the Damage extension reports the app
//!   drew into it. Drive-mode input with XTest. Esc twice from XInput2 raw events.
//! - Wayland ([`portal_dbus`]): the ScreenCast portal (monitor source for full
//!   screen, window source for Private mode) with frames from PipeWire
//!   (`pipewire` feature); drive-mode input through the RemoteDesktop portal;
//!   the GlobalShortcuts portal binds a stop shortcut that stops everything.
//! - Accessibility on both ([`atspi`], [`ax`], [`atspi_dbus`]): AT-SPI over
//!   D-Bus, only the target's own connections (pid plus start time), checked
//!   again for every bus name met while walking. Background mode acts through
//!   Action, EditableText and Component.GrabFocus, never the pointer. Password
//!   text is never read. Full-screen sessions do not touch AT-SPI at all.
//!
//! `platform: "linux"` in session.create comes from the client name (core
//! `platform_of`). User input reaches the session through the core runner's
//! `RunHooks.user_events`; acting modes are refused without a working stop
//! monitor.
//!
//! Everything OS-specific is behind `cfg(target_os = "linux")`; the rules
//! (pixels, ownership, paint tracking, the AT-SPI walk, key maps, event
//! mapping, portal parsing) are pure and tested on any OS.

pub mod atspi;
pub mod ax;
pub mod display;
pub mod input;
pub mod keysyms;
pub mod monitor;
pub mod pixels;
pub mod portal;
pub mod proc;
pub mod target;
pub mod windows;
pub mod winlist;

#[cfg(target_os = "linux")]
pub mod atspi_dbus;
#[cfg(target_os = "linux")]
pub mod portal_dbus;
#[cfg(all(target_os = "linux", feature = "pipewire"))]
pub mod pw;
#[cfg(target_os = "linux")]
pub mod x11;

use freefall_client_core::backend::Backends;
use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};
use freefall_client_core::session::UserMonitor;

use crate::monitor::ChannelMonitor;

pub const CLIENT_NAME: &str = concat!(
    "freefall-linux/",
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
         Press Esc twice to stop everything (on Wayland: the stop shortcut you confirm).",
        a.brain
    )
}

/// The real backends for one run, with the app instance `--private` resolved
/// to and the user-input monitor (None when none could start).
pub struct Real {
    pub backends: Backends,
    pub target: Option<TargetBinding>,
    pub monitor: Option<ChannelMonitor>,
    /// Why no monitor started; folded into the "needs a way to stop" refusal
    /// so a portal error (for example "An app id is required") is visible.
    pub monitor_error: Option<String>,
}

/// Acting modes need a way for the user to stop the agent.
pub fn require_monitor(mode: Mode, monitor: Option<ChannelMonitor>) -> Result<ChannelMonitor, String> {
    match monitor {
        Some(m) => Ok(m),
        None if mode.posts_nothing() => Ok(ChannelMonitor::idle()),
        None => Err(format!(
            "{} mode needs a way to stop the agent (Esc twice on X11, a bound stop shortcut on Wayland), and none is available",
            mode.as_str()
        )),
    }
}

/// The refusal with why the stop monitor did not start (public #906): the
/// portal's own words, such as "An app id is required", instead of only
/// "none is available".
pub fn with_cause(why: String, cause: Option<String>) -> String {
    match cause {
        Some(c) => format!("{why}: {c}"),
        None => why,
    }
}

/// The Linux client's own flag, after the shared ones in `--help`.
pub const MAX_WIDTH_USAGE: &str = "       [--max-width N]  scale screenshots down to at most N px wide (default 1920; \
     1280 helps a slow model on this computer, public #1225)";

/// Smallest and largest `--max-width`.
pub const MAX_WIDTH_RANGE: std::ops::RangeInclusive<u32> = 320..=7680;

/// Take `--max-width N` out of the arguments (the shared parser does not know
/// it): the rest, and the width when given.
pub fn take_max_width(args: Vec<String>) -> Result<(Vec<String>, Option<u32>), String> {
    let mut rest = Vec::with_capacity(args.len());
    let mut width = None;
    let mut it = args.into_iter();
    while let Some(arg) = it.next() {
        if arg != "--max-width" {
            rest.push(arg);
            continue;
        }
        let value = it.next().ok_or("--max-width needs a value")?;
        let w: u32 = value
            .parse()
            .ok()
            .filter(|w| MAX_WIDTH_RANGE.contains(w))
            .ok_or_else(|| {
                format!(
                    "--max-width must be a number from {} to {}",
                    MAX_WIDTH_RANGE.start(),
                    MAX_WIDTH_RANGE.end()
                )
            })?;
        width = Some(w);
    }
    Ok((rest, width))
}

/// Why a target app shows no element list (stderr, after "warning: ").
pub const NO_ELEMENTS_NOTE: &str = "the app's buttons and fields cannot be listed, only its picture";
/// Why background mode cannot start without the accessibility bus.
pub const NO_ACCESSIBILITY: &str =
    "background mode acts through the app's buttons and fields (AT-SPI), which cannot be reached";

/// Helper commands for Freefall for Claude (`freefall desktop`), run alone.
#[derive(Debug, Clone, PartialEq)]
pub enum Helper {
    /// `--list-windows`: the app windows as JSON on stdout.
    ListWindows,
    /// `--dialog TEXT`: a Yes/No question; exit 0 for Yes, 1 for No (or no
    /// answer within `DIALOG_TIMEOUT_S`), 2 where no dialog can be shown.
    Dialog(String),
    /// `--doctor`: what this session offers, as JSON on stdout: the display
    /// server, whether X11 answers and whether the accessibility bus does
    /// (with how many apps are on it). Touches nothing.
    Doctor,
}

/// A question unanswered this long is a No (the brain waits 60 s).
pub const DIALOG_TIMEOUT_S: u32 = 55;
/// The longest question a dialog shows.
pub const DIALOG_MAX_CHARS: usize = 600;
pub const DIALOG_TITLE: &str = "Freefall para Claude";

/// `Some` when the arguments ask for a helper (alone: no other flags).
pub fn helper(args: &[String]) -> Option<Result<Helper, String>> {
    match args.first().map(String::as_str) {
        Some("--list-windows") if args.len() == 1 => Some(Ok(Helper::ListWindows)),
        Some("--list-windows") => Some(Err("--list-windows takes no other arguments".into())),
        Some("--doctor") if args.len() == 1 => Some(Ok(Helper::Doctor)),
        Some("--doctor") => Some(Err("--doctor takes no other arguments".into())),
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
        DIALOG_TIMEOUT_S
    ))
}

/// The dialog programs tried, in order, with their arguments for `text`.
/// "Não" is the default button: Enter or closing the window answers No.
pub fn dialog_commands(text: &str, overlay: Option<(String, String)>) -> Vec<(String, Vec<String>)> {
    let t = DIALOG_TIMEOUT_S.to_string();
    let mut out = Vec::new();
    // Freefall's own card (the floating bar's look), when the extension
    // found GTK 3 for it: exit 0 Sim, 1 Não or timeout, 2 cannot show.
    if let Some((python, script)) = overlay {
        out.push((python, vec!["-I".into(), script, "ask".into(), text.into()]));
    }
    out.extend([
        (
            "zenity".to_string(),
            vec![
                "--question".into(),
                "--no-markup".into(),
                "--default-cancel".into(),
                format!("--title={DIALOG_TITLE}"),
                format!("--text={text}"),
                "--ok-label=Sim".into(),
                "--cancel-label=Não".into(),
                "--width=440".into(),
                format!("--timeout={t}"),
            ],
        ),
        (
            "kdialog".to_string(),
            vec![
                "--title".into(),
                DIALOG_TITLE.into(),
                "--warningyesno".into(),
                text.into(),
                "--yes-label".into(),
                "Sim".into(),
                "--no-label".into(),
                "Não".into(),
            ],
        ),
    ]);
    out
}

/// The card's program from the extension (`FREEFALL_OVERLAY_PYTHON` and
/// `FREEFALL_OVERLAY_SCRIPT`), when both are set.
pub fn overlay_from_env(env: &dyn Fn(&str) -> Option<String>) -> Option<(String, String)> {
    let python = env("FREEFALL_OVERLAY_PYTHON").filter(|s| !s.trim().is_empty())?;
    let script = env("FREEFALL_OVERLAY_SCRIPT").filter(|s| !s.trim().is_empty())?;
    Some((python, script))
}

/// What a dialog program's exit means: Some(true) for Yes, Some(false) for
/// No, Cancel or a timeout (zenity exits 5), None when it could not ask.
pub fn dialog_answer(code: Option<i32>) -> Option<bool> {
    match code {
        Some(0) => Some(true),
        Some(1) | Some(5) => Some(false),
        _ => None,
    }
}

/// Ask a Yes/No question with the first dialog program that can show it.
/// No program, or no answer in time: No.
pub fn ask(text: &str) -> Option<bool> {
    for (program, args) in dialog_commands(text, overlay_from_env(&|k| std::env::var(k).ok())) {
        let mut cmd = std::process::Command::new(&program);
        cmd.args(&args);
        // GLib refuses "Não" unless the locale in effect is UTF-8 and
        // installed (LANG=pt_BR.UTF-8 without that locale fails too, seen on
        // Xvfb 19/12/2026). Every word the dialog shows is ours, so C.UTF-8
        // (built into glibc since 2.35) loses nothing.
        cmd.env("LC_ALL", "C.UTF-8");
        let Ok(mut child) = cmd
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
        else {
            continue;
        };
        // kdialog has no timeout of its own: stop it, a No.
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(DIALOG_TIMEOUT_S as u64 + 1);
        loop {
            match child.try_wait() {
                Ok(Some(status)) => match dialog_answer(status.code()) {
                    Some(answer) => return Some(answer),
                    None => break,
                },
                Ok(None) if std::time::Instant::now() >= deadline => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Some(false);
                }
                Ok(None) => std::thread::sleep(std::time::Duration::from_millis(100)),
                Err(_) => break,
            }
        }
    }
    None
}

/// The windows as `--list-windows` prints them.
pub fn windows_json(windows: &[winlist::Listed]) -> String {
    use freefall_client_core::serde_json::{Value, json};
    let list: Vec<Value> = windows
        .iter()
        .map(|w| {
            json!({"exe": w.exe, "title": w.title, "pid": w.pid, "class": w.class,
                   "minimized": w.minimized, "elevated": w.elevated})
        })
        .collect();
    Value::Array(list).to_string()
}

fn run_helper(h: Helper) -> i32 {
    match h {
        Helper::ListWindows => list_windows(),
        Helper::Doctor => doctor(),
        Helper::Dialog(text) => match ask(&text) {
            Some(true) => 0,
            Some(false) => 1,
            None => {
                eprintln!("no dialog program (zenity or kdialog) could ask");
                2
            }
        },
    }
}

#[cfg(target_os = "linux")]
fn list_windows() -> i32 {
    match x11::X11::connect() {
        Ok(x) => {
            let uid = my_uid();
            println!("{}", windows_json(&winlist::listed(&x.raw_windows(), uid)));
            0
        }
        Err(err) => {
            eprintln!("cannot list windows without X11 (on Wayland only XWayland apps show): {err}");
            2
        }
    }
}

/// `--doctor` as JSON. `x11` and `accessibility` are `Ok(detail)` or the error.
pub fn doctor_json(display: &str, x11: Result<usize, String>, accessibility: Result<usize, String>) -> String {
    use freefall_client_core::serde_json::{Value, json};
    let part = |r: Result<usize, String>, count: &str| -> Value {
        match r {
            Ok(n) => json!({"ok": true, count: n}),
            Err(err) => json!({"ok": false, "error": err}),
        }
    };
    json!({"display": display, "x11": part(x11, "windows"), "accessibility": part(accessibility, "apps")}).to_string()
}

#[cfg(target_os = "linux")]
fn doctor() -> i32 {
    use crate::display::DisplayServer;
    let display = match display::detect(&|k| std::env::var(k).ok()) {
        DisplayServer::X11 => "x11",
        DisplayServer::Wayland => "wayland",
        DisplayServer::None => "none",
    };
    let x = x11::X11::connect().map(|x| winlist::listed(&x.raw_windows(), my_uid()).len());
    let a11y = atspi_dbus::DbusSource::connect().map(|mut source| source.app_names().len());
    println!("{}", doctor_json(display, x, a11y));
    0
}

#[cfg(not(target_os = "linux"))]
fn doctor() -> i32 {
    eprintln!("this helper runs on Linux only");
    2
}

#[cfg(target_os = "linux")]
fn my_uid() -> u32 {
    std::fs::read_to_string("/proc/self/status")
        .ok()
        .as_deref()
        .and_then(winlist::uid_from_status)
        .unwrap_or(u32::MAX)
}

#[cfg(not(target_os = "linux"))]
fn list_windows() -> i32 {
    eprintln!("this helper runs on Linux only");
    2
}

/// A bare launch (no request, not staying) only checks the connection.
pub fn connection_check_only(a: &Args) -> bool {
    a.text.is_none() && a.stay.is_none()
}

/// Run against the brain with the real Linux backends.
pub fn run_real(a: &Args, output: impl FnMut(String)) -> Result<(), String> {
    let real = real_backends(a.mode, a.private.as_deref())?;
    let monitor = require_monitor(a.mode, real.monitor).map_err(|why| with_cause(why, real.monitor_error))?;
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: real.target.unwrap_or(FAKE_TARGET),
        user_events: user_monitor(monitor),
        // What is shared, printed once the user said yes.
        consent: Some(Gate::terminal(a.yes).sharing(disclosure(a))),
        owner_token: None,
        // --confirm ask: a Yes/No dialog (zenity or kdialog) that defaults
        // to No; no dialog program is a No.
        confirmer: Some(Box::new(|summary: &str| ask(&confirm_text(summary)).unwrap_or(false))),
    };
    runner::run_with_output(CLIENT_NAME, a, real.backends, hooks, output)
}

/// The core's `UserMonitor`: the session polls it between brain messages and
/// before every command.
pub fn user_monitor(mut monitor: ChannelMonitor) -> UserMonitor {
    Box::new(move || monitor.drain())
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Linux backends (Linux only).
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
    let (args, max_width) = match take_max_width(args) {
        Ok(split) => split,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if let Some(width) = max_width {
        pixels::set_frame_width(width);
    }
    let a = match runner::parse_args(&args) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            if e.starts_with("usage:") || e.contains("\nusage:") {
                eprintln!("{MAX_WIDTH_USAGE}");
            }
            return 2;
        }
    };
    let print = |line: String| println!("{line}");
    // A run without --text (and without --stay) only checks the connection:
    // it builds no screen backend at all (on Wayland that would open the
    // screen-share dialog and a PipeWire stream), so the fake ones stand in
    // and no frame is sent. A staying client captures for real: the brain's
    // agent drives it.
    let result = if a.fake || connection_check_only(&a) {
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print)
    } else {
        run_real(&a, print)
    };
    runner::exit_code(result)
}

/// The Linux backends for this session.
pub fn real_backends(mode: Mode, private: Option<&str>) -> Result<Real, String> {
    #[cfg(target_os = "linux")]
    {
        linux::build(mode, private)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (mode, private);
        Err("the real Linux backends run on Linux only; use --fake here".into())
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use freefall_client_core::backend::{Accessibility, AxAction, Input};
    use freefall_client_core::privacy::{AxNode, ProcessProbe};
    use freefall_client_core::protocol::AxElement;

    use crate::display::{self, DisplayServer};
    use crate::proc::ProcProbe;
    use crate::target::{self, Candidate};

    /// How long `--private NAME` waits for the app to register on the AT-SPI
    /// bus after `DbusSource::connect` turned accessibility on, and how often
    /// it looks (see [`target::resolve_waiting`]).
    const REGISTER_WAIT: std::time::Duration = std::time::Duration::from_secs(5);
    const REGISTER_POLL: std::time::Duration = std::time::Duration::from_millis(250);

    fn atspi_candidates(src: &mut atspi_dbus::DbusSource, probe: &ProcProbe) -> Vec<Candidate> {
        src.app_names()
            .into_iter()
            .filter_map(|(pid, name)| {
                let start_time = probe.start_time(pid)?;
                let mut names = crate::proc::names(pid);
                names.push(name);
                Some(Candidate {
                    binding: TargetBinding { pid, start_time },
                    names,
                })
            })
            .collect()
    }

    pub fn build(mode: Mode, private: Option<&str>) -> Result<Real, String> {
        let server = display::detect(&|k| std::env::var(k).ok());
        let probe = ProcProbe;
        let (monitor, tx) = ChannelMonitor::new();
        // AT-SPI only with a target app: full screen reads no app's tree, so
        // it neither connects to the accessibility bus nor turns it on.
        // Without the bus, X11 still finds the app by its windows: dry-run
        // and drive go on with the picture alone (no element list), and
        // only background, which acts through the elements, is refused.
        let mut atspi = match private {
            Some(_) => match atspi_dbus::DbusSource::connect() {
                Ok(source) => Some(source),
                Err(err) if server == DisplayServer::X11 && mode != Mode::Background => {
                    eprintln!("warning: {NO_ELEMENTS_NOTE}: {err}");
                    None
                }
                Err(err) => return Err(format!("{NO_ACCESSIBILITY}: {err}")),
            },
            None => None,
        };
        match server {
            DisplayServer::None => Err("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)".into()),
            DisplayServer::X11 => {
                let x = x11::X11::connect()?;
                let target = match private {
                    Some(name) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        let mut candidates = x.candidates(&probe);
                        if let Some(a) = atspi.as_mut() {
                            candidates.extend(atspi_candidates(a, &probe));
                        }
                        candidates
                    })?),
                    None => None,
                };
                if let Some(a) = atspi.as_mut() {
                    // GTK 4 apps only say where a widget is inside its window.
                    let lister = x11::X11::connect()?;
                    a.set_windows(Box::new(move |pid| lister.top_windows(pid)));
                }
                let capture = x11::X11Capture::new(x, target)?;
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(x11::XTestInput::new(x11::X11::connect()?)?)
                } else {
                    Box::new(input::ElementsOnly)
                };
                let (monitor, monitor_error) = match x11::start_monitor(tx) {
                    Ok(()) => (Some(monitor), None),
                    Err(err) => (None, Some(err)),
                };
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
            DisplayServer::Wayland => {
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        atspi_candidates(a, &probe)
                    })?),
                    _ => None,
                };
                let mut session = portal_dbus::Portal::connect()?.start(target.is_some(), mode == Mode::Drive)?;
                let frames = frame_source(session.fd.take().ok_or("no PipeWire remote")?, &session.stream)?;
                let session = std::rc::Rc::new(session);
                let capture = portal_dbus::PortalCapture::new(session.clone(), frames, target);
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(portal_dbus::RemoteInput::new(session))
                } else {
                    Box::new(input::ElementsOnly)
                };
                // No bound stop shortcut means no monitor: acting modes are refused.
                let (monitor, monitor_error) = match portal_dbus::start_shortcut_monitor(tx) {
                    Ok(()) => (Some(monitor), None),
                    Err(err) => (None, Some(err)),
                };
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
        }
    }

    fn ax_backend(atspi: Option<atspi_dbus::DbusSource>) -> Box<dyn Accessibility> {
        match atspi {
            Some(src) => Box::new(ax::AtspiAx::new(src, Box::new(ProcProbe))),
            None => Box::new(NoAccessibility),
        }
    }

    /// Full screen: no target, so no app's tree is ever read.
    struct NoAccessibility;

    impl Accessibility for NoAccessibility {
        fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
            Err("no_target_app".into())
        }
    }

    #[cfg(feature = "pipewire")]
    fn frame_source(
        fd: zbus::zvariant::OwnedFd,
        stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Ok(Box::new(pw::PipeWireFrames::start(fd, stream)?))
    }

    #[cfg(not(feature = "pipewire"))]
    fn frame_source(
        _fd: zbus::zvariant::OwnedFd,
        _stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Err("this build has no PipeWire support (Wayland capture); rebuild with --features pipewire".into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::protocol::platform_of;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn helpers_run_alone() {
        assert_eq!(helper(&s(&["--list-windows"])), Some(Ok(Helper::ListWindows)));
        assert!(matches!(helper(&s(&["--list-windows", "x"])), Some(Err(_))));
        assert_eq!(
            helper(&s(&["--dialog", " Retomar? "])),
            Some(Ok(Helper::Dialog("Retomar?".into())))
        );
        assert!(matches!(helper(&s(&["--dialog", "  "])), Some(Err(_))));
        assert!(matches!(helper(&s(&["--dialog"])), Some(Err(_))));
        assert_eq!(helper(&s(&["--doctor"])), Some(Ok(Helper::Doctor)));
        assert!(matches!(helper(&s(&["--doctor", "x"])), Some(Err(_))));
        assert_eq!(helper(&s(&["--stay"])), None);
        let v: freefall_client_core::serde_json::Value =
            freefall_client_core::serde_json::from_str(&doctor_json("x11", Ok(3), Err("no bus".into()))).unwrap();
        assert_eq!(v["display"], "x11");
        assert_eq!(v["x11"]["windows"], 3);
        assert_eq!(v["accessibility"]["ok"], false);
        assert_eq!(v["accessibility"]["error"], "no bus");
    }

    #[test]
    fn a_long_question_is_cut_and_no_is_the_default() {
        let long = "x".repeat(DIALOG_MAX_CHARS + 50);
        assert_eq!(dialog_text(&long).chars().count(), DIALOG_MAX_CHARS);
        let text = confirm_text("enviar o e-mail");
        assert!(text.contains("enviar o e-mail") && text.contains("55 segundos"));
        let (program, args) = &dialog_commands("Pergunta?", None)[0];
        assert_eq!(program, "zenity");
        assert!(args.contains(&"--default-cancel".to_string()));
        assert!(args.contains(&"--no-markup".to_string()));
        assert!(args.contains(&"--text=Pergunta?".to_string()));
        assert_eq!(dialog_answer(Some(0)), Some(true));
        assert_eq!(dialog_answer(Some(1)), Some(false));
        assert_eq!(dialog_answer(Some(5)), Some(false), "zenity timed out");
        assert_eq!(dialog_answer(Some(255)), None);
        assert_eq!(dialog_answer(None), None);
        let with_card = dialog_commands(
            "Pergunta?",
            Some(("/usr/bin/python3".into(), "/x/freefall_overlay.py".into())),
        );
        assert_eq!(with_card[0].0, "/usr/bin/python3");
        assert_eq!(with_card[0].1, vec!["-I", "/x/freefall_overlay.py", "ask", "Pergunta?"]);
        assert_eq!(with_card[1].0, "zenity");
        let env = |k: &str| match k {
            "FREEFALL_OVERLAY_PYTHON" => Some("/usr/bin/python3".to_string()),
            "FREEFALL_OVERLAY_SCRIPT" => Some(String::new()),
            _ => None,
        };
        assert_eq!(overlay_from_env(&env), None);
    }

    #[test]
    fn staying_captures_for_real() {
        let parse = |v: &[&str]| runner::parse_args(&s(v)).unwrap();
        assert!(connection_check_only(&parse(&[])));
        assert!(!connection_check_only(&parse(&["--text", "hi"])));
        assert!(!connection_check_only(&parse(&["--stay"])));
    }

    #[test]
    fn listed_windows_are_json() {
        let w = winlist::Listed {
            exe: "xed".into(),
            title: "Sem título".into(),
            pid: 7,
            minimized: false,
            elevated: false,
            class: "Xed".into(),
        };
        let v: freefall_client_core::serde_json::Value =
            freefall_client_core::serde_json::from_str(&windows_json(&[w])).unwrap();
        assert_eq!(v[0]["exe"], "xed");
        assert_eq!(v[0]["class"], "Xed");
        assert_eq!(v[0]["minimized"], false);
    }

    #[test]
    fn max_width_is_taken_out_before_the_shared_parser() {
        // public #1225: a slow local model answers with smaller screenshots.
        let (rest, width) = take_max_width(s(&["--mode", "guide", "--max-width", "1280", "--text", "hi"])).unwrap();
        assert_eq!(rest, s(&["--mode", "guide", "--text", "hi"]));
        assert_eq!(width, Some(1280));
        assert!(runner::parse_args(&rest).is_ok(), "the shared parser never sees it");
        let (rest, width) = take_max_width(s(&["--fake"])).unwrap();
        assert_eq!((rest, width), (s(&["--fake"]), None));
        // The last one wins, as for the shared flags.
        assert_eq!(
            take_max_width(s(&["--max-width", "800", "--max-width", "960"]))
                .unwrap()
                .1,
            Some(960)
        );
        for bad in [
            &["--max-width"][..],
            &["--max-width", "0"],
            &["--max-width", "100"],
            &["--max-width", "wide"],
        ] {
            assert!(take_max_width(s(bad)).is_err(), "{bad:?}");
        }
        assert!(MAX_WIDTH_USAGE.contains("--max-width"));
    }

    #[test]
    fn the_frame_width_defaults_to_1920_and_follows_the_flag() {
        assert_eq!(pixels::MAX_FRAME_WIDTH, 1920);
        let before = pixels::frame_width();
        pixels::set_frame_width(1280);
        let canvas = pixels::Canvas::black(1920, 1080);
        let fitted = canvas.fit_width(pixels::frame_width());
        assert_eq!((fitted.width, fitted.height), (960, 540), "a whole factor: 1920 / 2");
        pixels::set_frame_width(before);
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("freefall-linux/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn disclosure_platform_and_the_stop_monitor_rule() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen") && disclosure(&full).contains("Esc twice"));
        let private = runner::parse_args(&["--private".to_string(), "gedit".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the windows of gedit"));
        assert_eq!(platform_of(CLIENT_NAME), Some("linux"));
        assert!(require_monitor(Mode::DryRun, None).is_ok());
        assert!(require_monitor(Mode::Guide, None).is_ok());
        assert!(
            require_monitor(Mode::Background, None)
                .unwrap_err()
                .contains("stop the agent")
        );
        assert!(require_monitor(Mode::Background, Some(ChannelMonitor::new().0)).is_ok());
        // public #906: the portal's reason reaches the refusal.
        let why = require_monitor(Mode::Background, None).unwrap_err();
        let full = with_cause(why.clone(), Some("An app id is required".into()));
        assert!(
            full.starts_with(&why) && full.ends_with(": An app id is required"),
            "{full}"
        );
        assert_eq!(with_cause(why.clone(), None), why);
        let (m, tx) = ChannelMonitor::new();
        let mut poll = user_monitor(m);
        tx.send(monitor::Signal::Stop).unwrap();
        let events = poll();
        assert_eq!(events.len(), 2, "a stop reaches the session as Esc twice");
        assert!(poll().is_empty());
        #[cfg(not(target_os = "linux"))]
        assert!(real_backends(Mode::DryRun, None).err().unwrap().contains("Linux only"));
    }

    #[test]
    fn a_dry_run_without_a_stop_monitor_keeps_running() {
        use freefall_client_core::safety::Decision;
        use freefall_client_core::transport::{Transport, mem_pair};
        use freefall_client_core::{Client, ClientConfig};
        use std::time::Duration;

        // Wayland without GlobalShortcuts, or a cancelled bind dialog: no monitor.
        for mode in [Mode::DryRun, Mode::Guide] {
            let (client_end, mut brain) = mem_pair();
            let created = r#"{"type":"session.created","id":"e","session":"s_1","ts":1.0,"data":{"session":"s_1","brain":"freefall/0.2"}}"#;
            brain.send_text(created.into()).unwrap();
            let mut cfg = ClientConfig::new(CLIENT_NAME);
            cfg.mode = mode;
            let mut c = Client::new(cfg, client_end, fakes::backends(None).0);
            c.set_user_monitor(user_monitor(require_monitor(mode, None).unwrap()));
            c.start(Duration::from_secs(1)).unwrap();
            for frame in 1..=3 {
                assert_eq!(
                    c.poll_user().unwrap(),
                    Decision::Ignore,
                    "{} poll {frame}",
                    mode.as_str()
                );
                assert!(c.capture_once().unwrap(), "{} frame {frame} sent", mode.as_str());
            }
            assert!(!c.stopped());
        }
    }
}
