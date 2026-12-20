/* DeckDisplay client - network thread: discovery, the host connection and decoding.
 *
 * One thread owns every socket. It answers discovery probes, accepts the host's TCP
 * connection, parses the message stream and decodes video right where it arrives, so a
 * frame goes from the socket to the renderer's "pending" slot without extra queues. */
#define _GNU_SOURCE
#include "net.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#include <libavutil/pixfmt.h>

#include "proto.h"

#define RX_INITIAL (256u * 1024u)
#define RX_SOFT_LIMIT (4u * 1024u * 1024u)
#define TX_LIMIT (256u * 1024u)
#define MOTION_LIMIT (8u * 1024u)
#define INPUT_PACKET (DD_HEADER_SIZE + DD_INPUT_EVENT_SIZE)
#define HELLO_TIMEOUT_US 5000000ull
#define IDLE_TIMEOUT_US 6000000ull
#define TAKEOVER_SILENCE_US 2500000ull
#define IDR_REQUEST_INTERVAL_US 1500000ull

struct Net {
    App *app;
    Video *video;
    SDL_Thread *thread;
    SDL_atomic_t quit;
    int listen_fd, udp_fd, wake_r, wake_w;
    int conn_fd; /* written by the network thread only, under tx_lock */

    uint8_t *rx;
    size_t rx_len, rx_cap;

    SDL_mutex *tx_lock;
    uint8_t *tx;
    size_t tx_len, tx_cap;
    bool tail_motion; /* the last complete, entirely unsent packet is an absolute move */
    bool input_ready; /* first decoded picture on this connection */
    bool want_disconnect;
    char disconnect_reason[64];

    bool hello_done;
    bool need_keyframe;
    uint64_t connected_us, last_rx_us, next_idr_us;
    bool idr_pending;
    unsigned idr_backoff;
};

static uint16_t rd16(const uint8_t *p) { return (uint16_t)(p[0] | (p[1] << 8)); }
static uint32_t rd32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static uint64_t rd64(const uint8_t *p) { return (uint64_t)rd32(p) | ((uint64_t)rd32(p + 4) << 32); }
static void wr32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}
static void wr64(uint8_t *p, uint64_t v) {
    wr32(p, (uint32_t)v);
    wr32(p + 4, (uint32_t)(v >> 32));
}

static void wake(Net *n) {
    char c = 'w';
    ssize_t r = write(n->wake_w, &c, 1);
    (void)r; /* a full pipe already guarantees a wake-up */
}

/* Only called while holding tx_lock. Never edit a packet that has already
 * started going over the wire, even if only its header was partially sent. */
static void tx_consume(Net *n, size_t sent) {
    n->tx_len -= sent;
    if (n->tx_len) {
        memmove(n->tx, n->tx + sent, n->tx_len);
    }
    if (n->tx_len < INPUT_PACKET) {
        n->tail_motion = false;
    }
}

