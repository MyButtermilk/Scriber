#[cfg(all(not(test), not(windows)))]
use serde::Serialize;
use serde_json::{json, Value};
use std::collections::VecDeque;
#[cfg(all(not(test), windows))]
use std::sync::atomic::{AtomicBool, Ordering};
#[cfg(not(test))]
use std::sync::mpsc;
use std::sync::{Mutex, OnceLock};
#[cfg(not(test))]
use std::time::Duration;
#[cfg(not(test))]
use tauri::Manager;
#[cfg(all(not(test), not(windows)))]
use tauri::{Emitter, LogicalPosition, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
#[cfg(all(not(test), windows))]
use tauri_winrt_notification::{Duration as ToastDuration, Toast};
#[cfg(all(not(test), windows))]
use windows::UI::Notifications::{NotificationSetting, ToastNotificationManager};
#[cfg(all(not(test), windows))]
use windows_core::HSTRING;
#[cfg(all(not(test), windows))]
use windows_sys::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, IsIconic, IsWindowVisible};

pub const OVERLAY_WINDOW_LABEL: &str = "recording-overlay";
#[cfg(all(not(test), not(windows)))]
pub const OVERLAY_EVENT: &str = "scriber-overlay-state";

#[cfg_attr(all(not(test), windows), allow(dead_code))]
const OVERLAY_WIDTH: f64 = crate::win32_overlay_render::LOGICAL_PILL_WIDTH as f64;
#[cfg_attr(all(not(test), windows), allow(dead_code))]
const OVERLAY_HEIGHT: f64 = crate::win32_overlay_render::LOGICAL_PILL_HEIGHT as f64;
#[cfg_attr(all(not(test), windows), allow(dead_code))]
const OVERLAY_BOTTOM_MARGIN: f64 = crate::win32_overlay_render::LOGICAL_BOTTOM_MARGIN as f64;
const MAX_FALLBACK_NOTIFICATION_EVENTS: usize = 100;
#[cfg(all(not(test), windows))]
const FALLBACK_NOTIFICATION_RESULT_TIMEOUT: Duration = Duration::from_millis(350);
#[cfg(all(not(test), not(windows)))]
const OVERLAY_UI_COMMAND_TIMEOUT: Duration = Duration::from_secs(2);

#[cfg(not(test))]
static OVERLAY_APP_HANDLE: OnceLock<tauri::AppHandle> = OnceLock::new();
static OVERLAY_STATE: OnceLock<Mutex<OverlayState>> = OnceLock::new();
static OVERLAY_MUTATION_LANE: OnceLock<Mutex<()>> = OnceLock::new();
#[cfg(all(not(test), windows))]
static FALLBACK_NOTIFICATION_HISTORY: OnceLock<Mutex<FallbackNotificationHistory>> =
    OnceLock::new();
#[cfg(all(not(test), windows))]
static FALLBACK_NOTIFICATION_WORKER_ACTIVE: AtomicBool = AtomicBool::new(false);

#[derive(Debug, Default)]
struct FallbackNotificationHistory {
    accepted_events: VecDeque<String>,
}

impl FallbackNotificationHistory {
    fn contains(&self, event_id: &str) -> bool {
        self.accepted_events
            .iter()
            .any(|accepted_event_id| accepted_event_id == event_id)
    }

    fn record(&mut self, event_id: String) {
        if self.contains(&event_id) {
            return;
        }
        self.accepted_events.push_back(event_id);
        while self.accepted_events.len() > MAX_FALLBACK_NOTIFICATION_EVENTS {
            self.accepted_events.pop_front();
        }
    }
}

#[cfg(all(not(test), windows))]
struct FallbackNotificationWorkerReservation;

#[cfg(all(not(test), windows))]
impl Drop for FallbackNotificationWorkerReservation {
    fn drop(&mut self) {
        FALLBACK_NOTIFICATION_WORKER_ACTIVE.store(false, Ordering::Release);
    }
}

#[derive(Debug, Clone)]
struct OverlayState {
    revision: u64,
    preview_id: Option<String>,
    owner_id: Option<String>,
    retired_preview_ids: VecDeque<String>,
    mode: String,
    error_category: Option<String>,
    visible: bool,
    cursor_events_ignored: bool,
    last_rms: f64,
    visualizer_style: String,
    visualizer_bar_count: u32,
    window_created: bool,
    renderer_ready: bool,
    #[cfg_attr(test, allow(dead_code))]
    position_initialized: bool,
}

impl Default for OverlayState {
    fn default() -> Self {
        Self {
            revision: 0,
            preview_id: None,
            owner_id: None,
            retired_preview_ids: VecDeque::new(),
            mode: "hidden".to_string(),
            error_category: None,
            visible: false,
            cursor_events_ignored: true,
            last_rms: 0.0,
            visualizer_style: "bars".to_string(),
            visualizer_bar_count: 60,
            window_created: false,
            renderer_ready: false,
            position_initialized: false,
        }
    }
}

impl OverlayState {
    fn transition(&mut self, mode: &str, visible: bool) {
        self.revision = self.revision.saturating_add(1);
        self.preview_id = None;
        self.owner_id = None;
        self.mode = mode.to_string();
        self.error_category = None;
        self.visible = visible;
    }

    fn preview_cleanup_is_current(&self, expected_id: &str) -> bool {
        self.preview_id.as_deref() == Some(expected_id)
            && self.visible
            && self.mode == "initializing"
    }
}

#[cfg(all(not(test), not(windows)))]
#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct OverlayEventPayload {
    api_version: &'static str,
    renderer: &'static str,
    revision: u64,
    mode: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    owner_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    error_category: Option<String>,
    visible: bool,
    rms: Option<f64>,
}

#[cfg(not(test))]
pub fn set_app_handle(app: tauri::AppHandle) {
    let _ = OVERLAY_APP_HANDLE.set(app);
}

#[cfg(test)]
pub fn set_app_handle(_app: tauri::AppHandle) {}

#[cfg(all(not(test), windows))]
pub(crate) fn on_win32_overlay_click_stop(
    owner: Option<uuid::Uuid>,
    target: Option<crate::dictation_target::DictationTarget>,
) -> bool {
    let sent = overlay_app_handle()
        .is_ok_and(|app| crate::stop_live_recording_from_shell(&app, owner, target).is_ok());
    if !sent {
        crate::write_shell_log("native overlay stop was not acknowledged");
    }
    sent
}

