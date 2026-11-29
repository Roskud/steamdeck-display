/* DeckDisplay client - turns a Steam Deck (or any Linux PC) into a network display.
 *
 * main.c: start-up, the SDL event loop, on-screen interface and input forwarding. */
#define _GNU_SOURCE
#include <getopt.h>
#include <math.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "common.h"
#include "gfx.h"
#include "net.h"
#include "proto.h"
#include "video.h"

typedef struct {
    bool windowed;
    int win_w, win_h;
    int port;
    int decoder;
    const char *lang;
    const char *name;
    bool stats;
    bool discovery;
    /* test hooks (used by the automated end-to-end tests) */
    const char *screenshot;
    int screenshot_after;
    bool test_menu, test_touch;
    int exit_after;
    double test_timeout;
} Options;

enum { MI_RESUME, MI_STATS, MI_DISCONNECT, MI_QUIT };

typedef struct {
    SDL_FingerID id;
    bool used, forwarded;
} Finger;

static App g_app;
static Gfx g_gfx;
static Video g_video;
static Net *g_net;
static SDL_atomic_t g_wake_pending;
static bool g_running = true;
static bool g_dirty = true;

/* snapshot of the shared state, refreshed once per loop iteration */
static struct {
    int conn_state;
    bool had_connection, clock_valid, format_error;
    char host_name[64], status_state[24], status_text[256], encoder[48], decoder[24], link[12];
    int video_w, video_h, video_fps;
    int64_t clock_offset_us;
    uint32_t rtt_us;
    uint64_t last_rx_us;
    int decoder_queue;
} S;

static struct {
    bool menu_open, show_stats;
    int menu_items[4], menu_count, menu_sel, menu_pressed;
    double fps, mbit, latency_ms, decode_ms;
    uint64_t rendered, rendered_prev, latency_sum_us, latency_count;
    uint64_t prev_bytes, prev_decode_us, prev_decoded, dropped;
    char addresses[256];
    int address_count, usb_state;
    uint64_t addresses_at;
    bool was_streaming;
    uint64_t link_note_until; /* how long the "connected over ..." note stays on top of the picture */
    const char *fatal;
} U;

static const char *link_label(void);

static Finger g_fingers[10];
static bool g_mouse_down[6];
static uint8_t g_keys_down[32]; /* bitset over USB HID usages 0..255 */
static SDL_GameController *g_pad;
static bool g_pad_start, g_pad_back, g_pad_chord_fired;

/* The palette of the PC window (host/deckdisplay_host/theme.py). */
static const SDL_Color COL_BG_TOP = {15, 17, 32, 255}, COL_BG_BOTTOM = {20, 23, 42, 255};
static const SDL_Color COL_TEXT = {238, 240, 250, 255}, COL_DIM = {166, 171, 198, 255};
static const SDL_Color COL_FAINT = {111, 116, 148, 255}, COL_ACCENT = {93, 85, 230, 255};
static const SDL_Color COL_ACCENT_ICON = {154, 140, 255, 255}, COL_ACCENT_SOFT = {44, 47, 110, 255};
static const SDL_Color COL_CARD = {22, 26, 43, 255}, COL_CARD_BORDER = {37, 42, 65, 255};
static const SDL_Color COL_FIELD = {29, 33, 53, 255}, COL_FIELD_BORDER = {46, 51, 82, 255};
static const SDL_Color COL_SEPARATOR = {42, 47, 74, 255}, COL_GREEN = {61, 220, 132, 255};
static const SDL_Color COL_GREEN_SOFT = {19, 39, 31, 255}, COL_GREEN_BORDER = {31, 74, 53, 255};
static const SDL_Color COL_OVERLAY = {15, 17, 32, 225};
static const SDL_Color COL_WARN = {255, 183, 77, 255}, COL_ERROR = {255, 107, 107, 255};

void app_wake(App *app) {
    if (SDL_AtomicCAS(&g_wake_pending, 0, 1)) {
        SDL_Event e;
        SDL_zero(e);
        e.type = app->wake_event;
        SDL_PushEvent(&e);
    }
}

static bool streaming(void) {
    return S.conn_state == CONN_STREAMING && g_gfx.have_video;
}

/* The host pings every second, so a long silence means the link itself has stalled
 * (a still desktop alone never triggers this). */
static bool link_silent(uint64_t now) {
    return now > S.last_rx_us && now - S.last_rx_us > 2500000ull;
}

/* ---- input forwarding -------------------------------------------------------------- */
static void send_event(int kind, int id, int state, int32_t x, int32_t y) {
    uint8_t e[DD_INPUT_EVENT_SIZE];
    e[0] = (uint8_t)kind;
    e[1] = (uint8_t)id;
    e[2] = (uint8_t)(state & 0xFF);
    e[3] = (uint8_t)((state >> 8) & 0xFF);
    uint32_t ux = (uint32_t)x, uy = (uint32_t)y;
    for (int i = 0; i < 4; i++) {
        e[4 + i] = (uint8_t)(ux >> (8 * i));
        e[8 + i] = (uint8_t)(uy >> (8 * i));
    }
    net_send_input(g_net, e, sizeof(e));
}

/* Lifts everything that is still held on the host: fingers, mouse buttons and keys. */
static void release_inputs(void) {
    bool any_finger = false;
    for (size_t i = 0; i < SDL_arraysize(g_fingers); i++) {
        any_finger |= g_fingers[i].forwarded;
        g_fingers[i].forwarded = false;
    }
    if (any_finger) {
        send_event(DD_IN_TOUCH_CANCEL, 0, 0, 0, 0);
    }
    for (int b = 1; b < (int)SDL_arraysize(g_mouse_down); b++) {
        if (g_mouse_down[b]) {
            send_event(DD_IN_MOUSE_BUTTON, b, 0, 0, 0);
            g_mouse_down[b] = false;
        }
    }
    for (int k = 0; k < 256; k++) {
        if (g_keys_down[k / 8] & (1u << (k % 8))) {
            send_event(DD_IN_KEY, 0, 0, k, 0);
        }
    }
    memset(g_keys_down, 0, sizeof(g_keys_down));
}

/* ---- menu ----------------------------------------------------------------------------- */
#define MENU_W 600.0f
#define MENU_ITEM_W 520.0f
#define MENU_ITEM_H 76.0f
#define MENU_GAP 14.0f
#define MENU_PAD 36.0f
#define MENU_TITLE_H 82.0f

static void menu_build(void) {
    U.menu_count = 0;
    U.menu_items[U.menu_count++] = MI_RESUME;
    U.menu_items[U.menu_count++] = MI_STATS;
    if (S.conn_state != CONN_WAITING) {
        U.menu_items[U.menu_count++] = MI_DISCONNECT;
    }
    U.menu_items[U.menu_count++] = MI_QUIT;
    if (U.menu_sel >= U.menu_count) {
        U.menu_sel = U.menu_count - 1;
    }
}

