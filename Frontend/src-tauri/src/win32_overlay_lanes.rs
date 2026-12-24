//! Eight pixels at a time for the recording overlay.
//!
//! A closure or a function without `#[inline(always)]` is not compiled for
//! AVX2, and each operation in it then becomes a call. So nothing here passes
//! lanes through either.
//!
//! Every operation rounds exactly like the scalar `f32` one, so a frame has
//! the same bytes on each instruction set. Pixels are kept as whole numbers in
//! floats while several strokes blend over them.

use std::ops::{Add, Div, Mul, Sub};

pub const LANES: usize = 8;
/// Taller than the overlay at the largest supported scale (3.5).
pub const MAX_ROWS: usize = 512;
const CENTERS: [f32; LANES] = [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5];

/// Eight floats. A mask has all bits of a lane set, or none.
pub trait Lanes:
    Copy + Add<Output = Self> + Sub<Output = Self> + Mul<Output = Self> + Div<Output = Self>
{
    fn all(value: f32) -> Self;
    fn load(from: &[f32; LANES]) -> Self;
    fn store(self, to: &mut [f32; LANES]);
    /// The mask of the lanes that are less than the other's.
    fn below(self, other: Self) -> Self;
    /// Zero outside the mask. Two masks give their intersection.
    fn only(self, mask: Self) -> Self;
    fn min(self, other: Self) -> Self;
    fn max(self, other: Self) -> Self;
    fn sqrt(self) -> Self;
    /// Drop the fraction of numbers from 0 to 255.
    fn whole(self) -> Self;
    /// One byte of each pixel.
    fn byte<const SHIFT: i32>(pixels: &[u32; LANES]) -> Self;
    /// Put whole numbers from 0 to 255 into a byte that is still zero.
    fn put<const SHIFT: i32>(self, pixels: &mut [u32; LANES]);
}

macro_rules! operators {
    ($lanes:ident, $($trait:ident $method:ident |$a:ident, $b:ident| $body:expr;)*) => {$(
        impl $trait for $lanes {
            type Output = Self;
            #[inline(always)]
            fn $method(self, other: Self) -> Self {
                let ($a, $b) = (self, other);
                $body
            }
        }
    )*};
}

#[cfg(any(test, not(target_arch = "x86_64")))]
/// Plain Rust, for other processors and as the reference in tests.
#[derive(Clone, Copy)]
pub struct Plain([f32; LANES]);

#[cfg(any(test, not(target_arch = "x86_64")))]
impl Plain {
    #[inline(always)]
    fn zip(self, other: Self, f: impl Fn(f32, f32) -> f32) -> Self {
        Self(std::array::from_fn(|i| f(self.0[i], other.0[i])))
    }
}

#[cfg(any(test, not(target_arch = "x86_64")))]
operators! { Plain,
    Add add |a, b| a.zip(b, |a, b| a + b);
    Sub sub |a, b| a.zip(b, |a, b| a - b);
    Mul mul |a, b| a.zip(b, |a, b| a * b);
    Div div |a, b| a.zip(b, |a, b| a / b);
}

#[cfg(any(test, not(target_arch = "x86_64")))]
impl Lanes for Plain {
    fn all(value: f32) -> Self {
        Self([value; LANES])
    }
    fn load(from: &[f32; LANES]) -> Self {
        Self(*from)
    }
    fn store(self, to: &mut [f32; LANES]) {
        *to = self.0;
    }
    fn below(self, other: Self) -> Self {
        self.zip(other, |a, b| f32::from_bits(if a < b { !0 } else { 0 }))
    }
    fn only(self, mask: Self) -> Self {
        self.zip(mask, |a, b| f32::from_bits(a.to_bits() & b.to_bits()))
    }
    fn min(self, other: Self) -> Self {
        self.zip(other, |a, b| if a < b { a } else { b })
    }
    fn max(self, other: Self) -> Self {
        self.zip(other, |a, b| if a > b { a } else { b })
    }
    fn sqrt(self) -> Self {
        Self(self.0.map(f32::sqrt))
    }
    fn whole(self) -> Self {
        Self(self.0.map(f32::trunc))
    }
    fn byte<const SHIFT: i32>(pixels: &[u32; LANES]) -> Self {
        Self(pixels.map(|pixel| ((pixel >> SHIFT) & 0xff) as f32))
    }
    fn put<const SHIFT: i32>(self, pixels: &mut [u32; LANES]) {
        for (pixel, value) in pixels.iter_mut().zip(self.0) {
            *pixel |= (value as u32) << SHIFT;
        }
    }
}

