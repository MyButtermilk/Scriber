//! Pure-Rust layout, vector-icon, and DIB surface renderer for the native Win32 Tray Panel.
//!
//! Keeps all geometry, theme palettes, rounded-card rasterization, app-logo
//! supersampling, and vector icons platform-independent and unit-testable.

#![cfg_attr(any(test, not(windows)), allow(dead_code))]

pub const LOGICAL_WIDTH: f32 = 312.0;
pub const PAD_X: f32 = 14.0;
pub const PAD_Y: f32 = 14.0;
pub const HEADER_H: f32 = 54.0;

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
    Refresh,
    Restart,
    Quit,
    Download,
    Back,
    Check,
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
    pub logo_bg: (u8, u8, u8),
    pub logo_rim: (u8, u8, u8),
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
            logo_bg: (36, 40, 49),
            logo_rim: (54, 60, 74),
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
            logo_bg: (255, 255, 255),
            logo_rim: (226, 232, 240),
        }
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
                    "Live-Transkription starten".to_string()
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
                    "Konfiguriertes Mikrofon nutzen".to_string()
                } else {
                    "Use configured microphone".to_string()
                },
                shortcut: model.recording_shortcut.clone(),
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

            let main_items: [(&str, &str, &str, &str, RowIcon, f32); 3] = [
                (
                    "open_meetings",
                    "Meetings",
                    if de {
                        "Meeting-Arbeitsbereich öffnen"
                    } else {
                        "Open meeting workspace"
                    },
                    &model.meeting_shortcut,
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

            for (action, label, icon, variant) in [
                (
                    "open_settings",
                    if de { "Einstellungen" } else { "Settings" },
                    RowIcon::Settings,
                    RowVariant::Normal,
                ),
                (
                    "restart_backend",
                    if de {
                        "Backend neu starten"
                    } else {
                        "Restart Backend"
                    },
                    RowIcon::Refresh,
                    RowVariant::Normal,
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
    let lx = px as f32 / scale;
    let ly = py as f32 / scale;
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

type Point2D = (f32, f32);
type Segment2D = (Point2D, Point2D);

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

    fn draw_ring(
        &mut self,
        center: (f32, f32),
        radius: f32,
        stroke: f32,
        rgb: (u8, u8, u8),
        alpha: f32,
    ) {
        let (cx, cy) = center;
        let half_s = stroke * 0.5;
        let x0 = ((cx - radius - half_s - 1.5).floor() as i32).max(0);
        let x1 = ((cx + radius + half_s + 1.5).ceil() as i32).min(self.w - 1);
        let y0 = ((cy - radius - half_s - 1.5).floor() as i32).max(0);
        let y1 = ((cy + radius + half_s + 1.5).ceil() as i32).min(self.h - 1);
        for y in y0..=y1 {
            let dy = y as f32 + 0.5 - cy;
            for x in x0..=x1 {
                let dx = x as f32 + 0.5 - cx;
                let d = ((dx * dx + dy * dy).sqrt() - radius).abs();
                let cov = (half_s + 0.5 - d).clamp(0.0, 1.0);
                if cov > 0.002 {
                    self.blend_px(x, y, rgb, cov * alpha);
                }
            }
        }
    }

    fn draw_seg(
        &mut self,
        p0: (f32, f32),
        p1: (f32, f32),
        stroke: f32,
        rgb: (u8, u8, u8),
        alpha: f32,
    ) {
        let half_s = stroke * 0.5;
        let x0 = ((p0.0.min(p1.0) - half_s - 1.5).floor() as i32).max(0);
        let x1 = ((p0.0.max(p1.0) + half_s + 1.5).ceil() as i32).min(self.w - 1);
        let y0 = ((p0.1.min(p1.1) - half_s - 1.5).floor() as i32).max(0);
        let y1 = ((p0.1.max(p1.1) + half_s + 1.5).ceil() as i32).min(self.h - 1);
        let vx = p1.0 - p0.0;
        let vy = p1.1 - p0.1;
        let len2 = (vx * vx + vy * vy).max(0.0001);
        for y in y0..=y1 {
            let py = y as f32 + 0.5;
            for x in x0..=x1 {
                let px = x as f32 + 0.5;
                let t = (((px - p0.0) * vx + (py - p0.1) * vy) / len2).clamp(0.0, 1.0);
                let dx = px - (p0.0 + vx * t);
                let dy = py - (p0.1 + vy * t);
                let cov = (half_s + 0.5 - (dx * dx + dy * dy).sqrt()).clamp(0.0, 1.0);
                if cov > 0.002 {
                    self.blend_px(x, y, rgb, cov * alpha);
                }
            }
        }
    }

    fn draw_segs(&mut self, segs: &[Segment2D], st: f32, rgb: (u8, u8, u8), a: f32) {
        for &(p0, p1) in segs {
            self.draw_seg(p0, p1, st, rgb, a);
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

    fn draw_row_icon(&mut self, center: (f32, f32), s: f32, icon: RowIcon, rgb: (u8, u8, u8)) {
        let (cx, cy) = center;
        let st = (1.6 * s).max(1.2);
        let p = |dx: f32, dy: f32| (cx + dx * s, cy + dy * s);
        match icon {
            RowIcon::Mic => {
                self.fill_rounded_rect(
                    (cx - 2.6 * s, cy - 6.2 * s, 5.2 * s, 8.0 * s),
                    2.6 * s,
                    rgb,
                    1.0,
                );
                self.draw_segs(
                    &[
                        (p(-4.8, 0.2), p(-4.8, 2.2)),
                        (p(4.8, 0.2), p(4.8, 2.2)),
                        (p(-4.6, 2.6), p(4.6, 2.6)),
                        (p(0.0, 2.8), p(0.0, 6.2)),
                        (p(-3.0, 6.2), p(3.0, 6.2)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Stop => {
                self.fill_rounded_rect(
                    (cx - 4.6 * s, cy - 4.6 * s, 9.2 * s, 9.2 * s),
                    2.2 * s,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Calendar => {
                self.draw_segs(
                    &[
                        (p(-5.5, -4.5), p(5.5, -4.5)),
                        (p(-5.5, 5.5), p(5.5, 5.5)),
                        (p(-5.5, -4.5), p(-5.5, 5.5)),
                        (p(5.5, -4.5), p(5.5, 5.5)),
                        (p(-2.6, -6.5), p(-2.6, -3.5)),
                        (p(2.6, -6.5), p(2.6, -3.5)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
                self.draw_seg(p(-5.5, -1.2), p(5.5, -1.2), st * 0.8, rgb, 0.85);
            }
            RowIcon::Video => {
                self.draw_segs(
                    &[
                        (p(-3.6, -5.0), p(-3.6, 5.0)),
                        (p(-3.6, -5.0), p(5.2, 0.0)),
                        (p(-3.6, 5.0), p(5.2, 0.0)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::File => {
                self.draw_segs(
                    &[
                        (p(-4.5, -6.0), p(1.5, -6.0)),
                        (p(1.5, -6.0), p(4.8, -2.6)),
                        (p(4.8, -2.6), p(4.8, 6.0)),
                        (p(-4.5, 6.0), p(4.8, 6.0)),
                        (p(-4.5, -6.0), p(-4.5, 6.0)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
                self.draw_segs(
                    &[(p(-2.0, 0.6), p(2.2, 0.6)), (p(-2.0, 3.2), p(2.2, 3.2))],
                    st * 0.85,
                    rgb,
                    0.85,
                );
            }
            RowIcon::Clock => {
                self.draw_ring(center, 5.8 * s, st, rgb, 1.0);
                self.draw_segs(
                    &[(p(0.0, -3.2), p(0.0, 0.3)), (p(0.0, 0.3), p(2.8, 1.8))],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Window => {
                self.draw_segs(
                    &[
                        (p(-6.0, -4.8), p(6.0, -4.8)),
                        (p(-6.0, 4.8), p(6.0, 4.8)),
                        (p(-6.0, -4.8), p(-6.0, 4.8)),
                        (p(6.0, -4.8), p(6.0, 4.8)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
                self.draw_seg(p(-6.0, -1.6), p(6.0, -1.6), st * 0.8, rgb, 0.85);
            }
            RowIcon::Settings => {
                self.draw_ring(center, 5.0 * s, st, rgb, 1.0);
                self.draw_circle(center, 2.0 * s, rgb, 1.0);
            }
            RowIcon::Refresh | RowIcon::Restart => {
                self.draw_ring(center, 5.2 * s, st, rgb, 0.95);
                self.draw_segs(
                    &[(p(2.6, -5.6), p(5.6, -2.8)), (p(5.6, -2.8), p(2.4, -2.2))],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Quit => {
                self.draw_segs(
                    &[
                        (p(-5.2, -5.2), p(-0.5, -5.2)),
                        (p(-5.2, 5.2), p(-0.5, 5.2)),
                        (p(-5.2, -5.2), p(-5.2, 5.2)),
                        (p(-1.5, 0.0), p(5.5, 0.0)),
                        (p(2.5, -3.0), p(5.5, 0.0)),
                        (p(2.5, 3.0), p(5.5, 0.0)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Download => {
                self.draw_segs(
                    &[
                        (p(0.0, -5.5), p(0.0, 2.5)),
                        (p(-3.2, -0.5), p(0.0, 2.8)),
                        (p(3.2, -0.5), p(0.0, 2.8)),
                        (p(-5.0, 5.4), p(5.0, 5.4)),
                    ],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Back => {
                self.draw_segs(
                    &[(p(2.5, -4.5), p(-2.5, 0.0)), (p(-2.5, 0.0), p(2.5, 4.5))],
                    st,
                    rgb,
                    1.0,
                );
            }
            RowIcon::Check => {
                self.draw_segs(
                    &[(p(-4.5, 0.5), p(-1.0, 4.0)), (p(-1.0, 4.0), p(5.0, -3.8))],
                    st * 1.1,
                    rgb,
                    1.0,
                );
            }
        }
    }

    fn draw_chevron_right(&mut self, center: (f32, f32), s: f32, rgb: (u8, u8, u8)) {
        let (cx, cy) = center;
        let st = (1.5 * s).max(1.2);
        self.draw_segs(
            &[
                ((cx - 2.0 * s, cy - 4.0 * s), (cx + 2.2 * s, cy)),
                ((cx + 2.2 * s, cy), (cx - 2.0 * s, cy + 4.0 * s)),
            ],
            st,
            rgb,
            0.85,
        );
    }
}

pub struct PanelDrawContext<'a> {
    pub model: &'a TrayPanelModel,
    pub layout: &'a PanelLayout,
    pub pal: Palette,
    pub hover: HoverTarget,
    pub scale: f32,
}

/// Rasterize all non-text visual chrome (background, logo medallion, status dot,
/// dividers, buttons, icon badges, vector icons, shortcut pills, and chevrons).
pub fn render_panel_chrome(buf: &mut [u8], w: i32, h: i32, ctx: &PanelDrawContext<'_>) {
    let pal = ctx.pal;
    let s = ctx.scale;

    for px in buf.chunks_exact_mut(4) {
        px[0] = pal.bg.2;
        px[1] = pal.bg.1;
        px[2] = pal.bg.0;
        px[3] = 255;
    }
    let mut canvas = DibCanvas { buf, w, h };

    let logo_center = ((PAD_X + 22.0) * s, (PAD_Y + 22.0) * s);
    canvas.draw_circle(logo_center, 21.5 * s, pal.logo_bg, 1.0);
    canvas.draw_ring(logo_center, 21.5 * s, 1.0 * s, pal.logo_rim, 1.0);
    canvas.blit_app_logo(logo_center, 28.0 * s);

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
        ((PAD_X + 58.0) * s, (PAD_Y + 35.5) * s),
        3.8 * s,
        status_rgb,
        1.0,
    );

    for div_y in &ctx.layout.dividers {
        let py = (*div_y * s).round() as i32;
        let x0 = (PAD_X * s).round() as i32;
        let x1 = (w - x0).max(x0);
        for x in x0..x1 {
            canvas.blend_px(x, py, pal.divider, 1.0);
        }
    }

    if let Some((bx, by, bw, bh)) = ctx.layout.back_rect {
        if ctx.hover == HoverTarget::Back {
            canvas.fill_rounded_rect(
                (bx * s, by * s, bw * s, bh * s),
                9.0 * s,
                pal.row_hover,
                1.0,
            );
        }
        canvas.draw_row_icon(
            ((bx + bw * 0.5) * s, (by + bh * 0.5) * s),
            s,
            RowIcon::Back,
            pal.text_primary,
        );
    }
    if let Some((rx, ry, rw, rh)) = ctx.layout.refresh_rect {
        if ctx.hover == HoverTarget::Refresh {
            canvas.fill_rounded_rect(
                (rx * s, ry * s, rw * s, rh * s),
                9.0 * s,
                pal.row_hover,
                1.0,
            );
        }
        canvas.draw_row_icon(
            ((rx + rw * 0.5) * s, (ry + rh * 0.5) * s),
            s * 0.9,
            RowIcon::Refresh,
            pal.text_secondary,
        );
    }

    for (idx, row) in ctx.layout.rows.iter().enumerate() {
        let is_hovered = row.enabled && ctx.hover == HoverTarget::Row(idx);
        let rx = row.x * s;
        let ry = row.y * s;
        let rw = row.w * s;
        let rh = row.h * s;
        let rad = 11.0 * s;

        let (bg_opt, icon_bg_opt, icon_fg) = match row.variant {
            RowVariant::Primary => (
                Some(if is_hovered {
                    (29, 78, 216)
                } else {
                    (37, 99, 235)
                }),
                Some((255, 255, 255)),
                (255, 255, 255),
            ),
            RowVariant::DangerPrimary => (
                Some(if is_hovered {
                    (185, 28, 28)
                } else {
                    (220, 38, 38)
                }),
                Some((255, 255, 255)),
                (255, 255, 255),
            ),
            RowVariant::Update => (
                Some(if is_hovered {
                    (37, 99, 235)
                } else {
                    (29, 78, 216)
                }),
                Some((255, 255, 255)),
                (255, 255, 255),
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
                if is_hovered {
                    if pal.dark {
                        (248, 113, 113)
                    } else {
                        (220, 38, 38)
                    }
                } else {
                    pal.icon_fg
                },
            ),
            RowVariant::Success => (
                Some(if pal.dark {
                    (20, 56, 42)
                } else {
                    (220, 252, 231)
                }),
                None,
                if pal.dark {
                    (52, 211, 153)
                } else {
                    (22, 163, 74)
                },
            ),
            RowVariant::Muted => (None, None, pal.text_muted),
            RowVariant::Normal => (
                if is_hovered {
                    Some(pal.row_hover)
                } else {
                    None
                },
                None,
                pal.icon_fg,
            ),
        };

        if let Some(bg) = bg_opt {
            canvas.fill_rounded_rect((rx, ry, rw, rh), rad, bg, 1.0);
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
        canvas.draw_row_icon((icon_cx, icon_cy), s * 0.92, row.icon, icon_fg);

        if row.trailing_chevron {
            canvas.draw_chevron_right((rx + rw - 14.0 * s, icon_cy), s, pal.text_secondary);
        }

        if !row.shortcut.is_empty() {
            let badge_w =
                ((row.shortcut.chars().count() as f32 * 6.4 + 14.0).clamp(38.0, 96.0)) * s;
            let badge_h = 20.0 * s;
            let bx = rx + rw - badge_w - 9.0 * s;
            let by = icon_cy - badge_h * 0.5;
            let is_colored = matches!(row.variant, RowVariant::Primary | RowVariant::DangerPrimary);
            canvas.fill_rounded_rect(
                (bx, by, badge_w, badge_h),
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
            recording_shortcut: "Ctrl+Win".to_string(),
            meeting_shortcut: String::new(),
            recent: vec![TrayPanelRecentItem {
                id: "t-1".to_string(),
                label: "Hallo Welt".to_string(),
            }],
            copied_id: None,
        }
    }

    #[test]
    fn main_layout_places_featured_live_action_and_quit_within_bounds() {
        let layout = build_layout(&sample_model(), TrayPanelView::Main);
        assert_eq!(layout.width, LOGICAL_WIDTH);
        assert!(layout.height > 420.0 && layout.height < 640.0);
        assert_eq!(layout.rows[0].action, "toggle_live");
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
    fn render_panel_chrome_produces_non_empty_pixels_for_light_and_dark() {
        let model = sample_model();
        let layout = build_layout(&model, TrayPanelView::Main);
        let w = layout.width.round() as i32;
        let h = layout.height.round() as i32;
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
            assert_eq!(buf[3], 255);
        }
    }
}
