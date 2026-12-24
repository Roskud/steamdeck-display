use fontdue::{Font as TtfFont, FontSettings, Metrics};
use sdl2::{
    pixels::{Color, PixelFormatEnum},
    rect::Rect,
    render::{BlendMode, Texture, TextureCreator, WindowCanvas},
    sys,
    video::WindowContext,
};
#[cfg(windows)]
use std::path::PathBuf;
use std::{cell::RefCell, collections::HashMap, ffi::c_void, ptr, rc::Rc};

const NOTO_REGULAR: &[u8] = include_bytes!("../fonts/NotoSans-Regular.ttf");
const NOTO_SEMIBOLD: &[u8] = include_bytes!("../fonts/NotoSans-SemiBold.ttf");

pub const BG: u32 = 0x090f1a;
pub const PANEL: u32 = 0x141f31;
pub const FIELD: u32 = 0x1d2c43;
pub const WHITE: u32 = 0xf2f7ff;
pub const MUTED: u32 = 0xa7bedb;
pub const BLUE: u32 = 0x2463dd;
pub const CYAN: u32 = 0x64d6ff;
pub const MINT: u32 = 0x61e5b7;
pub const WARN: u32 = 0xffc880;

pub fn rgb(c: u32) -> Color {
    Color::RGB((c >> 16) as u8, (c >> 8) as u8, c as u8)
}

// Logical-to-physical scale of the active render target. Drawing glyph and SDF
// textures via SDL_RenderCopyF with exact physical sizes avoids resampling blur on hiDPI.
fn canvas_scale(c: &WindowCanvas) -> (f32, f32) {
    let (sx, sy) = c.scale();
    (
        if sx.is_finite() && sx > 0.01 { sx } else { 1.0 },
        if sy.is_finite() && sy > 0.01 { sy } else { 1.0 },
    )
}

// Exact box-filtered signed-distance coverage for a rounded rectangle of w x h pixels.
fn rounded_mask_rgba(w: u32, h: u32, radius: f32) -> Vec<u8> {
    let wf = w as f32;
    let hf = h as f32;
    let r = radius.clamp(0.0, wf.min(hf) * 0.5);
    let inner_x = (wf - 2.0 * r) * 0.5;
    let inner_y = (hf - 2.0 * r) * 0.5;
    let mut out = Vec::with_capacity((w * h * 4) as usize);
    for y in 0..h {
        let py = (y as f32 + 0.5 - hf * 0.5).abs();
        for x in 0..w {
            let px = (x as f32 + 0.5 - wf * 0.5).abs();
            let qx = px - inner_x;
            let qy = py - inner_y;
            let dist = qx.max(0.0).hypot(qy.max(0.0)) + qx.max(qy).min(0.0) - r;
            let alpha = ((0.5 - dist).clamp(0.0, 1.0) * 255.0 + 0.5) as u8;
            out.extend_from_slice(&[255, 255, 255, alpha]);
        }
    }
    out
}

thread_local! {
    // CPU-only coverage masks: safe to drop on any thread at any time (no SDL pointers).
    static SHAPE_MASKS: RefCell<HashMap<(u32, u32, u32), Rc<Vec<u8>>>> = RefCell::new(HashMap::new());
}

fn shape_mask(w: u32, h: u32, radius: f32) -> Rc<Vec<u8>> {
    let key = (w, h, (radius * 64.0).round() as u32);
    SHAPE_MASKS.with(|cache| {
        if let Some(m) = cache.borrow().get(&key) {
            return Rc::clone(m);
        }
        let m = Rc::new(rounded_mask_rgba(w, h, radius));
        let mut c = cache.borrow_mut();
        if c.len() > 768 {
            c.clear();
        }
        c.insert(key, Rc::clone(&m));
        m
    })
}

fn create_tinted_texture<'a>(
    raw_tex: *mut sys::SDL_Texture,
    tc: &'a TextureCreator<WindowContext>,
    rgba: &[u8],
    w: u32,
    col: u32,
) -> Option<Texture<'a>> {
    if raw_tex.is_null() {
        return None;
    }
    unsafe {
        if sys::SDL_UpdateTexture(
            raw_tex,
            ptr::null(),
            rgba.as_ptr() as *const c_void,
            (w * 4) as i32,
        ) != 0
        {
            sys::SDL_DestroyTexture(raw_tex);
            return None;
        }
        let mut tex = tc.raw_create_texture(raw_tex);
        tex.set_color_mod((col >> 16) as u8, (col >> 8) as u8, col as u8);
        tex.set_blend_mode(BlendMode::Blend);
        let _ = tex.set_scale_mode(sdl2::render::ScaleMode::Nearest);
        Some(tex)
    }
}