static bool tx_append(Net *n, int type, int flags, const void *payload, size_t len) {
    const uint8_t *event = payload;
    bool input = type == DD_MSG_INPUT;
    bool motion = input && len == DD_INPUT_EVENT_SIZE &&
                  (event[0] == DD_IN_TOUCH_MOVE || event[0] == DD_IN_MOUSE_ABS);
    bool ok = false;
    SDL_LockMutex(n->tx_lock);
    if (n->conn_fd < 0 || n->want_disconnect ||
        (!n->input_ready && (input || type == DD_MSG_STATS))) {
        SDL_UnlockMutex(n->tx_lock);
        return false;
    }

    /* Only merge adjacent absolute moves for the same pointer. Button, key,
     * wheel and relative events must keep their order and original values. */
    if (motion && n->tail_motion) {
        uint8_t *last = n->tx + n->tx_len - DD_INPUT_EVENT_SIZE;
        if (last[0] == event[0] && last[1] == event[1]) {
            memcpy(last, event, len);
            ok = true;
        }
    }
    size_t limit = motion ? MOTION_LIMIT : TX_LIMIT;
    if (!ok && len <= limit - DD_HEADER_SIZE && n->tx_len <= limit - DD_HEADER_SIZE - len) {
        size_t need = n->tx_len + DD_HEADER_SIZE + len;
        if (need > n->tx_cap) {
            size_t cap = n->tx_cap ? n->tx_cap : 4096;
            while (cap < need) {
                cap *= 2;
            }
            uint8_t *grown = realloc(n->tx, cap);
            if (grown) {
                n->tx = grown;
                n->tx_cap = cap;
            }
        }
        if (need <= n->tx_cap) {
            uint8_t *h = n->tx + n->tx_len;
            wr32(h, (uint32_t)len);
            h[4] = (uint8_t)type;
            h[5] = (uint8_t)flags;
            h[6] = h[7] = 0;
            if (len) {
                memcpy(h + DD_HEADER_SIZE, payload, len);
            }
            n->tx_len = need;
            n->tail_motion = motion;
            ok = true;
        }
    }
    if (input && ok) {
        /* A pending stats packet must not defer input until video decoding ends. */
        ssize_t sent = send(n->conn_fd, n->tx, n->tx_len, MSG_DONTWAIT | MSG_NOSIGNAL);
        if (sent > 0) {
            tx_consume(n, (size_t)sent);
        }
    } else if (input && !motion) {
        /* A lost release would leave a key held. Close the session so the
         * host releases all inputs, even when the queue cannot drain. */
        n->want_disconnect = true;
        snprintf(n->disconnect_reason, sizeof(n->disconnect_reason), "input overflow");
    }
    bool pending = n->tx_len != 0 || n->want_disconnect;
    SDL_UnlockMutex(n->tx_lock);
    if (pending) {
        wake(n);
    }
    return ok;
}

void net_send_input(Net *n, const uint8_t *events, size_t len) {
    if (n && len) {
        tx_append(n, DD_MSG_INPUT, 0, events, len);
    }
}

void net_send_text(Net *n, int type, const char *text) {
    if (n) {
        tx_append(n, type, 0, text, strlen(text));
    }
}

void net_disconnect(Net *n, const char *reason) {
    if (!n) {
        return;
    }
    SDL_LockMutex(n->tx_lock);
    n->want_disconnect = true;
    snprintf(n->disconnect_reason, sizeof(n->disconnect_reason), "%s", reason);
    SDL_UnlockMutex(n->tx_lock);
    wake(n);
}

/* Best-effort blocking write used only for the final BYE of a connection. */
static void send_all_briefly(int fd, const uint8_t *data, size_t len) {
    struct timeval tv = {0, 200000};
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    int fl = fcntl(fd, F_GETFL, 0);
    if (fl >= 0) {
        fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
    }
    while (len > 0) {
        ssize_t w = send(fd, data, len, MSG_NOSIGNAL);
        if (w <= 0) {
            break;
        }
        data += w;
        len -= (size_t)w;
    }
}

static void send_bye_and_close(int fd, const char *reason) {
    uint8_t msg[DD_HEADER_SIZE + 64];
    size_t rlen = strlen(reason);
    if (rlen > 64) {
        rlen = 64;
    }
    wr32(msg, (uint32_t)rlen);
    msg[4] = DD_MSG_BYE;
    msg[5] = msg[6] = msg[7] = 0;
    memcpy(msg + DD_HEADER_SIZE, reason, rlen);
    send_all_briefly(fd, msg, DD_HEADER_SIZE + rlen);
    /* Half-close and drain so the peer reads the BYE instead of getting a reset. */
    shutdown(fd, SHUT_WR);
    struct pollfd p = {fd, POLLIN, 0};
    char sink[2048];
    for (int i = 0; i < 10 && poll(&p, 1, 20) > 0; i++) {
        if (recv(fd, sink, sizeof(sink), MSG_DONTWAIT) <= 0) {
            break;
        }
    }
    close(fd);
}

