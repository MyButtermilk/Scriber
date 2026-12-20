//! Native Win32 layered-window recording overlay pill.
//!
//! Renders the floating dictation status pill directly via `UpdateLayeredWindow`
//! and a premultiplied 32-bit BGRA DIB section, eliminating the dedicated
//! WebView2 renderer/GPU footprint in tray-idle and during dictation.
//!
//! - Uses a DWM VSync pacer that sleeps when hidden, idle or showing static copy.
//! - Uses per-monitor HiDPI sizing, a pre-rendered status backdrop and a
//!   precomputed capsule alpha mask.
//! - Explicitly handles `WM_SETCURSOR` (`IDC_HAND` on the Stop control,
//!   `IDC_ARROW` otherwise) so Windows never shows a loading-spinner cursor.
//! - Tracks mouse hover (`WM_MOUSEMOVE` + `TrackMouseEvent(TME_LEAVE)` +
//!   `WM_MOUSELEAVE`) so the Stop button smoothly appears only on hover.

#[cfg_attr(not(any(test, windows)), allow(dead_code))]
use crate::win32_overlay_render::{OverlayContent, OverlayMotion, OverlayView, VisualizerStyle};

#[cfg_attr(not(any(test, windows)), allow(dead_code))]
const BACKDROP_CACHE_CAPACITY: usize = 6;

/// Visual-only cache key decoupled from `OverlayView.owner` and `OverlayView.revision`.
#[cfg_attr(not(any(test, windows)), allow(dead_code))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct BackdropCacheKey {
    content: OverlayContent,
    style: VisualizerStyle,
}

#[cfg_attr(not(any(test, windows)), allow(dead_code))]
impl BackdropCacheKey {
    fn new(content: OverlayContent, style: VisualizerStyle) -> Self {
        Self { content, style }
    }
}

/// Bounded multi-state LRU cache for pre-rendered pill backdrops.
/// The most-recently-used entry is stored at the back of `entries`.
#[cfg_attr(not(any(test, windows)), allow(dead_code))]
struct BackdropCache {
    byte_len: usize,
    entries: Vec<(BackdropCacheKey, Vec<u8>)>,
}

#[cfg_attr(not(any(test, windows)), allow(dead_code))]
impl BackdropCache {
    fn new(byte_len: usize) -> Self {
        Self {
            byte_len,
            entries: Vec::with_capacity(BACKDROP_CACHE_CAPACITY),
        }
    }

    fn peek(&self, key: BackdropCacheKey) -> Option<&[u8]> {
        self.entries
            .iter()
            .rev()
            .find(|(k, _)| *k == key)
            .map(|(_, buf)| buf.as_slice())
    }

    fn touch(&mut self, key: BackdropCacheKey) -> bool {
        let Some(idx) = self.entries.iter().rposition(|(k, _)| *k == key) else {
            return false;
        };
        if idx + 1 != self.entries.len() {
            self.entries[idx..].rotate_left(1);
        }
        true
    }

    /// Ensure `key` is cached as the MRU entry, invoking `render` only on a miss.
    /// Returns `true` on cache hit and `false` on miss.
    fn get_or_insert_with<F>(&mut self, key: BackdropCacheKey, render: F) -> bool
    where
        F: FnOnce(&mut [u8]),
    {
        if self.touch(key) {
            return true;
        }
        let mut buf = if self.entries.len() >= BACKDROP_CACHE_CAPACITY {
            let (_, evicted) = self.entries.remove(0);
            evicted
        } else {
            vec![0_u8; self.byte_len]
        };
        render(&mut buf);
        self.entries.push((key, buf));
        false
    }

    #[cfg(test)]
    fn len(&self) -> usize {
        self.entries.len()
    }

    #[cfg(test)]
    fn contains(&self, key: BackdropCacheKey) -> bool {
        self.peek(key).is_some()
    }
}

/// Pure-Rust surface view, motion, pointer, and backdrop cache state shared by
/// `imp::Surface` and unit tests.
#[cfg_attr(not(any(test, windows)), allow(dead_code))]
struct SurfaceCacheState {
    backdrop_cache: BackdropCache,
    view: OverlayView,
    style: VisualizerStyle,
    motion: OverlayMotion,
    pointer_in_pill: Option<(i32, i32)>,
    tracking_mouse: bool,
    pressed_on_stop: bool,
}

#[cfg_attr(not(any(test, windows)), allow(dead_code))]
impl SurfaceCacheState {
    fn new(byte_len: usize) -> Self {
        Self {
            backdrop_cache: BackdropCache::new(byte_len),
            view: OverlayView::default(),
            style: VisualizerStyle::Bars,
            motion: OverlayMotion::default(),
            pointer_in_pill: None,
            tracking_mouse: false,
            pressed_on_stop: false,
        }
    }

    /// Synchronize view/style state and ensure the visual backdrop is cached.
    /// Returns `true` if a new backdrop was rendered, `false` on cache hit or no-op.
    fn prepare_with<F>(&mut self, view: OverlayView, style: VisualizerStyle, render: F) -> bool
    where
        F: FnOnce(BackdropCacheKey, &mut [u8]),
    {
        let key = BackdropCacheKey::new(view.content, style);
        if self.view == view
            && self.style == style
            && (view.content == OverlayContent::Hidden || self.backdrop_cache.peek(key).is_some())
        {
            return false;
        }
        // Even two consecutive "recording" events may have different owners.
        self.pressed_on_stop = false;
        if self.view.owner != view.owner {
            self.motion = OverlayMotion::default();
        }
        self.view = view;
        self.style = style;
        if view.content == OverlayContent::Hidden {
            return false;
        }
        !self
            .backdrop_cache
            .get_or_insert_with(key, |buf| render(key, buf))
    }