static float menu_height(void) {
    return MENU_PAD * 2 + MENU_TITLE_H + U.menu_count * MENU_ITEM_H + (U.menu_count - 1) * MENU_GAP;
}

static SDL_FRect menu_item_rect(int index) {
    float top = (UI_H - menu_height()) / 2.0f + MENU_PAD + MENU_TITLE_H;
    SDL_FRect r = {(UI_W - MENU_ITEM_W) / 2.0f, top + index * (MENU_ITEM_H + MENU_GAP), MENU_ITEM_W, MENU_ITEM_H};
    return r;
}

static void menu_set_open(bool open) {
    if (open == U.menu_open) {
        return;
    }
    if (open) {
        release_inputs();
        U.menu_sel = 0;
        U.menu_pressed = -1;
        menu_build();
    }
    U.menu_open = open;
    g_dirty = true;
}

static void menu_activate(int index) {
    if (index < 0 || index >= U.menu_count) {
        return;
    }
    switch (U.menu_items[index]) {
    case MI_RESUME:
        menu_set_open(false);
        break;
    case MI_STATS:
        U.show_stats = !U.show_stats;
        break;
    case MI_DISCONNECT:
        net_disconnect(g_net, "user");
        menu_set_open(false);
        break;
    case MI_QUIT:
        g_running = false;
        break;
    }
    g_dirty = true;
}

/* Index of the item under a window-space point; -1: inside the panel, -2: outside it. */
static int menu_hit(float wx, float wy) {
    float ux, uy;
    gfx_window_to_ui(&g_gfx, wx, wy, &ux, &uy);
    for (int i = 0; i < U.menu_count; i++) {
        SDL_FRect r = menu_item_rect(i);
        if (ux >= r.x && ux < r.x + r.w && uy >= r.y && uy < r.y + r.h) {
            return i;
        }
    }
    float px = (UI_W - MENU_W) / 2.0f, py = (UI_H - menu_height()) / 2.0f;
    bool inside = ux >= px && ux < px + MENU_W && uy >= py && uy < py + menu_height();
    return inside ? -1 : -2;
}

static void menu_pointer_down(float wx, float wy) {
    int hit = menu_hit(wx, wy);
    U.menu_pressed = hit;
    if (hit >= 0) {
        U.menu_sel = hit;
    }
    g_dirty = true;
}

static void menu_pointer_up(float wx, float wy) {
    int hit = menu_hit(wx, wy);
    int pressed = U.menu_pressed;
    U.menu_pressed = -1;
    if (hit == pressed) {
        if (hit >= 0) {
            menu_activate(hit);
        } else if (hit == -2) {
            menu_set_open(false); /* tap outside the panel closes the menu */
        }
    }
    g_dirty = true;
}

static void menu_move(int delta) {
    U.menu_sel = (U.menu_sel + delta + U.menu_count) % U.menu_count;
    g_dirty = true;
}

/* ---- touch ---------------------------------------------------------------------------- */
static int finger_slot(SDL_FingerID id, bool create) {
    for (size_t i = 0; i < SDL_arraysize(g_fingers); i++) {
        if (g_fingers[i].used && g_fingers[i].id == id) {
            return (int)i;
        }
    }
    if (create) {
        for (size_t i = 0; i < SDL_arraysize(g_fingers); i++) {
            if (!g_fingers[i].used) {
                g_fingers[i].used = true;
                g_fingers[i].forwarded = false;
                g_fingers[i].id = id;
                return (int)i;
            }
        }
    }
    return -1;
}

static int fingers_down(void) {
    int n = 0;
    for (size_t i = 0; i < SDL_arraysize(g_fingers); i++) {
        n += g_fingers[i].used ? 1 : 0;
    }
    return n;
}

static int pressure_of(const SDL_TouchFingerEvent *t) {
    float p = t->pressure > 0.0f ? t->pressure : 0.5f;
    return (int)(fminf(p, 1.0f) * 65535.0f);
}

static void on_finger(const SDL_TouchFingerEvent *t) {
    float px = t->x * g_gfx.out_w, py = t->y * g_gfx.out_h;
    float wx = px / g_gfx.in_scale_x, wy = py / g_gfx.in_scale_y;
    int vx, vy;

    if (t->type == SDL_FINGERDOWN) {
        int slot = finger_slot(t->fingerId, true);
        if (slot < 0) {
            return;
        }
        if (U.menu_open) {
            menu_pointer_down(wx, wy);
        } else if (fingers_down() >= 3) {
            menu_set_open(true); /* three fingers: open the menu, cancel the touches sent so far */
        } else if (streaming() && gfx_pixel_to_video(&g_gfx, px, py, &vx, &vy)) {
            g_fingers[slot].forwarded = true;
            send_event(DD_IN_TOUCH_DOWN, slot, pressure_of(t), vx, vy);
        }
        return;
    }

    int slot = finger_slot(t->fingerId, false);
    if (slot < 0) {
        return;
    }
    if (t->type == SDL_FINGERMOTION) {
        if (g_fingers[slot].forwarded) {
            gfx_pixel_to_video(&g_gfx, px, py, &vx, &vy);
            send_event(DD_IN_TOUCH_MOVE, slot, pressure_of(t), vx, vy);
        }
    } else { /* SDL_FINGERUP */
        if (g_fingers[slot].forwarded) {
            gfx_pixel_to_video(&g_gfx, px, py, &vx, &vy);
            send_event(DD_IN_TOUCH_UP, slot, 0, vx, vy);
        } else if (U.menu_open) {
            menu_pointer_up(wx, wy);
        }
        g_fingers[slot].used = g_fingers[slot].forwarded = false;
    }
}

/* ---- mouse, keyboard, gamepad ----------------------------------------------------------- */
static bool any_mouse_button_down(void) {
    for (size_t b = 1; b < SDL_arraysize(g_mouse_down); b++) {
        if (g_mouse_down[b]) {
            return true;
        }
    }
    return false;
}

static void on_mouse_motion(const SDL_MouseMotionEvent *m) {
    if (m->which == SDL_TOUCH_MOUSEID) {
        return;
    }
    if (U.menu_open) {
        int hit = menu_hit((float)m->x, (float)m->y);
        if (hit >= 0 && hit != U.menu_sel) {
            U.menu_sel = hit;
            g_dirty = true;
        }
        return;
    }
    int vx, vy;
    bool inside = gfx_pixel_to_video(&g_gfx, m->x * g_gfx.in_scale_x, m->y * g_gfx.in_scale_y, &vx, &vy);
    if (streaming() && (inside || any_mouse_button_down())) {
        send_event(DD_IN_MOUSE_ABS, 0, 0, vx, vy);
    }
}

