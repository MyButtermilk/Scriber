//! A File upload belongs to the main WebView until the backend acknowledges
//! admission. An ordinary tray close can hide that WebView in the meantime.
use std::sync::{atomic::Ordering, Arc, Mutex};

use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, Runtime, WebviewWindow, Window, WindowEvent};

use super::{
    lock_unpoisoned, release_hotkey_capture_of_hidden_window, write_shell_log,
    EXPLICIT_SHELL_EXIT_REQUESTED, MAIN_WINDOW_LABEL,
};

#[derive(Default)]
pub(crate) struct FileImportState {
    gate: Arc<Mutex<ImportGate>>,
}

/// Keep the admission check and the final updater reservation under the same
/// lock. The installer owns the reservation until it exits or returns.
pub(crate) struct UpdateReservation(Arc<Mutex<ImportGate>>);

impl Drop for UpdateReservation {
    fn drop(&mut self) {
        lock_unpoisoned(&self.0).installing = false;
    }
}

impl FileImportState {
    #[cfg(test)]
    pub(crate) fn set_test_active(&self, active: bool) {
        let mut gate = lock_unpoisoned(&self.gate);
        let document = gate.document;
        let revision = gate.window.revision + 1;
        gate.update(document, active, revision, ImportNotice::default())
            .expect("test file admission");
    }

    pub(crate) fn idle_generation(&self) -> Option<u64> {
        let gate = lock_unpoisoned(&self.gate);
        (!gate.window.active && !gate.installing).then_some(gate.generation)
    }

    pub(crate) fn reserve_update(&self, expected_generation: u64) -> Option<UpdateReservation> {
        let mut gate = lock_unpoisoned(&self.gate);
        if gate.window.active || gate.installing || gate.generation != expected_generation {
            return None;
        }
        gate.installing = true;
        Some(UpdateReservation(Arc::clone(&self.gate)))
    }

    pub(crate) fn take_notice(&self) -> Option<ImportNotice> {
        let notice = std::mem::take(&mut lock_unpoisoned(&self.gate).notice);
        (notice.failed || notice.unconfirmed || notice.duplicate).then_some(notice)
    }
}

/// Never carry a filename, path, transcript ID, error string or restart
/// authorization into another renderer. Only the need for review survives.
#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ImportNotice {
    failed: bool,
    unconfirmed: bool,
    duplicate: bool,
}

impl ImportNotice {
    fn merge(&mut self, other: Self) {
        self.failed |= other.failed;
        self.unconfirmed |= other.unconfirmed;
        self.duplicate |= other.duplicate;
    }
}

#[derive(Default)]
struct ImportGate {
    document: u64,
    generation: u64,
    installing: bool,
    notice: ImportNotice,
    window: ImportWindow,
}

impl ImportGate {
    fn discard_document(&mut self) {
        self.document = self.document.wrapping_add(1);
        let previous = std::mem::take(&mut self.window);
        // A navigation can interrupt a request after its bytes reached the backend.
        self.notice.unconfirmed |= previous.active;
        self.notice.merge(previous.notice);
    }

    fn update(
        &mut self,
        document: u64,
        active: bool,
        revision: u64,
        notice: ImportNotice,
    ) -> Result<bool, &'static str> {
        if self.window.closing || self.document != document || revision <= self.window.revision {
            return Err("file_import_stale");
        }
        if active {
            if self.installing {
                return Err("file_import_update_reserved");
            }
            self.generation = self.generation.wrapping_add(1);
        } else if self.window.deferred_close {
            // A later batch can win the race with a posted close. Its
            // successful completion must not erase a previous failure.
            self.window.notice.merge(notice);
        }
        Ok(self.window.update(active, revision))
    }
}

#[derive(Default)]
struct ImportWindow {
    revision: u64,
    active: bool,
    closing: bool,
    deferred_close: bool,
    close_posted: bool,
    notice: ImportNotice,
}

#[derive(Debug, PartialEq, Eq)]
enum Close {
    Destroy,
    Hide,
    Cancel,
}

impl ImportWindow {
    fn reopen(&mut self) {
        self.deferred_close = false;
        self.notice = ImportNotice::default();
    }

    // Return true only if a previously requested tray close needs finishing.
    fn update(&mut self, active: bool, revision: u64) -> bool {
        self.active = active;
        self.revision = revision;
        if !active && self.deferred_close && !self.close_posted {
            self.close_posted = true;
            return true;
        }
        false
    }

    fn close_requested(&mut self, exiting: bool) -> Close {
        if !exiting {
            if std::mem::take(&mut self.close_posted) && !self.deferred_close {
                return Close::Cancel;
            }
            if self.active {
                self.deferred_close = true;
                return Close::Hide;
            }
        }
        // CloseRequested already won. A late IPC must not start a transfer
        // in the interval before Destroyed retires the document.
        self.closing = true;
        Close::Destroy
    }
}

#[tauri::command]
pub(crate) fn file_import_document(window: WebviewWindow) -> Result<u64, &'static str> {
    if window.label() != MAIN_WINDOW_LABEL {
        return Err("File imports require the main window");
    }
    let document = lock_unpoisoned(&window.state::<FileImportState>().gate).document;
    Ok(document)
}

#[tauri::command]
pub(crate) fn set_file_import_active(
    window: WebviewWindow,
    document: u64,
    active: bool,
    revision: u64,
    notice: Option<ImportNotice>,
) -> Result<(), &'static str> {
    if window.label() != MAIN_WINDOW_LABEL {
        return Err("File imports require the main window");
    }
    let state = window.state::<FileImportState>();
    let finish_close = lock_unpoisoned(&state.gate).update(
        document,
        active,
        revision,
        notice.unwrap_or_default(),
    )?;
    // close() posts another CloseRequested. Unlike destroy() it lets us check
    // for a tray reopen or a new selection at the actual point of closure.
    if finish_close && window.close().is_err() {
        lock_unpoisoned(&state.gate).window.close_posted = false;
        return Err("Could not finish deferred tray close");
    }
    Ok(())
}

pub(crate) fn reopening<R: Runtime>(app: &AppHandle<R>) {
    lock_unpoisoned(&app.state::<FileImportState>().gate)
        .window
        .reopen();
}

pub(crate) fn discard_document<R: Runtime>(app: &AppHandle<R>) {
    lock_unpoisoned(&app.state::<FileImportState>().gate).discard_document();
}

pub(crate) fn main_window_event<R: Runtime>(window: &Window<R>, event: &WindowEvent) {
    match event {
        WindowEvent::Destroyed => discard_document(window.app_handle()),
        WindowEvent::CloseRequested { api, .. } => {
            let exiting = EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst);
            let action = lock_unpoisoned(&window.state::<FileImportState>().gate)
                .window
                .close_requested(exiting);
            match action {
                Close::Cancel => api.prevent_close(),
                Close::Hide => {
                    api.prevent_close();
                    if window.hide().is_ok() {
                        release_hotkey_capture_of_hidden_window(window.app_handle(), window.label());
                    } else {
                        reopening(window.app_handle());
                        write_shell_log("main window hide during file import failed");
                    }
                }
                Close::Destroy => write_shell_log(
                    "main window close requested; destroying WebView2 to tray (lazy recreate on show)",
                ),
            }
        }
        _ => {}
    }
}

#[cfg(test)]
#[path = "tests/file_import_test.rs"]
mod tests;