#[cfg(all(not(test), windows))]
#[allow(dead_code)]
pub fn create_overlay_window(app: &tauri::App) -> tauri::Result<()> {
    // Native Win32 layered overlay is lazily initialized on first prepare/show,
    // avoiding any WebView2 process at startup or in tray-idle.
    if let Err(err) = crate::win32_overlay::ensure_created() {
        crate::write_shell_log(&format!("win32 native overlay init warning: {err}"));
        return Ok(());
    }
    let style = update_state(|state| {
        state.window_created = true;
        state.renderer_ready = true;
        state.position_initialized = true;
        state.cursor_events_ignored = true;
        state.visualizer_style.clone()
    });
    let locale = crate::ui_locale_for_app(app.handle());
    crate::win32_overlay::prewarm(locale, &style);
    Ok(())
}

#[cfg(all(not(test), not(windows)))]
#[allow(dead_code)]
pub fn create_overlay_window(app: &tauri::App) -> tauri::Result<()> {
    if app.get_webview_window(OVERLAY_WINDOW_LABEL).is_some() {
        mark_overlay_window_created();
        return Ok(());
    }

    let window = WebviewWindowBuilder::new(
        app,
        OVERLAY_WINDOW_LABEL,
        WebviewUrl::App("index.html?overlay=1&overlayMode=initializing".into()),
    )
    .title("Scriber Recording Overlay")
    .inner_size(OVERLAY_WIDTH, OVERLAY_HEIGHT)
    .resizable(false)
    .decorations(false)
    .transparent(true)
    .shadow(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .focusable(false)
    .visible(false)
    .build()?;
    window.set_ignore_cursor_events(true)?;
    mark_overlay_cursor_events_ignored(true);
    mark_overlay_window_created();
    mark_overlay_renderer_unready();
    position_overlay_window(&window)?;
    mark_overlay_position_initialized();
    Ok(())
}

#[cfg(test)]
#[allow(dead_code)]
pub fn create_overlay_window(_app: &tauri::App) -> tauri::Result<()> {
    Ok(())
}

fn fallback_notification_model(payload: &Value, field: &str) -> Result<String, String> {
    let value = payload
        .get(field)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    if value.is_empty()
        || value.len() > 160
        || !value
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || "._:/-".contains(character))
    {
        return Err(format!("invalid fallback notification field: {field}"));
    }
    Ok(value.to_string())
}

fn fallback_notification_event_id(payload: &Value) -> Result<String, String> {
    let event_id = payload
        .get("eventId")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim();
    if event_id.is_empty()
        || event_id.len() > 200
        || !event_id
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || "._:/-".contains(character))
    {
        return Err("invalid fallback notification eventId".to_string());
    }
    Ok(event_id.to_string())
}

#[cfg(all(not(test), windows))]
fn fallback_notification_history() -> &'static Mutex<FallbackNotificationHistory> {
    FALLBACK_NOTIFICATION_HISTORY.get_or_init(|| Mutex::new(FallbackNotificationHistory::default()))
}

fn fallback_notification_model_label(model: &str) -> String {
    match model
        .split(':')
        .next()
        .unwrap_or_default()
        .to_ascii_lowercase()
        .as_str()
    {
        "cerebras/gemma-4-31b" => "Gemma 4 31B".to_string(),
        "openai/gpt-oss-120b" => "GPT-OSS 120B".to_string(),
        "google/gemini-2.5-flash-lite" => "Gemini 2.5 Flash Lite".to_string(),
        "minimax/minimax-m3" => "MiniMax M3".to_string(),
        "z-ai/glm-5.2" => "GLM 5.2".to_string(),
        "z-ai/glm-5.3-flash" => "GLM 5.3 Flash".to_string(),
        _ => model.to_string(),
    }
}

fn fallback_notification_copy(
    primary_model: &str,
    fallback_model: &str,
    locale: crate::UiLocale,
) -> (String, String) {
    let primary = fallback_notification_model_label(primary_model);
    let fallback = fallback_notification_model_label(fallback_model);
    match locale {
        crate::UiLocale::De => (
            "Fallback-Modell verwendet".to_string(),
            format!("Scriber hat für dieses Diktat {fallback} statt {primary} verwendet."),
        ),
        crate::UiLocale::En => (
            "Fallback model used".to_string(),
            format!("Scriber used {fallback} instead of {primary} for this dictation."),
        ),
    }
}

#[cfg(all(not(test), windows))]
fn require_windows_notifications_enabled(app_id: &str) -> Result<(), String> {
    let notifier = ToastNotificationManager::CreateToastNotifierWithId(&HSTRING::from(app_id))
        .map_err(|err| format!("desktop notification availability check failed: {err}"))?;
    let setting = notifier
        .Setting()
        .map_err(|err| format!("desktop notification setting check failed: {err}"))?;
    if setting != NotificationSetting::Enabled {
        return Err(
            "desktop notifications are disabled by Windows policy or user settings".to_string(),
        );
    }
    Ok(())
}

#[cfg(all(not(test), windows))]
fn main_window_can_show_in_app_toast(app: &tauri::AppHandle) -> bool {
    let Some(window) = app.get_webview_window("main") else {
        return false;
    };
    let Ok(hwnd) = window.hwnd() else {
        return false;
    };
    unsafe {
        IsWindowVisible(hwnd.0) != 0 && IsIconic(hwnd.0) == 0 && GetForegroundWindow() == hwnd.0
    }
}

#[cfg(all(not(test), windows))]
fn submit_windows_fallback_notification(
    app_id: &str,
    title: &str,
    body: &str,
) -> Result<(), String> {
    require_windows_notifications_enabled(app_id)?;
    Toast::new(app_id)
        .title(title)
        .text1(body)
        .duration(ToastDuration::Short)
        .show()
        .map_err(|err| format!("desktop notification failed: {err}"))
}

fn live_mic_error_category(payload: &Value) -> Result<String, String> {
    let raw = payload
        .get("category")
        .and_then(Value::as_str)
        .unwrap_or_default();
    normalize_error_category(raw).ok_or_else(|| "invalid live mic error category".to_string())
}

