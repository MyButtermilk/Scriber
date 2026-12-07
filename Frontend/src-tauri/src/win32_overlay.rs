//! Native Win32 layered-window recording overlay pill.
//!
//! Renders the floating dictation status pill directly via `UpdateLayeredWindow`
//! and a premultiplied 32-bit BGRA DIB section, eliminating the dedicated
//! WebView2 renderer/GPU footprint in tray-idle and during dictation.

#[cfg(all(not(test), windows))]
mod imp {
    use std::ffi::c_void;
    use std::ptr::{null, null_mut};
    use std::sync::atomic::{AtomicIsize, Ordering};
    use std::sync::{mpsc, Mutex, OnceLock};
    use std::time::Instant;

    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
    use windows_sys::Win32::Graphics::Gdi::{
        CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, ReleaseDC,
        SelectObject, AC_SRC_ALPHA, AC_SRC_OVER, BITMAPINFO, BITMAPINFOHEADER, BI_RGB,
        BLENDFUNCTION, DIB_RGB_COLORS, HBITMAP, HDC,
    };
    use windows_sys::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, IsWindowVisible, KillTimer,
        PostMessageW, RegisterClassExW, SetTimer, SetWindowPos, ShowWindow, SystemParametersInfoW,
        TranslateMessage, UpdateLayeredWindow, HWND_TOPMOST, MA_NOACTIVATE, MSG, SPI_GETWORKAREA,
        SWP_NOACTIVATE, SWP_NOSIZE, SW_HIDE, SW_SHOWNOACTIVATE, ULW_ALPHA, WM_APP, WM_DESTROY,
        WM_LBUTTONUP, WM_MOUSEACTIVATE, WM_TIMER, WNDCLASSEXW, WS_EX_LAYERED, WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
    };

    const PILL_WIDTH: i32 = 256;
    const PILL_HEIGHT: i32 = 76;
    const BOTTOM_MARGIN: i32 = 12;
    const TIMER_ID: usize = 1;
    const FRAME_INTERVAL_MS: u32 = 33;
    const WM_OVERLAY_SYNC: u32 = WM_APP + 1;

    #[derive(Clone)]
    struct Snapshot {
        visible: bool,
        mode: String,
        rms: f32,
        on_click_stop: Option<fn()>,
    }

    impl Default for Snapshot {
        fn default() -> Self {
            Self {
                visible: false,
                mode: "hidden".to_string(),
                rms: 0.0,
                on_click_stop: None,
            }
        }
    }

    struct OverlayRuntime {
        hwnd: AtomicIsize,
        snapshot: Mutex<Snapshot>,
        sync_reply: Mutex<Option<mpsc::SyncSender<bool>>>,
    }

    static RUNTIME: OnceLock<Result<OverlayRuntime, String>> = OnceLock::new();

    struct Surface {
        hdc: HDC,
        bitmap: HBITMAP,
        old_obj: *mut c_void,
        bits: *mut u8,
        width: i32,
        height: i32,
        started_at: Instant,
        smoothed_rms: f32,
        timer_active: bool,
    }

    impl Surface {
        unsafe fn new(width: i32, height: i32) -> Result<Self, String> {
            let screen_dc = GetDC(null_mut());
            let mem_dc = CreateCompatibleDC(screen_dc);
            ReleaseDC(null_mut(), screen_dc);
            if mem_dc.is_null() {
                return Err("CreateCompatibleDC failed".to_string());
            }

            let bmi = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: width,
                    biHeight: -height, // top-down DIB
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB,
                    ..Default::default()
                },
                ..Default::default()
            };

            let mut raw_bits: *mut c_void = null_mut();
            let bitmap =
                CreateDIBSection(mem_dc, &bmi, DIB_RGB_COLORS, &mut raw_bits, null_mut(), 0);
            if bitmap.is_null() || raw_bits.is_null() {
                DeleteDC(mem_dc);
                return Err("CreateDIBSection failed".to_string());
            }
            let old_obj = SelectObject(mem_dc, bitmap);
            Ok(Self {
                hdc: mem_dc,
                bitmap,
                old_obj,
                bits: raw_bits as *mut u8,
                width,
                height,
                started_at: Instant::now(),
                smoothed_rms: 0.0,
                timer_active: false,
            })
        }

        unsafe fn present(&mut self, hwnd: HWND, mode: &str, target_rms: f32) {
            self.smoothed_rms = self.smoothed_rms * 0.65 + target_rms.clamp(0.0, 1.0) * 0.35;
            let phase = self.started_at.elapsed().as_secs_f32();
            let byte_len = (self.width as usize) * (self.height as usize) * 4;
            let slice = std::slice::from_raw_parts_mut(self.bits, byte_len);
            super::render_pill_pixels(
                slice,
                self.width,
                self.height,
                mode,
                phase,
                self.smoothed_rms,
            );

            let (x, y) = work_area_position(self.width, self.height);
            let dst_pt = POINT { x, y };
            let src_pt = POINT { x: 0, y: 0 };
            let size = SIZE {
                cx: self.width,
                cy: self.height,
            };
            let blend = BLENDFUNCTION {
                BlendOp: AC_SRC_OVER as u8,
                BlendFlags: 0,
                SourceConstantAlpha: 255,
                AlphaFormat: AC_SRC_ALPHA as u8,
            };

            let screen_dc = GetDC(null_mut());
            let _ = UpdateLayeredWindow(
                hwnd, screen_dc, &dst_pt, &size, self.hdc, &src_pt, 0, &blend, ULW_ALPHA,
            );
            ReleaseDC(null_mut(), screen_dc);
        }
    }

    impl Drop for Surface {
        fn drop(&mut self) {
            unsafe {
                if !self.hdc.is_null() {
                    if !self.old_obj.is_null() {
                        SelectObject(self.hdc, self.old_obj);
                    }
                    if !self.bitmap.is_null() {
                        DeleteObject(self.bitmap);
                    }
                    DeleteDC(self.hdc);
                }
            }
        }
    }

    thread_local! {
        static THREAD_SURFACE: std::cell::RefCell<Option<Surface>> = const { std::cell::RefCell::new(None) };
    }

    fn work_area_position(width: i32, height: i32) -> (i32, i32) {
        let mut rect = RECT {
            left: 0,
            top: 0,
            right: 1920,
            bottom: 1040,
        };
        unsafe {
            let _ = SystemParametersInfoW(
                SPI_GETWORKAREA,
                0,
                (&mut rect as *mut RECT).cast::<c_void>(),
                0,
            );
        }
        let work_w = (rect.right - rect.left).max(width);
        let work_h = (rect.bottom - rect.top).max(height);
        let x = rect.left + (work_w - width) / 2;
        let y = rect.top + (work_h - height - BOTTOM_MARGIN).max(0);
        (x, y)
    }

    fn utf16_null(text: &str) -> Vec<u16> {
        text.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn runtime_ref() -> Result<&'static OverlayRuntime, String> {
        RUNTIME
            .get_or_init(start_overlay_thread)
            .as_ref()
            .map_err(Clone::clone)
    }

    fn start_overlay_thread() -> Result<OverlayRuntime, String> {
        let (ready_tx, ready_rx) = mpsc::sync_channel::<Result<isize, String>>(1);
        std::thread::Builder::new()
            .name("scriber-win32-overlay".to_string())
            .spawn(move || unsafe {
                let hinstance = GetModuleHandleW(null());
                let class_name = utf16_null("ScriberNativeOverlayPill");
                let wc = WNDCLASSEXW {
                    cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
                    lpfnWndProc: Some(overlay_wnd_proc),
                    hInstance: hinstance,
                    lpszClassName: class_name.as_ptr(),
                    ..Default::default()
                };
                if RegisterClassExW(&wc) == 0 {
                    let _ = ready_tx.send(Err("RegisterClassExW failed".to_string()));
                    return;
                }
                let (x, y) = work_area_position(PILL_WIDTH, PILL_HEIGHT);
                let title = utf16_null("Scriber Recording Overlay");
                let ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
                let hwnd = CreateWindowExW(
                    ex_style,
                    class_name.as_ptr(),
                    title.as_ptr(),
                    WS_POPUP,
                    x,
                    y,
                    PILL_WIDTH,
                    PILL_HEIGHT,
                    null_mut(),
                    null_mut(),
                    hinstance,
                    null(),
                );
                if hwnd.is_null() {
                    let _ = ready_tx.send(Err("CreateWindowExW failed".to_string()));
                    return;
                }
                match Surface::new(PILL_WIDTH, PILL_HEIGHT) {
                    Ok(surface) => {
                        THREAD_SURFACE.with(|cell| {
                            *cell.borrow_mut() = Some(surface);
                        });
                    }
                    Err(err) => {
                        let _ = ready_tx.send(Err(err));
                        return;
                    }
                }
                let _ = ready_tx.send(Ok(hwnd as isize));

                let mut msg: MSG = std::mem::zeroed();
                while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
                    TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
                THREAD_SURFACE.with(|cell| {
                    *cell.borrow_mut() = None;
                });
            })
            .map_err(|err| format!("failed to spawn Win32 overlay thread: {err}"))?;

        let hwnd_raw = ready_rx
            .recv_timeout(std::time::Duration::from_secs(3))
            .map_err(|_| "Win32 overlay initialization timed out".to_string())??;

        Ok(OverlayRuntime {
            hwnd: AtomicIsize::new(hwnd_raw),
            snapshot: Mutex::new(Snapshot::default()),
            sync_reply: Mutex::new(None),
        })
    }

    unsafe extern "system" fn overlay_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_MOUSEACTIVATE => MA_NOACTIVATE as isize,
            WM_LBUTTONUP => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    let snap = rt
                        .snapshot
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .clone();
                    if snap.visible && snap.mode == "recording" {
                        if let Some(callback) = snap.on_click_stop {
                            std::thread::spawn(callback);
                        }
                    }
                }
                0
            }
            WM_OVERLAY_SYNC => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    let snap = rt
                        .snapshot
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .clone();
                    THREAD_SURFACE.with(|cell| {
                        if let Some(surface) = cell.borrow_mut().as_mut() {
                            if snap.visible {
                                let (x, y) = work_area_position(surface.width, surface.height);
                                SetWindowPos(
                                    hwnd,
                                    HWND_TOPMOST,
                                    x,
                                    y,
                                    0,
                                    0,
                                    SWP_NOACTIVATE | SWP_NOSIZE,
                                );
                                surface.present(hwnd, &snap.mode, snap.rms);
                                ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                                if !surface.timer_active {
                                    SetTimer(hwnd, TIMER_ID, FRAME_INTERVAL_MS, None);
                                    surface.timer_active = true;
                                }
                            } else {
                                if surface.timer_active {
                                    KillTimer(hwnd, TIMER_ID);
                                    surface.timer_active = false;
                                }
                                surface.smoothed_rms = 0.0;
                                ShowWindow(hwnd, SW_HIDE);
                            }
                        }
                    });
                    let visible_now = IsWindowVisible(hwnd) != 0;
                    if let Some(tx) = rt
                        .sync_reply
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .take()
                    {
                        let _ = tx.send(visible_now);
                    }
                }
                0
            }
            WM_TIMER => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    let snap = rt
                        .snapshot
                        .lock()
                        .unwrap_or_else(|p| p.into_inner())
                        .clone();
                    if snap.visible {
                        THREAD_SURFACE.with(|cell| {
                            if let Some(surface) = cell.borrow_mut().as_mut() {
                                surface.present(hwnd, &snap.mode, snap.rms);
                            }
                        });
                    }
                }
                0
            }
            WM_DESTROY => 0,
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    pub fn ensure_created(on_click_stop: fn()) -> Result<(), String> {
        let rt = runtime_ref()?;
        let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
        snap.on_click_stop = Some(on_click_stop);
        Ok(())
    }

    pub fn sync_visibility(
        visible: bool,
        mode: &str,
        rms: f64,
        on_click_stop: fn(),
    ) -> Result<bool, String> {
        let rt = runtime_ref()?;
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if hwnd.is_null() {
            return Err("Win32 overlay HWND unavailable".to_string());
        }
        let (tx, rx) = mpsc::sync_channel(1);
        {
            let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
            snap.visible = visible;
            snap.mode = mode.to_string();
            snap.rms = rms as f32;
            snap.on_click_stop = Some(on_click_stop);
        }
        {
            let mut slot = rt.sync_reply.lock().unwrap_or_else(|p| p.into_inner());
            *slot = Some(tx);
        }
        unsafe {
            if PostMessageW(hwnd, WM_OVERLAY_SYNC, 0, 0) == 0 {
                return Err("PostMessageW to Win32 overlay failed".to_string());
            }
        }
        rx.recv_timeout(std::time::Duration::from_secs(2))
            .map_err(|_| "Win32 overlay sync timed out".to_string())
    }

    pub fn update_rms(rms: f64) {
        if let Some(Ok(rt)) = RUNTIME.get() {
            let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
            snap.rms = rms as f32;
        }
    }

    pub fn is_visible() -> Option<bool> {
        let rt = RUNTIME.get()?.as_ref().ok()?;
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if hwnd.is_null() {
            return Some(false);
        }
        Some(unsafe { IsWindowVisible(hwnd) != 0 })
    }
}