static void on_mouse_button(const SDL_MouseButtonEvent *b) {
    if (b->which == SDL_TOUCH_MOUSEID || b->button < 1 || b->button >= SDL_arraysize(g_mouse_down)) {
        return;
    }
    bool down = b->type == SDL_MOUSEBUTTONDOWN;
    if (U.menu_open) {
        if (b->button == SDL_BUTTON_LEFT) {
            if (down) {
                menu_pointer_down((float)b->x, (float)b->y);
            } else {
                menu_pointer_up((float)b->x, (float)b->y);
            }
        }
        return;
    }
    int vx, vy;
    bool inside = gfx_pixel_to_video(&g_gfx, b->x * g_gfx.in_scale_x, b->y * g_gfx.in_scale_y, &vx, &vy);
    if (down) {
        if (streaming() && inside) {
            send_event(DD_IN_MOUSE_ABS, 0, 0, vx, vy);
            send_event(DD_IN_MOUSE_BUTTON, b->button, 1, 0, 0);
            g_mouse_down[b->button] = true;
        }
    } else if (g_mouse_down[b->button]) {
        send_event(DD_IN_MOUSE_ABS, 0, 0, vx, vy);
        send_event(DD_IN_MOUSE_BUTTON, b->button, 0, 0, 0);
        g_mouse_down[b->button] = false;
    }
}

static void on_mouse_wheel(const SDL_MouseWheelEvent *w) {
    if (w->which == SDL_TOUCH_MOUSEID || U.menu_open || !streaming()) {
        return;
    }
    float fx = w->preciseX, fy = w->preciseY;
    if (fx == 0.0f && fy == 0.0f) {
        fx = (float)w->x;
        fy = (float)w->y;
    }
    if (w->direction == SDL_MOUSEWHEEL_FLIPPED) {
        fx = -fx;
        fy = -fy;
    }
    send_event(DD_IN_MOUSE_WHEEL, 0, 0, (int32_t)lroundf(fx * 120.0f), (int32_t)lroundf(fy * 120.0f));
}

static void on_key(const SDL_KeyboardEvent *k) {
    bool down = k->type == SDL_KEYDOWN;
    int sc = (int)k->keysym.scancode;
    SDL_Keymod mod = SDL_GetModState();
    bool chord = (mod & KMOD_CTRL) && (mod & KMOD_ALT) && (mod & KMOD_SHIFT);

    if (down && chord && !k->repeat) {
        if (sc == SDL_SCANCODE_Q) {
            g_running = false;
            return;
        }
        if (sc == SDL_SCANCODE_M) {
            menu_set_open(!U.menu_open);
            return;
        }
        if (sc == SDL_SCANCODE_S) {
            U.show_stats = !U.show_stats;
            g_dirty = true;
            return;
        }
    }
    if (U.menu_open) {
        if (!down) {
            return;
        }
        if (sc == SDL_SCANCODE_UP) {
            menu_move(-1);
        } else if (sc == SDL_SCANCODE_DOWN) {
            menu_move(1);
        } else if (sc == SDL_SCANCODE_RETURN || sc == SDL_SCANCODE_KP_ENTER || sc == SDL_SCANCODE_SPACE) {
            menu_activate(U.menu_sel);
        } else if (sc == SDL_SCANCODE_ESCAPE) {
            menu_set_open(false);
        }
        return;
    }
    if (sc < 4 || sc > 255) {
        return; /* outside the USB keyboard usage page that the host understands */
    }
    uint8_t bit = (uint8_t)(1u << (sc % 8));
    if (down) {
        if (!streaming()) {
            return;
        }
        g_keys_down[sc / 8] |= bit;
        send_event(DD_IN_KEY, 0, 1, sc, 0); /* repeats are forwarded as further key-downs */
    } else if (g_keys_down[sc / 8] & bit) {
        g_keys_down[sc / 8] &= (uint8_t)~bit;
        send_event(DD_IN_KEY, 0, 0, sc, 0);
    }
}

static void on_pad_button(const SDL_ControllerButtonEvent *b) {
    bool down = b->type == SDL_CONTROLLERBUTTONDOWN;
    if (b->button == SDL_CONTROLLER_BUTTON_START) {
        g_pad_start = down;
    } else if (b->button == SDL_CONTROLLER_BUTTON_BACK) {
        g_pad_back = down;
    }
    if (g_pad_start && g_pad_back) {
        if (!g_pad_chord_fired) {
            g_pad_chord_fired = true;
            menu_set_open(!U.menu_open);
        }
        return;
    }
    g_pad_chord_fired = false;
    if (!down || !U.menu_open) {
        return;
    }
    switch (b->button) {
    case SDL_CONTROLLER_BUTTON_DPAD_UP:
        menu_move(-1);
        break;
    case SDL_CONTROLLER_BUTTON_DPAD_DOWN:
        menu_move(1);
        break;
    case SDL_CONTROLLER_BUTTON_A:
        menu_activate(U.menu_sel);
        break;
    case SDL_CONTROLLER_BUTTON_B:
        menu_set_open(false);
        break;
    default:
        break;
    }
}

static void handle_event(const SDL_Event *e) {
    if (e->type == g_app.wake_event) {
        SDL_AtomicSet(&g_wake_pending, 0);
        return;
    }
    switch (e->type) {
    case SDL_QUIT:
        g_running = false;
        break;
    case SDL_WINDOWEVENT:
        if (e->window.event == SDL_WINDOWEVENT_SIZE_CHANGED || e->window.event == SDL_WINDOWEVENT_EXPOSED) {
            gfx_resized(&g_gfx);
            g_dirty = true;
        } else if (e->window.event == SDL_WINDOWEVENT_FOCUS_LOST) {
            release_inputs();
        }
        break;
    case SDL_FINGERDOWN:
    case SDL_FINGERMOTION:
    case SDL_FINGERUP:
        on_finger(&e->tfinger);
        break;
    case SDL_MOUSEMOTION:
        on_mouse_motion(&e->motion);
        break;
    case SDL_MOUSEBUTTONDOWN:
    case SDL_MOUSEBUTTONUP:
        on_mouse_button(&e->button);
        break;
    case SDL_MOUSEWHEEL:
        on_mouse_wheel(&e->wheel);
        break;
    case SDL_KEYDOWN:
    case SDL_KEYUP:
        on_key(&e->key);
        break;
    case SDL_CONTROLLERDEVICEADDED:
        if (!g_pad) {
            g_pad = SDL_GameControllerOpen(e->cdevice.which);
        }
        break;
    case SDL_CONTROLLERDEVICEREMOVED:
        if (g_pad && SDL_JoystickInstanceID(SDL_GameControllerGetJoystick(g_pad)) == e->cdevice.which) {
            SDL_GameControllerClose(g_pad);
            g_pad = NULL;
            g_pad_start = g_pad_back = false;
        }
        break;
    case SDL_CONTROLLERBUTTONDOWN:
    case SDL_CONTROLLERBUTTONUP:
        on_pad_button(&e->cbutton);
        break;
    default:
        break;
    }
}