    /// Hide the overlay while preserving all cached backdrop entries.
    fn hide(&mut self, view: OverlayView) {
        self.view = view;
        self.motion = OverlayMotion::default();
        self.pointer_in_pill = None;
        self.tracking_mouse = false;
        self.pressed_on_stop = false;
    }

    /// Pre-warm `Recording` and localized `Preparing` backdrops for `style` without
    /// altering the active view or showing the window.
    fn prewarm_with<F>(
        &mut self,
        locale: crate::UiLocale,
        style: VisualizerStyle,
        mut render: F,
    ) -> usize
    where
        F: FnMut(BackdropCacheKey, &mut [u8]),
    {
        let keys = [
            BackdropCacheKey::new(OverlayContent::Recording, style),
            BackdropCacheKey::new(
                OverlayContent::from_status("initializing", None, locale),
                style,
            ),
        ];
        let mut rendered = 0;
        for key in keys {
            if self.backdrop_cache.peek(key).is_none() {
                self.backdrop_cache
                    .get_or_insert_with(key, |buf| render(key, buf));
                rendered += 1;
            }
        }
        rendered
    }
}

#[cfg(all(not(test), windows))]
mod imp {
    use std::ffi::c_void;
    use std::ptr::{null, null_mut};
    use std::sync::atomic::{AtomicBool, AtomicIsize, Ordering};
    use std::sync::{mpsc, Arc, Condvar, Mutex, OnceLock};
    use std::time::{Duration, Instant};