static void conn_close(Net *n, const char *why, const char *bye_reason) {
    if (n->conn_fd < 0) {
        return;
    }
    LOGI("host disconnected: %s", why);
    int fd = n->conn_fd;
    SDL_LockMutex(n->tx_lock);
    n->conn_fd = -1;
    if (n->tx_len) {
        bye_reason = NULL; /* don't append a BYE to a partially written packet */
    }
    n->tx_len = 0;
    n->tail_motion = false;
    n->input_ready = false;
    n->want_disconnect = false;
    SDL_UnlockMutex(n->tx_lock);
    if (bye_reason) {
        send_bye_and_close(fd, bye_reason);
    } else {
        close(fd);
    }
    n->rx_len = 0;
    n->hello_done = false;

    App *a = n->app;
    SDL_LockMutex(a->lock);
    a->conn_state = CONN_WAITING;
    av_frame_free(&a->pending);
    a->host_name[0] = '\0';
    a->host_addr[0] = '\0';
    a->status_state[0] = '\0';
    a->status_text[0] = '\0';
    a->clock_valid = false;
    a->format_error = false;
    SDL_UnlockMutex(a->lock);
    app_wake(a);
}

/* A peer can ignore a request sent during startup. Retry even on a static
 * desktop, where only pings may follow a broken first picture. Never create
 * a tight loop of encoder restarts if the decoder keeps rejecting keyframes. */
static void request_keyframe(Net *n, uint64_t now) {
    n->idr_pending = true;
    if (now < n->next_idr_us) {
        return;
    }
    n->next_idr_us = now + (IDR_REQUEST_INTERVAL_US << n->idr_backoff);
    if (tx_append(n, DD_MSG_REQUEST_IDR, 0, NULL, 0)) {
        LOGW("decoder needs a keyframe, asking the host to restart the stream");
        if (n->idr_backoff < 3) {
            n->idr_backoff++;
        }
    }
}

static void handle_hello(Net *n, const uint8_t *p, size_t len) {
    App *a = n->app;
    char value[64];
    int proto = 0;
    if (util_kv_get((const char *)p, len, "proto", value, sizeof(value))) {
        proto = atoi(value);
    }
    if (proto != DD_PROTO_VERSION) {
        LOGW("host speaks protocol %d, this client speaks %d", proto, DD_PROTO_VERSION);
        conn_close(n, "protocol mismatch", "protocol");
        return;
    }
    char host[64] = "PC";
    util_kv_get((const char *)p, len, "name", host, sizeof(host));

    char link[12];
    util_link_of_socket(n->conn_fd, link, sizeof(link));

    char hello[512];
    snprintf(hello, sizeof(hello),
             "proto=%d\nrole=client\nname=%s\nversion=%s\ninstance=%s\nmodel=%s\n"
             "width=%d\nheight=%d\nrefresh=%d\ndecoder=%s\nlink=%s\n",
             DD_PROTO_VERSION, a->name, DD_VERSION, a->instance, a->model, a->screen_w, a->screen_h,
             a->refresh, n->video->hw_device && !n->video->hw_failed ? "vaapi" : "software", link);
    tx_append(n, DD_MSG_HELLO, 0, hello, strlen(hello));
    n->hello_done = true;
    LOGI("connected to host \"%s\" over %s", host, link);

    SDL_LockMutex(a->lock);
    a->conn_state = CONN_CONNECTED;
    a->had_connection = true;
    snprintf(a->host_name, sizeof(a->host_name), "%s", host);
    snprintf(a->link, sizeof(a->link), "%s", link);
    a->status_state[0] = '\0';
    a->status_text[0] = '\0';
    a->last_rx_us = now_us();
    SDL_UnlockMutex(a->lock);
    app_wake(a);
}

