#[cfg(not(windows))]
fn inject_text(payload: &Value) -> Result<Value, ShellCommandError> {
    let _ = parse_inject_text_options(payload)?;
    Err(ShellCommandError::new(
        "unsupportedPlatform",
        "injectText is only available on Windows",
    ))
}

fn elapsed_ms(started: Instant) -> f64 {
    started.elapsed().as_secs_f64() * 1000.0
}

// The response mirrors distinct measured injection phases; keeping the named
// scalar arguments makes accidental timing swaps visible at each call site.
#[allow(clippy::too_many_arguments)]
fn inject_response_payload(
    options: &InjectTextOptions,
    markers: &[&'static str],
    pre_delay_ms: u64,
    clipboard_read_ms: Option<f64>,
    clipboard_set_ms: Option<f64>,
    paste_dispatch_ms: Option<f64>,
    total_ms: f64,
    restore: Value,
    foreground_before: &Value,
    foreground_after: &Value,
) -> Value {
    json!({
        "method": "tauri",
        "dispatch": options.dispatch,
        "preDelayMode": options.pre_delay_mode,
        "requestedPreDelayMs": options.pre_delay_ms,
        "deadlineMs": options.deadline_ms,
        "expectedForegroundTitleHash": if options.expected_foreground_title.is_empty() {
            Value::Null
        } else {
            Value::String(hash_sensitive_identifier(&options.expected_foreground_title))
        },
        "markers": markers,
        "restore": restore,
        "restoreScheduled": restore
            .get("scheduled")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        "foregroundBefore": foreground_before,
        "foregroundAfter": foreground_after,
        "foregroundChanged": foreground_before != foreground_after,
        "timingsMs": {
            "clipboardRead": clipboard_read_ms,
            "clipboardSet": clipboard_set_ms,
            "preDelay": pre_delay_ms as f64,
            "pasteDispatch": paste_dispatch_ms,
            "total": total_ms,
        },
    })
}

fn restore_status(skipped_reason: &str, error_code: Option<&str>) -> Value {
    json!({
        "scheduled": skipped_reason == "scheduled",
        "attempted": false,
        "succeeded": Value::Null,
        "skippedReason": skipped_reason,
        "errorCode": error_code,
    })
}

#[cfg(windows)]
fn restore_status_with_snapshot(
    skipped_reason: &str,
    error_code: Option<&str>,
    snapshot: Option<&ClipboardSnapshot>,
) -> Value {
    let mut status = restore_status(skipped_reason, error_code);
    if let Some(snapshot) = snapshot {
        if let Some(object) = status.as_object_mut() {
            if let Some(summary) = snapshot.summary().as_object() {
                for (key, value) in summary {
                    object.insert(key.clone(), value.clone());
                }
            }
        }
    }
    status
}

fn foreground_title_matches_expected(
    options: &InjectTextOptions,
    foreground_title: Option<&str>,
) -> bool {
    if options.expected_foreground_title.is_empty() {
        return true;
    }
    foreground_title
        .map(|title| title == options.expected_foreground_title)
        .unwrap_or(false)
}

fn foreground_target_mismatch_error(phase: &'static str, payload: Value) -> ShellCommandError {
    ShellCommandError::new(
        "foregroundTargetMismatch",
        format!("foreground target title did not match expected target {phase}"),
    )
    .with_payload(payload)
}

fn ensure_deadline_budget<F>(
    options: &InjectTextOptions,
    started: Instant,
    required_ms: u64,
    code: &'static str,
    payload: F,
) -> Result<(), ShellCommandError>
where
    F: FnOnce() -> Value,
{
    let elapsed_ms = started.elapsed().as_millis() as u64;
    let remaining_ms = options.deadline_ms.saturating_sub(elapsed_ms);
    if remaining_ms < required_ms {
        return Err(ShellCommandError::new(
            code,
            format!(
                "injectText deadline would be exceeded before side effect (remaining={remaining_ms}ms required={required_ms}ms)"
            ),
        )
        .with_payload(payload()));
    }
    Ok(())
}

#[cfg(windows)]
#[derive(Clone)]
struct ClipboardOptions {
    retries: u32,
    retry_delay: Duration,
}

#[cfg(windows)]
#[derive(Clone)]
struct ClipboardFormatSnapshot {
    format: u32,
    data: Vec<u8>,
}

#[cfg(windows)]
#[derive(Clone)]
struct ClipboardSnapshot {
    formats: Vec<ClipboardFormatSnapshot>,
    unsupported_format_count: usize,
    total_bytes: usize,
}

#[cfg(windows)]
impl ClipboardSnapshot {
    fn summary(&self) -> Value {
        json!({
            "restoreKind": "snapshot",
            "formatCount": self.formats.len(),
            "unsupportedFormatCount": self.unsupported_format_count,
            "totalBytes": self.total_bytes,
        })
    }
}

#[cfg(windows)]
const MAX_CLIPBOARD_SNAPSHOT_BYTES: usize = 64 * 1024 * 1024;
#[cfg(windows)]
const MAX_CLIPBOARD_SNAPSHOT_FORMATS: usize = 64;

#[cfg(any(windows, test))]
const REGISTERED_CLIPBOARD_FORMAT_FIRST: u32 = 0xC000;
#[cfg(any(windows, test))]
const REGISTERED_CLIPBOARD_FORMAT_LAST: u32 = 0xFFFF;

#[cfg(any(windows, test))]
fn is_restorable_clipboard_format(format: u32) -> bool {
    // RegisterClipboardFormatW values are required to carry HGLOBAL-backed
    // data, so browser HTML/source metadata and RTF can be copied as raw bytes.
    // Predefined GDI-handle and private formats remain excluded.
    matches!(
        format,
        1  // CF_TEXT
            | 7  // CF_OEMTEXT
            | 8  // CF_DIB
            | 13 // CF_UNICODETEXT
            | 15 // CF_HDROP
            | 16 // CF_LOCALE
            | 17 // CF_DIBV5
    ) || (REGISTERED_CLIPBOARD_FORMAT_FIRST..=REGISTERED_CLIPBOARD_FORMAT_LAST).contains(&format)
}

const CLIPBOARD_OWNER_CLASS: &str = "ScriberClipboardOwner";

#[cfg(windows)]
struct ClipboardOwnerWindow {
    hwnd: windows_sys::Win32::Foundation::HWND,
}

#[cfg(windows)]
impl ClipboardOwnerWindow {
    fn create() -> Result<Self, ShellCommandError> {
        use std::{ffi::OsStr, os::windows::ffi::OsStrExt, ptr};
        use windows_sys::Win32::{
            Foundation::{GetLastError, ERROR_CLASS_ALREADY_EXISTS},
            System::LibraryLoader::GetModuleHandleW,
            UI::WindowsAndMessaging::{
                CreateWindowExW, DefWindowProcW, RegisterClassW, HWND_MESSAGE, WNDCLASSW,
            },
        };

        unsafe extern "system" fn window_proc(
            hwnd: windows_sys::Win32::Foundation::HWND,
            msg: u32,
            wparam: windows_sys::Win32::Foundation::WPARAM,
            lparam: windows_sys::Win32::Foundation::LPARAM,
        ) -> windows_sys::Win32::Foundation::LRESULT {
            unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) }
        }

        let class_name: Vec<u16> = OsStr::new(CLIPBOARD_OWNER_CLASS)
            .encode_wide()
            .chain(std::iter::once(0))
            .collect();
        let hinstance = unsafe { GetModuleHandleW(ptr::null()) };
        if hinstance.is_null() {
            return Err(ShellCommandError::new(
                "clipboardOwnerFailed",
                "GetModuleHandleW failed while creating clipboard owner",
            ));
        }

        let wndclass = WNDCLASSW {
            style: 0,
            lpfnWndProc: Some(window_proc),
            cbClsExtra: 0,
            cbWndExtra: 0,
            hInstance: hinstance,
            hIcon: ptr::null_mut(),
            hCursor: ptr::null_mut(),
            hbrBackground: ptr::null_mut(),
            lpszMenuName: ptr::null(),
            lpszClassName: class_name.as_ptr(),
        };
        let atom = unsafe { RegisterClassW(&wndclass) };
        if atom == 0 {
            let err = unsafe { GetLastError() };
            if err != ERROR_CLASS_ALREADY_EXISTS {
                return Err(ShellCommandError::new(
                    "clipboardOwnerFailed",
                    format!("RegisterClassW failed while creating clipboard owner: {err}"),
                ));
            }
        }

        let hwnd = unsafe {
            CreateWindowExW(
                0,
                class_name.as_ptr(),
                class_name.as_ptr(),
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                ptr::null_mut(),
                hinstance,
                ptr::null(),
            )
        };
        if hwnd.is_null() {
            return Err(ShellCommandError::new(
                "clipboardOwnerFailed",
                format!(
                    "CreateWindowExW failed while creating clipboard owner: {}",
                    unsafe { GetLastError() }
                ),
            ));
        }

        Ok(Self { hwnd })
    }

    fn hwnd(&self) -> windows_sys::Win32::Foundation::HWND {
        self.hwnd
    }
}

