"""A stand-in for the Steam Deck client, written in Python.

It speaks the client side of the DeckDisplay protocol well enough for the host to stream
to it: it answers discovery probes and the greeting, replies to pings, records the video
it receives and can send input events back. Used by the automated tests on every platform.
"""
from __future__ import annotations

import re
import socket
import subprocess
import threading
import time
from typing import Dict, List, Optional, Tuple

from deckdisplay_host import protocol as P


class FakeClient:
    def __init__(self, width: int = 1280, height: int = 800, refresh: int = 60, name: str = "fake-deck",
                 proto: int = P.PROTO_VERSION, busy: bool = False, bind: str = "127.0.0.1") -> None:
        self.width, self.height, self.refresh, self.name = width, height, refresh, name
        self.proto = proto
        self.busy = busy
        self.instance = "fake%08x" % (id(self) & 0xFFFFFFFF)

        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((bind, 0))
        self._listener.listen(2)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]

        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind(("127.0.0.1", 0))
        self._udp.settimeout(0.2)
        self.udp_port = self._udp.getsockname()[1]

        self._conn: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._cond = threading.Condition()

        self.connections = 0
        self.reached_at: List[str] = []      # the local address each connection arrived on
        self.host_hello: Dict[str, str] = {}
        self.hello_frames: Dict[str, int] = {}     # frame count before responding to an instance's HELLO
        self.configs: List[dict] = []
        self.frames: List[Tuple[bool, int, int, int, int]] = []  # keyframe, index, pts, host_us, size
        self.statuses: List[Dict[str, str]] = []
        self.pings: List[Tuple[int, int, int]] = []              # seq, rtt_us, offset_us
        self.byes: List[str] = []
        self.h264 = bytearray()
        self.probes = 0
        self.closed_by_host = False

    # ---- lifecycle ---------------------------------------------------------------------
    def start(self) -> "FakeClient":
        for target in (self._accept_loop, self._discovery_loop):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self) -> None:
        self._stop.set()
        for sock in (self._conn, self._listener, self._udp):
            try:
                if sock:
                    sock.close()
            except OSError:
                pass
        for thread in self._threads:
            thread.join(timeout=3)

    def __enter__(self) -> "FakeClient":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- what the tests call --------------------------------------------------------------
    def wait_for(self, predicate, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not predicate():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.2))
        return True

    def wait_frames(self, count: int, timeout: float = 30.0) -> bool:
        return self.wait_for(lambda: len(self.frames) >= count, timeout)

    def send(self, msg_type: int, payload: bytes = b"") -> None:
        with self._send_lock:
            if self._conn is not None:
                self._conn.sendall(P.pack_message(msg_type, payload))

    def send_input(self, events: List[P.InputEvent]) -> None:
        with self._send_lock:
            if self._conn is not None:
                self._conn.sendall(P.pack_input(events))

    def disconnect(self, replacement_instance: Optional[str] = None) -> None:
        """Drop TCP without BYE; optionally simulate a different peer at the same endpoint."""
        with self._send_lock:
            if replacement_instance is not None:
                self.instance = replacement_instance
            conn, self._conn = self._conn, None
            if conn is not None:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                conn.close()

    def bye(self, reason: str) -> None:
        self.send(P.MSG_BYE, reason.encode())
        conn, self._conn = self._conn, None
        if conn is not None:
            self._close_gracefully(conn)

    @staticmethod
    def _close_gracefully(conn: socket.socket) -> None:
        """Half-close and drain before closing, like the real client: closing a socket that
        still holds unread data resets the connection and the goodbye may never be read."""
        try:
            conn.shutdown(socket.SHUT_WR)
            conn.settimeout(0.5)
            while conn.recv(65536):
                pass
        except OSError:
            pass
        conn.close()

    def decode_check(self, ffmpeg: str, path: str) -> Tuple[int, int, int]:
        """Decodes the received video with ffmpeg; returns (frames, width, height)."""
        with open(path, "wb") as fh:
            fh.write(self.h264)
        proc = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-i", path, "-map", "0:v", "-f", "null", "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        text = proc.stderr.decode("utf-8", "replace")
        frames = [int(m) for m in re.findall(r"frame=\s*(\d+)", text)]
        size = re.search(r"Video: h264.*?, (\d{2,5})x(\d{2,5})", text)
        if proc.returncode != 0 or not frames or not size:
            raise AssertionError("ffmpeg could not decode the received stream:\n" + text[-1500:])
        return frames[-1], int(size.group(1)), int(size.group(2))

    # ---- threads ------------------------------------------------------------------------------
    def _notify(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def _discovery_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, sender = self._udp.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data.startswith(P.DISCOVERY_PROBE):
                continue
            self.probes += 1
            reply = P.DISCOVERY_REPLY + b"\n" + P.pack_kv({
                "name": self.name, "port": self.port, "version": "test", "instance": self.instance,
                "model": "Fake Deck", "state": "busy" if (self.busy or self._conn is not None) else "idle",
                "width": self.width, "height": self.height, "refresh": self.refresh})
            try:
                self._udp.sendto(reply, sender)
            except OSError:
                pass
            self._notify()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.busy:
                conn.sendall(P.pack_message(P.MSG_BYE, b"busy"))
                self._close_gracefully(conn)
                continue
            self._conn = conn
            self.reached_at.append(conn.getsockname()[0])
            self.connections += 1
            self.closed_by_host = False
            self._notify()
            self._serve(conn)
            self._notify()

    def _serve(self, conn: socket.socket) -> None:
        reader = P.MessageReader()
        conn.settimeout(0.5)
        while not self._stop.is_set() and self._conn is conn:
            try:
                data = conn.recv(1 << 18)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                self.closed_by_host = True
                break
            for msg_type, flags, payload in reader.feed(data):
                self._handle(msg_type, flags, payload)
            self._notify()
        if self._conn is conn:
            self._conn = None
        try:
            conn.close()
        except OSError:
            pass

    def _handle(self, msg_type: int, flags: int, payload: bytes) -> None:
        if msg_type == P.MSG_HELLO:
            self.host_hello = P.parse_kv(payload)
            instance = self.instance
            with self._send_lock:
                if self._conn is not None:
                    frames_before = len(self.frames)
                    self._conn.sendall(P.pack_message(P.MSG_HELLO, P.pack_kv({
                        "proto": self.proto, "role": "client", "name": self.name, "version": "test",
                        "instance": instance, "model": "Fake Deck", "width": self.width, "height": self.height,
                        "refresh": self.refresh, "decoder": "software"})))
                    self.hello_frames[instance] = frames_before
        elif msg_type == P.MSG_VIDEO_CONFIG:
            codec, _r, width, height, fps, kbps, extra_len, name_len = P.VIDEO_CONFIG.unpack_from(payload)
            extra = payload[P.VIDEO_CONFIG.size:P.VIDEO_CONFIG.size + extra_len]
            name = payload[P.VIDEO_CONFIG.size + extra_len:P.VIDEO_CONFIG.size + extra_len + name_len].decode()
            self.configs.append({"codec": codec, "width": width, "height": height, "fps": fps, "kbps": kbps,
                                 "extradata": extra, "encoder": name, "first_frame": len(self.frames)})
        elif msg_type == P.MSG_VIDEO_FRAME:
            index, pts, host_us = P.VIDEO_FRAME.unpack_from(payload)
            data = payload[P.VIDEO_FRAME.size:]
            self.frames.append((bool(flags & P.FLAG_KEYFRAME), index, pts, host_us, len(data)))
            self.h264 += data
        elif msg_type == P.MSG_PING:
            seq, rtt_us, host_us, offset_us = P.PING.unpack_from(payload)
            self.pings.append((seq, rtt_us, offset_us))
            self.send(P.MSG_PONG, P.PONG.pack(seq, 0, host_us, time.perf_counter_ns() // 1000))
        elif msg_type == P.MSG_STATUS:
            self.statuses.append(P.parse_kv(payload))
        elif msg_type == P.MSG_BYE:
            self.byes.append(payload.decode("utf-8", "replace"))