/* ---- drawing ---------------------------------------------------------------------------- */
/* Draws `text` in at most two lines of `width`, breaking at spaces; returns the lines used. */
static int draw_wrapped(int face, float x, float y, float width, SDL_Color c, const char *text) {
    Gfx *g = &g_gfx;
    if (gfx_text_width(face, text) <= width) {
        gfx_text(g, face, x, y, c, text);
        return 1;
    }
    char first[512], fitted[512];
    size_t best = 0;
    for (size_t i = 0; text[i] && i < sizeof(first) - 1; i++) {
        if (text[i] == ' ') {
            memcpy(first, text, i);
            first[i] = 0;
            if (gfx_text_width(face, first) > width) {
                break;
            }
            best = i;
        }
    }
    if (best == 0) {
        gfx_fit_text(face, text, width, fitted, sizeof(fitted));
        gfx_text(g, face, x, y, c, fitted);
        return 1;
    }
    memcpy(first, text, best);
    first[best] = 0;
    gfx_text(g, face, x, y, c, first);
    gfx_fit_text(face, text + best + 1, width, fitted, sizeof(fitted));
    gfx_text(g, face, x, y + gfx_line_height(face) + 4, c, fitted);
    return 2;
}

/* A card's title: an icon in the accent colour, then the title. */
static void card_title(float x, float y, const char *icon, const char *title) {
    Gfx *g = &g_gfx;
    float pen = gfx_text(g, FONT_LABEL, x, y, COL_ACCENT_ICON, icon);
    gfx_text(g, FONT_LABEL, pen + 10, y, COL_TEXT, title);
}

/* A rounded pill with a coloured dot and text, its right edge at `right`. */
static void status_pill(float right, float y, const char *text, SDL_Color dot) {
    Gfx *g = &g_gfx;
    float h = 52, w = gfx_text_width(FONT_SMALL, text) + 74;
    gfx_card(g, right - w, y, w, h, h / 2.0f, COL_CARD, COL_CARD_BORDER);
    gfx_round_rect(g, right - w + 24, y + h / 2.0f - 6, 12, 12, 6, dot);
    gfx_text(g, FONT_SMALL, right - w + 48, y + (h - gfx_line_height(FONT_SMALL)) / 2.0f, COL_TEXT, text);
}

static void draw_waiting(uint64_t now) {
    Gfx *g = &g_gfx;
    char line[512], fitted[512];
    const float left = 64, right = UI_W - 64, inner = left + 32;
    gfx_gradient(g, COL_BG_TOP, COL_BG_BOTTOM);

    /* ---- the title, as on the PC: an accent bar, the name and what it is ---- */
    gfx_round_rect(g, left, 46, 6, 74, 3, COL_ACCENT);
    gfx_text(g, FONT_TITLE, left + 28, 34, COL_TEXT, "DeckDisplay");
    gfx_text(g, FONT_SMALL, left + 30, 102, COL_DIM, tr(STR_SUBTITLE));
    bool connected = S.conn_state != CONN_WAITING && !U.fatal;
    if (connected) {
        snprintf(line, sizeof(line), "%s  ·  %s", tr(STR_PILL_CONNECTED), link_label());
        status_pill(right, 56, line, COL_GREEN);
    } else {
        status_pill(right, 56, tr(STR_PILL_WAITING), U.fatal ? COL_ERROR : COL_WARN);
    }
    gfx_rect(g, left, 152, right - left, 2, COL_SEPARATOR);

    /* ---- what is going on, and what to do ---- */
    const float card_y = 178, card_h = 296;
    gfx_card(g, left, card_y, right - left, card_h, 18, COL_CARD, COL_CARD_BORDER);
    card_title(inner, card_y + 24, ICON_DECK, tr(STR_CARD_CONNECT));
    float y = card_y + 78;
    if (U.fatal) {
        draw_wrapped(FONT_BODY, inner, y, right - inner - 32, COL_ERROR, U.fatal);
    } else if (S.conn_state == CONN_WAITING) {
        gfx_text(g, FONT_BODY, inner, y, COL_TEXT, tr(S.had_connection ? STR_LOST : STR_WAITING));
    } else {
        snprintf(line, sizeof(line), tr(STR_CONNECTED_TO), S.host_name[0] ? S.host_name : "PC");
        size_t used = strlen(line);
        snprintf(line + used, sizeof(line) - used, "  ·  %s", link_label());
        gfx_fit_text(FONT_BODY, line, right - inner - 32, fitted, sizeof(fitted));
        gfx_text(g, FONT_BODY, inner, y, COL_TEXT, fitted);
    }

    /* an indeterminate progress bar */
    const float track_x = inner, track_w = right - inner - 32, bar_w = 220, track_y = card_y + 132;
    gfx_round_rect(g, track_x, track_y, track_w, 6, 3, COL_FIELD_BORDER);
    if (!U.fatal) {
        double phase = fmod((double)now / 1e6 * 0.45, 1.0);
        float x0 = track_x - bar_w + (float)phase * (track_w + bar_w), x1 = x0 + bar_w;
        x0 = fmaxf(x0, track_x);
        x1 = fminf(x1, track_x + track_w);
        if (x1 > x0) {
            gfx_round_rect(g, x0, track_y, x1 - x0, 6, 3, COL_ACCENT);
        }
    }

    float steps_y = card_y + 168;
    if (!U.fatal && S.conn_state == CONN_WAITING) {
        const int hints[] = {STR_HINT1, STR_HINT2, STR_HINT3};
        for (size_t i = 0; i < SDL_arraysize(hints); i++) {
            float row = steps_y + (float)i * 38;
            char number[4];
            snprintf(number, sizeof(number), "%d", (int)i + 1);
            gfx_round_rect(g, inner, row, 30, 30, 15, COL_ACCENT_SOFT);
            gfx_text_centered(g, FONT_SMALL, inner + 15, row + (30 - gfx_line_height(FONT_SMALL)) / 2.0f, COL_TEXT, number);
            gfx_fit_text(FONT_SMALL, tr(hints[i]), right - inner - 100, fitted, sizeof(fitted));
            gfx_text(g, FONT_SMALL, inner + 46, row + (30 - gfx_line_height(FONT_SMALL)) / 2.0f, COL_DIM, fitted);
        }
    } else if (!U.fatal) {
        const char *second = S.format_error ? tr(STR_UNSUPPORTED) : (S.status_text[0] ? S.status_text : tr(STR_STARTING));
        bool warn = S.format_error || strcmp(S.status_state, "error") == 0 || strcmp(S.status_state, "paused") == 0;
        draw_wrapped(FONT_BODY, inner, steps_y, right - inner - 32, warn ? COL_WARN : COL_ACCENT_ICON, second);
    }

    /* ---- how this device can be reached: network and cable ---- */
    if (now - U.addresses_at > 2000000ull || U.addresses_at == 0) {
        static const char *const usb_names[] = {"not set up", "no device-capable controller", "port is a USB host",
                                                "ready", "connected to a PC", "the kernel did not start it"};
        int usb = util_usb_link_state();
        if (usb != U.usb_state || U.addresses_at == 0) {
            LOGI("USB cable link: %s", usb_names[usb]); /* the history is worth having in the log */
        }
        U.address_count = util_local_addresses(U.addresses, sizeof(U.addresses));
        U.usb_state = usb;
        U.addresses_at = now;
    }
    const float half = (right - left - 20) / 2.0f, small_y = card_y + card_h + 20, small_h = 178;
    gfx_card(g, left, small_y, half, small_h, 18, COL_CARD, COL_CARD_BORDER);
    card_title(inner, small_y + 22, ICON_WIFI, tr(STR_CARD_NETWORK));
    if (U.address_count > 0) {
        draw_wrapped(FONT_SMALL, inner, small_y + 70, half - 64, COL_TEXT, U.addresses);
        snprintf(line, sizeof(line), "%s %d", tr(STR_PORT), g_app.port);
        gfx_text(g, FONT_SMALL, inner, small_y + 124, COL_DIM, line);
    } else {
        gfx_text(g, FONT_SMALL, inner, small_y + 70, COL_WARN, tr(STR_NO_NETWORK));
    }

    static const int usb_text[] = {STR_USB_NOT_SET_UP, STR_USB_NO_CONTROLLER, STR_USB_HOST,
                                   STR_USB_READY,      STR_USB_CONNECTED,     STR_USB_FAILED};
    const float usb_x = left + half + 20;
    bool usb_good = U.usb_state == USB_READY || U.usb_state == USB_CONNECTED;
    bool usb_bad = U.usb_state == USB_NO_CONTROLLER || U.usb_state == USB_FAILED;
    gfx_card(g, usb_x, small_y, half, small_h, 18, U.usb_state == USB_CONNECTED ? COL_GREEN_SOFT : COL_CARD,
             U.usb_state == USB_CONNECTED ? COL_GREEN_BORDER : COL_CARD_BORDER);
    card_title(usb_x + 32, small_y + 22, ICON_USB, tr(STR_CARD_USB));
    SDL_Color usb_colour = U.usb_state == USB_CONNECTED ? COL_GREEN : usb_good ? COL_TEXT : usb_bad ? COL_WARN : COL_DIM;
    draw_wrapped(FONT_SMALL, usb_x + 32, small_y + 70, half - 64, usb_colour, tr(usb_text[U.usb_state]));

    /* ---- footer ---- */
    float pen = gfx_text(g, FONT_SMALL, left, UI_H - 52, COL_FAINT, ICON_INFO);
    gfx_text(g, FONT_SMALL, pen + 10, UI_H - 52, COL_FAINT, tr(STR_MENU_HINT));
    snprintf(line, sizeof(line), "DeckDisplay %s", DD_VERSION);
    gfx_text(g, FONT_SMALL, right - gfx_text_width(FONT_SMALL, line), UI_H - 52, COL_FAINT, line);
}

