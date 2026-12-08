//! Pure-Rust HiDPI pixel renderer for the native Win32 recording overlay pill.
//!
//! Implements all three Scriber visualizer styles (`bars`, `energy_wave`,
//! `blue_flame`) with pre-rendered static capsule backdrops, exact analytical
//! anti-aliased curve rasterization, additive glow blending, and zero runtime
//! heap allocations per frame.

#![cfg_attr(any(test, not(windows)), allow(dead_code))]

use std::f32::consts::{PI, TAU};

pub const DEFAULT_VISUALIZER_BAR_COUNT: usize = 45;
pub const MIN_VISUALIZER_BAR_COUNT: usize = 16;
pub const MAX_VISUALIZER_BAR_COUNT: usize = 128;

const OVERLAY_RMS_NOISE_FLOOR: f32 = 0.00003;
const OVERLAY_RMS_DISPLAY_SCALE: f32 = 90.0;
const ENERGY_WAVE_FOCUS: f32 = 0.46;
const ENERGY_WAVE_STRAND_COUNT: usize = 9;
const BLUE_FLAME_STRAND_COUNT: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum VisualizerStyle {
    #[default]
    Bars,
    EnergyWave,
    BlueFlame,
}

impl VisualizerStyle {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "energy_wave" => Self::EnergyWave,
            "blue_flame" => Self::BlueFlame,
            _ => Self::Bars,
        }
    }

    #[allow(dead_code)]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Bars => "bars",
            Self::EnergyWave => "energy_wave",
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
    ((level - OVERLAY_RMS_NOISE_FLOOR) * OVERLAY_RMS_DISPLAY_SCALE)
        .powf(0.72)
        .clamp(0.0, 1.0)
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
        33.0
    };
    let time_const = if safe_target > safe_current {
        65.0
    } else {
        380.0
    };
    let blend = 1.0 - (-safe_delta / time_const).exp();
    (safe_current + (safe_target - safe_current) * blend).clamp(0.0, 1.0)
}

#[derive(Debug, Clone, Copy)]
pub struct RenderFrameParams<'a> {
    pub mode: &'a str,
    pub style: VisualizerStyle,
    pub bar_count: usize,
    pub phase: f32,
    pub envelope: f32,
}

