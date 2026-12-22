use sdl2::{
    pixels::{Color, PixelFormatEnum},
    rect::Rect,
    render::{BlendMode, Texture, TextureCreator, WindowCanvas},
    video::WindowContext,
};
const FONT: &[u8] = include_bytes!("font.bin");
const GLYPHS: usize = 191;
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
pub fn panel(c: &mut WindowCanvas, r: Rect, rad: i32, col: u32) {
    let (x, y, w, h) = (r.x, r.y, r.width(), r.height());
    let a = rad.min((h / 2) as i32).min((w / 2) as i32).max(0);
    c.set_draw_color(rgb(col));
    let _ = c.fill_rect(Rect::new(
        x,
        y + a,
        w,
        h.saturating_sub((a * 2) as u32).max(1),
    ));
    for dy in 0..a {
        let dx = a - (((a * a - (a - dy - 1).pow(2)) as f32).sqrt() as i32);
        for row in [y + dy, y + h as i32 - 1 - dy] {
            let _ = c.fill_rect(Rect::new(x + dx, row, w - 2 * dx as u32, 1));
        }
    }
}
pub fn logo(c: &mut WindowCanvas, x: i32, y: i32) {
    panel(c, Rect::new(x, y, 52, 52), 14, BLUE);
    panel(c, Rect::new(x + 8, y + 12, 36, 24), 5, WHITE);
    panel(c, Rect::new(x + 11, y + 15, 30, 18), 3, BLUE);
    panel(c, Rect::new(x + 17, y + 39, 18, 3), 1, WHITE);
    panel(c, Rect::new(x + 24, y + 22, 16, 8), 3, CYAN);
}
pub struct Font<'a> {
    tex: Texture<'a>,
}
fn glyph(face: usize, ch: char) -> &'static [u8] {
    let page = &FONT[face * GLYPHS * 14..(face + 1) * GLYPHS * 14];
    let mut lo = 0;
    let mut hi = GLYPHS;
    while lo < hi {
        let i = (lo + hi) / 2;
        let code = crate::le32(&page[i * 14..]);
        if code == ch as u32 {
            return &page[i * 14..][..14];
        } else if code < ch as u32 {
            lo = i + 1
        } else {
            hi = i
        }
    }
    &page[..14]
}
impl<'a> Font<'a> {
    pub fn new(tc: &'a TextureCreator<WindowContext>) -> Self {
        let mut tex = tc
            .create_texture_static(PixelFormatEnum::RGBA32, 1024, 480)
            .unwrap();
        let mut px = Vec::with_capacity(1024 * 480 * 4);
        for p in FONT[GLYPHS * 14 * 4..].chunks_exact(2) {
            for _ in 0..p[0] {
                px.extend([255, 255, 255, p[1]])
            }
        }
        tex.update(None, &px, 4096).unwrap();
        tex.set_scale_mode(sdl2::render::ScaleMode::Linear);
        tex.set_blend_mode(BlendMode::Blend);
        Self { tex }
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
        let (f, base, asc) = if size <= 22 {
            (0, 21, 21)
        } else if size <= 30 {
            (1, 28, 28)
        } else {
            (2, 56, 55)
        };
        let k = size as f32 / base as f32;
        let chars = s.chars().map(|ch| glyph(f, ch));
        let adv = |g: &[u8]| crate::le16(&g[12..]) as f32 * k / 64.;
        let mut pen = x as f32
            - if center {
                chars.clone().map(adv).sum::<f32>() * 0.5
            } else {
                0.
            };
        self.tex
            .set_color_mod((color >> 16) as u8, (color >> 8) as u8, color as u8);
        for g in chars {
            let w = g[8] as u32;
            let h = g[9] as u32;
            if w > 0 && h > 0 {
                let from = Rect::new(
                    crate::le16(&g[4..]) as i32,
                    crate::le16(&g[6..]) as i32,
                    w,
                    h,
                );
                let dest = Rect::new(
                    (pen + g[10] as i8 as f32 * k).round() as i32,
                    y + ((asc + g[11] as i8 as i32) as f32 * k).round() as i32,
                    (w as f32 * k).round() as u32,
                    (h as f32 * k).round() as u32,
                );
                let _ = c.copy(&self.tex, from, dest);
            }
            pen += adv(g);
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
    fn glyph_finds_ascii_and_falls_back_for_unknown_chars() {
        for face in 0..3 {
            let g_a = glyph(face, 'A');
            assert_eq!(crate::le32(g_a), 'A' as u32);
            let fallback = glyph(face, '\u{1f600}');
            let first = &FONT[face * GLYPHS * 14..][..14];
            assert_eq!(fallback, first);
        }
    }
}
