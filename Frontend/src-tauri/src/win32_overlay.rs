//! Native Win32 layered-window recording overlay pill.
//!
//! Renders the floating dictation status pill directly via `UpdateLayeredWindow`
//! and a premultiplied 32-bit BGRA DIB section, eliminating the dedicated
//! WebView2 renderer/GPU footprint in tray-idle and during dictation.
//!
//! Static geometry (midnight-ocean gradient, radial sapphire glow, glass rim,
//! and layered drop shadow) is pre-rendered once per surface; each animation
//! frame copies that cached backdrop and rasterizes only the small left status
//! emblem and waveform bar bounding boxes.

#[cfg(all(not(test), windows))]
mod imp {
    use std::ffi::c_void;
    use std::ptr::{null, null_mut};
    use std::sync::atomic::{AtomicIsize, Ordering};
    use std::sync::{mpsc, Mutex, OnceLock};
    use std::time::Instant;

    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
    use windows_sys::Win32::Graphics::Gdi::{
        CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, GetDeviceCaps,
        ReleaseDC, SelectObject, AC_SRC_ALPHA, AC_SRC_OVER, BITMAPINFO, BITMAPINFOHEADER, BI_RGB,
        BLENDFUNCTION, DIB_RGB_COLORS, HBITMAP, HDC, LOGPIXELSX,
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

    const LOGICAL_PILL_WIDTH: f32 = 244.0;
    const LOGICAL_PILL_HEIGHT: f32 = 72.0;
    const LOGICAL_BOTTOM_MARGIN: f32 = 12.0;
    const TIMER_ID: usize = 1;
    const FRAME_INTERVAL_MS: u32 = 50;
    const WM_OVERLAY_SYNC: u32 = WM_APP + 1;

    fn system_dpi_scale() -> f32 {
        unsafe {
            let dc = GetDC(null_mut());
            if dc.is_null() {
                return 1.0;
            }
            let dpi = GetDeviceCaps(dc, LOGPIXELSX as i32);
            ReleaseDC(null_mut(), dc);
            if dpi <= 0 {
                1.0
            } else {
                (dpi as f32 / 96.0).clamp(1.0, 2.5)
            }
        }
    }

    fn physical_pill_size() -> (i32, i32, i32) {
        let scale = system_dpi_scale();
        let w = (LOGICAL_PILL_WIDTH * scale).round() as i32;
        let h = (LOGICAL_PILL_HEIGHT * scale).round() as i32;
        let margin = (LOGICAL_BOTTOM_MARGIN * scale).round() as i32;
        (w.max(244), h.max(72), margin.max(12))
    }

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
        base_bg_normal: Vec<u8>,
        base_bg_error: Vec<u8>,
        cached_pos: (i32, i32),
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

            let byte_len = (width as usize) * (height as usize) * 4;
            let mut base_bg_normal = vec![0u8; byte_len];
            let mut base_bg_error = vec![0u8; byte_len];
            super::render_pill_background(&mut base_bg_normal, width, height, false);
            super::render_pill_background(&mut base_bg_error, width, height, true);

            let (_, _, bottom_margin) = physical_pill_size();
            Ok(Self {
                hdc: mem_dc,
                bitmap,
                old_obj,
                bits: raw_bits as *mut u8,
                width,
                height,
                base_bg_normal,
                base_bg_error,
                cached_pos: work_area_position(width, height, bottom_margin),
                started_at: Instant::now(),
                smoothed_rms: 0.0,
                timer_active: false,
            })
        }