fn live_mic_error_notification_copy(category: &str, locale: crate::UiLocale) -> (String, String) {
    match (category, locale) {
        ("transient_network", crate::UiLocale::De) => (
            "Diktat fehlgeschlagen".to_string(),
            "Keine Verbindung zum Transkriptionsdienst. Bitte prüfe deine Internetverbindung und versuche es erneut.".to_string(),
        ),
        ("transient_network", crate::UiLocale::En) => (
            "Dictation failed".to_string(),
            "Could not connect to the transcription service. Please check your internet connection and try again.".to_string(),
        ),
        ("transient_provider", crate::UiLocale::De) => (
            "Diktat fehlgeschlagen".to_string(),
            "Der Transkriptionsdienst ist vorübergehend nicht erreichbar. Bitte versuche es gleich erneut.".to_string(),
        ),
        ("transient_provider", crate::UiLocale::En) => (
            "Dictation failed".to_string(),
            "The transcription service is temporarily unavailable. Please try again shortly.".to_string(),
        ),
        ("auth_invalid", crate::UiLocale::De) => (
            "API-Schlüssel ungültig".to_string(),
            "Der API-Schlüssel wurde abgelehnt. Bitte prüfe deine Zugangsdaten in den Einstellungen.".to_string(),
        ),
        ("auth_invalid", crate::UiLocale::En) => (
            "Invalid API key".to_string(),
            "Your API key was rejected. Please check your credentials in Settings.".to_string(),
        ),
        ("auth_expired", crate::UiLocale::De) => (
            "Abo oder Guthaben prüfen".to_string(),
            "Der Transkriptionsdienst erfordert ein aktives Abo oder Guthaben.".to_string(),
        ),
        ("auth_expired", crate::UiLocale::En) => (
            "Plan or billing required".to_string(),
            "The transcription service requires payment or an active plan.".to_string(),
        ),
        ("provider_limit", crate::UiLocale::De) => (
            "Anfragelimit erreicht".to_string(),
            "Limit oder Kontingent des Transkriptionsdienstes erreicht. Bitte kurz warten oder Anbieter wechseln.".to_string(),
        ),
        ("provider_limit", crate::UiLocale::En) => (
            "Provider limit reached".to_string(),
            "Transcription provider rate limit or quota reached. Please wait or switch provider.".to_string(),
        ),
        ("device_unavailable", crate::UiLocale::De) => (
            "Mikrofon nicht verfügbar".to_string(),
            "Das ausgewählte Mikrofon ist nicht verfügbar. Bitte neu verbinden oder in den Einstellungen prüfen.".to_string(),
        ),
        ("device_unavailable", crate::UiLocale::En) => (
            "Microphone unavailable".to_string(),
            "The selected microphone is unavailable. Please reconnect it or check Settings.".to_string(),
        ),
        ("device_permission", crate::UiLocale::De) => (
            "Mikrofonzugriff blockiert".to_string(),
            "Bitte erlaube den Mikrofonzugriff in den Windows-Einstellungen und versuche es erneut.".to_string(),
        ),
        ("device_permission", crate::UiLocale::En) => (
            "Microphone access blocked".to_string(),
            "Please allow microphone access in Windows Settings and try again.".to_string(),
        ),
        ("config_invalid", crate::UiLocale::De) => (
            "Konfiguration prüfen".to_string(),
            "Die Einstellungen für die Transkription sind unvollständig oder ungültig.".to_string(),
        ),
        ("config_invalid", crate::UiLocale::En) => (
            "Check configuration".to_string(),
            "Your transcription settings are incomplete or invalid.".to_string(),
        ),
        ("audio_invalid", crate::UiLocale::De) => (
            "Audio konnte nicht verarbeitet werden".to_string(),
            "Die Aufnahme konnte nicht verarbeitet werden. Bitte versuche es erneut.".to_string(),
        ),
        ("audio_invalid", crate::UiLocale::En) => (
            "Audio could not be processed".to_string(),
            "The recording could not be processed. Please try again.".to_string(),
        ),
        (_, crate::UiLocale::De) => (
            "Diktat fehlgeschlagen".to_string(),
            "Die Transkription ist fehlgeschlagen und es wurde kein Text eingefügt. Bitte versuche es erneut.".to_string(),
        ),
        (_, crate::UiLocale::En) => (
            "Dictation failed".to_string(),
            "Transcription failed and no text was inserted. Please try again.".to_string(),
        ),
    }
}

fn dictation_insertion_skipped_copy(
    payload: &Value,
    locale: crate::UiLocale,
) -> Result<(&'static str, &'static str), String> {
    let reason = payload
        .as_object()
        .filter(|fields| fields.len() == 1)
        .and_then(|fields| fields.get("reason"))
        .and_then(Value::as_str);
    match (reason, locale) {
        (Some("target_changed" | "target_unavailable"), crate::UiLocale::De) => Ok((
            "Diktat nicht eingefügt",
            "Du kannst dein Diktat aus dem Verlauf kopieren und im gewünschten Fenster einfügen.",
        )),
        (Some("target_changed" | "target_unavailable"), crate::UiLocale::En) => Ok((
            "Dictation not inserted",
            "You can copy your dictation from History and paste it into the intended window.",
        )),
        (Some("clipboard_changed"), crate::UiLocale::De) => Ok((
            "Diktat nicht eingefügt",
            "Die Zwischenablage hat sich geändert. Du kannst dein Diktat aus dem Verlauf kopieren.",
        )),
        (Some("clipboard_changed"), crate::UiLocale::En) => Ok((
            "Dictation not inserted",
            "The clipboard changed before pasting. You can copy your dictation from History.",
        )),
        (Some("insertion_unconfirmed"), crate::UiLocale::De) => Ok((
            "Einfügen nicht bestätigt",
            "Prüfe zuerst das Zielfenster, damit du nichts doppelt einfügst. Fehlt der Text, kopiere ihn aus dem Verlauf.",
        )),
        (Some("insertion_unconfirmed"), crate::UiLocale::En) => Ok((
            "Insertion unconfirmed",
            "Check the target window first to avoid pasting twice. If the text is missing, copy it from History.",
        )),
        (Some("method_unsupported"), crate::UiLocale::De) => Ok((
            "Diktat manuell einfügen",
            "Kopiere dein Diktat aus dem Verlauf und füge es im gewünschten Fenster ein.",
        )),
        (Some("method_unsupported"), crate::UiLocale::En) => Ok((
            "Paste your dictation manually",
            "Copy your dictation from History and paste it into the intended window.",
        )),
        _ => Err("invalid dictation insertion notification".to_string()),
    }
}

