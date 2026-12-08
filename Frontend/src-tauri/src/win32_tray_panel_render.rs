//! Pure-Rust layout, icon metadata, and DIB surface renderer for the native Win32 Tray Panel.
//!
//! Keeps all geometry, theme palettes, rounded-card rasterization, app-logo
//! supersampling, and shortcut badge layout platform-independent and unit-testable.

#![cfg_attr(any(test, not(windows)), allow(dead_code))]

pub const LOGICAL_WIDTH: f32 = 344.0;
pub const SHADOW_PAD: f32 = 12.0;
pub const CARD_RADIUS: f32 = 14.0;
pub const PAD_X: f32 = 14.0;
pub const PAD_Y: f32 = 14.0;
pub const HEADER_H: f32 = 54.0;
pub const CHEVRON_RIGHT_GLYPH: &str = "\u{E76C}";

#[derive(Debug, Clone)]
pub struct TrayPanelRecentItem {
    pub id: String,
    pub label: String,
}

#[derive(Debug, Clone)]
pub struct TrayPanelModel {
    pub is_german: bool,
    pub app_version: String,
    pub recording_active: bool,
    pub recording_mode: String,
    pub update_available: bool,
    pub update_version: Option<String>,
    pub checking_updates: bool,
    pub update_check_message: String,
    pub recording_shortcut: String,
    pub meeting_shortcut: String,
    pub recent: Vec<TrayPanelRecentItem>,
    pub copied_id: Option<String>,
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
    Clock,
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
        RowIcon::Clock => "\u{E81C}",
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
pub fn format_shortcut_label(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    trimmed
        .split('+')
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .map(|part| match part.to_ascii_lowercase().as_str() {
            "ctrl" | "control" => "Ctrl".to_string(),
            "shift" => "Shift".to_string(),
            "alt" => "Alt".to_string(),
            "super" | "meta" | "win" | "windows" | "cmdorctrl" => "Win".to_string(),
            "space" => "Space".to_string(),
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

#[derive(Clone, Copy)]
pub struct Palette {
    pub dark: bool,
    pub bg: (u8, u8, u8),
    pub border_rgb: (u8, u8, u8),
    pub divider: (u8, u8, u8),
    pub text_primary: (u8, u8, u8),
    pub text_secondary: (u8, u8, u8),
    pub text_muted: (u8, u8, u8),
    pub row_hover: (u8, u8, u8),
    pub icon_bg: (u8, u8, u8),
    pub icon_fg: (u8, u8, u8),
    pub badge_bg: (u8, u8, u8),
    pub badge_fg: (u8, u8, u8),
}

pub fn palette_for_theme(dark: bool) -> Palette {
    if dark {
        Palette {
            dark: true,
            bg: (26, 29, 35),
            border_rgb: (48, 54, 66),
            divider: (44, 49, 60),
            text_primary: (248, 250, 252),
            text_secondary: (148, 163, 184),
            text_muted: (100, 116, 139),
            row_hover: (39, 44, 54),
            icon_bg: (37, 42, 52),
            icon_fg: (203, 213, 225),
            badge_bg: (45, 52, 66),
            badge_fg: (186, 198, 218),
        }
    } else {
        Palette {
            dark: false,
            bg: (248, 250, 252),
            border_rgb: (214, 222, 232),
            divider: (226, 232, 240),
            text_primary: (15, 23, 42),
            text_secondary: (100, 116, 139),
            text_muted: (148, 163, 184),
            row_hover: (236, 241, 247),
            icon_bg: (238, 242, 248),
            icon_fg: (51, 65, 85),
            badge_bg: (226, 232, 240),
            badge_fg: (71, 85, 105),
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

/// Foreground RGB color for a row's Fluent icon glyph.
pub fn row_icon_color(row: &PanelRow, is_hovered: bool, pal: Palette) -> (u8, u8, u8) {
    match row.variant {
        RowVariant::Primary | RowVariant::DangerPrimary | RowVariant::Update => (255, 255, 255),
        RowVariant::Destructive => {
            if is_hovered {
                if pal.dark {
                    (248, 113, 113)
                } else {
                    (220, 38, 38)
                }
            } else {
                pal.icon_fg
            }
        }
        RowVariant::Success => {
            if pal.dark {
                (52, 211, 153)
            } else {
                (22, 163, 74)
            }
        }
        RowVariant::Muted => pal.text_muted,
        RowVariant::Normal => pal.icon_fg,
    }
}

pub fn build_layout(model: &TrayPanelModel, view: TrayPanelView) -> PanelLayout {
    let de = model.is_german;
    let content_w = LOGICAL_WIDTH - PAD_X * 2.0;
    let mut y = PAD_Y + HEADER_H;
    let mut dividers = vec![y];
    y += 10.0;
    let mut rows = Vec::new();
    let mut back_rect = None;
    let mut refresh_rect = None;

    match view {
        TrayPanelView::Main => {
            if model.update_available {
                let title = match &model.update_version {
                    Some(v) if !v.is_empty() => {
                        if de {
                            format!("Scriber {v} installieren")
                        } else {
                            format!("Install Scriber {v}")
                        }
                    }
                    _ => {
                        if de {
                            "Update installieren".to_string()
                        } else {
                            "Install update".to_string()
                        }
                    }
                };
                rows.push(PanelRow {
                    action: "install_update".to_string(),
                    label: title,
                    detail: if de {
                        "Herunterladen, installieren & neu starten".to_string()
                    } else {
                        "Download, install, and restart".to_string()
                    },
                    shortcut: String::new(),
                    icon: RowIcon::Download,
                    variant: RowVariant::Update,
                    trailing_chevron: false,
                    enabled: true,
                    x: PAD_X,
                    y,
                    w: content_w,
                    h: 48.0,
                });
                y += 54.0;
            }

            rows.push(PanelRow {
                action: "toggle_live".to_string(),
                label: if model.recording_active {
                    if de {
                        "Aufnahme stoppen".to_string()
                    } else {
                        "Stop Recording".to_string()
                    }
                } else if de {
                    "Live-Diktat starten".to_string()
                } else {
                    "Start Live Transcription".to_string()
                },
                detail: if model.recording_active {
                    if de {
                        "Live-Mikrofon ist aktiv".to_string()
                    } else {
                        "Live microphone is active".to_string()
                    }
                } else if de {
                    "Mikrofon verwenden".to_string()
                } else {
                    "Use configured microphone".to_string()
                },
                shortcut: format_shortcut_label(&model.recording_shortcut),
                icon: if model.recording_active {
                    RowIcon::Stop
                } else {
                    RowIcon::Mic
                },
                variant: if model.recording_active {
                    RowVariant::DangerPrimary
                } else {
                    RowVariant::Primary
                },
                trailing_chevron: false,
                enabled: true,
                x: PAD_X,
                y,
                w: content_w,
                h: 50.0,
            });
            y += 56.0;

            let meeting_sc = format_shortcut_label(&model.meeting_shortcut);
            let main_items: [(&str, &str, &str, &str, RowIcon, f32); 3] = [
                (
                    "open_meetings",
                    "Meetings",
                    if de {
                        "Meeting-Bereich öffnen"
                    } else {
                        "Open meeting workspace"
                    },
                    &meeting_sc,
                    RowIcon::Calendar,
                    42.0,
                ),
                (
                    "open_youtube",
                    if de {
                        "YouTube-Transkription"
                    } else {
                        "YouTube Transcription"
                    },
                    "",
                    "",
                    RowIcon::Video,
                    36.0,
                ),
                (
                    "open_file",
                    if de {
                        "Datei transkribieren"
                    } else {
                        "Transcribe File"
                    },
                    "",
                    "",
                    RowIcon::File,
                    36.0,
                ),
            ];
            for (action, label, detail, shortcut, icon, h) in main_items {
                rows.push(PanelRow {
                    action: action.to_string(),
                    label: label.to_string(),
                    detail: detail.to_string(),
                    shortcut: shortcut.to_string(),
                    icon,
                    variant: RowVariant::Normal,
                    trailing_chevron: false,
                    enabled: true,
                    x: PAD_X,
                    y,
                    w: content_w,
                    h,
                });
                y += h + 3.0;
            }

            y += 4.0;
            dividers.push(y);
            y += 8.0;

            rows.push(PanelRow {
                action: "__view_recent".to_string(),
                label: if de {
                    "Letzte Transkripte".to_string()
                } else {
                    "Recent Transcripts".to_string()
                },
                detail: if de {
                    "Zum Kopieren auswählen".to_string()
                } else {
                    "Select one to copy".to_string()
                },
                shortcut: String::new(),
                icon: RowIcon::Clock,
                variant: RowVariant::Normal,
                trailing_chevron: true,
                enabled: true,
                x: PAD_X,
                y,
                w: content_w,
                h: 42.0,
            });
            y += 45.0;

            rows.push(PanelRow {
                action: "show_window".to_string(),
                label: if de {
                    "Hauptfenster öffnen".to_string()
                } else {
                    "Open Main Window".to_string()
                },
                detail: String::new(),
                shortcut: String::new(),
                icon: RowIcon::Window,
                variant: RowVariant::Normal,
                trailing_chevron: false,
                enabled: true,
                x: PAD_X,
                y,
                w: content_w,
                h: 36.0,
            });
            y += 39.0;

            y += 4.0;
            dividers.push(y);
            y += 8.0;

            rows.push(PanelRow {
                action: "open_settings".to_string(),
                label: if de {
                    "Einstellungen".to_string()
                } else {
                    "Settings".to_string()
                },
                detail: String::new(),
                shortcut: String::new(),
                icon: RowIcon::Settings,
                variant: RowVariant::Normal,
                trailing_chevron: false,
                enabled: true,
                x: PAD_X,
                y,
                w: content_w,
                h: 36.0,
            });
            y += 39.0;

            let update_label = if model.checking_updates {
                if de {
                    "Suche nach Updates…".to_string()
                } else {
                    "Checking for updates…".to_string()
                }
            } else if de {
                "Nach Updates suchen".to_string()
            } else {
                "Check for Updates".to_string()
            };
            let update_detail = model.update_check_message.trim().to_string();
            let update_h = if update_detail.is_empty() { 36.0 } else { 42.0 };
            rows.push(PanelRow {
                action: "check_updates".to_string(),
                label: update_label,
                detail: update_detail,
                shortcut: String::new(),
                icon: RowIcon::UpdateCheck,
                variant: if model.checking_updates {
                    RowVariant::Muted
                } else {
                    RowVariant::Normal
                },
                trailing_chevron: false,
                enabled: !model.checking_updates,
                x: PAD_X,
                y,
                w: content_w,
                h: update_h,
            });
            y += update_h + 3.0;

            rows.push(PanelRow {
                action: "restart_backend".to_string(),
                label: if de {
                    "Backend neu starten".to_string()
                } else {
                    "Restart Backend".to_string()
                },
                detail: String::new(),
                shortcut: String::new(),
                icon: RowIcon::Refresh,
                variant: RowVariant::Normal,
                trailing_chevron: false,
                enabled: true,
                x: PAD_X,
                y,
                w: content_w,
                h: 36.0,
            });
            y += 39.0;

            y += 4.0;
            dividers.push(y);
            y += 8.0;

            for (action, label, icon, variant) in [
                (
                    "restart_app",
                    if de {
                        "App neu starten"
                    } else {
                        "Restart Application"
                    },
                    RowIcon::Restart,
                    RowVariant::Normal,
                ),
                (
                    "quit",
                    if de { "Beenden" } else { "Quit Application" },
                    RowIcon::Quit,
                    RowVariant::Destructive,
                ),
            ] {
                rows.push(PanelRow {
                    action: action.to_string(),
                    label: label.to_string(),
                    detail: String::new(),
                    shortcut: String::new(),
                    icon,
                    variant,
                    trailing_chevron: false,
                    enabled: true,
                    x: PAD_X,
                    y,
                    w: content_w,
                    h: 36.0,
                });
                y += 39.0;
            }
            y += PAD_Y - 3.0;
        }
        TrayPanelView::Recent => {
            back_rect = Some((PAD_X, y, 32.0, 32.0));
            refresh_rect = Some((LOGICAL_WIDTH - PAD_X - 32.0, y, 32.0, 32.0));
            y += 40.0;
            dividers.push(y);
            y += 8.0;

            if model.recent.is_empty() {
                rows.push(PanelRow {
                    action: String::new(),
                    label: if de {
                        "Keine abgeschlossenen Transkripte".to_string()
                    } else {
                        "No completed transcripts".to_string()
                    },
                    detail: if de {
                        "Nichts zum Kopieren vorhanden".to_string()
                    } else {
                        "Nothing available to copy".to_string()
                    },
                    shortcut: String::new(),
                    icon: RowIcon::Clock,
                    variant: RowVariant::Muted,
                    trailing_chevron: false,
                    enabled: false,
                    x: PAD_X,
                    y,
                    w: content_w,
                    h: 48.0,
                });
                y += 56.0;
            } else {
                for item in model.recent.iter().take(8) {
                    let is_copied = model.copied_id.as_deref() == Some(item.id.as_str());
                    rows.push(PanelRow {
                        action: format!("copy_transcript:{}", item.id),
                        label: item.label.clone(),
                        detail: if is_copied {
                            if de {
                                "In Zwischenablage kopiert!".to_string()
                            } else {
                                "Copied to clipboard!".to_string()
                            }
                        } else if de {
                            "Klicken zum Kopieren".to_string()
                        } else {
                            "Click to copy".to_string()
                        },
                        shortcut: String::new(),
                        icon: if is_copied {
                            RowIcon::Check
                        } else {
                            RowIcon::Clock
                        },
                        variant: if is_copied {
                            RowVariant::Success
                        } else {
                            RowVariant::Normal
                        },
                        trailing_chevron: false,
                        enabled: true,
                        x: PAD_X,
                        y,
                        w: content_w,
                        h: 42.0,
                    });
                    y += 45.0;
                }
            }
            y += PAD_Y;
        }
    }

    PanelLayout {
        width: LOGICAL_WIDTH,
        height: y.max(220.0),
        dividers,
        rows,
        back_rect,
        refresh_rect,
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
            let sdf = sdf_rounded_box(px, py, cx, cy, hw, hh, rad);
            let idx = (row_off + x as usize) * 4;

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

    // Render Scriber's circular app icon directly without an extra outer circle.
    let logo_center = (ox + (PAD_X + 20.0) * s, oy + (PAD_Y + 22.0) * s);
    canvas.blit_app_logo(logo_center, 38.0 * s);

    let status_rgb = if ctx.model.recording_active {
        (239, 68, 68)
    } else if ctx.model.recording_mode == "transcribing"
        || ctx.model.recording_mode == "initializing"
    {
        (245, 158, 11)
    } else {
        (16, 185, 129)
    };
    canvas.draw_circle(
        (ox + (PAD_X + 56.0) * s, oy + (PAD_Y + 35.5) * s),
        3.8 * s,
        status_rgb,
        1.0,
    );

    for div_y in &ctx.layout.dividers {
        let py = (oy + *div_y * s).round() as i32;
        let x0 = (ox + PAD_X * s).round() as i32;
        let x1 = (ox + card_w - PAD_X * s).round().max(x0 as f32) as i32;
        for x in x0..x1 {
            canvas.blend_px(x, py, pal.divider, 1.0);
        }
    }

    if let Some((bx, by, bw, bh)) = ctx.layout.back_rect {
        if ctx.hover == HoverTarget::Back {
            canvas.fill_rounded_rect(
                (ox + bx * s, oy + by * s, bw * s, bh * s),
                9.0 * s,
                pal.row_hover,
                1.0,
            );
        }
    }
    if let Some((rx, ry, rw, rh)) = ctx.layout.refresh_rect {
        if ctx.hover == HoverTarget::Refresh {
            canvas.fill_rounded_rect(
                (ox + rx * s, oy + ry * s, rw * s, rh * s),
                9.0 * s,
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
        let row_rad = 11.0 * s;

        let (bg_opt, icon_bg_opt) = match row.variant {
            RowVariant::Primary => (
                Some(if is_hovered {
                    (29, 78, 216)
                } else {
                    (37, 99, 235)
                }),
                Some((255, 255, 255)),
            ),
            RowVariant::DangerPrimary => (
                Some(if is_hovered {
                    (185, 28, 28)
                } else {
                    (220, 38, 38)
                }),
                Some((255, 255, 255)),
            ),
            RowVariant::Update => (
                Some(if is_hovered {
                    (37, 99, 235)
                } else {
                    (29, 78, 216)
                }),
                Some((255, 255, 255)),
            ),
            RowVariant::Destructive => (
                if is_hovered {
                    Some(if pal.dark {
                        (58, 28, 34)
                    } else {
                        (254, 226, 226)
                    })
                } else {
                    None
                },
                None,
            ),
            RowVariant::Success => (
                Some(if pal.dark {
                    (20, 56, 42)
                } else {
                    (220, 252, 231)
                }),
                None,
            ),
            RowVariant::Muted => (None, None),
            RowVariant::Normal => (
                if is_hovered {
                    Some(pal.row_hover)
                } else {
                    None
                },
                None,
            ),
        };

        if let Some(bg) = bg_opt {
            canvas.fill_rounded_rect((rx, ry, rw, rh), row_rad, bg, 1.0);
        }

        let icon_cx = rx + 21.0 * s;
        let icon_cy = ry + rh * 0.5;
        if let Some(badge) = icon_bg_opt {
            canvas.fill_rounded_rect(
                (icon_cx - 14.0 * s, icon_cy - 14.0 * s, 28.0 * s, 28.0 * s),
                8.5 * s,
                badge,
                0.18,
            );
        } else if is_hovered && row.variant == RowVariant::Normal {
            canvas.fill_rounded_rect(
                (icon_cx - 13.0 * s, icon_cy - 13.0 * s, 26.0 * s, 26.0 * s),
                8.0 * s,
                pal.icon_bg,
                0.9,
            );
        }

        if let Some((bx, by, bw, bh)) = shortcut_badge_rect(row, s) {
            let is_colored = matches!(row.variant, RowVariant::Primary | RowVariant::DangerPrimary);
            canvas.fill_rounded_rect(
                (bx, by, bw, bh),
                6.0 * s,
                if is_colored {
                    (255, 255, 255)
                } else {
                    pal.badge_bg
                },
                if is_colored { 0.20 } else { 1.0 },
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
            checking_updates: false,
            update_check_message: String::new(),
            recording_shortcut: "ctrl+shift+d".to_string(),
            meeting_shortcut: "ctrl+shift+m".to_string(),
            recent: vec![TrayPanelRecentItem {
                id: "t-1".to_string(),
                label: "Hallo Welt".to_string(),
            }],
            copied_id: None,
        }
    }

    #[test]
    fn shortcut_label_formats_modifiers_and_keys_cleanly() {
        assert_eq!(format_shortcut_label("ctrl+shift+d"), "Ctrl+Shift+D");
        assert_eq!(format_shortcut_label("super+space"), "Win+Space");
        assert_eq!(format_shortcut_label(""), "");
    }

    #[test]
    fn main_layout_includes_live_update_check_and_quit() {
        let layout = build_layout(&sample_model(), TrayPanelView::Main);
        assert_eq!(layout.width, LOGICAL_WIDTH);
        assert!(layout.height > 440.0 && layout.height < 680.0);
        assert_eq!(layout.rows[0].action, "toggle_live");
        assert_eq!(layout.rows[0].shortcut, "Ctrl+Shift+D");
        assert!(layout.rows.iter().any(|r| r.action == "check_updates"));
        assert_eq!(layout.rows.last().unwrap().action, "quit");
    }

    #[test]
    fn recent_layout_exposes_back_refresh_and_copy_actions() {
        let layout = build_layout(&sample_model(), TrayPanelView::Recent);
        assert!(layout.back_rect.is_some());
        assert!(layout.refresh_rect.is_some());
        assert_eq!(layout.rows.len(), 1);
        assert_eq!(layout.rows[0].action, "copy_transcript:t-1");
    }

    #[test]
    fn render_panel_chrome_produces_transparent_corners_and_opaque_card_for_light_and_dark() {
        let model = sample_model();
        let layout = build_layout(&model, TrayPanelView::Main);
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
        }
    }
}
