"""The host's engine: finds clients, decides when to connect, runs streaming sessions.

Both the window and the command line drive this class and listen to its events; it owns
no user interface of its own.

Events passed to on_event(name, data):
    state            {"state": idle|searching|connecting|starting|streaming, ...}
    devices          {"devices": [Device, ...]}
    ffmpeg_ready     {"info": FFmpegInfo} / ffmpeg_missing {}
    log              {"level": "info"|"warn"|"error", "text": str}
    stats            {"fps", "mbit", "rtt_ms", "bitrate", "client": {...}}
plus everything StreamSession emits (connected, starting, streaming, ended, ...).
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from . import discovery
from . import protocol as P
from .discovery import Device, Scanner, link_rank, parse_address
from .displays import Display, choose_display, gpu_vendors, list_displays, test_display
from .encoder import FFmpegInfo, find_ffmpeg, probe_ffmpeg
from .i18n import tr
from .inputs import InputInjector, create_injector
from .session import SessionConfig, StreamSession
from .settings import Settings

log = logging.getLogger("deckdisplay.service")

RETRY_DELAY = 2.0


class HostService:
    def __init__(self, settings: Settings, on_event: Callable[[str, dict], None],
                 make_injector: Callable[[str, bool], InputInjector] = create_injector) -> None:
        self.settings = settings
        self._on_event = on_event
        self._make_injector = make_injector
        self._scanner = Scanner(self._devices_changed)
        self._thread: Optional[threading.Thread] = None
        self._shutdown = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()

        self.ffmpeg: Optional[FFmpegInfo] = None
        self.vendors: List[int] = []
        self.state = "idle"
        self.session: Optional[StreamSession] = None
        self.display_override: Optional[Display] = None  # e.g. the test pattern, from the command line

        self._want_stream = bool(settings["auto_connect"])
        self._direct: Optional[Tuple[str, int]] = None      # an address the user asked to connect to
        self._selected_instance = ""                         # the device picked in the window
        self._suppressed: Dict[str, float] = {}              # instance/address -> until (monotonic), 0 = until Start
        self._retry_at = 0.0
        self._displays: List[Display] = []
        self._displays_at = 0.0

    # ---- lifecycle -------------------------------------------------------------------------
    def start(self) -> None:
        self._update_probe_targets()
        self._scanner.start()
        self._thread = threading.Thread(target=self._run, name="host-service", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._shutdown.set()
        self._wake.set()
        session = self.session
        if session is not None:
            session.stop("stopped")
        self._scanner.stop()
        if self._thread is not None:
            self._thread.join(timeout=8)

    # ---- commands (any thread) ---------------------------------------------------------------
    def request_start(self, address: str = "") -> None:
        """Start (or resume) streaming; with an address, connect to exactly that client."""
        with self._lock:
            self._want_stream = True
            self._suppressed.clear()
            self._retry_at = 0.0
            target = parse_address(address)
            if target:
                self._direct = target
        self._scanner.scan_now()
        self._wake.set()

    def request_stop(self) -> None:
        """Stop streaming and stay stopped until request_start()."""
        with self._lock:
            self._want_stream = False
            self._direct = None
        session = self.session
        if session is not None:
            session.stop("stopped")
        self._wake.set()

    def select_device(self, instance: str) -> None:
        self._selected_instance = instance

    def settings_changed(self, restart_stream: bool = True) -> None:
        """Call after changing settings: applies them to discovery and to a running stream."""
        self._update_probe_targets()
        session = self.session
        if session is not None and restart_stream:
            session.update_config(self._session_config())
        self._wake.set()

    def display_changed(self) -> None:
        self._displays_at = 0.0
        session = self.session
        if session is not None:
            session.refresh_display()

    @property
    def wants_stream(self) -> bool:
        return self._want_stream

    def devices(self) -> List[Device]:
        return self._scanner.devices()

    def displays(self, refresh: bool = False) -> List[Display]:
        now = time.monotonic()
        if refresh or now - self._displays_at > 1.5:
            self._displays = list_displays()
            self._displays_at = now
        return self._displays

    def current_display(self) -> Optional[Display]:
        if self.display_override is not None:
            return self.display_override
        return choose_display(self.displays(), self.settings["display"])

    # ---- internals ----------------------------------------------------------------------------
    def _emit(self, event: str, **data) -> None:
        try:
            self._on_event(event, data)
        except Exception:  # noqa: BLE001
            log.exception("event listener failed for %s", event)

    def _log(self, text: str, level: str = "info") -> None:
        getattr(log, {"warn": "warning"}.get(level, level))(text)
        self._emit("log", level=level, text=text)

    def _set_state(self, state: str, **data) -> None:
        self.state = state
        self._emit("state", state=state, **data)

    def _devices_changed(self, devices: List[Device]) -> None:
        self._emit("devices", devices=devices)
        self._prefer_cable(devices)
        self._wake.set()

    def _prefer_cable(self, devices: List[Device]) -> None:
        """The Deck being streamed to over the network has been plugged in by cable: move the stream onto it."""
        session = self.session
        client = session.client if session is not None else None
        if client is None or not client.instance or link_rank(session.address) == 0:
            return
        for device in devices:
            if device.instance == client.instance and link_rank(device.address) == 0:
                self._log(tr("log_switch_to_cable"))
                with self._lock:
                    self._direct = (device.address, device.port)
                session.stop("stopped")
                return

    def _update_probe_targets(self) -> None:
        # The cable's address is always asked: it answers the moment a Deck is plugged in.
        targets = [(discovery.USB_LINK_ADDRESS, P.DEFAULT_PORT)]
        for key in ("manual_address", "last_address"):
            target = parse_address(self.settings[key])
            if target and target not in targets:
                targets.append(target)
        self._scanner.extra_targets = targets

    def _session_config(self) -> SessionConfig:
        s = self.settings
        return SessionConfig(
            fps=int(s["fps"]), bitrate=int(s["bitrate_mbps"]) * 1_000_000, auto_bitrate=bool(s["auto_bitrate"]),
            encoder=s["encoder"], capture=s["capture"], x264_preset=s["x264_preset"], scale=s["scale"],
            draw_cursor=bool(s["draw_cursor"]), touch_mode=s["touch_mode"], allow_input=bool(s["allow_input"]),
            preferred_pipeline=s["preferred_pipeline"], host_name=socket.gethostname(),
        )

    def _init_ffmpeg(self) -> None:
        path = find_ffmpeg(self.settings["ffmpeg_path"])
        info = probe_ffmpeg(path) if path else None
        if info is None:
            self.ffmpeg = None
            self._emit("ffmpeg_missing")
            self._log(tr("log_ffmpeg_missing"), "error")
            return
        self.ffmpeg = info
        self.vendors = gpu_vendors()
        self._emit("ffmpeg_ready", info=info)
        self._log(tr("log_ffmpeg_found") % (info.version, info.path))

    def reload_ffmpeg(self) -> None:
        self._init_ffmpeg()
        self._wake.set()

    def _is_suppressed(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            for key in keys:
                until = self._suppressed.get(key)
                if until is None:
                    continue
                if until == 0 or until > now:
                    return True
                del self._suppressed[key]
        return False

    def _suppress(self, seconds: float, *keys: str) -> None:
        """seconds == 0: until the user presses Start again."""
        with self._lock:
            for key in keys:
                if key:
                    self._suppressed[key] = time.monotonic() + seconds if seconds else 0

    def _next_target(self) -> Optional[Tuple[str, int, str]]:
        """(address, port, instance) of the client to connect to now, if any."""
        with self._lock:
            direct, self._direct = self._direct, None
            want = self._want_stream
        if direct:
            return direct[0], direct[1], ""
        if not want or time.monotonic() < self._retry_at:
            return None
        candidates = [d for d in self._scanner.devices()
                      if d.state != "busy" and not self._is_suppressed(d.instance, d.address)]
        if not candidates:
            return None
        chosen = next((d for d in candidates if d.instance and d.instance == self._selected_instance), candidates[0])
        return chosen.address, chosen.port, chosen.instance

    def _run(self) -> None:
        self._init_ffmpeg()
        while not self._shutdown.is_set():
            target = self._next_target() if self.ffmpeg is not None else None
            if target is None:
                state = "searching" if (self._want_stream and self.ffmpeg is not None) else "idle"
                if state != self.state:
                    self._set_state(state)
                self._wake.wait(0.5)
                self._wake.clear()
                continue

            address, port, instance = target
            session = StreamSession(address, port, self._session_config(), self.ffmpeg, self.current_display,
                                    self.vendors, self._make_injector, self._session_event,
                                    status_text=lambda key: tr("status_" + key))
            self.session = session
            self._scanner.interval = 5.0
            self._set_state("connecting", address=address)
            reason = session.run()
            self.session = None
            self._scanner.interval = 1.5
            self._after_session(reason, address, instance or (session.client.instance if session.client else ""))
            self._scanner.scan_now()

    def _after_session(self, reason: str, address: str, instance: str) -> None:
        if reason == "stopped":
            pass  # request_stop() already cleared _want_stream; shutdown needs nothing
        elif reason == "client_disconnect":
            # The person at the Deck chose "Disconnect": stay away until Start is pressed
            # here or the client is restarted (which gives it a new instance id).
            self._suppress(0, instance or address)
        elif reason == "client_quit":
            self._suppress(3.0, instance, address)
        elif reason == "busy":
            self._suppress(5.0, instance, address)
        elif reason == "protocol":
            self._suppress(0, instance or address)
        else:  # lost, connect_failed: try again shortly
            self._retry_at = time.monotonic() + RETRY_DELAY

    def _session_event(self, event: str, data: dict) -> None:
        if event == "connected":
            client = data["client"]
            self.settings.set("last_address", "%s:%d" % (client.address, self.session.port if self.session else P.DEFAULT_PORT))
            self._update_probe_targets()
            self._log(tr("log_connected") % (client.name or client.address, client.model or "?",
                                             client.width, client.height, client.refresh))
        elif event == "starting":
            self._set_state("starting", pipeline=data["pipeline"])
        elif event == "streaming":
            self.settings.set("preferred_pipeline", data["pipeline_key"])
            self._set_state("streaming", **data)
            self._log(tr("log_streaming") % (data["width"], data["height"], data["fps"],
                                             data["bitrate"] / 1e6, data["pipeline"]))
        elif event == "pipeline_failed":
            self._log(tr("log_pipeline_failed") % (data["pipeline"], data.get("detail") or data.get("cause", "")), "warn")
        elif event == "capture_restart":
            self._log(tr("log_capture_restart") % (data.get("detail") or ""), "warn")
        elif event == "no_capture":
            self._log(tr("log_no_capture"), "error")
        elif event == "bitrate_reduced":
            self._log(tr("log_bitrate_reduced") % (data["bitrate"] / 1e6), "warn")
        elif event == "ffmpeg":
            self._log("ffmpeg: " + data["line"], "warn")
        elif event == "ended":
            reason, detail = data["reason"], data.get("detail") or ""
            text = tr("end_" + reason)
            if detail and reason in ("lost", "connect_failed", "protocol"):
                text += " (%s)" % detail
            self._log(text, "info" if reason in ("stopped", "client_quit", "client_disconnect") else "warn")
        self._emit(event, **data)


def make_test_display(width: int = 1280, height: int = 800, refresh: int = 60) -> Display:
    return test_display(width, height, refresh)
