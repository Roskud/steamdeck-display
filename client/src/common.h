/* DeckDisplay client - shared declarations. */
#ifndef DECKDISPLAY_COMMON_H
#define DECKDISPLAY_COMMON_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include <SDL2/SDL.h>
#include <libavutil/frame.h>

#ifndef DD_VERSION
#define DD_VERSION "dev"
#endif

/* ---- logging / time (util.c) ---------------------------------------------------- */
extern bool g_verbose;
void dd_log(const char *level, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
#define LOGI(...) dd_log("info", __VA_ARGS__)
#define LOGW(...) dd_log("warn", __VA_ARGS__)
#define LOGE(...) dd_log("error", __VA_ARGS__)
#define LOGD(...) do { if (g_verbose) dd_log("debug", __VA_ARGS__); } while (0)

uint64_t now_us(void);
void util_hostname(char *out, size_t size);
void util_device_model(char *out, size_t size);
/* "192.168.1.5 (wlan0) · 10.77.77.2 (usb0)"; returns the number of addresses. */
int util_local_addresses(char *out, size_t size);
void util_random_hex(char *out, size_t size);
/* State of the optional USB cable link, as published by deck/usb-gadget.sh. */
enum { USB_NOT_SET_UP = 0, USB_NO_CONTROLLER, USB_HOST, USB_READY, USB_CONNECTED, USB_FAILED };
int util_usb_link_state(void);

/* Which link the connection on socket `fd` arrived over: "usb" (the cable link set up by
 * deck/usb-gadget.sh), "wifi", "ethernet" or "local" (this machine itself). */
void util_link_of_socket(int fd, char *kind, size_t size);
/* Parses "key=value\n" text; copies the value for `key` into out. Returns false if absent. */
bool util_kv_get(const char *text, size_t len, const char *key, char *out, size_t size);

/* ---- translations (util.c) ------------------------------------------------------- */
enum {
    STR_SUBTITLE, STR_WAITING, STR_HINT1, STR_HINT2, STR_HINT3, STR_ADDRESS, STR_PORT,
    STR_NO_NETWORK, STR_MENU_HINT, STR_CONNECTED_TO, STR_STARTING, STR_NO_SIGNAL, STR_LOST,
    STR_MENU_TITLE, STR_MENU_RESUME, STR_MENU_STATS_ON, STR_MENU_STATS_OFF,
    STR_MENU_DISCONNECT, STR_MENU_QUIT, STR_FPS, STR_MBIT, STR_LATENCY, STR_NETWORK,
    STR_DECODE, STR_MS, STR_UNSUPPORTED, STR_BUFFER,
    STR_USB_NOT_SET_UP, STR_USB_NO_CONTROLLER, STR_USB_HOST, STR_USB_READY, STR_USB_CONNECTED, STR_USB_FAILED,
    STR_LINK_USB, STR_LINK_WIFI, STR_LINK_ETHERNET, STR_LINK_OTHER,
    STR_CARD_CONNECT, STR_CARD_NETWORK, STR_CARD_USB, STR_PILL_WAITING, STR_PILL_CONNECTED,
    STR_COUNT
};
enum { LANG_EN = 0, LANG_RU = 1 };
extern int g_lang;
const char *tr(int id);
int lang_detect(const char *override);

/* ---- state shared between the network thread and the main thread ------------------ */
enum { CONN_WAITING = 0, CONN_CONNECTED = 1, CONN_STREAMING = 2 };

typedef struct App {
    /* constant after start-up */
    int port;
    char name[64];
    char instance[17];
    char model[64];
    int screen_w, screen_h, refresh;
    Uint32 wake_event; /* SDL user event used to wake the main loop */

    SDL_mutex *lock;
    /* everything below is guarded by `lock` */
    int conn_state;
    bool had_connection; /* a host was connected at some point (changes the waiting text) */
    char host_name[64];
    char host_addr[64];
    char link[12]; /* how the host reaches this device: usb, wifi, ethernet, local */
    char status_state[24];
    char status_text[256];
    int video_w, video_h, video_fps, bitrate_kbps;
    char encoder_name[48];
    char decoder_name[24];
    AVFrame *pending; /* newest decoded frame not yet taken by the renderer */
    uint64_t pending_host_us;
    bool clock_valid;
    int64_t clock_offset_us; /* client clock - host clock */
    uint32_t rtt_us;
    uint64_t frames_received, frames_dropped, bytes_received, decode_us_total, frames_decoded;
    uint64_t last_rx_us; /* when the host was last heard from (frames or pings) */
    int decoder_queue;   /* frames the decoder is holding back; should stay 0 */
    bool format_error;
} App;

void app_wake(App *app); /* main.c: pushes the wake event unless one is already queued */

#endif