static void handle_video_config(Net *n, const uint8_t *p, size_t len) {
    App *a = n->app;
    if (len < DD_VIDEO_CONFIG_FIXED) {
        return;
    }
    int codec = p[0];
    int width = rd16(p + 2), height = rd16(p + 4), fps = rd16(p + 6);
    uint32_t bitrate = rd32(p + 8);
    size_t extra_len = rd16(p + 12), name_len = rd16(p + 14);
    if (DD_VIDEO_CONFIG_FIXED + extra_len + name_len > len) {
        return;
    }
    const uint8_t *extra = p + DD_VIDEO_CONFIG_FIXED;
    char name[48];
    if (name_len >= sizeof(name)) {
        name_len = sizeof(name) - 1;
    }
    memcpy(name, extra + extra_len, name_len);
    name[name_len] = '\0';

    bool ok = codec == DD_CODEC_H264 && video_configure(n->video, width, height, extra, (int)extra_len) == 0;
    n->need_keyframe = true;
    n->idr_pending = false; /* let the new stream deliver its first picture */
    LOGI("stream: %dx%d @ %d fps, %u kbit/s, encoder %s%s", width, height, fps, bitrate, name,
         ok ? "" : " (unsupported)");

    SDL_LockMutex(a->lock);
    a->video_w = width;
    a->video_h = height;
    a->video_fps = fps;
    a->bitrate_kbps = (int)bitrate;
    snprintf(a->encoder_name, sizeof(a->encoder_name), "%s", name);
    a->format_error = !ok;
    SDL_UnlockMutex(a->lock);
    app_wake(a);
}

static void handle_video_frame(Net *n, const uint8_t *p, size_t len, int flags, bool stale) {
    App *a = n->app;
    if (len <= DD_VIDEO_FRAME_FIXED) {
        return;
    }
    uint64_t host_us = rd64(p + 8);
    bool key = (flags & DD_FLAG_KEYFRAME) != 0;
    AVFrame *out = NULL;
    uint64_t spent = 0;
    bool dropped = false, bad_format = false;

    if (n->need_keyframe && !key) {
        dropped = true;
        request_keyframe(n, now_us());
    } else {
        uint64_t t0 = now_us();
        uint64_t decoded = n->video->frames_out;
        int r = video_decode(n->video, p + DD_VIDEO_FRAME_FIXED, (int)(len - DD_VIDEO_FRAME_FIXED), key, !stale, &out);
        spent = now_us() - t0;
        if (r < 0) {
            n->need_keyframe = true;
            dropped = true;
            request_keyframe(n, now_us());
        } else {
            n->need_keyframe = false;
            if (n->video->frames_out != decoded) {
                n->idr_pending = false;
                n->idr_backoff = 0;
            } else if (!n->idr_pending) {
                /* A decoder can accept a packet without producing a frame.
                 * Give ordinary decoder delay time to clear on its own. */
                n->idr_pending = true;
                uint64_t grace = now_us() + IDR_REQUEST_INTERVAL_US;
                if (grace > n->next_idr_us) {
                    n->next_idr_us = grace;
                }
            }
        }
        if (out && out->format != AV_PIX_FMT_NV12 && out->format != AV_PIX_FMT_YUV420P &&
            out->format != AV_PIX_FMT_YUVJ420P) {
            bad_format = true;
            av_frame_free(&out);
        }
    }

    SDL_LockMutex(a->lock);
    a->last_rx_us = now_us();
    a->frames_received++;
    a->bytes_received += len + DD_HEADER_SIZE;
    if (dropped || stale) {
        a->frames_dropped++;
    }
    if (spent) {
        a->frames_decoded++;
        a->decode_us_total += spent;
    }
    if (bad_format) {
        a->format_error = true;
    }
    a->decoder_queue = (int)(n->video->packets_in - n->video->frames_out);
    if (out) {
        if (a->pending) {
            av_frame_free(&a->pending);
            a->frames_dropped++;
        }
        a->pending = out;
        a->pending_host_us = host_us;
        a->conn_state = CONN_STREAMING;
        snprintf(a->decoder_name, sizeof(a->decoder_name), "%s", video_decoder_name(n->video));
    }
    SDL_UnlockMutex(a->lock);
    if (out && !n->input_ready) {
        SDL_LockMutex(n->tx_lock);
        n->input_ready = true;
        SDL_UnlockMutex(n->tx_lock);
    }
    if (out || bad_format) {
        app_wake(a);
    }
}