#[cfg(all(not(test), windows))]
pub use imp::{ensure_created, is_visible, sync_visibility, update_rms};

/// Render one premultiplied BGRA frame of the floating recording pill.
/// Exposed unconditionally so pure-Rust unit tests verify pixel math on every platform.
#[allow(dead_code)]
pub fn render_pill_pixels(
    buf: &mut [u8],
    width: i32,
    height: i32,
    mode: &str,
    phase: f32,
    rms: f32,
) {
    let w = width as f32;
    let h = height as f32;
    let pad_x = 12.0_f32;
    let pad_y = 14.0_f32;
    let pill_w = w - pad_x * 2.0;
    let pill_h = h - pad_y * 2.0;
    let cx = w * 0.5;
    let cy = h * 0.5;
    let half_w = pill_w * 0.5;
    let half_h = pill_h * 0.5;
    let radius = half_h;

    // Indicator dot color & pulse
    let pulse = 0.5 + 0.5 * (phase * 4.2).sin();
    let (dot_r, dot_g, dot_b) = match mode {
        "recording" => (239.0_f32, 68.0_f32, 68.0_f32),
        "transcribing" => (99.0_f32, 102.0_f32, 241.0_f32),
        "error" => (244.0_f32, 63.0_f32, 94.0_f32),
        _ => (245.0_f32, 158.0_f32, 11.0_f32),
    };
    let dot_cx = pad_x + 24.0;
    let dot_cy = cy;
    let dot_r_px = 5.0
        + if mode == "recording" {
            rms * 1.4
        } else {
            pulse * 0.6
        };

    // Precompute 15 reactive bar half-heights
    const BAR_COUNT: usize = 15;
    let mut bar_half_h = [4.0_f32; BAR_COUNT];
    let mut bar_alpha = [0.85_f32; BAR_COUNT];
    for (idx, (hh, ba)) in bar_half_h.iter_mut().zip(bar_alpha.iter_mut()).enumerate() {
        let norm = idx as f32 / (BAR_COUNT - 1) as f32;
        let center_weight = 1.0 - (norm - 0.5).abs() * 1.55;
        let weight = center_weight.clamp(0.28, 1.0);
        match mode {
            "recording" => {
                let harmonic = (phase * 7.5 + idx as f32 * 0.72).sin().abs();
                let energy = (rms * 3.8).clamp(0.0, 1.0);
                let amp = (0.14 + energy * 0.86 * (0.45 + 0.55 * harmonic)) * weight;
                *hh = 3.0 + amp * 13.5;
                *ba = 0.65 + amp * 0.35;
            }
            "transcribing" => {
                let wave = 0.5 + 0.5 * (phase * 5.2 - idx as f32 * 0.45).sin();
                *hh = 3.5 + wave * 9.5 * weight;
                *ba = 0.50 + wave * 0.48;
            }
            "error" => {
                *hh = 3.5;
                *ba = 0.70;
            }
            _ => {
                let breath = 0.5 + 0.5 * (phase * 3.0 + idx as f32 * 0.35).sin();
                *hh = 3.0 + breath * 5.0 * weight;
                *ba = 0.45 + breath * 0.35;
            }
        }
    }

    let bars_left = pad_x + 48.0;
    let bars_span = pill_w - 68.0;
    let bar_step = bars_span / (BAR_COUNT as f32);
    let bar_half_w = 1.8_f32;

    for y in 0..height {
        let py = y as f32 + 0.5;
        for x in 0..width {
            let px = x as f32 + 0.5;
            let dx = (px - cx).abs() - (half_w - radius);
            let dy = (py - cy).abs() - (half_h - radius);
            let sdf = dx.max(0.0).hypot(dy.max(0.0)) + dx.max(dy).min(0.0) - radius;

            let mut out_r = 0.0_f32;
            let mut out_g = 0.0_f32;
            let mut out_b = 0.0_f32;
            let mut out_a = 0.0_f32;

            // Soft drop shadow outside pill
            if sdf > -1.0 && sdf < 12.0 {
                let shadow_sdf = {
                    let sdy = (py - (cy + 3.0)).abs() - (half_h - radius);
                    dx.max(0.0).hypot(sdy.max(0.0)) + dx.max(sdy).min(0.0) - radius
                };
                if shadow_sdf < 11.0 {
                    let t = (1.0 - (shadow_sdf.max(0.0) / 11.0)).clamp(0.0, 1.0);
                    out_a = t * t * 0.32;
                }
            }

            // Pill fill + crisp 1px rim
            let fill_cov = (0.5 - sdf).clamp(0.0, 1.0);
            if fill_cov > 0.0 {
                let base_a = 0.94 * fill_cov;
                let (bg_r, bg_g, bg_b) = if mode == "error" {
                    (36.0_f32, 16.0_f32, 22.0_f32)
                } else {
                    (22.0_f32, 23.0_f32, 28.0_f32)
                };
                let rim = (1.0 - (sdf + 0.8).abs()).clamp(0.0, 1.0) * fill_cov;
                let (rim_r, rim_g, rim_b, rim_a) = if mode == "error" {
                    (244.0_f32, 63.0_f32, 94.0_f32, 0.55 * rim)
                } else {
                    (255.0_f32, 255.0_f32, 255.0_f32, 0.16 * rim)
                };
                out_r = bg_r * (1.0 - rim_a) + rim_r * rim_a;
                out_g = bg_g * (1.0 - rim_a) + rim_g * rim_a;
                out_b = bg_b * (1.0 - rim_a) + rim_b * rim_a;
                out_a = base_a.max(out_a);

                // Status dot + halo
                let dist_dot = (px - dot_cx).hypot(py - dot_cy);
                if dist_dot < dot_r_px + 7.0 {
                    let halo = (1.0 - (dist_dot / (dot_r_px + 7.0))).clamp(0.0, 1.0);
                    let halo_a = halo * halo * (0.28 + 0.14 * pulse);
                    out_r = out_r * (1.0 - halo_a) + dot_r * halo_a;
                    out_g = out_g * (1.0 - halo_a) + dot_g * halo_a;
                    out_b = out_b * (1.0 - halo_a) + dot_b * halo_a;
                    let core_cov = (dot_r_px + 0.5 - dist_dot).clamp(0.0, 1.0);
                    if core_cov > 0.0 {
                        out_r = out_r * (1.0 - core_cov) + dot_r * core_cov;
                        out_g = out_g * (1.0 - core_cov) + dot_g * core_cov;
                        out_b = out_b * (1.0 - core_cov) + dot_b * core_cov;
                    }
                }

                // Waveform bars
                if px >= bars_left - 4.0 && px <= bars_left + bars_span + 4.0 {
                    let rel = (px - bars_left) / bar_step;
                    let idx = rel.floor() as isize;
                    if idx >= 0 && (idx as usize) < BAR_COUNT {
                        let bar_cx = bars_left + (idx as f32 + 0.5) * bar_step;
                        let bx = (px - bar_cx).abs() - bar_half_w;
                        let by = (py - cy).abs() - (bar_half_h[idx as usize] - bar_half_w).max(0.0);
                        let bsdf =
                            bx.max(0.0).hypot(by.max(0.0)) + bx.max(by).min(0.0) - bar_half_w;
                        let bar_cov = (0.5 - bsdf).clamp(0.0, 1.0) * bar_alpha[idx as usize];
                        if bar_cov > 0.0 {
                            let (br, bg, bb) = match mode {
                                "transcribing" => (129.0_f32, 140.0_f32, 248.0_f32),
                                "error" => (251.0_f32, 113.0_f32, 133.0_f32),
                                _ => (244.0_f32, 244.0_f32, 245.0_f32),
                            };
                            out_r = out_r * (1.0 - bar_cov) + br * bar_cov;
                            out_g = out_g * (1.0 - bar_cov) + bg * bar_cov;
                            out_b = out_b * (1.0 - bar_cov) + bb * bar_cov;
                        }
                    }
                }
            }

            let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
            let a = out_a.clamp(0.0, 1.0);
            buf[offset] = (out_b.clamp(0.0, 255.0) * a).round() as u8;
            buf[offset + 1] = (out_g.clamp(0.0, 255.0) * a).round() as u8;
            buf[offset + 2] = (out_r.clamp(0.0, 255.0) * a).round() as u8;
            buf[offset + 3] = (a * 255.0).round() as u8;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn render_pill_pixels_produces_opaque_center_and_transparent_corners() {
        let mut buf = vec![0u8; 256 * 76 * 4];
        render_pill_pixels(&mut buf, 256, 76, "recording", 0.5, 0.4);
        // Corner (0,0) must be transparent
        assert_eq!(buf[3], 0);
        // Center (128, 38) must be opaque
        let center_alpha = buf[(38 * 256 + 128) * 4 + 3];
        assert!(center_alpha > 200, "center alpha was {center_alpha}");
    }
}