#[cfg(windows)]
impl Drop for ClipboardOwnerWindow {
    fn drop(&mut self) {
        if !self.hwnd.is_null() {
            unsafe {
                let _ = windows_sys::Win32::UI::WindowsAndMessaging::DestroyWindow(self.hwnd);
            }
        }
    }
}

#[cfg(windows)]
fn foreground_snapshot() -> Value {
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetForegroundWindow, GetWindowTextW, GetWindowThreadProcessId,
    };

    unsafe {
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return json!({
                "available": false,
                "windowHash": Value::Null,
                "titleHash": Value::Null,
                "processIdHash": Value::Null,
            });
        }

        let mut pid = 0u32;
        let _ = GetWindowThreadProcessId(hwnd, &mut pid);
        let mut title_buffer = [0u16; 512];
        let title_len = GetWindowTextW(hwnd, title_buffer.as_mut_ptr(), title_buffer.len() as i32)
            .max(0) as usize;
        let title_hash = if title_len == 0 {
            Value::Null
        } else {
            let title = String::from_utf16_lossy(&title_buffer[..title_len]);
            Value::String(hash_sensitive_identifier(&title))
        };

        json!({
            "available": true,
            "windowHash": hash_sensitive_identifier(&format!("{hwnd:p}")),
            "titleHash": title_hash,
            "processIdHash": if pid == 0 {
                Value::Null
            } else {
                Value::String(hash_sensitive_identifier(&pid.to_string()))
            },
        })
    }
}

