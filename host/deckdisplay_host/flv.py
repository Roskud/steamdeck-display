"""Incremental FLV demuxer.

ffmpeg writes the encoded stream to a pipe as FLV because that container carries what a
raw H.264 byte stream cannot: the exact end of every frame, a keyframe flag and a
timestamp. Each frame can therefore be forwarded the moment its last byte arrives,
without waiting for the start of the next one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Union

START_CODE = b"\x00\x00\x00\x01"

TAG_VIDEO = 9
CODEC_AVC = 7
AVC_SEQUENCE_HEADER = 0
AVC_NALU = 1
FRAME_KEY = 1


class FlvError(Exception):
    """The stream is not the FLV/H.264 we expect from ffmpeg."""


@dataclass(frozen=True)
class VideoConfig:
    """Decoder configuration (SPS and PPS) in Annex B form."""
    extradata: bytes
    profile: int
    level: int


@dataclass(frozen=True)
class VideoFrame:
    """One access unit in Annex B form."""
    data: bytes
    keyframe: bool
    timestamp_ms: int


def avcc_to_annexb(data: Union[bytes, bytearray, memoryview], nal_length_size: int = 4) -> bytes:
    """Rewrites length-prefixed NAL units as start-code-prefixed ones."""
    return _annexb(memoryview(data), nal_length_size, owned=False)


def _annexb(view: memoryview, nal_length_size: int, *, owned: bool) -> bytes:
    if not 1 <= nal_length_size <= 4:
        raise FlvError("invalid NAL length field size")
    # FFmpeg normally writes four-byte lengths. Replace them in the private
    # FLV buffer just before consumption. Public callers keep their input intact.
    in_place = owned and nal_length_size == len(START_CODE) and not view.readonly
    out = None if in_place else bytearray()
    pos, end = 0, len(view)
    while pos < end:
        if end - pos < nal_length_size:
            raise FlvError("truncated NAL length")
        length = int.from_bytes(view[pos:pos + nal_length_size], "big")
        pos += nal_length_size
        if length <= 0 or pos + length > end:
            raise FlvError("corrupt NAL unit length %d at offset %d of %d" % (length, pos, end))
        if out is None:
            view[pos - nal_length_size:pos] = START_CODE
        else:
            out += START_CODE
            out += view[pos:pos + length]
        pos += length
    return bytes(view if out is None else out)


def parse_avc_config(record: Union[bytes, memoryview]) -> "tuple[VideoConfig, int]":
    """Parses an AVCDecoderConfigurationRecord; returns the config and the NAL length size."""
    rec = bytes(record)
    if len(rec) < 7 or rec[0] != 1:
        raise FlvError("not an AVCDecoderConfigurationRecord")
    nal_length_size = (rec[4] & 0x03) + 1
    out = bytearray()
    pos = 5
    for mask in (0x1F, 0xFF):  # SPS count is 5 bits, PPS count a whole byte
        if pos >= len(rec):
            raise FlvError("truncated AVC configuration")
        count = rec[pos] & mask
        pos += 1
        for _ in range(count):
            if pos + 2 > len(rec):
                raise FlvError("truncated AVC configuration")
            length = int.from_bytes(rec[pos:pos + 2], "big")
            pos += 2
            if pos + length > len(rec):
                raise FlvError("truncated AVC configuration")
            out += START_CODE + rec[pos:pos + length]
            pos += length
    return VideoConfig(bytes(out), rec[1], rec[3]), nal_length_size


class FlvDemuxer:
    """feed() it whatever the pipe returned; it hands back complete configs and frames."""

    def __init__(self, repeat_config_on_keyframes: bool = True) -> None:
        self._buf = bytearray()
        self._header_done = False
        self._nal_length_size = 4
        self._repeat_config = repeat_config_on_keyframes
        self.config: Optional[VideoConfig] = None

    def feed(self, data: bytes) -> List[Union[VideoConfig, VideoFrame]]:
        self._buf += data
        buf = self._buf
        out: List[Union[VideoConfig, VideoFrame]] = []
        pos = 0
        if not self._header_done:
            if len(buf) < 13:
                return out
            if buf[:3] != b"FLV":
                raise FlvError("stream does not start with an FLV header")
            pos = int.from_bytes(buf[5:9], "big") + 4  # header, then PreviousTagSize0
            if len(buf) < pos:
                return out
            self._header_done = True
        while len(buf) - pos >= 11:
            tag_type = buf[pos] & 0x1F
            size = int.from_bytes(buf[pos + 1:pos + 4], "big")
            total = 11 + size + 4
            if len(buf) - pos < total:
                break
            if tag_type == TAG_VIDEO and size >= 5:
                timestamp = int.from_bytes(buf[pos + 4:pos + 7], "big") | (buf[pos + 7] << 24)
                item = self._video_tag(memoryview(buf)[pos + 11:pos + 11 + size], timestamp)
                if item is not None:
                    out.append(item)
            pos += total
        if pos:
            del buf[:pos]
        return out

    def _video_tag(self, body: memoryview, timestamp: int) -> Optional[Union[VideoConfig, VideoFrame]]:
        try:
            frame_type, codec = body[0] >> 4, body[0] & 0x0F
            if codec != CODEC_AVC:
                raise FlvError("unexpected FLV video codec id %d (only H.264 is supported)" % codec)
            packet_type = body[1]
            payload = body[5:]
            if packet_type == AVC_SEQUENCE_HEADER:
                self.config, self._nal_length_size = parse_avc_config(payload)
                return self.config
            if packet_type != AVC_NALU or len(payload) == 0:
                return None
            data = _annexb(payload, self._nal_length_size, owned=True)
            keyframe = frame_type == FRAME_KEY
            if keyframe and self._repeat_config and self.config is not None:
                data = self.config.extradata + data
            return VideoFrame(data, keyframe, timestamp)
        finally:
            body.release()
