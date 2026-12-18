//! A native Yes/No question for Freefall for Claude Desktop: confirmations
//! (`--confirm ask`) and the resume after Esc twice (`--dialog`). Always on
//! top, No is the default button, and no answer within the timeout is a No.
//! Only the person at the computer can answer it: nothing in Freefall clicks
//! its buttons, and the agent's own input never reaches it (the client posts
//! input to the target app or, in Drive, only while a batch runs).

use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::WindowsAndMessaging::{
    EnumThreadWindows, GetClassNameW, IDNO, IDYES, KillTimer, MB_DEFBUTTON2, MB_ICONWARNING, MB_SETFOREGROUND,
    MB_SYSTEMMODAL, MB_TOPMOST, MB_YESNO, MessageBoxW, PostMessageW, SetTimer, WM_COMMAND,
};
use windows::core::{BOOL, HSTRING};

pub const TITLE: &str = "Freefall para Claude";
/// The class of every dialog box, message boxes included.
const DIALOG_CLASS: &str = "#32770";

/// True only when the user pressed Yes within `timeout_ms`.
pub fn ask(text: &str, timeout_ms: u32) -> bool {
    // SAFETY: a modal message box on this thread. The thread timer fires
    // inside its message loop (DispatchMessage calls `time_out`), which
    // presses No on this thread's dialog; the timer is killed afterwards.
    unsafe {
        let timer = SetTimer(None, 0, timeout_ms, Some(time_out));
        let answer = MessageBoxW(
            None,
            &HSTRING::from(text),
            &HSTRING::from(TITLE),
            MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_TOPMOST | MB_SETFOREGROUND | MB_SYSTEMMODAL,
        );
        if timer != 0 {
            let _ = KillTimer(None, timer);
        }
        answer == IDYES
    }
}

unsafe extern "system" fn time_out(_: HWND, _: u32, _: usize, _: u32) {
    // SAFETY: enumerates this thread's own windows only.
    unsafe {
        let _ = EnumThreadWindows(GetCurrentThreadId(), Some(press_no), LPARAM(0));
    }
}

unsafe extern "system" fn press_no(hwnd: HWND, _: LPARAM) -> BOOL {
    let mut buf = [0u16; 32];
    // SAFETY: buf is a valid out buffer; hwnd is one of this thread's windows.
    let n = unsafe { GetClassNameW(hwnd, &mut buf) };
    if String::from_utf16_lossy(&buf[..n.max(0) as usize]) == DIALOG_CLASS {
        // SAFETY: a message to our own message box: the same as pressing No.
        unsafe {
            let _ = PostMessageW(Some(hwnd), WM_COMMAND, WPARAM(IDNO.0 as usize), LPARAM(0));
        }
        return BOOL(0); // done: stop enumerating
    }
    BOOL(1)
}