#[cfg(target_arch = "x86_64")]
mod x86 {
    use super::{Lanes, LANES};
    use std::arch::x86_64::*;
    use std::ops::{Add, Div, Mul, Sub};

    /// Two SSE registers. Every x86-64 processor has SSE2.
    #[derive(Clone, Copy)]
    pub struct Sse2(__m128, __m128);

    /// One AVX register. Use it only below a function that enables AVX2,
    /// after `is_x86_feature_detected!("avx2")`.
    #[derive(Clone, Copy)]
    pub struct Avx2(__m256);

    macro_rules! sse2 {
        ($f:ident($a:expr, $b:expr)) => {
            // SAFETY: SSE2 is part of x86-64.
            unsafe { Sse2($f($a.0, $b.0), $f($a.1, $b.1)) }
        };
    }
    macro_rules! avx2 {
        ($f:ident($($arg:expr),*)) => {
            // SAFETY: `Avx2` is only used after AVX2 was detected.
            unsafe { Avx2($f($($arg),*)) }
        };
    }

    operators! { Sse2,
        Add add |a, b| sse2!(_mm_add_ps(a, b));
        Sub sub |a, b| sse2!(_mm_sub_ps(a, b));
        Mul mul |a, b| sse2!(_mm_mul_ps(a, b));
        Div div |a, b| sse2!(_mm_div_ps(a, b));
    }
    operators! { Avx2,
        Add add |a, b| avx2!(_mm256_add_ps(a.0, b.0));
        Sub sub |a, b| avx2!(_mm256_sub_ps(a.0, b.0));
        Mul mul |a, b| avx2!(_mm256_mul_ps(a.0, b.0));
        Div div |a, b| avx2!(_mm256_div_ps(a.0, b.0));
    }

    // SAFETY for both: loads and stores stay inside arrays of eight, and need
    // no alignment.
    impl Lanes for Sse2 {
        #[inline(always)]
        fn all(value: f32) -> Self {
            let half = unsafe { _mm_set1_ps(value) };
            Self(half, half)
        }
        #[inline(always)]
        fn load(from: &[f32; LANES]) -> Self {
            let from = from.as_ptr();
            unsafe { Self(_mm_loadu_ps(from), _mm_loadu_ps(from.add(4))) }
        }
        #[inline(always)]
        fn store(self, to: &mut [f32; LANES]) {
            let to = to.as_mut_ptr();
            unsafe {
                _mm_storeu_ps(to, self.0);
                _mm_storeu_ps(to.add(4), self.1);
            }
        }
        #[inline(always)]
        fn below(self, other: Self) -> Self {
            sse2!(_mm_cmplt_ps(self, other))
        }
        #[inline(always)]
        fn only(self, mask: Self) -> Self {
            sse2!(_mm_and_ps(self, mask))
        }
        #[inline(always)]
        fn min(self, other: Self) -> Self {
            sse2!(_mm_min_ps(self, other))
        }
        #[inline(always)]
        fn max(self, other: Self) -> Self {
            sse2!(_mm_max_ps(self, other))
        }
        #[inline(always)]
        fn sqrt(self) -> Self {
            unsafe { Self(_mm_sqrt_ps(self.0), _mm_sqrt_ps(self.1)) }
        }
        #[inline(always)]
        fn whole(self) -> Self {
            unsafe {
                Self(
                    _mm_cvtepi32_ps(_mm_cvttps_epi32(self.0)),
                    _mm_cvtepi32_ps(_mm_cvttps_epi32(self.1)),
                )
            }
        }
        #[inline(always)]
        fn byte<const SHIFT: i32>(pixels: &[u32; LANES]) -> Self {
            let from = pixels.as_ptr().cast::<__m128i>();
            unsafe {
                let low = _mm_set1_epi32(0xff);
                let half =
                    |four| _mm_cvtepi32_ps(_mm_and_si128(_mm_srli_epi32::<SHIFT>(four), low));
                Self(
                    half(_mm_loadu_si128(from)),
                    half(_mm_loadu_si128(from.add(1))),
                )
            }
        }
        #[inline(always)]
        fn put<const SHIFT: i32>(self, pixels: &mut [u32; LANES]) {
            let to = pixels.as_mut_ptr().cast::<__m128i>();
            for (i, half) in [self.0, self.1].into_iter().enumerate() {
                unsafe {
                    let bytes = _mm_slli_epi32::<SHIFT>(_mm_cvttps_epi32(half));
                    let to = to.add(i);
                    _mm_storeu_si128(to, _mm_or_si128(_mm_loadu_si128(to), bytes));
                }
            }
        }
    }

