//! The main window, optional tray WebView and Windows tray share one admission.
//! A native tray install runs without a renderer and survives closing the main window.

use std::{future::Future, time::Duration};

use serde_json::Value;
use tauri::{async_runtime, AppHandle, Manager, Runtime, WebviewWindow};
use tauri_plugin_updater::{Error as UpdateError, Update, UpdaterExt};

use super::{
    request_backend_json, tray_status_for_app, update_tray_status_for_app, write_shell_log,
    BackendManager, TrayState, TrayStatus, TrayStatusInner, MAIN_WINDOW_LABEL, TRAY_PANEL_LABEL,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Owner {
    Main,
    TrayPanel,
    NativeTray,
}

impl Owner {
    pub(crate) fn for_window(label: &str) -> Option<Self> {
        match label {
            MAIN_WINDOW_LABEL => Some(Self::Main),
            TRAY_PANEL_LABEL => Some(Self::TrayPanel),
            _ => None,
        }
    }
}

pub(crate) fn idle_for_update(active: bool, mode: &str, meeting: bool) -> bool {
    !active && !meeting && matches!(mode, "idle" | "hidden")
}

impl TrayStatus {
    pub(crate) fn idle_for_update(&self) -> bool {
        idle_for_update(
            self.recording_active,
            &self.recording_mode,
            self.meeting_state.is_some(),
        )
    }
}

impl TrayStatusInner {
    // The main WebView may have closed while its final meeting or cleanup
    // status was pending. Never clear a newer event or a live overlay mode.
    fn reconcile_idle(&mut self, snapshot: &TrayStatus) {
        if self.meeting_state == snapshot.meeting_state {
            self.meeting_state = None;
        }
        if matches!(self.recording_mode.as_str(), "cleanup" | "transcribing")
            && self.recording_mode == snapshot.recording_mode
            && self.recording_active == snapshot.recording_active
        {
            self.apply_recording_status(false, Some("idle"));
        }
    }

    // All transitions run under TrayState's lock. The installing flag in the
    // public status is derived from the owner, never from a cached JS payload.
    fn try_begin(&mut self, owner: Owner) -> bool {
        if self.update_owner.is_some() {
            return false;
        }
        self.update_owner = Some(owner);
        true
    }

    #[cfg(test)]
    fn finish(&mut self, owner: Owner) {
        let _ = self.try_finish(owner);
    }

    fn try_finish(&mut self, owner: Owner) -> bool {
        if self.update_owner == Some(owner) {
            self.update_owner = None;
            return true;
        }
        false
    }

    pub(crate) fn accepts_update_status(&self, source: Owner, installing: bool) -> bool {
        match self.update_owner {
            Some(owner) => owner == source,
            None => !installing,
        }
    }
}

fn begin<R: Runtime>(app: &AppHandle<R>, owner: Owner) -> bool {
    let mut admitted = false;
    update_tray_status_for_app(app, |state| admitted = state.try_begin(owner));
    if admitted {
        // Release any idle standby audio worker before download/install so the
        // Windows updater never hits a locked audio sidecar binary.
        let stopped = crate::audio_sidecar_client::suspend_standby_audio_sidecar("desktopUpdateBegin");
        write_shell_log(&format!(
            "desktop update installation admitted (mode=quiet, source={owner:?}, stopped_standby={stopped})"
        ));
    }
    admitted
}

#[tauri::command]
pub(crate) fn begin_desktop_update_install(app: AppHandle, window: WebviewWindow) -> bool {
    Owner::for_window(window.label()).is_some_and(|owner| begin(&app, owner))
}

#[tauri::command]
pub(crate) fn finish_desktop_update_install(app: AppHandle, window: WebviewWindow) {
    release_window(&app, window.label());
}

pub(crate) fn release_window(app: &AppHandle, label: &str) {
    if let Some(owner) = Owner::for_window(label) {
        if app.try_state::<TrayState>().is_some() {
            let mut released = false;
            update_tray_status_for_app(app, |state| released = state.try_finish(owner));
            if released {
                crate::audio_sidecar_client::resume_standby_audio_sidecar();
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Problem {
    Busy,
    Unconfirmed,
    Changed,
    Network,
    Verification,
    Failed,
}

impl From<UpdateError> for Problem {
    fn from(error: UpdateError) -> Self {
        match error {
            UpdateError::Minisign(_)
            | UpdateError::Base64(_)
            | UpdateError::SignatureUtf8(_)
            | UpdateError::InsecureTransportProtocol
            | UpdateError::SignedVersionMismatch { .. }
            | UpdateError::MissingSignedVersion => Self::Verification,
            UpdateError::Network(_) | UpdateError::Reqwest(_) => Self::Network,
            _ => Self::Failed,
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) enum Feedback {
    #[default]
    None,
    Checking,
    Available,
    Current,
    Preparing,
    Downloading(Option<u8>),
    Verifying,
    Installing,
    Failed(Problem),
}

fn feedback(status: Feedback) {
    if let Feedback::Failed(reason) = status {
        // Plugin errors can contain URLs, local paths and signature material.
        write_shell_log(&format!("tray update stopped (reason={reason:?})"));
    }
    #[cfg(all(not(test), windows))]
    super::win32_tray_panel::set_update_feedback(status);
}

async fn check<R: Runtime>(app: &AppHandle<R>) -> Result<Option<Update>, Problem> {
    let updater = app
        .updater_builder()
        .timeout(Duration::from_secs(20))
        .build()?;
    let update = updater.check().await?;
    if update
        .as_ref()
        .is_some_and(|u| u.download_url.scheme() != "https")
    {
        return Err(Problem::Verification);
    }
    Ok(update)
}

fn publish_version<R: Runtime>(app: &AppHandle<R>, update: Option<&Update>, owner: Option<Owner>) {
    update_tray_status_for_app(app, |status| {
        if status.update_owner == owner {
            status.update_available = update.is_some();
            status.update_version = update.map(|u| u.version.clone());
            status.update_message.clear();
        }
    });
}

pub(crate) fn check_from_tray<R: Runtime>(app: &AppHandle<R>) {
    let app = app.clone();
    async_runtime::spawn(async move {
        match check(&app).await {
            Ok(update) => {
                publish_version(&app, update.as_ref(), None);
                feedback(if update.is_some() {
                    Feedback::Available
                } else {
                    Feedback::Current
                });
            }
            Err(reason) => feedback(Feedback::Failed(reason)),
        }
    });
}

fn idle_revision(response: &Value) -> Result<String, Problem> {
    if response["apiVersion"] != "1" {
        return Err(Problem::Unconfirmed);
    }
    match response["idle"].as_bool() {
        Some(false) => return Err(Problem::Busy),
        Some(true) => {}
        None => return Err(Problem::Unconfirmed),
    }
    response["revision"]
        .as_str()
        .filter(|s| s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')))
        .map(str::to_owned)
        .ok_or(Problem::Unconfirmed)
}

fn read_revision<R: Runtime>(app: &AppHandle<R>) -> Result<String, Problem> {
    let access = app.state::<BackendManager>().access();
    let reply = request_backend_json(&access, "GET", "/api/runtime/update-readiness")
        .map_err(|_| Problem::Unconfirmed)?;
    idle_revision(&reply)
}

// Called only by the tray's existing background refresh. An ordinary idle
// opening never probes the service. An install still needs both fresh reads.
#[cfg(all(not(test), windows))]
pub(crate) fn refresh_closed_tray<R: Runtime>(app: &AppHandle<R>) {
    let status = tray_status_for_app(app);
    if (status.meeting_state.is_some()
        || matches!(status.recording_mode.as_str(), "cleanup" | "transcribing"))
        && app.get_webview_window(MAIN_WINDOW_LABEL).is_none()
        && read_revision(app).is_ok()
        && app.get_webview_window(MAIN_WINDOW_LABEL).is_none()
    {
        update_tray_status_for_app(app, |state| state.reconcile_idle(&status));
    }
}

async fn confirm_idle<R: Runtime>(app: &AppHandle<R>) -> Result<String, Problem> {
    let app = app.clone();
    async_runtime::spawn_blocking(move || {
        let revision = read_revision(&app)?;
        if !tray_status_for_app(&app).idle_for_update() {
            return Err(Problem::Busy);
        }
        Ok(revision)
    })
    .await
    .map_err(|_| Problem::Unconfirmed)?
}

// Never hand a package to the installer on an interrupted or stale admission.
// The second read is deliberately after download() returns, including verification.
async fn guarded_install<S, T, I>(
    read: impl Fn() -> S,
    transfer: impl Future<Output = Result<T, Problem>>,
    install: impl FnOnce(T) -> I,
) -> Result<(), Problem>
where
    S: Future<Output = Result<String, Problem>>,
    I: Future<Output = Result<(), Problem>>,
{
    let revision = read().await?;
    let verified = transfer.await?;
    if read().await? != revision {
        return Err(Problem::Changed);
    }
    install(verified).await
}

#[derive(Default)]
struct DownloadProgress {
    bytes: u64,
    reported: Option<u8>,
}

impl DownloadProgress {
    fn advance(&mut self, chunk: usize, total: Option<u64>) -> Option<u8> {
        self.bytes = self.bytes.saturating_add(chunk as u64);
        let total = total.filter(|size| *size > 0)?;
        let percent = (self.bytes.saturating_mul(100) / total).min(99) as u8;
        if self.reported == Some(percent) {
            return None;
        }
        self.reported = Some(percent);
        Some(percent)
    }
}

async fn download(mut update: Update) -> Result<(Update, Vec<u8>), Problem> {
    update.timeout = Some(Duration::from_secs(30 * 60));
    feedback(Feedback::Downloading(None));
    let mut progress = DownloadProgress::default();
    let bytes = update
        .download(
            |chunk, total| {
                if let Some(percent) = progress.advance(chunk, total) {
                    feedback(Feedback::Downloading(Some(percent)));
                }
            },
            || feedback(Feedback::Verifying),
        )
        .await?;
    Ok((update, bytes))
}

async fn install<R: Runtime>(app: &AppHandle<R>) -> Result<(), Problem> {
    let update = check(app).await?;
    publish_version(app, update.as_ref(), Some(Owner::NativeTray));
    let Some(update) = update else {
        feedback(Feedback::Current);
        return Ok(());
    };
    guarded_install(
        || confirm_idle(app),
        download(update),
        |(update, bytes)| async move {
            feedback(Feedback::Installing);
            let stopped =
                crate::audio_sidecar_client::shutdown_all_audio_sidecars("desktopUpdateInstall");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) before desktop update install"
                ));
            }
            // The configured plugin verifies again, starts the quiet NSIS
            // installer and exits on Windows only after a successful launch.
            async_runtime::spawn_blocking(move || update.install(bytes))
                .await
                .map_err(|_| Problem::Failed)??;
            #[cfg(not(windows))]
            app.restart();
            #[cfg(windows)]
            Ok(())
        },
    )
    .await
}

pub(crate) fn install_from_tray<R: Runtime>(app: &AppHandle<R>) {
    if !begin(app, Owner::NativeTray) {
        // An existing owner continues undisturbed.
        return;
    }
    let app = app.clone();
    async_runtime::spawn(async move {
        if let Err(reason) = install(&app).await {
            feedback(Feedback::Failed(reason));
        }
        let mut released = false;
        update_tray_status_for_app(&app, |state| released = state.try_finish(Owner::NativeTray));
        if released {
            crate::audio_sidecar_client::resume_standby_audio_sidecar();
        }
    });
}

#[cfg(test)]
#[path = "tests/desktop_update_test.rs"]
mod tests;
