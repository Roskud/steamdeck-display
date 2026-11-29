/* DeckDisplay client - window, video texture and a tiny immediate-mode 2D/text layer. */
#include "gfx.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#include <libavutil/pixfmt.h>

#include "common.h"

static int create_font_texture(Gfx *g) {
    size_t count = (size_t)FONT_ATLAS_W * FONT_ATLAS_H;
    uint32_t *pixels = malloc(count * sizeof(uint32_t));
    if (!pixels) {
        return -1;
    }
    size_t pos = 0;
    for (size_t i = 0; i + 1 < sizeof(font_atlas_rle) && pos < count; i += 2) {
        uint32_t px = ((uint32_t)font_atlas_rle[i + 1] << 24) | 0x00FFFFFFu;
        for (unsigned run = font_atlas_rle[i]; run > 0 && pos < count; run--) {
            pixels[pos++] = px;
        }
    }
    while (pos < count) {
        pixels[pos++] = 0x00FFFFFFu;
    }
    g->font_tex = SDL_CreateTexture(g->ren, SDL_PIXELFORMAT_ARGB8888, SDL_TEXTUREACCESS_STATIC,
                                    FONT_ATLAS_W, FONT_ATLAS_H);
    int rc = -1;
    if (g->font_tex) {
        rc = SDL_UpdateTexture(g->font_tex, NULL, pixels, FONT_ATLAS_W * (int)sizeof(uint32_t));
        SDL_SetTextureBlendMode(g->font_tex, SDL_BLENDMODE_BLEND);
        SDL_SetTextureScaleMode(g->font_tex, SDL_ScaleModeLinear);
    }
    free(pixels);
    return rc;
}

static void update_video_rect(Gfx *g) {
    if (!g->have_video || g->tex_w <= 0 || g->tex_h <= 0) {
        g->video_rect = (SDL_Rect){0, 0, g->out_w, g->out_h};
        return;
    }
    double sx = (double)g->out_w / g->tex_w, sy = (double)g->out_h / g->tex_h;
    double s = sx < sy ? sx : sy;
    int w = (int)lround(g->tex_w * s), h = (int)lround(g->tex_h * s);
    if (abs(w - g->out_w) <= 2) {
        w = g->out_w;
    }
    if (abs(h - g->out_h) <= 2) {
        h = g->out_h;
    }
    g->video_rect = (SDL_Rect){(g->out_w - w) / 2, (g->out_h - h) / 2, w, h};
}

void gfx_resized(Gfx *g) {
    int ww = 0, wh = 0;
    SDL_GetWindowSize(g->win, &ww, &wh);
    if (SDL_GetRendererOutputSize(g->ren, &g->out_w, &g->out_h) != 0 || g->out_w <= 0 || g->out_h <= 0) {
        g->out_w = ww > 0 ? ww : UI_W;
        g->out_h = wh > 0 ? wh : UI_H;
    }
    g->in_scale_x = ww > 0 ? (float)g->out_w / (float)ww : 1.0f;
    g->in_scale_y = wh > 0 ? (float)g->out_h / (float)wh : 1.0f;
    float sx = (float)g->out_w / UI_W, sy = (float)g->out_h / UI_H;
    g->ui_scale = sx < sy ? sx : sy;
    g->ui_off_x = (int)((g->out_w - UI_W * g->ui_scale) / 2.0f);
    g->ui_off_y = (int)((g->out_h - UI_H * g->ui_scale) / 2.0f);
    update_video_rect(g);
}

int gfx_init(Gfx *g, bool windowed, int width, int height) {
    memset(g, 0, sizeof(*g));
    Uint32 flags = SDL_WINDOW_ALLOW_HIGHDPI;
    flags |= windowed ? SDL_WINDOW_RESIZABLE : SDL_WINDOW_FULLSCREEN_DESKTOP;
    g->win = SDL_CreateWindow("DeckDisplay", SDL_WINDOWPOS_CENTERED, SDL_WINDOWPOS_CENTERED, width, height, flags);
    if (!g->win) {
        LOGE("cannot create a window: %s", SDL_GetError());
        return -1;
    }
    g->ren = SDL_CreateRenderer(g->win, -1, SDL_RENDERER_ACCELERATED);
    if (!g->ren) {
        LOGW("no accelerated renderer (%s), falling back to software rendering", SDL_GetError());
        g->ren = SDL_CreateRenderer(g->win, -1, SDL_RENDERER_SOFTWARE);
    }
    if (!g->ren) {
        LOGE("cannot create a renderer: %s", SDL_GetError());
        return -1;
    }
    SDL_RendererInfo info;
    if (SDL_GetRendererInfo(g->ren, &info) == 0) {
        LOGI("renderer: %s", info.name);
    }
    SDL_SetRenderDrawBlendMode(g->ren, SDL_BLENDMODE_BLEND);
    if (create_font_texture(g) != 0) {
        LOGE("cannot create the font texture: %s", SDL_GetError());
        return -1;
    }
    gfx_resized(g);
    return 0;
}