    impl Lanes for Avx2 {
        #[inline(always)]
        fn all(value: f32) -> Self {
            avx2!(_mm256_set1_ps(value))
        }
        #[inline(always)]
        fn load(from: &[f32; LANES]) -> Self {
            avx2!(_mm256_loadu_ps(from.as_ptr()))
        }
        #[inline(always)]
        fn store(self, to: &mut [f32; LANES]) {
            unsafe { _mm256_storeu_ps(to.as_mut_ptr(), self.0) }
        }
        #[inline(always)]
        fn below(self, other: Self) -> Self {
            unsafe { Self(_mm256_cmp_ps::<_CMP_LT_OQ>(self.0, other.0)) }
        }
        #[inline(always)]
        fn only(self, mask: Self) -> Self {
            avx2!(_mm256_and_ps(self.0, mask.0))
        }
        #[inline(always)]
        fn min(self, other: Self) -> Self {
            avx2!(_mm256_min_ps(self.0, other.0))
        }
        #[inline(always)]
        fn max(self, other: Self) -> Self {
            avx2!(_mm256_max_ps(self.0, other.0))
        }
        #[inline(always)]
        fn sqrt(self) -> Self {
            avx2!(_mm256_sqrt_ps(self.0))
        }
        #[inline(always)]
        fn whole(self) -> Self {
            const DROP: i32 = _MM_FROUND_TO_ZERO | _MM_FROUND_NO_EXC;
            unsafe { Self(_mm256_round_ps::<DROP>(self.0)) }
        }
        #[inline(always)]
        fn byte<const SHIFT: i32>(pixels: &[u32; LANES]) -> Self {
            unsafe {
                let all = _mm256_loadu_si256(pixels.as_ptr().cast());
                let low = _mm256_set1_epi32(0xff);
                let bytes = _mm256_and_si256(_mm256_srli_epi32::<SHIFT>(all), low);
                Self(_mm256_cvtepi32_ps(bytes))
            }
        }
        #[inline(always)]
        fn put<const SHIFT: i32>(self, pixels: &mut [u32; LANES]) {
            let to = pixels.as_mut_ptr().cast::<__m256i>();
            unsafe {
                let bytes = _mm256_slli_epi32::<SHIFT>(_mm256_cvttps_epi32(self.0));
                _mm256_storeu_si256(to, _mm256_or_si256(_mm256_loadu_si256(to), bytes));
            }
        }
    }
}

#[cfg(target_arch = "x86_64")]
pub use x86::{Avx2, Sse2};

#[inline(always)]
fn eight(values: &[f32], at: usize) -> &[f32; LANES] {
    values[at..at + LANES].try_into().unwrap()
}

#[inline(always)]
fn eight_mut(values: &mut [f32], at: usize) -> &mut [f32; LANES] {
    (&mut values[at..at + LANES]).try_into().unwrap()
}

/// The centers of eight pixels in a row or column.
#[inline(always)]
pub fn centers<L: Lanes>(first: usize) -> L {
    L::all(first as f32) + L::load(&CENTERS)
}

#[inline(always)]
pub fn unit<L: Lanes>(value: L) -> L {
    value.max(L::all(0.0)).min(L::all(1.0))
}

#[inline(always)]
fn channel<L: Lanes>(value: L) -> L {
    value.max(L::all(0.0)).min(L::all(255.0)).whole()
}

/// `1 / sqrt(1 + slope^2)` at each sample, with the slope between its neighbors.
#[inline(always)]
pub fn flatten<L: Lanes>(ys: &[f32], out: &mut [f32]) {
    let last = ys.len() - 1;
    let one = |i: usize| {
        let slope = ys[(i + 1).min(last)] - ys[i.saturating_sub(1)];
        (1.0 + slope * slope).sqrt().recip()
    };
    out[0] = one(0);
    let mut i = 1;
    while i + LANES <= last {
        let slope = L::load(eight(ys, i + 1)) - L::load(eight(ys, i - 1));
        let length = (L::all(1.0) + slope * slope).sqrt();
        (L::all(1.0) / length).store(eight_mut(out, i));
        i += LANES;
    }
    while i <= last {
        out[i] = one(i);
        i += 1;
    }
}