/* The link the PC is connected over, in the interface language. */
static const char *link_label(void) {
    if (strcmp(S.link, "usb") == 0) {
        return tr(STR_LINK_USB);
    }
    if (strcmp(S.link, "wifi") == 0) {
        return tr(STR_LINK_WIFI);
    }
    if (strcmp(S.link, "ethernet") == 0) {
        return tr(STR_LINK_ETHERNET);
    }
    return tr(STR_LINK_OTHER);
}

/* Draws an icon in the accent colour and text after it; returns the pen position after both. */
static float icon_text(int face, float x, float y, const char *icon, SDL_Color text_colour, const char *text) {
    Gfx *g = &g_gfx;
    float pen = gfx_text(g, face, x, y, COL_ACCENT_ICON, icon);
    return gfx_text(g, face, pen + 8, y, text_colour, text);
}

static void draw_stats(void) {
    Gfx *g = &g_gfx;
    char fps[48], size[48], codec[96], l2[256];
    snprintf(fps, sizeof(fps), "%.0f %s  ·  %.1f %s", U.fps, tr(STR_FPS), U.mbit, tr(STR_MBIT));
    snprintf(size, sizeof(size), "%d × %d", S.video_w, S.video_h);
    snprintf(codec, sizeof(codec), "%s → %s", S.encoder[0] ? S.encoder : "?", S.decoder[0] ? S.decoder : "?");
    if (S.clock_valid) {
        snprintf(l2, sizeof(l2), "%s  ·  %s %.0f %s  ·  %s %.1f %s  ·  %s %.1f %s", link_label(), tr(STR_LATENCY),
                 U.latency_ms, tr(STR_MS), tr(STR_NETWORK), S.rtt_us / 1000.0, tr(STR_MS), tr(STR_DECODE), U.decode_ms,
                 tr(STR_MS));
    } else {
        snprintf(l2, sizeof(l2), "%s  ·  %s %.1f %s", link_label(), tr(STR_DECODE), U.decode_ms, tr(STR_MS));
    }
    if (S.decoder_queue > 0) {
        /* Normally absent: the decoder returns every frame at once. If it holds some back,
         * that adds whole frames of delay and is worth seeing. */
        size_t used = strlen(l2);
        snprintf(l2 + used, sizeof(l2) - used, "  ·  %s %d", tr(STR_BUFFER), S.decoder_queue);
    }
    const char *link_icon = strcmp(S.link, "usb") == 0 ? ICON_USB : strcmp(S.link, "wifi") == 0 ? ICON_WIFI : ICON_NETWORK;
    float icon_w = gfx_text_width(FONT_SMALL, ICON_GAUGE) + 8, gap = 28;
    float row1 = 3 * icon_w + gfx_text_width(FONT_SMALL, fps) + gfx_text_width(FONT_SMALL, size) +
                 gfx_text_width(FONT_SMALL, codec) + 2 * gap;
    float row2 = icon_w + gfx_text_width(FONT_SMALL, l2);
    float lh = (float)gfx_line_height(FONT_SMALL), w = fmaxf(row1, row2) + 44;
    gfx_card(g, 16, 16, w, lh * 2 + 40, 16, COL_OVERLAY, COL_CARD_BORDER);
    float pen = icon_text(FONT_SMALL, 38, 30, ICON_GAUGE, COL_TEXT, fps);
    pen = icon_text(FONT_SMALL, pen + gap, 30, ICON_MONITOR, COL_TEXT, size);
    icon_text(FONT_SMALL, pen + gap, 30, ICON_LAYERS, COL_TEXT, codec);
    icon_text(FONT_SMALL, 38, 30 + lh + 10, link_icon, COL_DIM, l2);
}

