//! Text shared by the Windows tray and the recording indicator.
//! Register the embedded fonts once per process. Drawing an animation frame
//! must never register fonts or run text layout.

use std::ptr::null;
use std::sync::OnceLock;
use windows_sys::Win32::Foundation::{COLORREF, RECT};
use windows_sys::Win32::Graphics::Gdi::{
    AddFontMemResourceEx, CreateFontW, DrawTextW, SelectObject, SetTextColor, CLEARTYPE_QUALITY,
    DT_NOPREFIX, HDC, HFONT,
};

#[inline]
fn rgb_colorref(rgb: (u8, u8, u8)) -> COLORREF {
    (rgb.0 as u32) | ((rgb.1 as u32) << 8) | ((rgb.2 as u32) << 16)
}

pub(crate) fn utf16_null(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(std::iter::once(0)).collect()
}

fn switzer_loaded() -> bool {
    static LOADED: OnceLock<bool> = OnceLock::new();
    *LOADED.get_or_init(|| {
        [
            include_bytes!("../icons/switzer-400.otf").as_slice(),
            include_bytes!("../icons/switzer-500.otf").as_slice(),
            include_bytes!("../icons/switzer-600.otf").as_slice(),
        ]
        .into_iter()
        .all(|bytes| {
            let mut count = 0_u32;
            // Windows writes a font count through the last pointer despite
            // the const qualification in the generated windows-sys bindings.
            let handle = unsafe {
                AddFontMemResourceEx(
                    bytes.as_ptr().cast(),
                    bytes.len() as u32,
                    null(),
                    &raw mut count,
                )
            };
            !handle.is_null() && count > 0
        })
    })
}

pub(crate) unsafe fn make_font(px_height: i32, weight: i32) -> HFONT {
    let (face_name, gdi_weight) = if switzer_loaded() {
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
    create_font(face_name, px_height, gdi_weight)
}

pub(crate) unsafe fn make_icon_font(px_height: i32) -> HFONT {
    create_font("Segoe Fluent Icons", px_height, 400)
}

unsafe fn create_font(face_name: &str, px_height: i32, gdi_weight: i32) -> HFONT {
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

pub(crate) unsafe fn draw_text_rect(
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