#[cfg(windows)]
fn foreground_title_for_policy() -> Option<String> {
    use windows_sys::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowTextW};

    unsafe {
        let hwnd = GetForegroundWindow();
        if hwnd.is_null() {
            return None;
        }
        let mut title_buffer = [0u16; 512];
        let title_len = GetWindowTextW(hwnd, title_buffer.as_mut_ptr(), title_buffer.len() as i32)
            .max(0) as usize;
        if title_len == 0 {
            None
        } else {
            Some(String::from_utf16_lossy(&title_buffer[..title_len]))
        }
    }
}

#[cfg(not(windows))]
fn foreground_snapshot() -> Value {
    json!({
        "available": false,
        "windowHash": Value::Null,
        "titleHash": Value::Null,
        "processIdHash": Value::Null,
    })
}

#[cfg(not(windows))]
fn foreground_title_for_policy() -> Option<String> {
    None
}

fn resolve_pre_delay_ms(options: &InjectTextOptions, foreground_title: Option<&str>) -> u64 {
    if options.pre_delay_mode == "auto" {
        return if foreground_title
            .map(is_slow_text_injection_foreground_title)
            .unwrap_or(false)
        {
            options.pre_delay_ms
        } else {
            0
        };
    }
    options.pre_delay_ms
}

fn is_slow_text_injection_foreground_title(title: &str) -> bool {
    let title_lower = title.trim().to_lowercase();
    title_lower.ends_with(" - word") || title_lower.ends_with(" - outlook")
}