static void draw_badge(const char *text, SDL_Color color) {
    Gfx *g = &g_gfx;
    float lh = (float)gfx_line_height(FONT_SMALL), h = lh + 26, w = gfx_text_width(FONT_SMALL, text) + 74;
    gfx_card(g, (UI_W - w) / 2.0f, 18, w, h, h / 2.0f, COL_OVERLAY, COL_CARD_BORDER);
    gfx_round_rect(g, (UI_W - w) / 2.0f + 24, 18 + h / 2.0f - 6, 12, 12, 6, color);
    gfx_text(g, FONT_SMALL, (UI_W - w) / 2.0f + 48, 18 + 13, COL_TEXT, text);
}

static void draw_menu(void) {
    Gfx *g = &g_gfx;
    SDL_SetRenderDrawColor(g->ren, 8, 9, 18, 170);
    SDL_RenderFillRect(g->ren, NULL);

    float h = menu_height(), px = (UI_W - MENU_W) / 2.0f, py = (UI_H - h) / 2.0f;
    gfx_card(g, px, py, MENU_W, h, 24, COL_CARD, COL_CARD_BORDER);
    gfx_round_rect(g, px + MENU_PAD, py + MENU_PAD + 6, 6, 44, 3, COL_ACCENT);
    gfx_text(g, FONT_TITLE, px + MENU_PAD + 24, py + MENU_PAD - 14, COL_TEXT, tr(STR_MENU_TITLE));
    for (int i = 0; i < U.menu_count; i++) {
        SDL_FRect r = menu_item_rect(i);
        const char *label = "", *icon = "";
        switch (U.menu_items[i]) {
        case MI_RESUME:
            label = tr(STR_MENU_RESUME);
            icon = ICON_PLAY;
            break;
        case MI_STATS:
            label = tr(U.show_stats ? STR_MENU_STATS_ON : STR_MENU_STATS_OFF);
            icon = ICON_PULSE;
            break;
        case MI_DISCONNECT:
            label = tr(STR_MENU_DISCONNECT);
            icon = ICON_STOP;
            break;
        case MI_QUIT:
            label = tr(STR_MENU_QUIT);
            icon = ICON_CLOSE;
            break;
        }
        bool sel = i == U.menu_sel;
        gfx_card(g, r.x, r.y, r.w, r.h, 16, sel ? COL_ACCENT : COL_FIELD, sel ? COL_ACCENT : COL_FIELD_BORDER);
        float ty = r.y + (r.h - gfx_line_height(FONT_LABEL)) / 2.0f;
        float pen = gfx_text(g, FONT_LABEL, r.x + 30, ty, sel ? COL_TEXT : COL_ACCENT_ICON, icon);
        gfx_text(g, FONT_LABEL, pen + 16, ty, COL_TEXT, label);
    }
}

static void draw(uint64_t now) {
    Gfx *g = &g_gfx;
    if (streaming() && !U.fatal) {
        gfx_clear(g, (SDL_Color){0, 0, 0, 255});
        gfx_draw_video(g);
        if (link_silent(now)) {
            draw_badge(tr(STR_NO_SIGNAL), COL_WARN);
        } else if (U.show_stats) {
            draw_stats();
        } else if (now < U.link_note_until) {
            /* For a few seconds after the picture appears: which PC, and over which link. */
            char note[160];
            snprintf(note, sizeof(note), "%s  ·  %s", S.host_name[0] ? S.host_name : "PC", link_label());
            draw_badge(note, COL_GREEN);
        }
    } else {
        draw_waiting(now);
    }
    if (U.menu_open) {
        draw_menu();
    }
}

/* ---- statistics ------------------------------------------------------------------------- */
static void update_stats(double seconds) {
    uint64_t bytes, decode_us, decoded, dropped;
    SDL_LockMutex(g_app.lock);
    bytes = g_app.bytes_received;
    decode_us = g_app.decode_us_total;
    decoded = g_app.frames_decoded;
    dropped = g_app.frames_dropped;
    SDL_UnlockMutex(g_app.lock);

    U.fps = (double)(U.rendered - U.rendered_prev) / seconds;
    U.mbit = (double)(bytes - U.prev_bytes) * 8.0 / 1e6 / seconds;
    U.decode_ms = decoded > U.prev_decoded ? (double)(decode_us - U.prev_decode_us) / 1000.0 / (double)(decoded - U.prev_decoded) : 0.0;
    U.latency_ms = U.latency_count ? (double)U.latency_sum_us / 1000.0 / (double)U.latency_count : 0.0;
    U.rendered_prev = U.rendered;
    U.prev_bytes = bytes;
    U.prev_decode_us = decode_us;
    U.prev_decoded = decoded;
    U.latency_sum_us = U.latency_count = 0;
    U.dropped = dropped;

    if (S.conn_state == CONN_STREAMING) {
        char text[256];
        snprintf(text, sizeof(text),
                 "fps=%.1f\nmbit=%.2f\nlatency_ms=%.1f\ndecode_ms=%.2f\ndropped=%llu\ndecoder=%s\nqueue=%d\n", U.fps,
                 U.mbit, S.clock_valid ? U.latency_ms : -1.0, U.decode_ms, (unsigned long long)dropped, S.decoder,
                 S.decoder_queue);
        net_send_text(g_net, DD_MSG_STATS, text);
    }
    if (U.show_stats) {
        g_dirty = true;
    }
}

/* ---- start-up ---------------------------------------------------------------------------- */
static void usage(const char *argv0) {
    printf("DeckDisplay client %s - shows a PC screen streamed by the DeckDisplay host.\n\n"
           "Usage: %s [options]\n"
           "  -p, --port N           TCP/UDP port to listen on (default %d)\n"
           "  -w, --windowed[=WxH]   run in a window instead of full screen\n"
           "  -d, --decoder MODE     auto (default), vaapi or software\n"
           "  -l, --lang LANG        interface language: en or ru (default: auto)\n"
           "  -n, --name NAME        name shown on the PC (default: host name)\n"
           "  -s, --stats            show the statistics overlay from the start\n"
           "      --no-discovery     do not answer discovery broadcasts\n"
           "  -v, --verbose          more logging\n"
           "  -V, --version          print the version and exit\n"
           "  -h, --help             this text\n\n"
           "While running: Start + Select or a three-finger tap opens the menu;\n"
           "Ctrl+Alt+Shift+Q quits, Ctrl+Alt+Shift+M opens the menu, Ctrl+Alt+Shift+S toggles statistics.\n",
           DD_VERSION, argv0, DD_DEFAULT_PORT);
}

