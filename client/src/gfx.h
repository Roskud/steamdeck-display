/* DeckDisplay client - window, video texture and a tiny immediate-mode 2D/text layer. */
#ifndef DECKDISPLAY_GFX_H
#define DECKDISPLAY_GFX_H

#include <stdbool.h>

#include <SDL2/SDL.h>
#include <libavutil/frame.h>

#include "font_data.h"

/* All UI coordinates are in a 1280x800 "logical" canvas that is scaled and centred to
 * fit the window, so the interface looks the same on any resolution. Video is drawn in
 * physical pixels. */
#define UI_W 1280
#define UI_H 800

typedef struct Gfx {
    SDL_Window *win;
    SDL_Renderer *ren;
    int out_w, out_h;         /* drawable size in pixels */
    float in_scale_x, in_scale_y; /* window coordinates -> pixels */
    float ui_scale;
    int ui_off_x, ui_off_y;

    SDL_Texture *font_tex;
    SDL_Texture *video_tex;
    int tex_w, tex_h;
    Uint32 tex_fmt;
    int tex_yuv_mode;
    bool have_video;
    SDL_Rect video_rect;      /* where the video sits in the window, in pixels */
} Gfx;

int gfx_init(Gfx *g, bool windowed, int width, int height);
void gfx_shutdown(Gfx *g);
void gfx_resized(Gfx *g);

/* Uploads a decoded frame (NV12 or planar 4:2:0). Returns 0 on success. */
int gfx_upload_frame(Gfx *g, const AVFrame *f);
void gfx_drop_video(Gfx *g);
void gfx_draw_video(Gfx *g);

void gfx_clear(Gfx *g, SDL_Color c);
void gfx_gradient(Gfx *g, SDL_Color top, SDL_Color bottom);
void gfx_rect(Gfx *g, float x, float y, float w, float h, SDL_Color c);
void gfx_round_rect(Gfx *g, float x, float y, float w, float h, float radius, SDL_Color c);
float gfx_text_width(int face, const char *utf8);
/* Draws one line; (x, y) is the top-left corner of the line box. Returns the pen x after it. */
float gfx_text(Gfx *g, int face, float x, float y, SDL_Color c, const char *utf8);
void gfx_text_centered(Gfx *g, int face, float cx, float y, SDL_Color c, const char *utf8);
int gfx_line_height(int face);
/* Cuts `utf8` so that it fits into max_width, appending an ellipsis when shortened. */
void gfx_fit_text(int face, const char *utf8, float max_width, char *out, size_t size);

/* Converts window coordinates (as delivered in SDL events) to logical UI coordinates. */
void gfx_window_to_ui(const Gfx *g, float wx, float wy, float *ux, float *uy);
/* Maps a pixel position to 0..65535 video coordinates. Returns false if it lies outside
 * the picture; the result is clamped to the picture either way. */
bool gfx_pixel_to_video(const Gfx *g, float px, float py, int *vx, int *vy);

int gfx_save_screenshot(Gfx *g, const char *path);

#endif
