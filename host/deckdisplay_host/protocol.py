"""DeckDisplay wire protocol, version 1.

Must stay in sync with rust/src/protocol.rs. All integers are little-endian.
See docs/PROTOCOL.md for the prose description.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

PROTO_VERSION = 1
DEFAULT_PORT = 47800  # TCP: stream, UDP: discovery

HEADER = struct.Struct("<IBBH")  # payload length, type, flags, reserved
HEADER_SIZE = HEADER.size
MAX_PAYLOAD = 8 * 1024 * 1024

MSG_HELLO = 1
MSG_VIDEO_CONFIG = 2
MSG_VIDEO_FRAME = 3
MSG_PING = 4
MSG_PONG = 5
MSG_STATUS = 6
MSG_BYE = 7
MSG_INPUT = 8
MSG_STATS = 9
MSG_REQUEST_IDR = 10

FLAG_KEYFRAME = 0x01
CODEC_H264 = 1

VIDEO_CONFIG = struct.Struct("<BBHHHIHH")  # codec, reserved, width, height, fps, kbps, extradata_len, name_len
VIDEO_FRAME = struct.Struct("<IIQ")  # frame index, pts in ms, host clock in us
PING = struct.Struct("<IIQq")  # seq, last rtt in us, host clock in us, clock offset in us (client - host)
PONG = struct.Struct("<IIQQ")  # seq, reserved, host clock (echoed), client clock

INPUT_EVENT = struct.Struct("<BBHii")  # kind, id, state, x, y
IN_TOUCH_DOWN = 1
IN_TOUCH_MOVE = 2
IN_TOUCH_UP = 3
IN_TOUCH_CANCEL = 4
IN_MOUSE_ABS = 5
IN_MOUSE_REL = 6
IN_MOUSE_BUTTON = 7
IN_MOUSE_WHEEL = 8
IN_KEY = 9

DISCOVERY_PROBE = b"DECKDISPLAY?1"
DISCOVERY_REPLY = b"DECKDISPLAY!1"


class ProtocolError(Exception):
    """The peer sent something that is not valid DeckDisplay protocol."""


def pack_message(msg_type: int, payload: bytes = b"", flags: int = 0) -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ProtocolError("payload too large: %d bytes" % len(payload))
    return HEADER.pack(len(payload), msg_type, flags, 0) + payload


def pack_kv(fields: Dict[str, object]) -> bytes:
    """Encodes "key=value" lines; newlines inside values are flattened to spaces."""
    lines = []
    for key, value in fields.items():
        text = str(value).replace("\r", " ").replace("\n", " ")
        lines.append("%s=%s\n" % (key, text))
    return "".join(lines).encode("utf-8")


def parse_kv(payload: bytes) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in payload.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key:
            out[key.strip()] = value.strip()
    return out


def pack_video_config(width: int, height: int, fps: int, bitrate_kbps: int, extradata: bytes, encoder_name: str) -> bytes:
    name = encoder_name.encode("utf-8")[:47]
    payload = VIDEO_CONFIG.pack(CODEC_H264, 0, width, height, fps, bitrate_kbps, len(extradata), len(name))
    return pack_message(MSG_VIDEO_CONFIG, payload + extradata + name)


def pack_video_frame(index: int, pts_ms: int, host_time_us: int, data: bytes, keyframe: bool) -> bytes:
    header = VIDEO_FRAME.pack(index & 0xFFFFFFFF, pts_ms & 0xFFFFFFFF, host_time_us)
    # Allocate the contiguous wire packet once, even for a large IDR frame.
    size = len(header) + len(data)
    if size > MAX_PAYLOAD:
        raise ProtocolError("payload too large: %d bytes" % size)
    envelope = HEADER.pack(size, MSG_VIDEO_FRAME, FLAG_KEYFRAME if keyframe else 0, 0)
    return b"".join((envelope, header, data))


def pack_ping(seq: int, rtt_us: int, host_time_us: int, clock_offset_us: int) -> bytes:
    return pack_message(MSG_PING, PING.pack(seq & 0xFFFFFFFF, max(0, min(rtt_us, 0xFFFFFFFF)), host_time_us, clock_offset_us))


@dataclass(frozen=True)
class InputEvent:
    kind: int
    id: int
    state: int
    x: int
    y: int


def parse_input(payload: bytes) -> List[InputEvent]:
    count = len(payload) // INPUT_EVENT.size
    return [InputEvent(*INPUT_EVENT.unpack_from(payload, i * INPUT_EVENT.size)) for i in range(count)]


def pack_input(events: List[InputEvent]) -> bytes:
    body = b"".join(INPUT_EVENT.pack(e.kind, e.id, e.state, e.x, e.y) for e in events)
    return pack_message(MSG_INPUT, body)


class MessageReader:
    """Incremental parser: feed() bytes as they arrive, get the complete messages back."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> List[Tuple[int, int, bytes]]:
        self._buf += data
        messages: List[Tuple[int, int, bytes]] = []
        offset = 0
        while len(self._buf) - offset >= HEADER_SIZE:
            length, msg_type, flags, _reserved = HEADER.unpack_from(self._buf, offset)
            if length > MAX_PAYLOAD:
                raise ProtocolError("message of %d bytes exceeds the limit" % length)
            end = offset + HEADER_SIZE + length
            if len(self._buf) < end:
                break
            messages.append((msg_type, flags, bytes(self._buf[offset + HEADER_SIZE:end])))
            offset = end
        if offset:
            del self._buf[:offset]
        return messages


def parse_discovery_reply(data: bytes) -> Optional[Dict[str, str]]:
    if not data.startswith(DISCOVERY_REPLY):
        return None
    return parse_kv(data[len(DISCOVERY_REPLY):])