static void handle_ping(Net *n, const uint8_t *p, size_t len) {
    if (len < DD_PING_SIZE) {
        return;
    }
    uint32_t rtt = rd32(p + 4);
    int64_t offset = (int64_t)rd64(p + 16);
    uint8_t pong[DD_PONG_SIZE];
    memcpy(pong, p, 4);          /* seq */
    wr32(pong + 4, 0);
    memcpy(pong + 8, p + 8, 8);  /* host time, echoed */
    wr64(pong + 16, now_us());
    tx_append(n, DD_MSG_PONG, 0, pong, sizeof(pong));
    App *a = n->app;
    SDL_LockMutex(a->lock);
    a->last_rx_us = now_us();
    if (rtt > 0) {
        a->clock_valid = true;
        a->clock_offset_us = offset;
        a->rtt_us = rtt;
    }
    SDL_UnlockMutex(a->lock);
}

static void handle_status(Net *n, const uint8_t *p, size_t len) {
    App *a = n->app;
    char state[24] = "", text[256] = "";
    util_kv_get((const char *)p, len, "state", state, sizeof(state));
    util_kv_get((const char *)p, len, "text", text, sizeof(text));
    if (strcmp(state, "streaming") != 0) {
        n->idr_pending = false; /* no requests while capture is stopped */
    }
    SDL_LockMutex(a->lock);
    snprintf(a->status_state, sizeof(a->status_state), "%s", state);
    snprintf(a->status_text, sizeof(a->status_text), "%s", text);
    if (strcmp(state, "streaming") != 0 && a->conn_state == CONN_STREAMING) {
        /* The host stopped sending for now: show its message instead of a frozen frame. */
        a->conn_state = CONN_CONNECTED;
        av_frame_free(&a->pending);
    }
    SDL_UnlockMutex(a->lock);
    app_wake(a);
}

/* True if a complete video frame is already buffered at or after `off`: the frame being
 * handled is then out of date and only needs decoding, not displaying. */
static bool newer_frame_buffered(const Net *n, size_t off) {
    while (n->rx_len - off >= DD_HEADER_SIZE) {
        size_t total = DD_HEADER_SIZE + (size_t)rd32(n->rx + off);
        if (n->rx_len - off < total) {
            return false;
        }
        if (n->rx[off + 4] == DD_MSG_VIDEO_FRAME) {
            return true;
        }
        off += total;
    }
    return false;
}

static void parse_messages(Net *n) {
    size_t off = 0;
    while (n->conn_fd >= 0 && n->rx_len - off >= DD_HEADER_SIZE) {
        size_t len = rd32(n->rx + off);
        int type = n->rx[off + 4], flags = n->rx[off + 5];
        if (len > DD_MAX_PAYLOAD) {
            conn_close(n, "oversized message", "protocol");
            return;
        }
        if (n->rx_len - off < DD_HEADER_SIZE + len) {
            break;
        }
        const uint8_t *p = n->rx + off + DD_HEADER_SIZE;
        off += DD_HEADER_SIZE + len;

        if (!n->hello_done && type != DD_MSG_HELLO) {
            conn_close(n, "no hello", "protocol");
            return;
        }
        switch (type) {
        case DD_MSG_HELLO:
            handle_hello(n, p, len);
            break;
        case DD_MSG_VIDEO_CONFIG:
            handle_video_config(n, p, len);
            break;
        case DD_MSG_VIDEO_FRAME:
            handle_video_frame(n, p, len, flags, newer_frame_buffered(n, off));
            break;
        case DD_MSG_PING:
            handle_ping(n, p, len);
            break;
        case DD_MSG_STATUS:
            handle_status(n, p, len);
            break;
        case DD_MSG_BYE:
            conn_close(n, "host said goodbye", NULL);
            return;
        default:
            break; /* unknown messages are ignored for forward compatibility */
        }
    }
    if (n->conn_fd < 0) {
        return;
    }
    if (off > 0) {
        memmove(n->rx, n->rx + off, n->rx_len - off);
        n->rx_len -= off;
    }
}

