//! All install paths use the configured updater in Rust. WebViews can confirm
//! their own live activity feed but never supply a package, URL or signature.

use std::{
    future::{poll_fn, Future},
    io::Write,
    net::{Ipv4Addr, SocketAddr, TcpStream},
    pin::pin,
    sync::{
        atomic::Ordering,
        mpsc::{sync_channel, SyncSender},
    },
    task::Poll,
    time::{Duration, Instant},
};

use serde::Serialize;
use serde_json::Value;
use tauri::{async_runtime, ipc::Channel, AppHandle, Manager, Runtime, WebviewWindow};
use tauri_plugin_updater::{Error as UpdateError, Update, UpdaterBuilder, UpdaterExt};
use uuid::Uuid;

use super::{
    build_backend_http_request,
    file_import::{FileImportState, UpdateReservation},
    lock_unpoisoned, read_backend_http_response, request_backend_json, shutdown_endpoint,
    tray_status_for_app, update_tray_status_for_app, write_shell_log, BackendManager,
    BackendSession, BackendShutdown, ShortcutState, ShutdownResponseReader, TrayState, TrayStatus,
    TrayStatusInner, EXPLICIT_SHELL_EXIT_REQUESTED, MAIN_WINDOW_LABEL, TRAY_PANEL_LABEL,
};

#[derive(Debug, Clone)]
pub(crate) struct InstallHandoff {
    id: Uuid,
    // Destroying or reloading a WebView drops this sender and cancels its
    // transfer. Once taken by the installer, only Rust can release ownership.
    cancel_on_close: Option<async_runtime::Sender<()>>,
    confirmation: Option<(Uuid, SyncSender<bool>)>,
}

struct Admission<R: Runtime> {
    app: AppHandle<R>,
    owner: Owner,
    id: Uuid,
    file_generation: u64,
    reservation: Option<UpdateReservation>,
    standby_suspended: bool,
}

// Independent of tray presentation, shortcut registration and the backend
// state mutex. Hold this lock only to increment, decrement or reserve.
#[derive(Debug, Default)]
pub(crate) struct ShortcutAdmission {
    pending: usize,
    reserved_by: Option<Uuid>,
}

pub(crate) struct PendingShortcut<R: Runtime>(AppHandle<R>);

pub(crate) fn begin_shortcut<R: Runtime>(
    app: &AppHandle<R>,
    edge: ShortcutState,
) -> Result<Option<PendingShortcut<R>>, Problem> {
    // PTT release belongs to the previously admitted press, including a
    // release synthesized by unregister. It must never await update approval.
    if edge == ShortcutState::Released {
        return Ok(None);
    }
    let tray = app.try_state::<TrayState>().ok_or(Problem::Unconfirmed)?;
    let mut shortcuts = lock_unpoisoned(&tray.shortcuts);
    if shortcuts.reserved_by.is_some() {
        return Err(Problem::Busy);
    }
    shortcuts.pending += 1;
    Ok(Some(PendingShortcut(app.clone())))
}

impl<R: Runtime> Drop for PendingShortcut<R> {
    fn drop(&mut self) {
        let tray = self.0.state::<TrayState>();
        lock_unpoisoned(&tray.shortcuts).pending -= 1;
    }
}

type Attempt<R> = (Admission<R>, async_runtime::Receiver<()>);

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
            self.install_handoff = None;
            return true;
        }
        false
    }

    fn pending(&mut self, id: Uuid) -> Result<&mut InstallHandoff, Problem> {
        self.install_handoff
            .as_mut()
            .filter(|handoff| handoff.id == id && handoff.cancel_on_close.is_some())
            .ok_or(Problem::Changed)
    }

    fn confirm(&mut self, owner: Owner, challenge: Uuid, accepted: bool) -> bool {
        if self.update_owner != Some(owner) {
            return false;
        }
        let Some(handoff) = &mut self.install_handoff else {
            return false;
        };
        if !matches!(handoff.confirmation, Some((id, _)) if id == challenge) {
            return false;
        }
        handoff
            .confirmation
            .take()
            .is_some_and(|(_, sender)| sender.try_send(accepted).is_ok())
    }

    pub(crate) fn accepts_update_status(&self, source: Owner, installing: bool) -> bool {
        // A guest's transient "installing" status hides the available version.
        // Keep the shell's checked version for retry if that document closes.
        source != Owner::NativeTray && self.update_owner.is_none() && !installing
    }
}

