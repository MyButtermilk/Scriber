//! Pure-Rust HiDPI pixel renderer for the native Win32 recording overlay pill.
//!
//! Classic bars, Energy wave, Blue flame and Blue Wave share a cached
//! backdrop and capsule mask. Drawing an animation frame never allocates, except
//! for each thread's first one. The visualizers blend eight pixels at a time.

#![cfg_attr(any(test, not(windows)), allow(dead_code))]

use crate::win32_overlay_lanes::{
    centers, flatten, over_row, paint_layers, round_up, unit, Column, Lanes, Layer, Strand, LANES,
    MAX_ROWS,
};
use std::cell::RefCell;
use std::f32::consts::{PI, TAU};

pub const LOGICAL_PILL_WIDTH: f32 = 244.0;
pub const LOGICAL_PILL_HEIGHT: f32 = 72.0;
pub const LOGICAL_BOTTOM_MARGIN: f32 = 12.0;
pub const DEFAULT_VISUALIZER_BAR_COUNT: usize = 45;
pub const MIN_VISUALIZER_BAR_COUNT: usize = 16;
pub const MAX_VISUALIZER_BAR_COUNT: usize = 128;

const OVERLAY_RMS_NOISE_FLOOR: f32 = 0.00003;
const OVERLAY_RMS_DISPLAY_SCALE: f32 = 90.0;
const OVERLAY_SETTLED_LEVEL: f32 = 0.002;
const STOP_RADIUS: f32 = 15.0;
const ENERGY_WAVE_FOCUS: f32 = 0.46;
const ENERGY_WAVE_STRAND_COUNT: usize = 9;
const BLUE_FLAME_STRAND_COUNT: usize = 16;
const MAX_SUBPIXEL_SAMPLES: usize = 2048;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum VisualizerStyle {
    #[default]
    Bars,
    EnergyWave,
    BlueWave,
    BlueFlame,
}

impl VisualizerStyle {
    pub fn parse(raw: &str) -> Self {
        Self::try_parse(raw).unwrap_or_default()
    }

    pub fn try_parse(raw: &str) -> Option<Self> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "bars" => Some(Self::Bars),
            "blue_wave" => Some(Self::BlueWave),
            "energy_wave" => Some(Self::EnergyWave),
            "blue_flame" => Some(Self::BlueFlame),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Bars => "bars",
            Self::EnergyWave => "energy_wave",
            Self::BlueWave => "blue_wave",
            Self::BlueFlame => "blue_flame",
        }
    }
}

pub fn clamp_bar_count(count: usize) -> usize {
    count.clamp(MIN_VISUALIZER_BAR_COUNT, MAX_VISUALIZER_BAR_COUNT)
}

/// Match `overlayVisualizerLevelFromRms` from `native-overlay-visualizer.ts`.
pub fn overlay_visualizer_level_from_rms(rms: f32) -> f32 {
    if !rms.is_finite() {
        return 0.0;
    }
    let level = rms.clamp(0.0, 1.0);
    if level <= OVERLAY_RMS_NOISE_FLOOR {
        return 0.0;
    }
    let target = ((level - OVERLAY_RMS_NOISE_FLOOR) * OVERLAY_RMS_DISPLAY_SCALE).powf(0.72);
    if target <= OVERLAY_SETTLED_LEVEL {
        0.0
    } else {
        target.min(1.0)
    }
}

/// Match `advanceVisualizerEnvelope` from `native-overlay-visualizer.ts`
/// (65 ms snappy attack, 380 ms smooth decay).
pub fn advance_visualizer_envelope(current: f32, target: f32, delta_ms: f32) -> f32 {
    let safe_current = if current.is_finite() {
        current.clamp(0.0, 1.0)
    } else {
        0.0
    };
    let safe_target = if target.is_finite() {
        target.clamp(0.0, 1.0)
    } else {
        0.0
    };
    let safe_delta = if delta_ms.is_finite() {
        delta_ms.clamp(0.0, 100.0)
    } else {
        16.67
    };
    let time_const = if safe_target > safe_current {
        65.0
    } else {
        380.0
    };
    let blend = 1.0 - (-safe_delta / time_const).exp();
    (safe_current + (safe_target - safe_current) * blend).clamp(0.0, 1.0)
}