static void conn_read(Net *n) {
    for (int round = 0; round < 32 && n->conn_fd >= 0; round++) {
        size_t need = 65536;
        size_t budget = RX_SOFT_LIMIT;
        if (n->rx_len >= DD_HEADER_SIZE) {
            size_t total = DD_HEADER_SIZE + (size_t)rd32(n->rx);
            if (total > DD_HEADER_SIZE + DD_MAX_PAYLOAD) {
                conn_close(n, "oversized message", "protocol");
                return;
            }
            if (total > n->rx_len) {
                if (total - n->rx_len > need) {
                    need = total - n->rx_len;
                }
                /* Finish one large frame even when it crosses the soft limit. */
                if (total > budget) {
                    budget = total;
                }
            }
        }
        if (n->rx_len >= budget) {
            break; /* plenty buffered: decode before reading more */
        }
        budget -= n->rx_len;
        if (need > budget) {
            need = budget;
        }
        if (n->rx_cap - n->rx_len < need) {
            size_t cap = n->rx_cap;
            while (cap - n->rx_len < need) {
                cap *= 2;
            }
            uint8_t *grown = realloc(n->rx, cap);
            if (!grown) {
                conn_close(n, "out of memory", NULL);
                return;
            }
            n->rx = grown;
            n->rx_cap = cap;
        }
        size_t space = n->rx_cap - n->rx_len;
        if (space > budget) {
            space = budget;
        }
        ssize_t r = recv(n->conn_fd, n->rx + n->rx_len, space, 0);
        if (r > 0) {
            n->rx_len += (size_t)r;
            n->last_rx_us = now_us();
            if ((size_t)r < space) {
                break; /* socket drained */
            }
            continue;
        }
        if (r == 0) {
            conn_close(n, "connection closed by the host", NULL);
            return;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EAGAIN || errno == EWOULDBLOCK) {
            break;
        }
        conn_close(n, strerror(errno), NULL);
        return;
    }
    parse_messages(n);
}

static void conn_flush(Net *n) {
    SDL_LockMutex(n->tx_lock);
    bool failed = false;
    while (n->conn_fd >= 0 && n->tx_len > 0) {
        ssize_t w = send(n->conn_fd, n->tx, n->tx_len, MSG_NOSIGNAL);
        if (w > 0) {
            tx_consume(n, (size_t)w);
            continue;
        }
        if (w < 0 && errno == EINTR) {
            continue;
        }
        failed = !(w < 0 && (errno == EAGAIN || errno == EWOULDBLOCK));
        break;
    }
    SDL_UnlockMutex(n->tx_lock);
    if (failed) {
        conn_close(n, "send failed", NULL);
    }
}

static void accept_host(Net *n) {
    struct sockaddr_in addr;
    socklen_t alen = sizeof(addr);
    int fd = accept4(n->listen_fd, (struct sockaddr *)&addr, &alen, SOCK_NONBLOCK | SOCK_CLOEXEC);
    if (fd < 0) {
        return;
    }
    char ip[INET_ADDRSTRLEN] = "?";
    inet_ntop(AF_INET, &addr.sin_addr, ip, sizeof(ip));

    if (n->conn_fd >= 0) {
        if (now_us() - n->last_rx_us < TAKEOVER_SILENCE_US) {
            LOGI("rejecting %s: already streaming from another host", ip);
            send_bye_and_close(fd, "busy");
            return;
        }
        conn_close(n, "replaced by a new connection (old one was silent)", NULL);
    }

    int one = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
    int rcvbuf = 2 * 1024 * 1024;
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &rcvbuf, sizeof(rcvbuf));

    SDL_LockMutex(n->tx_lock);
    n->conn_fd = fd;
    n->tx_len = 0;
    n->tail_motion = false;
    n->input_ready = false;
    n->want_disconnect = false;
    SDL_UnlockMutex(n->tx_lock);
    n->rx_len = 0;
    n->hello_done = false;
    n->need_keyframe = true;
    n->connected_us = n->last_rx_us = now_us();
    n->next_idr_us = 0;
    n->idr_pending = false;
    n->idr_backoff = 0;
    LOGI("incoming connection from %s", ip);

    SDL_LockMutex(n->app->lock);
    snprintf(n->app->host_addr, sizeof(n->app->host_addr), "%s", ip);
    SDL_UnlockMutex(n->app->lock);
}

