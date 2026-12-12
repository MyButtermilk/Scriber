//! Lightweight native Win32 Tray Panel window host.
//!
//! Pairs Windows 11 DWM rounded corners/shadow with the pure-Rust chrome
//! renderer in `win32_tray_panel_render` and ClearType `Segoe UI` text drawing.
//! Consumes 0 MB WebView2 and 0% CPU when hidden.

#[cfg(all(not(test), windows))]
pub use crate::win32_tray_panel_render::TrayPanelModel;

#[cfg(all(not(test), windows))]
mod imp {
    use std::ffi::c_void;
    use std::ptr::{null, null_mut};
    use std::sync::atomic::{AtomicIsize, AtomicUsize, Ordering};
    use std::sync::{mpsc, Arc, Mutex, OnceLock};
    use std::time::{Duration, Instant};

    use windows_sys::Win32::Foundation::{
        COLORREF, HWND, LPARAM, LRESULT, POINT, RECT, SIZE, WPARAM,
    };
    use windows_sys::Win32::Graphics::Gdi::{
        BeginPaint, CreateCompatibleDC, CreateDIBSection, CreateFontW, DeleteDC, DeleteObject,
        DrawTextW, EndPaint, GdiFlush, GetDC, GetDeviceCaps, GetMonitorInfoW, MonitorFromPoint,
        ReleaseDC, SelectObject, SetBkMode, SetTextColor, AC_SRC_ALPHA, AC_SRC_OVER, BITMAPINFO,
        BITMAPINFOHEADER, BI_RGB, BLENDFUNCTION, CLEARTYPE_QUALITY, DIB_RGB_COLORS, DT_CENTER,
        DT_END_ELLIPSIS, DT_LEFT, DT_NOPREFIX, DT_SINGLELINE, DT_VCENTER, HBITMAP, HDC, HFONT,
        LOGPIXELSX, MONITORINFO, MONITOR_DEFAULTTONEAREST, PAINTSTRUCT, TRANSPARENT,
    };
    use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
    use windows_sys::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER, KEY_READ,
    };
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        GetKeyState, TrackMouseEvent, TME_LEAVE, TRACKMOUSEEVENT,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DefWindowProcW, DispatchMessageW, GetCursorPos, GetForegroundWindow,
        GetMessageW, IsWindowVisible, KillTimer, LoadCursorW, PostMessageW, RegisterClassExW,
        SetCursor, SetForegroundWindow, SetTimer, SetWindowPos, ShowWindow, SystemParametersInfoW,
        TranslateMessage, UpdateLayeredWindow, HTCLIENT, HWND_TOPMOST, IDC_ARROW, IDC_HAND, MSG,
        SPI_GETWORKAREA, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SW_HIDE, SW_SHOW,
        ULW_ALPHA, WA_INACTIVE, WM_ACTIVATE, WM_APP, WM_DESTROY, WM_ERASEBKGND, WM_KEYDOWN,
        WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE, WM_PAINT, WM_SETCURSOR, WM_TIMER, WNDCLASSEXW,
        WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_TOPMOST, WS_POPUP,
    };

    use crate::win32_tray_panel_render::{
        build_layout, hit_test_layout, icon_glyph, palette_for_theme, panel_scale,
        render_panel_chrome, restore_text_alpha, shortcut_badge_rect, CopyState, HoverTarget,
        Navigation, PanelDrawContext, PanelLayout, RecentState, RowIcon, RowVariant,
        TrayPanelModel, TrayPanelRecentItem, TrayPanelView, CHEVRON_RIGHT_GLYPH, LOGICAL_WIDTH,
        PAD_X, PAD_Y, SHADOW_PAD,
    };

    const WM_MOUSELEAVE: u32 = 0x02A3;
    const VK_BACK_KEY: usize = 0x08;
    const VK_TAB_KEY: usize = 0x09;
    const VK_SHIFT_KEY: i32 = 0x10;
    const VK_END_KEY: usize = 0x23;
    const VK_HOME_KEY: usize = 0x24;
    const VK_LEFT_KEY: usize = 0x25;
    const VK_RIGHT_KEY: usize = 0x27;
    const VK_RETURN_KEY: usize = 0x0D;
    const VK_ESCAPE_KEY: usize = 0x1B;
    const VK_SPACE_KEY: usize = 0x20;
    const VK_UP_KEY: usize = 0x26;
    const VK_DOWN_KEY: usize = 0x28;
    const WM_TRAY_SHOW: u32 = WM_APP + 10;
    const WM_TRAY_HIDE: u32 = WM_APP + 11;
    const WM_TRAY_REFRESH: u32 = WM_APP + 12;
    const WM_TRAY_TOGGLE: u32 = WM_APP + 13;
    const FOCUS_WATCH_TIMER_ID: usize = 1;
    const DEACTIVATE_TOGGLE_COOLDOWN_MS: u128 = 240;

    type ActionCallback = Arc<dyn Fn(String) -> Result<(), String> + Send + Sync + 'static>;
    type RefreshRecentCallback = Arc<dyn Fn() + Send + Sync + 'static>;

    #[inline]
    fn rgb_colorref(rgb: (u8, u8, u8)) -> COLORREF {
        (rgb.0 as u32) | ((rgb.1 as u32) << 8) | ((rgb.2 as u32) << 16)
    }

    fn utf16_null(text: &str) -> Vec<u16> {
        text.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn detect_windows_dark_theme() -> bool {
        unsafe {
            let subkey =
                utf16_null("Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize");
            let value_name = utf16_null("AppsUseLightTheme");
            let mut hkey: HKEY = null_mut();
            if RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, KEY_READ, &mut hkey) != 0 {
                return false;
            }
            let mut data: u32 = 1;
            let mut data_size: u32 = std::mem::size_of::<u32>() as u32;
            let rc = RegQueryValueExW(
                hkey,
                value_name.as_ptr(),
                null_mut(),
                null_mut(),
                (&mut data as *mut u32).cast::<u8>(),
                &mut data_size,
            );
            RegCloseKey(hkey);
            rc == 0 && data == 0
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
                        let get_dpi = std::mem::transmute::<
                            unsafe extern "system" fn() -> isize,
                            unsafe extern "system" fn(HWND) -> u32,
                        >(proc_addr);
                        let dpi = get_dpi(hwnd);
                        if dpi >= 96 {
                            return (dpi as f32 / 96.0).clamp(1.0, 2.75);
                        }
                    }
                }
            }
            let dc = GetDC(null_mut());
            if dc.is_null() {
                return 1.0;
            }
            let dpi = GetDeviceCaps(dc, LOGPIXELSX as i32);
            ReleaseDC(null_mut(), dc);
            if dpi <= 0 {
                1.0
            } else {
                (dpi as f32 / 96.0).clamp(1.0, 2.75)
            }
        }
    }

    fn cursor_work_area() -> RECT {
        let mut rect = RECT {
            left: 0,
            top: 0,
            right: 1920,
            bottom: 1040,
        };
        unsafe {
            let mut cursor = POINT { x: 0, y: 0 };
            let got_monitor = if GetCursorPos(&mut cursor) != 0 {
                let hmon = MonitorFromPoint(cursor, MONITOR_DEFAULTTONEAREST);
                if !hmon.is_null() {
                    let mut mi: MONITORINFO = std::mem::zeroed();
                    mi.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
                    if GetMonitorInfoW(hmon, &mut mi) != 0 {
                        rect = mi.rcWork;
                        true
                    } else {
                        false
                    }
                } else {
                    false
                }
            } else {
                false
            };
            if !got_monitor {
                let _ = SystemParametersInfoW(
                    SPI_GETWORKAREA,
                    0,
                    (&mut rect as *mut RECT).cast::<c_void>(),
                    0,
                );
            }
        }
        rect
    }

    struct PanelShared {
        model: TrayPanelModel,
        view: TrayPanelView,
        on_action: Option<ActionCallback>,
        on_refresh_recent: Option<RefreshRecentCallback>,
        last_deactivated_at: Option<Instant>,
        copy_pending: bool,
    }

    struct PanelRuntime {
        hwnd: AtomicIsize,
        show_gen: AtomicUsize,
        shared: Mutex<PanelShared>,
    }

    static PANEL_RUNTIME: OnceLock<Result<PanelRuntime, String>> = OnceLock::new();

    struct PaintState {
        scale: f32,
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        hover: HoverTarget,
        pressed_target: HoverTarget,
        watch_initial_fg: isize,
        tracking_mouse: bool,
        work_area: RECT,
        dark: bool,
        layout: PanelLayout,
    }

    thread_local! {
        static THREAD_PAINT: std::cell::RefCell<Option<PaintState>> = const { std::cell::RefCell::new(None) };
    }

    static SWITZER_LOADED: OnceLock<bool> = OnceLock::new();

    fn ensure_switzer_loaded() -> bool {
        *SWITZER_LOADED.get_or_init(|| unsafe {
            let gdi32 = utf16_null("gdi32.dll");
            let hmod = GetModuleHandleW(gdi32.as_ptr());
            if hmod.is_null() {
                return false;
            }
            let Some(proc_addr) =
                GetProcAddress(hmod, c"AddFontMemResourceEx".as_ptr().cast::<u8>())
            else {
                return false;
            };
            let add_font = std::mem::transmute::<
                unsafe extern "system" fn() -> isize,
                unsafe extern "system" fn(*const c_void, u32, *mut c_void, *mut u32) -> *mut c_void,
            >(proc_addr);
            let mut ok = true;
            for bytes in [
                include_bytes!("../icons/switzer-400.otf").as_slice(),
                include_bytes!("../icons/switzer-500.otf").as_slice(),
                include_bytes!("../icons/switzer-600.otf").as_slice(),
            ] {
                let mut count: u32 = 0;
                let handle = add_font(
                    bytes.as_ptr().cast(),
                    bytes.len() as u32,
                    null_mut(),
                    &mut count,
                );
                if handle.is_null() || count == 0 {
                    ok = false;
                }
            }
            ok
        })
    }

    unsafe fn make_font(px_height: i32, weight: i32) -> HFONT {
        let (face_name, gdi_weight) = if ensure_switzer_loaded() {
            if weight >= 600 {
                ("Switzer Semibold", 400)
            } else if weight >= 500 {
                ("Switzer Medium", 400)
            } else {
                ("Switzer", 400)
            }
        } else {
            ("Segoe UI", weight)
        };
        let face = utf16_null(face_name);
        CreateFontW(
            -px_height.max(10),
            0,
            0,
            0,
            gdi_weight,
            0,
            0,
            0,
            1,
            0,
            0,
            CLEARTYPE_QUALITY as u32,
            0,
            face.as_ptr(),
        )
    }

    unsafe fn make_icon_font(px_height: i32) -> HFONT {
        let face = utf16_null("Segoe Fluent Icons");
        CreateFontW(
            -px_height.max(10),
            0,
            0,
            0,
            400,
            0,
            0,
            0,
            1,
            0,
            0,
            CLEARTYPE_QUALITY as u32,
            0,
            face.as_ptr(),
        )
    }

    unsafe fn draw_text_rect(
        hdc: HDC,
        font: HFONT,
        color: (u8, u8, u8),
        text: &str,
        mut rect: RECT,
        flags: u32,
    ) {
        if text.is_empty() || rect.right <= rect.left || rect.bottom <= rect.top {
            return;
        }
        let old_font = SelectObject(hdc, font);
        SetTextColor(hdc, rgb_colorref(color));
        let wide: Vec<u16> = text.encode_utf16().collect();
        DrawTextW(
            hdc,
            wide.as_ptr(),
            wide.len() as i32,
            &mut rect,
            flags | DT_NOPREFIX,
        );
        SelectObject(hdc, old_font);
    }

    unsafe fn present_panel(
        hwnd: HWND,
        model: &TrayPanelModel,
        view: TrayPanelView,
        state: &PaintState,
    ) {
        let w = state.width;
        let h = state.height;
        let s = state.scale;
        let ox = (SHADOW_PAD * s).round() as i32;
        let oy = (SHADOW_PAD * s).round() as i32;
        let pal = palette_for_theme(state.dark);

        let screen_dc = GetDC(null_mut());
        if screen_dc.is_null() {
            return;
        }
        let mem_dc = CreateCompatibleDC(screen_dc);
        if mem_dc.is_null() {
            ReleaseDC(null_mut(), screen_dc);
            return;
        }
        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h,
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut raw_bits: *mut c_void = null_mut();
        let hbm: HBITMAP =
            CreateDIBSection(mem_dc, &bmi, DIB_RGB_COLORS, &mut raw_bits, null_mut(), 0);
        if hbm.is_null() || raw_bits.is_null() {
            DeleteDC(mem_dc);
            ReleaseDC(null_mut(), screen_dc);
            return;
        }
        let old_bm = SelectObject(mem_dc, hbm);
        let buf =
            std::slice::from_raw_parts_mut(raw_bits as *mut u8, (w as usize) * (h as usize) * 4);

        let draw_ctx = PanelDrawContext {
            model,
            layout: &state.layout,
            pal,
            hover: state.hover,
            scale: s,
        };
        render_panel_chrome(buf, w, h, &draw_ctx);

        SetBkMode(mem_dc, TRANSPARENT as i32);
        let f_title = make_font((19.5 * s).round() as i32, 600);
        let f_version = make_font((11.5 * s).round() as i32, 500);
        let f_status = make_font((12.0 * s).round() as i32, 500);
        let f_row = make_font((13.5 * s).round() as i32, 500);
        let f_row_bold = make_font((13.8 * s).round() as i32, 600);
        let f_detail = make_font((11.5 * s).round() as i32, 400);
        let f_badge = make_font((11.0 * s).round() as i32, 600);
        let f_icon = make_icon_font((15.0 * s).round() as i32);
        let f_chevron = make_icon_font((11.0 * s).round() as i32);

        let text_rect = |left: f32, top: f32, right: f32, bottom: f32| RECT {
            left: ox + (left * s).round() as i32,
            top: oy + (top * s).round() as i32,
            right: ox + (right * s).round() as i32,
            bottom: oy + (bottom * s).round() as i32,
        };
        let row_flags = DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS;
        draw_text_rect(
            mem_dc,
            f_title,
            pal.text_primary,
            "Scriber",
            text_rect(PAD_X + 43.0, PAD_Y, 129.0, PAD_Y + 40.0),
            row_flags,
        );
        if !model.app_version.is_empty() {
            let ver = format!("v{}", model.app_version.trim_start_matches(['v', 'V']));
            draw_text_rect(
                mem_dc,
                f_version,
                pal.text_secondary,
                &ver,
                text_rect(
                    131.0,
                    PAD_Y + 2.0,
                    LOGICAL_WIDTH - PAD_X - 115.0,
                    PAD_Y + 40.0,
                ),
                row_flags,
            );
        }
        draw_text_rect(
            mem_dc,
            f_status,
            pal.text_primary,
            model.status_label(),
            text_rect(
                LOGICAL_WIDTH - PAD_X - 90.0,
                PAD_Y,
                LOGICAL_WIDTH - PAD_X,
                PAD_Y + 40.0,
            ),
            row_flags,
        );
        if view == TrayPanelView::Recent {
            if let Some((bx, by, bw, bh)) = state.layout.back_rect {
                draw_text_rect(
                    mem_dc,
                    f_icon,
                    pal.text_primary,
                    icon_glyph(RowIcon::Back),
                    RECT {
                        left: ox + (bx * s).round() as i32,
                        top: oy + (by * s).round() as i32,
                        right: ox + ((bx + bw) * s).round() as i32,
                        bottom: oy + ((by + bh) * s).round() as i32,
                    },
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                );
                let title = if model.is_german {
                    "Letzte Transkripte"
                } else {
                    "Recent Transcripts"
                };
                draw_text_rect(
                    mem_dc,
                    f_row_bold,
                    pal.text_primary,
                    title,
                    RECT {
                        left: ox + ((bx + bw + 8.0) * s).round() as i32,
                        top: oy + (by * s).round() as i32,
                        right: ox + ((LOGICAL_WIDTH - PAD_X - 38.0) * s).round() as i32,
                        bottom: oy + ((by + bh) * s).round() as i32,
                    },
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                );
            }
            if let Some((rx, ry, rw, rh)) = state.layout.refresh_rect {
                draw_text_rect(
                    mem_dc,
                    f_icon,
                    pal.text_secondary,
                    icon_glyph(RowIcon::Refresh),
                    RECT {
                        left: ox + (rx * s).round() as i32,
                        top: oy + (ry * s).round() as i32,
                        right: ox + ((rx + rw) * s).round() as i32,
                        bottom: oy + ((ry + rh) * s).round() as i32,
                    },
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                );
            }
        }

        for (idx, row) in state.layout.rows.iter().enumerate() {
            let is_hovered = row.enabled && state.hover == HoverTarget::Row(idx);
            let is_colored = matches!(row.variant, RowVariant::Primary | RowVariant::DangerPrimary);
            let label_color = row.foreground(is_hovered, pal);
            let detail_color = if row.variant == RowVariant::Success {
                pal.accent
            } else {
                pal.text_secondary
            };

            let rx = ox + (row.x * s).round() as i32;
            let ry = oy + (row.y * s).round() as i32;
            let rw = (row.w * s).round() as i32;
            let rh = (row.h * s).round() as i32;
            let icon_cx = rx + (21.0 * s).round() as i32;
            let icon_cy = ry + rh / 2;
            let icon_half = (14.0 * s).round() as i32;
            draw_text_rect(
                mem_dc,
                f_icon,
                row.icon_color(is_hovered, pal),
                icon_glyph(row.icon),
                RECT {
                    left: icon_cx - icon_half,
                    top: icon_cy - icon_half,
                    right: icon_cx + icon_half,
                    bottom: icon_cy + icon_half,
                },
                DT_CENTER | DT_VCENTER | DT_SINGLELINE,
            );
            if row.trailing_chevron {
                draw_text_rect(
                    mem_dc,
                    f_chevron,
                    pal.text_secondary,
                    CHEVRON_RIGHT_GLYPH,
                    RECT {
                        left: rx + rw - (24.0 * s).round() as i32,
                        top: ry,
                        right: rx + rw - (6.0 * s).round() as i32,
                        bottom: ry + rh,
                    },
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                );
            }

            let tx = rx + (42.0 * s).round() as i32;
            let badge_rect = shortcut_badge_rect(row, s);
            let tr = if let Some((bx, _, _, _)) = badge_rect {
                (bx.round() as i32 - (8.0 * s).round() as i32).max(tx + 20)
            } else if row.trailing_chevron {
                (rx + rw - (26.0 * s).round() as i32).max(tx + 20)
            } else {
                (rx + rw - (10.0 * s).round() as i32).max(tx + 20)
            };
            let font_main = if is_colored || row.variant == RowVariant::Update {
                f_row_bold
            } else {
                f_row
            };

            if row.detail.is_empty() {
                draw_text_rect(
                    mem_dc,
                    font_main,
                    label_color,
                    &row.label,
                    RECT {
                        left: tx,
                        top: ry,
                        right: tr,
                        bottom: ry + rh,
                    },
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                );
            } else {
                let mid = ry + (rh as f32 * 0.52).round() as i32;
                draw_text_rect(
                    mem_dc,
                    font_main,
                    label_color,
                    &row.label,
                    RECT {
                        left: tx,
                        top: ry + (4.0 * s).round() as i32,
                        right: tr,
                        bottom: mid + (2.0 * s).round() as i32,
                    },
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                );
                draw_text_rect(
                    mem_dc,
                    f_detail,
                    detail_color,
                    &row.detail,
                    RECT {
                        left: tx,
                        top: mid - (1.0 * s).round() as i32,
                        right: tr,
                        bottom: ry + rh - (4.0 * s).round() as i32,
                    },
                    DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                );
            }

            if let Some((bx, by, bw, bh)) = badge_rect {
                draw_text_rect(
                    mem_dc,
                    f_badge,
                    if is_colored {
                        (255, 255, 255)
                    } else {
                        pal.badge_fg
                    },
                    &row.shortcut,
                    RECT {
                        left: bx.round() as i32,
                        top: by.round() as i32,
                        right: (bx + bw).round() as i32,
                        bottom: (by + bh).round() as i32,
                    },
                    DT_CENTER | DT_VCENTER | DT_SINGLELINE,
                );
            }
        }

        GdiFlush();
        restore_text_alpha(buf, w as usize, h as usize, s);

        let pt_dst = POINT {
            x: state.x,
            y: state.y,
        };
        let size = SIZE { cx: w, cy: h };
        let pt_src = POINT { x: 0, y: 0 };
        let blend = BLENDFUNCTION {
            BlendOp: AC_SRC_OVER as u8,
            BlendFlags: 0,
            SourceConstantAlpha: 255,
            AlphaFormat: AC_SRC_ALPHA as u8,
        };
        let _ = UpdateLayeredWindow(
            hwnd,
            null_mut(),
            &pt_dst,
            &size,
            mem_dc,
            &pt_src,
            0,
            &blend,
            ULW_ALPHA,
        );

        DeleteObject(f_title);
        DeleteObject(f_version);
        DeleteObject(f_status);
        DeleteObject(f_row);
        DeleteObject(f_row_bold);
        DeleteObject(f_detail);
        DeleteObject(f_badge);
        DeleteObject(f_icon);
        DeleteObject(f_chevron);
        SelectObject(mem_dc, old_bm);
        DeleteObject(hbm);
        DeleteDC(mem_dc);
        ReleaseDC(null_mut(), screen_dc);
    }

    unsafe fn repaint_current(hwnd: HWND) {
        if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
            let (model, view) = {
                let shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                (shared.model.clone(), shared.view)
            };
            THREAD_PAINT.with(|cell| {
                if let Some(state) = cell.borrow().as_ref() {
                    present_panel(hwnd, &model, view, state);
                }
            });
        }
    }

    unsafe fn sync_geometry_and_show(
        hwnd: HWND,
        model: &TrayPanelModel,
        view: TrayPanelView,
        show: bool,
    ) {
        let rect = if show {
            let rect = cursor_work_area();
            // The hidden HWND can still be on a different monitor. Move it
            // before reading its DPI so the first frame uses the right scale.
            if IsWindowVisible(hwnd) == 0 {
                SetWindowPos(
                    hwnd,
                    HWND_TOPMOST,
                    rect.right - 2,
                    rect.bottom - 2,
                    1,
                    1,
                    SWP_NOACTIVATE | SWP_NOZORDER,
                );
            }
            rect
        } else {
            THREAD_PAINT
                .with(|c| c.borrow().as_ref().map(|state| state.work_area))
                .unwrap_or_else(cursor_work_area)
        };
        let scale = panel_scale(
            dpi_scale_for_window(hwnd),
            rect.right - rect.left,
            rect.bottom - rect.top,
        );
        let max_height = (rect.bottom - rect.top) as f32 / scale - 2.0 * SHADOW_PAD;
        let layout = build_layout(model, view, max_height);
        let phys_w = ((layout.width + 2.0 * SHADOW_PAD) * scale).round().max(1.0) as i32;
        let phys_h = ((layout.height + 2.0 * SHADOW_PAD) * scale)
            .round()
            .max(1.0) as i32;
        let x = (rect.right - phys_w).max(rect.left);
        let y = (rect.bottom - phys_h).max(rect.top);
        let dark = detect_windows_dark_theme();

        THREAD_PAINT.with(|cell| {
            let mut state = PaintState {
                scale,
                x,
                y,
                width: phys_w,
                height: phys_h,
                hover: HoverTarget::None,
                pressed_target: HoverTarget::None,
                watch_initial_fg: 0,
                tracking_mouse: false,
                work_area: rect,
                dark,
                layout,
            };
            if !show {
                if let Some(old) = cell.borrow().as_ref() {
                    state.watch_initial_fg = old.watch_initial_fg;
                    state.tracking_mouse = old.tracking_mouse;
                    state.hover = match (old.layout.back_rect.is_some(), view) {
                        (false, TrayPanelView::Recent) => HoverTarget::Back,
                        (true, TrayPanelView::Main) => state.layout.target_for("__view_recent"),
                        _ => state.layout.restored_target(&old.layout, old.hover),
                    };
                }
            }
            *cell.borrow_mut() = Some(state);
            if let Some(state) = cell.borrow().as_ref() {
                present_panel(hwnd, model, view, state);
            }
        });

        if show {
            SetWindowPos(hwnd, HWND_TOPMOST, x, y, phys_w, phys_h, 0);
            ShowWindow(hwnd, SW_SHOW);
            SetForegroundWindow(hwnd);
            let fg = GetForegroundWindow();
            if fg != hwnd {
                THREAD_PAINT.with(|cell| {
                    if let Some(state) = cell.borrow_mut().as_mut() {
                        state.watch_initial_fg = fg as isize;
                    }
                });
                SetTimer(hwnd, FOCUS_WATCH_TIMER_ID, 150, None);
            } else {
                let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
            }
        } else {
            SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            );
        }
    }

    unsafe fn activate_target(hwnd: HWND, target: HoverTarget) {
        let action = THREAD_PAINT.with(|cell| {
            cell.borrow()
                .as_ref()?
                .layout
                .action(target)
                .map(str::to_owned)
        });
        let (Some(action), Some(Ok(rt))) = (action, PANEL_RUNTIME.get()) else {
            return;
        };
        match action.as_str() {
            "__back" | "__view_recent" | "__refresh_recent" => {
                let (model, view, refresh) = {
                    let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                    rt.show_gen.fetch_add(1, Ordering::AcqRel);
                    shared.view = if action == "__back" {
                        TrayPanelView::Main
                    } else {
                        TrayPanelView::Recent
                    };
                    shared.model.copy = None;
                    let need_refresh = action == "__refresh_recent"
                        || (action == "__view_recent"
                            && shared.model.recent_state != RecentState::Loading);
                    let cb = if need_refresh {
                        shared.on_refresh_recent.clone()
                    } else {
                        None
                    };
                    (shared.model.clone(), shared.view, cb)
                };
                sync_geometry_and_show(hwnd, &model, view, false);
                if let Some(cb) = refresh {
                    std::thread::spawn(move || cb());
                }
            }
            "check_updates" => {
                let (model, view, callback) = {
                    let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                    if shared.model.checking_updates || shared.model.update_installing {
                        return;
                    }
                    shared.model.checking_updates = true;
                    shared.model.update_check_message.clear();
                    (shared.model.clone(), shared.view, shared.on_action.clone())
                };
                sync_geometry_and_show(hwnd, &model, view, false);
                if let Some(cb) = callback {
                    std::thread::spawn(move || {
                        let _ = cb(action);
                    });
                }
            }
            _ => {
                let copy_id = action.strip_prefix("copy_transcript:").map(str::to_owned);
                let (callback, generation) = {
                    let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                    let Some(cb) = shared.on_action.clone() else {
                        return;
                    };
                    if let Some(id) = &copy_id {
                        if shared.copy_pending
                            || shared.view != TrayPanelView::Recent
                            || !shared
                                .model
                                .recent
                                .iter()
                                .any(|entry| entry.available && entry.id == *id)
                        {
                            return;
                        }
                        shared.copy_pending = true;
                        shared.model.copy = Some((id.clone(), CopyState::Pending));
                    }
                    (
                        cb,
                        rt.show_gen.fetch_add(1, Ordering::AcqRel).wrapping_add(1),
                    )
                };
                if copy_id.is_some() {
                    let _ = PostMessageW(hwnd, WM_TRAY_REFRESH, 0, 0);
                } else {
                    let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                    ShowWindow(hwnd, SW_HIDE);
                }
                std::thread::spawn(move || {
                    let ok = callback(action).is_ok();
                    if let Some(id) = copy_id {
                        finish_copy(rt, id, generation, ok);
                    }
                });
            }
        }
    }

    fn finish_copy(rt: &PanelRuntime, id: String, generation: usize, ok: bool) {
        {
            let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
            shared.copy_pending = false;
            if rt.show_gen.load(Ordering::Acquire) != generation
                || shared.view != TrayPanelView::Recent
            {
                return;
            }
            shared.model.copy = Some((
                id,
                if ok {
                    CopyState::Copied
                } else {
                    CopyState::Failed
                },
            ));
        }
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if !hwnd.is_null() {
            unsafe {
                // A timer belongs to the individual selection. Returning to the
                // menu or copying another row cannot dismiss a newer opening.
                let _ = PostMessageW(hwnd, WM_TRAY_REFRESH, if ok { generation } else { 0 }, 0);
            }
        }
    }

    unsafe fn open_panel(hwnd: HWND, rt: &PanelRuntime) {
        let (model, refresh) = {
            let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
            rt.show_gen.fetch_add(1, Ordering::AcqRel);
            shared.view = TrayPanelView::Main;
            shared.model.copy = None;
            if !shared.model.checking_updates {
                shared.model.update_check_message.clear();
            }
            (shared.model.clone(), shared.on_refresh_recent.clone())
        };
        sync_geometry_and_show(hwnd, &model, TrayPanelView::Main, true);
        if let Some(cb) = refresh {
            std::thread::spawn(move || cb());
        }
    }

    unsafe extern "system" fn tray_panel_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_ERASEBKGND => 1,
            WM_SETCURSOR => {
                if (lparam as u32 & 0xFFFF) == HTCLIENT {
                    let hover = THREAD_PAINT.with(|c| {
                        c.borrow()
                            .as_ref()
                            .map(|s| s.hover)
                            .unwrap_or(HoverTarget::None)
                    });
                    let cursor = LoadCursorW(
                        null_mut(),
                        if hover != HoverTarget::None {
                            IDC_HAND
                        } else {
                            IDC_ARROW
                        },
                    );
                    if !cursor.is_null() {
                        SetCursor(cursor);
                    }
                    return 1;
                }
                DefWindowProcW(hwnd, msg, wparam, lparam)
            }
            WM_MOUSEMOVE => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                let changed = THREAD_PAINT.with(|cell| {
                    if let Some(state) = cell.borrow_mut().as_mut() {
                        if !state.tracking_mouse {
                            let mut tme = TRACKMOUSEEVENT {
                                cbSize: std::mem::size_of::<TRACKMOUSEEVENT>() as u32,
                                dwFlags: TME_LEAVE,
                                hwndTrack: hwnd,
                                dwHoverTime: 0,
                            };
                            if TrackMouseEvent(&mut tme) != 0 {
                                state.tracking_mouse = true;
                            }
                        }
                        let next = hit_test_layout(&state.layout, state.scale, x, y);
                        if next != state.hover {
                            state.hover = next;
                            let cursor = LoadCursorW(
                                null_mut(),
                                if next != HoverTarget::None {
                                    IDC_HAND
                                } else {
                                    IDC_ARROW
                                },
                            );
                            if !cursor.is_null() {
                                SetCursor(cursor);
                            }
                            return true;
                        }
                    }
                    false
                });
                if changed {
                    repaint_current(hwnd);
                }
                0
            }
            WM_MOUSELEAVE => {
                let changed = THREAD_PAINT.with(|cell| {
                    if let Some(state) = cell.borrow_mut().as_mut() {
                        state.tracking_mouse = false;
                        state.pressed_target = HoverTarget::None;
                        if state.hover != HoverTarget::None {
                            state.hover = HoverTarget::None;
                            return true;
                        }
                    }
                    false
                });
                if changed {
                    repaint_current(hwnd);
                }
                0
            }
            WM_LBUTTONDOWN => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                THREAD_PAINT.with(|cell| {
                    if let Some(state) = cell.borrow_mut().as_mut() {
                        state.pressed_target = hit_test_layout(&state.layout, state.scale, x, y);
                    }
                });
                0
            }
            WM_LBUTTONUP => {
                let x = (lparam as i32 & 0xFFFF) as i16 as i32;
                let y = ((lparam as i32 >> 16) & 0xFFFF) as i16 as i32;
                let hit = THREAD_PAINT.with(|cell| {
                    if let Some(state) = cell.borrow_mut().as_mut() {
                        let up_target = hit_test_layout(&state.layout, state.scale, x, y);
                        let pressed = state.pressed_target;
                        state.pressed_target = HoverTarget::None;
                        if pressed != HoverTarget::None && pressed == up_target {
                            Some(up_target)
                        } else {
                            None
                        }
                    } else {
                        None
                    }
                });
                if let Some(target) = hit {
                    activate_target(hwnd, target);
                }
                0
            }
            WM_KEYDOWN => {
                match wparam {
                    VK_ESCAPE_KEY => {
                        let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                        ShowWindow(hwnd, SW_HIDE);
                    }
                    VK_UP_KEY | VK_DOWN_KEY | VK_TAB_KEY | VK_HOME_KEY | VK_END_KEY => {
                        let direction = match wparam {
                            VK_HOME_KEY => Navigation::First,
                            VK_END_KEY => Navigation::Last,
                            VK_UP_KEY => Navigation::Previous,
                            VK_TAB_KEY if GetKeyState(VK_SHIFT_KEY) < 0 => Navigation::Previous,
                            _ => Navigation::Next,
                        };
                        let changed = THREAD_PAINT.with(|cell| {
                            let mut paint = cell.borrow_mut();
                            let Some(state) = paint.as_mut() else {
                                return false;
                            };
                            let next = state.layout.navigate(state.hover, direction);
                            if state.hover == next {
                                return false;
                            }
                            state.hover = next;
                            true
                        });
                        if changed {
                            repaint_current(hwnd);
                        }
                    }
                    VK_BACK_KEY | VK_LEFT_KEY => activate_target(hwnd, HoverTarget::Back),
                    VK_RETURN_KEY | VK_SPACE_KEY | VK_RIGHT_KEY if lparam & (1 << 30) == 0 => {
                        // Do not turn key repeat into another clipboard or recorder command.
                        let target = THREAD_PAINT.with(|cell| {
                            let paint = cell.borrow();
                            let state = paint.as_ref()?;
                            if wparam == VK_RIGHT_KEY
                                && state.layout.action(state.hover) != Some("__view_recent")
                            {
                                return None;
                            }
                            Some(state.hover)
                        });
                        if let Some(target) = target {
                            activate_target(hwnd, target);
                        }
                    }
                    _ => {}
                }
                0
            }
            WM_TIMER => {
                if wparam > FOCUS_WATCH_TIMER_ID {
                    let _ = KillTimer(hwnd, wparam);
                    if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
                        if rt.show_gen.load(Ordering::Acquire) == wparam {
                            let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                            ShowWindow(hwnd, SW_HIDE);
                        }
                    }
                    return 0;
                }
                if wparam == FOCUS_WATCH_TIMER_ID {
                    if IsWindowVisible(hwnd) == 0 {
                        let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                    } else {
                        let fg = GetForegroundWindow();
                        let initial_fg = THREAD_PAINT.with(|cell| {
                            cell.borrow()
                                .as_ref()
                                .map(|s| s.watch_initial_fg)
                                .unwrap_or(0)
                        });
                        if fg == hwnd {
                            let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                        } else if (fg as isize) != initial_fg {
                            let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                            ShowWindow(hwnd, SW_HIDE);
                        }
                    }
                }
                0
            }
            WM_ACTIVATE => {
                if (wparam as u32 & 0xFFFF) == WA_INACTIVE {
                    let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                    if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
                        let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                        shared.last_deactivated_at = Some(Instant::now());
                    }
                    ShowWindow(hwnd, SW_HIDE);
                }
                0
            }
            WM_TRAY_TOGGLE => {
                if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
                    let visible_now = IsWindowVisible(hwnd) != 0;
                    let recently_deactivated = {
                        let shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                        shared
                            .last_deactivated_at
                            .map(|t| t.elapsed().as_millis() < DEACTIVATE_TOGGLE_COOLDOWN_MS)
                            .unwrap_or(false)
                    };
                    if visible_now || recently_deactivated {
                        let _ = KillTimer(hwnd, FOCUS_WATCH_TIMER_ID);
                        ShowWindow(hwnd, SW_HIDE);
                    } else {
                        open_panel(hwnd, rt);
                    }
                }
                0
            }
            WM_TRAY_SHOW => {
                if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
                    open_panel(hwnd, rt);
                }
                0
            }
            WM_TRAY_REFRESH => {
                if IsWindowVisible(hwnd) != 0 {
                    if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
                        let (model, view) = {
                            let shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
                            (shared.model.clone(), shared.view)
                        };
                        sync_geometry_and_show(hwnd, &model, view, false);
                        if wparam > FOCUS_WATCH_TIMER_ID
                            && wparam == rt.show_gen.load(Ordering::Acquire)
                        {
                            SetTimer(hwnd, wparam, 650, None);
                        }
                    }
                }
                0
            }
            WM_TRAY_HIDE => {
                ShowWindow(hwnd, SW_HIDE);
                0
            }
            WM_PAINT => {
                let mut ps: PAINTSTRUCT = std::mem::zeroed();
                let _ = BeginPaint(hwnd, &mut ps);
                EndPaint(hwnd, &ps);
                0
            }
            WM_DESTROY => 0,
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    fn start_panel_thread() -> Result<PanelRuntime, String> {
        let (ready_tx, ready_rx) = mpsc::sync_channel::<Result<isize, String>>(1);
        std::thread::Builder::new()
            .name("scriber-win32-tray-panel".to_string())
            .spawn(move || unsafe {
                let hinstance = GetModuleHandleW(null());
                let class_name = utf16_null("ScriberNativeTrayPanel");
                let arrow = LoadCursorW(null_mut(), IDC_ARROW);
                let wc = WNDCLASSEXW {
                    cbSize: std::mem::size_of::<WNDCLASSEXW>() as u32,
                    lpfnWndProc: Some(tray_panel_wnd_proc),
                    hInstance: hinstance,
                    hCursor: arrow,
                    lpszClassName: class_name.as_ptr(),
                    ..Default::default()
                };
                if RegisterClassExW(&wc) == 0 {
                    let _ =
                        ready_tx.send(Err("RegisterClassExW for tray panel failed".to_string()));
                    return;
                }
                let title = utf16_null("Scriber Tray");
                let hwnd = CreateWindowExW(
                    WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW,
                    class_name.as_ptr(),
                    title.as_ptr(),
                    WS_POPUP,
                    0,
                    0,
                    368,
                    540,
                    null_mut(),
                    null_mut(),
                    hinstance,
                    null(),
                );
                if hwnd.is_null() {
                    let _ = ready_tx.send(Err("CreateWindowExW for tray panel failed".to_string()));
                    return;
                }
                let _ = ready_tx.send(Ok(hwnd as isize));

                let mut msg: MSG = std::mem::zeroed();
                while GetMessageW(&mut msg, null_mut(), 0, 0) > 0 {
                    TranslateMessage(&msg);
                    DispatchMessageW(&msg);
                }
            })
            .map_err(|err| format!("failed to spawn Win32 tray panel thread: {err}"))?;

        let hwnd_raw = ready_rx
            .recv_timeout(Duration::from_secs(3))
            .map_err(|_| "Win32 tray panel initialization timed out".to_string())??;

        Ok(PanelRuntime {
            hwnd: AtomicIsize::new(hwnd_raw),
            show_gen: AtomicUsize::new(0),
            shared: Mutex::new(PanelShared {
                model: TrayPanelModel::default(),
                copy_pending: false,
                view: TrayPanelView::Main,
                on_action: None,
                on_refresh_recent: None,
                last_deactivated_at: None,
            }),
        })
    }

    fn runtime_ref() -> Result<&'static PanelRuntime, String> {
        PANEL_RUNTIME
            .get_or_init(start_panel_thread)
            .as_ref()
            .map_err(Clone::clone)
    }

    pub fn set_callbacks(
        on_action: impl Fn(String) -> Result<(), String> + Send + Sync + 'static,
        on_refresh_recent: impl Fn() + Send + Sync + 'static,
    ) -> Result<(), String> {
        let rt = runtime_ref()?;
        let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
        shared.on_action = Some(Arc::new(on_action));
        shared.on_refresh_recent = Some(Arc::new(on_refresh_recent));
        Ok(())
    }

    pub fn window_hwnd() -> Option<isize> {
        let rt = runtime_ref().ok()?;
        let raw = rt.hwnd.load(Ordering::Acquire);
        if raw == 0 {
            None
        } else {
            Some(raw)
        }
    }

    fn refresh_panel(rt: &PanelRuntime) {
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if !hwnd.is_null() {
            unsafe {
                let _ = PostMessageW(hwnd, WM_TRAY_REFRESH, 0, 0);
            }
        }
    }

    pub fn toggle(model: TrayPanelModel) -> Result<(), String> {
        let rt = runtime_ref()?;
        let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
        if hwnd.is_null() {
            return Err("Win32 tray panel HWND unavailable".to_string());
        }
        rt.shared
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .model
            .replace_status(model);
        unsafe {
            let _ = PostMessageW(hwnd, WM_TRAY_TOGGLE, 0, 0);
        }
        Ok(())
    }

    pub fn update_model(model: TrayPanelModel) {
        if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
            rt.shared
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .model
                .replace_status(model);
            refresh_panel(rt);
        }
    }

    pub fn set_update_check_result(checking: bool, message: String) {
        if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
            let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
            shared.model.checking_updates = checking;
            shared.model.update_check_message = message;
            drop(shared);
            refresh_panel(rt);
        }
    }

    pub fn begin_recent_refresh() -> Option<u64> {
        let rt = PANEL_RUNTIME.get()?.as_ref().ok()?;
        let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
        let request = shared.model.begin_recent_refresh();
        if shared.view == TrayPanelView::Recent {
            refresh_panel(rt);
        }
        Some(request)
    }

    pub fn finish_recent_refresh(request: u64, items: Option<Vec<TrayPanelRecentItem>>) {
        if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
            let mut shared = rt.shared.lock().unwrap_or_else(|p| p.into_inner());
            if shared.model.finish_recent_refresh(request, items)
                && shared.view == TrayPanelView::Recent
            {
                refresh_panel(rt);
            }
        }
    }

    pub fn hide() {
        if let Some(Ok(rt)) = PANEL_RUNTIME.get() {
            let hwnd = rt.hwnd.load(Ordering::Acquire) as HWND;
            if !hwnd.is_null() {
                unsafe {
                    let _ = PostMessageW(hwnd, WM_TRAY_HIDE, 0, 0);
                }
            }
        }
    }
}

#[cfg(all(not(test), windows))]
pub use imp::{
    begin_recent_refresh, finish_recent_refresh, hide, set_callbacks, set_update_check_result,
    toggle, update_model, window_hwnd,
};