/// Draw one color over the first eight pixels of `row`, or over its first
/// `count`. The others keep their bytes.
#[inline(always)]
pub fn over_row<L: Lanes>(row: &mut [u8], count: usize, [r, g, b]: [f32; 3], alpha: L) {
    let row = &mut row[..count.min(LANES) * 4];
    let mut pixels = [0; LANES];
    for (pixel, from) in pixels.iter_mut().zip(row.chunks_exact(4)) {
        *pixel = u32::from_le_bytes(from.try_into().unwrap());
    }
    let drawn = L::all(0.001).below(alpha);
    let alpha = unit(alpha).only(drawn);
    let rest = L::all(1.0) - alpha;
    let blue = channel(L::all(b) * alpha + L::byte::<0>(&pixels) * rest);
    let green = channel(L::all(g) * alpha + L::byte::<8>(&pixels) * rest);
    let red = channel(L::all(r) * alpha + L::byte::<16>(&pixels) * rest);
    let opacity = over_alpha(alpha, L::byte::<24>(&pixels), drawn);
    let mut pixels = [0; LANES];
    blue.put::<0>(&mut pixels);
    green.put::<8>(&mut pixels);
    red.put::<16>(&mut pixels);
    opacity.put::<24>(&mut pixels);
    for (to, pixel) in row.chunks_exact_mut(4).zip(pixels) {
        to.copy_from_slice(&pixel.to_le_bytes());
    }
}

/// A stroke or a filled band where it crosses eight pixel columns. The pixels
/// at both ends are partly covered.
#[derive(Clone, Copy)]
pub struct Layer<L> {
    pub top: L,
    pub bottom: L,
    /// The index of its color.
    pub color: usize,
    pub alpha: L,
}

/// Draw at most 64 layers over up to eight `columns`. The first layer is at the
/// bottom.
///
/// Flat strokes are only one or two rows high, but always eight columns wide.
/// So a row of pixels stays in registers until its last layer is on it.
#[inline(always)]
pub fn paint_layers<L: Lanes>(
    buf: &mut [u8],
    mask: &[u8],
    width: usize,
    columns: std::ops::Range<usize>,
    rows: std::ops::Range<usize>,
    layers: &[Layer<L>],
    colors: &[[L; 3]],
) {
    let count = columns.len().min(LANES);
    // One bit for each layer that reaches a row.
    let mut reached = [0_u64; MAX_ROWS];
    for (i, layer) in layers.iter().enumerate() {
        let mut tops = [0.0; LANES];
        let mut bottoms = [0.0; LANES];
        layer.top.store(&mut tops);
        layer.bottom.store(&mut bottoms);
        let mut top = tops[0];
        let mut bottom = bottoms[0];
        for lane in 1..count {
            top = top.min(tops[lane]);
            bottom = bottom.max(bottoms[lane]);
        }
        let from = (top.max(0.0) as usize).max(rows.start);
        let to = round_up(bottom).min(rows.end);
        for row in reached.iter_mut().take(to).skip(from) {
            *row |= 1 << i;
        }
    }
    let whole = L::all(1.0);
    for y in rows {
        let mut left = reached[y];
        if left == 0 {
            continue;
        }
        let at = y * width + columns.start;
        let row = &mut buf[at * 4..(at + count) * 4];
        let mut pixels = [0; LANES];
        let mut coverage = [0; LANES];
        for (pixel, from) in pixels.iter_mut().zip(row.chunks_exact(4)) {
            *pixel = u32::from_le_bytes(from.try_into().unwrap());
        }
        for (cover, from) in coverage.iter_mut().zip(&mask[at..at + count]) {
            *cover = u32::from(*from);
        }
        let opaque = pixels[..count].iter().fold(!0, |all, pixel| all & pixel) >= 0xff00_0000;
        let mask = L::byte::<0>(&coverage) * L::all(1.0 / 255.0);
        let mut blue = L::byte::<0>(&pixels);
        let mut green = L::byte::<8>(&pixels);
        let mut red = L::byte::<16>(&pixels);
        let mut opacity = L::byte::<24>(&pixels);
        let top = L::all(y as f32);
        let bottom = L::all(y as f32 + 1.0);
        while left != 0 {
            let layer = &layers[left.trailing_zeros() as usize];
            left &= left - 1;
            let covered = layer.bottom.min(bottom) - layer.top.max(top);
            let alpha = layer.alpha * covered * mask;
            let drawn = L::all(0.001).below(alpha);
            // A share of two bytes needs no clamp. Rounding can lift it a
            // little above 255 at most, and `whole` drops the fraction.
            let alpha = alpha.only(drawn);
            let rest = whole - alpha;
            let [r, g, b] = colors[layer.color];
            blue = (b * alpha + blue * rest).whole();
            green = (g * alpha + green * rest).whole();
            red = (r * alpha + red * rest).whole();
            // `a + (1 - a)` rounds to exactly 1, so an opaque pixel stays opaque.
            if !opaque {
                opacity = over_alpha(alpha, opacity, drawn);
            }
        }
        let mut pixels = [0; LANES];
        blue.put::<0>(&mut pixels);
        green.put::<8>(&mut pixels);
        red.put::<16>(&mut pixels);
        opacity.put::<24>(&mut pixels);
        for (to, pixel) in row.chunks_exact_mut(4).zip(pixels) {
            to.copy_from_slice(&pixel.to_le_bytes());
        }
    }
}

