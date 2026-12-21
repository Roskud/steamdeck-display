"""Protocol between deckdisplay-video (Rust / Media Foundation) and the host."""
import os
import struct
import sys
from pathlib import Path

from .flv import FlvError, VideoConfig, VideoFrame

NAME = "deckdisplay-video.exe"
MAGIC = "windows-media-foundation"
_HEADER = struct.Struct("<BII")


def executable():
    if getattr(sys, "frozen", False):
        path = Path(sys.executable).parent / NAME
    else:
        root = Path(__file__).resolve().parents[1]
        path = Path(os.environ.get("CARGO_TARGET_DIR", root / "native" / "target")) / "release" / NAME
    return str(path) if path.is_file() else None


class NativeReader:
    """One bounded Annex B access unit per message. No container or lookahead."""

    def __init__(self):
        self.buf = bytearray()
        self.ready = False

    def feed(self, chunk):
        self.buf.extend(chunk)
        packets = []
        while len(self.buf) >= _HEADER.size:
            kind, pts, size = _HEADER.unpack_from(self.buf)
            if kind > 2 or not (4 <= size <= 32 * 1024 * 1024):
                raise FlvError("invalid native video header")
            end = _HEADER.size + size
            if len(self.buf) < end:
                break
            payload = bytes(self.buf[_HEADER.size:end])
            del self.buf[:end]
            if not payload.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01")):
                raise FlvError("expected Annex B video")
            if kind == 0:
                pos = payload.find(b"\x00\x00\x01\x67")
                if pos < 0 or len(payload) < pos + 7:
                    raise FlvError("missing H.264 parameter set")
                packets.append(VideoConfig(payload, payload[pos+4], payload[pos+6]))
                self.ready = True
            elif self.ready:
                packets.append(VideoFrame(payload, kind == 2, pts))
            else:
                raise FlvError("missing native configuration")
        return packets