/// Only localized, fixed copy may be drawn above other applications.
/// The level and the animation clock can change on every frame, the text cannot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum OverlayContent {
    #[default]
    Hidden,
    Recording,
    Stopping(&'static str),
    StopRetry(&'static str),
    Preparing(&'static str),
    Transcribing(&'static str),
    Error(&'static str),
}

impl OverlayContent {
    pub fn from_status(mode: &str, category: Option<&str>, locale: crate::UiLocale) -> Self {
        let local = |en, de| {
            if locale == crate::UiLocale::De {
                de
            } else {
                en
            }
        };
        match mode {
            "recording" => Self::Recording,
            "initializing" => Self::Preparing(local("Preparing…", "In Vorbereitung…")),
            "transcribing" => Self::Transcribing(local("Transcribing…", "Transkription läuft…")),
            "error" => Self::Error(match category.unwrap_or_default() {
                "transient_network" => local("No connection", "Keine Verbindung"),
                "transient_provider" => local("Service unavailable", "Dienst nicht verfügbar"),
                "auth_invalid" => local("Check API key", "API-Schlüssel prüfen"),
                "auth_expired" => local("Check plan or credits", "Abo/Guthaben prüfen"),
                "provider_limit" => local("Limit reached", "Limit erreicht"),
                "device_unavailable" => local("Check microphone", "Mikrofon prüfen"),
                "device_permission" => local("Mic access blocked", "Mikrofonzugriff blockiert"),
                "config_invalid" => local("Check settings", "Einstellungen prüfen"),
                "audio_invalid" => local("Check audio", "Audio prüfen"),
                _ => local("Dictation failed", "Diktat fehlgeschlagen"),
            }),
            _ => Self::Hidden,
        }
    }

    pub fn label(self) -> Option<&'static str> {
        match self {
            Self::Hidden | Self::Recording => None,
            Self::Preparing(label)
            | Self::Transcribing(label)
            | Self::Stopping(label)
            | Self::StopRetry(label)
            | Self::Error(label) => Some(label),
        }
    }

    pub fn can_stop(self) -> bool {
        matches!(self, Self::Recording | Self::StopRetry(_))
    }

    pub fn hit_stop(self, width: i32, height: i32, x: i32, y: i32) -> bool {
        match self {
            Self::Recording => {
                let g = PillGeometry::from_dims(width, height);
                let dx = x as f32 + 0.5 - g.emblem_center_x();
                let dy = y as f32 + 0.5 - g.cy;
                dx * dx + dy * dy <= (STOP_RADIUS * g.scale).powi(2)
            }
            // Retry replaces the visualizer with a full-width labeled action.
            Self::StopRetry(_) => point_inside_pill(width, height, x, y),
            _ => false,
        }
    }
}

/// A press belongs to the exact recording drawn under the pointer. Neither a
/// late HTTP reply nor a mouse-up over a successor may stop the next capture.
#[derive(Debug, Default, PartialEq, Eq, Clone, Copy)]
pub struct OverlayView {
    pub content: OverlayContent,
    pub owner: Option<uuid::Uuid>,
    german: bool,
    revision: u64,
}

impl OverlayView {
    pub fn sync(
        &mut self,
        content: OverlayContent,
        owner: Option<uuid::Uuid>,
        locale: crate::UiLocale,
    ) {
        // A repeated "recording" snapshot is not a stop acknowledgement.
        if content == OverlayContent::Recording
            && owner.is_some()
            && self.owner == owner
            && matches!(
                self.content,
                OverlayContent::Stopping(_) | OverlayContent::StopRetry(_)
            )
        {
            return;
        }
        self.revision = self.revision.wrapping_add(1);
        self.owner = owner;
        self.content = content;
        self.german = locale == crate::UiLocale::De;
    }

    pub fn begin_stop(&mut self, displayed: Self) -> Option<Self> {
        if *self != displayed || !self.content.can_stop() {
            return None;
        }
        self.revision = self.revision.wrapping_add(1);
        self.content = OverlayContent::Stopping(if self.german {
            "Wird beendet …"
        } else {
            "Stopping…"
        });
        Some(*self)
    }

    pub fn offer_retry(&mut self, pending: Self) -> bool {
        if *self != pending || !matches!(self.content, OverlayContent::Stopping(_)) {
            return false;
        }
        self.content = OverlayContent::StopRetry(if self.german {
            "Erneut stoppen"
        } else {
            "Try stopping again"
        });
        true
    }
}

/// Logical text bounds converted to physical pixels. Keep text and the
/// progress emblem disjoint, even on a fractional DPI desktop.
pub fn status_label_bounds(width: i32) -> [i32; 4] {
    let scale = width as f32 / LOGICAL_PILL_WIDTH;
    // The full-size retry circle ends at x=53, leaving a 3 px gutter.
    [56.0, 21.0, 220.0, 48.0].map(|v| (v * scale).round() as i32)
}

/// The overlay thread owns the animation state. Audio input only sets a target.
#[derive(Debug, Default)]
pub struct OverlayMotion {
    pub envelope: f32,
    pub hover: f32,
}

impl OverlayMotion {
    /// Return whether another animation frame is needed without fresh input.
    pub fn advance(
        &mut self,
        content: OverlayContent,
        level: f32,
        hovered: bool,
        reduced: bool,
        dt_ms: f32,
    ) -> bool {
        if content != OverlayContent::Recording {
            *self = Self::default();
            return !reduced
                && matches!(
                    content,
                    OverlayContent::Preparing(_)
                        | OverlayContent::Transcribing(_)
                        | OverlayContent::Stopping(_)
                );
        }
        let target_hover = if hovered { 1.0_f32 } else { 0.0 };
        if reduced {
            self.hover = target_hover;
            self.envelope = level;
            return false;
        }
        self.envelope = advance_visualizer_envelope(self.envelope, level, dt_ms);
        if level == 0.0 && self.envelope <= OVERLAY_SETTLED_LEVEL {
            self.envelope = 0.0;
        }
        let step = (dt_ms / 110.0).clamp(0.0, 1.0);
        self.hover = if hovered {
            (self.hover + step).min(1.0)
        } else {
            (self.hover - step).max(0.0)
        };
        level > 0.0 || self.envelope > 0.0 || self.hover != target_hover
    }
}

#[derive(Debug, Clone, Copy)]
pub struct RenderFrameParams {
    pub content: OverlayContent,
    pub style: VisualizerStyle,
    pub bar_count: usize,
    pub phase: f32,
    pub envelope: f32,
    /// `0.0` when not hovered (no stop button), smoothly animating to `1.0` on hover.
    pub stop_hover_alpha: f32,
}

#[derive(Clone, Copy)]
struct PillGeometry {
    scale: f32,
    pill_w: f32,
    pill_h: f32,
    cx: f32,
    cy: f32,
    half_w: f32,
    half_h: f32,
    radius: f32,
    pill_left: f32,
    pill_top: f32,
}

impl PillGeometry {
    fn from_dims(width: i32, height: i32) -> Self {
        let w = width as f32;
        let h = height as f32;
        let scale = (w / LOGICAL_PILL_WIDTH).clamp(0.75, 3.5);
        let pad_x = 16.0_f32 * scale;
        let pad_y = 14.0_f32 * scale;
        let pill_w = (w - pad_x * 2.0).max(40.0 * scale);
        let pill_h = (h - pad_y * 2.0).max(24.0 * scale);
        let cx = w * 0.5;
        let cy = h * 0.5 - 1.5 * scale;
        let half_w = pill_w * 0.5;
        let half_h = pill_h * 0.5;
        Self {
            scale,
            pill_w,
            pill_h,
            cx,
            cy,
            half_w,
            half_h,
            radius: half_h,
            pill_left: cx - half_w,
            pill_top: cy - half_h,
        }
    }

    fn emblem_center_x(&self) -> f32 {
        self.pill_left + self.radius
    }

    /// Keep a full-width trace until the stop control is shown. Fade the
    /// signal at its edge without moving the peaks under the mouse pointer.
    fn signal_alpha(&self, x: f32, hover: f32) -> f32 {
        let local_x = (x - self.pill_left) / self.scale;
        1.0 - hover * ((57.0 - local_x) / 18.0).clamp(0.0, 1.0)
    }

    #[inline]
    fn capsule_coverage(&self, px: f32, py: f32) -> f32 {
        let sdf = fast_sdf_rounded_box(
            px,
            py,
            self.cx,
            self.cy,
            self.half_w,
            self.half_h,
            self.radius,
        );
        (0.5 - sdf).clamp(0.0, 1.0)
    }
}

/// Returns true if client-area coordinates `(x, y)` lie inside the visible rounded pill.
pub fn point_inside_pill(width: i32, height: i32, x: i32, y: i32) -> bool {
    let g = PillGeometry::from_dims(width, height);
    let sdf = fast_sdf_rounded_box(
        x as f32 + 0.5,
        y as f32 + 0.5,
        g.cx,
        g.cy,
        g.half_w,
        g.half_h,
        g.radius,
    );
    sdf <= 0.0
}

/// Precompute a 1-byte-per-pixel anti-aliased capsule interior mask (`0..=255`)
/// so dynamic frames clip glowing filaments with a single array lookup instead
/// of per-pixel SDF square roots.
pub fn build_capsule_mask(width: i32, height: i32) -> Vec<u8> {
    let g = PillGeometry::from_dims(width, height);
    let mut mask = vec![0u8; (width as usize) * (height as usize)];
    for y in 0..height {
        let py = y as f32 + 0.5;
        let row = (y as usize) * (width as usize);
        for x in 0..width {
            let px = x as f32 + 0.5;
            let cov = g.capsule_coverage(px, py);
            mask[row + x as usize] = (cov * 255.0).round().clamp(0.0, 255.0) as u8;
        }
    }
    mask
}

#[inline]
fn fast_sdf_rounded_box(
    px: f32,
    py: f32,
    cx: f32,
    cy: f32,
    half_w: f32,
    half_h: f32,
    radius: f32,
) -> f32 {
    let dx = (px - cx).abs() - (half_w - radius);
    let dy = (py - cy).abs() - (half_h - radius);
    let ox = dx.max(0.0);
    let oy = dy.max(0.0);
    let outside = if ox > 0.0 && oy > 0.0 {
        (ox * ox + oy * oy).sqrt()
    } else {
        ox + oy
    };
    outside + dx.max(dy).min(0.0) - radius
}

#[inline]
fn lerp_f32(a: f32, b: f32, t: f32) -> f32 {
    a + (b - a) * t
}

#[inline]
fn smoothstep(start: f32, end: f32, value: f32) -> f32 {
    let normalized = ((value - start) / (end - start).max(0.0001)).clamp(0.0, 1.0);
    normalized * normalized * (3.0 - 2.0 * normalized)
}

#[inline]
fn blend_over_premul(buf: &mut [u8], offset: usize, sr: f32, sg: f32, sb: f32, sa: f32) {
    if sa <= 0.001 {
        return;
    }
    let sa = sa.clamp(0.0, 1.0);
    let inv = 1.0 - sa;
    let db = buf[offset] as f32;
    let dg = buf[offset + 1] as f32;
    let dr = buf[offset + 2] as f32;
    let da = buf[offset + 3] as f32 / 255.0;
    let out_a = (sa + da * inv).clamp(0.0, 1.0);
    buf[offset] = (sb * sa + db * inv).clamp(0.0, 255.0) as u8;
    buf[offset + 1] = (sg * sa + dg * inv).clamp(0.0, 255.0) as u8;
    buf[offset + 2] = (sr * sa + dr * inv).clamp(0.0, 255.0) as u8;
    buf[offset + 3] = (out_a * 255.0).clamp(0.0, 255.0) as u8;
}

/// Additive ("lighter") blend bounded by the existing capsule pixel opacity so
/// glowing filaments stay strictly inside the anti-aliased rounded pill corners.
#[inline]
fn blend_add_premul(buf: &mut [u8], offset: usize, sr: f32, sg: f32, sb: f32, sa: f32) {
    if sa <= 0.001 {
        return;
    }
    let dst_a = buf[offset + 3] as f32 / 255.0;
    if dst_a <= 0.001 {
        return;
    }
    let eff = sa.clamp(0.0, 1.0) * dst_a;
    buf[offset] = (buf[offset] as f32 + sb * eff).clamp(0.0, 255.0) as u8;
    buf[offset + 1] = (buf[offset + 1] as f32 + sg * eff).clamp(0.0, 255.0) as u8;
    buf[offset + 2] = (buf[offset + 2] as f32 + sr * eff).clamp(0.0, 255.0) as u8;
}

#[inline]
fn mask_at(mask: &[u8], width: i32, x: i32, y: i32) -> f32 {
    mask[(y as usize) * (width as usize) + (x as usize)] as f32 * (1.0 / 255.0)
}

type Rgb = [f32; 3];

/// Match the sRGB hex values in the WebView palette.
#[inline]
fn rgb(hex: u32) -> Rgb {
    let [_, r, g, b] = hex.to_be_bytes();
    [r as f32, g as f32, b as f32]
}

#[inline]
fn mix(left: Rgb, right: Rgb, t: f32) -> Rgb {
    std::array::from_fn(|i| lerp_f32(left[i], right[i], t))
}

#[inline]
fn gradient(x: f32, middle: f32, start: Rgb, center: Rgb, end: Rgb) -> Rgb {
    if x < middle {
        mix(start, center, x / middle)
    } else {
        mix(center, end, (x - middle) / (1.0 - middle))
    }
}

fn pill_color(style: VisualizerStyle, x: f32, y: f32) -> Rgb {
    match style {
        VisualizerStyle::Bars => mix(rgb(0x101e2d), rgb(0x233344), 1.0 - (x - 0.5).abs() * 2.0),
        VisualizerStyle::BlueWave => {
            let gx = (x - 0.59) / 0.53;
            let gy = (y - 0.50) / 0.82;
            let radius = (gx * gx + gy * gy).sqrt().min(1.0);
            let base = gradient(radius, 0.65, rgb(0x072949), rgb(0x041c32), rgb(0x051321));
            let sky = 0.15 * (1.0 - y / 0.38).max(0.0);
            let shade = 0.33 * ((y - 0.81) / 0.19).max(0.0);
            mix(mix(base, rgb(0x88c8fa), sky), rgb(0x020b15), shade)
        }
        VisualizerStyle::EnergyWave => {
            let base = if x < 0.28 {
                mix([7., 19., 31.], [10., 28., 45.], x / 0.28)
            } else if x < 0.62 {
                mix([10., 28., 45.], [13., 38., 59.], (x - 0.28) / 0.34)
            } else {
                mix([13., 38., 59.], [7., 21., 34.], (x - 0.62) / 0.38)
            };
            let gx = (x - 0.66) / 0.36;
            let gy = (y - 0.50) / 0.88;
            let glow = (1.0 - (gx * gx + gy * gy).sqrt()).max(0.0);
            mix(base, [40., 91., 132.], glow * glow * 0.56)
        }
        VisualizerStyle::BlueFlame => gradient(
            x * 0.92 + y * 0.08,
            0.58,
            [4., 12., 24.],
            [8., 26., 48.],
            [6., 16., 33.],
        ),
    }
}

/// Pre-render the static pill backdrop (drop shadow, style-matched gradient,
/// and 1px specular rim) for a given style or error state.
pub fn render_pill_background_for_style(
    buf: &mut [u8],
    width: i32,
    height: i32,
    style: VisualizerStyle,
    content: OverlayContent,
) {
    let g = PillGeometry::from_dims(width, height);
    let is_error = matches!(content, OverlayContent::Error(_));
    let shadow_max = 15.0 * g.scale;
    let shadow_blur = 13.0 * g.scale;
    let shadow_offset_y = 4.0 * g.scale;
    let rim_width = (0.9 * g.scale).max(1.0);

    for y in 0..height {
        let py = y as f32 + 0.5;
        let norm_y = ((py - g.pill_top) / g.pill_h).clamp(0.0, 1.0);
        for x in 0..width {
            let px = x as f32 + 0.5;
            let sdf = fast_sdf_rounded_box(px, py, g.cx, g.cy, g.half_w, g.half_h, g.radius);

            let mut out_r = 0.0_f32;
            let mut out_g = 0.0_f32;
            let mut out_b = 0.0_f32;
            let mut out_a = 0.0_f32;

            if sdf > -g.scale && sdf < shadow_max {
                let s1 = fast_sdf_rounded_box(
                    px,
                    py,
                    g.cx,
                    g.cy + shadow_offset_y,
                    g.half_w - g.scale,
                    g.half_h - g.scale,
                    g.radius - g.scale,
                );
                if s1 < shadow_blur {
                    let t = (1.0 - (s1.max(0.0) / shadow_blur)).clamp(0.0, 1.0);
                    out_a = t * t * 0.36;
                    out_r = 7.0;
                    out_g = 19.0;
                    out_b = 31.0;
                }
            }

            let fill_cov = (0.5 - sdf).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                let norm_x = ((px - g.pill_left) / g.pill_w).clamp(0.0, 1.0);
                let base = if is_error {
                    gradient(
                        norm_x,
                        0.5,
                        [42., 10., 14.],
                        [59., 13., 20.],
                        [38., 8., 12.],
                    )
                } else {
                    pill_color(style, norm_x, norm_y)
                };
                let rim =
                    (1.0 - ((sdf + 0.75 * rim_width).abs() / rim_width)).clamp(0.0, 1.0) * fill_cov;
                let [bg_r, bg_g, bg_b] = if is_error {
                    mix(base, [248., 113., 113.], 0.38 * rim)
                } else if style == VisualizerStyle::BlueWave {
                    let glass = mix(base, rgb(0x75b8ed), 0.15 * rim);
                    let top = (1.0 - 4.0 * norm_y).max(0.0);
                    let bottom = (4.0 * norm_y - 3.0).max(0.0);
                    mix(glass, rgb(0xc3e2ff), (0.22 * top + 0.10 * bottom) * rim)
                } else {
                    mix(base, [255.; 3], (0.18 - 0.09 * norm_y) * rim)
                };

                let body_a = fill_cov;
                let inv = 1.0 - body_a;
                let final_a = (body_a + out_a * inv).clamp(0.0, 1.0);
                let premul_r = bg_r * body_a + out_r * out_a * inv;
                let premul_g = bg_g * body_a + out_g * out_a * inv;
                let premul_b = bg_b * body_a + out_b * out_a * inv;
                let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                buf[offset] = premul_b.clamp(0.0, 255.0) as u8;
                buf[offset + 1] = premul_g.clamp(0.0, 255.0) as u8;
                buf[offset + 2] = premul_r.clamp(0.0, 255.0) as u8;
                buf[offset + 3] = (final_a * 255.0).clamp(0.0, 255.0) as u8;
            } else {
                let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                let a = out_a.clamp(0.0, 1.0);
                buf[offset] = (out_b * a).clamp(0.0, 255.0) as u8;
                buf[offset + 1] = (out_g * a).clamp(0.0, 255.0) as u8;
                buf[offset + 2] = (out_r * a).clamp(0.0, 255.0) as u8;
                buf[offset + 3] = (a * 255.0).clamp(0.0, 255.0) as u8;
            }
        }
    }
}

#[inline]
fn energy_wave_y_at(
    progress: f32,
    plot_h: f32,
    energy: f32,
    wave_phase: f32,
    strand_offset: f32,
) -> f32 {
    let strand_phase = strand_offset * 0.78;
    let mut y = plot_h * 0.5;
    if progress <= ENERGY_WAVE_FOCUS {
        let approach = progress / ENERGY_WAVE_FOCUS;
        let entrance = smoothstep(0.0, 0.10, approach);
        let convergence = 1.0 - smoothstep(0.70, 1.0, approach);
        let carrier = (approach * TAU * (2.15 + energy * 0.55) - wave_phase
            + strand_phase * (1.0 - approach * 0.65))
            .sin();
        let amplitude = (0.7 + energy * plot_h * 0.17) * entrance * convergence;
        let helix_spread =
            strand_offset * (PI * approach).sin().max(0.0).powf(1.25) * energy * plot_h * 0.045;
        y += carrier * amplitude + helix_spread;
    } else {
        let release = (progress - ENERGY_WAVE_FOCUS) / (1.0 - ENERGY_WAVE_FOCUS);
        let spread = (PI * release).sin().max(0.0).powf(1.3);
        let fan = strand_offset * spread * (0.8 + energy * plot_h * 0.34);
        let ripple = (release * TAU * (1.15 + energy * 0.30) - wave_phase * 0.55 + strand_phase)
            .sin()
            * spread
            * (0.28 + energy * 0.90);
        y += fan + ripple;
    }
    y
}

#[inline]
fn energy_wave_strand_visibility(strand_index: usize, energy: f32) -> f32 {
    let center = (ENERGY_WAVE_STRAND_COUNT - 1) as f32 * 0.5;
    let distance = ((strand_index as f32) - center).abs() / center;
    if distance < 0.21 {
        return 1.0;
    }
    let activation = (distance * 0.62 - 0.08).max(0.0);
    0.035 + ((energy.clamp(0.0, 1.0) - activation) / 0.22).clamp(0.0, 1.0) * 0.965
}

#[inline]
fn energy_wave_color(progress: f32) -> (f32, f32, f32, f32) {
    let p = progress.clamp(0.0, 1.0);
    if p < 0.34 {
        let t = p / 0.34;
        (
            lerp_f32(225.0, 246.0, t),
            lerp_f32(179.0, 207.0, t),
            lerp_f32(105.0, 140.0, t),
            lerp_f32(0.82, 1.0, t),
        )
    } else if p < ENERGY_WAVE_FOCUS {
        let t = (p - 0.34) / (ENERGY_WAVE_FOCUS - 0.34);
        (
            lerp_f32(246.0, 255.0, t),
            lerp_f32(207.0, 243.0, t),
            lerp_f32(140.0, 220.0, t),
            1.0,
        )
    } else if p < 0.72 {
        let t = (p - ENERGY_WAVE_FOCUS) / (0.72 - ENERGY_WAVE_FOCUS);
        (
            lerp_f32(255.0, 223.0, t),
            lerp_f32(243.0, 189.0, t),
            lerp_f32(220.0, 131.0, t),
            1.0,
        )
    } else {
        let t = (p - 0.72) / 0.28;
        (
            lerp_f32(223.0, 195.0, t),
            lerp_f32(189.0, 207.0, t),
            lerp_f32(131.0, 205.0, t),
            lerp_f32(1.0, 0.46, t),
        )
    }
}

/// The lines of one frame, two samples for each pixel column. Each drawing
/// thread keeps one, since clearing it would cost more than a thin line.
struct Scratch {
    column: Column,
    heights: Vec<[f32; MAX_SUBPIXEL_SAMPLES]>,
    flat: Vec<[f32; MAX_SUBPIXEL_SAMPLES]>,
}

thread_local! {
    static SCRATCH: RefCell<Scratch> = RefCell::new(Scratch {
        column: Column::new(),
        heights: vec![[0.0; MAX_SUBPIXEL_SAMPLES]; BLUE_FLAME_STRAND_COUNT],
        flat: vec![[0.0; MAX_SUBPIXEL_SAMPLES]; BLUE_FLAME_STRAND_COUNT],
    });
}

/// How one line looks along its whole length.
#[derive(Clone, Copy)]
struct Pen {
    halo_radius: f32,
    core_edge: f32,
    halo_alpha: f32,
    core_alpha: f32,
    additive_core: bool,
}

/// Draw all lines, one pixel column at a time and in the order of `pens`.
/// `colors` gives the halo, the core and the opacity of a line in a column.
#[inline(always)]
#[allow(clippy::too_many_arguments)]
fn draw_strands<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    (width, height): (usize, usize),
    first_column: usize,
    signals: &[f32],
    pens: &[Option<Pen>],
    scratch: &mut Scratch,
    colors: impl Fn(usize, usize) -> (Rgb, Rgb, f32),
) {
    let samples = signals.len() * 2;
    let height = height.min(MAX_ROWS);
    for (i, _) in pens.iter().enumerate().filter(|(_, pen)| pen.is_some()) {
        flatten::<L>(&scratch.heights[i][..samples], &mut scratch.flat[i]);
    }
    for (index, &signal) in signals.iter().enumerate() {
        if signal == 0.0 {
            continue;
        }
        let x = first_column + index;
        let sample = index * 2;
        let mut spans = [(0, 0); BLUE_FLAME_STRAND_COUNT];
        let mut rows = height..0;
        for (i, pen) in pens.iter().enumerate() {
            let Some(pen) = pen else { continue };
            let ys = &scratch.heights[i];
            let (y0, y1) = (ys[sample], ys[sample + 1]);
            let margin = round_up(pen.halo_radius + 1.5);
            let from = (y0.min(y1).max(0.0) as usize).saturating_sub(margin);
            let to = (round_up(y0.max(y1)) + margin + 1).min(height);
            spans[i] = (from, to);
            rows = rows.start.min(from)..rows.end.max(to);
        }
        if rows.is_empty() {
            continue;
        }
        let column = &mut scratch.column;
        column.load::<L>(buf, mask, width, x, rows.clone());
        for (i, pen) in pens.iter().enumerate() {
            let Some(pen) = pen else { continue };
            let (halo, core, opacity) = colors(index, i);
            let (ys, flat) = (&scratch.heights[i], &scratch.flat[i]);
            let strand = Strand {
                y: [ys[sample], ys[sample + 1]],
                flat: [flat[sample], flat[sample + 1]],
                halo_radius: pen.halo_radius,
                inv_halo_radius: 1.0 / pen.halo_radius,
                core_edge: pen.core_edge,
                halo: (halo, pen.halo_alpha * opacity * signal),
                core: (core, pen.core_alpha * opacity * signal),
                signal,
                additive_core: pen.additive_core,
            };
            column.strand::<L>(&strand, spans[i].0..spans[i].1);
        }
        column.save::<L>(buf, width, x, rows);
    }
}

#[inline(always)]
fn render_energy_wave_field<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
    scratch: &mut Scratch,
) {
    let energy = frame.envelope.max(0.08);
    let wave_phase = frame.phase * 8.2;

    let plot_h = g.pill_h * 0.72;
    let plot_y = g.cy - plot_h * 0.5;
    let x0 = (g.pill_left.floor() as i32).max(0);
    let x1 = ((g.pill_left + g.pill_w).ceil() as i32).min(width - 1);
    let col_count = ((x1 - x0 + 1).max(0) as usize).min(MAX_SUBPIXEL_SAMPLES / 2);
    if col_count == 0 {
        return;
    }
    let total_sub = col_count * 2;
    let mut base_amp = [0.0_f32; MAX_SUBPIXEL_SAMPLES];
    let mut base_spread = [0.0_f32; MAX_SUBPIXEL_SAMPLES];
    let mut col_signal = [0.0_f32; MAX_SUBPIXEL_SAMPLES / 2];
    let mut col_rgba = [(0.0_f32, 0.0_f32, 0.0_f32, 0.0_f32); MAX_SUBPIXEL_SAMPLES / 2];

    // Match MicrophoneEnergyField: crisp 1-physical-pixel core (unscaled!) + soft golden halo
    let halo_r = 1.65 * g.scale;
    let core_edge = 0.36_f32 + 0.55;
    let inv_w = 1.0 / g.pill_w.max(1.0);
    let center_strand = (ENERGY_WAVE_STRAND_COUNT - 1) as f32 * 0.5;

    // Precompute strand-independent spatial envelopes once for all 9 strands.
    let mut interior_start = total_sub;
    let mut interior_end = 0usize;
    let mut focus_split = total_sub;
    for i in 0..total_sub {
        let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
        let raw_p = (px - g.pill_left) * inv_w;
        if raw_p > 0.0 && raw_p < 1.0 {
            if interior_start == total_sub {
                interior_start = i;
            }
            interior_end = i + 1;
        }
        let p = raw_p.clamp(0.0, 1.0);
        if p <= ENERGY_WAVE_FOCUS {
            let approach = p / ENERGY_WAVE_FOCUS;
            let entrance = smoothstep(0.0, 0.10, approach);
            let convergence = 1.0 - smoothstep(0.70, 1.0, approach);
            base_amp[i] = entrance * convergence;
            base_spread[i] = (PI * approach).sin().max(0.0).powf(1.25);
        } else {
            if focus_split == total_sub {
                focus_split = i;
            }
            let release = (p - ENERGY_WAVE_FOCUS) / (1.0 - ENERGY_WAVE_FOCUS);
            base_spread[i] = (PI * release).sin().max(0.0).powf(1.3);
        }
    }
    for col in 0..col_count {
        let px = (x0 + col as i32) as f32 + 0.5;
        let sig = g.signal_alpha(px, frame.stop_hover_alpha);
        col_signal[col] = sig;
        if sig > 0.0 {
            let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
            col_rgba[col] = energy_wave_color(p);
        }
    }

    let mid_y = plot_y + plot_h * 0.5;
    let amp_scale = 0.7 + energy * plot_h * 0.17;
    let helix_scale_base = energy * plot_h * 0.045;
    let fan_scale_base = 0.8 + energy * plot_h * 0.34;
    let ripple_amp = 0.28 + energy * 0.90;
    let dp_f64 = 0.5_f64 * (inv_w as f64);
    let approach_step_f64 = dp_f64 / (ENERGY_WAVE_FOCUS as f64);
    let release_step_f64 = dp_f64 / ((1.0 - ENERGY_WAVE_FOCUS) as f64);
    let approach_freq_f64 = (TAU as f64) * (2.15 + (energy as f64) * 0.55);
    let release_freq_f64 = (TAU as f64) * (1.15 + (energy as f64) * 0.30);

    let mut pens = [None; ENERGY_WAVE_STRAND_COUNT];
    for (strand, pen) in pens.iter_mut().enumerate() {
        let visibility = energy_wave_strand_visibility(strand, energy);
        if visibility <= 0.01 {
            continue;
        }
        let ys = &mut scratch.heights[strand];
        let strand_offset = (strand as f32 - center_strand) / center_strand;
        let strand_phase = strand_offset * 0.78;
        let is_core = strand == ENERGY_WAVE_STRAND_COUNT / 2;
        let halo_base_a = visibility * 0.085 * (0.44 + energy * 0.56);
        let core_base_a =
            visibility * 0.88 * (0.50 + energy * 0.50) * if is_core { 1.0 } else { 0.92 };
        let helix_scale = strand_offset * helix_scale_base;
        let fan_scale = strand_offset * fan_scale_base;

        // Exact boundary subpixels (where p is clamped to 0.0 or 1.0).
        if interior_start < interior_end {
            for (i, y_out) in ys.iter_mut().enumerate().take(interior_start) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = plot_y + energy_wave_y_at(p, plot_h, energy, wave_phase, strand_offset);
            }
            for (i, y_out) in ys.iter_mut().enumerate().take(total_sub).skip(interior_end) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = plot_y + energy_wave_y_at(p, plot_h, energy, wave_phase, strand_offset);
            }
        } else {
            for (i, y_out) in ys.iter_mut().enumerate().take(total_sub) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = plot_y + energy_wave_y_at(p, plot_h, energy, wave_phase, strand_offset);
            }
        }

        // Unclamped approaching segment: constant-step linear phase rotation in f64.
        let app_start = interior_start;
        let app_end = focus_split.min(interior_end);
        if app_start < app_end {
            let px0 = x0 as f32 + (app_start as f32) * 0.5 + 0.25;
            let p0 = ((px0 - g.pill_left) * inv_w) as f64;
            let a0 = p0 / (ENERGY_WAVE_FOCUS as f64);
            let sp = strand_phase as f64;
            let angle0 = a0 * approach_freq_f64 - (wave_phase as f64) + sp * (1.0 - a0 * 0.65);
            let delta = approach_step_f64 * (approach_freq_f64 - sp * 0.65);
            let (mut s, mut c) = angle0.sin_cos();
            let (sd, cd) = delta.sin_cos();
            for i in app_start..app_end {
                ys[i] =
                    mid_y + (s as f32) * (amp_scale * base_amp[i]) + helix_scale * base_spread[i];
                let ns = s * cd + c * sd;
                c = c * cd - s * sd;
                s = ns;
            }
        }

        // Unclamped release segment: constant-step linear phase rotation in f64.
        let rel_start = focus_split.max(interior_start);
        let rel_end = interior_end;
        if rel_start < rel_end {
            let px0 = x0 as f32 + (rel_start as f32) * 0.5 + 0.25;
            let p0 = ((px0 - g.pill_left) * inv_w) as f64;
            let r0 = (p0 - (ENERGY_WAVE_FOCUS as f64)) / ((1.0 - ENERGY_WAVE_FOCUS) as f64);
            let angle0 = r0 * release_freq_f64 - (wave_phase as f64) * 0.55 + (strand_phase as f64);
            let delta = release_step_f64 * release_freq_f64;
            let (mut s, mut c) = angle0.sin_cos();
            let (sd, cd) = delta.sin_cos();
            for i in rel_start..rel_end {
                let sp = base_spread[i];
                ys[i] = mid_y + sp * (fan_scale + (s as f32) * ripple_amp);
                let ns = s * cd + c * sd;
                c = c * cd - s * sd;
                s = ns;
            }
        }

        *pen = Some(Pen {
            halo_radius: halo_r,
            core_edge,
            halo_alpha: halo_base_a,
            core_alpha: core_base_a,
            additive_core: false,
        });
    }
    draw_strands::<L>(
        buf,
        mask,
        (width as usize, height as usize),
        x0 as usize,
        &col_signal[..col_count],
        &pens,
        scratch,
        |column, _| {
            let (r, g, b, opacity) = col_rgba[column];
            ([r, g, b], [r, g, b], opacity)
        },
    );

    // Golden additive focal-node glow at ENERGY_WAVE_FOCUS
    let focus_x = g.pill_left + g.pill_w * ENERGY_WAVE_FOCUS;
    let focus_y = g.cy;
    let focus_r = 5.8 * g.scale;
    let focus_a = 0.22 + energy * 0.36;
    let fx0 = ((focus_x - focus_r).floor() as i32).max(0);
    let fx1 = ((focus_x + focus_r).ceil() as i32).min(width - 1);
    let fy0 = ((focus_y - focus_r).floor() as i32).max(0);
    let fy1 = ((focus_y + focus_r).ceil() as i32).min(height - 1);
    for y in fy0..=fy1 {
        let py = y as f32 + 0.5;
        let dy = py - focus_y;
        for x in fx0..=fx1 {
            let m = mask_at(mask, width, x, y);
            if m <= 0.002 {
                continue;
            }
            let px = x as f32 + 0.5;
            let dx = px - focus_x;
            let d = (dx * dx + dy * dy).sqrt();
            if d >= focus_r {
                continue;
            }
            let norm = d / focus_r;
            let (fr, fg, fb, fa) = if norm < 0.28 {
                let t = norm / 0.28;
                (
                    lerp_f32(255.0, 246.0, t),
                    lerp_f32(246.0, 207.0, t),
                    lerp_f32(225.0, 140.0, t),
                    lerp_f32(0.92, 0.32, t),
                )
            } else {
                let t = (norm - 0.28) / 0.72;
                (246.0, 207.0, 140.0, 0.32 * (1.0 - t) * (1.0 - t))
            };
            let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
            blend_add_premul(buf, offset, fr, fg, fb, fa * focus_a * m);
        }
    }
}