#[cfg(windows)]
fn read_clipboard_snapshot(
    options: &ClipboardOptions,
) -> Result<ClipboardSnapshot, ShellCommandError> {
    use windows_sys::Win32::System::{
        DataExchange::{CloseClipboard, EnumClipboardFormats, GetClipboardData, OpenClipboard},
        Memory::{GlobalLock, GlobalSize, GlobalUnlock},
    };

    let owner = ClipboardOwnerWindow::create()?;
    for _ in 0..options.retries.max(1) {
        if unsafe { OpenClipboard(owner.hwnd()) } == 0 {
            thread::sleep(options.retry_delay);
            continue;
        }

        let result = unsafe {
            let mut snapshot = ClipboardSnapshot {
                formats: Vec::new(),
                unsupported_format_count: 0,
                total_bytes: 0,
            };
            let mut snapshot_error: Option<ShellCommandError> = None;
            let mut seen_formats = std::collections::HashSet::new();
            let mut format = EnumClipboardFormats(0);
            while format != 0 {
                if !seen_formats.insert(format) {
                    break;
                }
                if seen_formats.len() > MAX_CLIPBOARD_SNAPSHOT_FORMATS {
                    break;
                }
                if !is_restorable_clipboard_format(format) {
                    snapshot.unsupported_format_count += 1;
                    format = EnumClipboardFormats(format);
                    continue;
                }

                let handle = GetClipboardData(format);
                if handle.is_null() {
                    snapshot.unsupported_format_count += 1;
                    format = EnumClipboardFormats(format);
                    continue;
                }

                let byte_len = GlobalSize(handle);
                if byte_len == 0 {
                    snapshot.unsupported_format_count += 1;
                    format = EnumClipboardFormats(format);
                    continue;
                }
                if snapshot.total_bytes.saturating_add(byte_len) > MAX_CLIPBOARD_SNAPSHOT_BYTES {
                    snapshot_error = Some(ShellCommandError::new(
                        "clipboardSnapshotTooLarge",
                        format!(
                            "clipboard snapshot exceeds {} bytes",
                            MAX_CLIPBOARD_SNAPSHOT_BYTES
                        ),
                    ));
                    break;
                }

                let ptr = GlobalLock(handle);
                if ptr.is_null() {
                    snapshot.unsupported_format_count += 1;
                    format = EnumClipboardFormats(format);
                    continue;
                }
                let data = std::slice::from_raw_parts(ptr.cast::<u8>(), byte_len).to_vec();
                let _ = GlobalUnlock(handle);
                snapshot.total_bytes += byte_len;
                snapshot
                    .formats
                    .push(ClipboardFormatSnapshot { format, data });

                format = EnumClipboardFormats(format);
            }

            if let Some(err) = snapshot_error {
                Err(err)
            } else if snapshot.formats.is_empty() && snapshot.unsupported_format_count > 0 {
                Err(ShellCommandError::new(
                    "clipboardSnapshotUnsupported",
                    "clipboard only contains formats that cannot be captured for restore",
                ))
            } else {
                Ok(snapshot)
            }
        };
        unsafe {
            CloseClipboard();
        }
        return result;
    }
    Err(ShellCommandError::new(
        "clipboardBusy",
        "could not open clipboard for snapshot read",
    ))
}

#[cfg(windows)]
fn set_clipboard_snapshot(
    snapshot: &ClipboardSnapshot,
    options: &ClipboardOptions,
) -> Result<u32, ShellCommandError> {
    use std::ptr;
    use windows_sys::Win32::{
        Foundation::GlobalFree,
        System::{
            DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
            Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE},
        },
    };

    let owner = ClipboardOwnerWindow::create()?;
    for _ in 0..options.retries.max(1) {
        if unsafe { OpenClipboard(owner.hwnd()) } == 0 {
            thread::sleep(options.retry_delay);
            continue;
        }
        let result = unsafe {
            if EmptyClipboard() == 0 {
                Err(ShellCommandError::new(
                    "clipboardRestoreFailed",
                    "EmptyClipboard failed while restoring clipboard snapshot",
                ))
            } else {
                let mut restored_any = false;
                let mut skipped_count = 0usize;
                for item in &snapshot.formats {
                    if !is_restorable_clipboard_format(item.format) {
                        skipped_count += 1;
                        continue;
                    }
                    let handle = GlobalAlloc(GMEM_MOVEABLE, item.data.len());
                    if handle.is_null() {
                        skipped_count += 1;
                        continue;
                    }
                    let locked_ptr = GlobalLock(handle);
                    if locked_ptr.is_null() {
                        let _ = GlobalFree(handle);
                        skipped_count += 1;
                        continue;
                    }
                    ptr::copy_nonoverlapping(
                        item.data.as_ptr(),
                        locked_ptr.cast::<u8>(),
                        item.data.len(),
                    );
                    let _ = GlobalUnlock(handle);
                    if SetClipboardData(item.format, handle).is_null() {
                        let _ = GlobalFree(handle);
                        skipped_count += 1;
                        continue;
                    }
                    restored_any = true;
                }

                if restored_any || snapshot.formats.is_empty() {
                    Ok(())
                } else {
                    Err(ShellCommandError::new(
                        "clipboardRestoreFailed",
                        format!(
                            "no clipboard snapshot formats could be restored; skipped={skipped_count}"
                        ),
                    ))
                }
            }
        };
        unsafe {
            CloseClipboard();
        }
        return result.map(|()| clipboard_sequence_number());
    }
    Err(ShellCommandError::new(
        "clipboardBusy",
        "could not open clipboard for snapshot restore",
    ))
}