#[derive(Clone, Copy)]
struct PillGeometry {
    scale: f32,
    pad_x: f32,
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
        let scale = (w / 244.0).clamp(0.75, 3.0);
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
            pad_x,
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
    (ox * ox + oy * oy).sqrt() + dx.max(dy).min(0.0) - radius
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

/// Pre-render the static pill backdrop (drop shadow, style-matched gradient,
/// and 1px specular rim) for a given style or error state.
pub fn render_pill_background_for_style(
    buf: &mut [u8],
    width: i32,
    height: i32,
    style: VisualizerStyle,
    is_error: bool,
) {
    let g = PillGeometry::from_dims(width, height);
    let shadow_max = 15.0 * g.scale;
    let shadow_blur = 13.0 * g.scale;
    let shadow_offset_y = 4.0 * g.scale;
    let rim_width = (1.0 * g.scale).max(1.0);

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
                let (mut bg_r, mut bg_g, mut bg_b) = if is_error {
                    let mid = 1.0 - (norm_x - 0.5).abs() * 2.0;
                    (
                        lerp_f32(42.0, 59.0, mid),
                        lerp_f32(10.0, 13.0, mid),
                        lerp_f32(14.0, 20.0, mid),
                    )
                } else {
                    match style {
                        VisualizerStyle::Bars => {
                            // Deep obsidian pill matching `#000` with subtle depth
                            let mid = 1.0 - (norm_x - 0.5).abs() * 2.0;
                            (
                                lerp_f32(4.0, 9.0, mid),
                                lerp_f32(7.0, 14.0, mid),
                                lerp_f32(12.0, 23.0, mid),
                            )
                        }
                        VisualizerStyle::EnergyWave => {
                            // Exact ENERGY_PILL_BACKGROUND:
                            // #07131f -> #0a1c2d (28%) -> #0d263b (62%) -> #071522 + radial glow
                            let (r, g_c, b) = if norm_x < 0.28 {
                                let t = norm_x / 0.28;
                                (
                                    lerp_f32(7.0, 10.0, t),
                                    lerp_f32(19.0, 28.0, t),
                                    lerp_f32(31.0, 45.0, t),
                                )
                            } else if norm_x < 0.62 {
                                let t = (norm_x - 0.28) / 0.34;
                                (
                                    lerp_f32(10.0, 13.0, t),
                                    lerp_f32(28.0, 38.0, t),
                                    lerp_f32(45.0, 59.0, t),
                                )
                            } else {
                                let t = (norm_x - 0.62) / 0.38;
                                (
                                    lerp_f32(13.0, 7.0, t),
                                    lerp_f32(38.0, 21.0, t),
                                    lerp_f32(59.0, 34.0, t),
                                )
                            };
                            let gx = (norm_x - 0.66) / 0.36;
                            let gy = (norm_y - 0.50) / 0.88;
                            let glow = (1.0 - (gx * gx + gy * gy).sqrt()).clamp(0.0, 1.0);
                            let glow_a = glow * glow * 0.56;
                            (
                                lerp_f32(r, 40.0, glow_a),
                                lerp_f32(g_c, 91.0, glow_a),
                                lerp_f32(b, 132.0, glow_a),
                            )
                        }
                        VisualizerStyle::BlueFlame => {
                            // Exact BLUE_FLAME_PILL_BACKGROUND:
                            // linear-gradient(105deg, #040c18, #081a30 58%, #061021)
                            let diag = (norm_x * 0.92 + norm_y * 0.08).clamp(0.0, 1.0);
                            if diag < 0.58 {
                                let t = diag / 0.58;
                                (
                                    lerp_f32(4.0, 8.0, t),
                                    lerp_f32(12.0, 26.0, t),
                                    lerp_f32(24.0, 48.0, t),
                                )
                            } else {
                                let t = (diag - 0.58) / 0.42;
                                (
                                    lerp_f32(8.0, 6.0, t),
                                    lerp_f32(26.0, 16.0, t),
                                    lerp_f32(48.0, 33.0, t),
                                )
                            }
                        }
                    }
                };

                let rim =
                    (1.0 - ((sdf + 0.75 * rim_width).abs() / rim_width)).clamp(0.0, 1.0) * fill_cov;
                let (rim_r, rim_g, rim_b, rim_a) = if is_error {
                    (248.0_f32, 113.0_f32, 113.0_f32, 0.38 * rim)
                } else {
                    let top_boost = 0.09 + 0.09 * (1.0 - norm_y);
                    (255.0_f32, 255.0_f32, 255.0_f32, top_boost * rim)
                };
                bg_r = lerp_f32(bg_r, rim_r, rim_a);
                bg_g = lerp_f32(bg_g, rim_g, rim_a);
                bg_b = lerp_f32(bg_b, rim_b, rim_a);

                let body_a = 0.97 * fill_cov;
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

/// Backward-compatible helper using `EnergyWave` backdrop.
#[allow(dead_code)]
pub fn render_pill_background(buf: &mut [u8], width: i32, height: i32, is_error: bool) {
    render_pill_background_for_style(buf, width, height, VisualizerStyle::EnergyWave, is_error);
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
    // 0.00: rgba(225,179,105,0.82), 0.34: #f6cf8c, 0.46: #fff3dc,
    // 0.72: #dfbd83, 1.00: rgba(195,207,205,0.46)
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

fn render_energy_wave_field(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    mode: &str,
    phase: f32,
    envelope: f32,
) {
    let pulse = 0.5 + 0.5 * (phase * 4.0).sin();
    let (energy, wave_phase) = match mode {
        "recording" => (envelope.max(0.08), phase * 8.2),
        "transcribing" => (0.36 + 0.14 * pulse, phase * 10.5),
        _ => (0.14 + 0.08 * pulse, phase * 4.2),
    };

    let plot_h = g.pill_h * 0.72;
    let plot_y = g.cy - plot_h * 0.5;
    let x0 = (g.pill_left.floor() as i32).max(0);
    let x1 = ((g.pill_left + g.pill_w).ceil() as i32).min(width - 1);
    let halo_r = 1.9 * g.scale;
    let core_r = 0.62 * g.scale;
    let y_margin = (halo_r + 1.5).ceil() as i32;
    let inv_w = 1.0 / g.pill_w.max(1.0);
    let center_strand = (ENERGY_WAVE_STRAND_COUNT - 1) as f32 * 0.5;

    for strand in 0..ENERGY_WAVE_STRAND_COUNT {
        let visibility = energy_wave_strand_visibility(strand, energy);
        if visibility <= 0.01 {
            continue;
        }
        let strand_offset = (strand as f32 - center_strand) / center_strand;
        let is_core = strand == ENERGY_WAVE_STRAND_COUNT / 2;
        let halo_base_a = visibility * 0.11 * (0.44 + energy * 0.56);
        let core_base_a =
            visibility * 0.90 * (0.50 + energy * 0.50) * if is_core { 1.0 } else { 0.94 };

        for x in x0..=x1 {
            let px = x as f32 + 0.5;
            let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
            let p_prev = ((px - 1.0 - g.pill_left) * inv_w).clamp(0.0, 1.0);
            let p_next = ((px + 1.0 - g.pill_left) * inv_w).clamp(0.0, 1.0);

            let yc = plot_y + energy_wave_y_at(p, plot_h, energy, wave_phase, strand_offset);
            let y_prev =
                plot_y + energy_wave_y_at(p_prev, plot_h, energy, wave_phase, strand_offset);
            let y_next =
                plot_y + energy_wave_y_at(p_next, plot_h, energy, wave_phase, strand_offset);
            let slope = (y_next - y_prev) * 0.5;
            let inv_norm = 1.0 / (1.0 + slope * slope).sqrt();

            let (cr, cg, cb, ca) = energy_wave_color(p);
            let y_start = (yc.floor() as i32 - y_margin).max(0);
            let y_end = (yc.ceil() as i32 + y_margin).min(height - 1);

            for y in y_start..=y_end {
                let py = y as f32 + 0.5;
                let dist = (py - yc).abs() * inv_norm;
                if dist >= halo_r + 0.5 {
                    continue;
                }
                let mask = g.capsule_coverage(px, py);
                if mask <= 0.002 {
                    continue;
                }
                let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                if dist < halo_r {
                    let h = 1.0 - dist / halo_r;
                    let ha = h * h * halo_base_a * ca * mask;
                    blend_add_premul(buf, offset, cr, cg, cb, ha);
                }
                let core_cov = (core_r + 0.5 - dist).clamp(0.0, 1.0);
                if core_cov > 0.002 {
                    blend_over_premul(buf, offset, cr, cg, cb, core_cov * core_base_a * ca * mask);
                }
            }
        }
    }

    // Golden additive focal-node glow at ENERGY_WAVE_FOCUS
    let focus_x = g.pill_left + g.pill_w * ENERGY_WAVE_FOCUS;
    let focus_y = g.cy;
    let focus_r = 6.2 * g.scale;
    let focus_a = 0.22 + energy * 0.38;
    let fx0 = ((focus_x - focus_r).floor() as i32).max(0);
    let fx1 = ((focus_x + focus_r).ceil() as i32).min(width - 1);
    let fy0 = ((focus_y - focus_r).floor() as i32).max(0);
    let fy1 = ((focus_y + focus_r).ceil() as i32).min(height - 1);
    for y in fy0..=fy1 {
        let py = y as f32 + 0.5;
        let dy = py - focus_y;
        for x in fx0..=fx1 {
            let px = x as f32 + 0.5;
            let dx = px - focus_x;
            let d = (dx * dx + dy * dy).sqrt();
            if d >= focus_r {
                continue;
            }
            let mask = g.capsule_coverage(px, py);
            if mask <= 0.002 {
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
            blend_add_premul(buf, offset, fr, fg, fb, fa * focus_a * mask);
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
    // #267cff -> #519dff (46%) -> #185cea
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
    // #40a8ff -> #b5faff (56%) -> #32c7ec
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

fn render_blue_flame_field(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    mode: &str,
    phase: f32,
    envelope: f32,
) {
    let pulse = 0.5 + 0.5 * (phase * 4.0).sin();
    let (energy, flame_phase) = match mode {
        "recording" => (envelope.max(0.12), phase * 1.8),
        "transcribing" => (0.46 + 0.14 * pulse, phase * 2.4),
        _ => (0.22 + 0.08 * pulse, phase * 1.1),
    };

    let x0 = (g.pill_left.floor() as i32).max(0);
    let x1 = ((g.pill_left + g.pill_w).ceil() as i32).min(width - 1);
    let inv_w = 1.0 / g.pill_w.max(1.0);

    for strand in 0..BLUE_FLAME_STRAND_COUNT {
        let depth = strand as f32 / (BLUE_FLAME_STRAND_COUNT - 1) as f32;
        let is_cyan = strand % 3 == 0;
        let halo_r = (2.2 + depth * 1.6) * 0.68 * g.scale;
        let core_r = (if is_cyan { 0.72 } else { 0.52 }) * g.scale;
        let halo_a = energy * (0.042 + depth * 0.024);
        let core_a = energy * (0.26 + depth * 0.42);
        let y_margin = (halo_r + 1.5).ceil() as i32;

        for x in x0..=x1 {
            let px = x as f32 + 0.5;
            let p = ((px - g.pill_left) * inv_w).clamp(0.0, 1.0);
            let p_prev = ((px - 1.0 - g.pill_left) * inv_w).clamp(0.0, 1.0);
            let p_next = ((px + 1.0 - g.pill_left) * inv_w).clamp(0.0, 1.0);

            let yc = g.pill_top + blue_flame_y_at(p, g.pill_h, energy, flame_phase, depth);
            let y_prev = g.pill_top + blue_flame_y_at(p_prev, g.pill_h, energy, flame_phase, depth);
            let y_next = g.pill_top + blue_flame_y_at(p_next, g.pill_h, energy, flame_phase, depth);
            let slope = (y_next - y_prev) * 0.5;
            let inv_norm = 1.0 / (1.0 + slope * slope).sqrt();

            let (br, bg, bb) = blue_flame_blue_color(p);
            let (cr, cg, cb) = if is_cyan {
                blue_flame_cyan_color(p)
            } else {
                (br, bg, bb)
            };

            let y_start = (yc.floor() as i32 - y_margin).max(0);
            let y_end = (yc.ceil() as i32 + y_margin).min(height - 1);

            for y in y_start..=y_end {
                let py = y as f32 + 0.5;
                let dist = (py - yc).abs() * inv_norm;
                if dist >= halo_r + 0.5 {
                    continue;
                }
                let mask = g.capsule_coverage(px, py);
                if mask <= 0.002 {
                    continue;
                }
                let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                if dist < halo_r {
                    let h = 1.0 - dist / halo_r;
                    blend_add_premul(buf, offset, br, bg, bb, h * h * halo_a * mask);
                }
                let core_cov = (core_r + 0.5 - dist).clamp(0.0, 1.0);
                if core_cov > 0.002 {
                    blend_add_premul(buf, offset, cr, cg, cb, core_cov * core_a * mask);
                }
            }
        }
    }
}

fn render_bars_visualizer(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    frame: &RenderFrameParams<'_>,
) {
    let mode = frame.mode;
    let phase = frame.phase;
    let envelope = frame.envelope;
    let count = clamp_bar_count(frame.bar_count);
    let bars_left = g.pad_x + 42.0 * g.scale;
    let bars_span = (g.pill_w - 54.0 * g.scale).max(60.0 * g.scale);
    let bar_step = bars_span / (count as f32);
    let bar_half_w = (bar_step * 0.36).clamp(0.55 * g.scale, 2.0 * g.scale);
    let bar_radius = bar_half_w.min(2.0 * g.scale);
    let max_half_h = (g.pill_h * 0.34).min(13.5 * g.scale);

    for idx in 0..count {
        let norm = idx as f32 / (count - 1).max(1) as f32;
        let center_dist = (norm - 0.5).abs() * 2.0;
        let weight = (1.0 - center_dist * center_dist * 0.60).clamp(0.32, 1.0);

        let (amp, alpha) = match mode {
            "recording" => {
                let h1 = (phase * 8.2 + idx as f32 * 0.52).sin();
                let h2 = (phase * 4.5 - idx as f32 * 0.85).cos();
                let harmonic = 0.5 + 0.5 * (h1 * 0.65 + h2 * 0.35);
                let a = (0.12 + envelope * 0.88 * (0.42 + 0.58 * harmonic)) * weight;
                (a, 0.84 + 0.16 * a)
            }
            "transcribing" => {
                let wave = 0.5 + 0.5 * (phase * 5.6 - idx as f32 * 0.38).sin();
                let a = (0.18 + wave * 0.66) * weight;
                (a, 0.64 + 0.36 * wave)
            }
            "error" => (0.20 * weight, 0.72),
            _ => {
                let breath = 0.5 + 0.5 * (phase * 3.2 + idx as f32 * 0.32).sin();
                let a = (0.14 + breath * 0.36) * weight;
                (a, 0.58 + 0.36 * breath)
            }
        };

        let min_half_h = 2.0 * g.scale;
        let half_h = (min_half_h + amp * (max_half_h - min_half_h)).max(bar_half_w);
        let (br, bg, bb) = match mode {
            "error" => (251.0_f32, 113.0_f32, 133.0_f32),
            "transcribing" => (
                lerp_f32(129.0, 191.0, amp),
                lerp_f32(140.0, 219.0, amp),
                lerp_f32(248.0, 254.0, amp),
            ),
            _ => {
                // Midnight Palette: #1E3A8A -> #3B82F6 -> #93C5FD
                if amp < 0.45 {
                    let t = amp / 0.45;
                    (
                        lerp_f32(30.0, 59.0, t),
                        lerp_f32(58.0, 130.0, t),
                        lerp_f32(138.0, 246.0, t),
                    )
                } else {
                    let t = (amp - 0.45) / 0.55;
                    (
                        lerp_f32(59.0, 147.0, t),
                        lerp_f32(130.0, 197.0, t),
                        lerp_f32(246.0, 253.0, t),
                    )
                }
            }
        };

        let bar_cx = bars_left + (idx as f32 + 0.5) * bar_step;
        let x0 = ((bar_cx - bar_half_w - 1.2).floor() as i32).max(0);
        let x1 = ((bar_cx + bar_half_w + 1.2).ceil() as i32).min(width - 1);
        let y0 = ((g.cy - half_h - 1.2).floor() as i32).max(0);
        let y1 = ((g.cy + half_h + 1.2).ceil() as i32).min(height - 1);

        for y in y0..=y1 {
            let py = y as f32 + 0.5;
            for x in x0..=x1 {
                let px = x as f32 + 0.5;
                let bsdf =
                    fast_sdf_rounded_box(px, py, bar_cx, g.cy, bar_half_w, half_h, bar_radius);
                let cov = (0.5 - bsdf).clamp(0.0, 1.0) * alpha;
                if cov > 0.002 {
                    let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                    blend_over_premul(buf, offset, br, bg, bb, cov);
                }
            }
        }
    }
}

fn render_left_emblem(
    buf: &mut [u8],
    width: i32,
    height: i32,
    g: &PillGeometry,
    mode: &str,
    style: VisualizerStyle,
    phase: f32,
) {
    let pulse = 0.5 + 0.5 * (phase * 4.0).sin();
    let emblem_cx = g.pad_x + 21.0 * g.scale;
    let emblem_cy = g.cy;
    let emblem_r = 15.0_f32 * g.scale;
    let pad_box = 3.0 * g.scale;
    let bx0 = ((emblem_cx - emblem_r - pad_box).floor() as i32).max(0);
    let bx1 = ((emblem_cx + emblem_r + pad_box).ceil() as i32).min(width - 1);
    let by0 = ((emblem_cy - emblem_r - pad_box).floor() as i32).max(0);
    let by1 = ((emblem_cy + emblem_r + pad_box).ceil() as i32).min(height - 1);
    let is_energy = style == VisualizerStyle::EnergyWave;

    for y in by0..=by1 {
        let py = y as f32 + 0.5;
        let dy = py - emblem_cy;
        for x in bx0..=bx1 {
            let px = x as f32 + 0.5;
            let dx = px - emblem_cx;
            let dist = (dx * dx + dy * dy).sqrt();
            let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;

            match mode {
                "recording" => {
                    // Solid coral-red stop button (#e74c3c) matching NativeRecordingOverlay,
                    // crisp above full-width energy wave and blue flame filaments.
                    let btn_cov = (emblem_r + 0.5 - dist).clamp(0.0, 1.0);
                    if btn_cov > 0.0 {
                        let r = lerp_f32(231.0, 240.0, pulse * 0.35);
                        let g_c = lerp_f32(76.0, 82.0, pulse * 0.35);
                        let b = lerp_f32(60.0, 66.0, pulse * 0.35);
                        blend_over_premul(buf, offset, r, g_c, b, 0.98 * btn_cov);
                        let ring_w = (1.0 * g.scale).max(1.0);
                        let ring = (1.0 - ((dist - (emblem_r - 0.5 * ring_w)).abs() / ring_w))
                            .clamp(0.0, 1.0);
                        if ring > 0.0 {
                            blend_over_premul(buf, offset, 255.0, 224.0, 220.0, 0.28 * ring);
                        }
                    }
                    let sq_sdf = fast_sdf_rounded_box(
                        px,
                        py,
                        emblem_cx,
                        emblem_cy,
                        5.2 * g.scale,
                        5.2 * g.scale,
                        2.0 * g.scale,
                    );
                    let sq_cov = (0.5 - sq_sdf).clamp(0.0, 1.0);
                    if sq_cov > 0.0 {
                        blend_over_premul(buf, offset, 255.0, 255.0, 255.0, 0.98 * sq_cov);
                    }
                }
                "transcribing" => {
                    let ring_dist = (dist - 8.5 * g.scale).abs();
                    let ring_cov = (1.6 * g.scale - ring_dist).clamp(0.0, 1.0);
                    if ring_cov > 0.0 {
                        let angle = dy.atan2(dx) - phase * 5.2;
                        let arc = (0.5 + 0.5 * angle.cos()).powf(1.6);
                        let (rr, rg, rb) = if is_energy {
                            (255.0, 238.0, 200.0)
                        } else {
                            (147.0, 197.0, 253.0)
                        };
                        blend_over_premul(buf, offset, rr, rg, rb, (0.20 + 0.80 * arc) * ring_cov);
                    }
                    let core = (3.2 * g.scale - dist).clamp(0.0, 1.0);
                    if core > 0.0 {
                        let (cr, cg, cb) = if is_energy {
                            (246.0, 207.0, 140.0)
                        } else {
                            (99.0, 102.0, 241.0)
                        };
                        blend_over_premul(buf, offset, cr, cg, cb, (0.62 + 0.34 * pulse) * core);
                    }
                }
                "error" => {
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
                _ => {
                    let halo_r = 13.0 * g.scale;
                    let (hr, hg, hb, cr, cg, cb) = if is_energy {
                        (246.0, 207.0, 140.0, 255.0, 243.0, 220.0)
                    } else {
                        (96.0, 165.0, 250.0, 147.0, 197.0, 253.0)
                    };
                    if dist < halo_r {
                        let halo = (1.0 - dist / halo_r).clamp(0.0, 1.0);
                        blend_over_premul(
                            buf,
                            offset,
                            hr,
                            hg,
                            hb,
                            halo * halo * (0.30 + 0.18 * pulse),
                        );
                    }
                    let core = ((5.2 + pulse * 0.8) * g.scale - dist).clamp(0.0, 1.0);
                    if core > 0.0 {
                        blend_over_premul(buf, offset, cr, cg, cb, 0.96 * core);
                    }
                }
            }
        }
    }
}

/// Draw the animated visualizer and left status/stop emblem on top of a
/// pre-rendered pill backdrop.
pub fn render_pill_dynamic_styled(
    buf: &mut [u8],
    width: i32,
    height: i32,
    frame: &RenderFrameParams<'_>,
) {
    let g = PillGeometry::from_dims(width, height);
    let env = frame.envelope.clamp(0.0, 1.0);

    if frame.mode == "error" {
        let error_frame = RenderFrameParams {
            mode: "error",
            style: frame.style,
            bar_count: 21,
            phase: frame.phase,
            envelope: env,
        };
        render_bars_visualizer(buf, width, height, &g, &error_frame);
        render_left_emblem(buf, width, height, &g, "error", frame.style, frame.phase);
        return;
    }

    match frame.style {
        VisualizerStyle::EnergyWave => {
            render_energy_wave_field(buf, width, height, &g, frame.mode, frame.phase, env);
        }
        VisualizerStyle::BlueFlame => {
            render_blue_flame_field(buf, width, height, &g, frame.mode, frame.phase, env);
        }
        VisualizerStyle::Bars => {
            let clamped_frame = RenderFrameParams {
                envelope: env,
                ..*frame
            };
            render_bars_visualizer(buf, width, height, &g, &clamped_frame);
        }
    }
    render_left_emblem(buf, width, height, &g, frame.mode, frame.style, frame.phase);
}

/// Render one complete premultiplied BGRA frame for a specific visualizer style.
#[allow(dead_code)]
pub fn render_pill_pixels_styled(
    buf: &mut [u8],
    width: i32,
    height: i32,
    frame: &RenderFrameParams<'_>,
) {
    render_pill_background_for_style(buf, width, height, frame.style, frame.mode == "error");
    render_pill_dynamic_styled(buf, width, height, frame);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn visualizer_style_parsing_and_bar_count_clamping() {
        assert_eq!(VisualizerStyle::parse("bars"), VisualizerStyle::Bars);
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
        let speech = overlay_visualizer_level_from_rms(0.01);
        assert!(speech > 0.7 && speech <= 1.0, "speech level was {speech}");

        let rising = advance_visualizer_envelope(0.0, 1.0, 33.0);
        let falling = advance_visualizer_envelope(1.0, 0.0, 33.0);
        assert!(rising > 0.35 && rising < 0.45);
        assert!(falling > 0.90 && falling < 0.94);
    }

    #[test]
    fn all_three_styles_render_opaque_capsule_and_transparent_corners() {
        for style in [
            VisualizerStyle::Bars,
            VisualizerStyle::EnergyWave,
            VisualizerStyle::BlueFlame,
        ] {
            let mut buf = vec![0u8; 244 * 72 * 4];
            let frame = RenderFrameParams {
                mode: "recording",
                style,
                bar_count: 45,
                phase: 1.2,
                envelope: 0.65,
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
    fn styles_produce_distinct_visual_outputs() {
        let mut bars = vec![0u8; 244 * 72 * 4];
        let mut energy = vec![0u8; 244 * 72 * 4];
        let mut flame = vec![0u8; 244 * 72 * 4];
        render_pill_pixels_styled(
            &mut bars,
            244,
            72,
            &RenderFrameParams {
                mode: "recording",
                style: VisualizerStyle::Bars,
                bar_count: 60,
                phase: 0.9,
                envelope: 0.7,
            },
        );
        render_pill_pixels_styled(
            &mut energy,
            244,
            72,
            &RenderFrameParams {
                mode: "recording",
                style: VisualizerStyle::EnergyWave,
                bar_count: 60,
                phase: 0.9,
                envelope: 0.7,
            },
        );
        render_pill_pixels_styled(
            &mut flame,
            244,
            72,
            &RenderFrameParams {
                mode: "recording",
                style: VisualizerStyle::BlueFlame,
                bar_count: 60,
                phase: 0.9,
                envelope: 0.7,
            },
        );
        assert_ne!(bars, energy);
        assert_ne!(energy, flame);
        assert_ne!(bars, flame);
    }

    #[test]
    fn background_plus_dynamic_matches_full_render_for_all_styles() {
        for style in [
            VisualizerStyle::Bars,
            VisualizerStyle::EnergyWave,
            VisualizerStyle::BlueFlame,
        ] {
            let mut full = vec![0u8; 318 * 94 * 4];
            let mut split = vec![0u8; 318 * 94 * 4];
            let frame = RenderFrameParams {
                mode: "recording",
                style,
                bar_count: 60,
                phase: 1.5,
                envelope: 0.55,
            };
            render_pill_pixels_styled(&mut full, 318, 94, &frame);
            render_pill_background_for_style(&mut split, 318, 94, style, false);
            render_pill_dynamic_styled(&mut split, 318, 94, &frame);
            assert_eq!(full, split, "split mismatch for {style:?}");
        }
    }
}