#[inline]
fn blue_flame_y_at(progress: f32, pill_h: f32, energy: f32, flame_phase: f32, depth: f32) -> f32 {
    let drift = flame_phase + depth * 1.65;
    let plume =
        (progress * 8.3 - drift).sin() * 0.48 + (progress * 17.7 + drift * 0.64).sin() * 0.24;
    let turbulence = (progress * 34.1 - drift * 1.23 + plume * 2.3).sin() * 0.13;
    let filament = (progress * 57.9 + drift * 0.71 + depth * 3.4).sin() * 0.05;
    let spread = (depth - 0.5) * (0.34 + (progress * 11.2 - drift * 0.4).sin() * 0.14);
    let crest_s = (PI * (progress * 0.85 + 0.08)).sin();
    let crest = 0.6 + 0.4 * crest_s * crest_s;
    let displacement = (plume + turbulence + filament + spread) * energy * pill_h * 0.43 * crest;
    (pill_h * 0.5 + displacement).clamp(1.5, (pill_h - 1.5).max(1.5))
}

#[inline]
fn blue_flame_blue_color(progress: f32) -> (f32, f32, f32) {
    let p = progress.clamp(0.0, 1.0);
    if p < 0.46 {
        let t = p / 0.46;
        (
            lerp_f32(38.0, 81.0, t),
            lerp_f32(124.0, 157.0, t),
            lerp_f32(255.0, 255.0, t),
        )
    } else {
        let t = (p - 0.46) / 0.54;
        (
            lerp_f32(81.0, 24.0, t),
            lerp_f32(157.0, 92.0, t),
            lerp_f32(255.0, 234.0, t),
        )
    }
}