#[cfg(windows)]
fn set_clipboard_text(text: &str, options: &ClipboardOptions) -> Result<u32, ShellCommandError> {
    use std::{mem, ptr};
    use windows_sys::Win32::{
        Foundation::GlobalFree,
        System::{
            DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
            Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE},
            Ole::CF_UNICODETEXT,
        },
    };

    let mut encoded: Vec<u16> = text.encode_utf16().collect();
    encoded.push(0);
    let byte_len = encoded.len() * mem::size_of::<u16>();

    let owner = ClipboardOwnerWindow::create()?;
    for _ in 0..options.retries.max(1) {
        if unsafe { OpenClipboard(owner.hwnd()) } == 0 {
            thread::sleep(options.retry_delay);
            continue;
        }
        let result = unsafe {
            let handle = GlobalAlloc(GMEM_MOVEABLE, byte_len);
            if handle.is_null() {
                Err(ShellCommandError::new(
                    "clipboardSetFailed",
                    "GlobalAlloc failed for clipboard data",
                ))
            } else {
                let locked_ptr = GlobalLock(handle);
                if locked_ptr.is_null() {
                    let _ = GlobalFree(handle);
                    Err(ShellCommandError::new(
                        "clipboardSetFailed",
                        "GlobalLock failed for clipboard data",
                    ))
                } else {
                    ptr::copy_nonoverlapping(
                        encoded.as_ptr().cast::<u8>(),
                        locked_ptr.cast::<u8>(),
                        byte_len,
                    );
                    let _ = GlobalUnlock(handle);
                    if EmptyClipboard() == 0 {
                        let _ = GlobalFree(handle);
                        Err(ShellCommandError::new(
                            "clipboardSetFailed",
                            "EmptyClipboard failed",
                        ))
                    } else if SetClipboardData(CF_UNICODETEXT as u32, handle).is_null() {
                        let _ = GlobalFree(handle);
                        Err(ShellCommandError::new(
                            "clipboardSetFailed",
                            "SetClipboardData failed",
                        ))
                    } else {
                        Ok(())
                    }
                }
            }
        };
        unsafe {
            CloseClipboard();
        }
        return result.map(|()| clipboard_sequence_number());
    }
    Err(ShellCommandError::new(
        "clipboardBusy",
        "could not open clipboard for write",
    ))
}

#[cfg(windows)]
fn clipboard_sequence_number() -> u32 {
    use windows_sys::Win32::System::DataExchange::GetClipboardSequenceNumber;
    unsafe { GetClipboardSequenceNumber() }
}

#[cfg(any(windows, test))]
fn clipboard_sequence_is_unchanged(expected_sequence: u32, current_sequence: u32) -> bool {
    expected_sequence != 0 && current_sequence != 0 && current_sequence == expected_sequence
}

#[cfg(windows)]
fn dispatch_ctrl_v() -> Result<(), ShellCommandError> {
    use std::mem;
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        SendInput, INPUT, KEYEVENTF_KEYUP, VIRTUAL_KEY, VK_CONTROL,
    };

    const VK_V: VIRTUAL_KEY = 0x56;
    let inputs = [
        keyboard_input(VK_CONTROL, 0),
        keyboard_input(VK_V, 0),
        keyboard_input(VK_V, KEYEVENTF_KEYUP),
        keyboard_input(VK_CONTROL, KEYEVENTF_KEYUP),
    ];
    let sent = unsafe {
        SendInput(
            inputs.len() as u32,
            inputs.as_ptr(),
            mem::size_of::<INPUT>() as i32,
        )
    };
    if sent != inputs.len() as u32 {
        return Err(ShellCommandError::new(
            "pasteDispatchFailed",
            format!("SendInput sent {sent}/{} events", inputs.len()),
        ));
    }
    Ok(())
}

#[cfg(windows)]
fn keyboard_input(
    virtual_key: windows_sys::Win32::UI::Input::KeyboardAndMouse::VIRTUAL_KEY,
    flags: windows_sys::Win32::UI::Input::KeyboardAndMouse::KEYBD_EVENT_FLAGS,
) -> windows_sys::Win32::UI::Input::KeyboardAndMouse::INPUT {
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT,
    };

    INPUT {
        r#type: INPUT_KEYBOARD,
        Anonymous: INPUT_0 {
            ki: KEYBDINPUT {
                wVk: virtual_key,
                wScan: 0,
                dwFlags: flags,
                time: 0,
                dwExtraInfo: 0,
            },
        },
    }
}