/// The opacity below a stroke of `alpha`, which changes only where it is `drawn`.
#[inline(always)]
fn over_alpha<L: Lanes>(alpha: L, before: L, drawn: L) -> L {
    let after = unit(alpha + before / L::all(255.0) * (L::all(1.0) - alpha));
    let untouched = alpha.below(L::all(0.0005));
    channel(after * L::all(255.0)).only(drawn) + before.only(untouched)
}

/// A glowing line through one pixel column, sampled at two points.
#[derive(Clone, Copy)]
pub struct Strand {
    pub y: [f32; 2],
    /// Distance to the line for one pixel of vertical distance.
    pub flat: [f32; 2],
    pub halo_radius: f32,
    pub inv_halo_radius: f32,
    pub core_edge: f32,
    pub halo: ([f32; 3], f32),
    pub core: ([f32; 3], f32),
    pub signal: f32,
    /// Add the core's light instead of covering what is below it.
    pub additive_core: bool,
}

/// Coverage at or below this is not worth a blend.
const VISIBLE: f32 = 0.002;

impl Strand {
    /// How much the halo and the core of sample `i` cover each pixel.
    #[inline(always)]
    fn cover<L: Lanes>(&self, center: L, i: usize) -> (L, L) {
        let offset = center - L::all(self.y[i]);
        let distance = offset.max(L::all(0.0) - offset) * L::all(self.flat[i]);
        let glow = L::all(1.0) - distance * L::all(self.inv_halo_radius);
        let halo = (glow * glow).only(distance.below(L::all(self.halo_radius)));
        let edge = unit((L::all(self.core_edge) - distance) * L::all(1.0 / 0.95));
        let core = edge * edge * (L::all(3.0) - L::all(2.0) * edge);
        (halo, core)
    }
}

/// Part of one pixel column of the overlay, in memory order for the lanes.
pub struct Column {
    blue: [f32; MAX_ROWS + LANES],
    green: [f32; MAX_ROWS + LANES],
    red: [f32; MAX_ROWS + LANES],
    alpha: [f32; MAX_ROWS + LANES],
    mask: [f32; MAX_ROWS + LANES],
    opaque: bool,
}

impl Column {
    pub const fn new() -> Self {
        const EMPTY: [f32; MAX_ROWS + LANES] = [0.0; MAX_ROWS + LANES];
        Self {
            blue: EMPTY,
            green: EMPTY,
            red: EMPTY,
            alpha: EMPTY,
            mask: EMPTY,
            opaque: false,
        }
    }

