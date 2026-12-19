//! The app windows `--list-windows` prints for Freefall for Claude: what a
//! person sees in the taskbar (Cinnamon's window list, GNOME's dash), not
//! docks, desktops, menus or tooltips. Pure: the X11 backend fills
//! [`RawWindow`] from `_NET_CLIENT_LIST` and each window's properties.

/// At most this many windows are listed.
pub const MAX_LISTED: usize = 60;

/// One managed window as X11 describes it.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct RawWindow {
    pub pid: Option<u32>,
    /// `_NET_WM_NAME` (UTF-8), else `WM_NAME`.
    pub title: String,
    /// `WM_CLASS` instance and class, in that order.
    pub class: Vec<String>,
    /// `_NET_WM_WINDOW_TYPE` names without the prefix ("NORMAL", "DOCK", ...).
    pub types: Vec<String>,
    /// `_NET_WM_STATE` names without the prefix ("HIDDEN", "SKIP_TASKBAR", ...).
    pub states: Vec<String>,
    /// The process: executable file name, `comm`, and its real user id.
    pub exe: Option<String>,
    pub comm: Option<String>,
    pub uid: Option<u32>,
}

/// One window as listed.
#[derive(Debug, Clone, PartialEq)]
pub struct Listed {
    /// The name `--private` binds and the brain shows: the executable's file
    /// name, else `comm`, else the WM_CLASS instance.
    pub exe: String,
    pub title: String,
    pub pid: u32,
    pub minimized: bool,
    /// Runs as another user than this session (root, for example): Freefall
    /// does not act in it.
    pub elevated: bool,
    /// The WM_CLASS class ("Gnome-terminal", "Google-chrome").
    pub class: String,
}

/// Window types a taskbar shows. A window without `_NET_WM_WINDOW_TYPE` is
/// a normal one (EWMH).
fn is_app_window(types: &[String]) -> bool {
    types.is_empty() || types.iter().any(|t| t == "NORMAL" || t == "DIALOG")
}

/// Interpreters and launchers: their file name says nothing about the app
/// (a Python program shows as "python3"), so comm or WM_CLASS names it.
fn generic(exe: &str) -> bool {
    let base = exe.trim_end_matches(|c: char| c.is_ascii_digit() || c == '.');
    matches!(
        base,
        "python" | "perl" | "ruby" | "node" | "java" | "bash" | "sh" | "electron" | "mono" | "gjs" | "env"
    )
}

/// The listed name for a window's process.
pub fn app_name(w: &RawWindow) -> Option<String> {
    let class = w.class.first().filter(|s| !s.is_empty()).map(|s| s.to_lowercase());
    match (&w.exe, &w.comm) {
        (Some(exe), _) if !exe.is_empty() && !generic(exe) => Some(exe.clone()),
        (_, Some(comm)) if !comm.is_empty() && !generic(comm) => Some(comm.clone()),
        _ => class.or_else(|| w.exe.clone()).filter(|s| !s.is_empty()),
    }
}

/// The windows to list, in the order given (bottom to top), at most
/// [`MAX_LISTED`] of the topmost. `my_uid` is this session's user.
pub fn listed(raw: &[RawWindow], my_uid: u32) -> Vec<Listed> {
    let mut out: Vec<Listed> = raw
        .iter()
        .filter(|w| is_app_window(&w.types))
        .filter(|w| !w.states.iter().any(|s| s == "SKIP_TASKBAR"))
        .filter(|w| !w.title.trim().is_empty())
        .filter_map(|w| {
            let pid = w.pid?;
            Some(Listed {
                exe: app_name(w)?,
                title: w.title.trim().to_string(),
                pid,
                minimized: w.states.iter().any(|s| s == "HIDDEN"),
                elevated: w.uid.is_some_and(|u| u != my_uid),
                class: w.class.get(1).cloned().unwrap_or_default(),
            })
        })
        .collect();
    if out.len() > MAX_LISTED {
        out.drain(..out.len() - MAX_LISTED);
    }
    out
}