#[cfg(not(test))]
fn show_windows_desktop_notification(
    app: &tauri::AppHandle,
    event_id: Option<String>,
    title: String,
    body: String,
) -> Result<Value, String> {
    #[cfg(windows)]
    {
        // When the main window is foreground, the app-global Radix toast is the visible owner.
        // Background dictation uses a native Windows toast so the notice remains visible over the
        // target application without forcing Scriber to the foreground.
        if main_window_can_show_in_app_toast(app) {
            return Ok(json!({
                "accepted": false,
                "delivery": "inApp",
                "duplicate": false,
            }));
        }

        // Reason-only notices have no event identity. A later dictation may have the same reason.
        if let Some(event_id) = &event_id {
            let history = match fallback_notification_history().lock() {
                Ok(history) => history,
                Err(_) => {
                    return Err("fallback notification history lock poisoned".to_string());
                }
            };
            if history.contains(event_id) {
                return Ok(json!({ "accepted": true, "duplicate": true }));
            }
        }

        FALLBACK_NOTIFICATION_WORKER_ACTIVE
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .map_err(|_| "desktop notification worker is busy".to_string())?;

        // A prior worker can finish between the history check and reservation. Reconcile once
        // after owning the lane so the same event is never submitted twice.
        if let Some(event_id) = &event_id {
            let history = match fallback_notification_history().lock() {
                Ok(history) => history,
                Err(_) => {
                    FALLBACK_NOTIFICATION_WORKER_ACTIVE.store(false, Ordering::Release);
                    return Err("fallback notification history lock poisoned".to_string());
                }
            };
            if history.contains(event_id) {
                FALLBACK_NOTIFICATION_WORKER_ACTIVE.store(false, Ordering::Release);
                return Ok(json!({ "accepted": true, "duplicate": true }));
            }
        }

        let app_id = app.config().identifier.clone();
        let (result_tx, result_rx) = mpsc::sync_channel(1);
        let worker = std::thread::Builder::new()
            .name("scriber-desktop-notification".to_string())
            .spawn(move || {
                let _reservation = FallbackNotificationWorkerReservation;
                let result = submit_windows_fallback_notification(&app_id, &title, &body);
                if let (Ok(()), Some(event_id)) = (&result, event_id) {
                    let mut history = fallback_notification_history()
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    history.record(event_id);
                }
                let _ = result_tx.send(result);
            });
        if let Err(err) = worker {
            FALLBACK_NOTIFICATION_WORKER_ACTIVE.store(false, Ordering::Release);
            return Err(format!(
                "desktop notification worker could not start: {err}"
            ));
        }

        match result_rx.recv_timeout(FALLBACK_NOTIFICATION_RESULT_TIMEOUT) {
            Ok(Ok(())) => Ok(json!({ "accepted": true, "duplicate": false })),
            Ok(Err(err)) => Err(err),
            Err(mpsc::RecvTimeoutError::Timeout) => {
                Err("desktop notification submission timed out".to_string())
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                Err("desktop notification worker disconnected".to_string())
            }
        }
    }
    #[cfg(not(windows))]
    {
        let _ = (app, event_id, title, body);
        Err("desktop notification is supported only on Windows".to_string())
    }
}

#[cfg(not(test))]
pub fn show_post_processing_fallback_notification(payload: &Value) -> Result<Value, String> {
    let event_id = fallback_notification_event_id(payload)?;
    let primary_model = fallback_notification_model(payload, "primaryModel")?;
    let fallback_model = fallback_notification_model(payload, "fallbackModel")?;
    let app = overlay_app_handle()?;
    let (title, body) = fallback_notification_copy(
        &primary_model,
        &fallback_model,
        crate::ui_locale_for_app(&app),
    );
    show_windows_desktop_notification(&app, Some(event_id), title, body)
}

#[cfg(test)]
pub fn show_post_processing_fallback_notification(payload: &Value) -> Result<Value, String> {
    fallback_notification_event_id(payload)?;
    fallback_notification_model(payload, "primaryModel")?;
    fallback_notification_model(payload, "fallbackModel")?;
    Err("desktop notification runtime is unavailable in tests".to_string())
}

#[cfg(not(test))]
pub fn show_live_mic_error_notification(payload: &Value) -> Result<Value, String> {
    let event_id = fallback_notification_event_id(payload)?;
    let category = live_mic_error_category(payload)?;
    let app = overlay_app_handle()?;
    let (title, body) = live_mic_error_notification_copy(&category, crate::ui_locale_for_app(&app));
    show_windows_desktop_notification(&app, Some(event_id), title, body)
}

#[cfg(test)]
pub fn show_live_mic_error_notification(payload: &Value) -> Result<Value, String> {
    fallback_notification_event_id(payload)?;
    live_mic_error_category(payload)?;
    Err("desktop notification runtime is unavailable in tests".to_string())
}

#[cfg(not(test))]
pub fn show_dictation_insertion_skipped_notification(payload: &Value) -> Result<Value, String> {
    let app = overlay_app_handle()?;
    let (title, body) = dictation_insertion_skipped_copy(payload, crate::ui_locale_for_app(&app))?;
    show_windows_desktop_notification(&app, None, title.to_string(), body.to_string())
}

#[cfg(test)]
pub fn show_dictation_insertion_skipped_notification(payload: &Value) -> Result<Value, String> {
    dictation_insertion_skipped_copy(payload, crate::UiLocale::En)?;
    Err("desktop notification runtime is unavailable in tests".to_string())
}

#[allow(dead_code)]
pub fn handle_shell_command(command: &str, payload: &Value) -> Result<Value, String> {
    // This entry point is intentionally non-scheduling for code already running on Tauri's UI
    // thread. Off-thread callers (shell IPC, global hotkeys, smoke workers) must use
    // `handle_shell_command_on_ui_thread`; scheduling and synchronously waiting from the UI thread
    // itself would deadlock until the bounded timeout.
    handle_shell_command_now(command, payload)
}

#[cfg_attr(all(not(test), windows), allow(dead_code))]
fn overlay_command_requires_ui_thread(command: &str) -> bool {
    matches!(command, "overlayPrepare" | "overlayShow" | "overlayHide")
}