#[inline]
fn blue_flame_cyan_color(progress: f32) -> (f32, f32, f32) {
    let p = progress.clamp(0.0, 1.0);
    if p < 0.56 {
        let t = p / 0.56;
        (
            lerp_f32(64.0, 181.0, t),
            lerp_f32(168.0, 250.0, t),
            lerp_f32(255.0, 255.0, t),
        )
    } else {
        let t = (p - 0.56) / 0.44;
        (
            lerp_f32(181.0, 50.0, t),
            lerp_f32(250.0, 199.0, t),
            lerp_f32(255.0, 236.0, t),
        )
    }
}

#[inline(always)]
fn render_blue_flame_field<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
    scratch: &mut Scratch,
) {
    let energy = frame.envelope.max(0.12);
    let flame_phase = frame.phase * 1.8;

    let x0 = (g.pill_left.floor() as i32).max(0);
    let x1 = ((g.pill_left + g.pill_w).ceil() as i32).min(width - 1);
    let col_count = ((x1 - x0 + 1).max(0) as usize).min(MAX_SUBPIXEL_SAMPLES / 2);
    if col_count == 0 {
        return;
    }
    let total_sub = col_count * 2;
    let mut crest_scale = [0.0_f32; MAX_SUBPIXEL_SAMPLES];
    let mut col_signal = [0.0_f32; MAX_SUBPIXEL_SAMPLES / 2];
    let mut col_blue = [(0.0_f32, 0.0_f32, 0.0_f32); MAX_SUBPIXEL_SAMPLES / 2];
    let mut col_cyan = [(0.0_f32, 0.0_f32, 0.0_f32); MAX_SUBPIXEL_SAMPLES / 2];
    let inv_w = 1.0 / g.pill_w.max(1.0);

    // Precompute strand-independent spatial envelope and column colors once for all 16 strands.
    let mut interior_start = total_sub;
    let mut interior_end = 0usize;
    let disp_scale = energy * g.pill_h * 0.43;
    for (i, cs_out) in crest_scale.iter_mut().enumerate().take(total_sub) {
        let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
        let raw_p = (px - g.pill_left) * inv_w;
        if raw_p > 0.0 && raw_p < 1.0 {
            if interior_start == total_sub {
                interior_start = i;
            }
            interior_end = i + 1;
        }
        let p = raw_p.clamp(0.0, 1.0);
        let crest_s = (PI * (p * 0.85 + 0.08)).sin();
        *cs_out = disp_scale * (0.6 + 0.4 * crest_s * crest_s);
    }
    for col in 0..col_count {
        let px = (x0 + col as i32) as f32 + 0.5;
        let sig = g.signal_alpha(px, frame.stop_hover_alpha);
        col_signal[col] = sig;
        if sig > 0.0 {
            let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
            col_blue[col] = blue_flame_blue_color(p);
            col_cyan[col] = blue_flame_cyan_color(p);
        }
    }

    let dp_f64 = 0.5_f64 * (inv_w as f64);
    let (sd83, cd83) = (dp_f64 * 8.3).sin_cos();
    let (sd177, cd177) = (dp_f64 * 17.7).sin_cos();
    let (sd579, cd579) = (dp_f64 * 57.9).sin_cos();
    let (sd112, cd112) = (dp_f64 * 11.2).sin_cos();
    let half_pill_h = g.pill_h * 0.5;
    let max_local_y = (g.pill_h - 1.5).max(1.5);

    let mut pens = [None; BLUE_FLAME_STRAND_COUNT];
    for (strand, pen) in pens.iter_mut().enumerate() {
        let ys = &mut scratch.heights[strand];
        let depth = strand as f32 / (BLUE_FLAME_STRAND_COUNT - 1) as f32;
        let is_cyan = strand % 3 == 0;
        // Crisp 1-physical-pixel retina filament cores + lush additive plasma halo
        let halo_r = (2.1 + depth * 1.6) * 0.65 * g.scale;
        let core_edge = if is_cyan { 0.48_f32 } else { 0.34_f32 } + 0.55;
        let halo_a = energy * (0.040 + depth * 0.022);
        let core_a = energy * (0.26 + depth * 0.42);

        if interior_start < interior_end {
            for (i, y_out) in ys.iter_mut().enumerate().take(interior_start) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = g.pill_top + blue_flame_y_at(p, g.pill_h, energy, flame_phase, depth);
            }
            for (i, y_out) in ys.iter_mut().enumerate().take(total_sub).skip(interior_end) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = g.pill_top + blue_flame_y_at(p, g.pill_h, energy, flame_phase, depth);
            }
        } else {
            for (i, y_out) in ys.iter_mut().enumerate().take(total_sub) {
                let px = x0 as f32 + (i as f32) * 0.5 + 0.25;
                let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
                *y_out = g.pill_top + blue_flame_y_at(p, g.pill_h, energy, flame_phase, depth);
            }
        }

        if interior_start < interior_end {
            let px0 = x0 as f32 + (interior_start as f32) * 0.5 + 0.25;
            let p0 = ((px0 - g.pill_left) * inv_w) as f64;
            let drift = (flame_phase as f64) + (depth as f64) * 1.65;
            let (mut s83, mut c83) = (p0 * 8.3 - drift).sin_cos();
            let (mut s177, mut c177) = (p0 * 17.7 + drift * 0.64).sin_cos();
            let (mut s579, mut c579) = (p0 * 57.9 + drift * 0.71 + (depth as f64) * 3.4).sin_cos();
            let (mut s112, mut c112) = (p0 * 11.2 - drift * 0.4).sin_cos();
            let mut turb_base = (p0 * 34.1 - drift * 1.23) as f32;
            let turb_step = (dp_f64 * 34.1) as f32;
            let depth_off = depth - 0.5;
            let spread_base = depth_off * 0.34;
            let spread_amp = depth_off * 0.14;

            for i in interior_start..interior_end {
                let plume = (s83 as f32) * 0.48 + (s177 as f32) * 0.24;
                let turbulence = (turb_base + plume * 2.3).sin() * 0.13;
                let filament = (s579 as f32) * 0.05;
                let spread = spread_base + spread_amp * (s112 as f32);
                let displacement = (plume + turbulence + filament + spread) * crest_scale[i];
                ys[i] = g.pill_top + (half_pill_h + displacement).clamp(1.5, max_local_y);

                let ns83 = s83 * cd83 + c83 * sd83;
                c83 = c83 * cd83 - s83 * sd83;
                s83 = ns83;

                let ns177 = s177 * cd177 + c177 * sd177;
                c177 = c177 * cd177 - s177 * sd177;
                s177 = ns177;

                let ns579 = s579 * cd579 + c579 * sd579;
                c579 = c579 * cd579 - s579 * sd579;
                s579 = ns579;

                let ns112 = s112 * cd112 + c112 * sd112;
                c112 = c112 * cd112 - s112 * sd112;
                s112 = ns112;

                turb_base += turb_step;
            }
        }

        *pen = Some(Pen {
            halo_radius: halo_r,
            core_edge,
            halo_alpha: halo_a,
            core_alpha: core_a,
            additive_core: true,
        });
    }
    draw_strands::<L>(
        buf,
        mask,
        (width as usize, height as usize),
        x0 as usize,
        &col_signal[..col_count],
        &pens,
        scratch,
        |column, strand| {
            let (r, g, b) = col_blue[column];
            let halo = [r, g, b];
            if strand % 3 == 0 {
                let (r, g, b) = col_cyan[column];
                (halo, [r, g, b], 1.0)
            } else {
                (halo, halo, 1.0)
            }
        },
    );
}