/// The real user id in a `/proc/PID/status` text (first field of `Uid:`).
pub fn uid_from_status(status: &str) -> Option<u32> {
    status
        .lines()
        .find_map(|l| l.strip_prefix("Uid:"))
        .and_then(|rest| rest.split_whitespace().next())
        .and_then(|u| u.parse().ok())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn win(pid: u32, exe: &str, title: &str) -> RawWindow {
        RawWindow {
            pid: Some(pid),
            title: title.into(),
            class: vec![exe.into(), format!("{exe}-class")],
            exe: Some(exe.into()),
            comm: Some(exe.into()),
            uid: Some(1000),
            ..RawWindow::default()
        }
    }

    #[test]
    fn lists_what_a_taskbar_shows() {
        let mut dock = win(2, "cinnamon", "Painel");
        dock.types = vec!["DOCK".into()];
        let mut desktop = win(3, "nemo-desktop", "Área de trabalho");
        desktop.types = vec!["DESKTOP".into()];
        let mut skip = win(4, "plank", "plank");
        skip.states = vec!["SKIP_TASKBAR".into()];
        let untitled = win(5, "xed", "  ");
        let mut no_pid = win(6, "xterm", "xterm");
        no_pid.pid = None;
        let mut dialog = win(7, "xed", "Salvar como");
        dialog.types = vec!["DIALOG".into()];
        let mut hidden = win(8, "chrome", "Google - Google Chrome");
        hidden.states = vec!["HIDDEN".into(), "MAXIMIZED_VERT".into()];
        let raw = vec![
            win(1, "xed", "Sem título 1 - Editor de texto"),
            dock,
            desktop,
            skip,
            untitled,
            no_pid,
            dialog,
            hidden,
        ];
        let l = listed(&raw, 1000);
        let names: Vec<(&str, u32, bool)> = l.iter().map(|w| (w.exe.as_str(), w.pid, w.minimized)).collect();
        assert_eq!(names, vec![("xed", 1, false), ("xed", 7, false), ("chrome", 8, true)]);
        assert_eq!(l[0].class, "xed-class");
        assert!(l.iter().all(|w| !w.elevated));
    }

    #[test]
    fn another_users_window_is_marked_elevated() {
        let mut root = win(9, "synaptic", "Gerenciador de pacotes Synaptic");
        root.uid = Some(0);
        let l = listed(&[root], 1000);
        assert!(l[0].elevated);
    }

    #[test]
    fn an_interpreter_is_named_by_its_program() {
        let mut py = win(10, "python3.12", "Gerenciador de atualizações");
        py.comm = Some("mintUpdate".into());
        assert_eq!(app_name(&py).as_deref(), Some("mintUpdate"));
        py.comm = Some("python3".into());
        py.class = vec!["mintupdate".into(), "MintUpdate".into()];
        assert_eq!(app_name(&py).as_deref(), Some("mintupdate"));
        let chrome = win(11, "chrome", "x");
        assert_eq!(app_name(&chrome).as_deref(), Some("chrome"));
    }

    #[test]
    fn keeps_the_topmost_when_there_are_too_many() {
        let raw: Vec<RawWindow> = (0..MAX_LISTED as u32 + 5)
            .map(|i| win(i + 1, "xterm", &format!("t{i}")))
            .collect();
        let l = listed(&raw, 1000);
        assert_eq!(l.len(), MAX_LISTED);
        assert_eq!(l.last().unwrap().pid, MAX_LISTED as u32 + 5);
        assert_eq!(l[0].pid, 6);
    }

    #[test]
    fn reads_the_real_uid() {
        let status = "Name:\tsynaptic\nUmask:\t0022\nUid:\t0\t0\t0\t0\nGid:\t0\t0\t0\t0\n";
        assert_eq!(uid_from_status(status), Some(0));
        assert_eq!(uid_from_status("Name: x\n"), None);
    }
}
