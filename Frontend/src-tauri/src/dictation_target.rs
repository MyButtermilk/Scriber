//! Ephemeral identity for a single hotkey press. Never read a window title,
//! expose this data to a WebView, persist it, or include it in diagnostics.

use serde::Serialize;
use serde_json::{json, Value};

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DictationTarget {
    process_id: u32,
    #[serde(rename = "processCreationTime100ns")]
    process_creation_time_100ns: u64,
    window_handle: usize,
}

#[cfg(windows)]
pub(crate) fn capture(expected_window: Option<usize>) -> Option<DictationTarget> {
    use windows_sys::Win32::{
        Foundation::{CloseHandle, FILETIME},
        System::Threading::{GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION},
        UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowThreadProcessId},
    };

    // Sample before queuing any work. A denied query, a disappearing window
    // or a focus race gives a history-only session, never a later re-sample.
    unsafe {
        let window = GetForegroundWindow();
        if window.is_null() || expected_window.is_some_and(|expected| expected != window as usize) {
            return None;
        }
        let mut process_id = 0;
        if GetWindowThreadProcessId(window, &mut process_id) == 0
            || process_id == 0
            || process_id == std::process::id()
        {
            return None;
        }
        let process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, process_id);
        if process.is_null() {
            return None;
        }
        let mut created = FILETIME::default();
        let mut exited = FILETIME::default();
        let mut kernel = FILETIME::default();
        let mut user = FILETIME::default();
        let ok = GetProcessTimes(process, &mut created, &mut exited, &mut kernel, &mut user);
        CloseHandle(process);
        let mut still_owned_by = 0;
        let created = (u64::from(created.dwHighDateTime) << 32) | u64::from(created.dwLowDateTime);
        if ok == 0
            || created == 0
            || GetWindowThreadProcessId(window, &mut still_owned_by) == 0
            || still_owned_by != process_id
            || GetForegroundWindow() != window
        {
            return None;
        }
        Some(DictationTarget {
            process_id,
            process_creation_time_100ns: created,
            window_handle: window as usize,
        })
    }
}

#[cfg(not(windows))]
pub(crate) fn capture(_expected_window: Option<usize>) -> Option<DictationTarget> {
    None
}

pub(crate) fn start_body(path: &str, target: Option<DictationTarget>) -> Option<Value> {
    match path {
        "/api/live-mic/start" | "/api/live-mic/toggle" | "/api/live-mic/toggle-post-processing" => {
            target.map(|target| json!({"dictationTarget": target}))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_dictation_starts_carry_the_exact_native_identity() {
        let target = DictationTarget {
            process_id: 321,
            process_creation_time_100ns: 134_567_890_123_456_789,
            window_handle: 66325,
        };
        for path in [
            "/api/live-mic/start",
            "/api/live-mic/toggle",
            "/api/live-mic/toggle-post-processing",
        ] {
            assert_eq!(
                start_body(path, Some(target)),
                Some(json!({"dictationTarget": {
                    "processId": 321,
                    "processCreationTime100ns": 134_567_890_123_456_789_u64,
                    "windowHandle": 66325
                }}))
            );
            assert!(start_body(path, None).is_none());
        }
        assert!(start_body("/api/live-mic/stop-request", Some(target)).is_none());
        assert!(start_body(crate::MEETING_HOTKEY_BACKEND_PATH, Some(target)).is_none());
    }
}