static void answer_discovery(Net *n) {
    char buf[512];
    struct sockaddr_in src;
    socklen_t slen = sizeof(src);
    ssize_t r = recvfrom(n->udp_fd, buf, sizeof(buf) - 1, 0, (struct sockaddr *)&src, &slen);
    if (r <= 0) {
        return;
    }
    buf[r] = '\0';
    size_t plen = strlen(DD_DISCOVERY_PROBE);
    if ((size_t)r < plen || memcmp(buf, DD_DISCOVERY_PROBE, plen) != 0) {
        return;
    }
    App *a = n->app;
    char reply[512];
    int len = snprintf(reply, sizeof(reply),
                       "%s\nname=%s\nport=%d\nversion=%s\ninstance=%s\nmodel=%s\nstate=%s\n"
                       "width=%d\nheight=%d\nrefresh=%d\n",
                       DD_DISCOVERY_REPLY, a->name, a->port, DD_VERSION, a->instance, a->model,
                       n->conn_fd >= 0 ? "busy" : "idle", a->screen_w, a->screen_h, a->refresh);
    if (len > 0) {
        sendto(n->udp_fd, reply, (size_t)len, MSG_NOSIGNAL, (struct sockaddr *)&src, slen);
    }
}

static int net_thread(void *arg) {
    Net *n = arg;
    while (!SDL_AtomicGet(&n->quit)) {
        struct pollfd p[4];
        int count = 0, conn_idx = -1, udp_idx = -1;
        p[count++] = (struct pollfd){n->wake_r, POLLIN, 0};
        p[count++] = (struct pollfd){n->listen_fd, POLLIN, 0};
        if (n->udp_fd >= 0) {
            udp_idx = count;
            p[count++] = (struct pollfd){n->udp_fd, POLLIN, 0};
        }
        if (n->conn_fd >= 0) {
            SDL_LockMutex(n->tx_lock);
            short ev = (short)(POLLIN | (n->tx_len > 0 ? POLLOUT : 0));
            SDL_UnlockMutex(n->tx_lock);
            conn_idx = count;
            p[count++] = (struct pollfd){n->conn_fd, ev, 0};
        }
        int ready = poll(p, (nfds_t)count, 250);
        if (ready < 0 && errno != EINTR) {
            LOGE("poll: %s", strerror(errno));
            SDL_Delay(100);
        }
        if (ready > 0) {
            if (p[0].revents & POLLIN) {
                char sink[64];
                while (read(n->wake_r, sink, sizeof(sink)) > 0) {
                }
            }
            if (conn_idx >= 0 && (p[conn_idx].revents & POLLOUT)) {
                conn_flush(n);
            }
            if (conn_idx >= 0 && n->conn_fd >= 0 && (p[conn_idx].revents & (POLLIN | POLLHUP | POLLERR))) {
                conn_read(n);
            }
            if (p[1].revents & POLLIN) {
                accept_host(n);
            }
            if (udp_idx >= 0 && (p[udp_idx].revents & POLLIN)) {
                answer_discovery(n);
            }
        }
        if (n->conn_fd >= 0) {
            SDL_LockMutex(n->tx_lock);
            bool drop = n->want_disconnect;
            char reason[64];
            snprintf(reason, sizeof(reason), "%s", n->disconnect_reason);
            SDL_UnlockMutex(n->tx_lock);
            uint64_t now = now_us();
            if (drop) {
                conn_flush(n);
                conn_close(n, "closed from the menu", reason);
            } else if (!n->hello_done && now - n->connected_us > HELLO_TIMEOUT_US) {
                conn_close(n, "no greeting from the peer", NULL);
            } else if (now - n->last_rx_us > IDLE_TIMEOUT_US) {
                conn_close(n, "timed out", NULL);
            } else {
                if (n->idr_pending && now >= n->next_idr_us) {
                    request_keyframe(n, now);
                }
                conn_flush(n);
            }
        }
    }
    if (n->conn_fd >= 0) {
        conn_flush(n);
        conn_close(n, "client is quitting", "quit");
    }
    return 0;
}

