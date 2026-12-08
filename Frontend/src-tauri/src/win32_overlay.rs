//! Native Win32 layered-window recording overlay pill.
//!
//! Renders the floating dictation status pill directly via `UpdateLayeredWindow`
//! and a premultiplied 32-bit BGRA DIB section, eliminating the dedicated
//! WebView2 renderer/GPU footprint in tray-idle and during dictation.
//!
//! Static geometry (style-matched gradients, radial sapphire glow, glass rim,
//! and layered drop shadow) is pre-rendered once per surface; each animation
//! frame copies the cached backdrop and rasterizes the active visualizer style
//! (`bars`, `energy_wave`, or `blue_flame`) plus the left status/stop emblem.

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

    use crate::win32_overlay_render::{
        advance_visualizer_envelope, clamp_bar_count, overlay_visualizer_level_from_rms,
        render_pill_background_for_style, render_pill_dynamic_styled, RenderFrameParams,
        VisualizerStyle, DEFAULT_VISUALIZER_BAR_COUNT,
    };

    const LOGICAL_PILL_WIDTH: f32 = 244.0;
    const LOGICAL_PILL_HEIGHT: f32 = 72.0;
    const LOGICAL_BOTTOM_MARGIN: f32 = 12.0;
    const TIMER_ID: usize = 1;
    const FRAME_INTERVAL_MS: u32 = 33;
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
        visualizer_style: VisualizerStyle,
        visualizer_bar_count: usize,
        on_click_stop: Option<fn()>,
    }

    impl Default for Snapshot {
        fn default() -> Self {
            Self {
                visible: false,
                mode: "hidden".to_string(),
                rms: 0.0,
                visualizer_style: VisualizerStyle::Bars,
                visualizer_bar_count: DEFAULT_VISUALIZER_BAR_COUNT,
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
        base_bg_bars: Vec<u8>,
        base_bg_energy: Vec<u8>,
        base_bg_blue_flame: Vec<u8>,
        base_bg_error: Vec<u8>,
        cached_pos: (i32, i32),
        started_at: Instant,
        last_present: Instant,
        envelope: f32,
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
            let mut base_bg_bars = vec![0u8; byte_len];
            let mut base_bg_energy = vec![0u8; byte_len];
            let mut base_bg_blue_flame = vec![0u8; byte_len];
            let mut base_bg_error = vec![0u8; byte_len];
            render_pill_background_for_style(
                &mut base_bg_bars,
                width,
                height,
                VisualizerStyle::Bars,
                false,
            );
            render_pill_background_for_style(
                &mut base_bg_energy,
                width,
                height,
                VisualizerStyle::EnergyWave,
                false,
            );
            render_pill_background_for_style(
                &mut base_bg_blue_flame,
                width,
                height,
                VisualizerStyle::BlueFlame,
                false,
            );
            render_pill_background_for_style(
                &mut base_bg_error,
                width,
                height,
                VisualizerStyle::Bars,
                true,
            );

            let (_, _, bottom_margin) = physical_pill_size();
            let now = Instant::now();
            Ok(Self {
                hdc: mem_dc,
                bitmap,
                old_obj,
                bits: raw_bits as *mut u8,
                width,
                height,
                base_bg_bars,
                base_bg_energy,
                base_bg_blue_flame,
                base_bg_error,
                cached_pos: work_area_position(width, height, bottom_margin),
                started_at: now,
                last_present: now,
                envelope: 0.0,
                timer_active: false,
            })
        }

        unsafe fn present(
            &mut self,
            hwnd: HWND,
            mode: &str,
            style: VisualizerStyle,
            bar_count: usize,
            target_rms: f32,
        ) {
            let now = Instant::now();
            let dt_ms = now.duration_since(self.last_present).as_secs_f32() * 1000.0;
            self.last_present = now;
            let target_level = overlay_visualizer_level_from_rms(target_rms);
            self.envelope = advance_visualizer_envelope(self.envelope, target_level, dt_ms);

            let phase = self.started_at.elapsed().as_secs_f32();
            let byte_len = (self.width as usize) * (self.height as usize) * 4;
            let slice = std::slice::from_raw_parts_mut(self.bits, byte_len);
            let backdrop = if mode == "error" {
                &self.base_bg_error
            } else {
                match style {
                    VisualizerStyle::Bars => &self.base_bg_bars,
                    VisualizerStyle::EnergyWave => &self.base_bg_energy,
                    VisualizerStyle::BlueFlame => &self.base_bg_blue_flame,
                }
            };
            slice.copy_from_slice(backdrop);
            let frame = RenderFrameParams {
                mode,
                style,
                bar_count,
                phase,
                envelope: self.envelope,
            };
            render_pill_dynamic_styled(slice, self.width, self.height, &frame);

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
                                surface.last_present = Instant::now();
                                surface.present(
                                    hwnd,
                                    &snap.mode,
                                    snap.visualizer_style,
                                    snap.visualizer_bar_count,
                                    snap.rms,
                                );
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
                                surface.envelope = 0.0;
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
                                surface.present(
                                    hwnd,
                                    &snap.mode,
                                    snap.visualizer_style,
                                    snap.visualizer_bar_count,
                                    snap.rms,
                                );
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

    pub fn set_visualizer_settings(style: &str, bar_count: u32) {
        if let Some(Ok(rt)) = RUNTIME.get() {
            let parsed = VisualizerStyle::parse(style);
            let clamped = clamp_bar_count(bar_count as usize);
            let should_refresh = {
                let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
                let changed =
                    snap.visualizer_style != parsed || snap.visualizer_bar_count != clamped;
                snap.visualizer_style = parsed;
                snap.visualizer_bar_count = clamped;
                changed && snap.visible
            };
            if should_refresh {
                let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
                if !hwnd.is_null() {
                    unsafe {
                        let _ = PostMessageW(hwnd, WM_OVERLAY_SYNC, 0, 0);
                    }
                }
            }
        }
    }

    pub fn sync_visibility(
        visible: bool,
        mode: &str,
        rms: f64,
        visualizer_style: &str,
        visualizer_bar_count: u32,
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
            snap.visualizer_style = VisualizerStyle::parse(visualizer_style);
            snap.visualizer_bar_count = clamp_bar_count(visualizer_bar_count as usize);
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
pub use imp::{ensure_created, is_visible, set_visualizer_settings, sync_visibility, update_rms};