        unsafe fn present(&mut self, hwnd: HWND, mode: &str, target_rms: f32) {
            self.smoothed_rms = self.smoothed_rms * 0.62 + target_rms.clamp(0.0, 1.0) * 0.38;
            let phase = self.started_at.elapsed().as_secs_f32();
            let byte_len = (self.width as usize) * (self.height as usize) * 4;
            let slice = std::slice::from_raw_parts_mut(self.bits, byte_len);
            let backdrop = if mode == "error" {
                &self.base_bg_error
            } else {
                &self.base_bg_normal
            };
            slice.copy_from_slice(backdrop);
            super::render_pill_dynamic(
                slice,
                self.width,
                self.height,
                mode,
                phase,
                self.smoothed_rms,
            );

            let (x, y) = self.cached_pos;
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

    fn work_area_position(width: i32, height: i32, bottom_margin: i32) -> (i32, i32) {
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
        let y = rect.top + (work_h - height - bottom_margin).max(0);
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
                let (pill_w, pill_h, bottom_margin) = physical_pill_size();
                let (x, y) = work_area_position(pill_w, pill_h, bottom_margin);
                let title = utf16_null("Scriber Recording Overlay");
                let ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE;
                let hwnd = CreateWindowExW(
                    ex_style,
                    class_name.as_ptr(),
                    title.as_ptr(),
                    WS_POPUP,
                    x,
                    y,
                    pill_w,
                    pill_h,
                    null_mut(),
                    null_mut(),
                    hinstance,
                    null(),
                );
                if hwnd.is_null() {
                    let _ = ready_tx.send(Err("CreateWindowExW failed".to_string()));
                    return;
                }
                match Surface::new(pill_w, pill_h) {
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
                                let (_, _, bottom_margin) = physical_pill_size();
                                let (x, y) = work_area_position(
                                    surface.width,
                                    surface.height,
                                    bottom_margin,
                                );
                                surface.cached_pos = (x, y);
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

/// Pre-render the static midnight-ocean / crimson glass capsule backdrop
/// (drop shadow, horizontal + radial sapphire glow, and 1px specular rim).
/// Automatically scales geometry proportionally to physical pixel dimensions for crisp HiDPI.
#[allow(dead_code)]
pub fn render_pill_background(buf: &mut [u8], width: i32, height: i32, is_error: bool) {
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
    let radius = half_h;
    let shadow_max = 15.0 * scale;
    let shadow_blur = 13.0 * scale;
    let shadow_offset_y = 4.0 * scale;
    let rim_width = (1.0 * scale).max(1.0);

    for y in 0..height {
        let py = y as f32 + 0.5;
        let norm_y = ((py - (cy - half_h)) / pill_h).clamp(0.0, 1.0);
        for x in 0..width {
            let px = x as f32 + 0.5;
            let sdf = fast_sdf_rounded_box(px, py, cx, cy, half_w, half_h, radius);

            let mut out_r = 0.0_f32;
            let mut out_g = 0.0_f32;
            let mut out_b = 0.0_f32;
            let mut out_a = 0.0_f32;

            // Layered soft drop shadow matching NativeRecordingOverlay
            if sdf > -scale && sdf < shadow_max {
                let s1 = fast_sdf_rounded_box(
                    px,
                    py,
                    cx,
                    cy + shadow_offset_y,
                    half_w - scale,
                    half_h - scale,
                    radius - scale,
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
                let norm_x = ((px - (cx - half_w)) / pill_w).clamp(0.0, 1.0);
                let (mut bg_r, mut bg_g, mut bg_b) = if is_error {
                    let mid = 1.0 - (norm_x - 0.5).abs() * 2.0;
                    (
                        lerp_f32(40.0, 59.0, mid),
                        lerp_f32(9.0, 13.0, mid),
                        lerp_f32(13.0, 20.0, mid),
                    )
                } else {
                    let (r, g, b) = if norm_x < 0.62 {
                        let t = norm_x / 0.62;
                        (
                            lerp_f32(7.0, 13.0, t),
                            lerp_f32(19.0, 38.0, t),
                            lerp_f32(31.0, 59.0, t),
                        )
                    } else {
                        let t = (norm_x - 0.62) / 0.38;
                        (
                            lerp_f32(13.0, 7.0, t),
                            lerp_f32(38.0, 21.0, t),
                            lerp_f32(59.0, 34.0, t),
                        )
                    };
                    let gx = (norm_x - 0.66) / 0.42;
                    let gy = (norm_y - 0.50) / 0.85;
                    let glow = (1.0 - (gx * gx + gy * gy).sqrt()).clamp(0.0, 1.0);
                    let glow_a = glow * glow * 0.48;
                    (
                        lerp_f32(r, 40.0, glow_a),
                        lerp_f32(g, 91.0, glow_a),
                        lerp_f32(b, 132.0, glow_a),
                    )
                };

                // Subtle top specular sheen + crisp inner glass rim
                let rim =
                    (1.0 - ((sdf + 0.75 * rim_width).abs() / rim_width)).clamp(0.0, 1.0) * fill_cov;
                let (rim_r, rim_g, rim_b, rim_a) = if is_error {
                    (248.0_f32, 113.0_f32, 113.0_f32, 0.40 * rim)
                } else {
                    let top_boost = 0.10 + 0.10 * (1.0 - norm_y);
                    (255.0_f32, 255.0_f32, 255.0_f32, top_boost * rim)
                };
                bg_r = lerp_f32(bg_r, rim_r, rim_a);
                bg_g = lerp_f32(bg_g, rim_g, rim_a);
                bg_b = lerp_f32(bg_b, rim_b, rim_a);

                let body_a = 0.96 * fill_cov;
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

/// Draw ONLY the animated left status/stop emblem and 21 waveform bars on top
/// of a pre-rendered pill backdrop (touches ~15% of pixels, DPI-scaled).
#[allow(dead_code)]
pub fn render_pill_dynamic(
    buf: &mut [u8],
    width: i32,
    height: i32,
    mode: &str,
    phase: f32,
    rms: f32,
) {
    let w = width as f32;
    let h = height as f32;
    let scale = (w / 244.0).clamp(0.75, 3.0);
    let pad_x = 16.0_f32 * scale;
    let pad_y = 14.0_f32 * scale;
    let pill_w = (w - pad_x * 2.0).max(40.0 * scale);
    let pill_h = (h - pad_y * 2.0).max(24.0 * scale);
    let cy = h * 0.5 - 1.5 * scale;

    let pulse = 0.5 + 0.5 * (phase * 4.0).sin();

    // 1. Left status / clickable stop emblem
    let emblem_cx = pad_x + 21.0 * scale;
    let emblem_cy = cy;
    let emblem_r = 14.5_f32 * scale;
    let pad_box = 3.0 * scale;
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

            match mode {
                "recording" => {
                    // Vibrant crimson circular button + crisp pure-white rounded Stop square
                    let btn_cov = (emblem_r + 0.5 - dist).clamp(0.0, 1.0);
                    if btn_cov > 0.0 {
                        blend_over_premul(
                            buf,
                            offset,
                            239.0,
                            68.0,
                            68.0,
                            (0.24 + 0.08 * pulse) * btn_cov,
                        );
                        let ring_w = (1.1 * scale).max(1.0);
                        let ring = (1.0 - ((dist - (emblem_r - 0.6 * ring_w)).abs() / ring_w))
                            .clamp(0.0, 1.0);
                        if ring > 0.0 {
                            blend_over_premul(buf, offset, 252.0, 165.0, 165.0, 0.48 * ring);
                        }
                    }
                    let sq_sdf = fast_sdf_rounded_box(
                        px,
                        py,
                        emblem_cx,
                        emblem_cy,
                        5.0 * scale,
                        5.0 * scale,
                        2.1 * scale,
                    );
                    let sq_cov = (0.5 - sq_sdf).clamp(0.0, 1.0);
                    if sq_cov > 0.0 {
                        blend_over_premul(buf, offset, 255.0, 255.0, 255.0, 0.96 * sq_cov);
                    }
                }
                "transcribing" => {
                    let ring_dist = (dist - 8.5 * scale).abs();
                    let ring_cov = (1.6 * scale - ring_dist).clamp(0.0, 1.0);
                    if ring_cov > 0.0 {
                        let angle = dy.atan2(dx) - phase * 5.2;
                        let arc = (0.5 + 0.5 * angle.cos()).powf(1.6);
                        blend_over_premul(
                            buf,
                            offset,
                            147.0,
                            197.0,
                            253.0,
                            (0.18 + 0.80 * arc) * ring_cov,
                        );
                    }
                    let core = (3.2 * scale - dist).clamp(0.0, 1.0);
                    if core > 0.0 {
                        blend_over_premul(
                            buf,
                            offset,
                            99.0,
                            102.0,
                            241.0,
                            (0.60 + 0.35 * pulse) * core,
                        );
                    }
                }
                "error" => {
                    let circle_cov = (11.5 * scale - dist).clamp(0.0, 1.0);
                    if circle_cov > 0.0 {
                        blend_over_premul(buf, offset, 244.0, 63.0, 94.0, 0.92 * circle_cov);
                    }
                    let stem = fast_sdf_rounded_box(
                        px,
                        py,
                        emblem_cx,
                        emblem_cy - 2.2 * scale,
                        1.25 * scale,
                        3.6 * scale,
                        1.1 * scale,
                    );
                    let stem_cov = (0.5 - stem).clamp(0.0, 1.0);
                    let dot_d = (dx * dx + (py - (emblem_cy + 4.3 * scale)).powi(2)).sqrt();
                    let dot_cov = (1.55 * scale - dot_d).clamp(0.0, 1.0);
                    let glyph = stem_cov.max(dot_cov);
                    if glyph > 0.0 {
                        blend_over_premul(buf, offset, 255.0, 255.0, 255.0, glyph);
                    }
                }
                _ => {
                    let halo_r = 13.0 * scale;
                    if dist < halo_r {
                        let halo = (1.0 - dist / halo_r).clamp(0.0, 1.0);
                        blend_over_premul(
                            buf,
                            offset,
                            96.0,
                            165.0,
                            250.0,
                            halo * halo * (0.30 + 0.18 * pulse),
                        );
                    }
                    let core = ((5.2 + pulse * 0.8) * scale - dist).clamp(0.0, 1.0);
                    if core > 0.0 {
                        blend_over_premul(buf, offset, 147.0, 197.0, 253.0, 0.96 * core);
                    }
                }
            }
        }
    }

    // 2. Right waveform bars (21 slender Midnight-Palette rounded bars)
    const BAR_COUNT: usize = 21;
    let bars_left = pad_x + 44.0 * scale;
    let bars_span = (pill_w - 58.0 * scale).max(60.0 * scale);
    let bar_step = bars_span / (BAR_COUNT as f32);
    let bar_half_w = 1.3_f32 * scale;
    let max_half_h = (pill_h * 0.34).min(13.5 * scale);

    for idx in 0..BAR_COUNT {
        let norm = idx as f32 / (BAR_COUNT - 1) as f32;
        let center_dist = (norm - 0.5).abs() * 2.0;
        let weight = (1.0 - center_dist * center_dist * 0.62).clamp(0.32, 1.0);

        let (amp, alpha) = match mode {
            "recording" => {
                let h1 = (phase * 7.8 + idx as f32 * 0.62).sin();
                let h2 = (phase * 4.3 - idx as f32 * 0.95).cos();
                let harmonic = 0.5 + 0.5 * (h1 * 0.65 + h2 * 0.35);
                let energy = (rms * 4.2).clamp(0.0, 1.0);
                let a = (0.16 + energy * 0.84 * (0.40 + 0.60 * harmonic)) * weight;
                (a, 0.80 + 0.20 * a)
            }
            "transcribing" => {
                let wave = 0.5 + 0.5 * (phase * 5.6 - idx as f32 * 0.42).sin();
                let a = (0.20 + wave * 0.66) * weight;
                (a, 0.60 + 0.40 * wave)
            }
            "error" => (0.20 * weight, 0.72),
            _ => {
                let breath = 0.5 + 0.5 * (phase * 3.2 + idx as f32 * 0.34).sin();
                let a = (0.16 + breath * 0.36) * weight;
                (a, 0.55 + 0.38 * breath)
            }
        };

        let min_half_h = 2.3 * scale;
        let half_h = (min_half_h + amp * (max_half_h - min_half_h)).max(bar_half_w);
        let (br, bg, bb) = match mode {
            "error" => (251.0_f32, 113.0_f32, 133.0_f32),
            "transcribing" => (
                lerp_f32(129.0, 191.0, amp),
                lerp_f32(140.0, 219.0, amp),
                lerp_f32(248.0, 254.0, amp),
            ),
            _ => {
                // Radiant Midnight Palette: #3B82F6 (rest) -> #60A5FA (mid) -> #BFDBFE (peak)
                if amp < 0.5 {
                    let t = amp * 2.0;
                    (
                        lerp_f32(59.0, 96.0, t),
                        lerp_f32(130.0, 165.0, t),
                        lerp_f32(246.0, 250.0, t),
                    )
                } else {
                    let t = (amp - 0.5) * 2.0;
                    (
                        lerp_f32(96.0, 191.0, t),
                        lerp_f32(165.0, 219.0, t),
                        lerp_f32(250.0, 254.0, t),
                    )
                }
            }
        };

        let bar_cx = bars_left + (idx as f32 + 0.5) * bar_step;
        let x0 = ((bar_cx - bar_half_w - 1.5).floor() as i32).max(0);
        let x1 = ((bar_cx + bar_half_w + 1.5).ceil() as i32).min(width - 1);
        let y0 = ((cy - half_h - 1.5).floor() as i32).max(0);
        let y1 = ((cy + half_h + 1.5).ceil() as i32).min(height - 1);

        for y in y0..=y1 {
            let py = y as f32 + 0.5;
            for x in x0..=x1 {
                let px = x as f32 + 0.5;
                let bsdf = fast_sdf_rounded_box(px, py, bar_cx, cy, bar_half_w, half_h, bar_half_w);
                let cov = (0.5 - bsdf).clamp(0.0, 1.0) * alpha;
                if cov > 0.002 {
                    let offset = ((y as usize) * (width as usize) + (x as usize)) * 4;
                    blend_over_premul(buf, offset, br, bg, bb, cov);
                }
            }
        }
    }
}

/// Render one complete premultiplied BGRA frame of the floating recording pill.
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
    render_pill_background(buf, width, height, mode == "error");
    render_pill_dynamic(buf, width, height, mode, phase, rms);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn render_pill_pixels_produces_opaque_center_and_transparent_corners() {
        let mut buf = vec![0u8; 244 * 72 * 4];
        render_pill_pixels(&mut buf, 244, 72, "recording", 0.5, 0.4);
        // Corner (0,0) must be transparent
        assert_eq!(buf[3], 0);
        // Center (122, 34) must be opaque
        let center_alpha = buf[(34 * 244 + 122) * 4 + 3];
        assert!(center_alpha > 200, "center alpha was {center_alpha}");
    }

    #[test]
    fn render_pill_background_plus_dynamic_matches_full_render() {
        let mut full = vec![0u8; 244 * 72 * 4];
        let mut split = vec![0u8; 244 * 72 * 4];
        render_pill_pixels(&mut full, 244, 72, "transcribing", 1.2, 0.25);
        render_pill_background(&mut split, 244, 72, false);
        render_pill_dynamic(&mut split, 244, 72, "transcribing", 1.2, 0.25);
        assert_eq!(full, split);
    }
}
