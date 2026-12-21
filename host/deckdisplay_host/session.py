"""One streaming session: connect to a client, push video to it, act on its input.

Threads: the caller's thread supervises (starts/restarts the encoder, pings, statistics),
one thread reads the socket, and the encoder's reader thread sends the video frames.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Sequence

from . import __version__
from . import protocol as P
from .displays import Display
from .encoder import EncoderProcess, FFmpegInfo, Pipeline, PipelinePlan, StreamParams, build_pipelines, fit_size
from .flv import VideoConfig
from .inputs import InputInjector

log = logging.getLogger("deckdisplay.session")

CONNECT_TIMEOUT = 4.0
HELLO_TIMEOUT = 5.0
LINK_TIMEOUT = 8.0          # no data from the client for this long: the link is dead
GDI_STALL_TIMEOUT = 6.0     # GDI produces frames even when nothing changes
FIRST_FRAME_TIMEOUT = 12.0  # a pipeline that shows nothing for this long is given up on
MIN_BITRATE = 2_000_000
MAX_DIMENSION = 4096


def clock_us() -> int:
    """Monotonic microseconds. perf_counter is used because time.monotonic() only ticks
    every ~16 ms on Windows before Python 3.13."""
    return time.perf_counter_ns() // 1000


@dataclass
class SessionConfig:
    fps: int = 0                    # 0: match the client's and the display's refresh rate
    bitrate: int = 20_000_000
    auto_bitrate: bool = True
    encoder: str = "auto"
    capture: str = "auto"
    x264_preset: str = "superfast"
    scale: str = "fit"              # fit: shrink to the client's screen; native: send as is
    draw_cursor: bool = True
    touch_mode: str = "touch"       # touch | mouse | off
    allow_input: bool = True        # mouse and keyboard from the client
    preferred_pipeline: str = ""    # Pipeline.key that worked last time
    host_name: str = ""
    avoid_virtual_gdi: bool = False


@dataclass
class ClientInfo:
    address: str
    name: str = ""
    version: str = ""
    instance: str = ""
    model: str = ""
    width: int = 1280
    height: int = 800
    refresh: int = 60
    decoder: str = ""
    link: str = ""          # what the client says it is connected over: usb | wifi | ethernet | local

    @property
    def link_kind(self) -> str:
        """usb | wifi | ethernet | local | network (an older client does not say: then by its address)."""
        if self.link in ("usb", "wifi", "ethernet", "local"):
            return self.link
        from .discovery import is_usb_address
        return "usb" if is_usb_address(self.address) else "network"


class BitrateControl:
    """One sample per stats interval. FFmpeg needs a restart for each change."""

    def __init__(self) -> None:
        self.congested = self.healthy = 0

    def observe(self, rate: int, cap: int, blocked: float, throughput: float) -> int:
        self.congested = self.congested + 1 if blocked > 0.5 else 0
        # A quiet desktop provides no evidence of spare link capacity.
        if rate < cap and blocked < 0.1 and throughput >= rate * 0.75:
            self.healthy += 1
        else:
            self.healthy = 0
        if self.congested >= 3 and rate > MIN_BITRATE:
            self.congested = 0
            return max(MIN_BITRATE, int(rate * 0.6))
        if self.healthy >= 30:
            self.healthy = 0
            return min(cap, int(rate * 1.25))
        return rate


class _Stale(Exception):
    """Raised inside an old encoder's reader thread once a newer encoder has taken over."""


