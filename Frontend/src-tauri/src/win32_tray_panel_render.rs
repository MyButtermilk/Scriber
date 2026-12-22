//! Pure-Rust layout, icon metadata, and DIB surface renderer for the native Win32 Tray Panel.
//!
//! Keeps all geometry, theme palettes, rounded-card rasterization, app-logo
//! supersampling, and shortcut badge layout platform-independent and unit-testable.

#![cfg_attr(any(test, not(windows)), allow(dead_code))]

use crate::desktop_update::{idle_for_update, Feedback, Problem};
use crate::TrayMeetingState;

pub const LOGICAL_WIDTH: f32 = 344.0;
pub const SHADOW_PAD: f32 = 12.0;
pub const CARD_INSET: f32 = 11.0;
const ROW_RADIUS: f32 = 9.0;
const CARD_RADIUS: f32 = ROW_RADIUS + CARD_INSET;
pub const HEADER_H: f32 = 48.0;
pub const CHEVRON_RIGHT_GLYPH: &str = "\u{E76C}";

#[derive(Debug, Clone)]
pub struct TrayPanelRecentItem {
    pub id: String,
    pub label: String,
    pub detail: String,
    pub available: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum RecentState {
    #[default]
    Ready,
    Loading,
    Failed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CopyState {
    Pending,
    Copied,
    Failed,
}

#[derive(Default, Debug, Clone)]
pub struct TrayPanelModel {
    pub is_german: bool,
    pub app_version: String,
    pub recording_active: bool,
    pub recording_mode: String,
    pub(crate) meeting_state: Option<TrayMeetingState>,
    pub update_available: bool,
    pub update_installing: bool,
    pub update_version: Option<String>,
    pub(crate) update_feedback: Feedback,
    pub recording_shortcut: String,
    pub meeting_shortcut: String,
    pub recent: Vec<TrayPanelRecentItem>,
    pub recent_state: RecentState,
    pub recent_revision: u64,
    pub copy: Option<(String, CopyState)>,
}

impl TrayPanelModel {
    /// A tray status event carries no clipboard, request or local UI state.
    pub fn replace_status(&mut self, next: Self) {
        if self.update_available != next.update_available
            && matches!(
                self.update_feedback,
                Feedback::Available | Feedback::Current
            )
        {
            self.update_feedback = Feedback::None;
        }
        self.app_version = next.app_version;
        self.is_german = next.is_german;
        self.recording_active = next.recording_active;
        self.recording_mode = next.recording_mode;
        self.meeting_state = next.meeting_state;
        self.update_available = next.update_available;
        self.update_installing = next.update_installing;
        self.update_version = next.update_version;
        self.recording_shortcut = next.recording_shortcut;
        self.meeting_shortcut = next.meeting_shortcut;
    }

    pub fn status_label(&self) -> &'static str {
        let de = self.is_german;
        if self.recording_mode == "cleanup" {
            return if de { "Wird beendet" } else { "Stopping" };
        }
        if self.recording_mode == "initializing" {
            return if de { "Wird gestartet" } else { "Starting" };
        }
        if self.recording_active {
            return if de { "Aufnahme" } else { "Recording" };
        }
        match (self.meeting_state, de) {
            (Some(TrayMeetingState::Starting), true) => "Startet",
            (Some(TrayMeetingState::Starting), false) => "Starting",
            (Some(TrayMeetingState::Recording), _) => "Meeting",
            (Some(TrayMeetingState::Paused), true) => "Pausiert",
            (Some(TrayMeetingState::Paused), false) => "Paused",
            (Some(TrayMeetingState::Processing), true) => "Verarbeitung",
            (Some(TrayMeetingState::Processing), false) => "Processing",
            (None, _) if self.recording_mode == "transcribing" => {
                if de {
                    "Transkription"
                } else {
                    "Transcribing"
                }
            }
            (None, true) => "Bereit",
            (None, false) => "Ready",
        }
    }

    pub fn status_color(&self, pal: Palette) -> Rgb {
        if self.recording_mode == "initializing" {
            return pal.info;
        }
        if self.recording_active || self.recording_mode == "cleanup" {
            return pal.danger;
        }
        match self.meeting_state {
            Some(TrayMeetingState::Recording) => pal.danger,
            Some(TrayMeetingState::Starting | TrayMeetingState::Processing) => pal.info,
            None if self.recording_mode == "transcribing" => pal.info,
            _ => pal.accent,
        }
    }

    pub fn begin_recent_refresh(&mut self) -> u64 {
        self.recent_revision = self.recent_revision.wrapping_add(1);
        self.recent_state = RecentState::Loading;
        self.recent.clear();
        self.recent_revision
    }

    pub fn finish_recent_refresh(
        &mut self,
        request: u64,
        entries: Option<Vec<TrayPanelRecentItem>>,
    ) -> bool {
        if request != self.recent_revision || self.recent_state != RecentState::Loading {
            return false;
        }
        self.recent_state = if entries.is_some() {
            RecentState::Ready
        } else {
            RecentState::Failed
        };
        self.recent = entries.unwrap_or_default();
        true
    }

    fn update_enabled(&self) -> bool {
        self.update_available
            && !self.update_installing
            && self.update_feedback != Feedback::Checking
            && idle_for_update(
                self.recording_active,
                &self.recording_mode,
                self.meeting_state.is_some(),
            )
    }

    // Recheck the latest model, since a click may refer to a previous layout.
    pub fn start_update_action(&mut self, action: &str) -> bool {
        match action {
            "check_updates"
                if self.update_feedback != Feedback::Checking && !self.update_installing =>
            {
                self.update_feedback = Feedback::Checking;
            }
            "install_update" if self.update_enabled() => {
                self.update_feedback = Feedback::Preparing;
                self.update_installing = true;
            }
            _ => return false,
        }
        true
    }

    fn update_feedback_label(&self) -> String {
        let de = self.is_german;
        let label = match (self.update_feedback, de) {
            (Feedback::Available, _) => {
                let version = self.update_version.as_deref().unwrap_or_default();
                return if de {
                    format!("Update {version} verfügbar")
                } else {
                    format!("Update {version} available")
                };
            }
            (Feedback::Current, true) => "Scriber ist aktuell",
            (Feedback::Current, false) => "Scriber is up to date",
            (Feedback::Failed(Problem::Busy), true) => "Aufnahme oder Verarbeitung läuft",
            (Feedback::Failed(Problem::Busy), false) => "Recording or processing in progress",
            (Feedback::Failed(Problem::Changed), true) => "Aktivität erkannt. Erneut versuchen.",
            (Feedback::Failed(Problem::Changed), false) => "Activity changed. Try again.",
            (Feedback::Failed(Problem::Unconfirmed), true) => "Auf lokalen Dienst warten",
            (Feedback::Failed(Problem::Unconfirmed), false) => "Wait for the local service",
            (Feedback::Failed(Problem::Network), true) => "Internetverbindung prüfen",
            (Feedback::Failed(Problem::Network), false) => "Check your internet connection",
            (Feedback::Failed(Problem::Verification), true) => {
                "Update nicht verifiziert. Gestoppt."
            }
            (Feedback::Failed(Problem::Verification), false) => "Stopped. Could not verify update.",
            (Feedback::Failed(Problem::Failed), true) => "Update fehlgeschlagen. Neu versuchen.",
            (Feedback::Failed(Problem::Failed), false) => "Update failed. Try again.",
            _ => "",
        };
        label.into()
    }

    fn install_label(&self) -> String {
        let de = self.is_german;
        if !self.update_installing {
            return if de {
                "Installieren und neu starten"
            } else {
                "Install and restart"
            }
            .into();
        }
        match (self.update_feedback, de) {
            (Feedback::Preparing, true) => "Update wird gesucht …".into(),
            (Feedback::Preparing, false) => "Checking release…".into(),
            (Feedback::Downloading(Some(percent)), _) => format!("Download · {percent} %"),
            (Feedback::Downloading(None), true) => "Update wird geladen …".into(),
            (Feedback::Downloading(None), false) => "Downloading update…".into(),
            (Feedback::Verifying, true) => "Signatur wird geprüft …".into(),
            (Feedback::Verifying, false) => "Verifying signature…".into(),
            (_, true) => "Update wird installiert …".into(),
            (_, false) => "Installing update…".into(),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrayPanelView {
    Main,
    Recent,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HoverTarget {
    None,
    Row(usize),
    Back,
    Refresh,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RowIcon {
    Mic,
    Stop,
    Calendar,
    Video,
    File,
    Podcast,
    Clock,
    Copy,
    Window,
    Settings,
    UpdateCheck,
    Refresh,
    Restart,
    Quit,
    Download,
    Back,
    Check,
}

/// Windows 11 `Segoe Fluent Icons` Unicode codepoint for each row icon.
pub fn icon_glyph(icon: RowIcon) -> &'static str {
    match icon {
        RowIcon::Mic => "\u{E720}",
        RowIcon::Stop => "\u{E71A}",
        RowIcon::Calendar => "\u{E787}",
        RowIcon::Video => "\u{E768}",
        RowIcon::File => "\u{E8A5}",
        RowIcon::Podcast => "", // The radio arcs are drawn in the panel surface.
        RowIcon::Clock => "\u{E81C}",
        RowIcon::Copy => "\u{E8C8}",
        RowIcon::Window => "\u{E8A7}",
        RowIcon::Settings => "\u{E713}",
        RowIcon::UpdateCheck => "\u{E895}",
        RowIcon::Refresh => "\u{E72C}",
        RowIcon::Restart => "\u{E777}",
        RowIcon::Quit => "\u{E7E8}",
        RowIcon::Download => "\u{E896}",
        RowIcon::Back => "\u{E76B}",
        RowIcon::Check => "\u{E73E}",
    }
}

/// Format raw shortcut strings (e.g. `ctrl+shift+d`) into clean display badges (`Ctrl+Shift+D`).
pub fn format_shortcut_label(raw: &str, german: bool) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    trimmed
        .split('+')
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .map(|part| match part.to_ascii_lowercase().as_str() {
            "ctrl" | "control" | "cmdorctrl" => if german { "Strg" } else { "Ctrl" }.to_owned(),
            "shift" => "Shift".to_string(),
            "alt" => "Alt".to_string(),
            "super" | "meta" | "win" | "windows" => "Win".to_string(),
            "space" => if german { "Leertaste" } else { "Space" }.to_owned(),
            "enter" | "return" => "Enter".to_string(),
            "esc" | "escape" => "Esc".to_string(),
            "tab" => "Tab".to_string(),
            other => {
                let mut chars = other.chars();
                match chars.next() {
                    Some(first) => {
                        let mut out = first.to_uppercase().to_string();
                        out.push_str(chars.as_str());
                        out
                    }
                    None => String::new(),
                }
            }
        })
        .collect::<Vec<_>>()
        .join("+")
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RowVariant {
    Normal,
    Primary,
    DangerPrimary,
    Update,
    Destructive,
    Success,
    Muted,
}

#[derive(Debug, Clone)]
pub struct PanelRow {
    pub action: String,
    pub label: String,
    pub detail: String,
    pub shortcut: String,
    pub icon: RowIcon,
    pub variant: RowVariant,
    pub trailing_chevron: bool,
    pub enabled: bool,
    pub x: f32,
    pub y: f32,
    pub w: f32,
    pub h: f32,
}

#[derive(Debug, Clone)]
pub struct PanelLayout {
    pub width: f32,
    pub height: f32,
    pub dividers: Vec<f32>,
    pub rows: Vec<PanelRow>,
    pub back_rect: Option<(f32, f32, f32, f32)>,
    pub refresh_rect: Option<(f32, f32, f32, f32)>,
}

type Rgb = (u8, u8, u8);

const fn rgb(hex: u32) -> Rgb {
    let [_, r, g, b] = hex.to_be_bytes();
    (r, g, b)
}

fn mix(foreground: Rgb, background: Rgb, amount: f32) -> Rgb {
    let channel = |a: u8, b: u8| (a as f32 * amount + b as f32 * (1.0 - amount)).round() as u8;
    (
        channel(foreground.0, background.0),
        channel(foreground.1, background.1),
        channel(foreground.2, background.2),
    )
}

#[derive(Clone, Copy)]
pub struct Palette {
    pub dark: bool,
    pub bg: Rgb,
    pub border_rgb: Rgb,
    pub divider: Rgb,
    pub text_primary: Rgb,
    pub text_secondary: Rgb,
    pub row_hover: Rgb,
    pub badge_bg: Rgb,
    pub badge_fg: Rgb,
    pub accent: Rgb,
    pub accent_bg: Rgb,
    pub danger: Rgb,
    pub danger_bg: Rgb,
    info: Rgb,
    start: Rgb,
    start_ink: Rgb,
    stop_ink: Rgb,
    success: Rgb,
    success_bg: Rgb,
    meetings: Rgb,
    file: Rgb,
    youtube: Rgb,
    podcasts: Rgb,
}

pub fn palette_for_theme(dark: bool) -> Palette {
    if dark {
        Palette {
            dark,
            bg: rgb(0x172635),
            border_rgb: rgb(0x39444d),
            divider: rgb(0x2a3948),
            text_primary: rgb(0xe5e5df),
            text_secondary: rgb(0xadbac6),
            row_hover: rgb(0x1a2937),
            badge_bg: rgb(0x233240),
            badge_fg: rgb(0xe5e5df),
            accent: rgb(0xf5b34f),
            accent_bg: rgb(0x392b1b),
            danger: rgb(0xff8b88),
            danger_bg: rgb(0x432932),
            info: rgb(0x92c6f0),
            start: rgb(0xdb9941),
            start_ink: rgb(0x07111d),
            stop_ink: rgb(0x380c13),
            success: rgb(0x79d6ab),
            success_bg: rgb(0x20383a),
            meetings: rgb(0x8dc8f3),
            file: rgb(0x79d7c6),
            youtube: rgb(0xff8676),
            podcasts: rgb(0xf1ba9f),
        }
    } else {
        Palette {
            dark,
            bg: rgb(0xffffff),
            border_rgb: rgb(0xcbc9c7),
            divider: rgb(0xe1dede),
            text_primary: rgb(0x26303d),
            text_secondary: rgb(0x595f68),
            row_hover: rgb(0xf1f0ee),
            badge_bg: rgb(0xe9e7e4),
            badge_fg: rgb(0x26303d),
            accent: rgb(0x865000),
            accent_bg: rgb(0xffeac5),
            danger: rgb(0xaf253a),
            danger_bg: rgb(0xffe7ea),
            info: rgb(0x235f88),
            start: rgb(0xffa518),
            start_ink: rgb(0x26303d),
            stop_ink: rgb(0xffffff),
            success: rgb(0x186744),
            success_bg: rgb(0xe8f0ec),
            meetings: rgb(0x205c8a),
            file: rgb(0x0e6864),
            youtube: rgb(0xb3271d),
            podcasts: rgb(0x814134),
        }
    }
}

/// Exact physical pixel rectangle `(x, y, w, h)` for a row's shortcut badge
/// in layered-window coordinates (including `SHADOW_PAD` offset).
pub fn shortcut_badge_rect(row: &PanelRow, s: f32) -> Option<(f32, f32, f32, f32)> {
    if row.shortcut.is_empty() {
        return None;
    }
    let ox = SHADOW_PAD * s;
    let oy = SHADOW_PAD * s;
    let rx = ox + row.x * s;
    let ry = oy + row.y * s;
    let rw = row.w * s;
    let rh = row.h * s;
    let badge_w = ((row.shortcut.chars().count() as f32 * 6.8 + 18.0).clamp(44.0, 118.0)) * s;
    let badge_h = 22.0 * s;
    let bx = rx + rw - badge_w - 9.0 * s;
    let by = ry + (rh - badge_h) * 0.5;
    Some((bx, by, badge_w, badge_h))
}

impl PanelRow {
    fn new(action: impl Into<String>, icon: RowIcon, label: impl Into<String>) -> Self {
        Self {
            action: action.into(),
            label: label.into(),
            icon,
            variant: RowVariant::Normal,
            detail: String::new(),
            shortcut: String::new(),
            trailing_chevron: false,
            enabled: true,
            x: CARD_INSET,
            y: 0.0,
            w: LOGICAL_WIDTH - 2.0 * CARD_INSET,
            h: 0.0,
        }
    }

    fn set_rect(&mut self, top: f32, height: f32) {
        self.y = top;
        self.h = height;
        if height < 38.0 {
            self.detail.clear();
        }
    }

    pub fn foreground(&self, hovered: bool, pal: Palette) -> Rgb {
        match self.variant {
            RowVariant::Primary if self.icon == RowIcon::Calendar => rgb(0x0c2439),
            RowVariant::Primary => pal.start_ink,
            RowVariant::DangerPrimary => pal.stop_ink,
            RowVariant::Success => pal.success,
            RowVariant::Update if hovered => pal.start_ink,
            RowVariant::Update => pal.accent,
            RowVariant::Destructive if hovered => pal.danger,
            RowVariant::Muted => pal.text_secondary,
            _ => pal.text_primary,
        }
    }

    pub fn icon_color(&self, hovered: bool, pal: Palette) -> Rgb {
        if self.variant != RowVariant::Normal {
            return self.foreground(hovered, pal);
        }
        match self.icon {
            RowIcon::Calendar => pal.meetings,
            RowIcon::File => pal.file,
            RowIcon::Video => pal.youtube,
            RowIcon::Podcast => pal.podcasts,
            _ => pal.text_secondary,
        }
    }

    fn background(&self, hovered: bool, pal: Palette) -> Option<Rgb> {
        let action = |color| {
            if hovered {
                mix(pal.text_primary, color, 0.08)
            } else {
                color
            }
        };
        match self.variant {
            RowVariant::Primary if self.icon == RowIcon::Calendar => Some(action(rgb(0xacdbff))),
            RowVariant::Primary => Some(action(pal.start)),
            RowVariant::DangerPrimary => Some(action(pal.danger)),
            RowVariant::Update if hovered => Some(pal.start),
            RowVariant::Update => Some(pal.accent_bg),
            RowVariant::Success => Some(pal.success_bg),
            RowVariant::Destructive if hovered => Some(pal.danger_bg),
            _ => hovered.then_some(pal.row_hover),
        }
    }
}

fn main_actions(model: &TrayPanelModel) -> Vec<PanelRow> {
    use RowIcon::*;
    let de = model.is_german;
    let mut live = if model.recording_active {
        PanelRow::new(
            "stop_live",
            Stop,
            match (model.recording_mode.as_str(), de) {
                ("cleanup", true) => "Stopp wiederholen",
                ("cleanup", false) => "Retry stop",
                (_, true) => "Diktat stoppen",
                (_, false) => "Stop dictation",
            },
        )
    } else {
        PanelRow::new(
            "start_live",
            Mic,
            if de {
                "Diktat starten"
            } else {
                "Start dictation"
            },
        )
    };
    live.shortcut = format_shortcut_label(&model.recording_shortcut, de);
    live.variant = if model.recording_active {
        RowVariant::DangerPrimary
    } else {
        RowVariant::Primary
    };
    let meeting_label = match (model.meeting_state, de) {
        (None, _) => "Meetings",
        (Some(_), true) => "Zum Meeting",
        (Some(_), false) => "Open meeting",
    };
    let mut meetings = PanelRow::new("open_meetings", Calendar, meeting_label);
    meetings.shortcut = format_shortcut_label(&model.meeting_shortcut, de);
    if model
        .meeting_state
        .is_some_and(TrayMeetingState::uses_microphone)
        && !model.recording_active
    {
        live.enabled = false;
        live.label = if de {
            "Diktat nach dem Meeting"
        } else {
            "Dictation after meeting"
        }
        .into();
        live.shortcut.clear();
        live.variant = RowVariant::Muted;
        meetings.variant = RowVariant::Primary;
    }
    let mut recent = PanelRow::new(
        "__view_recent",
        Clock,
        if de {
            "Letzte Transkripte"
        } else {
            "Recent transcripts"
        },
    );
    recent.trailing_chevron = true;
    recent.detail = if de {
        "Zum Kopieren auswählen"
    } else {
        "Select one to copy"
    }
    .into();
    let mut check = PanelRow::new(
        "check_updates",
        UpdateCheck,
        match (model.update_feedback == Feedback::Checking, de) {
            (true, true) => "Suche nach Updates …",
            (true, false) => "Checking for updates…",
            (false, true) => "Nach Updates suchen",
            _ => "Check for updates",
        },
    );
    check.enabled = model.update_feedback != Feedback::Checking && !model.update_installing;
    if !check.enabled {
        check.variant = RowVariant::Muted;
    }
    check.detail = model.update_feedback_label();
    let mut worker = PanelRow::new(
        "restart_backend",
        Refresh,
        if de {
            "Lokalen Dienst neu starten"
        } else {
            "Restart local service"
        },
    );
    worker.detail = if de {
        "Scriber bleibt geöffnet"
    } else {
        "Keep Scriber open"
    }
    .into();

    let mut rows = vec![
        live,
        meetings,
        PanelRow::new(
            "open_file",
            File,
            if de {
                "Datei transkribieren"
            } else {
                "Transcribe file"
            },
        ),
        PanelRow::new(
            "open_youtube",
            Video,
            if de {
                "YouTube-Transkription"
            } else {
                "YouTube transcription"
            },
        ),
        PanelRow::new("open_podcasts", Podcast, "Podcasts"),
        recent,
        PanelRow::new(
            "show_window",
            Window,
            if de {
                "Hauptfenster öffnen"
            } else {
                "Open main window"
            },
        ),
        PanelRow::new(
            "open_settings",
            Settings,
            if de { "Einstellungen" } else { "Settings" },
        ),
        check,
        worker,
    ];
    if model.update_available || model.update_installing {
        let version = model
            .update_version
            .as_deref()
            .unwrap_or("")
            .trim()
            .trim_start_matches(['v', 'V']);
        let mut update = PanelRow::new("install_update", Download, model.install_label());
        update.enabled = model.update_enabled();
        update.variant = if update.enabled {
            RowVariant::Update
        } else {
            RowVariant::Muted
        };
        if update.enabled && !version.is_empty() {
            update.detail = format!("Scriber {version}");
        } else if !update.enabled
            && !model.update_installing
            && model.update_feedback != Feedback::Checking
        {
            update.detail = match (model.meeting_state, de) {
                (Some(_), true) => "Nach dem Meeting",
                (Some(_), false) => "Available after the meeting",
                (None, true) => "Nach Abschluss des Diktats",
                (None, false) => "Available after dictation",
            }
            .into();
        }
        rows.push(update);
    }
    rows.push(PanelRow::new(
        "restart_app",
        Restart,
        if de { "Neu starten" } else { "Restart app" },
    ));
    let mut quit = PanelRow::new("quit", Quit, if de { "Beenden" } else { "Quit" });
    quit.variant = RowVariant::Destructive;
    rows.push(quit);
    rows
}

fn recent_actions(model: &TrayPanelModel) -> Vec<PanelRow> {
    let de = model.is_german;
    if model.recent.is_empty() {
        let label = match (model.recent_state, de) {
            (RecentState::Loading, true) => "Transkripte werden geladen …",
            (RecentState::Loading, false) => "Loading transcripts…",
            (RecentState::Failed, true) => "Verlauf erneut laden",
            (RecentState::Failed, false) => "Retry loading history",
            (_, true) => "Keine abgeschlossenen Transkripte",
            _ => "No completed transcripts",
        };
        let mut row = PanelRow::new("", RowIcon::Clock, label);
        if model.recent_state == RecentState::Failed {
            row.icon = RowIcon::Refresh;
            row.action = "__refresh_recent".into();
        } else {
            row.enabled = false;
            row.variant = RowVariant::Muted;
        }
        return vec![row];
    }
    let pending = matches!(model.copy, Some((_, CopyState::Pending)));
    model
        .recent
        .iter()
        .take(8)
        .map(|item| {
            let mut row = PanelRow::new(
                format!("copy_transcript:{}", item.id),
                RowIcon::Copy,
                &item.label,
            );
            row.enabled = item.available && !pending;
            row.detail.clone_from(&item.detail);
            if !item.available {
                row.variant = RowVariant::Muted;
            } else if let Some((id, status)) = &model.copy {
                if item.id == *id {
                    row.detail = match (status, de) {
                        (CopyState::Pending, true) => "Wird kopiert …",
                        (CopyState::Pending, false) => "Copying…",
                        (CopyState::Copied, true) => "In die Zwischenablage kopiert",
                        (CopyState::Copied, false) => "Copied to clipboard",
                        (CopyState::Failed, true) => "Kopieren fehlgeschlagen · Erneut versuchen",
                        (CopyState::Failed, false) => "Copy failed · Try again",
                    }
                    .into();
                    if *status == CopyState::Copied {
                        row.variant = RowVariant::Success;
                        row.icon = RowIcon::Check;
                    } else if *status == CopyState::Failed {
                        row.icon = RowIcon::Refresh;
                    }
                }
            }
            row
        })
        .collect()
}

// The card fits between the tray and the top of the selected monitor, even
// at high display scaling. Keep the primary action and footer fixed when
// update availability changes. Only the middle rows share the remaining space.
const MAIN_HEIGHT: f32 = 600.0;
const MIN_CARD_HEIGHT: f32 = 422.0;
const ROW_GAP: f32 = 2.0;
const GROUP_GAP: f32 = 10.0;

pub fn panel_scale(dpi_scale: f32, width: i32, height: i32) -> f32 {
    dpi_scale
        .min(width.max(1) as f32 / (LOGICAL_WIDTH + 2.0 * SHADOW_PAD))
        .min(height.max(1) as f32 / (MIN_CARD_HEIGHT + 2.0 * SHADOW_PAD))
}

pub fn build_layout(model: &TrayPanelModel, view: TrayPanelView, max_height: f32) -> PanelLayout {
    let top = CARD_INSET + HEADER_H;
    let available = max_height.max(MIN_CARD_HEIGHT);
    let mut layout = PanelLayout {
        width: LOGICAL_WIDTH,
        height: available.min(MAIN_HEIGHT),
        dividers: Vec::new(),
        rows: Vec::new(),
        back_rect: None,
        refresh_rect: None,
    };
    match view {
        TrayPanelView::Main => {
            layout.rows = main_actions(model);
            let footer_y = layout.height - CARD_INSET - 36.0;
            let footer_idx = layout.rows.len() - 2;
            let footer_w = (LOGICAL_WIDTH - CARD_INSET * 2.0 - 4.0) / 2.0;
            for (i, row) in layout.rows[footer_idx..].iter_mut().enumerate() {
                row.x += i as f32 * (footer_w + 4.0);
                row.w = footer_w;
                row.set_rect(footer_y, 36.0);
            }
            layout.rows[0].set_rect(top, 46.0);
            let mut y = top + 46.0 + ROW_GAP;
            let middle = &mut layout.rows[1..footer_idx];
            // Tight work areas still need ten middle rows when an update is
            // offered. Take the space from dividers, not the click targets.
            let count = middle.len() as f32;
            let group_gap = ((footer_y - y - count * (24.0 + ROW_GAP)) / 3.0).clamp(2.0, GROUP_GAP);
            let step = (footer_y - y - 3.0 * group_gap) / count;
            for row in middle {
                if matches!(row.action.as_str(), "__view_recent" | "open_settings") {
                    layout.dividers.push(y + group_gap * 0.5);
                    y += group_gap;
                }
                if step - ROW_GAP < 38.0 && row.action == "check_updates" && !row.detail.is_empty()
                {
                    row.label = std::mem::take(&mut row.detail);
                }
                row.set_rect(y, step - ROW_GAP);
                y += step;
            }
            layout.dividers.push(footer_y - group_gap * 0.5);
        }
        TrayPanelView::Recent => {
            layout.back_rect = Some((CARD_INSET, top, 32.0, 32.0));
            layout.refresh_rect = Some((LOGICAL_WIDTH - CARD_INSET - 32.0, top, 32.0, 32.0));
            layout.dividers.push(top + 39.0);
            let start = top + 46.0;
            layout.rows = recent_actions(model);
            let count = layout.rows.len() as f32;
            layout.height = (start + count * 51.0 + CARD_INSET).clamp(195.0, available);
            // Row gaps separate neighbours. Leave only the card inset below the last row.
            let step = ((layout.height - CARD_INSET - start + ROW_GAP) / count).min(60.0);
            for (idx, row) in layout.rows.iter_mut().enumerate() {
                row.set_rect(start + idx as f32 * step, step - ROW_GAP);
            }
        }
    }
    layout
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Navigation {
    First,
    Last,
    Previous,
    Next,
}

impl PanelLayout {
    fn targets(&self) -> impl DoubleEndedIterator<Item = HoverTarget> + '_ {
        self.back_rect
            .map(|_| HoverTarget::Back)
            .into_iter()
            .chain(self.refresh_rect.map(|_| HoverTarget::Refresh))
            .chain(
                self.rows
                    .iter()
                    .enumerate()
                    .filter(|(_, r)| r.enabled)
                    .map(|(i, _)| HoverTarget::Row(i)),
            )
    }

    pub fn navigate(&self, current: HoverTarget, direction: Navigation) -> HoverTarget {
        let next = match direction {
            Navigation::First => self.targets().next(),
            Navigation::Last => self.targets().next_back(),
            Navigation::Next => self
                .targets()
                .skip_while(|t| *t != current)
                .nth(1)
                .or_else(|| self.targets().next()),
            Navigation::Previous => self
                .targets()
                .rev()
                .skip_while(|t| *t != current)
                .nth(1)
                .or_else(|| self.targets().next_back()),
        };
        next.unwrap_or(HoverTarget::None)
    }

    pub fn target_for(&self, action: &str) -> HoverTarget {
        self.rows
            .iter()
            .position(|row| row.enabled && row.action == action)
            .map(HoverTarget::Row)
            .unwrap_or(HoverTarget::None)
    }

    /// Keep a keyboard selection tied to its action, never an old row index.
    pub fn restored_target(&self, previous: &Self, target: HoverTarget) -> HoverTarget {
        match target {
            HoverTarget::Back if self.back_rect.is_some() => HoverTarget::Back,
            HoverTarget::Refresh if self.refresh_rect.is_some() => HoverTarget::Refresh,
            HoverTarget::Row(idx) if idx < previous.rows.len() => {
                self.target_for(&previous.rows[idx].action)
            }
            _ => HoverTarget::None,
        }
    }

    pub fn action(&self, target: HoverTarget) -> Option<&str> {
        match target {
            HoverTarget::Row(idx) => self
                .rows
                .get(idx)
                .filter(|row| row.enabled)
                .map(|row| row.action.as_str()),
            HoverTarget::Back if self.back_rect.is_some() => Some("__back"),
            HoverTarget::Refresh if self.refresh_rect.is_some() => Some("__refresh_recent"),
            _ => None,
        }
    }
}

pub fn hit_test_layout(layout: &PanelLayout, scale: f32, px: i32, py: i32) -> HoverTarget {
    let lx = px as f32 / scale - SHADOW_PAD;
    let ly = py as f32 / scale - SHADOW_PAD;
    if let Some((bx, by, bw, bh)) = layout.back_rect {
        if lx >= bx && lx <= bx + bw && ly >= by && ly <= by + bh {
            return HoverTarget::Back;
        }
    }
    if let Some((rx, ry, rw, rh)) = layout.refresh_rect {
        if lx >= rx && lx <= rx + rw && ly >= ry && ly <= ry + rh {
            return HoverTarget::Refresh;
        }
    }
    for (idx, row) in layout.rows.iter().enumerate() {
        if row.enabled && lx >= row.x && lx <= row.x + row.w && ly >= row.y && ly <= row.y + row.h {
            return HoverTarget::Row(idx);
        }
    }
    HoverTarget::None
}

#[inline]
fn sdf_rounded_box(px: f32, py: f32, cx: f32, cy: f32, hw: f32, hh: f32, r: f32) -> f32 {
    let dx = (px - cx).abs() - (hw - r);
    let dy = (py - cy).abs() - (hh - r);
    let ox = dx.max(0.0);
    let oy = dy.max(0.0);
    (ox * ox + oy * oy).sqrt() + dx.max(dy).min(0.0) - r
}

struct DibCanvas<'a> {
    buf: &'a mut [u8],
    w: i32,
    h: i32,
}

impl<'a> DibCanvas<'a> {
    #[inline]
    fn blend_px(&mut self, x: i32, y: i32, rgb: (u8, u8, u8), a: f32) {
        if x < 0 || y < 0 || x >= self.w || y >= self.h || a <= 0.002 {
            return;
        }
        let a = a.clamp(0.0, 1.0);
        let inv = 1.0 - a;
        let idx = ((y as usize) * (self.w as usize) + (x as usize)) * 4;
        self.buf[idx] = (rgb.2 as f32 * a + self.buf[idx] as f32 * inv).clamp(0.0, 255.0) as u8;
        self.buf[idx + 1] =
            (rgb.1 as f32 * a + self.buf[idx + 1] as f32 * inv).clamp(0.0, 255.0) as u8;
        self.buf[idx + 2] =
            (rgb.0 as f32 * a + self.buf[idx + 2] as f32 * inv).clamp(0.0, 255.0) as u8;
        self.buf[idx + 3] = 255;
    }

    fn fill_rounded_rect(
        &mut self,
        rect: (f32, f32, f32, f32),
        radius: f32,
        rgb: (u8, u8, u8),
        alpha: f32,
    ) {
        let (rx, ry, rw, rh) = rect;
        let cx = rx + rw * 0.5;
        let cy = ry + rh * 0.5;
        let hw = rw * 0.5;
        let hh = rh * 0.5;
        let r = radius.min(hw).min(hh);
        let x0 = ((rx - 1.5).floor() as i32).max(0);
        let x1 = ((rx + rw + 1.5).ceil() as i32).min(self.w - 1);
        let y0 = ((ry - 1.5).floor() as i32).max(0);
        let y1 = ((ry + rh + 1.5).ceil() as i32).min(self.h - 1);
        for y in y0..=y1 {
            let py = y as f32 + 0.5;
            for x in x0..=x1 {
                let px = x as f32 + 0.5;
                let cov = (0.5 - sdf_rounded_box(px, py, cx, cy, hw, hh, r)).clamp(0.0, 1.0);
                if cov > 0.002 {
                    self.blend_px(x, y, rgb, cov * alpha);
                }
            }
        }
    }

    fn draw_circle(&mut self, center: (f32, f32), radius: f32, rgb: (u8, u8, u8), alpha: f32) {
        let (cx, cy) = center;
        let x0 = ((cx - radius - 1.5).floor() as i32).max(0);
        let x1 = ((cx + radius + 1.5).ceil() as i32).min(self.w - 1);
        let y0 = ((cy - radius - 1.5).floor() as i32).max(0);
        let y1 = ((cy + radius + 1.5).ceil() as i32).min(self.h - 1);
        for y in y0..=y1 {
            let dy = y as f32 + 0.5 - cy;
            for x in x0..=x1 {
                let dx = x as f32 + 0.5 - cx;
                let cov = (radius + 0.5 - (dx * dx + dy * dy).sqrt()).clamp(0.0, 1.0);
                if cov > 0.002 {
                    self.blend_px(x, y, rgb, cov * alpha);
                }
            }
        }
    }

    /// The podcast shortcut uses the same dot and two pairs of arcs as
    /// the sidebar, including on machines without a broadcast font glyph.
    fn draw_radio(&mut self, (cx, cy): (f32, f32), scale: f32, ink: Rgb) {
        let span = 9.0 * scale + 1.0;
        for y in (cy - span).floor() as i32..(cy + span).ceil() as i32 {
            let dy = (y as f32 + 0.5 - cy).abs();
            for x in (cx - span).floor() as i32..(cx + span).ceil() as i32 {
                let dx = (x as f32 + 0.5 - cx).abs();
                let radius = (dx * dx + dy * dy).sqrt();
                let band = (radius - 4.5 * scale)
                    .abs()
                    .min((radius - 7.7 * scale).abs());
                let arcs = (0.72 * scale - band).min((dx - dy) * std::f32::consts::FRAC_1_SQRT_2);
                let dot = 1.55 * scale - radius;
                self.blend_px(x, y, ink, 0.5 + arcs.max(dot));
            }
        }
    }

    fn blit_app_logo(&mut self, center: (f32, f32), icon_size: f32) {
        let (cx, cy) = center;
        let icon_rgba = include_bytes!("../icons/window-icon.rgba");
        const SRC_W: usize = 256;
        const SRC_H: usize = 256;
        let x0 = ((cx - icon_size * 0.5).floor() as i32).max(0);
        let y0 = ((cy - icon_size * 0.5).floor() as i32).max(0);
        let x1 = ((cx + icon_size * 0.5).ceil() as i32).min(self.w - 1);
        let y1 = ((cy + icon_size * 0.5).ceil() as i32).min(self.h - 1);
        for y in y0..=y1 {
            let v = ((y as f32 + 0.5) - (cy - icon_size * 0.5)) / icon_size;
            if !(0.0..1.0).contains(&v) {
                continue;
            }
            for x in x0..=x1 {
                let u = ((x as f32 + 0.5) - (cx - icon_size * 0.5)) / icon_size;
                if !(0.0..1.0).contains(&u) {
                    continue;
                }
                let (mut r, mut g, mut b, mut a) = (0.0_f32, 0.0_f32, 0.0_f32, 0.0_f32);
                for sy in 0..2 {
                    for sx in 0..2 {
                        let su = ((u + (sx as f32 - 0.5) / icon_size * 0.5) * SRC_W as f32)
                            .clamp(0.0, (SRC_W - 1) as f32)
                            as usize;
                        let sv = ((v + (sy as f32 - 0.5) / icon_size * 0.5) * SRC_H as f32)
                            .clamp(0.0, (SRC_H - 1) as f32)
                            as usize;
                        let si = (sv * SRC_W + su) * 4;
                        let sa = icon_rgba[si + 3] as f32 / 255.0;
                        r += icon_rgba[si] as f32 * sa;
                        g += icon_rgba[si + 1] as f32 * sa;
                        b += icon_rgba[si + 2] as f32 * sa;
                        a += sa;
                    }
                }
                a *= 0.25;
                if a > 0.01 {
                    let inv = 0.25 / a;
                    self.blend_px(
                        x,
                        y,
                        (
                            (r * inv).clamp(0.0, 255.0) as u8,
                            (g * inv).clamp(0.0, 255.0) as u8,
                            (b * inv).clamp(0.0, 255.0) as u8,
                        ),
                        a,
                    );
                }
            }
        }
    }
}

/// ClearType clears the alpha byte of touched pixels. All text rectangles
/// lie fully inside the opaque card, so no full-surface alpha copy is needed.
pub fn restore_text_alpha(buf: &mut [u8], width: usize, height: usize, scale: f32) {
    let inset = ((SHADOW_PAD + CARD_INSET - 1.0) * scale).floor() as usize;
    if width <= 2 * inset || height <= 2 * inset {
        return;
    }
    for row in buf
        .chunks_exact_mut(width * 4)
        .take(height - inset)
        .skip(inset)
    {
        for alpha in row[inset * 4 + 3..(width - inset) * 4]
            .iter_mut()
            .step_by(4)
        {
            *alpha = 255;
        }
    }
}

pub struct PanelDrawContext<'a> {
    pub model: &'a TrayPanelModel,
    pub layout: &'a PanelLayout,
    pub pal: Palette,
    pub hover: HoverTarget,
    pub scale: f32,
}

/// Rasterize all non-text visual chrome in premultiplied BGRA (transparent outer
/// corners, soft elevation shadow, anti-aliased rounded card + 1px border,
/// single-circle app logo, status dot, dividers, row cards, and shortcut pills).
pub fn render_panel_chrome(buf: &mut [u8], w: i32, h: i32, ctx: &PanelDrawContext<'_>) {
    let pal = ctx.pal;
    let s = ctx.scale;

    let ox = SHADOW_PAD * s;
    let oy = SHADOW_PAD * s;
    let card_w = ctx.layout.width * s;
    let card_h = ctx.layout.height * s;
    let cx = ox + card_w * 0.5;
    let cy = oy + card_h * 0.5;
    let hw = card_w * 0.5;
    let hh = card_h * 0.5;
    let rad = CARD_RADIUS * s;
    let shadow_blur = (SHADOW_PAD - 1.0) * s;
    let shadow_offset_y = 3.0 * s;
    let border_w = (1.0 * s).max(1.0);
    let shadow_strength = if pal.dark { 0.42_f32 } else { 0.22_f32 };

    for y in 0..h {
        let py = y as f32 + 0.5;
        let row_off = (y as usize) * (w as usize);
        for x in 0..w {
            let px = x as f32 + 0.5;
            let idx = (row_off + x as usize) * 4;
            if (px - cx).abs() <= hw - rad && (py - cy).abs() <= hh - rad {
                buf[idx..idx + 4].copy_from_slice(&[pal.bg.2, pal.bg.1, pal.bg.0, 255]);
                continue;
            }
            let sdf = sdf_rounded_box(px, py, cx, cy, hw, hh, rad);

            let mut out_r = 0.0_f32;
            let mut out_g = 0.0_f32;
            let mut out_b = 0.0_f32;
            let mut out_a = 0.0_f32;

            if sdf > -s {
                let s_sdf = sdf_rounded_box(
                    px,
                    py,
                    cx,
                    cy + shadow_offset_y,
                    hw - 0.5 * s,
                    hh - 0.5 * s,
                    (rad - 0.5 * s).max(1.0),
                );
                if s_sdf < shadow_blur {
                    let t = (1.0 - (s_sdf.max(0.0) / shadow_blur)).clamp(0.0, 1.0);
                    out_a = t * t * shadow_strength;
                    out_r = 10.0;
                    out_g = 15.0;
                    out_b = 28.0;
                }
            }

            let fill_cov = (0.5 - sdf).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                let rim = (1.0 - ((sdf + 0.65 * border_w).abs() / border_w)).clamp(0.0, 1.0);
                let bg_r = pal.bg.0 as f32 + (pal.border_rgb.0 as f32 - pal.bg.0 as f32) * rim;
                let bg_g = pal.bg.1 as f32 + (pal.border_rgb.1 as f32 - pal.bg.1 as f32) * rim;
                let bg_b = pal.bg.2 as f32 + (pal.border_rgb.2 as f32 - pal.bg.2 as f32) * rim;
                let inv = 1.0 - fill_cov;
                let final_a = (fill_cov + out_a * inv).clamp(0.0, 1.0);
                let premul_r = bg_r * fill_cov + out_r * out_a * inv;
                let premul_g = bg_g * fill_cov + out_g * out_a * inv;
                let premul_b = bg_b * fill_cov + out_b * out_a * inv;
                buf[idx] = premul_b.clamp(0.0, 255.0) as u8;
                buf[idx + 1] = premul_g.clamp(0.0, 255.0) as u8;
                buf[idx + 2] = premul_r.clamp(0.0, 255.0) as u8;
                buf[idx + 3] = (final_a * 255.0).round().clamp(0.0, 255.0) as u8;
            } else {
                let a = out_a.clamp(0.0, 1.0);
                buf[idx] = (out_b * a).clamp(0.0, 255.0) as u8;
                buf[idx + 1] = (out_g * a).clamp(0.0, 255.0) as u8;
                buf[idx + 2] = (out_r * a).clamp(0.0, 255.0) as u8;
                buf[idx + 3] = (a * 255.0).round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    let mut canvas = DibCanvas { buf, w, h };

    let logo_center = (ox + (CARD_INSET + 19.0) * s, oy + (CARD_INSET + 20.0) * s);
    canvas.blit_app_logo(logo_center, 35.0 * s);

    let status_rgb = ctx.model.status_color(pal);
    let center = (
        ox + (LOGICAL_WIDTH - CARD_INSET - 101.0) * s,
        oy + (CARD_INSET + 20.0) * s,
    );
    canvas.draw_circle(center, 7.0 * s, status_rgb, 0.12);
    canvas.draw_circle(center, 3.5 * s, status_rgb, 1.0);

    for div_y in &ctx.layout.dividers {
        let py = (oy + *div_y * s).round() as i32;
        let x0 = (ox + CARD_INSET * s).round() as i32;
        let x1 = (ox + card_w - CARD_INSET * s).round().max(x0 as f32) as i32;
        for x in x0..x1 {
            canvas.blend_px(x, py, pal.divider, 1.0);
        }
    }

    if let Some((bx, by, bw, bh)) = ctx.layout.back_rect {
        if ctx.hover == HoverTarget::Back {
            canvas.fill_rounded_rect(
                (ox + bx * s, oy + by * s, bw * s, bh * s),
                ROW_RADIUS * s,
                pal.row_hover,
                1.0,
            );
        }
    }
    if let Some((rx, ry, rw, rh)) = ctx.layout.refresh_rect {
        if ctx.hover == HoverTarget::Refresh {
            canvas.fill_rounded_rect(
                (ox + rx * s, oy + ry * s, rw * s, rh * s),
                ROW_RADIUS * s,
                pal.row_hover,
                1.0,
            );
        }
    }

    for (idx, row) in ctx.layout.rows.iter().enumerate() {
        let is_hovered = row.enabled && ctx.hover == HoverTarget::Row(idx);
        let rx = ox + row.x * s;
        let ry = oy + row.y * s;
        let rw = row.w * s;
        let rh = row.h * s;
        if let Some(bg) = row.background(is_hovered, pal) {
            canvas.fill_rounded_rect((rx, ry, rw, rh), ROW_RADIUS * s, bg, 1.0);
        }

        if row.icon == RowIcon::Podcast {
            canvas.draw_radio(
                (rx + 21.0 * s, ry + rh * 0.5),
                s,
                row.icon_color(is_hovered, pal),
            );
        }
        if let Some((bx, by, bw, bh)) = shortcut_badge_rect(row, s) {
            let is_colored = matches!(row.variant, RowVariant::Primary | RowVariant::DangerPrimary);
            canvas.fill_rounded_rect(
                (bx, by, bw, bh),
                6.0 * s,
                if is_colored {
                    row.foreground(is_hovered, pal)
                } else {
                    pal.badge_bg
                },
                if is_colored { 0.08 } else { 1.0 },
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_model() -> TrayPanelModel {
        TrayPanelModel {
            is_german: true,
            app_version: "0.5.153".to_string(),
            recording_active: false,
            recording_mode: "idle".to_string(),
            update_available: false,
            update_version: None,
            recording_shortcut: "ctrl+shift+d".to_string(),
            meeting_shortcut: "ctrl+shift+m".to_string(),
            recent: vec![TrayPanelRecentItem {
                id: "t-1".to_string(),
                label: "Hallo Welt".to_string(),
                detail: "Mikrofon".into(),
                available: true,
            }],
            ..Default::default()
        }
    }

    #[test]
    fn shortcut_label_formats_modifiers_and_keys_cleanly() {
        assert_eq!(format_shortcut_label("ctrl+shift+d", false), "Ctrl+Shift+D");
        assert_eq!(format_shortcut_label("super+space", false), "Win+Space");
        assert_eq!(format_shortcut_label("", false), "");
        assert_eq!(
            format_shortcut_label("control+space", true),
            "Strg+Leertaste"
        );
    }

    #[test]
    fn main_layout_includes_live_update_check_and_quit() {
        let layout = build_layout(&sample_model(), TrayPanelView::Main, MAIN_HEIGHT);
        assert_eq!(layout.width, LOGICAL_WIDTH);
        assert!(layout.height > 440.0 && layout.height < 680.0);
        assert_eq!(layout.rows[0].action, "start_live");
        assert_eq!(layout.rows[0].shortcut, "Strg+Shift+D");
        assert!(layout.rows.iter().any(|r| r.action == "check_updates"));
        assert_eq!(layout.rows.last().unwrap().action, "quit");
    }

    fn contrast(a: Rgb, b: Rgb) -> f32 {
        fn linear(value: u8) -> f32 {
            let v = f32::from(value) / 255.0;
            if v <= 0.04045 {
                v / 12.92
            } else {
                ((v + 0.055) / 1.055).powf(2.4)
            }
        }
        let luminance = |(r, g, b)| 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
        let (a, b) = (luminance(a), luminance(b));
        (a.max(b) + 0.05) / (a.min(b) + 0.05)
    }

    #[test]
    fn labels_shortcuts_and_icons_stay_legible_for_each_primary_action() {
        for pal in [palette_for_theme(false), palette_for_theme(true)] {
            for (recording_mode, expected) in [
                ("initializing", pal.info),
                ("transcribing", pal.info),
                ("cleanup", pal.danger),
                ("idle", pal.accent),
            ] {
                let model = TrayPanelModel {
                    recording_mode: recording_mode.into(),
                    recording_active: false,
                    ..sample_model()
                };
                assert_eq!(model.status_color(pal), expected);
                assert!(contrast(expected, pal.bg) >= 4.5);
            }
            for (recording_active, meeting_state) in [
                (false, None),
                (true, None),
                (false, Some(TrayMeetingState::Paused)),
            ] {
                let model = TrayPanelModel {
                    recording_active,
                    meeting_state,
                    update_available: true,
                    ..sample_model()
                };
                assert!(contrast(model.status_color(pal), pal.bg) >= 4.5);
                for row in main_actions(&model) {
                    for hovered in [false, true] {
                        let bg = row.background(hovered, pal).unwrap_or(pal.bg);
                        let ink = row.foreground(hovered, pal);
                        assert!(contrast(ink, bg) >= 4.5, "label: {}", row.action);
                        assert!(
                            contrast(row.icon_color(hovered, pal), bg) >= 3.0,
                            "icon: {}",
                            row.action
                        );
                        if !row.shortcut.is_empty() {
                            let ratio = if matches!(
                                row.variant,
                                RowVariant::Primary | RowVariant::DangerPrimary
                            ) {
                                contrast(ink, mix(ink, bg, 0.08))
                            } else {
                                contrast(pal.badge_fg, pal.badge_bg)
                            };
                            assert!(ratio >= 4.5, "shortcut: {}", row.action);
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn recent_layout_exposes_back_refresh_and_copy_actions() {
        let layout = build_layout(&sample_model(), TrayPanelView::Recent, MAIN_HEIGHT);
        assert!(layout.back_rect.is_some());
        assert!(layout.refresh_rect.is_some());
        assert_eq!(layout.rows.len(), 1);
        assert_eq!(layout.rows[0].action, "copy_transcript:t-1");
    }

    #[test]
    fn menu_targets_fit_work_areas_at_scaled_dpi() {
        let mut model = sample_model();
        model.recording_shortcut = "ctrl+shift+space".to_string();
        model.update_version = Some("0.5.157".into());
        model.recent = (0..8)
            .map(|i| TrayPanelRecentItem {
                id: format!("mic-{i}"),
                label: "A long localized transcript".into(),
                detail: "Mic · 01:23".into(),
                available: i != 1,
            })
            .collect();

        for (width, height, dpi) in [
            (1140, 668, 1.0),
            (1030, 700, 1.25),
            (1280, 720, 1.5),
            (1200, 960, 2.0),
            (1260, 1040, 2.75),
            (320, 448, 1.0),
        ] {
            let scale = panel_scale(dpi, width, height);
            let budget = height as f32 / scale - 2.0 * SHADOW_PAD;
            for view in [TrayPanelView::Main, TrayPanelView::Recent] {
                for update in [false, true] {
                    model.update_available = update;
                    let layout = build_layout(&model, view, budget);
                    assert!(((layout.height + SHADOW_PAD * 2.0) * scale).round() <= height as f32);
                    assert!(((layout.width + SHADOW_PAD * 2.0) * scale).round() <= width as f32);
                    let last = layout.rows.last().unwrap();
                    let right_gap = layout.width - last.x - last.w;
                    let bottom_gap = layout.height - last.y - last.h;
                    for gap in [right_gap, bottom_gap] {
                        assert!((CARD_RADIUS - ROW_RADIUS - gap).abs() * scale < 0.001);
                    }
                    for (index, row) in layout.rows.iter().enumerate() {
                        assert!(row.h >= 24.0, "target too short for {}", row.action);
                        assert!(row.x >= 0.0 && row.x + row.w <= layout.width);
                        assert!(row.y >= 0.0 && row.y + row.h <= layout.height);
                        for other in layout.rows.iter().take(index) {
                            assert!(row.y >= other.y + other.h || row.x >= other.x + other.w);
                        }
                        let px = ((row.x + row.w / 2.0 + SHADOW_PAD) * scale).round() as i32;
                        let py = ((row.y + row.h / 2.0 + SHADOW_PAD) * scale).round() as i32;
                        let target = hit_test_layout(&layout, scale, px, py);
                        assert_eq!(
                            target,
                            if row.enabled {
                                HoverTarget::Row(index)
                            } else {
                                HoverTarget::None
                            }
                        );
                        if let Some((x, y, w, h)) = shortcut_badge_rect(row, scale) {
                            assert!(x > (row.x + SHADOW_PAD + 130.0) * scale);
                            assert!(x + w <= (row.x + row.w + SHADOW_PAD) * scale);
                            assert!(y >= (row.y + SHADOW_PAD) * scale);
                            assert!(y + h <= (row.y + row.h + SHADOW_PAD) * scale);
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn update_install_stays_in_the_panel_and_shows_progress_after_reopening() {
        for (de, label, retry) in [
            (
                true,
                "Installieren und neu starten",
                "Internetverbindung prüfen",
            ),
            (
                false,
                "Install and restart",
                "Check your internet connection",
            ),
        ] {
            let mut model = TrayPanelModel {
                is_german: de,
                update_available: true,
                update_version: Some("v0.5.159".into()),
                ..sample_model()
            };
            for height in [456.0, MAIN_HEIGHT] {
                let layout = build_layout(&model, TrayPanelView::Main, height);
                let target = layout.target_for("install_update");
                assert_eq!(layout.action(target), Some("install_update"));
                assert!(layout
                    .rows
                    .iter()
                    .any(|r| r.action == "install_update" && r.label == label));
            }
            assert!(model.start_update_action("check_updates"));
            assert!(!model.start_update_action("check_updates"));
            assert!(!model.start_update_action("install_update"));
            model.update_feedback = Feedback::Available;
            assert!(model.start_update_action("install_update"));
            assert!(!model.start_update_action("install_update"));
            assert!(!model.start_update_action("check_updates"));
            model.update_feedback = Feedback::Downloading(Some(63));
            let next = TrayPanelModel {
                update_feedback: Feedback::None,
                ..model.clone()
            };
            model.replace_status(next);
            let progress = build_layout(&model, TrayPanelView::Main, 456.0);
            assert!(progress
                .rows
                .iter()
                .any(|r| r.label.contains("63 %") && !r.enabled));
            model.update_feedback = Feedback::Failed(Problem::Network);
            model.replace_status(TrayPanelModel {
                update_installing: false,
                ..model.clone()
            });
            let failed = build_layout(&model, TrayPanelView::Main, 456.0);
            assert!(failed
                .rows
                .iter()
                .any(|r| r.label == retry || r.detail == retry));
            assert!(model.start_update_action("install_update"));
        }
    }

    #[test]
    fn update_ignores_stale_clicks_in_every_non_idle_mode() {
        let mut model = TrayPanelModel {
            update_available: true,
            ..sample_model()
        };
        for mode in [
            "initializing",
            "recording",
            "transcribing",
            "cleanup",
            "",
            "unexpected",
        ] {
            model.recording_mode = mode.into();
            assert!(!model.start_update_action("install_update"));
        }
        model.recording_mode = "hidden".into();
        model.recording_active = true;
        assert!(!model.start_update_action("install_update"));
        model.recording_active = false;
        assert!(model.start_update_action("install_update"));
    }

    #[test]
    fn update_and_status_changes_keep_the_primary_action_and_keyboard_selection() {
        let mut model = sample_model();
        let initial = build_layout(&model, TrayPanelView::Main, 456.0);
        let selected = initial.target_for("restart_app");
        model.update_available = true;
        model.recording_active = true;
        model.recording_mode = "initializing".into();
        assert_eq!(model.status_label(), "Wird gestartet");
        let live = build_layout(&model, TrayPanelView::Main, 456.0);
        assert_eq!(live.height, initial.height);
        assert_eq!(live.rows[0].y, initial.rows[0].y);
        assert_eq!(live.rows[0].h, initial.rows[0].h);
        assert_eq!(live.rows[0].variant, RowVariant::DangerPrimary);
        assert_eq!(live.rows[0].action, "stop_live");
        assert_eq!(
            live.restored_target(&initial, initial.target_for("start_live")),
            HoverTarget::None
        );
        assert_eq!(live.target_for("install_update"), HoverTarget::None);
        let restored = live.restored_target(&initial, selected);
        assert_eq!(live.action(restored), Some("restart_app"));
        assert_ne!(selected, restored);
        assert_eq!(
            live.navigate(restored, Navigation::Previous),
            live.target_for("restart_backend")
        );
        assert_eq!(
            live.navigate(restored, Navigation::Next),
            live.target_for("quit")
        );
        model.recording_active = false;
        model.recording_mode = "transcribing".into();
        assert!(!model.update_enabled());
        model.recording_mode = "idle".into();
        assert!(model.update_enabled());
        model.update_installing = true;
        assert!(!model.update_enabled());
    }

    #[test]
    fn meeting_changes_leave_dictation_actions_independent() {
        let mut model = sample_model();
        for (phase, label) in [
            (TrayMeetingState::Starting, "Startet"),
            (TrayMeetingState::Recording, "Meeting"),
            (TrayMeetingState::Paused, "Pausiert"),
            (TrayMeetingState::Processing, "Verarbeitung"),
        ] {
            model.replace_status(TrayPanelModel {
                meeting_state: Some(phase),
                update_available: true,
                ..sample_model()
            });
            assert_eq!(model.status_label(), label);
            let layout = build_layout(&model, TrayPanelView::Main, MAIN_HEIGHT);
            assert_eq!(layout.rows[0].action, "start_live");
            let dictation_free = phase == TrayMeetingState::Processing;
            assert_eq!(
                layout.target_for("start_live") != HoverTarget::None,
                dictation_free
            );
            assert_eq!(layout.rows[0].enabled, dictation_free);
            assert_eq!(
                layout.rows[1].variant == RowVariant::Primary,
                !dictation_free
            );
            assert_eq!(layout.rows[1].action, "open_meetings");
            assert_eq!(layout.rows[1].label, "Zum Meeting");
            assert_eq!(layout.target_for("install_update"), HoverTarget::None);
            assert_eq!(layout.target_for("stop_live"), HoverTarget::None);
        }
        model.replace_status(TrayPanelModel {
            update_available: true,
            ..sample_model()
        });
        assert!(model.update_enabled());
        assert_eq!(model.status_label(), "Bereit");
    }

    #[test]
    fn recent_navigation_includes_the_header_and_skips_empty_or_replaced_results() {
        let mut model = sample_model();
        model.recent.push(TrayPanelRecentItem {
            id: "empty".into(),
            label: "Empty".into(),
            detail: String::new(),
            available: false,
        });
        let menu = build_layout(&model, TrayPanelView::Recent, MAIN_HEIGHT);
        let first = HoverTarget::Row(0);
        assert_eq!(
            menu.navigate(HoverTarget::Back, Navigation::Next),
            HoverTarget::Refresh
        );
        assert_eq!(menu.navigate(HoverTarget::Refresh, Navigation::Next), first);
        assert_eq!(menu.navigate(first, Navigation::Next), HoverTarget::Back);
        assert_eq!(
            menu.navigate(HoverTarget::Back, Navigation::Previous),
            first
        );
        assert_eq!(menu.navigate(first, Navigation::First), HoverTarget::Back);
        assert_eq!(menu.navigate(HoverTarget::Back, Navigation::Last), first);
        assert_eq!(menu.action(HoverTarget::Row(1)), None);
        model.recent[0].id = "replacement".into();
        let next = build_layout(&model, TrayPanelView::Recent, MAIN_HEIGHT);
        assert_eq!(next.restored_target(&menu, first), HoverTarget::None);
        model.copy = Some(("replacement".into(), CopyState::Pending));
        let busy = build_layout(&model, TrayPanelView::Recent, MAIN_HEIGHT);
        assert_eq!(busy.action(first), None);
        model.copy = Some(("replacement".into(), CopyState::Failed));
        let retry = build_layout(&model, TrayPanelView::Recent, MAIN_HEIGHT);
        assert_eq!(retry.action(first), Some("copy_transcript:replacement"));
        assert!(retry.rows[0].detail.contains("Erneut versuchen"));
    }

    #[test]
    fn out_of_order_refreshes_and_status_bursts_never_resurrect_stale_previews() {
        let mut model = sample_model();
        let saved = model.recent.clone();
        let older = model.begin_recent_refresh();
        let current = model.begin_recent_refresh();
        assert!(model.recent.is_empty());
        model.replace_status(TrayPanelModel {
            recording_active: true,
            ..Default::default()
        });
        assert_eq!(model.recent_state, RecentState::Loading);
        assert!(!model.finish_recent_refresh(older, Some(saved.clone())));
        assert!(model.finish_recent_refresh(current, None));
        assert_eq!(model.recent_state, RecentState::Failed);
        assert!(model.recent.is_empty());
        assert!(!model.finish_recent_refresh(current, Some(saved.clone())));
        let failed = build_layout(&model, TrayPanelView::Recent, MAIN_HEIGHT);
        assert_eq!(failed.action(HoverTarget::Row(0)), Some("__refresh_recent"));
        let retry = model.begin_recent_refresh();
        assert!(model.finish_recent_refresh(retry, Some(saved)));
        model.replace_status(TrayPanelModel::default());
        assert_eq!(model.recent_state, RecentState::Ready);
        assert_eq!(model.recent[0].id, "t-1");
    }

    #[test]
    fn render_panel_chrome_produces_transparent_corners_and_opaque_card_for_light_and_dark() {
        let model = sample_model();
        let layout = build_layout(&model, TrayPanelView::Main, MAIN_HEIGHT);
        let w = (layout.width + SHADOW_PAD * 2.0).round() as i32;
        let h = (layout.height + SHADOW_PAD * 2.0).round() as i32;
        for dark in [false, true] {
            let mut buf = vec![0u8; (w as usize) * (h as usize) * 4];
            let ctx = PanelDrawContext {
                model: &model,
                layout: &layout,
                pal: palette_for_theme(dark),
                hover: HoverTarget::Row(0),
                scale: 1.0,
            };
            render_panel_chrome(&mut buf, w, h, &ctx);
            assert_eq!(buf[3], 0, "outer shadow corner must stay transparent");
            let center_idx = ((h as usize / 2) * (w as usize) + (w as usize / 2)) * 4;
            assert_eq!(buf[center_idx + 3], 255, "card interior must be opaque");
            let original = buf.clone();
            buf[center_idx + 3] = 0;
            restore_text_alpha(&mut buf, w as usize, h as usize, 1.0);
            assert_eq!(buf, original, "restore only the opaque text area");
        }
    }
}