fn raw_static_texture(c: &WindowCanvas, w: u32, h: u32) -> *mut sys::SDL_Texture {
    unsafe {
        sys::SDL_CreateTexture(
            c.raw(),
            PixelFormatEnum::RGBA32 as u32,
            sys::SDL_TextureAccess::SDL_TEXTUREACCESS_STATIC as i32,
            w as i32,
            h as i32,
        )
    }
}

pub fn panel(c: &mut WindowCanvas, r: Rect, rad: i32, col: u32) {
    let (w, h) = (r.width(), r.height());
    if w == 0 || h == 0 {
        return;
    }
    if rad <= 0 {
        c.set_draw_color(rgb(col));
        let _ = c.fill_rect(r);
        return;
    }
    let (sx, sy) = canvas_scale(c);
    let pw = ((w as f32) * sx).round().max(1.0) as u32;
    let ph = ((h as f32) * sy).round().max(1.0) as u32;
    let rad_px = (rad as f32) * sx.min(sy);
    let mask = shape_mask(pw, ph, rad_px);
    let raw = raw_static_texture(c, pw, ph);
    let tc = c.texture_creator();
    if let Some(tex) = create_tinted_texture(raw, &tc, &mask, pw, col) {
        let frect = sys::SDL_FRect {
            x: r.x as f32,
            y: r.y as f32,
            w: pw as f32 / sx,
            h: ph as f32 / sy,
        };
        unsafe {
            let _ = sys::SDL_RenderCopyF(c.raw(), raw, ptr::null(), &frect);
        }
        // Drops while tc is alive; SDL flushes pending commands referencing it first.
        drop(tex);
    }
}

pub fn circle(c: &mut WindowCanvas, cx: i32, cy: i32, radius: i32, col: u32) {
    if radius <= 0 {
        return;
    }
    let d = (radius * 2) as u32;
    panel(c, Rect::new(cx - radius, cy - radius, d, d), radius, col);
}

pub fn logo(c: &mut WindowCanvas, x: i32, y: i32) {
    panel(c, Rect::new(x, y, 52, 52), 14, BLUE);
    panel(c, Rect::new(x + 8, y + 12, 36, 24), 5, WHITE);
    panel(c, Rect::new(x + 11, y + 15, 30, 18), 3, BLUE);
    panel(c, Rect::new(x + 17, y + 39, 18, 3), 1, WHITE);
    panel(c, Rect::new(x + 24, y + 22, 16, 8), 3, CYAN);
}

struct TtfPair {
    regular: TtfFont,
    semibold: TtfFont,
}

fn parse_ttf(bytes: &[u8]) -> Option<TtfFont> {
    TtfFont::from_bytes(bytes, FontSettings::default()).ok()
}

#[cfg(windows)]
fn load_system_font(names: &[&str]) -> Option<TtfFont> {
    let dir = std::env::var("WINDIR").unwrap_or_else(|_| r"C:\Windows".to_string());
    for name in names {
        let path = PathBuf::from(&dir).join("Fonts").join(name);
        if let Ok(bytes) = std::fs::read(path)
            && let Some(font) = parse_ttf(&bytes)
        {
            return Some(font);
        }
    }
    None
}

#[cfg(not(windows))]
fn load_system_font(_names: &[&str]) -> Option<TtfFont> {
    None
}

fn load_font_pair() -> TtfPair {
    let regular = load_system_font(&["segoeui.ttf"])
        .or_else(|| parse_ttf(NOTO_REGULAR))
        .expect("embedded Noto Sans Regular must parse");
    let semibold = load_system_font(&["seguisb.ttf", "segoeuib.ttf"])
        .or_else(|| parse_ttf(NOTO_SEMIBOLD))
        .expect("embedded Noto Sans SemiBold must parse");
    TtfPair { regular, semibold }
}

impl TtfPair {
    fn face(&self, bold: bool) -> &TtfFont {
        if bold { &self.semibold } else { &self.regular }
    }
}