#[cfg(all(not(test), windows))]
pub fn handle_shell_command_on_ui_thread(command: &str, payload: &Value) -> Result<Value, String> {
    // On Windows, the native Win32 overlay runs on its own dedicated Win32
    // thread, so routing through Tauri's main UI thread is unnecessary and
    // would couple dictation latency to WebView2 lifecycle work.
    handle_shell_command_now(command, payload)
}

#[cfg(all(not(test), not(windows)))]
pub fn handle_shell_command_on_ui_thread(command: &str, payload: &Value) -> Result<Value, String> {
    if !overlay_command_requires_ui_thread(command) {
        return handle_shell_command_now(command, payload);
    }
    let app = overlay_app_handle()?;
    let command = command.to_string();
    let payload = payload.clone();
    let (result_tx, result_rx) = mpsc::sync_channel(1);
    app.run_on_main_thread(move || {
        let _ = result_tx.send(handle_shell_command_now(&command, &payload));
    })
    .map_err(|err| format!("overlay UI dispatch failed: {err}"))?;
    result_rx
        .recv_timeout(OVERLAY_UI_COMMAND_TIMEOUT)
        .map_err(|_| "overlay UI dispatch timed out".to_string())?
}

#[cfg(test)]
pub fn handle_shell_command_on_ui_thread(command: &str, payload: &Value) -> Result<Value, String> {
    handle_shell_command_now(command, payload)
}

fn handle_shell_command_now(command: &str, payload: &Value) -> Result<Value, String> {
    // Showing and hiding a WebView is a multi-step state transition. Shell IPC can serve
    // independent clients concurrently, and audio-level updates intentionally stay off the UI
    // scheduler, so keep mutations in one owner-level lane instead of relying on transport order.
    let _mutation_guard = if matches!(command, "overlayStatus" | "overlayAudioLevel") {
        None
    } else {
        Some(overlay_mutation_lock())
    };
    #[cfg(not(test))]
    let lifecycle = matches!(command, "overlayShow" | "overlayHide");
    #[cfg(not(test))]
    let started = std::time::Instant::now();
    #[cfg(not(test))]
    let before = lifecycle.then(|| update_state(|state| (state.revision, state.mode.clone())));
    let result = match command {
        "overlayPrepare" => prepare_overlay(payload),
        "overlayShow" => show_overlay(payload),
        "overlayHide" => hide_overlay_if_current(payload),
        "overlayAudioLevel" => record_audio_level(payload),
        "overlayStatus" => Ok(status_payload()),
        _ => Err(format!("unsupported overlay command: {command}")),
    };
    #[cfg(not(test))]
    if let Some((previous_revision, previous_mode)) = before {
        let snapshot = status_payload();
        let next_mode = snapshot["mode"].as_str().unwrap_or("unknown");
        let applied = result.is_ok() && snapshot["revision"].as_u64() != Some(previous_revision);
        crate::write_shell_log(&format!(
            "overlay_transition command={command} from={previous_mode} to={next_mode} revision={} previous_revision={previous_revision} native_visible={} renderer_ready={} elapsed_ms={} outcome={}",
            snapshot["revision"],
            snapshot["nativeVisible"],
            snapshot["rendererReady"],
            started.elapsed().as_millis(),
            if result.is_err() { "failed" } else if !applied { "skipped" } else { "applied" },
        ));
        if applied {
            let next_revision = snapshot["revision"].as_u64().unwrap_or(0);
            if let Ok(app) = overlay_app_handle() {
                crate::sync_tray_recording_from_overlay(&app, next_mode, next_revision);
            }
        }
    }
    result
}

fn show_overlay(payload: &Value) -> Result<Value, String> {
    let mode = normalize_overlay_mode(
        payload
            .get("mode")
            .and_then(Value::as_str)
            .unwrap_or("recording"),
    )?;
    let preview_id = overlay_preview_id(payload, "previewId")?;
    let owner_id = overlay_preview_id(payload, "ownerId")?;
    if preview_id.is_some() && owner_id.is_some() {
        return Err("overlay cannot have both preview and backend owners".to_string());
    }
    let error_category = if mode == "error" {
        payload
            .get("errorCategory")
            .and_then(Value::as_str)
            .and_then(normalize_error_category)
    } else {
        None
    };
    let preview = preview_id.is_some();
    apply_visualizer_settings_from_payload(payload)?;
    // Tray state is asynchronous. A hotkey worker must not replace a backend-owned
    // recording/transcribing window merely because its tray snapshot was stale.
    // A transient error pill is terminal and may be replaced immediately by a new hotkey.
    if preview
        && update_state(|state| {
            (state.visible && state.mode != "error")
                || preview_id
                    .as_deref()
                    .is_some_and(|id| state.retired_preview_ids.iter().any(|r| r == id))
        })
    {
        let mut snapshot = status_payload();
        snapshot["previewApplied"] = json!(false);
        return Ok(snapshot);
    }
    let mut snapshot = show_overlay_mode(mode, preview_id, owner_id, error_category)?;
    if preview {
        snapshot["previewApplied"] = json!(true);
    }
    Ok(snapshot)
}

fn overlay_preview_id(payload: &Value, field: &str) -> Result<Option<String>, String> {
    payload
        .get(field)
        .map(|value| {
            value
                .as_str()
                .and_then(|raw| uuid::Uuid::parse_str(raw).ok())
                .filter(|id| !id.is_nil())
                .map(|id| id.to_string())
                .ok_or_else(|| "invalid overlay identity".to_string())
        })
        .transpose()
}

fn hide_overlay_if_current(payload: &Value) -> Result<Value, String> {
    if let Some(expected) = overlay_preview_id(payload, "expectedOwnerId")? {
        // Backend finalization overlaps a successor's initializing window.
        // Its session check can still see the older session during setup, so
        // compare native ownership under the same mutation lane as the hide.
        if !update_state(|state| state.owner_id.as_deref() == Some(expected.as_str())) {
            return Ok(status_payload());
        }
    }
    if let Some(expected) = overlay_preview_id(payload, "expectedPreviewId")? {
        // Record this preview ID as retired under the mutation lane so a late
        // preview thread cannot show a stale `initializing` pill after cleanup.
        let current = update_state(|state| {
            if !state.retired_preview_ids.iter().any(|r| r == &expected) {
                state.retired_preview_ids.push_back(expected.clone());
                while state.retired_preview_ids.len() > 16 {
                    state.retired_preview_ids.pop_front();
                }
            }
            state.preview_cleanup_is_current(&expected)
        });
        if !current {
            return Ok(status_payload());
        }
    }
    hide_overlay()
}