fn begin<R: Runtime>(app: &AppHandle<R>, owner: Owner) -> Result<Option<Attempt<R>>, Problem> {
    let Some(file_generation) = app.state::<FileImportState>().idle_generation() else {
        return if tray_status_for_app(app).update_installing {
            Ok(None)
        } else {
            Err(Problem::Busy)
        };
    };
    let id = Uuid::new_v4();
    let (sender, closed) = async_runtime::channel(1);
    let mut admitted = false;
    update_tray_status_for_app(app, |state| {
        admitted = state.try_begin(owner);
        if admitted {
            state.install_handoff = Some(InstallHandoff {
                id,
                cancel_on_close: Some(sender),
                confirmation: None,
            });
        }
    });
    if !admitted {
        return Ok(None);
    }
    Ok(Some((
        Admission {
            app: app.clone(),
            owner,
            id,
            file_generation,
            reservation: None,
            standby_suspended: false,
        },
        closed,
    )))
}

impl<R: Runtime> Admission<R> {
    fn stop_after_standby(
        &self,
        session: BackendSession,
        revision: &str,
        reserve: impl FnOnce(&BackendManager, BackendSession, &str) -> Result<(), Problem>,
    ) -> Result<(), Problem> {
        if self.reservation.is_none()
            || EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst)
            || !tray_status_for_app(&self.app).idle_for_update()
        {
            return Err(Problem::Busy);
        }
        {
            // A press already accepted by the shell may not have reached
            // HTTP yet. Give its worker priority, even before overlay display.
            let tray = self.app.state::<TrayState>();
            let mut shortcuts = lock_unpoisoned(&tray.shortcuts);
            if shortcuts.pending != 0 || shortcuts.reserved_by.is_some() {
                return Err(Problem::Busy);
            }
            shortcuts.reserved_by = Some(self.id);
        }
        let manager = self.app.state::<BackendManager>();
        // A live start may have won while standby was joining. Only the
        // controller can compare its activity and close admission atomically.
        reserve(&manager, session, revision)?;
        if !manager.shutdown_checked(
            BackendShutdown::Update(self.id),
            Duration::from_secs(12),
            Some(session),
        ) || EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst)
        {
            return Err(Problem::Changed);
        }
        Ok(())
    }

    fn check_imports(&self) -> Result<(), Problem> {
        match self.app.state::<FileImportState>().idle_generation() {
            None => Err(Problem::Busy),
            Some(current) if current != self.file_generation => Err(Problem::Changed),
            Some(_) => Ok(()),
        }
    }

    // Do not reserve imports while checking or downloading. A File selection
    // wins even when it finishes between the two backend snapshots.
    fn reserve(&mut self) -> Result<(), Problem> {
        let tray = self.app.state::<TrayState>();
        let mut state = lock_unpoisoned(&tray.inner);
        if EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst)
            || !TrayStatus::from(&*state).idle_for_update()
        {
            return Err(Problem::Busy);
        }
        // A cancelled attempt cannot even transiently block another import.
        // File admission never calls into the tray while holding its mutex.
        let pending = state.pending(self.id)?;
        let reservation = self
            .app
            .state::<FileImportState>()
            .reserve_update(self.file_generation)
            .ok_or(Problem::Changed)?;
        pending.cancel_on_close = None;
        self.reservation = Some(reservation);
        Ok(())
    }

    async fn confirm(
        &self,
        events: &Channel<InstallEvent>,
        event: impl FnOnce(String) -> InstallEvent,
    ) -> Result<(), Problem> {
        // The live socket belongs to the calling document. Require a fresh,
        // single-use response before download and again after the final read.
        let challenge = Uuid::new_v4();
        let (sender, receiver) = sync_channel(1);
        {
            let tray = self.app.state::<TrayState>();
            let mut state = lock_unpoisoned(&tray.inner);
            state.pending(self.id)?.confirmation = Some((challenge, sender));
        }
        let deadline = Instant::now() + Duration::from_secs(5);
        events
            .send(event(challenge.to_string()))
            .map_err(|_| Problem::Unconfirmed)?;
        match async_runtime::spawn_blocking(move || {
            receiver.recv_timeout(deadline.saturating_duration_since(Instant::now()))
        })
        .await
        {
            Ok(Ok(true)) if Instant::now() <= deadline => Ok(()),
            Ok(Ok(false)) => Err(Problem::Changed),
            _ => Err(Problem::Unconfirmed),
        }
    }
}