struct CachedGlyph<'a> {
    // RAII owner; dropped while renderer is alive because cache lives inside Font.
    _tex: Option<Texture<'a>>,
    raw: *mut sys::SDL_Texture,
    m: Metrics,
}

#[derive(Clone, Copy)]
struct GlyphDraw {
    raw: *mut sys::SDL_Texture,
    m: Metrics,
}

pub struct Font<'a> {
    tc: &'a TextureCreator<WindowContext>,
    fonts: TtfPair,
    cache: HashMap<(u8, char, u16), CachedGlyph<'a>>,
}

impl<'a> Font<'a> {
    pub fn new(tc: &'a TextureCreator<WindowContext>) -> Self {
        Self {
            tc,
            fonts: load_font_pair(),
            cache: HashMap::new(),
        }
    }

    fn glyph(
        &mut self,
        renderer: *mut sys::SDL_Renderer,
        bold: bool,
        ch: char,
        px: u16,
    ) -> GlyphDraw {
        let key = (bold as u8, ch, px);
        if !self.cache.contains_key(&key) {
            let (m, cov) = self.fonts.face(bold).rasterize(ch, px as f32);
            let (tex, raw) = if m.width > 0 && m.height > 0 {
                let w = m.width as u32;
                let h = m.height as u32;
                let raw = unsafe {
                    sys::SDL_CreateTexture(
                        renderer,
                        PixelFormatEnum::RGBA32 as u32,
                        sys::SDL_TextureAccess::SDL_TEXTUREACCESS_STATIC as i32,
                        w as i32,
                        h as i32,
                    )
                };
                if raw.is_null() {
                    (None, ptr::null_mut())
                } else {
                    let mut rgba = Vec::with_capacity((w * h * 4) as usize);
                    for &a in &cov {
                        rgba.extend_from_slice(&[255, 255, 255, a]);
                    }
                    let ok = unsafe {
                        sys::SDL_UpdateTexture(
                            raw,
                            ptr::null(),
                            rgba.as_ptr() as *const c_void,
                            (w * 4) as i32,
                        ) == 0
                    };
                    if !ok {
                        unsafe { sys::SDL_DestroyTexture(raw) };
                        (None, ptr::null_mut())
                    } else {
                        let tc: &'a TextureCreator<WindowContext> = self.tc;
                        let mut t = unsafe { tc.raw_create_texture(raw) };
                        t.set_blend_mode(BlendMode::Blend);
                        let _ = t.set_scale_mode(sdl2::render::ScaleMode::Nearest);
                        (Some(t), raw)
                    }
                }
            } else {
                (None, ptr::null_mut())
            };
            if self.cache.len() >= 4096 {
                self.cache.clear();
            }
            self.cache.insert(key, CachedGlyph { _tex: tex, raw, m });
        }
        let g = &self.cache[&key];
        GlyphDraw { raw: g.raw, m: g.m }
    }

    pub fn width(&self, s: &str, size: i32) -> i32 {
        self.width_bold(s, size, false)
    }

    pub fn width_bold(&self, s: &str, size: i32, bold: bool) -> i32 {
        // Logical advance width at scale 1 (caller multiplies by its own scale if needed).
        let px = size.max(6) as f32;
        let font = self.fonts.face(bold);
        let mut pen = 0.0f32;
        let mut prev: Option<char> = None;
        for ch in s.chars() {
            if let Some(p) = prev {
                pen += font.horizontal_kern(p, ch, px).unwrap_or(0.0);
            }
            pen += font.metrics(ch, px).advance_width;
            prev = Some(ch);
        }
        pen.round() as i32
    }

    pub fn draw(
        &mut self,
        c: &mut WindowCanvas,
        s: &str,
        x: i32,
        y: i32,
        size: i32,
        color: u32,
        center: bool,
    ) {
        self.draw_impl(c, s, x, y, size, color, center, false);
    }

    pub fn draw_bold(
        &mut self,
        c: &mut WindowCanvas,
        s: &str,
        x: i32,
        y: i32,
        size: i32,
        color: u32,
        center: bool,
    ) {
        self.draw_impl(c, s, x, y, size, color, center, true);
    }