void gfx_shutdown(Gfx *g) {
    if (g->video_tex) {
        SDL_DestroyTexture(g->video_tex);
    }
    if (g->font_tex) {
        SDL_DestroyTexture(g->font_tex);
    }
    if (g->ren) {
        SDL_DestroyRenderer(g->ren);
    }
    if (g->win) {
        SDL_DestroyWindow(g->win);
    }
    memset(g, 0, sizeof(*g));
}

/* SDL only has three YUV matrices; pick the one matching what the stream declares. */
static int yuv_mode_for(const AVFrame *f) {
    if (f->color_range == AVCOL_RANGE_JPEG || f->format == AV_PIX_FMT_YUVJ420P) {
        return SDL_YUV_CONVERSION_JPEG;
    }
    switch (f->colorspace) {
    case AVCOL_SPC_BT709:
        return SDL_YUV_CONVERSION_BT709;
    case AVCOL_SPC_BT470BG:
    case AVCOL_SPC_SMPTE170M:
        return SDL_YUV_CONVERSION_BT601;
    default:
        return f->height > 576 ? SDL_YUV_CONVERSION_BT709 : SDL_YUV_CONVERSION_BT601;
    }
}

int gfx_upload_frame(Gfx *g, const AVFrame *f) {
    Uint32 fmt = f->format == AV_PIX_FMT_NV12 ? SDL_PIXELFORMAT_NV12 : SDL_PIXELFORMAT_IYUV;
    int mode = yuv_mode_for(f);
    if (!g->video_tex || g->tex_w != f->width || g->tex_h != f->height || g->tex_fmt != fmt ||
        g->tex_yuv_mode != mode) {
        if (g->video_tex) {
            SDL_DestroyTexture(g->video_tex);
        }
        /* Both are sampled when the texture is created. */
        SDL_SetYUVConversionMode((SDL_YUV_CONVERSION_MODE)mode);
        SDL_SetHint(SDL_HINT_RENDER_SCALE_QUALITY, "1");
        g->video_tex = SDL_CreateTexture(g->ren, fmt, SDL_TEXTUREACCESS_STREAMING, f->width, f->height);
        if (!g->video_tex) {
            LOGE("cannot create a %dx%d video texture: %s", f->width, f->height, SDL_GetError());
            g->have_video = false;
            return -1;
        }
        g->tex_w = f->width;
        g->tex_h = f->height;
        g->tex_fmt = fmt;
        g->tex_yuv_mode = mode;
        LOGI("video texture: %dx%d %s", f->width, f->height, fmt == SDL_PIXELFORMAT_NV12 ? "NV12" : "I420");
    }
    int rc;
    if (fmt == SDL_PIXELFORMAT_NV12) {
        rc = SDL_UpdateNVTexture(g->video_tex, NULL, f->data[0], f->linesize[0], f->data[1], f->linesize[1]);
    } else {
        rc = SDL_UpdateYUVTexture(g->video_tex, NULL, f->data[0], f->linesize[0], f->data[1], f->linesize[1],
                                  f->data[2], f->linesize[2]);
    }
    if (rc != 0) {
        LOGE("texture upload failed: %s", SDL_GetError());
        return -1;
    }
    if (!g->have_video) {
        g->have_video = true;
    }
    update_video_rect(g);
    return 0;
}

void gfx_drop_video(Gfx *g) {
    g->have_video = false;
}

void gfx_draw_video(Gfx *g) {
    if (g->have_video && g->video_tex) {
        SDL_RenderCopy(g->ren, g->video_tex, NULL, &g->video_rect);
    }
}

/* ---- 2D primitives in logical UI coordinates --------------------------------------- */
static SDL_FRect to_pixels(const Gfx *g, float x, float y, float w, float h) {
    SDL_FRect r;
    r.x = roundf(g->ui_off_x + x * g->ui_scale);
    r.y = roundf(g->ui_off_y + y * g->ui_scale);
    r.w = roundf(w * g->ui_scale);
    r.h = roundf(h * g->ui_scale);
    return r;
}

void gfx_clear(Gfx *g, SDL_Color c) {
    SDL_SetRenderDrawColor(g->ren, c.r, c.g, c.b, 255);
    SDL_RenderClear(g->ren);
}