fn prepare_overlay(payload: &Value) -> Result<Value, String> {
    let mode = normalize_overlay_mode(
        payload
            .get("mode")
            .and_then(Value::as_str)
            .unwrap_or("initializing"),
    )?;
    apply_visualizer_settings_from_payload(payload)?;
    prepare_overlay_mode(mode)
}

#[cfg(all(not(test), windows))]
fn prepare_overlay_mode(_mode: String) -> Result<Value, String> {
    crate::win32_overlay::ensure_created()?;
    let (style, bar_count) = update_state(|state| {
        state.window_created = true;
        state.renderer_ready = true;
        state.position_initialized = true;
        (state.visualizer_style.clone(), state.visualizer_bar_count)
    });
    let locale = overlay_app_handle()
        .map(|app| crate::ui_locale_for_app(&app))
        .unwrap_or(crate::UiLocale::En);
    crate::win32_overlay::set_visualizer_settings(&style, bar_count);
    crate::win32_overlay::prewarm(locale, &style);
    Ok(status_payload())
}

#[cfg(all(not(test), not(windows)))]
fn prepare_overlay_mode(mode: String) -> Result<Value, String> {
    let app = overlay_app_handle()?;
    let window = ensure_overlay_window(&app, &mode)?;
    ensure_overlay_positioned(&window).map_err(|err| format!("overlay position failed: {err}"))?;
    Ok(status_payload())
}

#[cfg(test)]
fn prepare_overlay_mode(_mode: String) -> Result<Value, String> {
    Ok(status_payload())
}

#[cfg(all(not(test), windows))]
fn show_overlay_mode(
    mode: String,
    preview_id: Option<String>,
    owner_id: Option<String>,
    error_category: Option<String>,
) -> Result<Value, String> {
    let (rms, visualizer_style, visualizer_bar_count) = update_state(|state| {
        let rms = if mode == "recording" {
            0.0
        } else {
            state.last_rms
        };
        (
            rms,
            state.visualizer_style.clone(),
            state.visualizer_bar_count,
        )
    });
    let locale = overlay_app_handle()
        .map(|app| crate::ui_locale_for_app(&app))
        .unwrap_or(crate::UiLocale::En);
    let content = crate::win32_overlay_render::OverlayContent::from_status(
        &mode,
        error_category.as_deref(),
        locale,
    );
    let owner = owner_id
        .as_deref()
        .map(uuid::Uuid::parse_str)
        .transpose()
        .map_err(|_| "invalid overlay identity".to_string())?;
    let visible = crate::win32_overlay::sync_visibility(
        content,
        owner,
        locale,
        rms,
        &visualizer_style,
        visualizer_bar_count,
    )?;
    if !visible {
        return Err("overlay show failed: native Win32 window remained hidden".to_string());
    }
    update_state(|state| {
        state.transition(&mode, true);
        state.preview_id = preview_id;
        state.owner_id = owner_id;
        state.error_category = error_category;
        if state.mode == "recording" {
            state.last_rms = 0.0;
        }
        state.window_created = true;
        state.renderer_ready = true;
        state.position_initialized = true;
        state.cursor_events_ignored = false;
    });
    Ok(status_payload())
}

#[cfg(all(not(test), not(windows)))]
fn show_overlay_mode(
    mode: String,
    preview_id: Option<String>,
    owner_id: Option<String>,
    error_category: Option<String>,
) -> Result<Value, String> {
    let app = overlay_app_handle()?;
    let window = ensure_overlay_window(&app, &mode)?;
    ensure_overlay_positioned(&window).map_err(|err| format!("overlay position failed: {err}"))?;
    set_overlay_cursor_events_ignored(&window, true)?;
    show_overlay_window(&window)?;
    let event_payload = update_state(|state| {
        state.transition(&mode, true);
        state.preview_id = preview_id;
        state.owner_id = owner_id;
        state.error_category = error_category;
        if state.mode == "recording" {
            state.last_rms = 0.0;
        }
        OverlayEventPayload {
            api_version: "1",
            renderer: "tauri-webview",
            revision: state.revision,
            mode: state.mode.clone(),
            owner_id: state.owner_id.clone(),
            error_category: state.error_category.clone(),
            visible: state.visible,
            rms: None,
        }
    });
    app.emit_to(OVERLAY_WINDOW_LABEL, OVERLAY_EVENT, event_payload)
        .map_err(|err| format!("overlay event emit failed: {err}"))?;
    set_overlay_cursor_events_ignored(&window, false)?;
    Ok(status_payload())
}

/// Completes the renderer handshake and returns the authoritative native state.
///
/// The overlay WebView is pre-created while hidden. A hotkey can therefore update native state
/// before React has registered its event listener. Returning the current snapshot after listener
/// registration makes that first transition durable instead of relying on one transient event.
pub fn mark_renderer_ready() -> Value {
    update_state(|state| {
        state.renderer_ready = true;
    });
    status_payload()
}

pub fn record_window_event(event: &tauri::WindowEvent) {
    let name = match event {
        tauri::WindowEvent::CloseRequested { .. } => "close_requested",
        tauri::WindowEvent::Destroyed => "destroyed",
        tauri::WindowEvent::Focused(true) => "focused",
        tauri::WindowEvent::Focused(false) => "unfocused",
        _ => return,
    };
    let snapshot = status_payload();
    crate::write_shell_log(&format!(
        "overlay_window event={name} revision={} mode={} requested_visible={} native_visible={}",
        snapshot["revision"],
        snapshot["mode"].as_str().unwrap_or("unknown"),
        snapshot["visible"],
        snapshot["nativeVisible"],
    ));
}

fn overlay_mutation_lock() -> std::sync::MutexGuard<'static, ()> {
    OVERLAY_MUTATION_LANE
        .get_or_init(|| Mutex::new(()))
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

#[cfg(test)]
fn show_overlay_mode(
    mode: String,
    preview_id: Option<String>,
    owner_id: Option<String>,
    error_category: Option<String>,
) -> Result<Value, String> {
    update_state(|state| {
        state.transition(&mode, true);
        state.preview_id = preview_id;
        state.owner_id = owner_id;
        state.error_category = error_category;
    });
    Ok(status_payload())
}