const BLUE_WAVE_POINTS: usize = 81;

/// The same four contours as blue-wave-visualizer.ts. The amount of
/// trigonometry is fixed, even on high DPI monitors.
fn blue_wave_points(height: f32, level: f32, seconds: f32) -> [[f32; 4]; BLUE_WAVE_POINTS] {
    let mid = height * 0.5;
    if level <= OVERLAY_SETTLED_LEVEL {
        return [[mid; 4]; BLUE_WAVE_POINTS];
    }
    let amplitude = height * 0.395 * level;
    std::array::from_fn(|i| {
        let x = PI * i as f32 / (BLUE_WAVE_POINTS - 1) as f32;
        let window = x.sin();
        let spread = amplitude * window * (1.46 - 0.46 * window);
        let roll = (2.44 * x + 1.04 * seconds).sin();
        let crest = 4.4 * x - 2.22 * seconds + 0.43 * roll - 0.18;
        let turn = 2.88 * x - 1.37 * seconds + 0.22 * roll;
        let (sin_turn, cos_turn) = turn.sin_cos();
        [
            mid - spread * (0.93 * crest.sin() + 0.07 * (2.0 * crest + roll).cos()),
            mid - spread * (0.82 * (crest + 1.66 - 0.83 * cos_turn).sin() - 0.1 * roll),
            mid + spread * (0.85 * (crest + 0.29 + 0.78 * sin_turn).sin() + 0.08 * roll),
            mid + spread
                * (0.73 * (crest - 1.47 + 0.66 * (2.16 * x + 1.08 * seconds).cos()).sin()
                    - 0.14 * roll),
        ]
    })
}

/// One contour where it crosses eight columns.
#[derive(Clone, Copy)]
struct WaveEdge<L> {
    y: L,
    half_weight: L,
}

impl<L: Lanes> WaveEdge<L> {
    #[inline(always)]
    fn stroke(self, thickness: f32) -> (L, L) {
        let radius = L::all(thickness) * self.half_weight;
        (self.y - radius, self.y + radius)
    }

    #[inline(always)]
    fn to(self, other: L) -> (L, L) {
        (self.y.min(other), self.y.max(other))
    }

    /// Only tips catch the reflection, so the highlight travels with speech.
    #[inline(always)]
    fn light(self, g: &PillGeometry) -> L {
        let rise = (self.y - L::all(g.cy)) / L::all(g.half_h);
        let rise = rise.max(L::all(0.0) - rise);
        let low = rise.below(L::all(0.34));
        (L::all(0.19) * (rise / L::all(0.34))).only(low)
            + (L::all(0.19) + L::all(0.81) * ((rise - L::all(0.34)) / L::all(0.66)))
                .only(outside::<L>(low))
    }
}

/// The lanes that are not in `mask`.
#[inline(always)]
fn outside<L: Lanes>(mask: L) -> L {
    L::all(1.0).only(mask).below(L::all(0.5))
}

#[inline(always)]
fn lerp_lanes<L: Lanes>(a: L, b: L, t: L) -> L {
    a + (b - a) * t
}

/// The four contours between the samples on both sides of eight columns.
struct WaveEdges<L> {
    from: [L; 4],
    to: [L; 4],
    fraction: L,
    top: L,
    per_pixel: L,
    half_scale: L,
}

impl<L: Lanes> WaveEdges<L> {
    /// The line at `t` between a contour and the next one.
    #[inline(always)]
    fn sides(&self, contour: usize, t: f32) -> (L, L) {
        let t = L::all(t);
        (
            lerp_lanes(self.from[contour], self.from[contour + 1], t),
            lerp_lanes(self.to[contour], self.to[contour + 1], t),
        )
    }

    #[inline(always)]
    fn y(&self, contour: usize, t: f32) -> L {
        let (from, to) = self.sides(contour, t);
        self.top + lerp_lanes(from, to, self.fraction)
    }

    /// The slope correction keeps the apparent weight constant on both a bend
    /// and a horizontal tip.
    #[inline(always)]
    fn edge(&self, contour: usize, t: f32) -> WaveEdge<L> {
        let (from, to) = self.sides(contour, t);
        let slope = (to - from) * self.per_pixel;
        WaveEdge {
            y: self.top + lerp_lanes(from, to, self.fraction),
            half_weight: self.half_scale * (L::all(1.0) + slope * slope).sqrt(),
        }
    }
}

/// The colors of `gradient(t, 0.5, start, center, end)` in eight columns.
#[inline(always)]
fn ramp_lanes<L: Lanes>(t: L, [start, center, end]: [u32; 3]) -> [L; 3] {
    let half = L::all(0.5);
    let first = t.below(half);
    let second = outside::<L>(first);
    let along = (t / half).only(first) + ((t - half) / half).only(second);
    let (start, center, end) = (rgb(start), rgb(center), rgb(end));
    let mut color = [half; 3];
    for i in 0..3 {
        let middle = L::all(center[i]);
        let from = L::all(start[i]).only(first) + middle.only(second);
        let to = middle.only(first) + L::all(end[i]).only(second);
        color[i] = lerp_lanes(from, to, along);
    }
    color
}

/// Rasterize the same strokes as blue-wave-paint.ts, eight columns at a time.
#[inline(always)]
fn render_blue_wave_field<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
) {
    // Indices into the colors below.
    const REAR: usize = 0;
    const DEPTH: usize = 1;
    const AQUA: usize = 2;
    const WATER: usize = 3;
    const BLUE: usize = 4;
    const CREST: usize = 5;
    const LIGHT: usize = 6;

    let left = g.pill_left;
    let span = g.pill_w;
    let level = if frame.envelope <= OVERLAY_SETTLED_LEVEL {
        0.0
    } else {
        frame.envelope
    };
    let samples = blue_wave_points(g.pill_h, level, frame.phase);
    let start = (left.floor() as i32).max(0) as usize;
    let end = ((left + span).ceil() as i32).clamp(0, width) as usize;
    // The capsule's mask is empty in the other rows.
    let rows = (g.pill_top.max(1.0) as usize - 1)
        ..(round_up(g.pill_top + g.pill_h) + 1)
            .min(height as usize)
            .min(MAX_ROWS);
    for x in (start..end).step_by(LANES) {
        let columns = x..(x + LANES).min(end);
        let mut from = [[0.0; LANES]; 4];
        let mut to = [[0.0; LANES]; 4];
        let mut fraction = [0.0; LANES];
        let mut progress = [0.0; LANES];
        let mut signal = [0.0; LANES];
        for i in 0..columns.len() {
            let px = (x + i) as f32 + 0.5;
            let p = ((px - left) / span).clamp(0.0, 1.0);
            let position = p * (BLUE_WAVE_POINTS - 1) as f32;
            let index = (position as usize).min(BLUE_WAVE_POINTS - 2);
            for contour in 0..4 {
                from[contour][i] = samples[index][contour];
                to[contour][i] = samples[index + 1][contour];
            }
            fraction[i] = position - index as f32;
            progress[i] = p;
            signal[i] = g.signal_alpha(px, frame.stop_hover_alpha);
        }
        let edges = WaveEdges {
            from: [
                L::load(&from[0]),
                L::load(&from[1]),
                L::load(&from[2]),
                L::load(&from[3]),
            ],
            to: [
                L::load(&to[0]),
                L::load(&to[1]),
                L::load(&to[2]),
                L::load(&to[3]),
            ],
            fraction: L::load(&fraction),
            top: L::all(g.pill_top),
            per_pixel: L::all((BLUE_WAVE_POINTS - 1) as f32 / span),
            half_scale: L::all(0.5 * g.scale),
        };
        let p = L::load(&progress);
        let ends = (p.min(L::all(1.0) - p) / L::all(0.13)).min(L::all(1.0));
        let fade = L::load(&signal) * ends;
        let t = unit((p - L::all(0.13)) / L::all(0.74));
        macro_rules! layer {
            ($span:expr, $color:expr, $alpha:expr $(,)?) => {{
                let (top, bottom) = $span;
                Layer {
                    top,
                    bottom,
                    color: $color,
                    alpha: L::all($alpha) * fade,
                }
            }};
        }
        let mut colors = [[p; 3]; 7];
        colors[CREST] = ramp_lanes(t, [0x61caff, 0xc4faff, 0xa4ffff]);
        let front = edges.edge(0, 0.0);
        let buf = &mut *buf;
        let rows = rows.clone();
        let width = width as usize;
        if level == 0.0 {
            let line = layer!(front.stroke(1.21), CREST, 0.59);
            paint_layers(buf, mask, width, columns, rows, &[line], &colors);
            continue;
        }
        colors[REAR] = ramp_lanes(t, [0x2383de, 0x2d80f2, 0x389ce8]);
        colors[DEPTH] = ramp_lanes(t, [0x07386b, 0x0d4da3, 0x073d75]);
        colors[AQUA] = ramp_lanes(t, [0x2484ef, 0x03d1f6, 0x20d1e4]);
        colors[WATER] = ramp_lanes(t, [0x063c7a, 0x004473, 0x054a6a]);
        colors[BLUE] = ramp_lanes(t, [0x0f5abc, 0x009aec, 0x1186c9]);
        let [r, g_, b] = rgb(0xdffeff);
        colors[LIGHT] = [L::all(r), L::all(g_), L::all(b)];

        let thread = |i: usize| i as f32 * (0.6 + 0.05 * i as f32) / 8.0;
        let back = edges.edge(2, 0.0);
        let seam = edges.edge(0, 1.0);
        let mut layers = [layer!(back.stroke(8.0), DEPTH, 0.09 * level); 34];
        layers[1] = layer!(back.stroke(4.2), DEPTH, 0.28 * level);
        layers[2] = layer!(back.stroke(2.5), REAR, 0.18 * level);
        layers[3] = layer!(back.to(edges.y(2, 1.0)), DEPTH, 0.44 * level);
        layers[4] = layer!(back.to(edges.y(2, 0.23)), REAR, 0.21 * level);
        for i in 1..=8 {
            let line = edges.edge(2, thread(i)).stroke(0.5);
            layers[4 + i] = layer!(line, REAR, (0.72 - 0.04 * i as f32) * level);
        }
        layers[13] = layer!(back.stroke(1.01), REAR, 0.81 * level);
        let lit = L::all(0.66) * back.light(g) * L::all(level);
        layers[14] = layer!(back.stroke(0.91), LIGHT, 1.0);
        layers[14].alpha = lit * fade;
        layers[15] = layer!(seam.stroke(0.85), AQUA, 0.88 * level);
        layers[16] = layer!(front.to(seam.y), WATER, 0.59 * level);
        layers[17] = layer!(seam.to(edges.y(0, 0.84)), BLUE, 0.29 * level);
        layers[18] = layer!(front.to(edges.y(0, 0.38)), BLUE, 0.26 * level);
        layers[19] = layer!(front.to(edges.y(0, 0.17)), AQUA, 0.33 * level);
        for i in 1..8 {
            let line = edges.edge(0, thread(i)).stroke(0.52);
            layers[19 + i] = layer!(line, CREST, (0.8 - 0.045 * i as f32) * level);
        }
        layers[27] = layer!(front.stroke(10.0), BLUE, 0.065 * level);
        layers[28] = layer!(front.stroke(7.0), BLUE, 0.105 * level);
        layers[29] = layer!(front.stroke(4.2), AQUA, 0.14 * level);
        layers[30] = layer!(front.stroke(3.0), AQUA, 0.21 * level);
        layers[31] = layer!(front.stroke(1.9), AQUA, 0.38 * level);
        layers[32] = layer!(front.stroke(1.21), CREST, 0.59 + 0.41 * level);
        let lit = front.light(g) * L::all(level);
        layers[33] = layer!(front.stroke(1.01), LIGHT, 1.0);
        layers[33].alpha = lit * fade;
        paint_layers(buf, mask, width, columns, rows, &layers, &colors);
    }
}