impl<R: Runtime> Drop for Admission<R> {
    fn drop(&mut self) {
        // This guard moves into the blocking installer call. A failed launch
        // can therefore recover even after its originating WebView vanished.
        if self.reservation.is_some() && !EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst) {
            let resumed = self
                .app
                .state::<BackendManager>()
                .finish_update(Some(self.id));
            if resumed && self.standby_suspended {
                crate::audio_sidecar_client::resume_standby_audio_sidecar();
            }
        }
        {
            let tray = self.app.state::<TrayState>();
            let mut shortcuts = lock_unpoisoned(&tray.shortcuts);
            if shortcuts.reserved_by == Some(self.id) {
                shortcuts.reserved_by = None;
            }
        }
        self.reservation = None;
        update_tray_status_for_app(&self.app, |state| {
            if state
                .install_handoff
                .as_ref()
                .is_some_and(|h| h.id == self.id)
            {
                state.try_finish(self.owner);
            }
        });
    }
}

pub(crate) fn release_window<R: Runtime>(app: &AppHandle<R>, label: &str) {
    if let Some(owner) = Owner::for_window(label) {
        if app.try_state::<TrayState>().is_some() {
            update_tray_status_for_app(app, |state| {
                if state
                    .install_handoff
                    .as_ref()
                    .is_some_and(|h| h.cancel_on_close.is_some())
                {
                    state.try_finish(owner);
                }
            });
        }
    }
}

#[tauri::command]
pub(crate) fn confirm_desktop_update_install(
    window: WebviewWindow,
    challenge: String,
    accepted: bool,
) -> bool {
    let (Some(owner), Ok(id)) = (
        Owner::for_window(window.label()),
        Uuid::parse_str(&challenge),
    ) else {
        return false;
    };
    let tray = window.state::<TrayState>();
    let mut state = lock_unpoisoned(&tray.inner);
    state.confirm(owner, id, accepted)
}