static int open_listener(int type, int port) {
    int fd = socket(AF_INET, type | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        return -1;
    }
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    if (type == SOCK_DGRAM) {
        setsockopt(fd, SOL_SOCKET, SO_BROADCAST, &one, sizeof(one));
    }
    struct sockaddr_in addr = {0};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_ANY);
    addr.sin_port = htons((uint16_t)port);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0 ||
        (type == SOCK_STREAM && listen(fd, 4) != 0)) {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
    return fd;
}

Net *net_start(App *app, Video *video, bool discovery) {
    Net *n = calloc(1, sizeof(*n));
    if (!n) {
        return NULL;
    }
    n->app = app;
    n->video = video;
    n->listen_fd = n->udp_fd = n->wake_r = n->wake_w = n->conn_fd = -1;
    SDL_AtomicSet(&n->quit, 0);

    n->listen_fd = open_listener(SOCK_STREAM, app->port);
    if (n->listen_fd < 0) {
        LOGE("cannot listen on TCP port %d: %s", app->port, strerror(errno));
        free(n);
        return NULL;
    }
    if (discovery) {
        n->udp_fd = open_listener(SOCK_DGRAM, app->port);
        if (n->udp_fd < 0) {
            LOGW("cannot open UDP port %d for discovery: %s (connect by IP address instead)",
                 app->port, strerror(errno));
        }
    }
    int pipefd[2];
    if (pipe2(pipefd, O_NONBLOCK | O_CLOEXEC) != 0) {
        LOGE("pipe: %s", strerror(errno));
        close(n->listen_fd);
        if (n->udp_fd >= 0) {
            close(n->udp_fd);
        }
        free(n);
        return NULL;
    }
    n->wake_r = pipefd[0];
    n->wake_w = pipefd[1];
    n->rx_cap = RX_INITIAL;
    n->rx = malloc(n->rx_cap);
    n->tx_lock = SDL_CreateMutex();
    if (n->rx && n->tx_lock) {
        n->thread = SDL_CreateThread(net_thread, "deckdisplay-net", n);
    }
    if (!n->thread) {
        LOGE("cannot start the network thread");
        net_stop(n);
        return NULL;
    }
    LOGI("listening on port %d (TCP%s)", app->port, n->udp_fd >= 0 ? " + UDP discovery" : "");
    return n;
}

void net_stop(Net *n) {
    if (!n) {
        return;
    }
    if (n->thread) {
        SDL_AtomicSet(&n->quit, 1);
        wake(n);
        SDL_WaitThread(n->thread, NULL);
    }
    int fds[] = {n->listen_fd, n->udp_fd, n->wake_r, n->wake_w, n->conn_fd};
    for (size_t i = 0; i < sizeof(fds) / sizeof(fds[0]); i++) {
        if (fds[i] >= 0) {
            close(fds[i]);
        }
    }
    if (n->tx_lock) {
        SDL_DestroyMutex(n->tx_lock);
    }
    free(n->rx);
    free(n->tx);
    free(n);
}