    #[allow(clippy::too_many_arguments)]
    fn draw_impl(
        &mut self,
        c: &mut WindowCanvas,
        s: &str,
        x: i32,
        y: i32,
        size: i32,
        color: u32,
        center: bool,
        bold: bool,
    ) {
        if s.is_empty() {
            return;
        }
        let (sx, sy) = canvas_scale(c);
        let px = ((size.max(6) as f32) * sy).round().clamp(6.0, 256.0) as u16;
        let px_f = px as f32;
        let font = self.fonts.face(bold);
        let chars: Vec<char> = s.chars().collect();
        let mut advances = Vec::with_capacity(chars.len());
        let mut total_adv = 0.0f32;
        let mut prev: Option<char> = None;
        for &ch in &chars {
            let kern = prev
                .and_then(|p| font.horizontal_kern(p, ch, px_f))
                .unwrap_or(0.0);
            let adv = kern + font.metrics(ch, px_f).advance_width;
            advances.push(adv);
            total_adv += adv;
            prev = Some(ch);
        }

        let mut pen_px = if center {
            x as f32 * sx - total_adv * 0.5
        } else {
            x as f32 * sx
        };
        // Preserve the previous layout anchor: baseline sits at y + size (logical).
        let baseline_py = (y as f32 + size as f32) * sy;
        let renderer = c.raw();

        self.cache_capacity_guard();
        for (i, &ch) in chars.iter().enumerate() {
            let g = self.glyph(renderer, bold, ch, px);
            if !g.raw.is_null() && g.m.width > 0 && g.m.height > 0 {
                unsafe {
                    let _ = sys::SDL_SetTextureColorMod(
                        g.raw,
                        ((color >> 16) & 0xff) as u8,
                        ((color >> 8) & 0xff) as u8,
                        (color & 0xff) as u8,
                    );
                }
                let gx_px = (pen_px + g.m.xmin as f32).round();
                let gy_px = (baseline_py - (g.m.ymin + g.m.height as i32) as f32).round();
                let dst = sys::SDL_FRect {
                    x: gx_px / sx,
                    y: gy_px / sy,
                    w: g.m.width as f32 / sx,
                    h: g.m.height as f32 / sy,
                };
                unsafe {
                    let _ = sys::SDL_RenderCopyF(renderer, g.raw, ptr::null(), &dst);
                }
            }
            pen_px += advances[i];
        }
    }

    fn cache_capacity_guard(&mut self) {
        if self.cache.len() > 4096 {
            self.cache.clear();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rgb_unpacks_hex_color_channels() {
        assert_eq!(rgb(0x2463dd), Color::RGB(0x24, 0x63, 0xdd));
        assert_eq!(rgb(0x000000), Color::RGB(0, 0, 0));
        assert_eq!(rgb(0xffffff), Color::RGB(255, 255, 255));
    }

    #[test]
    fn rounded_mask_has_smooth_symmetric_circle_edges() {
        let m = rounded_mask_rgba(20, 20, 10.0);
        let alpha_at = |x: usize, y: usize| m[(y * 20 + x) * 4 + 3];
        assert_eq!(alpha_at(0, 0), 0, "corner outside circle is transparent");
        assert_eq!(alpha_at(10, 10), 255, "center is opaque");
        for y in 0..20 {
            for x in 0..10 {
                assert_eq!(alpha_at(x, y), alpha_at(19 - x, y), "left/right symmetry");
            }
        }
        assert!(alpha_at(10, 0) > 200, "top cap of circle is opaque");
    }

    #[test]
    fn ttf_fonts_render_cyrillic_latin_and_measure_monotonic_width() {
        let fonts = load_font_pair();
        for bold in [false, true] {
            let f = fonts.face(bold);
            let (m, cov) = f.rasterize('А', 20.0);
            assert!(m.width > 5 && m.height > 10 && cov.iter().any(|&a| a > 200));
            let (m2, _) = f.rasterize('В', 20.0);
            assert!(m2.width > 5);
        }
        let s = "Автоподключение";
        assert_eq!(s.chars().count(), 15);
        let m12 = fonts.face(false).metrics('А', 12.0);
        let m24 = fonts.face(false).metrics('А', 24.0);
        assert!(m24.advance_width > m12.advance_width * 1.9);
        assert!(fonts.face(false).horizontal_line_metrics(16.0).is_some());
    }
}