void gfx_gradient(Gfx *g, SDL_Color top, SDL_Color bottom) {
    enum { BANDS = 64 };
    for (int i = 0; i < BANDS; i++) {
        float t = (float)i / (BANDS - 1);
        SDL_SetRenderDrawColor(g->ren, (Uint8)(top.r + (bottom.r - top.r) * t), (Uint8)(top.g + (bottom.g - top.g) * t),
                               (Uint8)(top.b + (bottom.b - top.b) * t), 255);
        int y0 = g->out_h * i / BANDS, y1 = g->out_h * (i + 1) / BANDS;
        SDL_Rect r = {0, y0, g->out_w, y1 - y0};
        SDL_RenderFillRect(g->ren, &r);
    }
}

void gfx_rect(Gfx *g, float x, float y, float w, float h, SDL_Color c) {
    SDL_FRect r = to_pixels(g, x, y, w, h);
    SDL_SetRenderDrawColor(g->ren, c.r, c.g, c.b, c.a);
    SDL_RenderFillRectF(g->ren, &r);
}

void gfx_round_rect(Gfx *g, float x, float y, float w, float h, float radius, SDL_Color c) {
    SDL_FRect r = to_pixels(g, x, y, w, h);
    /* Whole pixels, so that the anti-aliased corners line up with the straight edges. */
    int x0 = (int)roundf(r.x), y0 = (int)roundf(r.y), x1 = (int)roundf(r.x + r.w), y1 = (int)roundf(r.y + r.h);
    int pw = x1 - x0, ph = y1 - y0;
    if (pw <= 0 || ph <= 0) {
        return;
    }
    int rad = (int)roundf(radius * g->ui_scale);
    if (rad * 2 > ph) {
        rad = ph / 2;
    }
    if (rad * 2 > pw) {
        rad = pw / 2;
    }
    SDL_SetRenderDrawColor(g->ren, c.r, c.g, c.b, c.a);
    SDL_Rect mid = {x0, y0 + rad, pw, ph - 2 * rad};
    SDL_RenderFillRect(g->ren, &mid);
    SDL_Rect band_top = {x0 + rad, y0, pw - 2 * rad, rad}, band_bottom = {x0 + rad, y1 - rad, pw - 2 * rad, rad};
    SDL_RenderFillRect(g->ren, &band_top);
    SDL_RenderFillRect(g->ren, &band_bottom);
    /* The four corners, pixel by pixel: each one as opaque as the share of it inside the circle. */
    for (int j = 0; j < rad; j++) {
        for (int i = 0; i < rad; i++) {
            float dx = rad - i - 0.5f, dy = rad - j - 0.5f;
            float cover = (float)rad - sqrtf(dx * dx + dy * dy) + 0.5f;
            if (cover <= 0.0f) {
                continue;
            }
            if (cover > 1.0f) {
                cover = 1.0f;
            }
            SDL_SetRenderDrawColor(g->ren, c.r, c.g, c.b, (Uint8)(c.a * cover));
            SDL_Rect p[4] = {{x0 + i, y0 + j, 1, 1}, {x1 - 1 - i, y0 + j, 1, 1},
                             {x0 + i, y1 - 1 - j, 1, 1}, {x1 - 1 - i, y1 - 1 - j, 1, 1}};
            SDL_RenderFillRects(g->ren, p, 4);
        }
    }
}

void gfx_card(Gfx *g, float x, float y, float w, float h, float radius, SDL_Color fill, SDL_Color border) {
    float edge = 1.0f / (g->ui_scale > 0 ? g->ui_scale : 1.0f); /* one physical pixel */
    gfx_round_rect(g, x, y, w, h, radius, border);
    gfx_round_rect(g, x + edge, y + edge, w - 2 * edge, h - 2 * edge, radius - edge, fill);
}

/* ---- text -------------------------------------------------------------------------- */
static uint32_t utf8_next(const char **s) {
    const unsigned char *p = (const unsigned char *)*s;
    uint32_t cp;
    int extra;
    if (p[0] < 0x80) {
        cp = p[0];
        extra = 0;
    } else if ((p[0] & 0xE0) == 0xC0) {
        cp = p[0] & 0x1F;
        extra = 1;
    } else if ((p[0] & 0xF0) == 0xE0) {
        cp = p[0] & 0x0F;
        extra = 2;
    } else if ((p[0] & 0xF8) == 0xF0) {
        cp = p[0] & 0x07;
        extra = 3;
    } else {
        *s += 1;
        return '?';
    }
    p++;
    for (int i = 0; i < extra; i++, p++) {
        if ((*p & 0xC0) != 0x80) {
            *s = (const char *)p;
            return '?';
        }
        cp = (cp << 6) | (*p & 0x3F);
    }
    *s = (const char *)p;
    return cp;
}

static const FontGlyph *find_glyph(int face, uint32_t cp) {
    const FontFace *f = &font_faces[face];
    for (int attempt = 0; attempt < 2; attempt++) {
        int lo = 0, hi = f->count - 1;
        while (lo <= hi) {
            int mid = (lo + hi) / 2;
            if (f->glyphs[mid].cp == cp) {
                return &f->glyphs[mid];
            }
            if (f->glyphs[mid].cp < cp) {
                lo = mid + 1;
            } else {
                hi = mid - 1;
            }
        }
        cp = '?';
    }
    return &f->glyphs[0];
}

