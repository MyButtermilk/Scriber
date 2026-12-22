//! Ephemeral identity for a single dictation gesture. Never read a window title,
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
    focus_handle: usize,
}

#[cfg(windows)]
pub(crate) fn capture(expected_window: Option<usize>) -> Option<DictationTarget> {
    use windows_sys::Win32::{
        Foundation::{CloseHandle, FILETIME},
        System::Threading::{GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION},
        UI::WindowsAndMessaging::{
            GetAncestor, GetForegroundWindow, GetGUIThreadInfo, GetWindowThreadProcessId, GA_ROOT,
            GUITHREADINFO,
        },
    };

    // Sample before queuing work. Never substitute whichever app happens
    // to be active by the time the provider finishes.
    unsafe {
        let window = GetForegroundWindow();
        if window.is_null() || expected_window.is_some_and(|expected| expected != window as usize) {
            return None;
        }
        let mut process_id = 0;
        let thread_id = GetWindowThreadProcessId(window, &mut process_id);
        if thread_id == 0 || process_id == 0 || process_id == std::process::id() {
            return None;
        }
        let mut info = GUITHREADINFO {
            cbSize: std::mem::size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        // Exclude menu loops, moving/sizing and controls owned by another root.
        // A classic console window reports its client program's thread, which
        // has no input queue. Read the foreground queue for that case.
        if (GetGUIThreadInfo(thread_id, &mut info) == 0 && GetGUIThreadInfo(0, &mut info) == 0)
            || info.flags & 0x1e != 0
            || info.hwndFocus.is_null()
            || GetAncestor(info.hwndFocus, GA_ROOT) != window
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
            focus_handle: info.hwndFocus as usize,
        })
    }
}

#[cfg(not(windows))]
pub(crate) fn capture(_expected_window: Option<usize>) -> Option<DictationTarget> {
    None
}

pub(crate) fn gesture_body(path: &str, target: Option<DictationTarget>) -> Option<Value> {
    match path {
        "/api/live-mic/start"
        | "/api/live-mic/stop-request"
        | "/api/live-mic/toggle"
        | "/api/live-mic/toggle-post-processing" => {
            target.map(|target| json!({"dictationTarget": target}))
        }
        _ => None,
    }
}

#[cfg(any(test, windows))]
pub(crate) fn overlay_stop_body(
    owner: Option<uuid::Uuid>,
    target: Option<DictationTarget>,
) -> Option<Value> {
    let owner = owner?;
    let mut body = json!({"expectedSessionId": owner.to_string()});
    if let Some(target) = target {
        body["dictationTarget"] = json!(target);
    }
    Some(body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn push_to_talk_release_carries_its_own_focus_and_gesture() {
        let release = crate::DesktopHotkeyAction {
            path: "/api/live-mic/stop-request",
            push_to_talk: Some(crate::PushToTalkIntent {
                gesture_id: "gesture".to_owned(),
                revision: 2,
            }),
        };
        let target = DictationTarget {
            process_id: 1123,
            process_creation_time_100ns: 134_567_890_123_456_789,
            window_handle: 2233,
            focus_handle: 2255,
        };
        assert_eq!(
            release.request_body(gesture_body(release.path, Some(target))),
            Some(json!({
                "pushToTalk": {"gestureId": "gesture", "revision": 2},
                "dictationTarget": target
            }))
        );
    }

    #[test]
    fn dictation_gestures_carry_the_exact_native_identity() {
        let target = DictationTarget {
            process_id: 321,
            process_creation_time_100ns: 134_567_890_123_456_789,
            window_handle: 66325,
            focus_handle: 91200,
        };
        for path in [
            "/api/live-mic/start",
            "/api/live-mic/stop-request",
            "/api/live-mic/toggle",
            "/api/live-mic/toggle-post-processing",
        ] {
            assert_eq!(
                gesture_body(path, Some(target)),
                Some(json!({"dictationTarget": {
                    "processId": 321,
                    "processCreationTime100ns": 134_567_890_123_456_789_u64,
                    "windowHandle": 66325,
                    "focusHandle": 91200
                }}))
            );
            assert!(gesture_body(path, None).is_none());
        }
        assert!(gesture_body(crate::MEETING_HOTKEY_BACKEND_PATH, Some(target)).is_none());
        let owner = uuid::Uuid::new_v4();
        assert!(overlay_stop_body(None, Some(target)).is_none());
        assert_eq!(
            overlay_stop_body(Some(owner), None),
            Some(json!({"expectedSessionId": owner.to_string()}))
        );
        assert_eq!(
            overlay_stop_body(Some(owner), Some(target)),
            Some(json!({"expectedSessionId": owner.to_string(), "dictationTarget": target}))
        );
    }
}