    use windows_sys::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM};
    use windows_sys::Win32::Graphics::Gdi::{
        CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GdiFlush, GetDC,
        GetDeviceCaps, ReleaseDC, SelectObject, SetBkMode, AC_SRC_ALPHA, AC_SRC_OVER, BITMAPINFO,
        BITMAPINFOHEADER, BI_RGB, BLENDFUNCTION, DIB_RGB_COLORS, DT_CENTER, DT_END_ELLIPSIS,
        DT_SINGLELINE, DT_VCENTER, HBITMAP, HDC, HFONT, LOGPIXELSX, TRANSPARENT,
    };
    use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        TrackMouseEvent, TME_LEAVE, TRACKMOUSEEVENT,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, IsWindowVisible,
        LoadCursorW, PostMessageW, RegisterClassExW, SetCursor, SetWindowPos, ShowWindow,
        SystemParametersInfoW, TranslateMessage, UpdateLayeredWindow, HTCLIENT, HWND_TOPMOST,
        IDC_ARROW, IDC_HAND, MA_NOACTIVATE, MSG, SPI_GETCLIENTAREAANIMATION, SPI_GETWORKAREA,
        SWP_NOACTIVATE, SW_HIDE, SW_SHOWNOACTIVATE, ULW_ALPHA, WM_APP, WM_DESTROY, WM_LBUTTONDOWN,
        WM_LBUTTONUP, WM_MOUSEACTIVATE, WM_MOUSEMOVE, WM_SETCURSOR, WM_SETTINGCHANGE, WNDCLASSEXW,
        WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
    };

    use super::{BackdropCacheKey, SurfaceCacheState};
    use crate::win32_overlay_render::{
        build_capsule_mask, clamp_bar_count, overlay_visualizer_level_from_rms, point_inside_pill,
        render_pill_background_for_style, render_pill_dynamic_styled, status_label_bounds,
        OverlayContent, OverlayView, RenderFrameParams, VisualizerStyle,
        DEFAULT_VISUALIZER_BAR_COUNT, LOGICAL_BOTTOM_MARGIN, LOGICAL_PILL_HEIGHT,
        LOGICAL_PILL_WIDTH,
    };
    use crate::win32_text::{draw_text_rect, make_font, utf16_null};

    const TARGET_FRAME_INTERVAL: Duration = Duration::from_micros(16_667);
    const MIN_FRAME_INTERVAL: Duration = Duration::from_millis(12);
    const WM_MOUSELEAVE: u32 = 0x02A3;
    const WM_OVERLAY_SYNC: u32 = WM_APP + 1;
    const WM_OVERLAY_TICK: u32 = WM_APP + 2;
    const WM_OVERLAY_REFRESH: u32 = WM_APP + 3;
    const WM_OVERLAY_PREWARM: u32 = WM_APP + 4;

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
                (dpi as f32 / 96.0).clamp(1.0, 3.0)
            }
        }
    }

    fn dpi_scale_for_window(hwnd: HWND) -> f32 {
        unsafe {
            if !hwnd.is_null() {
                let user32_name = utf16_null("user32.dll");
                let hmod = GetModuleHandleW(user32_name.as_ptr());
                if !hmod.is_null() {
                    if let Some(proc_addr) =
                        GetProcAddress(hmod, c"GetDpiForWindow".as_ptr().cast::<u8>())
                    {
                        let get_dpi_for_window = std::mem::transmute::<
                            unsafe extern "system" fn() -> isize,
                            unsafe extern "system" fn(HWND) -> u32,
                        >(proc_addr);
                        let dpi = get_dpi_for_window(hwnd);
                        if dpi >= 96 {
                            return (dpi as f32 / 96.0).clamp(1.0, 3.0);
                        }
                    }
                }
            }
            system_dpi_scale()
        }
    }

    fn physical_pill_size_for_scale(scale: f32) -> (i32, i32, i32) {
        let w = (LOGICAL_PILL_WIDTH * scale).round() as i32;
        let h = (LOGICAL_PILL_HEIGHT * scale).round() as i32;
        let margin = (LOGICAL_BOTTOM_MARGIN * scale).round() as i32;
        (
            w.max(LOGICAL_PILL_WIDTH as i32),
            h.max(LOGICAL_PILL_HEIGHT as i32),
            margin.max(LOGICAL_BOTTOM_MARGIN as i32),
        )
    }

    #[derive(Clone, Copy)]
    struct Snapshot {
        view: OverlayView,
        level: f32,
        visualizer_style: VisualizerStyle,
        visualizer_bar_count: usize,
    }

    impl Default for Snapshot {
        fn default() -> Self {
            Self {
                view: OverlayView::default(),
                level: 0.0,
                visualizer_style: VisualizerStyle::Bars,
                visualizer_bar_count: DEFAULT_VISUALIZER_BAR_COUNT,
            }
        }
    }

    struct OverlayRuntime {
        hwnd: AtomicIsize,
        snapshot: Mutex<Snapshot>,
        prewarm_target: Mutex<(crate::UiLocale, VisualizerStyle)>,
        changed: Condvar,
        sync_reply: Mutex<Option<mpsc::SyncSender<bool>>>,
        pacer_gate: Arc<(Mutex<bool>, Condvar)>,
        tick_pending: Arc<AtomicBool>,
    }

    static RUNTIME: OnceLock<Result<OverlayRuntime, String>> = OnceLock::new();

    unsafe fn query_reduced_motion() -> bool {
        let mut animations = 1_i32;
        SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION,
            0,
            (&raw mut animations).cast(),
            0,
        ) != 0
            && animations == 0
    }

    #[allow(clippy::too_many_arguments)]
    unsafe fn render_backdrop_into(
        hdc: HDC,
        bits: *mut u8,
        label_font: HFONT,
        width: i32,
        height: i32,
        key: BackdropCacheKey,
        buf: &mut [u8],
    ) {
        render_pill_background_for_style(buf, width, height, key.style, key.content);
        let Some(label) = key.content.label() else {
            return;
        };
        let [left, top, right, bottom] = status_label_bounds(width);
        let rect = RECT {
            left,
            top,
            right,
            bottom,
        };
        let len = buf.len();
        std::ptr::copy_nonoverlapping(buf.as_ptr(), bits, len);
        SetBkMode(hdc, TRANSPARENT as i32);
        draw_text_rect(
            hdc,
            label_font,
            (244, 250, 250),
            label,
            rect,
            DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
        );
        GdiFlush();
        // GDI clears destination alpha under glyphs. This rectangle lies
        // entirely inside the opaque capsule, away from its shadow.
        buf.copy_from_slice(std::slice::from_raw_parts(bits, len));
        for y in rect.top..rect.bottom {
            let row = (y * width) as usize;
            for x in rect.left..rect.right {
                buf[(row + x as usize) * 4 + 3] = 255;
            }
        }
    }

    struct Surface {
        hdc: HDC,
        bitmap: HBITMAP,
        old_obj: *mut c_void,
        label_font: HFONT,
        bits: *mut u8,
        width: i32,
        height: i32,
        capsule_mask: Vec<u8>,
        state: SurfaceCacheState,
        reduced_motion: bool,
        cached_pos: (i32, i32),
        started_at: Instant,
        last_present: Instant,
    }

    impl Surface {
        unsafe fn new(width: i32, height: i32, bottom_margin: i32) -> Result<Self, String> {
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

            let scale = width as f32 / LOGICAL_PILL_WIDTH;
            let label_font = make_font((13.0 * scale).round() as i32, 500);
            let reduced_motion = query_reduced_motion();
            let byte_len = (width as usize) * (height as usize) * 4;
            let capsule_mask = build_capsule_mask(width, height);
            let now = Instant::now();
            Ok(Self {
                hdc: mem_dc,
                bitmap,
                old_obj,
                label_font,
                bits: raw_bits as *mut u8,
                width,
                height,
                capsule_mask,
                state: SurfaceCacheState::new(byte_len),
                reduced_motion,
                cached_pos: work_area_position(width, height, bottom_margin),
                started_at: now,
                last_present: now,
            })
        }

        fn hovering_stop(&self) -> bool {
            self.state.pointer_in_pill.is_some_and(|(x, y)| {
                self.state
                    .view
                    .content
                    .hit_stop(self.width, self.height, x, y)
            })
        }

        unsafe fn prewarm(&mut self, locale: crate::UiLocale, style: VisualizerStyle) {
            let hdc = self.hdc;
            let bits = self.bits;
            let label_font = self.label_font;
            let width = self.width;
            let height = self.height;
            self.state.prewarm_with(locale, style, |key, buf| {
                render_backdrop_into(hdc, bits, label_font, width, height, key, buf);
            });
        }

        unsafe fn prepare(&mut self, snap: Snapshot) {
            let hdc = self.hdc;
            let bits = self.bits;
            let label_font = self.label_font;
            let width = self.width;
            let height = self.height;
            self.state
                .prepare_with(snap.view, snap.visualizer_style, |key, buf| {
                    render_backdrop_into(hdc, bits, label_font, width, height, key, buf);
                });
        }

        unsafe fn present(&mut self, hwnd: HWND, rt: &OverlayRuntime, snap: Snapshot) {
            if self.state.view != snap.view || self.state.style != snap.visualizer_style {
                // A sync message for a different background is already queued.
                return;
            }
            let key = BackdropCacheKey::new(self.state.view.content, self.state.style);
            let Some(backdrop) = self.state.backdrop_cache.peek(key) else {
                return;
            };
            let now = Instant::now();
            let dt_ms = (now.duration_since(self.last_present).as_secs_f32() * 1000.0).min(100.0);
            self.last_present = now;
            let animate = self.state.motion.advance(
                self.state.view.content,
                snap.level,
                self.state.pointer_in_pill.is_some(),
                self.reduced_motion,
                dt_ms,
            );
            let slice = std::slice::from_raw_parts_mut(self.bits, backdrop.len());
            slice.copy_from_slice(backdrop);
            let frame = RenderFrameParams {
                content: self.state.view.content,
                style: self.state.style,
                bar_count: snap.visualizer_bar_count,
                phase: if self.reduced_motion {
                    0.0
                } else {
                    self.started_at.elapsed().as_secs_f32()
                },
                envelope: self.state.motion.envelope,
                stop_hover_alpha: self.state.motion.hover,
            };
            render_pill_dynamic_styled(
                slice,
                Some(&self.capsule_mask),
                self.width,
                self.height,
                &frame,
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

            let _ = UpdateLayeredWindow(
                hwnd,
                null_mut(),
                &dst_pt,
                &size,
                self.hdc,
                &src_pt,
                0,
                &blend,
                ULW_ALPHA,
            );

            if animate {
                set_pacer_active(rt, true);
            } else {
                // Serialize going to sleep with update_rms. A new sample that
                // arrived while drawing must not lose its wakeup.
                let current = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
                if current.view == snap.view && current.level == snap.level {
                    set_pacer_active(rt, false);
                }
            }
        }
    }

    impl Drop for Surface {
        fn drop(&mut self) {
            unsafe {
                if !self.label_font.is_null() {
                    DeleteObject(self.label_font);
                }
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

    fn runtime_ref() -> Result<&'static OverlayRuntime, String> {
        RUNTIME
            .get_or_init(start_overlay_thread)
            .as_ref()
            .map_err(Clone::clone)
    }

    fn set_pacer_active(rt: &OverlayRuntime, active: bool) {
        let (lock, cvar) = &*rt.pacer_gate;
        let mut guard = lock.lock().unwrap_or_else(|p| p.into_inner());
        if *guard == active {
            return;
        }
        *guard = active;
        if active {
            cvar.notify_one();
        }
    }

    fn spawn_vsync_pacer(
        hwnd_raw: isize,
        pacer_gate: Arc<(Mutex<bool>, Condvar)>,
        tick_pending: Arc<AtomicBool>,
    ) {
        let _ = std::thread::Builder::new()
            .name("scriber-win32-overlay-vsync".to_string())
            .spawn(move || {
                let (lock, cvar) = &*pacer_gate;
                let mut last_post = Instant::now()
                    .checked_sub(Duration::from_secs(1))
                    .unwrap_or_else(Instant::now);
                let mut next_deadline = Instant::now();
                loop {
                    {
                        let mut guard = lock.lock().unwrap_or_else(|p| p.into_inner());
                        while !*guard {
                            guard = cvar.wait(guard).unwrap_or_else(|p| p.into_inner());
                            next_deadline = Instant::now();
                        }
                    }

                    // Synchronize directly to Windows DWM VSync (~60 FPS, smoothly
                    // paced on 60/75/120/144/240 Hz displays). Guard against DwmFlush
                    // returning immediately on locked sessions / RDP / monitor-off so
                    // this thread never busy-spins a CPU core.
                    let flush_started = Instant::now();
                    let dwm_ok = unsafe { windows::Win32::Graphics::Dwm::DwmFlush() }.is_ok();
                    let flush_elapsed = flush_started.elapsed();
                    let now = Instant::now();
                    if !dwm_ok || flush_elapsed < Duration::from_millis(2) {
                        if let Some(remaining) = next_deadline.checked_duration_since(now) {
                            std::thread::sleep(remaining.min(TARGET_FRAME_INTERVAL));
                        } else {
                            std::thread::sleep(TARGET_FRAME_INTERVAL);
                        }
                    } else if now < next_deadline && last_post.elapsed() < MIN_FRAME_INTERVAL {
                        continue;
                    }

                    let still_active = *lock.lock().unwrap_or_else(|p| p.into_inner());
                    if !still_active {
                        continue;
                    }

                    if tick_pending
                        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                        .is_ok()
                    {
                        let posted_at = Instant::now();
                        last_post = posted_at;
                        next_deadline = (next_deadline + TARGET_FRAME_INTERVAL)
                            .max(posted_at + MIN_FRAME_INTERVAL)
                            .min(posted_at + TARGET_FRAME_INTERVAL);
                        let hwnd = hwnd_raw as HWND;
                        unsafe {
                            if PostMessageW(hwnd, WM_OVERLAY_TICK, 0, 0) == 0 {
                                tick_pending.store(false, Ordering::Release);
                            }
                        }
                    }
                }
            });
    }

    fn start_overlay_thread() -> Result<OverlayRuntime, String> {
        let (ready_tx, ready_rx) = mpsc::sync_channel::<Result<isize, String>>(1);
        std::thread::Builder::new()
            .name("scriber-win32-overlay".to_string())
            .spawn(move || unsafe {
                let hinstance = GetModuleHandleW(null());
                let class_name = utf16_null("ScriberNativeOverlayPill");
                let arrow_cursor = LoadCursorW(null_mut(), IDC_ARROW);
                let wc = WNDCLASSEXW {
                    cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
                    lpfnWndProc: Some(overlay_wnd_proc),
                    hInstance: hinstance,
                    hCursor: arrow_cursor,
                    lpszClassName: class_name.as_ptr(),
                    ..Default::default()
                };
                if RegisterClassExW(&wc) == 0 {
                    let _ = ready_tx.send(Err("RegisterClassExW failed".to_string()));
                    return;
                }
                let (pill_w, pill_h, bottom_margin) =
                    physical_pill_size_for_scale(system_dpi_scale());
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
                // Re-query per-monitor DPI for the newly created HWND so 4K/HiDPI displays
                // render at full native physical pixel resolution.
                let (actual_w, actual_h, actual_margin) =
                    physical_pill_size_for_scale(dpi_scale_for_window(hwnd));
                if actual_w != pill_w || actual_h != pill_h {
                    let (ax, ay) = work_area_position(actual_w, actual_h, actual_margin);
                    SetWindowPos(
                        hwnd,
                        HWND_TOPMOST,
                        ax,
                        ay,
                        actual_w,
                        actual_h,
                        SWP_NOACTIVATE,
                    );
                }
                match Surface::new(actual_w, actual_h, actual_margin) {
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
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "Win32 overlay initialization timed out".to_string())??;

        let pacer_gate = Arc::new((Mutex::new(false), Condvar::new()));
        let tick_pending = Arc::new(AtomicBool::new(false));
        spawn_vsync_pacer(hwnd_raw, Arc::clone(&pacer_gate), Arc::clone(&tick_pending));

        Ok(OverlayRuntime {
            hwnd: AtomicIsize::new(hwnd_raw),
            snapshot: Mutex::new(Snapshot::default()),
            prewarm_target: Mutex::new((crate::UiLocale::En, VisualizerStyle::Bars)),
            changed: Condvar::new(),
            sync_reply: Mutex::new(None),
            pacer_gate,
            tick_pending,
        })
    }

    // Visual feedback is independent of WM_OVERLAY_SYNC. It must not consume
    // the pending visibility acknowledgement of a backend show/hide command.
    fn refresh(rt: &OverlayRuntime) {
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if !hwnd.is_null() {
            unsafe {
                let _ = PostMessageW(hwnd, WM_OVERLAY_REFRESH, 0, 0);
            }
        }
    }

    fn finish_stop(rt: &OverlayRuntime, pending: OverlayView, accepted: bool) {
        let mut snapshot = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
        if accepted {
            // HTTP 202 schedules finalization. A native lifecycle event normally
            // follows straight away. A missing event may only offer a retry.
            (snapshot, _) = rt
                .changed
                .wait_timeout_while(snapshot, Duration::from_secs(4), |s| s.view == pending)
                .unwrap_or_else(|p| p.into_inner());
        }
        if snapshot.view.offer_retry(pending) {
            drop(snapshot);
            refresh(rt);
        }
    }

    fn request_stop(rt: &'static OverlayRuntime, displayed: OverlayView) {
        let pending = {
            let mut snapshot = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
            let Some(pending) = snapshot.view.begin_stop(displayed) else {
                return;
            };
            pending
        };
        // The overlay does not activate. The editor still owns keyboard focus.
        let target = crate::dictation_target::capture(None);
        refresh(rt);
        let sent = std::thread::Builder::new()
            .name("overlay-stop".into())
            .spawn(move || {
                if rt.snapshot.lock().unwrap_or_else(|p| p.into_inner()).view != pending {
                    return;
                }
                let accepted =
                    crate::native_overlay::on_win32_overlay_click_stop(pending.owner, target);
                finish_stop(rt, pending, accepted);
            });
        if sent.is_err() {
            finish_stop(rt, pending, false);
        }
    }

    fn set_overlay_cursor(clickable: bool) {
        unsafe {
            let cursor = LoadCursorW(null_mut(), if clickable { IDC_HAND } else { IDC_ARROW });
            if !cursor.is_null() {
                SetCursor(cursor);
            }
        }
    }

    fn set_pointer(surface: &mut Surface, point: Option<(i32, i32)>) {
        let hovered = surface.state.pointer_in_pill.is_some();
        surface.state.pointer_in_pill = point;
        if hovered == point.is_some() {
            return;
        }
        if surface.state.view.content == OverlayContent::Recording {
            if let Some(Ok(rt)) = RUNTIME.get() {
                set_pacer_active(rt, true);
            }
        }
    }

    unsafe extern "system" fn overlay_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_MOUSEACTIVATE => MA_NOACTIVATE as isize,
            WM_SETCURSOR => {
                if (lparam as u32 & 0xFFFF) == HTCLIENT {
                    let clickable = THREAD_SURFACE.with(|cell| {
                        cell.try_borrow().is_ok_and(|surface| {
                            surface.as_ref().is_some_and(Surface::hovering_stop)
                        })
                    });
                    set_overlay_cursor(clickable);
                    return 1;
                }
                DefWindowProcW(hwnd, msg, wparam, lparam)
            }
            WM_MOUSEMOVE => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                let clickable = THREAD_SURFACE.with(|cell| {
                    if let Some(surface) = cell.borrow_mut().as_mut() {
                        let inside = point_inside_pill(surface.width, surface.height, x, y);
                        set_pointer(surface, inside.then_some((x, y)));
                        if !surface.state.tracking_mouse {
                            let mut tme = TRACKMOUSEEVENT {
                                cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
                                dwFlags: TME_LEAVE,
                                hwndTrack: hwnd,
                                dwHoverTime: 0,
                            };
                            if TrackMouseEvent(&mut tme) != 0 {
                                surface.state.tracking_mouse = true;
                            }
                        }
                        surface.hovering_stop()
                    } else {
                        false
                    }
                });
                set_overlay_cursor(clickable);
                0
            }
            WM_MOUSELEAVE => {
                THREAD_SURFACE.with(|cell| {
                    if let Some(surface) = cell.borrow_mut().as_mut() {
                        set_pointer(surface, None);
                        surface.state.tracking_mouse = false;
                        surface.state.pressed_on_stop = false;
                    }
                });
                0
            }
            WM_LBUTTONDOWN => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                THREAD_SURFACE.with(|cell| {
                    if let Some(surface) = cell.borrow_mut().as_mut() {
                        // A first tap without prior hover reveals the control.
                        // Never treat a press on a hidden button as Stop.
                        let inside = point_inside_pill(surface.width, surface.height, x, y);
                        set_pointer(surface, inside.then_some((x, y)));
                        surface.state.pressed_on_stop = surface.hovering_stop()
                            && (surface.state.view.content != OverlayContent::Recording
                                || surface.state.motion.hover > 0.005);
                    }
                });
                0
            }
            WM_LBUTTONUP => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                let displayed = THREAD_SURFACE.with(|cell| {
                    let mut surface = cell.borrow_mut();
                    let surface = surface.as_mut()?;
                    let pressed = std::mem::take(&mut surface.state.pressed_on_stop);
                    (pressed
                        && surface
                            .state
                            .view
                            .content
                            .hit_stop(surface.width, surface.height, x, y))
                    .then_some(surface.state.view)
                });
                if let (Some(view), Some(Ok(rt))) = (displayed, RUNTIME.get()) {
                    request_stop(rt, view);
                }
                0
            }
            WM_SETTINGCHANGE => {
                let reduced = query_reduced_motion();
                THREAD_SURFACE.with(|cell| {
                    if let Some(surface) = cell.borrow_mut().as_mut() {
                        surface.reduced_motion = reduced;
                    }
                });
                DefWindowProcW(hwnd, msg, wparam, lparam)
            }
            WM_OVERLAY_PREWARM => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    let (locale, style) =
                        *rt.prewarm_target.lock().unwrap_or_else(|p| p.into_inner());
                    THREAD_SURFACE.with(|cell| {
                        if let Some(surface) = cell.borrow_mut().as_mut() {
                            surface.prewarm(locale, style);
                        }
                    });
                }
                0
            }
            WM_OVERLAY_SYNC => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    let snap = *rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
                    THREAD_SURFACE.with(|cell| {
                        if snap.view.content != OverlayContent::Hidden {
                            let (target_w, target_h, bottom_margin) =
                                physical_pill_size_for_scale(dpi_scale_for_window(hwnd));
                            let needs_recreate = cell
                                .borrow()
                                .as_ref()
                                .map(|s| s.width != target_w || s.height != target_h)
                                .unwrap_or(true);
                            if needs_recreate {
                                if let Ok(new_surface) =
                                    Surface::new(target_w, target_h, bottom_margin)
                                {
                                    *cell.borrow_mut() = Some(new_surface);
                                }
                            }
                            if let Some(surface) = cell.borrow_mut().as_mut() {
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
                                    surface.width,
                                    surface.height,
                                    SWP_NOACTIVATE,
                                );
                                surface.last_present = Instant::now();
                                surface.prepare(snap);
                                surface.present(hwnd, rt, snap);
                                ShowWindow(hwnd, SW_SHOWNOACTIVATE);
                            }
                        } else {
                            set_pacer_active(rt, false);
                            rt.tick_pending.store(false, Ordering::Release);
                            if let Some(surface) = cell.borrow_mut().as_mut() {
                                surface.state.hide(snap.view);
                            }
                            ShowWindow(hwnd, SW_HIDE);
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
            WM_OVERLAY_TICK | WM_OVERLAY_REFRESH => {
                if let Some(Ok(rt)) = RUNTIME.get() {
                    if msg == WM_OVERLAY_TICK {
                        rt.tick_pending.store(false, Ordering::Release);
                    }
                    let snap = *rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
                    if snap.view.content != OverlayContent::Hidden {
                        THREAD_SURFACE.with(|cell| {
                            if let Some(surface) = cell.borrow_mut().as_mut() {
                                if msg == WM_OVERLAY_REFRESH {
                                    surface.prepare(snap);
                                    if surface.state.pointer_in_pill.is_some() {
                                        set_overlay_cursor(surface.hovering_stop());
                                    }
                                }
                                surface.present(hwnd, rt, snap);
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

    pub fn ensure_created() -> Result<(), String> {
        runtime_ref().map(|_| ())
    }

    pub fn prewarm(locale: crate::UiLocale, style: &str) {
        if let Some(Ok(rt)) = RUNTIME.get() {
            let parsed = VisualizerStyle::parse(style);
            {
                let mut target = rt.prewarm_target.lock().unwrap_or_else(|p| p.into_inner());
                *target = (locale, parsed);
            }
            let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
            if !hwnd.is_null() {
                unsafe {
                    let _ = PostMessageW(hwnd, WM_OVERLAY_PREWARM, 0, 0);
                }
            }
        }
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
                changed && snap.view.content != OverlayContent::Hidden
            };
            if should_refresh {
                refresh(rt);
            }
        }
    }

    pub fn sync_visibility(
        content: OverlayContent,
        owner: Option<uuid::Uuid>,
        locale: crate::UiLocale,
        rms: f64,
        visualizer_style: &str,
        visualizer_bar_count: u32,
    ) -> Result<bool, String> {
        let rt = runtime_ref()?;
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if hwnd.is_null() {
            return Err("Win32 overlay HWND unavailable".to_string());
        }
        let (tx, rx) = mpsc::sync_channel(1);
        {
            let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
            snap.view.sync(content, owner, locale);
            snap.level = overlay_visualizer_level_from_rms(rms as f32);
            snap.visualizer_style = VisualizerStyle::parse(visualizer_style);
            snap.visualizer_bar_count = clamp_bar_count(visualizer_bar_count as usize);
        }
        rt.changed.notify_all();
        {
            let mut slot = rt.sync_reply.lock().unwrap_or_else(|p| p.into_inner());
            *slot = Some(tx);
        }
        unsafe {
            if PostMessageW(hwnd, WM_OVERLAY_SYNC, 0, 0) == 0 {
                return Err("PostMessageW to Win32 overlay failed".to_string());
            }
        }
        rx.recv_timeout(Duration::from_secs(2))
            .map_err(|_| "Win32 overlay sync timed out".to_string())
    }

    pub fn update_rms(rms: f64) {
        if let Some(Ok(rt)) = RUNTIME.get() {
            let mut snap = rt.snapshot.lock().unwrap_or_else(|p| p.into_inner());
            if snap.view.content == OverlayContent::Recording {
                let level = overlay_visualizer_level_from_rms(rms as f32);
                if snap.level != level {
                    snap.level = level;
                    set_pacer_active(rt, true);
                }
            }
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
pub use imp::{
    ensure_created, is_visible, prewarm, set_visualizer_settings, sync_visibility, update_rms,
};

#[cfg(test)]
mod tests {
    use super::*;
    use crate::UiLocale::{De, En};
    use uuid::Uuid;

    #[test]
    fn visual_cache_key_decouples_from_owner_and_revision() {
        let owner_a = Some(Uuid::from_u128(1));
        let owner_b = Some(Uuid::from_u128(2));

        let mut view_a = OverlayView::default();
        view_a.sync(
            OverlayContent::from_status("initializing", None, En),
            None,
            En,
        );

        let mut view_b = view_a;
        view_b.sync(
            OverlayContent::from_status("initializing", None, En),
            owner_a,
            En,
        );

        let mut view_c = view_b;
        view_c.sync(
            OverlayContent::from_status("initializing", None, En),
            owner_b,
            En,
        );

        assert_ne!(view_a, view_b);
        assert_ne!(view_b, view_c);
        assert_eq!(
            BackdropCacheKey::new(view_a.content, VisualizerStyle::Bars),
            BackdropCacheKey::new(view_b.content, VisualizerStyle::Bars),
        );
        assert_eq!(
            BackdropCacheKey::new(view_b.content, VisualizerStyle::Bars),
            BackdropCacheKey::new(view_c.content, VisualizerStyle::Bars),
        );

        // Style, locale label, and error category must remain distinct keys.
        assert_ne!(
            BackdropCacheKey::new(view_a.content, VisualizerStyle::Bars),
            BackdropCacheKey::new(view_a.content, VisualizerStyle::BlueWave),
        );
        assert_ne!(
            BackdropCacheKey::new(
                OverlayContent::from_status("initializing", None, En),
                VisualizerStyle::Bars,
            ),
            BackdropCacheKey::new(
                OverlayContent::from_status("initializing", None, De),
                VisualizerStyle::Bars,
            ),
        );
        assert_ne!(
            BackdropCacheKey::new(
                OverlayContent::from_status("error", Some("auth_invalid"), En),
                VisualizerStyle::Bars,
            ),
            BackdropCacheKey::new(
                OverlayContent::from_status("error", Some("transient_network"), En),
                VisualizerStyle::Bars,
            ),
        );
    }

    #[test]
    fn backdrop_cache_holds_six_states_and_evicts_lru_on_seventh() {
        let mut cache = BackdropCache::new(16);
        let style = VisualizerStyle::Bars;
        let keys = [
            BackdropCacheKey::new(OverlayContent::Preparing("Preparing…"), style),
            BackdropCacheKey::new(OverlayContent::Recording, style),
            BackdropCacheKey::new(OverlayContent::Transcribing("Transcribing…"), style),
            BackdropCacheKey::new(OverlayContent::Stopping("Stopping…"), style),
            BackdropCacheKey::new(OverlayContent::StopRetry("Try stopping again"), style),
            BackdropCacheKey::new(OverlayContent::Error("No connection"), style),
        ];

        for (idx, &key) in keys.iter().enumerate() {
            let hit = cache.get_or_insert_with(key, |buf| buf.fill(idx as u8 + 1));
            assert!(!hit);
        }
        assert_eq!(cache.len(), BACKDROP_CACHE_CAPACITY);
        for (idx, &key) in keys.iter().enumerate() {
            assert_eq!(cache.peek(key), Some([idx as u8 + 1; 16].as_slice()));
        }

        // Touch the oldest entry (Preparing) so Recording becomes the LRU entry.
        let hit = cache.get_or_insert_with(keys[0], |_| panic!("should hit Preparing"));
        assert!(hit);

        // Inserting a 7th distinct entry evicts Recording (keys[1]), keeping Preparing (keys[0]).
        let seventh = BackdropCacheKey::new(OverlayContent::Error("Check microphone"), style);
        let hit = cache.get_or_insert_with(seventh, |buf| buf.fill(99));
        assert!(!hit);
        assert_eq!(cache.len(), BACKDROP_CACHE_CAPACITY);
        assert!(cache.contains(keys[0]));
        assert!(!cache.contains(keys[1]));
        assert!(cache.contains(seventh));
        assert_eq!(cache.peek(seventh), Some([99; 16].as_slice()));
    }

    #[test]
    fn hide_preserves_cached_backdrops_across_full_warm_dictation_cycle() {
        let mut surface = SurfaceCacheState::new(32);
        let style = VisualizerStyle::BlueWave;
        let mut renders = 0usize;

        // Startup pre-warm caches Preparing and Recording once.
        let prewarmed = surface.prewarm_with(En, style, |key, buf| {
            renders += 1;
            buf.fill(if key.content == OverlayContent::Recording {
                2
            } else {
                1
            });
        });
        assert_eq!(prewarmed, 2);
        assert_eq!(renders, 2);

        // Repeating pre-warm for the same locale/style is a no-op.
        assert_eq!(surface.prewarm_with(En, style, |_, _| renders += 1), 0);
        assert_eq!(renders, 2);

        let mut view = OverlayView::default();
        let owner_1 = Some(Uuid::from_u128(10));
        let owner_2 = Some(Uuid::from_u128(20));

        // 1. Hotkey preview Preparing (owner=None) -> cache hit from pre-warm.
        view.sync(
            OverlayContent::from_status("initializing", None, En),
            None,
            En,
        );
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));

        // 2. Backend startup Preparing (owner=owner_1) -> cache hit despite new owner/revision.
        view.sync(
            OverlayContent::from_status("initializing", None, En),
            owner_1,
            En,
        );
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));

        // 3. Mic ready Recording (owner=owner_1) -> cache hit from pre-warm.
        view.sync(OverlayContent::Recording, owner_1, En);
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));
        assert_eq!(renders, 2);

        // 4. Transcribing (first time seen) -> single miss, then cached.
        view.sync(
            OverlayContent::from_status("transcribing", None, En),
            owner_1,
            En,
        );
        assert!(surface.prepare_with(view, style, |_, buf| {
            renders += 1;
            buf.fill(3);
        }));
        assert_eq!(renders, 3);

        // 5. Hide updates view, clears motion & pointer state, and preserves all cached backdrops.
        surface.motion.envelope = 0.75;
        surface.motion.hover = 1.0;
        surface.pointer_in_pill = Some((40, 35));
        surface.tracking_mouse = true;
        surface.pressed_on_stop = true;

        view.sync(OverlayContent::Hidden, None, En);
        surface.hide(view);
        assert_eq!(surface.view, view);
        assert_eq!((surface.motion.envelope, surface.motion.hover), (0.0, 0.0));
        assert_eq!(surface.pointer_in_pill, None);
        assert!(!surface.tracking_mouse);
        assert!(!surface.pressed_on_stop);
        assert_eq!(surface.backdrop_cache.len(), 3);

        // 6. Second full dictation cycle: zero backdrop rebuilds across every state!
        let before_second_cycle = renders;
        view.sync(
            OverlayContent::from_status("initializing", None, En),
            None,
            En,
        );
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));
        view.sync(
            OverlayContent::from_status("initializing", None, En),
            owner_2,
            En,
        );
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));
        view.sync(OverlayContent::Recording, owner_2, En);
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));
        view.sync(
            OverlayContent::from_status("transcribing", None, En),
            owner_2,
            En,
        );
        assert!(!surface.prepare_with(view, style, |_, _| renders += 1));
        assert_eq!(renders, before_second_cycle);
    }

    #[test]
    fn cache_hit_clears_pressed_state_updates_view_and_resets_motion_on_owner_change() {
        let mut surface = SurfaceCacheState::new(16);
        let style = VisualizerStyle::Bars;
        let owner_1 = Some(Uuid::from_u128(101));
        let owner_2 = Some(Uuid::from_u128(202));

        let mut view = OverlayView::default();
        view.sync(OverlayContent::Recording, owner_1, En);
        assert!(surface.prepare_with(view, style, |_, buf| buf.fill(7)));

        // Simulate active hover/envelope and a pressed stop button.
        surface.motion.envelope = 0.6;
        surface.motion.hover = 0.9;
        surface.pressed_on_stop = true;

        // Same owner, new revision -> cache hit, clears pressed_on_stop, preserves motion, updates view.
        view.sync(OverlayContent::Recording, owner_1, En);
        let rendered = surface.prepare_with(view, style, |_, _| panic!("must hit cache"));
        assert!(!rendered);
        assert!(!surface.pressed_on_stop);
        assert_eq!((surface.motion.envelope, surface.motion.hover), (0.6, 0.9));
        assert_eq!(surface.view, view);
        assert_eq!(surface.style, style);

        // Different owner, same visual key -> cache hit, clears pressed_on_stop AND resets motion.
        surface.pressed_on_stop = true;
        view.sync(OverlayContent::Recording, owner_2, En);
        let rendered = surface.prepare_with(view, style, |_, _| panic!("must hit cache"));
        assert!(!rendered);
        assert!(!surface.pressed_on_stop);
        assert_eq!((surface.motion.envelope, surface.motion.hover), (0.0, 0.0));
        assert_eq!(surface.view, view);
        assert_eq!(surface.style, style);
    }

    #[test]
    fn stop_safety_on_overlay_view_remains_exact_despite_shared_visual_cache_key() {
        let owner_1 = Some(Uuid::from_u128(1001));
        let owner_2 = Some(Uuid::from_u128(2002));

        let mut view = OverlayView::default();
        view.sync(OverlayContent::Recording, owner_1, En);
        let displayed_1 = view;

        // A second recording with a new owner shares the exact same BackdropCacheKey...
        view.sync(OverlayContent::Recording, owner_2, En);
        assert_eq!(
            BackdropCacheKey::new(displayed_1.content, VisualizerStyle::Bars),
            BackdropCacheKey::new(view.content, VisualizerStyle::Bars),
        );
        // ...but OverlayView equality still rejects a stop click captured on the prior owner.
        assert_ne!(displayed_1, view);
        assert!(view.begin_stop(displayed_1).is_none());

        let pending = view.begin_stop(view).expect("current view can stop");
        assert!(view.offer_retry(pending));
        // Offering retry twice with the stale pending snapshot is rejected.
        assert!(!view.offer_retry(pending));
    }
}