static void parse_options(int argc, char **argv, Options *o) {
    enum { OPT_NO_DISCOVERY = 1000, OPT_SHOT, OPT_SHOT_AFTER, OPT_TEST_MENU, OPT_TEST_TOUCH, OPT_EXIT_AFTER, OPT_TIMEOUT };
    static const struct option longopts[] = {
        {"port", required_argument, NULL, 'p'},
        {"windowed", optional_argument, NULL, 'w'},
        {"decoder", required_argument, NULL, 'd'},
        {"lang", required_argument, NULL, 'l'},
        {"name", required_argument, NULL, 'n'},
        {"stats", no_argument, NULL, 's'},
        {"no-discovery", no_argument, NULL, OPT_NO_DISCOVERY},
        {"verbose", no_argument, NULL, 'v'},
        {"version", no_argument, NULL, 'V'},
        {"help", no_argument, NULL, 'h'},
        {"screenshot", required_argument, NULL, OPT_SHOT},
        {"screenshot-after", required_argument, NULL, OPT_SHOT_AFTER},
        {"test-menu", no_argument, NULL, OPT_TEST_MENU},
        {"test-touch", no_argument, NULL, OPT_TEST_TOUCH},
        {"exit-after", required_argument, NULL, OPT_EXIT_AFTER},
        {"test-timeout", required_argument, NULL, OPT_TIMEOUT},
        {NULL, 0, NULL, 0},
    };
    memset(o, 0, sizeof(*o));
    o->port = DD_DEFAULT_PORT;
    o->win_w = UI_W;
    o->win_h = UI_H;
    o->discovery = true;
    int c;
    while ((c = getopt_long(argc, argv, "p:w::d:l:n:svVh", longopts, NULL)) != -1) {
        switch (c) {
        case 'p':
            o->port = atoi(optarg);
            break;
        case 'w':
            o->windowed = true;
            if (optarg && sscanf(optarg, "%dx%d", &o->win_w, &o->win_h) != 2) {
                fprintf(stderr, "bad window size \"%s\" (expected WIDTHxHEIGHT)\n", optarg);
                exit(2);
            }
            break;
        case 'd':
            if (strcmp(optarg, "vaapi") == 0) {
                o->decoder = DEC_VAAPI;
            } else if (strcmp(optarg, "software") == 0 || strcmp(optarg, "cpu") == 0) {
                o->decoder = DEC_SOFTWARE;
            } else {
                o->decoder = DEC_AUTO;
            }
            break;
        case 'l':
            o->lang = optarg;
            break;
        case 'n':
            o->name = optarg;
            break;
        case 's':
            o->stats = true;
            break;
        case OPT_NO_DISCOVERY:
            o->discovery = false;
            break;
        case 'v':
            g_verbose = true;
            break;
        case 'V':
            printf("%s\n", DD_VERSION);
            exit(0);
        case 'h':
            usage(argv[0]);
            exit(0);
        case OPT_SHOT:
            o->screenshot = optarg;
            break;
        case OPT_SHOT_AFTER:
            o->screenshot_after = atoi(optarg);
            break;
        case OPT_TEST_MENU:
            o->test_menu = true;
            break;
        case OPT_TEST_TOUCH:
            o->test_touch = true;
            break;
        case OPT_EXIT_AFTER:
            o->exit_after = atoi(optarg);
            break;
        case OPT_TIMEOUT:
            o->test_timeout = atof(optarg);
            break;
        default:
            usage(argv[0]);
            exit(2);
        }
    }
    if (o->port <= 0 || o->port > 65535) {
        fprintf(stderr, "bad port\n");
        exit(2);
    }
}

static void push_test_touch(void) {
    /* A short drag through the middle of the picture, fed through the normal event path. */
    static const struct { Uint32 type; float x, y; } steps[] = {
        {SDL_FINGERDOWN, 0.25f, 0.25f}, {SDL_FINGERMOTION, 0.40f, 0.40f},
        {SDL_FINGERMOTION, 0.50f, 0.50f}, {SDL_FINGERUP, 0.50f, 0.50f},
    };
    for (size_t i = 0; i < SDL_arraysize(steps); i++) {
        SDL_Event e;
        SDL_zero(e);
        e.type = steps[i].type;
        e.tfinger.touchId = 1;
        e.tfinger.fingerId = 7;
        e.tfinger.x = steps[i].x;
        e.tfinger.y = steps[i].y;
        e.tfinger.pressure = 0.6f;
        SDL_PushEvent(&e);
    }
}