#[cfg(all(not(test), windows))]
fn hide_overlay() -> Result<Value, String> {
    let (visualizer_style, visualizer_bar_count) =
        update_state(|state| (state.visualizer_style.clone(), state.visualizer_bar_count));
    let visible = crate::win32_overlay::sync_visibility(
        crate::win32_overlay_render::OverlayContent::Hidden,
        None,
        crate::UiLocale::En,
        0.0,
        &visualizer_style,
        visualizer_bar_count,
    )?;
    if visible {
        return Err("overlay hide failed: native Win32 window remained visible".to_string());
    }
    update_state(|state| {
        state.transition("hidden", false);
        state.cursor_events_ignored = true;
    });
    Ok(status_payload())
}

#[cfg(all(not(test), not(windows)))]
fn hide_overlay() -> Result<Value, String> {
    let app = overlay_app_handle()?;
    if let Some(window) = overlay_window(&app) {
        let _ = set_overlay_cursor_events_ignored(&window, true);
        hide_overlay_window(&window)?;
    } else {
        mark_overlay_cursor_events_ignored(true);
    }
    let event_payload = update_state(|state| {
        state.transition("hidden", false);
        OverlayEventPayload {
            api_version: "1",
            renderer: "tauri-webview",
            revision: state.revision,
            mode: state.mode.clone(),
            owner_id: None,
            error_category: None,
            visible: state.visible,
            rms: None,
        }
    });
    let _ = app.emit_to(OVERLAY_WINDOW_LABEL, OVERLAY_EVENT, event_payload);
    Ok(status_payload())
}

#[cfg(test)]
fn hide_overlay() -> Result<Value, String> {
    update_state(|state| {
        state.transition("hidden", false);
    });
    Ok(status_payload())
}

#[cfg(all(not(test), windows))]
fn record_audio_level(payload: &Value) -> Result<Value, String> {
    let rms = payload
        .get("rms")
        .and_then(Value::as_f64)
        .unwrap_or(0.0)
        .clamp(0.0, 1.0);
    update_state(|state| {
        state.last_rms = rms;
    });
    crate::win32_overlay::update_rms(rms);
    Ok(status_payload())
}

#[cfg(all(not(test), not(windows)))]
fn record_audio_level(payload: &Value) -> Result<Value, String> {
    let rms = payload
        .get("rms")
        .and_then(Value::as_f64)
        .unwrap_or(0.0)
        .clamp(0.0, 1.0);
    let event_payload = update_state(|state| {
        state.last_rms = rms;
        OverlayEventPayload {
            api_version: "1",
            renderer: "tauri-webview",
            revision: state.revision,
            mode: state.mode.clone(),
            owner_id: state.owner_id.clone(),
            error_category: state.error_category.clone(),
            visible: state.visible,
            rms: Some(rms),
        }
    });
    if let Ok(app) = overlay_app_handle() {
        let _ = app.emit_to(OVERLAY_WINDOW_LABEL, OVERLAY_EVENT, event_payload);
    }
    Ok(status_payload())
}

#[cfg(test)]
fn record_audio_level(payload: &Value) -> Result<Value, String> {
    let rms = payload
        .get("rms")
        .and_then(Value::as_f64)
        .unwrap_or(0.0)
        .clamp(0.0, 1.0);
    update_state(|state| {
        state.last_rms = rms;
    });
    Ok(status_payload())
}

#[cfg(not(test))]
fn overlay_app_handle() -> Result<tauri::AppHandle, String> {
    OVERLAY_APP_HANDLE
        .get()
        .cloned()
        .ok_or_else(|| "Tauri overlay app handle is not available".to_string())
}

#[cfg(all(not(test), not(windows)))]
fn overlay_window(app: &tauri::AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window(OVERLAY_WINDOW_LABEL)
}