class StreamSession:
    def __init__(self, address: str, port: int, config: SessionConfig, ffmpeg: FFmpegInfo,
                 get_display: Callable[[], Optional[Display]], vendors: Sequence[int],
                 make_injector: Callable[[str, bool], InputInjector],
                 emit: Callable[[str, dict], None], status_text: Optional[Callable[[str], str]] = None,
                 prepare_display: Optional[Callable[[], None]] = None) -> None:
        self.address = address
        self.port = port
        self.client: Optional[ClientInfo] = None
        self.injector: Optional[InputInjector] = None
        self._config = config
        self._ffmpeg = ffmpeg
        self._get_display = get_display
        self._prepare_display = prepare_display
        self._vendors = list(vendors)
        self._make_injector = make_injector
        self._emit_cb = emit
        self._status_text = status_text or (lambda key: key)

        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._input_lock = threading.Lock()
        self._input_enabled = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._display_check = threading.Event()
        self._end_reason = ""
        self._end_detail = ""
        self._reader = P.MessageReader()
        self._last_rx = 0.0

        self._generation = 0
        self._pipeline: Optional[Pipeline] = None
        self._restart: Optional[str] = None     # "config" | "keyframe" | "bitrate" | "memory"
        self.encoder_pid: Optional[int] = None  # the ffmpeg process that is running right now
        self._encoder: Optional[EncoderProcess] = None
        self.supervisor_tick: Optional[float] = None
        self._encoder_started = 0.0
        self._next_idr = 0.0
        self._bitrate = config.bitrate
        self._frame_index = 0
        self._sent_frames = 0
        self._sent_bytes = 0
        self._send_busy = 0.0

        self._ping_seq = 0
        self._rtt_samples: List[tuple] = []     # (rtt_us, offset_us) of the recent pings
        self._rtt_us = 0
        self._offset_us = 0
        self._client_stats: Dict[str, str] = {}

    # ---- public --------------------------------------------------------------------------
    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    @property
    def capture_pid(self) -> Optional[int]:
        encoder = self._encoder
        return encoder.capture_pid if encoder is not None else None

    def stop(self, reason: str = "stopped") -> None:
        """Ends the session (callable from any thread)."""
        self._end(reason, "")

    def abort_capture(self) -> None:
        self.stop()
        encoder = self._encoder
        if encoder is not None:
            encoder.terminate()

    def update_config(self, config: SessionConfig) -> None:
        """Applies changed settings to the running stream by restarting the encoder."""
        old = self._config
        self._config = config
        self._bitrate = config.bitrate
        if (old.touch_mode, old.allow_input) != (config.touch_mode, config.allow_input):
            self._replace_injector()
        self._restart = "config"
        self._wake.set()

    def request_display_check(self) -> None:
        self._display_check.set()
        self._wake.set()

    def refresh_display(self) -> None:
        """The display selection changed: re-evaluate what to capture."""
        self._restart = "config"
        self._wake.set()

    def restart_encoder(self) -> None:
        """Replaces the running ffmpeg with a fresh one (it has grown beyond what is normal)."""
        self._restart = self._restart or "memory"
        self._wake.set()

    def run(self) -> str:
        """Connects, streams until something ends the session, and returns the reason:
        stopped | client_quit | client_disconnect | busy | protocol | lost | connect_failed."""
        self._emit("connecting", address=self.address, port=self.port)
        try:
            if not self._connect() or self._stop.is_set():
                return self._finish()
            self._emit("connected", client=self.client)
            reader = threading.Thread(target=self._read_loop, name="session-reader", daemon=True)
            reader.start()
            if self._prepare_display is not None and not self._stop.is_set():
                self._prepare_connected_display()
            if not self._stop.is_set():
                self._replace_injector()
                self._supervise()
        except Exception as exc:  # noqa: BLE001 - report instead of dying silently in a thread
            log.exception("session failed")
            self._end("lost", "internal error: %s" % exc)
        return self._finish()

    def _ping(self) -> bool:
        self._ping_seq += 1
        return self._send_or_end(P.pack_ping(self._ping_seq, self._rtt_us, clock_us(), self._offset_us))

    def _prepare_connected_display(self) -> None:
        # A first Parsec startup can take longer than the Deck's idle timeout.
        # Keep setup synchronous so no late plug can race the next connection.
        ready = threading.Event()

        def keep_alive():
            while not ready.wait(1.0) and not self._stop.is_set():
                if not self._ping():
                    break

        heartbeat = threading.Thread(target=keep_alive, name="setup-ping", daemon=True)
        heartbeat.start()
        try:
            self._prepare_display()
        finally:
            ready.set()
            heartbeat.join(timeout=LINK_TIMEOUT)

    # ---- plumbing ---------------------------------------------------------------------------
    def _emit(self, event: str, **data) -> None:
        try:
            self._emit_cb(event, data)
        except Exception:  # noqa: BLE001 - a broken listener must not break streaming
            log.exception("event listener failed for %s", event)

    def _end(self, reason: str, detail: str) -> None:
        if not self._end_reason:
            self._end_reason, self._end_detail = reason, detail
        self._stop.set()
        self._wake.set()

    def _finish(self) -> str:
        reason = self._end_reason or "lost"
        sock, self._sock = self._sock, None
        with self._input_lock:
            self._input_enabled = False
            if self.injector is not None:
                try:
                    self.injector.close()
                except Exception:  # noqa: BLE001
                    log.exception("closing the input injector failed")
        if sock is not None:
            if reason == "stopped" and self.client is not None:
                try:
                    sock.settimeout(1.0)
                    with self._send_lock:
                        sock.sendall(P.pack_message(P.MSG_BYE, b"stopped"))
                except OSError:
                    pass
            # shutdown() first: close() alone neither wakes the reader thread blocked in
            # recv() nor tells the client that the connection is over.
            for finish in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                try:
                    finish()
                except OSError:
                    pass
        self._emit("ended", reason=reason, detail=self._end_detail, client=self.client)
        return reason

    def _send(self, data: bytes) -> None:
        sock = self._sock
        if sock is None:
            raise ConnectionAbortedError("session closed")
        with self._send_lock:
            started = time.perf_counter()
            sock.sendall(data)
            self._send_busy += time.perf_counter() - started

    def _send_or_end(self, data: bytes) -> bool:
        try:
            self._send(data)
            return True
        except OSError as exc:
            self._end("lost", "send failed: %s" % exc)
            return False

    def _status(self, state: str, text_key: str = "") -> None:
        # A restart keeps the TCP connection open. Stop dispatching input and
        # release held contacts even if the client misses the status transition.
        if state != "streaming":
            with self._input_lock:
                if self._input_enabled:
                    self._input_enabled = False
                    if self.injector is not None:
                        self.injector.release_all()
        text = self._status_text(text_key) if text_key else ""
        self._send_or_end(P.pack_message(P.MSG_STATUS, P.pack_kv({"state": state, "text": text})))

    def _replace_injector(self) -> None:
        with self._input_lock:
            self._input_enabled = False
            old = self.injector
            self.injector = self._make_injector(self._config.touch_mode, self._config.allow_input)
            if old is not None:
                self.injector._rect = old._rect  # keep aiming at the display that is being streamed
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    log.exception("closing the input injector failed")

    # ---- connecting ---------------------------------------------------------------------------
    def _connect(self) -> bool:
        if self._stop.is_set():
            return False
        try:
            sock = socket.create_connection((self.address, self.port), timeout=CONNECT_TIMEOUT)
        except OSError as exc:
            self._end("connect_failed", str(exc))
            return False
        self._sock = sock
        if self._stop.is_set():
            return False
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # A modest send buffer makes a slow link push back on the encoder quickly instead
        # of hiding seconds of stale video inside the kernel.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
        sock.settimeout(HELLO_TIMEOUT)
        hello = P.pack_kv({"proto": P.PROTO_VERSION, "role": "host", "version": __version__,
                           "name": self._config.host_name or socket.gethostname()})
        try:
            sock.sendall(P.pack_message(P.MSG_HELLO, hello))
            deadline = time.monotonic() + HELLO_TIMEOUT
            while not self._stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                # A peer may accept TCP but never send its greeting. A short
                # receive timeout lets Stop cancel without waiting for HELLO_TIMEOUT.
                sock.settimeout(min(0.25, remaining))
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    self._end("lost", "the client closed the connection during the greeting")
                    return False
                for msg_type, _flags, payload in self._reader.feed(data):
                    if msg_type == P.MSG_BYE:
                        self._end(self._bye_reason(payload), payload.decode("utf-8", "replace"))
                        return False
                    if msg_type == P.MSG_HELLO:
                        return self._accept_hello(payload, sock)
            self._end("lost", "no greeting from the client")
        except P.ProtocolError as exc:
            self._end("protocol", str(exc))
        except OSError as exc:
            self._end("lost", str(exc))
        return False

    def _accept_hello(self, payload: bytes, sock: socket.socket) -> bool:
        fields = P.parse_kv(payload)

        def number(key: str, default: int) -> int:
            try:
                return int(fields.get(key, default))
            except ValueError:
                return default

        if fields.get("role") != "client":
            self._end("protocol", "expected a client greeting")
            return False
        if number("proto", 0) != P.PROTO_VERSION:
            try:
                sock.sendall(P.pack_message(P.MSG_BYE, b"protocol"))
            except OSError:
                pass
            self._end("protocol", "the client speaks protocol %s, this program speaks %d - update both to the "
                      "same version" % (fields.get("proto", "?"), P.PROTO_VERSION))
            return False
        self.client = ClientInfo(address=self.address, name=fields.get("name", ""), version=fields.get("version", ""),
                                 instance=fields.get("instance", ""), model=fields.get("model", ""),
                                 width=number("width", 1280), height=number("height", 800),
                                 refresh=number("refresh", 60), decoder=fields.get("decoder", ""),
                                 link=fields.get("link", ""))
        sock.settimeout(LINK_TIMEOUT)
        self._last_rx = time.monotonic()
        return True

    @staticmethod
    def _bye_reason(payload: bytes) -> str:
        text = payload.decode("utf-8", "replace").strip()
        return {"quit": "client_quit", "user": "client_disconnect", "busy": "busy", "protocol": "protocol"}.get(text, "lost")

    # ---- socket reader thread --------------------------------------------------------------------
    def _read_loop(self) -> None:
        sock = self._sock
        try:
            while not self._stop.is_set() and sock is not None:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    self._end("lost", "the client stopped responding")
                    return
                except OSError as exc:
                    self._end("lost", str(exc))
                    return
                if not data:
                    self._end("lost", "the client closed the connection")
                    return
                self._last_rx = time.monotonic()
                for msg_type, _flags, payload in self._reader.feed(data):
                    self._handle(msg_type, payload)
        except P.ProtocolError as exc:
            self._end("protocol", str(exc))
        except Exception as exc:  # noqa: BLE001
            log.exception("reader thread failed")
            self._end("lost", "internal error: %s" % exc)

    def _handle(self, msg_type: int, payload: bytes) -> None:
        if msg_type == P.MSG_INPUT:
            with self._input_lock:
                if self._input_enabled and self.injector is not None and not self._stop.is_set():
                    self.injector.handle(P.parse_input(payload))
        elif msg_type == P.MSG_PONG and len(payload) >= P.PONG.size:
            _seq, _reserved, host_time, client_time = P.PONG.unpack_from(payload)
            rtt = clock_us() - host_time
            if 0 <= rtt < 10_000_000:
                self._rtt_samples.append((rtt, client_time - (host_time + rtt // 2)))
                del self._rtt_samples[:-10]
                # The quickest of the recent round trips gives the best clock offset estimate.
                _, self._offset_us = min(self._rtt_samples)
                # The UI and peak history need the actual latest measurement.
                self._rtt_us = rtt
        elif msg_type == P.MSG_STATS:
            self._client_stats = P.parse_kv(payload)
        elif msg_type == P.MSG_REQUEST_IDR:
            # The first keyframe itself may have failed. Rate-limit repeated
            # requests relative to the last accepted one, not encoder startup.
            now = time.monotonic()
            if self._frame_index and not self._restart and now >= self._next_idr:
                self._next_idr = now + 1.5
                self._restart = "keyframe"
                self._wake.set()
        elif msg_type == P.MSG_BYE:
            self._end(self._bye_reason(payload), payload.decode("utf-8", "replace"))

    # ---- video ---------------------------------------------------------------------------------
    def _params_for(self, display: Display) -> StreamParams:
        cfg, client = self._config, self.client
        fps = cfg.fps or min(client.refresh or 60, display.refresh or 60)
        # 60 at most: faster streams only add load on the graphics driver, and the virtual
        # display runs at 60 Hz anyway.
        fps = max(10, min(60, fps))
        if cfg.scale == "native":
            width, height = display.width & ~1, display.height & ~1
        else:
            width, height = fit_size(display.width, display.height, client.width, client.height)
        if width > MAX_DIMENSION or height > MAX_DIMENSION:
            width, height = fit_size(width, height, MAX_DIMENSION, MAX_DIMENSION)
        return StreamParams(fps=fps, bitrate=self._bitrate, width=width, height=height, encoder=cfg.encoder,
                            capture=cfg.capture, x264_preset=cfg.x264_preset, draw_cursor=cfg.draw_cursor,
                            avoid_virtual_gdi=cfg.avoid_virtual_gdi)

    def _on_item(self, generation: int, item) -> None:
        """Runs on the encoder's reader thread: forwards a config or a frame to the client."""
        pipeline = self._pipeline
        if generation != self._generation or self._stop.is_set() or pipeline is None:
            raise _Stale()
        if isinstance(item, VideoConfig):
            data = P.pack_video_config(pipeline.width, pipeline.height, pipeline.fps, pipeline.bitrate // 1000,
                                       item.extradata, pipeline.encoder_label)
        else:
            data = P.pack_video_frame(self._frame_index, item.timestamp_ms, clock_us(), item.data, item.keyframe)
            self._frame_index += 1
        sock = self._sock
        if sock is None:
            raise _Stale()
        with self._send_lock:
            if generation != self._generation:
                raise _Stale()
            if not isinstance(item, VideoConfig) and self._frame_index == 1:
                with self._input_lock:
                    if generation != self._generation or self._stop.is_set():
                        raise _Stale()
                    self._input_enabled = True
            started = time.perf_counter()
            sock.sendall(data)
            self._send_busy += time.perf_counter() - started
        if not isinstance(item, VideoConfig):
            self._sent_frames += 1
            self._sent_bytes += len(data)

    def _supervise(self) -> None:
        plan: Optional[PipelinePlan] = None
        plan_signature = None
        encoder: Optional[EncoderProcess] = None
        got_frame = False
        observed_frames, last_progress = 0, 0.0
        virtual = False
        runtime_failures = 0
        next_start = 0.0
        next_ping = 0.0
        next_tick = time.monotonic() + 1.0
        next_display_check = time.monotonic() + 2.0
        control = BitrateControl()
        last_frames, last_bytes, last_busy = 0, 0, 0.0

        try:
            while not self._stop.is_set():
                now = time.monotonic()

                self.supervisor_tick = now
                if encoder is None and now >= next_start:
                    display = self._get_display()
                    if self._stop.is_set():
                        break
                    if display is None:
                        self._status("error", "no_display")
                        next_start = now + 2.0
                    else:
                        virtual = display.virtual
                        params = self._params_for(display)
                        signature = self._signature(display, params)
                        if plan is None or signature != plan_signature:
                            plan = PipelinePlan(build_pipelines(display, params, self._ffmpeg, self._vendors),
                                                self._config.preferred_pipeline)
                            plan_signature = signature
                        pipeline = plan.next()
                        if pipeline is None:
                            if virtual and params.avoid_virtual_gdi:
                                self._end("capture_stalled", "virtual Windows Graphics Capture unavailable")
                                self._emit("virtual_capture_stalled", detail=self._end_detail)
                                break
                            # Everything failed (locked screen, secure desktop, ...): tell the
                            # client, wait, and start over from the top of the list.
                            self._emit("no_capture")
                            self._status("error", "capture_failed")
                            plan = None
                            next_start = now + 3.0
                        else:
                            with self._input_lock:
                                self.injector.set_target(display.x, display.y, display.width, display.height)
                            self._generation += 1
                            self._pipeline = pipeline
                            self._frame_index = 0
                            generation = self._generation
                            encoder = EncoderProcess(self._ffmpeg.path, pipeline,
                                                     lambda item, g=generation: self._on_item(g, item),
                                                     on_log=self._on_ffmpeg_log, on_exit=self._wake.set)
                            got_frame = False
                            observed_frames, last_progress = 0, now
                            self._encoder_started = now
                            self._restart = None
                            self._emit("starting", pipeline=pipeline.label, display=display)
                            self._status("starting", "starting")
                            try:
                                self._encoder = encoder
                                if self._stop.is_set():
                                    break
                                encoder.start()
                            except OSError as exc:
                                self._emit("pipeline_failed", pipeline=pipeline.label, cause="unknown", detail=str(exc))
                                plan.fail(pipeline, str(exc))
                                encoder = None

                self.encoder_pid = encoder.pid if encoder is not None else None
                if encoder is not None:
                    pipeline = encoder.pipeline
                    if encoder.frames != observed_frames:
                        observed_frames, last_progress = encoder.frames, now
                    if not got_frame and encoder.frames > 0:
                        got_frame = True
                        self._config.preferred_pipeline = pipeline.key
                        self._emit("streaming", pipeline=pipeline.label, pipeline_key=pipeline.key,
                                   encoder=pipeline.encoder_label, width=pipeline.width, height=pipeline.height,
                                   fps=pipeline.fps, bitrate=pipeline.bitrate)
                    if virtual and pipeline.capture == "gdigrab" and not self._stop.is_set():
                        code = encoder.capture_returncode
                        if code:
                            self._end("capture_stalled", "virtual GDI reader exited with code %s" % code)
                            self._emit("virtual_capture_stalled", detail=self._end_detail, gdi=True)
                            break
                    if not encoder.alive:
                        ran_for = now - self._encoder_started
                        encoder.stop()
                        tail, error = encoder.stderr_tail, encoder.error
                        encoder = None
                        self._generation += 1
                        if self._stop.is_set():
                            break
                        if isinstance(error, OSError):
                            self._end("lost", "send failed: %s" % error)
                            break
                        if virtual and self._config.avoid_virtual_gdi:
                            self._end("capture_stalled", "virtual Windows Graphics Capture exited")
                            self._emit("virtual_capture_stalled", detail=self._end_detail)
                            break
                        if got_frame and ran_for > 5.0 and runtime_failures < 3:
                            # It worked and then stopped (resolution change, UAC prompt, ...):
                            # the same pipeline deserves another go.
                            runtime_failures += 1
                            self._emit("capture_restart", detail=_last_error_line(tail))
                            next_start = now + 0.5
                        else:
                            cause = plan.fail(pipeline, tail) if plan else "unknown"
                            runtime_failures = 0
                            self._emit("pipeline_failed", pipeline=pipeline.label, cause=cause,
                                       detail=_last_error_line(tail))
                            next_start = now
                        self._status("starting", "restarting")
                    elif (pipeline.capture == "gdigrab" and (virtual or not self._restart)
                          and (got_frame or virtual)
                          and now - last_progress > (GDI_STALL_TIMEOUT if got_frame else FIRST_FRAME_TIMEOUT)):
                        # WGC can legitimately go quiet on a static desktop. GDI
                        # cannot. Do not reopen an unresponsive virtual output.
                        if virtual:
                            self._end("capture_stalled", "virtual GDI frame timeout")
                            self._emit("virtual_capture_stalled", detail=self._end_detail, gdi=True)
                            break
                        self._generation += 1
                        encoder.stop()
                        encoder = None
                        self._emit("capture_restart", detail="GDI stopped producing frames")
                        next_start = now + 0.5
                        self._status("starting", "restarting")
                    elif not got_frame and now - self._encoder_started > FIRST_FRAME_TIMEOUT:
                        tail = encoder.stderr_tail
                        encoder.stop()
                        encoder = None
                        self._generation += 1
                        if plan:
                            plan.fail(pipeline, "")
                        self._emit("pipeline_failed", pipeline=pipeline.label, cause="timeout",
                                   detail=_last_error_line(tail) or "no picture within %d s" % FIRST_FRAME_TIMEOUT)
                        next_start = now
                    elif self._restart:
                        reason, self._restart = self._restart, None
                        encoder.stop()
                        encoder = None
                        self._generation += 1
                        if reason not in ("keyframe", "memory"):
                            plan = None
                        next_start = now
                        self._status("starting", "restarting")
                    elif got_frame and now - self._encoder_started > 30.0:
                        runtime_failures = 0

                if now >= next_ping:
                    next_ping = now + 1.0
                    if not self._ping():
                        break
                if now - self._last_rx > LINK_TIMEOUT:
                    self._end("lost", "the client stopped responding")
                    break

                # The isolated GDI reader validates the source monitor every
                # second. Don't probe unrelated adapters during fullscreen changes.
                explicit = self._display_check.is_set()
                if explicit or now >= next_display_check:
                    self._display_check.clear()
                    next_display_check = now + 2.0
                    if (encoder is not None and got_frame and plan_signature is not None
                            and (explicit or not virtual or pipeline.gdi is None)):
                        display = self._get_display()
                        if display is not None and self._signature(display, self._params_for(display)) != plan_signature:
                            self._restart = self._restart or "config"

                if now >= next_tick:
                    elapsed = 1.0 + (now - next_tick)
                    next_tick = now + 1.0
                    frames, sent, busy = self._sent_frames, self._sent_bytes, self._send_busy
                    blocked = (busy - last_busy) / elapsed
                    self._emit("stats", fps=(frames - last_frames) / elapsed,
                               mbit=(sent - last_bytes) * 8 / 1e6 / elapsed, rtt_ms=self._rtt_us / 1000.0,
                               bitrate=self._bitrate, blocked=blocked, client=dict(self._client_stats))
                    throughput = (sent - last_bytes) * 8 / elapsed
                    last_frames, last_bytes, last_busy = frames, sent, busy
                    if self._config.auto_bitrate and encoder is not None and got_frame and not self._restart:
                        previous = self._bitrate
                        target = control.observe(previous, self._config.bitrate, blocked, throughput)
                        if target != previous:
                            self._bitrate = target
                            self._restart = "bitrate"
                            self._emit("bitrate_reduced" if target < previous else "bitrate_raised", bitrate=target)
                    else:
                        control = BitrateControl()

                self._wake.wait(0.2 if encoder is not None and got_frame else 0.05)
                self._wake.clear()
        finally:
            self._generation += 1
            self.encoder_pid = None
            if encoder is not None:
                encoder.stop()
            self._encoder = None
            self.supervisor_tick = None

    @staticmethod
    def _signature(display: Display, params: StreamParams) -> tuple:
        return (display.kind, display.device, display.virtual, display.vendor_id,
                display.x, display.y, display.width, display.height,
                display.adapter_index, display.output_index, display.hmonitor, params.fps, params.bitrate,
                params.width, params.height, params.encoder, params.capture, params.x264_preset, params.draw_cursor)

    def _on_ffmpeg_log(self, line: str) -> None:
        if line.startswith("GDI stall:"):
            log.warning("%s", line)
            return
        lowered = line.lower()
        if any(word in lowered for word in ("error", "fail", "cannot", "could not", "denied", "invalid", "unable")):
            self._emit("ffmpeg", line=line)
        else:
            log.debug("ffmpeg: %s", line)


def _last_error_line(stderr: str) -> str:
    """The most telling line of ffmpeg's output for a one-line error message."""
    words = ("error", "fail", "cannot", "could not", "denied", "invalid", "unable", "not supported", "no such")
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if any(word in line.lower() for word in words):
            return line[:300]
    return lines[-1][:300] if lines else ""


def copy_config(config: SessionConfig, **changes) -> SessionConfig:
    return replace(config, **changes)
