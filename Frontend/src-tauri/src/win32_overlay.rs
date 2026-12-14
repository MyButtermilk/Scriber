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
        DT_SINGLELINE, DT_VCENTER, HBITMAP, HDC, LOGPIXELSX, TRANSPARENT,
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
        WM_LBUTTONUP, WM_MOUSEACTIVATE, WM_MOUSEMOVE, WM_SETCURSOR, WNDCLASSEXW, WS_EX_LAYERED,
        WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
    };

    use crate::win32_overlay_render::{
        build_capsule_mask, clamp_bar_count, overlay_visualizer_level_from_rms, point_inside_pill,
        render_pill_background_for_style, render_pill_dynamic_styled, status_label_bounds,
        OverlayContent, OverlayMotion, OverlayView, RenderFrameParams, VisualizerStyle,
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
        changed: Condvar,
        sync_reply: Mutex<Option<mpsc::SyncSender<bool>>>,
        pacer_gate: Arc<(Mutex<bool>, Condvar)>,
        tick_pending: Arc<AtomicBool>,
    }

    static RUNTIME: OnceLock<Result<OverlayRuntime, String>> = OnceLock::new();

    struct Surface {
        hdc: HDC,
        bitmap: HBITMAP,
        old_obj: *mut c_void,
        bits: *mut u8,
        width: i32,
        height: i32,
        capsule_mask: Vec<u8>,
        backdrop: Vec<u8>,
        view: OverlayView,
        style: VisualizerStyle,
        reduced_motion: bool,
        cached_pos: (i32, i32),
        started_at: Instant,
        last_present: Instant,
        motion: OverlayMotion,
        pointer_in_pill: Option<(i32, i32)>,
        tracking_mouse: bool,
        pressed_on_stop: bool,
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

            let byte_len = (width as usize) * (height as usize) * 4;
            let capsule_mask = build_capsule_mask(width, height);
            let now = Instant::now();
            Ok(Self {
                hdc: mem_dc,
                bitmap,
                old_obj,
                bits: raw_bits as *mut u8,
                width,
                height,
                capsule_mask,
                backdrop: vec![0; byte_len],
                view: OverlayView::default(),
                style: VisualizerStyle::Bars,
                reduced_motion: false,
                cached_pos: work_area_position(width, height, bottom_margin),
                started_at: now,
                last_present: now,
                motion: OverlayMotion::default(),
                pointer_in_pill: None,
                tracking_mouse: false,
                pressed_on_stop: false,
            })
        }

        fn hovering_stop(&self) -> bool {
            self.pointer_in_pill
                .is_some_and(|(x, y)| self.view.content.hit_stop(self.width, self.height, x, y))
        }

        unsafe fn prepare(&mut self, snap: Snapshot) {
            let mut animations = 1_i32;
            self.reduced_motion = SystemParametersInfoW(
                SPI_GETCLIENTAREAANIMATION,
                0,
                (&raw mut animations).cast(),
                0,
            ) != 0
                && animations == 0;
            if self.view == snap.view && self.style == snap.visualizer_style {
                return;
            }
            // Even two consecutive "recording" events may have different owners.
            self.pressed_on_stop = false;
            if self.view.owner != snap.view.owner {
                self.motion = OverlayMotion::default();
            }
            self.view = snap.view;
            self.style = snap.visualizer_style;
            render_pill_background_for_style(
                &mut self.backdrop,
                self.width,
                self.height,
                self.style,
                self.view.content,
            );
            let Some(label) = self.view.content.label() else {
                return;
            };
            let scale = self.width as f32 / LOGICAL_PILL_WIDTH;
            let px = |value: f32| (value * scale).round() as i32;
            let [left, top, right, bottom] = status_label_bounds(self.width);
            let rect = RECT {
                left,
                top,
                right,
                bottom,
            };
            let len = self.backdrop.len();
            std::ptr::copy_nonoverlapping(self.backdrop.as_ptr(), self.bits, len);
            SetBkMode(self.hdc, TRANSPARENT as i32);
            let font = make_font(px(13.0), 500);
            draw_text_rect(
                self.hdc,
                font,
                (244, 250, 250),
                label,
                rect,
                DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
            );
            DeleteObject(font);
            GdiFlush();
            // GDI clears destination alpha under glyphs. This rectangle lies
            // entirely inside the opaque capsule, away from its shadow.
            self.backdrop
                .copy_from_slice(std::slice::from_raw_parts(self.bits, len));
            for y in rect.top..rect.bottom {
                let row = (y * self.width) as usize;
                for x in rect.left..rect.right {
                    self.backdrop[(row + x as usize) * 4 + 3] = 255;
                }
            }
        }

        unsafe fn present(&mut self, hwnd: HWND, rt: &OverlayRuntime, snap: Snapshot) {
            if self.view != snap.view || self.style != snap.visualizer_style {
                // A sync message for a different background is already queued.
                return;
            }
            let now = Instant::now();
            let dt_ms = (now.duration_since(self.last_present).as_secs_f32() * 1000.0).min(100.0);
            self.last_present = now;
            let animate = self.motion.advance(
                self.view.content,
                snap.level,
                self.pointer_in_pill.is_some(),
                self.reduced_motion,
                dt_ms,
            );
            let slice = std::slice::from_raw_parts_mut(self.bits, self.backdrop.len());
            slice.copy_from_slice(&self.backdrop);
            let frame = RenderFrameParams {
                content: self.view.content,
                style: self.style,
                bar_count: snap.visualizer_bar_count,
                phase: if self.reduced_motion {
                    0.0
                } else {
                    self.started_at.elapsed().as_secs_f32()
                },
                envelope: self.motion.envelope,
                stop_hover_alpha: self.motion.hover,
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
        let hovered = surface.pointer_in_pill.is_some();
        surface.pointer_in_pill = point;
        if hovered == point.is_some() {
            return;
        }
        if surface.view.content == OverlayContent::Recording {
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
                        if !surface.tracking_mouse {
                            let mut tme = TRACKMOUSEEVENT {
                                cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
                                dwFlags: TME_LEAVE,
                                hwndTrack: hwnd,
                                dwHoverTime: 0,
                            };
                            if TrackMouseEvent(&mut tme) != 0 {
                                surface.tracking_mouse = true;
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
                        surface.tracking_mouse = false;
                        surface.pressed_on_stop = false;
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
                        surface.pressed_on_stop = surface.hovering_stop()
                            && (surface.view.content != OverlayContent::Recording
                                || surface.motion.hover > 0.005);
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
                    let pressed = std::mem::take(&mut surface.pressed_on_stop);
                    (pressed
                        && surface
                            .view
                            .content
                            .hit_stop(surface.width, surface.height, x, y))
                    .then_some(surface.view)
                });
                if let (Some(view), Some(Ok(rt))) = (displayed, RUNTIME.get()) {
                    request_stop(rt, view);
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
                                surface.view = snap.view;
                                surface.motion = OverlayMotion::default();
                                surface.pointer_in_pill = None;
                                surface.tracking_mouse = false;
                                surface.pressed_on_stop = false;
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
                                    if surface.pointer_in_pill.is_some() {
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
pub use imp::{ensure_created, is_visible, set_visualizer_settings, sync_visibility, update_rms};