/// A bar is as wide as its round ends, so only they depend on the row.
struct Bar {
    center: f32,
    radius: f32,
    alpha: f32,
    end: f32,
}

impl Bar {
    /// The opacity of eight pixels, `along` past the start of a round end.
    #[inline(always)]
    fn cover<L: Lanes>(&self, first: usize, along: f32) -> L {
        let zero = L::all(0.0);
        let x = centers::<L>(first);
        let across = x - L::all(self.center);
        let across = across.max(zero - across);
        let distance = if along > 0.0 {
            let along = L::all(along);
            let corner = (across * across + along * along).sqrt();
            corner.only(zero.below(across)) + along.only(across.below(L::all(f32::MIN_POSITIVE)))
        } else {
            across
        };
        let cover = unit(L::all(0.5) - (distance - L::all(self.radius))) * L::all(self.alpha);
        cover.only(L::all(0.002).below(cover).only(x.below(L::all(self.end))))
    }
}

#[inline(always)]
fn render_bars_visualizer<L: Lanes>(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
) {
    let phase = frame.phase;
    let envelope = frame.envelope;
    let count = clamp_bar_count(frame.bar_count);
    let bars_left = g.pill_left + 16.0 * g.scale;
    let bars_span = (g.pill_w - 32.0 * g.scale).max(60.0 * g.scale);
    let bar_step = bars_span / (count as f32);
    let bar_half_w = (bar_step * 0.36).clamp(0.55 * g.scale, 2.0 * g.scale);
    let bar_radius = bar_half_w.min(2.0 * g.scale);
    let max_half_h = (g.pill_h * 0.36).min(14.5 * g.scale);

    for idx in 0..count {
        let bar_cx = bars_left + (idx as f32 + 0.5) * bar_step;
        let signal = g.signal_alpha(bar_cx, frame.stop_hover_alpha);
        if signal == 0.0 {
            continue;
        }
        let norm = idx as f32 / (count - 1).max(1) as f32;
        let center_dist = (norm - 0.5).abs() * 2.0;
        let weight = (1.0 - center_dist * center_dist * 0.60).clamp(0.30, 1.0);

        let h1 = (phase * 8.6 + idx as f32 * 0.48).sin();
        let h2 = (phase * 4.7 - idx as f32 * 0.81).cos();
        let h3 = (phase * 13.1 + idx as f32 * 1.17).sin();
        let harmonic = 0.5 + 0.5 * (h1 * 0.55 + h2 * 0.30 + h3 * 0.15);
        let amp = (0.10 + envelope * 0.90 * (0.38 + 0.62 * harmonic)) * weight;
        let alpha = (0.86 + 0.14 * amp) * signal;

        let min_half_h = 2.0 * g.scale;
        let half_h = (min_half_h + amp * (max_half_h - min_half_h)).max(bar_half_w);
        let [br, bg, bb] = gradient(amp, 0.45, rgb(0xde802d), rgb(0xffad33), rgb(0xffe5a9));

        let x0 = ((bar_cx - bar_half_w - 1.2).floor() as i32).max(0);
        let x1 = ((bar_cx + bar_half_w + 1.2).ceil() as i32).min(width - 1);
        let y0 = ((g.cy - half_h - 1.2).floor() as i32).max(0);
        let y1 = ((g.cy + half_h + 1.2).ceil() as i32).min(height - 1);

        let bar = Bar {
            center: bar_cx,
            radius: bar_radius,
            alpha,
            end: (x1 + 1) as f32,
        };
        for from in (x0..=x1).step_by(LANES) {
            let middle = bar.cover::<L>(from as usize, 0.0);
            for y in y0..=y1 {
                let along = (y as f32 + 0.5 - g.cy).abs() - (half_h - bar_radius);
                let cover = if along > 0.0 {
                    bar.cover::<L>(from as usize, along)
                } else {
                    middle
                };
                let at = ((y * width + from) * 4) as usize;
                over_row::<L>(
                    &mut buf[at..],
                    width as usize - from as usize,
                    [br, bg, bb],
                    cover,
                );
            }
        }
    }
}

fn render_left_emblem(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
) {
    let hover_a = if matches!(frame.content, OverlayContent::StopRetry(_)) {
        1.0
    } else {
        frame.stop_hover_alpha.clamp(0.0, 1.0)
    };
    if frame.content == OverlayContent::Hidden
        || (frame.content == OverlayContent::Recording && hover_a <= 0.005)
    {
        return;
    }

    let phase = frame.phase;
    let emblem_cx = g.emblem_center_x();
    let emblem_cy = g.cy;
    // Smooth scale-in pop for hover-only stop button
    let ease = hover_a * hover_a * (3.0 - 2.0 * hover_a);
    let stop_scale = if frame.content == OverlayContent::Recording {
        0.86 + 0.14 * ease
    } else {
        1.0
    };
    let emblem_r = STOP_RADIUS * g.scale * stop_scale;
    let pad_box = 3.0 * g.scale;
    let bx0 = ((emblem_cx - emblem_r - pad_box).floor() as i32).max(0);
    let bx1 = ((emblem_cx + emblem_r + pad_box).ceil() as i32).min(width - 1);
    let by0 = ((emblem_cy - emblem_r - pad_box).floor() as i32).max(0);
    let by1 = ((emblem_cy + emblem_r + pad_box).ceil() as i32).min(height - 1);

    for y in by0..=by1 {
        let py = y as f32 + 0.5;
        let dy = py - emblem_cy;
        for x in bx0..=bx1 {
            let px = x as f32 + 0.5;
            let dx = px - emblem_cx;
            let dist = (dx * dx + dy * dy).sqrt();
            let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;

            match frame.content {
                OverlayContent::Recording | OverlayContent::StopRetry(_) => {
                    let btn_cov = (emblem_r + 0.5 - dist).clamp(0.0, 1.0);
                    if btn_cov > 0.0 {
                        blend_over_premul(buf, offset, 217.0, 56.0, 80.0, ease * btn_cov);
                        let ring_w = (0.9 * g.scale).max(1.0);
                        let ring = (1.0 - ((dist - (emblem_r - 0.5 * ring_w)).abs() / ring_w))
                            .clamp(0.0, 1.0);
                        if ring > 0.0 {
                            blend_over_premul(buf, offset, 255.0, 224.0, 220.0, 0.30 * ease * ring);
                        }
                    }
                    let sq_half = 5.0 * g.scale * stop_scale;
                    let sq_sdf = fast_sdf_rounded_box(
                        px,
                        py,
                        emblem_cx,
                        emblem_cy,
                        sq_half,
                        sq_half,
                        2.25 * g.scale * stop_scale,
                    );
                    let sq_cov = (0.5 - sq_sdf).clamp(0.0, 1.0);
                    if sq_cov > 0.0 {
                        blend_over_premul(buf, offset, 255.0, 255.0, 255.0, 0.98 * ease * sq_cov);
                    }
                }
                OverlayContent::Preparing(_)
                | OverlayContent::Transcribing(_)
                | OverlayContent::Stopping(_) => {
                    let ring_dist = (dist - 8.5 * g.scale).abs();
                    let ring_cov = (1.6 * g.scale - ring_dist).clamp(0.0, 1.0);
                    if ring_cov > 0.0 {
                        let angle = dy.atan2(dx) - phase * 5.2;
                        let arc = (0.5 + 0.5 * angle.cos()).powf(1.6);
                        let (rr, rg, rb) = match frame.style {
                            VisualizerStyle::Bars => (255.0, 202.0, 116.0),
                            VisualizerStyle::BlueWave => (136.0, 234.0, 255.0),
                            VisualizerStyle::EnergyWave => (255.0, 238.0, 200.0),
                            VisualizerStyle::BlueFlame => (147.0, 197.0, 253.0),
                        };
                        blend_over_premul(buf, offset, rr, rg, rb, (0.20 + 0.80 * arc) * ring_cov);
                    }
                }
                OverlayContent::Error(_) => {
                    let circle_cov = (11.5 * g.scale - dist).clamp(0.0, 1.0);
                    if circle_cov > 0.0 {
                        blend_over_premul(buf, offset, 244.0, 63.0, 94.0, 0.94 * circle_cov);
                    }
                    let stem = fast_sdf_rounded_box(
                        px,
                        py,
                        emblem_cx,
                        emblem_cy - 2.2 * g.scale,
                        1.25 * g.scale,
                        3.6 * g.scale,
                        1.1 * g.scale,
                    );
                    let stem_cov = (0.5 - stem).clamp(0.0, 1.0);
                    let dot_d = (dx * dx + (py - (emblem_cy + 4.3 * g.scale)).powi(2)).sqrt();
                    let dot_cov = (1.55 * g.scale - dot_d).clamp(0.0, 1.0);
                    let glyph = stem_cov.max(dot_cov);
                    if glyph > 0.0 {
                        blend_over_premul(buf, offset, 255.0, 255.0, 255.0, glyph);
                    }
                }
                OverlayContent::Hidden => {}
            }
        }
    }
}

#[inline(always)]
fn draw_signal_with<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
    scratch: &mut Scratch,
) {
    match frame.style {
        VisualizerStyle::Bars => render_bars_visualizer::<L>(buf, width, height, g, frame),
        VisualizerStyle::BlueWave => {
            render_blue_wave_field::<L>(buf, mask, width, height, g, frame);
        }
        VisualizerStyle::EnergyWave => {
            render_energy_wave_field::<L>(buf, mask, width, height, g, frame, scratch);
        }
        VisualizerStyle::BlueFlame => {
            render_blue_flame_field::<L>(buf, mask, width, height, g, frame, scratch);
        }
    }
}

/// # Safety
/// The processor must have AVX2.
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn draw_signal_avx2(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
    scratch: &mut Scratch,
) {
    draw_signal_with::<crate::win32_overlay_lanes::Avx2>(
        buf, mask, width, height, g, frame, scratch,
    );
}

fn draw_signal(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams,
) {
    // Borrowed out here, since a closure around the drawing would not get AVX2.
    SCRATCH.with_borrow_mut(|scratch| {
        #[cfg(target_arch = "x86_64")]
        if is_x86_feature_detected!("avx2") {
            // SAFETY: AVX2 was detected.
            unsafe { draw_signal_avx2(buf, mask, width, height, g, frame, scratch) };
        } else {
            draw_signal_with::<crate::win32_overlay_lanes::Sse2>(
                buf, mask, width, height, g, frame, scratch,
            );
        }
        #[cfg(not(target_arch = "x86_64"))]
        draw_signal_with::<crate::win32_overlay_lanes::Plain>(
            buf, mask, width, height, g, frame, scratch,
        );
    });
}

