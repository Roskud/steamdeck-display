/* DeckDisplay wire protocol, version 1. Must stay in sync with
 * host/deckdisplay_host/protocol.py. All integers are little-endian. See docs/PROTOCOL.md. */
#ifndef DECKDISPLAY_PROTO_H
#define DECKDISPLAY_PROTO_H

#include <stdint.h>

#define DD_PROTO_VERSION 1
#define DD_DEFAULT_PORT 47800 /* TCP: stream, UDP: discovery */

/* Every message: u32 payload_length, u8 type, u8 flags, u16 reserved, then the payload. */
#define DD_HEADER_SIZE 8
#define DD_MAX_PAYLOAD (8u * 1024u * 1024u)

enum {
    DD_MSG_HELLO = 1,        /* both ways; text "key=value\n" lines */
    DD_MSG_VIDEO_CONFIG = 2, /* host -> client */
    DD_MSG_VIDEO_FRAME = 3,  /* host -> client; flags bit 0: keyframe */
    DD_MSG_PING = 4,         /* host -> client */
    DD_MSG_PONG = 5,         /* client -> host */
    DD_MSG_STATUS = 6,       /* host -> client; text */
    DD_MSG_BYE = 7,          /* both ways; text reason */
    DD_MSG_INPUT = 8,        /* client -> host; N * DD_INPUT_EVENT_SIZE bytes */
    DD_MSG_STATS = 9,        /* client -> host; text */
    DD_MSG_REQUEST_IDR = 10, /* client -> host; empty */
};

#define DD_FLAG_KEYFRAME 0x01

/* VIDEO_CONFIG payload: u8 codec, u8 reserved, u16 width, u16 height, u16 fps,
 * u32 bitrate_kbps, u16 extradata_len, u16 name_len, extradata (Annex B), encoder name. */
#define DD_VIDEO_CONFIG_FIXED 16
#define DD_CODEC_H264 1

/* VIDEO_FRAME payload: u32 frame_index, u32 pts_ms, u64 host_time_us, Annex B access unit. */
#define DD_VIDEO_FRAME_FIXED 16

/* PING payload: u32 seq, u32 rtt_us, u64 host_time_us, i64 clock_offset_us (client - host).
 * PONG payload: u32 seq, u32 reserved, u64 host_time_us (echo), u64 client_time_us. */
#define DD_PING_SIZE 24
#define DD_PONG_SIZE 24

/* INPUT event: u8 kind, u8 id, u16 state, i32 x, i32 y.
 * Absolute coordinates are 0..65535 across the video frame. */
#define DD_INPUT_EVENT_SIZE 12
enum {
    DD_IN_TOUCH_DOWN = 1,   /* id: finger 0..9, x/y: abs */
    DD_IN_TOUCH_MOVE = 2,
    DD_IN_TOUCH_UP = 3,
    DD_IN_TOUCH_CANCEL = 4, /* all fingers lifted without acting */
    DD_IN_MOUSE_ABS = 5,    /* x/y: abs */
    DD_IN_MOUSE_REL = 6,    /* x/y: delta in host pixels */
    DD_IN_MOUSE_BUTTON = 7, /* id: 1 left, 2 middle, 3 right, 4 x1, 5 x2; state: 1 down, 0 up */
    DD_IN_MOUSE_WHEEL = 8,  /* x: horizontal, y: vertical, in 1/120 notches */
    DD_IN_KEY = 9,          /* x: USB HID usage (keyboard page); state: 1 down, 0 up */
};

/* Discovery (UDP): the host broadcasts the probe, the client answers the sender. */
#define DD_DISCOVERY_PROBE "DECKDISPLAY?1"
#define DD_DISCOVERY_REPLY "DECKDISPLAY!1"

#endif