    /// Read `rows` of column `x`. `mask` gives the capsule's coverage as a byte.
    #[inline(always)]
    pub fn load<L: Lanes>(
        &mut self,
        buf: &[u8],
        mask: &[u8],
        width: usize,
        x: usize,
        rows: std::ops::Range<usize>,
    ) {
        let mut opaque = 0xff00_0000;
        for from in rows.clone().step_by(LANES) {
            let mut pixels = [0; LANES];
            let mut coverage = [0; LANES];
            for (i, y) in (from..rows.end.min(from + LANES)).enumerate() {
                let at = y * width + x;
                pixels[i] = u32::from_le_bytes(buf[at * 4..at * 4 + 4].try_into().unwrap());
                coverage[i] = u32::from(mask[at]);
                opaque &= pixels[i];
            }
            L::byte::<0>(&pixels).store(eight_mut(&mut self.blue, from));
            L::byte::<8>(&pixels).store(eight_mut(&mut self.green, from));
            L::byte::<16>(&pixels).store(eight_mut(&mut self.red, from));
            L::byte::<24>(&pixels).store(eight_mut(&mut self.alpha, from));
            (L::byte::<0>(&coverage) * L::all(1.0 / 255.0)).store(eight_mut(&mut self.mask, from));
        }
        self.opaque = opaque == 0xff00_0000;
    }

    #[inline(always)]
    pub fn save<L: Lanes>(
        &self,
        buf: &mut [u8],
        width: usize,
        x: usize,
        rows: std::ops::Range<usize>,
    ) {
        for from in rows.clone().step_by(LANES) {
            let mut pixels = [0; LANES];
            L::load(eight(&self.blue, from)).put::<0>(&mut pixels);
            L::load(eight(&self.green, from)).put::<8>(&mut pixels);
            L::load(eight(&self.red, from)).put::<16>(&mut pixels);
            L::load(eight(&self.alpha, from)).put::<24>(&mut pixels);
            for (pixel, y) in pixels.iter().zip(from..rows.end) {
                let at = (y * width + x) * 4;
                buf[at..at + 4].copy_from_slice(&pixel.to_le_bytes());
            }
        }
    }

    #[inline(always)]
    fn blend<L: Lanes>(&mut self, y: usize, [r, g, b]: [f32; 3], light: L, rest: L) {
        for (values, color) in [
            (&mut self.blue, b),
            (&mut self.green, g),
            (&mut self.red, r),
        ] {
            let values = eight_mut(values, y);
            channel(L::all(color) * light + L::load(values) * rest).store(values);
        }
    }

    #[inline(always)]
    fn over<L: Lanes>(&mut self, y: usize, color: [f32; 3], alpha: L) {
        let drawn = L::all(0.001).below(alpha);
        let alpha = unit(alpha).only(drawn);
        let rest = L::all(1.0) - alpha;
        self.blend(y, color, alpha, rest);
        // `a + (1 - a)` rounds to exactly 1, so an opaque pixel stays opaque.
        if !self.opaque {
            let values = eight_mut(&mut self.alpha, y);
            over_alpha(alpha, L::load(values), drawn).store(values);
        }
    }

    /// Add light, bounded by the pixel's opacity.
    #[inline(always)]
    fn add<L: Lanes>(&mut self, y: usize, color: [f32; 3], alpha: L) {
        let mut light = unit(alpha).only(L::all(0.001).below(alpha));
        if !self.opaque {
            let below = L::load(eight(&self.alpha, y)) / L::all(255.0);
            light = (light * below).only(L::all(0.001).below(below));
        }
        self.blend(y, color, light, L::all(1.0));
    }

    #[inline(always)]
    pub fn strand<L: Lanes>(&mut self, strand: &Strand, rows: std::ops::Range<usize>) {
        for y in rows.clone().step_by(LANES) {
            let center = centers::<L>(y);
            let mask = L::load(eight(&self.mask, y));
            let inside = L::all(VISIBLE)
                .below(mask * L::all(strand.signal))
                .only(center.below(L::all(rows.end as f32)));
            let (halo0, core0) = strand.cover(center, 0);
            let (halo1, core1) = strand.cover(center, 1);
            let halo = (halo0 + halo1) * L::all(0.5);
            let core = (core0 + core1) * L::all(0.5);
            let halo_on = L::all(VISIBLE).below(halo).only(inside);
            let core_on = L::all(VISIBLE).below(core).only(inside);
            let halo = (halo * L::all(strand.halo.1) * mask).only(halo_on);
            let core = (core * L::all(strand.core.1) * mask).only(core_on);
            self.add(y, strand.halo.0, halo);
            if strand.additive_core {
                self.add(y, strand.core.0, core);
            } else {
                self.over(y, strand.core.0, core);
            }
        }
    }
}

/// Round up a position inside the picture. Negative ones become zero.
#[inline(always)]
pub fn round_up(value: f32) -> usize {
    let whole = value.max(0.0) as usize;
    whole + usize::from((whole as f32) < value)
}