/// Draw the animated visualizer and hover-aware left emblem on top of a
/// pre-rendered pill backdrop, inside the mask of `build_capsule_mask`.
pub fn render_pill_dynamic_styled(
    buf: &mut [u8],
    mask: &[u8],
    width: i32,
    height: i32,
    frame: &RenderFrameParams,
) {
    let g = PillGeometry::from_dims(width, height);
    let clamped = RenderFrameParams {
        envelope: frame.envelope.clamp(0.0, 1.0),
        stop_hover_alpha: frame.stop_hover_alpha.clamp(0.0, 1.0),
        ..*frame
    };

    if clamped.content != OverlayContent::Recording {
        render_left_emblem(buf, width, height, &g, &clamped);
        return;
    }

    draw_signal(buf, mask, width, height, &g, &clamped);
    render_left_emblem(buf, width, height, &g, &clamped);
}

/// Render one complete premultiplied BGRA frame for a specific visualizer style.
#[allow(dead_code)]
pub fn render_pill_pixels_styled(
    buf: &mut [u8],
    width: i32,
    height: i32,
    frame: &RenderFrameParams,
) {
    render_pill_background_for_style(buf, width, height, frame.style, frame.content);
    let mask = build_capsule_mask(width, height);
    render_pill_dynamic_styled(buf, &mask, width, height, frame);
}

#[cfg(test)]
mod tests {
    use super::*;

    const STYLES: [VisualizerStyle; 4] = [
        VisualizerStyle::Bars,
        VisualizerStyle::BlueWave,
        VisualizerStyle::EnergyWave,
        VisualizerStyle::BlueFlame,
    ];

    #[test]
    fn only_the_recording_button_and_explicit_retry_are_stop_targets() {
        let start = OverlayContent::from_status("initializing", None, crate::UiLocale::En);
        let recording = OverlayContent::from_status("recording", None, crate::UiLocale::En);
        for content in [
            start,
            OverlayContent::Hidden,
            OverlayContent::Error("Error"),
            OverlayContent::Transcribing("Wait"),
            OverlayContent::Stopping("Wait"),
        ] {
            assert!(!content.hit_stop(244, 72, 38, 34));
        }
        assert!(point_inside_pill(244, 72, 122, 34));
        assert!(!recording.hit_stop(244, 72, 122, 34));
        assert!(!recording.hit_stop(244, 72, 24, 21));
        assert!(recording.hit_stop(244, 72, 38, 34));
        assert!(recording.hit_stop(244, 72, 52, 34));
        assert!(!recording.hit_stop(244, 72, 53, 34));
        let retry = OverlayContent::StopRetry("Retry");
        assert!(retry.hit_stop(244, 72, 122, 34));
        assert!(!retry.hit_stop(244, 72, 15, 34));
    }

    #[test]
    fn labels_are_localized_and_never_echo_backend_values() {
        use crate::UiLocale::{De, En};
        let label = |mode: &str, category: &str, locale| {
            OverlayContent::from_status(mode, Some(category), locale).label()
        };
        assert_eq!(label("recording", "anything", De), None);
        assert_eq!(label("unknown", "anything", En), None);
        assert_eq!(label("initializing", "", De), Some("In Vorbereitung…"));
        assert_eq!(label("transcribing", "", En), Some("Transcribing…"));
        assert_eq!(
            label("error", "device_unavailable", De),
            Some("Mikrofon prüfen")
        );
        assert_eq!(
            label("error", "device_permission", En),
            Some("Mic access blocked")
        );
        assert_eq!(
            label("error", "unknown sensitive payload", De),
            Some("Diktat fehlgeschlagen")
        );
        assert_eq!(
            label("error", "unknown sensitive payload", En),
            Some("Dictation failed")
        );
    }

    #[test]
    fn only_a_current_stop_can_change_its_feedback_or_be_retried() {
        let first = Some(uuid::Uuid::from_u128(1));
        let next = Some(uuid::Uuid::from_u128(2));
        let mut view = OverlayView::default();
        view.sync(OverlayContent::Recording, first, crate::UiLocale::De);
        let displayed = view;
        let pending = view.begin_stop(displayed).unwrap();
        assert_eq!(view.content.label(), Some("Wird beendet …"));
        assert!(!view.content.hit_stop(244, 72, 122, 34));
        assert!(view.begin_stop(displayed).is_none());
        assert!(view.begin_stop(pending).is_none());
        view.sync(OverlayContent::Recording, first, crate::UiLocale::De);
        assert!(view.offer_retry(pending));
        assert_eq!(view.content.label(), Some("Erneut stoppen"));
        assert!(view.content.hit_stop(244, 72, 122, 34));
        assert!(!view.offer_retry(pending));
        let retry = view.begin_stop(view).unwrap();
        assert!(!view.offer_retry(pending));
        view.sync(
            OverlayContent::Transcribing("Wait"),
            first,
            crate::UiLocale::De,
        );
        assert!(!view.offer_retry(retry));

        view.sync(OverlayContent::Recording, next, crate::UiLocale::En);
        assert!(view.begin_stop(displayed).is_none());
        assert!(!view.offer_retry(retry));
        let current = view.begin_stop(view).unwrap();
        assert_eq!(current.owner, next);
        assert_eq!(current.content.label(), Some("Stopping…"));
        view.sync(OverlayContent::Hidden, None, crate::UiLocale::En);
        assert!(!view.offer_retry(current));
    }

    #[test]
    fn repeated_unscoped_recordings_still_invalidate_an_earlier_press() {
        let mut view = OverlayView::default();
        view.sync(OverlayContent::Recording, None, crate::UiLocale::En);
        let pressed = view;
        view.sync(OverlayContent::Recording, None, crate::UiLocale::En);
        assert!(view.begin_stop(pressed).is_none());
        let current = view.begin_stop(view).unwrap();
        assert!(view.offer_retry(current));
        assert_eq!(view.content.label(), Some("Try stopping again"));
        let mut motion = OverlayMotion::default();
        assert!(motion.advance(current.content, 0.5, false, false, 16.0));
        assert!(!motion.advance(current.content, 0.5, false, true, 16.0));
        assert!(!motion.advance(view.content, 0.5, true, false, 16.0));
    }

    #[test]
    fn level_settles_and_reduced_motion_never_needs_a_frame_loop() {
        let mut motion = OverlayMotion::default();
        let recording = OverlayContent::Recording;
        assert!(!motion.advance(recording, 0.0, false, false, 16.0));
        assert!(motion.advance(recording, 0.8, false, false, 16.0));
        assert!(motion.advance(recording, 0.0, false, false, 16.0));
        for _ in 0..180 {
            motion.advance(recording, 0.0, false, false, 16.0);
        }
        assert!(!motion.advance(recording, 0.0, false, false, 16.0));
        assert_eq!(motion.envelope, 0.0);
        assert!(motion.advance(recording, 0.0, true, false, 16.0));
        assert!(!motion.advance(recording, 0.6, true, true, 16.0));
        assert_eq!((motion.envelope, motion.hover), (0.6, 1.0));
        let progress = OverlayContent::Transcribing("Transcribing…");
        assert!(motion.advance(progress, 0.6, true, false, 16.0));
        assert_eq!((motion.envelope, motion.hover), (0.0, 0.0));
        assert!(!motion.advance(progress, 0.6, true, true, 16.0));
        assert!(!motion.advance(OverlayContent::Error("Error"), 0.6, true, false, 16.0));
    }

    #[test]
    fn animated_emblem_never_overwrites_status_text_or_the_capsule_edge() {
        for scale in [1.0_f32, 1.25, 1.5, 1.75, 2.0, 3.0] {
            let width = (244.0 * scale).round() as i32;
            let height = (72.0 * scale).round() as i32;
            let [left, top, right, bottom] = status_label_bounds(width);
            let mut buf = vec![0_u8; (width * height * 4) as usize];
            render_pill_background_for_style(
                &mut buf,
                width,
                height,
                VisualizerStyle::Bars,
                OverlayContent::Preparing("Wait"),
            );
            let expected = buf.clone();
            for content in [
                OverlayContent::Preparing("Wait"),
                OverlayContent::Transcribing("Wait"),
                OverlayContent::Error("Error"),
                OverlayContent::Stopping("Wait"),
                OverlayContent::StopRetry("Retry"),
            ] {
                render_pill_dynamic_styled(
                    &mut buf,
                    &build_capsule_mask(width, height),
                    width,
                    height,
                    &RenderFrameParams {
                        content,
                        style: VisualizerStyle::Bars,
                        bar_count: 45,
                        phase: 1.2,
                        envelope: 0.9,
                        stop_hover_alpha: 1.0,
                    },
                );
                assert_ne!(buf, expected);
                for y in top..bottom {
                    let start = ((width * y + left) * 4) as usize;
                    let end = ((width * y + right) * 4) as usize;
                    assert_eq!(&expected[start..end], &buf[start..end]);
                    assert!(buf[start..end].chunks_exact(4).all(|p| p[3] == 255));
                }
                buf.copy_from_slice(&expected);
            }
        }
    }

    #[test]
    fn visualizer_style_parsing_and_bar_count_clamping() {
        assert_eq!(VisualizerStyle::parse("bars"), VisualizerStyle::Bars);
        assert_eq!(
            VisualizerStyle::parse(" BLUE_WAVE "),
            VisualizerStyle::BlueWave
        );
        assert!(VisualizerStyle::try_parse("wave").is_none());
        assert_eq!(
            VisualizerStyle::parse("ENERGY_WAVE"),
            VisualizerStyle::EnergyWave
        );
        assert_eq!(
            VisualizerStyle::parse("blue_flame"),
            VisualizerStyle::BlueFlame
        );
        assert_eq!(VisualizerStyle::parse("unknown"), VisualizerStyle::Bars);
        assert_eq!(clamp_bar_count(4), MIN_VISUALIZER_BAR_COUNT);
        assert_eq!(clamp_bar_count(60), 60);
        assert_eq!(clamp_bar_count(999), MAX_VISUALIZER_BAR_COUNT);
    }

    #[test]
    fn rms_curve_and_envelope_match_frontend_behavior() {
        assert_eq!(overlay_visualizer_level_from_rms(0.0), 0.0);
        assert_eq!(overlay_visualizer_level_from_rms(0.00002), 0.0);
        assert_eq!(overlay_visualizer_level_from_rms(0.000031), 0.0);
        let speech = overlay_visualizer_level_from_rms(0.01);
        assert!(speech > 0.7 && speech <= 1.0, "speech level was {speech}");

        let rising = advance_visualizer_envelope(0.0, 1.0, 33.0);
        let falling = advance_visualizer_envelope(1.0, 0.0, 33.0);
        assert!(rising > 0.35 && rising < 0.45);
        assert!(falling > 0.90 && falling < 0.94);
    }

    #[test]
    fn all_styles_render_opaque_capsule_and_transparent_corners() {
        for style in STYLES {
            let mut buf = vec![0u8; 244 * 72 * 4];
            let frame = RenderFrameParams {
                content: OverlayContent::Recording,
                style,
                bar_count: 45,
                phase: 1.2,
                envelope: 0.65,
                stop_hover_alpha: 0.0,
            };
            render_pill_pixels_styled(&mut buf, 244, 72, &frame);
            assert_eq!(buf[3], 0, "corner must stay transparent for {style:?}");
            let center_alpha = buf[(34 * 244 + 122) * 4 + 3];
            assert!(
                center_alpha > 200,
                "center alpha was {center_alpha} for {style:?}"
            );
        }
    }

    #[test]
    fn amber_bar_heights_match_the_settings_sample() {
        // Count actual pixels on the central bar at 3x, allowing for antialiasing.
        let mut pixels = vec![0_u8; 732 * 216 * 4];
        for (bar_count, expected) in [(16, 23.374), (45, 19.72), (128, 16.388)] {
            let frame = RenderFrameParams {
                content: OverlayContent::Recording,
                style: VisualizerStyle::Bars,
                bar_count,
                phase: 1.37,
                envelope: 0.9,
                stop_hover_alpha: 0.0,
            };
            render_pill_pixels_styled(&mut pixels, 732, 216, &frame);
            let step = 540.0 / bar_count as f32;
            let x = (96.0 + (bar_count / 2) as f32 * step + step / 2.0) as usize;
            let height = pixels
                .chunks_exact(732 * 4)
                .filter(|row| {
                    let [b, g, r] = [row[x * 4], row[x * 4 + 1], row[x * 4 + 2]];
                    r > 140 && r > g && g > b
                })
                .count() as f32;
            assert!(
                (height - expected * 3.0).abs() <= 1.5,
                "bars={bar_count}, height={height}"
            );
        }
    }