int gfx_line_height(int face) {
    return font_faces[face].ascent + font_faces[face].descent;
}

float gfx_text_width(int face, const char *utf8) {
    float w = 0;
    while (*utf8) {
        w += find_glyph(face, utf8_next(&utf8))->adv64 / 64.0f;
    }
    return w;
}

float gfx_text(Gfx *g, int face, float x, float y, SDL_Color c, const char *utf8) {
    SDL_SetTextureColorMod(g->font_tex, c.r, c.g, c.b);
    SDL_SetTextureAlphaMod(g->font_tex, c.a);
    float pen = x, base = y + font_faces[face].ascent;
    while (*utf8) {
        const FontGlyph *gl = find_glyph(face, utf8_next(&utf8));
        if (gl->w > 0 && gl->h > 0) {
            SDL_Rect src = {gl->x, gl->y, gl->w, gl->h};
            SDL_FRect dst;
            dst.x = roundf(g->ui_off_x + (pen + gl->ox) * g->ui_scale);
            dst.y = roundf(g->ui_off_y + (base + gl->oy) * g->ui_scale);
            dst.w = gl->w * g->ui_scale;
            dst.h = gl->h * g->ui_scale;
            SDL_RenderCopyF(g->ren, g->font_tex, &src, &dst);
        }
        pen += gl->adv64 / 64.0f;
    }
    return pen;
}

void gfx_text_centered(Gfx *g, int face, float cx, float y, SDL_Color c, const char *utf8) {
    gfx_text(g, face, cx - gfx_text_width(face, utf8) / 2.0f, y, c, utf8);
}

void gfx_fit_text(int face, const char *utf8, float max_width, char *out, size_t size) {
    if (gfx_text_width(face, utf8) <= max_width) {
        snprintf(out, size, "%s", utf8);
        return;
    }
    const char *ellipsis = "…";
    float budget = max_width - gfx_text_width(face, ellipsis);
    float w = 0;
    const char *p = utf8, *cut = utf8;
    while (*p) {
        const char *next = p;
        float adv = find_glyph(face, utf8_next(&next))->adv64 / 64.0f;
        if (w + adv > budget) {
            break;
        }
        w += adv;
        p = cut = next;
    }
    size_t n = (size_t)(cut - utf8);
    if (n + strlen(ellipsis) + 1 > size) {
        n = size > strlen(ellipsis) + 1 ? size - strlen(ellipsis) - 1 : 0;
        while (n > 0 && ((unsigned char)utf8[n] & 0xC0) == 0x80) {
            n--; /* do not cut inside a UTF-8 sequence */
        }
    }
    memcpy(out, utf8, n);
    snprintf(out + n, size - n, "%s", ellipsis);
}

/* ---- coordinate helpers ---------------------------------------------------------------- */
void gfx_window_to_ui(const Gfx *g, float wx, float wy, float *ux, float *uy) {
    *ux = (wx * g->in_scale_x - g->ui_off_x) / g->ui_scale;
    *uy = (wy * g->in_scale_y - g->ui_off_y) / g->ui_scale;
}

bool gfx_pixel_to_video(const Gfx *g, float px, float py, int *vx, int *vy) {
    const SDL_Rect *r = &g->video_rect;
    bool inside = px >= r->x && py >= r->y && px < r->x + r->w && py < r->y + r->h;
    float fx = r->w > 1 ? (px - r->x) / (float)(r->w - 1) : 0.0f;
    float fy = r->h > 1 ? (py - r->y) / (float)(r->h - 1) : 0.0f;
    fx = fx < 0 ? 0 : (fx > 1 ? 1 : fx);
    fy = fy < 0 ? 0 : (fy > 1 ? 1 : fy);
    *vx = (int)lroundf(fx * 65535.0f);
    *vy = (int)lroundf(fy * 65535.0f);
    return inside;
}

int gfx_save_screenshot(Gfx *g, const char *path) {
    SDL_Surface *s = SDL_CreateRGBSurfaceWithFormat(0, g->out_w, g->out_h, 24, SDL_PIXELFORMAT_RGB24);
    if (!s) {
        return -1;
    }
    int rc = SDL_RenderReadPixels(g->ren, NULL, SDL_PIXELFORMAT_RGB24, s->pixels, s->pitch);
    if (rc == 0) {
        rc = SDL_SaveBMP(s, path);
    }
    SDL_FreeSurface(s);
    if (rc != 0) {
        LOGE("screenshot failed: %s", SDL_GetError());
    }
    return rc;
}