#[derive(Serialize)]
#[serde(
    tag = "event",
    rename_all = "camelCase",
    rename_all_fields = "camelCase"
)]
pub(crate) enum InstallEvent {
    Download {
        challenge: String,
        version: String,
        date: Option<String>,
        notes: Option<String>,
    },
    Progress {
        downloaded_bytes: u64,
        total_bytes: Option<u64>,
        percent: Option<u8>,
    },
    Install {
        challenge: String,
        downloaded_bytes: usize,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) enum Outcome {
    InProgress,
    Current,
    Installed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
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

async fn check(builder: UpdaterBuilder) -> Result<Option<Update>, Problem> {
    let updater = builder.timeout(Duration::from_secs(20)).build()?;
    let update = updater.check().await?;
    if update
        .as_ref()
        .is_some_and(|u| u.download_url.scheme() != "https")
    {
        return Err(Problem::Verification);
    }
    Ok(update)
}

fn publish_version<R: Runtime>(app: &AppHandle<R>, update: Option<&Update>, id: Option<Uuid>) {
    update_tray_status_for_app(app, |status| {
        if status.install_handoff.as_ref().map(|handoff| handoff.id) == id {
            status.update_available = update.is_some();
            status.update_version = update.map(|u| u.version.clone());
            status.update_message.clear();
        }
    });
}

pub(crate) fn check_from_tray<R: Runtime>(app: &AppHandle<R>) {
    let app = app.clone();
    async_runtime::spawn(async move {
        match check(app.updater_builder()).await {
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

fn confirm_session(manager: &BackendManager, session: BackendSession) -> Result<(), Problem> {
    if lock_unpoisoned(&manager.state).owns_session(session) {
        Ok(())
    } else {
        Err(Problem::Changed)
    }
}

// Never pool or retry this conditional shutdown. A missing reply, a legacy
// endpoint or a response from a different revision cannot authorize launch.
fn post_reservation(
    port: u16,
    revision: &str,
    authorize: impl FnOnce(&TcpStream) -> Result<String, Problem>,
) -> Result<(), Problem> {
    let deadline = Instant::now() + Duration::from_secs(4);
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500))
        .map_err(|_| Problem::Unconfirmed)?;
    stream
        .set_write_timeout(Some(Duration::from_secs(1)))
        .map_err(|_| Problem::Unconfirmed)?;
    let token = authorize(&stream)?;
    if token.trim().is_empty() || token.contains(['\r', '\n']) || Instant::now() >= deadline {
        return Err(Problem::Unconfirmed);
    }
    let body = serde_json::json!({"apiVersion":"1", "revision":revision}).to_string();
    let request = build_backend_http_request(
        "POST",
        "/api/runtime/update-reservation",
        port,
        &token,
        &body,
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|_| Problem::Unconfirmed)?;
    let mut reader = ShutdownResponseReader { stream, deadline };
    let response =
        read_backend_http_response(&mut reader, 4096).map_err(|_| Problem::Unconfirmed)?;
    let mut parts = response.status.split_ascii_whitespace();
    if !matches!(parts.next(), Some("HTTP/1.0" | "HTTP/1.1")) || Instant::now() > deadline {
        return Err(Problem::Unconfirmed);
    }
    match parts.next() {
        Some("200") => {}
        Some("409") => return Err(Problem::Changed),
        _ => return Err(Problem::Unconfirmed),
    }
    let reply: Value = serde_json::from_str(&response.body).map_err(|_| Problem::Unconfirmed)?;
    if reply["apiVersion"] == "1"
        && reply["reserved"] == true
        && reply["revision"].as_str() == Some(revision)
    {
        Ok(())
    } else {
        Err(Problem::Unconfirmed)
    }
}

pub(super) fn reserve_backend(
    manager: &BackendManager,
    session: BackendSession,
    revision: &str,
) -> Result<(), Problem> {
    let pid = session.child_pid.ok_or(Problem::Unconfirmed)?;
    let result = post_reservation(session.port, revision, |stream| {
        // Verify this exact connected listener and its original live process
        // handle before writing credentials. Never hold the lock over HTTP.
        let mut state = manager.state.try_lock().map_err(|_| Problem::Changed)?;
        if !state.owns_session(session) {
            return Err(Problem::Changed);
        }
        let redirector = state
            .job
            .as_ref()
            .filter(|_| state.launch_kind == "python-module");
        if !shutdown_endpoint::owned_by_backend(stream, pid, redirector)
            || !matches!(
                state.child.as_mut().map(|child| child.try_wait()),
                Some(Ok(None))
            )
        {
            return Err(Problem::Unconfirmed);
        }
        Ok(state.session_token.clone())
    });
    if result == Err(Problem::Unconfirmed) {
        // A lost ACK can still mean the server is draining. Wake supervision
        // for this generation without ever stopping a replacement process.
        if let Ok(mut state) = manager.state.try_lock() {
            if state.owns_session(session) {
                state.invalidate_readiness();
            }
        }
    }
    result
}

async fn confirm_idle<R: Runtime>(app: &AppHandle<R>) -> Result<(BackendSession, String), Problem> {
    let app = app.clone();
    async_runtime::spawn_blocking(move || {
        let manager = app.state::<BackendManager>();
        let session = lock_unpoisoned(&manager.state).session();
        let revision = read_revision(&app)?;
        confirm_session(&manager, session)?;
        if !tray_status_for_app(&app).idle_for_update() {
            return Err(Problem::Busy);
        }
        Ok((session, revision))
    })
    .await
    .map_err(|_| Problem::Unconfirmed)?
}

// Never hand a package to the installer on an interrupted or stale admission.
// The second read is deliberately after download() returns, including verification.
async fn guarded_download<S, T, Revision: PartialEq>(
    read: impl Fn() -> S,
    transfer: impl Future<Output = Result<T, Problem>>,
) -> Result<(T, Revision), Problem>
where
    S: Future<Output = Result<Revision, Problem>>,
{
    let revision = read().await?;
    let verified = transfer.await?;
    if read().await? != revision {
        return Err(Problem::Changed);
    }
    Ok((verified, revision))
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

async fn download(
    mut update: Update,
    events: Option<&Channel<InstallEvent>>,
) -> Result<(Update, Vec<u8>), Problem> {
    update.timeout = Some(Duration::from_secs(30 * 60));
    if events.is_none() {
        feedback(Feedback::Downloading(None));
    }
    let mut progress = DownloadProgress::default();
    let bytes = update
        .download(
            |chunk, total| {
                let previous = progress.bytes;
                let percent = progress.advance(chunk, total);
                if let Some(events) = events {
                    // Coalesce IPC to percent changes, or one per MiB for
                    // unknown lengths. Never send package bytes to the UI.
                    let total_bytes = total.filter(|size| *size > 0);
                    if percent.is_some()
                        || (total_bytes.is_none()
                            && (previous == 0 || previous >> 20 != progress.bytes >> 20))
                    {
                        let _ = events.send(InstallEvent::Progress {
                            downloaded_bytes: progress.bytes,
                            total_bytes,
                            percent,
                        });
                    }
                } else if let Some(percent) = percent {
                    feedback(Feedback::Downloading(Some(percent)));
                }
            },
            || {
                if events.is_none() {
                    feedback(Feedback::Verifying);
                }
            },
        )
        .await?;
    Ok((update, bytes))
}

// Cancel the actual transfer on document close, including when a stalled
// connection produces no more progress callbacks. Never cancel a launch.
async fn while_open<T>(
    mut closed: async_runtime::Receiver<()>,
    work: impl Future<Output = Result<T, Problem>>,
) -> Result<T, Problem> {
    let mut work = pin!(work);
    poll_fn(|cx| {
        if closed.poll_recv(cx).is_ready() {
            return Poll::Ready(Err(Problem::Changed));
        }
        work.as_mut().poll(cx)
    })
    .await
}

struct VerifiedUpdate {
    update: Update,
    bytes: Vec<u8>,
    session: BackendSession,
    revision: String,
}

async fn prepare<R: Runtime>(
    admission: &Admission<R>,
    events: Option<&Channel<InstallEvent>>,
) -> Result<Option<VerifiedUpdate>, Problem> {
    let app = &admission.app;
    // The plugin's post-extraction hook cannot veto launch. Override its
    // cleanup so a failed ShellExecuteW leaves the tray and windows intact.
    let builder = app.updater_builder().on_before_exit(|| {});
    let update = check(builder).await?;
    publish_version(app, update.as_ref(), Some(admission.id));
    let Some(update) = update else {
        return Ok(None);
    };
    admission.check_imports()?;
    if let Some(events) = events {
        admission
            .confirm(events, |challenge| InstallEvent::Download {
                challenge,
                version: update.version.clone(),
                date: update.raw_json["pub_date"].as_str().map(str::to_owned),
                notes: update.body.clone(),
            })
            .await?;
    }
    let ((update, bytes), (session, revision)) = guarded_download(|| confirm_idle(app), async {
        admission.check_imports()?;
        download(update, events).await
    })
    .await?;
    admission.check_imports()?;
    if let Some(events) = events {
        admission
            .confirm(events, |challenge| InstallEvent::Install {
                challenge,
                downloaded_bytes: bytes.len(),
            })
            .await?;
    }
    Ok(Some(VerifiedUpdate {
        update,
        bytes,
        session,
        revision,
    }))
}

async fn install<R: Runtime>(
    (mut admission, closed): Attempt<R>,
    events: Option<Channel<InstallEvent>>,
) -> Result<Outcome, Problem> {
    let prepared = while_open(closed, prepare(&admission, events.as_ref())).await?;
    let Some(VerifiedUpdate {
        update,
        bytes,
        session,
        revision,
    }) = prepared
    else {
        return Ok(Outcome::Current);
    };
    async_runtime::spawn_blocking(move || -> Result<Outcome, Problem> {
        // Recheck ownership, tray activity and the File generation under
        // their respective locks at the last cancellable boundary.
        admission.reserve()?;
        if admission.owner == Owner::NativeTray {
            feedback(Feedback::Installing);
        }
        admission.standby_suspended = true;
        let stopped =
            crate::audio_sidecar_client::suspend_standby_audio_sidecar("desktopUpdateBegin");
        admission.stop_after_standby(session, &revision, reserve_backend)?;
        write_shell_log(&format!(
            "desktop update handoff (mode=quiet, source={:?}, stopped_standby={stopped})",
            admission.owner
        ));
        // Keep both gates sealed through re-verification, extraction and
        // launch. On Windows only an error returns. Drop restores this owner.
        if let Err(error) = update.install(bytes) {
            let reason = Problem::from(error);
            if admission.owner != Owner::NativeTray {
                // The requesting document may already be gone.
                feedback(Feedback::Failed(reason));
            }
            return Err(reason);
        }
        #[cfg(not(windows))]
        admission.app.restart();
        #[cfg(windows)]
        Ok(Outcome::Installed)
    })
    .await
    .map_err(|_| Problem::Failed)?
}

#[tauri::command]
pub(crate) async fn install_desktop_update(
    window: WebviewWindow,
    on_event: Channel<InstallEvent>,
) -> Result<Outcome, Problem> {
    let owner = Owner::for_window(window.label()).ok_or(Problem::Unconfirmed)?;
    let Some(attempt) = begin(window.app_handle(), owner)? else {
        return Ok(Outcome::InProgress);
    };
    install(attempt, Some(on_event)).await
}

pub(crate) fn install_from_tray<R: Runtime>(app: &AppHandle<R>) {
    match begin(app, Owner::NativeTray) {
        Ok(Some(attempt)) => {
            async_runtime::spawn(async move {
                match install(attempt, None).await {
                    Err(reason) => feedback(Feedback::Failed(reason)),
                    Ok(Outcome::Current) => feedback(Feedback::Current),
                    _ => {}
                }
            });
        }
        Ok(None) => {} // An existing owner continues undisturbed.
        Err(reason) => {
            // The Win32 panel optimistically disabled the button on click.
            // A File veto before admission generates no tray status change.
            super::refresh_tray_menu_for_app(app, "desktop update refused");
            feedback(Feedback::Failed(reason));
        }
    }
}

#[cfg(test)]
#[path = "tests/desktop_update_test.rs"]
mod tests;