    #[test]
    fn blue_wave_matches_webview_preview_and_flattens_when_quiet() {
        let sample = blue_wave_points(44.0, 0.9, 1.37);
        for (i, expected) in [
            (0, [22.0, 22.0, 22.0, 22.0]),
            (12, [28.3908, 22.63, 16.3193, 19.8733]),
            (40, [23.652, 28.494, 10.0159, 34.4472]),
            (58, [13.8104, 15.2307, 26.0899, 20.6114]),
            (80, [22.0, 22.0, 22.0, 22.0]),
        ] {
            for (y, reference) in sample[i].iter().zip(expected) {
                assert!((y - reference).abs() < 0.001);
            }
        }
        let flat = [[22.0; 4]; BLUE_WAVE_POINTS];
        assert_eq!(blue_wave_points(44.0, 0.0, 3.0), flat);
        assert_eq!(blue_wave_points(44.0, 0.001, 8.0), flat);
    }

    #[test]
    fn blue_wave_has_a_bright_front_and_dim_back_but_no_movement_at_silence() {
        let mut pixels = vec![0_u8; 244 * 72 * 4];
        let frame = RenderFrameParams {
            content: OverlayContent::Recording,
            style: VisualizerStyle::BlueWave,
            bar_count: 45,
            phase: 1.37,
            envelope: 0.9,
            stop_hover_alpha: 0.0,
        };
        render_pill_pixels_styled(&mut pixels, 244, 72, &frame);
        // Where the ribbons separate, one column contains both a cyan
        // highlight and a darker blue crest, well apart from each other.
        let column = |y: usize| {
            let at = (244 * y + 122) * 4;
            &pixels[at..at + 3]
        };
        assert!((34..40).any(|y| column(y)[1] > 170 && column(y)[0] > 205));
        assert!((20..26).any(|y| column(y)[0] > 150 && column(y)[1] < 180));
        // Across the entire signal (including the dim tail), the darker blue
        // must separate from the cyan by brightness, never drift into violet.
        for pixel in pixels
            .chunks_exact(244 * 4)
            .flat_map(|row| row[16 * 4..228 * 4].chunks_exact(4))
        {
            let [b, g, r] = [pixel[0] as i32, pixel[1] as i32, pixel[2] as i32];
            if b - r > 32 {
                assert!(4 * (g - r) >= b - r);
            }
        }

        let quiet = RenderFrameParams {
            envelope: 0.0,
            ..frame
        };
        render_pill_pixels_styled(&mut pixels, 244, 72, &quiet);
        let mut later = vec![0_u8; pixels.len()];
        render_pill_pixels_styled(
            &mut later,
            244,
            72,
            &RenderFrameParams {
                phase: 8.0,
                envelope: 0.001,
                ..quiet
            },
        );
        assert_eq!(pixels, later);
    }

    #[test]
    fn blue_wave_spans_both_caps_without_shifting_on_hover() {
        for scale in [1.0_f32, 1.25, 1.5, 1.75, 2.0, 3.0] {
            let width = (LOGICAL_PILL_WIDTH * scale).round() as i32;
            let height = (LOGICAL_PILL_HEIGHT * scale).round() as i32;
            let render = |hover| {
                let mut buf = vec![0_u8; (width * height * 4) as usize];
                render_pill_pixels_styled(
                    &mut buf,
                    width,
                    height,
                    &RenderFrameParams {
                        content: OverlayContent::Recording,
                        style: VisualizerStyle::BlueWave,
                        bar_count: 45,
                        phase: 1.37,
                        envelope: 0.9,
                        stop_hover_alpha: hover,
                    },
                );
                buf
            };
            let wave = render(0.0);
            let stop = render(1.0);
            let mut background = vec![0_u8; wave.len()];
            render_pill_background_for_style(
                &mut background,
                width,
                height,
                VisualizerStyle::BlueWave,
                OverlayContent::Recording,
            );
            let center = ((34.5 * scale) as usize * width as usize + (38.0 * scale) as usize) * 4;
            assert!(background.chunks_exact(4).all(|pixel| pixel[2] < 128));
            assert!(stop[center..center + 3].iter().all(|v| *v > 240));
            let hit = |x: f32| {
                OverlayContent::Recording.hit_stop(
                    width,
                    height,
                    (x * scale) as i32,
                    (34.5 * scale) as i32,
                )
            };
            assert!(hit(38.0));
            assert!(!hit(54.0));
            let stride = width as usize * 4;
            for x in [24.0, 220.0] {
                let offset = (x * scale) as usize * 4;
                assert!(wave
                    .chunks_exact(stride)
                    .zip(background.chunks_exact(stride))
                    .any(|(row, base)| row[offset..offset + 3] != base[offset..offset + 3]));
            }
            let signal_start = (73.0 * scale).ceil() as usize * 4;
            for (before, after) in wave.chunks_exact(stride).zip(stop.chunks_exact(stride)) {
                assert_eq!(&before[signal_start..], &after[signal_start..]);
            }
        }
    }

    #[test]
    fn the_stop_cap_stays_clear_of_full_width_traces() {
        for style in STYLES {
            let render = |phase| {
                let mut buf = vec![0_u8; 244 * 72 * 4];
                render_pill_pixels_styled(
                    &mut buf,
                    244,
                    72,
                    &RenderFrameParams {
                        content: OverlayContent::Recording,
                        style,
                        bar_count: 60,
                        phase,
                        envelope: 1.0,
                        stop_hover_alpha: 1.0,
                    },
                );
                buf
            };
            let first = render(0.0);
            let second = render(0.82);
            assert_ne!(first, second);
            for (a, b) in first
                .chunks_exact(244 * 4)
                .zip(second.chunks_exact(244 * 4))
            {
                // Through the far edge of the 30 px stop control.
                assert_eq!(&a[..53 * 4], &b[..53 * 4]);
            }
        }
    }

    #[test]
    fn stop_button_renders_only_when_hovered_in_recording_mode() {
        let mut unhovered = vec![0u8; 244 * 72 * 4];
        let mut hovered = vec![0u8; 244 * 72 * 4];
        let base = RenderFrameParams {
            content: OverlayContent::Recording,
            style: VisualizerStyle::BlueFlame,
            bar_count: 60,
            phase: 1.0,
            envelope: 0.6,
            stop_hover_alpha: 0.0,
        };
        let with_hover = RenderFrameParams {
            stop_hover_alpha: 1.0,
            ..base
        };
        render_pill_pixels_styled(&mut unhovered, 244, 72, &base);
        render_pill_pixels_styled(&mut hovered, 244, 72, &with_hover);
        // Stop button center pixel (37, 34): white stop square when hovered, dark/blue otherwise.
        let idx = (34 * 244 + 37) * 4;
        assert!(hovered[idx + 2] > 230 && hovered[idx + 1] > 230 && hovered[idx] > 230);
        assert!(unhovered[idx + 2] < 200);
    }

    #[test]
    fn initializing_mode_draws_no_left_dot_emblem() {
        let mut init_buf = vec![0u8; 244 * 72 * 4];
        let frame = RenderFrameParams {
            content: OverlayContent::Preparing("Preparing…"),
            style: VisualizerStyle::EnergyWave,
            bar_count: 60,
            phase: 1.0,
            envelope: 0.0,
            stop_hover_alpha: 0.0,
        };
        render_pill_pixels_styled(&mut init_buf, 244, 72, &frame);
        // Old left dot center (37, 34) must NOT be a bright orb (R>200, G>200).
        let idx = (34 * 244 + 37) * 4;
        assert!(
            init_buf[idx + 2] < 160,
            "unexpected bright left dot pixel R={}",
            init_buf[idx + 2]
        );
    }

    #[test]
    fn styles_produce_distinct_visual_outputs() {
        let renders = STYLES.map(|style| {
            let mut buf = vec![0u8; 244 * 72 * 4];
            render_pill_pixels_styled(
                &mut buf,
                244,
                72,
                &RenderFrameParams {
                    content: OverlayContent::Recording,
                    style,
                    bar_count: 60,
                    phase: 0.9,
                    envelope: 0.7,
                    stop_hover_alpha: 0.0,
                },
            );
            buf
        });
        for (i, rendered) in renders.iter().enumerate() {
            assert!(!renders[..i].contains(rendered));
        }
    }

    #[test]
    fn precomputed_mask_and_split_render_stay_consistent_across_styles() {
        for style in STYLES {
            let mut full = vec![0u8; 318 * 94 * 4];
            let mut split = vec![0u8; 318 * 94 * 4];
            let mask = build_capsule_mask(318, 94);
            let frame = RenderFrameParams {
                content: OverlayContent::Recording,
                style,
                bar_count: 60,
                phase: 1.5,
                envelope: 0.55,
                stop_hover_alpha: 1.0,
            };
            render_pill_pixels_styled(&mut full, 318, 94, &frame);
            render_pill_background_for_style(&mut split, 318, 94, style, frame.content);
            render_pill_dynamic_styled(&mut split, &mask, 318, 94, &frame);
            // Allow +/- 1 LSB rounding difference between u8 mask and f32 coverage.
            let max_diff = full
                .iter()
                .zip(split.iter())
                .map(|(a, b)| a.abs_diff(*b))
                .max()
                .unwrap_or(0);
            assert!(max_diff <= 1, "mask diff was {max_diff} for {style:?}");
        }
    }

    /// The drawing code is compiled for several instruction sets. Users must
    /// not get different pictures from them.
    #[test]
    fn every_instruction_set_draws_the_same_bytes() {
        use crate::win32_overlay_lanes::Plain;
        for (width, height, steps) in [(183, 54, 6), (317, 94, 6), (854, 252, 2)] {
            let g = PillGeometry::from_dims(width, height);
            let mask = build_capsule_mask(width, height);
            for style in STYLES {
                let mut empty = vec![0u8; (width * height * 4) as usize];
                let content = OverlayContent::Recording;
                render_pill_background_for_style(&mut empty, width, height, style, content);
                for step in 0..steps {
                    let frame = RenderFrameParams {
                        content,
                        style,
                        bar_count: [45, 16, 128][step % 3],
                        phase: step as f32 * 0.37,
                        envelope: [0.7, 0.3, 0.0, 1.0, 0.003][step % 5],
                        stop_hover_alpha: [0.0, 0.4, 0.0, 1.0][step % 4],
                    };
                    SCRATCH.with_borrow_mut(|scratch| {
                        let mut plain = empty.clone();
                        draw_signal_with::<Plain>(
                            &mut plain, &mask, width, height, &g, &frame, scratch,
                        );
                        #[cfg(target_arch = "x86_64")]
                        {
                            use crate::win32_overlay_lanes::Sse2;
                            let mut sse2 = empty.clone();
                            draw_signal_with::<Sse2>(
                                &mut sse2, &mask, width, height, &g, &frame, scratch,
                            );
                            assert!(sse2 == plain, "SSE2 differs: {width} {frame:?}");
                            if is_x86_feature_detected!("avx2") {
                                let mut avx2 = empty.clone();
                                // SAFETY: AVX2 was detected.
                                unsafe {
                                    draw_signal_avx2(
                                        &mut avx2, &mask, width, height, &g, &frame, scratch,
                                    );
                                }
                                assert!(avx2 == plain, "AVX2 differs: {width} {frame:?}");
                            }
                        }
                        // Strokes never reach past the capsule or thin it out.
                        for ((after, before), cover) in
                            plain.chunks(4).zip(empty.chunks(4)).zip(&mask)
                        {
                            assert!(*cover > 0 || after == before);
                            assert!(before[3] != 255 || after[3] == 255);
                        }
                    });
                }
            }
        }
    }
}