int main(int argc, char **argv) {
    Options opt;
    parse_options(argc, argv, &opt);
    g_lang = lang_detect(opt.lang);
    signal(SIGPIPE, SIG_IGN);

    SDL_SetHint(SDL_HINT_APP_NAME, "DeckDisplay");
    SDL_SetHint(SDL_HINT_TOUCH_MOUSE_EVENTS, "0");
    SDL_SetHint(SDL_HINT_MOUSE_TOUCH_EVENTS, "0");
    SDL_SetHint(SDL_HINT_RENDER_VSYNC, "0"); /* show each frame as soon as it is decoded */
    SDL_SetHint(SDL_HINT_JOYSTICK_ALLOW_BACKGROUND_EVENTS, "1");
    SDL_SetHint(SDL_HINT_MOUSE_FOCUS_CLICKTHROUGH, "1");
    if (opt.windowed) {
        SDL_SetHint(SDL_HINT_VIDEO_X11_NET_WM_BYPASS_COMPOSITOR, "0");
    }
    if (SDL_Init(SDL_INIT_VIDEO | SDL_INIT_EVENTS) != 0) {
        fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
        return 1;
    }
    if (SDL_InitSubSystem(SDL_INIT_GAMECONTROLLER) != 0) {
        LOGW("game controller support unavailable: %s", SDL_GetError());
    }
    SDL_DisableScreenSaver();

    LOGI("DeckDisplay client %s", DD_VERSION);
    if (gfx_init(&g_gfx, opt.windowed, opt.win_w, opt.win_h) != 0) {
        SDL_Quit();
        return 1;
    }

    memset(&g_app, 0, sizeof(g_app));
    g_app.port = opt.port;
    g_app.lock = SDL_CreateMutex();
    g_app.wake_event = SDL_RegisterEvents(1);
    if (opt.name) {
        snprintf(g_app.name, sizeof(g_app.name), "%s", opt.name);
    } else {
        util_hostname(g_app.name, sizeof(g_app.name));
    }
    util_random_hex(g_app.instance, sizeof(g_app.instance));
    util_device_model(g_app.model, sizeof(g_app.model));
    g_app.screen_w = g_gfx.out_w;
    g_app.screen_h = g_gfx.out_h;
    SDL_DisplayMode mode;
    int display = SDL_GetWindowDisplayIndex(g_gfx.win);
    g_app.refresh = (display >= 0 && SDL_GetCurrentDisplayMode(display, &mode) == 0 && mode.refresh_rate > 0) ? mode.refresh_rate : 60;
    LOGI("%s \"%s\": %dx%d @ %d Hz", g_app.model, g_app.name, g_app.screen_w, g_app.screen_h, g_app.refresh);

    if (video_init(&g_video, opt.decoder) != 0) {
        LOGE("out of memory");
        return 1;
    }
    g_net = net_start(&g_app, &g_video, opt.discovery);
    uint64_t fatal_at = 0;
    if (!g_net) {
        static char msg[160];
        snprintf(msg, sizeof(msg),
                 g_lang == LANG_RU ? "Порт %d занят — DeckDisplay уже запущен?" : "Port %d is busy — is DeckDisplay already running?",
                 opt.port);
        U.fatal = msg;
        fatal_at = now_us();
    }
    U.show_stats = opt.stats;
    U.menu_pressed = -1;

    uint64_t start = now_us(), next_stats = start + 1000000ull, last_stats = start, last_draw = 0;
    bool touch_sent = false, shot_done = false;
    int prev_state = CONN_WAITING;
    int exit_code = 0;

    while (g_running) {
        bool animate = !streaming() || U.fatal;
        SDL_Event ev;
        if (SDL_WaitEventTimeout(&ev, animate ? 33 : 250)) {
            do {
                handle_event(&ev);
            } while (SDL_PollEvent(&ev));
        }
        uint64_t now = now_us();

        /* take a snapshot of the shared state and the newest frame, if any */
        AVFrame *frame = NULL;
        uint64_t frame_host_us = 0;
        SDL_LockMutex(g_app.lock);
        S.conn_state = g_app.conn_state;
        S.had_connection = g_app.had_connection;
        S.clock_valid = g_app.clock_valid;
        S.clock_offset_us = g_app.clock_offset_us;
        S.rtt_us = g_app.rtt_us;
        S.last_rx_us = g_app.last_rx_us;
        S.decoder_queue = g_app.decoder_queue;
        S.format_error = g_app.format_error;
        S.video_w = g_app.video_w;
        S.video_h = g_app.video_h;
        S.video_fps = g_app.video_fps;
        memcpy(S.host_name, g_app.host_name, sizeof(S.host_name));
        memcpy(S.link, g_app.link, sizeof(S.link));
        memcpy(S.status_state, g_app.status_state, sizeof(S.status_state));
        memcpy(S.status_text, g_app.status_text, sizeof(S.status_text));
        memcpy(S.encoder, g_app.encoder_name, sizeof(S.encoder));
        memcpy(S.decoder, g_app.decoder_name, sizeof(S.decoder));
        frame = g_app.pending;
        g_app.pending = NULL;
        frame_host_us = g_app.pending_host_us;
        SDL_UnlockMutex(g_app.lock);

        if (S.conn_state != prev_state) {
            if (S.conn_state != CONN_STREAMING) {
                U.was_streaming = false;
                gfx_drop_video(&g_gfx);
                memset(g_fingers, 0, sizeof(g_fingers));
                memset(g_mouse_down, 0, sizeof(g_mouse_down));
                memset(g_keys_down, 0, sizeof(g_keys_down));
            }
            if (U.menu_open) {
                menu_build();
            }
            prev_state = S.conn_state;
            g_dirty = true;
        }
        if (frame) {
            if (S.conn_state == CONN_STREAMING && gfx_upload_frame(&g_gfx, frame) == 0) {
                if (!U.was_streaming) {
                    U.was_streaming = true;
                    U.link_note_until = now + 5000000ull; /* the picture has just appeared */
                    LOGI("picture from \"%s\" over %s", S.host_name, S.link);
                }
                U.rendered++;
                if (S.clock_valid) {
                    int64_t lat = (int64_t)now - ((int64_t)frame_host_us + S.clock_offset_us);
                    if (lat >= 0 && lat < 5000000) {
                        U.latency_sum_us += (uint64_t)lat;
                        U.latency_count++;
                    }
                }
                g_dirty = true;
            }
            av_frame_free(&frame);
        }
        SDL_ShowCursor(U.menu_open || !streaming() ? SDL_ENABLE : SDL_DISABLE);

        if (now >= next_stats) {
            update_stats((double)(now - last_stats) / 1e6);
            last_stats = now;
            next_stats = now + 1000000ull;
        }

        /* test hooks */
        if (opt.test_touch && !touch_sent && U.rendered >= 3) {
            touch_sent = true;
            push_test_touch();
        }
        bool shot_now = false;
        if (opt.screenshot && !shot_done) {
            shot_now = opt.screenshot_after > 0 ? U.rendered >= (uint64_t)opt.screenshot_after : now - start > 1500000ull;
            if (shot_now && opt.test_menu) {
                menu_set_open(true);
            }
        }
        if (opt.exit_after > 0 && U.rendered >= (uint64_t)opt.exit_after && !opt.screenshot) {
            g_running = false;
        }
        if (opt.test_timeout > 0 && (double)(now - start) / 1e6 > opt.test_timeout) {
            LOGE("test timeout after %.1f s", opt.test_timeout);
            exit_code = 3;
            g_running = false;
        }
        if (fatal_at && now - fatal_at > 8000000ull) {
            exit_code = 1;
            g_running = false;
        }

        bool stale_badge = streaming() && link_silent(now) && now - last_draw > 500000ull;
        if (g_dirty || animate || shot_now || stale_badge) {
            draw(now);
            if (shot_now) {
                shot_done = true;
                if (gfx_save_screenshot(&g_gfx, opt.screenshot) == 0) {
                    LOGI("screenshot saved to %s", opt.screenshot);
                } else {
                    exit_code = 4;
                }
                g_running = false;
            }
            SDL_RenderPresent(g_gfx.ren);
            last_draw = now;
            g_dirty = false;
        }
    }

    release_inputs();
    SDL_LockMutex(g_app.lock);
    unsigned long long received = g_app.frames_received, dropped = g_app.frames_dropped;
    SDL_UnlockMutex(g_app.lock);
    printf("RESULT rendered=%llu received=%llu dropped=%llu decoder=%s size=%dx%d queue=%d\n",
           (unsigned long long)U.rendered, received, dropped, S.decoder[0] ? S.decoder : "none", S.video_w, S.video_h,
           S.decoder_queue);
    fflush(stdout);

    net_stop(g_net);
    SDL_LockMutex(g_app.lock);
    av_frame_free(&g_app.pending);
    SDL_UnlockMutex(g_app.lock);
    video_free(&g_video);
    if (g_pad) {
        SDL_GameControllerClose(g_pad);
    }
    gfx_shutdown(&g_gfx);
    SDL_DestroyMutex(g_app.lock);
    SDL_Quit();
    return exit_code;
}