#[cfg(all(not(test), not(windows)))]
fn ensure_overlay_window(
    app: &tauri::AppHandle,
    initial_mode: &str,
) -> Result<WebviewWindow, String> {
    if let Some(window) = overlay_window(app) {
        mark_overlay_window_created();
        return Ok(window);
    }

    let safe_mode =
        normalize_overlay_mode(initial_mode).unwrap_or_else(|_| "recording".to_string());
    let window = WebviewWindowBuilder::new(
        app,
        OVERLAY_WINDOW_LABEL,
        WebviewUrl::App(format!("index.html?overlay=1&overlayMode={safe_mode}").into()),
    )
    .title("Scriber Recording Overlay")
    .inner_size(OVERLAY_WIDTH, OVERLAY_HEIGHT)
    .resizable(false)
    .decorations(false)
    .transparent(true)
    .shadow(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .focusable(false)
    .visible(false)
    .build()
    .map_err(|err| format!("overlay window create failed: {err}"))?;
    set_overlay_cursor_events_ignored(&window, true)?;
    mark_overlay_window_created();
    mark_overlay_renderer_unready();
    position_overlay_window(&window).map_err(|err| format!("overlay position failed: {err}"))?;
    mark_overlay_position_initialized();
    Ok(window)
}

#[cfg(all(not(test), not(windows)))]
fn show_overlay_window(window: &WebviewWindow) -> Result<(), String> {
    window
        .show()
        .map_err(|err| format!("overlay show failed: {err}"))?;
    if !overlay_window_is_visible(window)? {
        return Err("overlay show failed: native window remained hidden".to_string());
    }
    Ok(())
}

#[cfg(all(not(test), not(windows)))]
fn hide_overlay_window(window: &WebviewWindow) -> Result<(), String> {
    window
        .hide()
        .map_err(|err| format!("overlay hide failed: {err}"))?;
    if overlay_window_is_visible(window)? {
        return Err("overlay hide failed: native window remained visible".to_string());
    }
    Ok(())
}

#[cfg(all(not(test), not(windows)))]
fn overlay_window_is_visible(window: &WebviewWindow) -> Result<bool, String> {
    window
        .is_visible()
        .map_err(|err| format!("overlay visibility lookup failed: {err}"))
}

#[cfg(all(not(test), not(windows)))]
fn set_overlay_cursor_events_ignored(window: &WebviewWindow, ignored: bool) -> Result<(), String> {
    window
        .set_ignore_cursor_events(ignored)
        .map_err(|err| format!("overlay cursor-event update failed: {err}"))?;
    mark_overlay_cursor_events_ignored(ignored);
    Ok(())
}

#[cfg(all(not(test), windows))]
fn native_overlay_visibility() -> Option<bool> {
    crate::win32_overlay::is_visible().or(Some(false))
}

#[cfg(all(not(test), not(windows)))]
fn native_overlay_visibility() -> Option<bool> {
    let Some(app) = OVERLAY_APP_HANDLE.get() else {
        return Some(false);
    };
    let Some(window) = overlay_window(app) else {
        return Some(false);
    };
    overlay_window_is_visible(&window).ok()
}

#[cfg(test)]
fn native_overlay_visibility() -> Option<bool> {
    Some(false)
}

#[cfg(all(not(test), not(windows)))]
fn mark_overlay_cursor_events_ignored(ignored: bool) {
    update_state(|state| {
        state.cursor_events_ignored = ignored;
    });
}

#[cfg(all(not(test), not(windows)))]
fn position_overlay_window(window: &WebviewWindow) -> tauri::Result<()> {
    let monitor = window
        .current_monitor()?
        .or(window.primary_monitor()?)
        .or_else(|| {
            window
                .available_monitors()
                .ok()
                .and_then(|monitors| monitors.into_iter().next())
        });
    if let Some(monitor) = monitor {
        let work_area = monitor.work_area();
        let scale = monitor.scale_factor().max(0.25);
        let (x, y) = overlay_position_for_work_area(
            f64::from(work_area.position.x) / scale,
            f64::from(work_area.position.y) / scale,
            f64::from(work_area.size.width) / scale,
            f64::from(work_area.size.height) / scale,
            OVERLAY_WIDTH,
            OVERLAY_HEIGHT,
            OVERLAY_BOTTOM_MARGIN,
        );
        window.set_position(LogicalPosition::new(x, y))?;
    }
    Ok(())
}

#[cfg(all(not(test), not(windows)))]
fn ensure_overlay_positioned(window: &WebviewWindow) -> tauri::Result<()> {
    let already_positioned = update_state(|state| state.position_initialized);
    if already_positioned {
        return Ok(());
    }
    position_overlay_window(window)?;
    mark_overlay_position_initialized();
    Ok(())
}

#[cfg(all(not(test), not(windows)))]
fn mark_overlay_position_initialized() {
    update_state(|state| {
        state.position_initialized = true;
    });
}

#[cfg(all(not(test), not(windows)))]
fn mark_overlay_window_created() {
    update_state(|state| {
        state.window_created = true;
    });
}

#[cfg(all(not(test), not(windows)))]
fn mark_overlay_renderer_unready() {
    update_state(|state| {
        state.renderer_ready = false;
    });
}

#[cfg_attr(all(not(test), windows), allow(dead_code))]
fn overlay_position_for_work_area(
    work_x: f64,
    work_y: f64,
    work_width: f64,
    work_height: f64,
    overlay_width: f64,
    overlay_height: f64,
    bottom_margin: f64,
) -> (f64, f64) {
    let x = work_x + ((work_width - overlay_width) / 2.0).max(0.0);
    let y = work_y + (work_height - overlay_height - bottom_margin).max(0.0);
    (x.round(), y.round())
}

fn normalize_visualizer_style(raw: &str) -> Result<String, String> {
    crate::win32_overlay_render::VisualizerStyle::try_parse(raw)
        .map(|style| style.as_str().to_owned())
        .ok_or_else(|| "unsupported overlay visualizer style".to_owned())
}

fn apply_visualizer_settings_from_payload(payload: &Value) -> Result<(), String> {
    let parsed_style = payload
        .get("visualizerStyle")
        .and_then(Value::as_str)
        .map(normalize_visualizer_style)
        .transpose()?;
    let parsed_bar_count = payload
        .get("visualizerBarCount")
        .and_then(Value::as_u64)
        .map(|value| value.clamp(16, 128) as u32);
    if parsed_style.is_some() || parsed_bar_count.is_some() {
        update_state(|state| {
            if let Some(style) = parsed_style {
                state.visualizer_style = style;
            }
            if let Some(count) = parsed_bar_count {
                state.visualizer_bar_count = count;
            }
        });
    }
    Ok(())
}

fn normalize_overlay_mode(raw: &str) -> Result<String, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "initializing" | "recording" | "transcribing" | "error" => {
            Ok(raw.trim().to_ascii_lowercase())
        }
        other => Err(format!("unsupported overlay mode: {other}")),
    }
}

fn normalize_error_category(raw: &str) -> Option<String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "transient_network" | "transient_provider" | "auth_invalid" | "auth_expired"
        | "device_unavailable" | "device_permission" | "config_invalid" | "audio_invalid"
        | "provider_limit" | "internal_bug" => Some(raw.trim().to_ascii_lowercase()),
        _ => None,
    }
}

fn state_lock() -> &'static Mutex<OverlayState> {
    OVERLAY_STATE.get_or_init(|| Mutex::new(OverlayState::default()))
}

fn update_state<T>(update: impl FnOnce(&mut OverlayState) -> T) -> T {
    let mut state = state_lock()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    update(&mut state)
}

fn status_payload() -> Value {
    let state = state_lock()
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
        .clone();
    json!({
        "renderer": if cfg!(windows) { "win32-layered" } else { "tauri-webview" },
        "windowLabel": OVERLAY_WINDOW_LABEL,
        "revision": state.revision,
        "ownerId": state.owner_id,
        "available": overlay_runtime_available(),
        "mode": state.mode,
        "errorCategory": state.error_category,
        "requestedVisible": state.visible,
        "visible": state.visible,
        "nativeVisible": native_overlay_visibility(),
        "cursorEventsIgnored": state.cursor_events_ignored,
        "lastRms": state.last_rms,
        "visualizerStyle": state.visualizer_style,
        "visualizerBarCount": state.visualizer_bar_count,
        "windowCreated": state.window_created,
        "rendererReady": state.renderer_ready,
        "positionInitialized": state.position_initialized,
    })
}

#[cfg(not(test))]
fn overlay_runtime_available() -> bool {
    OVERLAY_APP_HANDLE.get().is_some()
}

#[cfg(test)]
fn overlay_runtime_available() -> bool {
    false
}

#[cfg(test)]
mod tests {
    include!("tests/native_overlay_test.rs");
}
