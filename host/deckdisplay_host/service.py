"""The host's engine: finds clients, decides when to connect, runs streaming sessions.

Both the window and the command line drive this class and listen to its events; it owns
no user interface of its own.

Events passed to on_event(name, data):
    state            {"state": idle|searching|connecting|starting|streaming, "link_mode": ..., ...}
                     while streaming also "link": usb|wifi|ethernet|network and "address"
    devices          {"devices": [Device, ...]}  (every Deck that answers, whatever the link mode)
    ffmpeg_ready     {"info": FFmpegInfo} / ffmpeg_missing {}
    log              {"level": "info"|"warn"|"error", "text": str}
    stats            {"fps", "mbit", "rtt_ms", "bitrate", "client": {...}}
plus everything StreamSession emits (connected, starting, streaming, ended, ...).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
import logging
from queue import SimpleQueue
import socket
import threading
import time
import weakref
from typing import Callable, Dict, List, Optional, Tuple

from . import discovery
from . import protocol as P
from .discovery import LINK_MODES, Device, Scanner, is_usb_address, link_allowed, parse_address
from .displays import VENDOR_AMD, Display, choose_display, gpu_vendors, list_displays, test_display
from .encoder import FFmpegInfo, find_ffmpeg, probe_ffmpeg
from .i18n import tr
from .inputs import InputInjector, create_injector
from .resources import ResourceMonitor, flush_logs
from .session import SessionConfig, StreamSession
from .settings import Settings
from . import parsecvdd

log = logging.getLogger("deckdisplay.service")

DISPLAY_TIMEOUT = 5.0          # shorter than the capture supervisor watchdog
RETRY_DELAY = 2.0
VD_MODE = (1280, 800, 60)       # the Steam Deck's own screen
VD_LINGER = 20.0                # keep the virtual display this long after a stream ends (short drops move no windows)
VD_RETRY = 60.0                 # after a failure to plug it in, try again at most this often


class _DisplayUnavailable(Exception):
    """The host cannot safely start or continue capture in this process."""


def _display_worker(tasks: SimpleQueue) -> None:
    # One daemon handles Windows queries in order. Never let a late call
    # change the host's screen cache or start another capture.
    while True:
        task = tasks.get()
        if task is None:
            return
        future, operation = task
        try:
            future.set_result(operation())
        except Exception as exc:
            future.set_exception(exc)
        finally:
            del future, operation, task


class HostService:
    def __init__(self, settings: Settings, on_event: Callable[[str, dict], None],
                 make_injector: Callable[[str, bool], InputInjector] = create_injector) -> None:
        self.settings = settings
        self.ui_heartbeat: Optional[float] = None  # headless sessions have no GUI
        # A hard reset can leave no crash report. Avoid restarting the driver
        # or silently mirroring the primary screen on the next GUI launch.
        self.recovered = settings["virtual_session_open"] and not settings.readonly
        if self.recovered:
            for key in ("auto_connect", "start_minimized", "virtual_display"):
                settings.set(key, False, save=False)
            settings.set("capture_guard", True, save=False)
            settings.set("display", "", save=False)
            settings.set("virtual_session_open", False)
            log.warning("Unclean exit with virtual display active; automatic connection disabled")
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

        self._want_stream = bool(settings["auto_connect"] and not settings["capture_guard"])
        self._connection_revision = 0  # invalidates a target chosen before a newer command
        self._direct: Optional[Tuple[str, int]] = None      # an address to connect to next
        self._direct_by_user = False                         # ... typed in by the user (then the link mode is not applied)
        self._manual_session = False
        self._selected_instance = ""                         # the device picked in the window
        self._suppressed: Dict[str, float] = {}              # instance/address -> until (monotonic), 0 = until Start
        self._retry_at = 0.0
        self._displays: List[Display] = []
        self._displays_at = 0.0
        self._snapshot_only = False
        self._refresh_requested = threading.Event()
        self._display_tasks: Optional[SimpleQueue] = None
        self._display_failed = False
        self._preparing_virtual = False
        self._stream_stats: Dict[str, float] = {}           # the newest "stats" of the running stream
        self._stream_label = ""
        self._history = deque(maxlen=60)
        self._vd: Optional[parsecvdd.VirtualDisplay] = None
        self._vd_idle_since: Optional[float] = None
        self._vd_next_try = 0.0
        self._vd_device = ""
        self.make_virtual_display: Callable[[], parsecvdd.VirtualDisplay] = parsecvdd.IsolatedDisplay
        self.virtual_display_available: Callable[[], bool] = parsecvdd.driver_installed
        self.monitor = ResourceMonitor(self._encoder_pid, self._stream_text, self._encoder_outgrew,
                                       lambda text: self._log(text, "warn"), self._wants_awake,
                                       capture_pid=self._capture_pid)

    # ---- lifecycle -------------------------------------------------------------------------
    def start(self) -> None:
        self._update_probe_targets()
        self._scanner.start()
        self._thread = threading.Thread(target=self._run, name="host-service", daemon=True)
        self._thread.start()
        self.monitor.start()

    def end_windows_session(self) -> None:
        """Windows confirmed logoff. Stop capture without changing the user's startup preferences."""
        with self._lock:
            self._shutdown.set()
            session = self.session
        self.request_stop()
        if session is not None:
            session.abort_capture()
        # Do not keep Windows waiting on a slow disk or device.
        cleanup = threading.Thread(target=self._unplug_virtual_display, name="logoff-cleanup", daemon=True)
        cleanup.start()
        cleanup.join(timeout=1.5)

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown.set()
            session = self.session
        self._wake.set()
        if session is not None:
            session.stop("stopped")
        self._scanner.stop()
        if self._thread is not None:
            self._thread.join(timeout=8)
        self._unplug_virtual_display()
        self.monitor.stop()
        if self._display_tasks is not None:
            self._display_cleanup()

    # ---- commands (any thread) ---------------------------------------------------------------
    def request_start(self, address: str = "") -> None:
        """Start (or resume) streaming; with an address, connect to exactly that client."""
        if self._display_failed:
            if self.settings["auto_connect"] and not self.settings.readonly:
                self.settings.set("auto_connect", False)
            self._emit("display_stalled")
            return
        if self.settings["capture_guard"]:
            self._emit("capture_stalled")
            return
        target = parse_address(address)
        with self._lock:
            if target or not self._want_stream:
                self._connection_revision += 1
            self._want_stream = True
            self._suppressed.clear()
            self._retry_at = 0.0
            if target:
                self._direct, self._direct_by_user = target, True
        self._scanner.scan_now()
        self._wake.set()

    def request_stop(self) -> None:
        """Stop streaming and stay stopped until request_start()."""
        with self._lock:
            self._connection_revision += 1
            self._want_stream = False
            self._direct, self._direct_by_user = None, False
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
        self._follow_link_mode()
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
        """Every Deck that answers, at its best address (see Device.addresses for all of them)."""
        return self._scanner.known()

    @property
    def link_mode(self) -> str:
        mode = self.settings["link_mode"]
        return mode if mode in LINK_MODES else "auto"

    def link_of_session(self) -> str:
        """How the Deck being streamed to is connected: usb | wifi | ethernet | network | local ("" if none)."""
        session = self.session
        if session is None:
            return ""
        return session.client.link_kind if session.client else ("usb" if is_usb_address(session.address) else "network")

    @property
    def display_failed(self) -> bool:
        return self._display_failed

    def _display_call(self, name, operation):
        """Only the service thread submits work. The GUI only reads snapshots."""
        if self._display_failed or self._shutdown.is_set():
            raise _DisplayUnavailable()
        if self._display_tasks is None:
            tasks = self._display_tasks = SimpleQueue()
            self._display_cleanup = weakref.finalize(self, tasks.put, None)
            threading.Thread(target=_display_worker, args=(tasks,), name="screen-query", daemon=True).start()
        reply = Future()
        self._display_tasks.put((reply, operation))
        try:
            result = reply.result(timeout=DISPLAY_TIMEOUT)
        except FutureTimeout:
            reason = "timed out"
        except Exception:
            log.exception("Windows display operation failed: %s", name)
            reason = "failed"
        else:
            if self._shutdown.is_set():
                raise _DisplayUnavailable()
            return result
        # A native call can still be running. Do not retry it, queue more
        # operations or fall back to streaming the primary display.
        if self._shutdown.is_set():
            raise _DisplayUnavailable()
        self._display_failed = True
        self._safety_stop("display operation %s: %s" % (reason, name), "display_stalled")
        raise _DisplayUnavailable()

    def displays(self, refresh: bool = False) -> List[Display]:
        now = time.monotonic()
        if refresh or self._snapshot_only or now - self._displays_at > 1.5:
            capture, encoder = self.settings["capture"], self.settings["encoder"]
            saved = self.settings["display"]
            software = (capture, encoder) == ("gdigrab", "x264") or (
                (self._vd is not None or self._preparing_virtual)
                and (not saved or saved.upper().startswith("PSCCDD")) and VENDOR_AMD in self.vendors
                and capture in ("auto", "gdigrab") and encoder in ("auto", "x264"))
            self._displays = self._display_call("enumerate screens", lambda: list_displays(include_dxgi=not software))
            self._snapshot_only = False
            self._displays_at = time.monotonic()
        return self._displays

    def display_snapshot(self, force: bool = False) -> List[Display]:
        """Never perform a native display query from the window thread."""
        if force:
            self._displays_at = 0.0
            session = self.session
            if session is not None:
                session.request_display_check()
        if (not self._display_failed and self.session is None and self._vd is None
                and (force or time.monotonic() - self._displays_at > 1.5)
                and not self._refresh_requested.is_set()):
            self._refresh_requested.set()
            self._wake.set()
        return self._displays

    def current_display(self) -> Optional[Display]:
        if self._display_failed or self.settings["capture_guard"]:
            return None
        if self.display_override is not None:
            return self.display_override
        try:
            screens = self.displays()
        except _DisplayUnavailable:
            return None
        saved = self.settings["display"]
        vd = self._vd
        if vd is not None:
            managed = next((d for d in screens if d.virtual and d.device == self._vd_device), None)
            if managed is None or not vd.plugged:
                self._safety_stop("virtual monitor disappeared")
                return None
            return next((d for d in screens if saved and d.key() == saved), managed)
        return choose_display(screens, saved)

    # ---- internals ----------------------------------------------------------------------------
    def _emit(self, event: str, **data) -> None:
        try:
            self._on_event(event, data)
        except Exception:  # noqa: BLE001
            log.exception("event listener failed for %s", event)

    # ---- for the resource monitor ---------------------------------------------------------------
    def _encoder_pid(self) -> Optional[int]:
        session = self.session
        return session.encoder_pid if session is not None else None

    def _capture_pid(self) -> Optional[int]:
        session = self.session
        return session.capture_pid if session is not None else None

    def _stream_text(self) -> str:
        session, stats = self.session, self._stream_stats
        if session is None or not stats or self.state != "streaming":
            return ""
        client = stats.get("client") or {}

        def number(value, decimals=1):
            # Statistics come from the network. Only log finite, plausible
            # numbers, never arbitrary client text.
            try:
                value = float(value)
                if 0 <= value <= 1_000_000:
                    return "%.*f" % (decimals, value)
            except (TypeError, ValueError, OverflowError):
                pass
            return "?"

        text = "stream: %.0f fps and %.1f Mbit/s sent over %s, shown at %s fps (%s)" % (
            stats.get("fps", 0), stats.get("mbit", 0), self.link_of_session() or "?", number(client.get("fps")),
            self._stream_label)
        # Video time is measured from the host send timestamp to texture
        # upload on the Deck. It is not end-to-end input latency.
        text += " | RTT %s ms, video %s ms, decode %s ms, send busy %s %%" % (
            number(stats.get("rtt_ms")), number(client.get("latency_ms")), number(client.get("decode_ms"), 2),
            number(stats.get("blocked", 0) * 100))
        samples = self._history.copy()
        if samples:
            text += " | last %d samples: peak RTT %s ms, peak video %s ms, peak send busy %s %%" % (
                len(samples), number(max(row[3] for row in samples)), number(max(row[5] for row in samples)),
                number(max(row[4] for row in samples)))
        return text

    def _wants_awake(self) -> bool:
        # A screen shown on the Deck is in use even when nobody touches the PC itself.
        session = self.session
        return session is not None and session.client is not None and bool(self.settings["keep_awake"])

    def _encoder_outgrew(self, reason: str) -> None:
        session = self.session
        if session is not None:
            self._log(tr("log_encoder_outgrew") % reason, "warn")
            session.restart_encoder()

    def _log(self, text: str, level: str = "info") -> None:
        getattr(log, {"warn": "warning"}.get(level, level))(text)
        self._emit("log", level=level, text=text)

    def _set_state(self, state: str, **data) -> None:
        self.state = state
        self._emit("state", state=state, link_mode=self.link_mode, **data)

    def _devices_changed(self, devices: List[Device]) -> None:
        self._emit("devices", devices=devices)
        self._follow_link_mode()
        self._wake.set()

    def _follow_link_mode(self) -> None:
        """Keeps a running stream on the link the mode asks for.

        "auto": a Deck streamed to over the network that gets plugged in by cable is moved onto
        the cable. "usb" / "network": a stream on the other kind of link is moved, or stopped
        until the Deck can be reached the chosen way. A connection to an address the user typed
        in is left alone."""
        with self._lock:
            session = self.session
            client = session.client if session is not None else None
            if (client is None or not client.instance or self._manual_session or self._direct_by_user
                    or not self._want_stream or self._shutdown.is_set()):
                return
            revision = self._connection_revision
        mode = self.link_mode
        on_cable = is_usb_address(session.address)
        if on_cable if mode != "network" else not on_cable:
            return                                      # already where it should be
        target = next((d for d in self._scanner.devices(mode) if d.instance == client.instance), None)
        if mode == "auto" and (target is None or not is_usb_address(target.address)):
            return                                      # no cable: the network is fine
        with self._lock:
            if (session is not self.session or revision != self._connection_revision
                    or mode != self.link_mode or self._shutdown.is_set()):
                return
            self._connection_revision += 1
            self._direct = (target.address, target.port) if target is not None else None
            self._direct_by_user = False
        if mode == "auto":
            self._log(tr("log_switch_to_cable"))
        elif target is not None:
            self._log(tr("log_switch_link") % tr("link_mode_" + mode))
        else:
            self._log(tr("log_link_unavailable") % tr("link_mode_" + mode), "warn")
        session.stop("stopped")

    def _update_probe_targets(self) -> None:
        self._scanner.link_mode = self.link_mode
        # The cable's addresses are always asked: they answer the moment a Deck is plugged in.
        targets = [(discovery.USB_LINK_ADDRESS, P.DEFAULT_PORT), (discovery.USB_LINK_FALLBACK, P.DEFAULT_PORT)]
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
            avoid_virtual_gdi=s["avoid_virtual_gdi"],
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
        try:
            self.vendors = self._display_call("detect graphics adapters", gpu_vendors)
        except _DisplayUnavailable:
            return
        self.ffmpeg = info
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

    def _next_target(self) -> Optional[Tuple[str, int, str, int]]:
        """Choose (address, port, instance, revision) without consuming a pending address."""
        with self._lock:
            if not self._want_stream:
                return None
            direct, revision = self._direct, self._connection_revision
            retry_at = self._retry_at
        if direct:
            return direct[0], direct[1], "", revision
        if time.monotonic() < retry_at:
            return None
        candidates = [d for d in self._scanner.devices()
                      if d.state != "busy" and not self._is_suppressed(d.instance, d.address)]
        if not candidates:
            return None
        chosen = next((d for d in candidates if d.instance and d.instance == self._selected_instance), candidates[0])
        return chosen.address, chosen.port, chosen.instance, revision

    def _run(self) -> None:
        self._init_ffmpeg()
        while not self._shutdown.is_set():
            target = self._next_target() if self.ffmpeg is not None else None
            if target is None:
                state = "searching" if (self._want_stream and self.ffmpeg is not None) else "idle"
                if state != self.state:
                    self._set_state(state)
                self._linger_virtual_display()
                if self._refresh_requested.is_set() and self._vd is None:
                    try:
                        # The picker only needs names and sizes. Avoid DXGI in idle
                        # refreshes and obtain fresh capture metadata on connection.
                        self._displays = self._display_call("refresh screen list",
                                                            lambda: list_displays(include_dxgi=False))
                        self._snapshot_only = True
                        self._displays_at = time.monotonic()
                        self._emit("displays")
                    except _DisplayUnavailable:
                        pass  # the operation already reported the failure
                    finally:
                        self._refresh_requested.clear()
                self._wake.wait(0.5)
                self._wake.clear()
                continue

            address, port, instance, revision = target
            if not self._want_stream or self._shutdown.is_set():
                self._unplug_virtual_display()
                continue
            session = StreamSession(address, port, self._session_config(), self.ffmpeg, self.current_display,
                                    self.vendors, self._make_injector, self._session_event,
                                    status_text=lambda key: tr("status_" + key),
                                    prepare_display=self._plug_virtual_display)
            # Publish and consume the queued address together. Stop/Exit or
            # a newer address may arrive while selecting/building the session.
            with self._lock:
                if (revision != self._connection_revision or not self._want_stream
                        or self._shutdown.is_set()):
                    continue
                self._manual_session = self._direct_by_user
                self._direct, self._direct_by_user = None, False
                self.session = session
            self._scanner.interval = 5.0
            self._set_state("connecting", address=address)
            reason = session.run()
            with self._lock:
                self.session = None
                self._manual_session = False
            self._stream_stats = {}
            self.monitor.snapshot_now()
            if self._vd_idle_since is None:
                self._vd_idle_since = time.monotonic()
            self._linger_virtual_display()
            self._scanner.interval = 1.5
            self._after_session(reason, address, instance or (session.client.instance if session.client else ""))
            self._scanner.scan_now()

    # ---- the virtual display -----------------------------------------------------------------------
    def _keep_display(self) -> bool:
        now = time.monotonic()
        tick = self.ui_heartbeat
        session, vd = self.session, self._vd
        if tick is not None and now - tick >= 10:
            return self._safety_stop("GUI unresponsive for 10 s", "ui_stalled")
        supervisor = session.supervisor_tick if session else None
        if supervisor is not None and now - supervisor >= 10:
            return self._safety_stop("capture supervisor unresponsive for 10 s")
        if vd is not None and vd.last_ping and now - vd.last_ping >= parsecvdd.PING_TIMEOUT:
            return self._safety_stop("virtual display driver stopped responding")
        if vd is not None and vd.failures >= 3:
            return self._safety_stop("driver missed three consecutive pings")
        return True

    def _safety_stop(self, reason: str, event: str = "capture_stalled", *, virtual: bool = False) -> bool:
        session = self.session
        self.request_stop()
        if session is not None:
            session.abort_capture()
        vd = self._vd
        if vd is not None or virtual:
            self.settings.set("capture_guard", True, save=False)
            self.settings.set("virtual_display", False, save=False)
            self.settings.set("display", "", save=False)
            self.settings.set("start_minimized", False, save=False)
        log.error("%s. Stopping capture. Pipeline %s", reason, self._stream_label)
        self._log_history()
        flush_logs()
        if not self.settings.readonly:
            self.settings.set("auto_connect", False)
        if vd is not None:
            vd.request_close()
        self._emit(event)
        return False

    def _plug_virtual_display(self) -> None:
        """Prepare the monitor only after a Deck accepts the connection."""
        if self._display_failed:
            self.request_stop()
            return
        self._preparing_virtual = True
        try:
            self._prepare_virtual_display()
        except _DisplayUnavailable:
            self._unplug_virtual_display()
        finally:
            self._preparing_virtual = False

    def _setup_cancelled(self) -> bool:
        session = self.session
        return self._shutdown.is_set() or (session is not None and session.stopping)

    def _cancel_setup(self, vd: parsecvdd.VirtualDisplay) -> bool:
        if not self._setup_cancelled():
            if not vd.closing:
                return False
            self._safety_stop("virtual monitor closed during setup")
        self._unplug_virtual_display()
        return True

    def _prepare_virtual_display(self) -> None:
        self._vd_idle_since = None
        if self._vd is not None:
            if self._vd.closing:
                self._safety_stop("previous virtual display has not closed")
            return
        if (self.display_override is not None or not self.settings["virtual_display"]
                or not self.virtual_display_available()):
            return
        if time.monotonic() < self._vd_next_try:
            self._safety_stop("driver cooldown")
            return
        screens = self.displays(refresh=True)
        saved = self.settings["display"]
        if saved and any(d.key() == saved for d in screens):
            return
        before = {d.device for d in screens}
        if self._setup_cancelled():
            return
        vd = self.make_virtual_display()
        vd.keep_display = self._keep_display
        if not self.settings.readonly:
            self.settings.set("virtual_session_open", True)
        self._vd = vd
        try:
            vd.plug()
        except OSError as exc:
            self._unplug_virtual_display()
            self._vd_next_try = time.monotonic() + VD_RETRY
            self._log(tr("log_vd_failed") % exc, "warn")
            self._safety_stop("driver refused virtual monitor", virtual=True)
            return
        display = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:  # Windows takes a moment to bring the monitor up
            if self._cancel_setup(vd):
                return
            new = [d for d in self.displays(refresh=True) if d.virtual and d.device not in before]
            if new:
                display = new[0]
                break
            time.sleep(0.2)
        if self._cancel_setup(vd):
            return
        if display is None:
            self._safety_stop("virtual monitor did not appear")
            return
        self._vd_device = display.device
        width, height, refresh = VD_MODE
        if (display.width, display.height, display.refresh) != VD_MODE:
            code = self._display_call("set virtual screen mode",
                                      lambda: self._set_mode(display.device, width, height, refresh))
            if self._cancel_setup(vd):
                return
            if code != 0:
                self._log(tr("log_vd_mode") % ("%dx%d @ %d" % VD_MODE, code), "warn")
        self.display_changed()
        current = next((d for d in self.displays(refresh=True) if d.device == display.device), display)
        if self._cancel_setup(vd):
            return
        self._log(tr("log_vd_plugged") % (current.device, "%dx%d @ %d" % (current.width, current.height, current.refresh)))

    @staticmethod
    def _set_mode(device: str, width: int, height: int, refresh: int) -> int:
        from . import winapi
        return winapi.set_mode(device, width, height, refresh)

    def _linger_virtual_display(self) -> None:
        """Between streams: unplug the virtual display once nobody wants it any more."""
        if self._vd is None:
            return
        idle = self._vd_idle_since
        if not self._want_stream or (idle is not None and time.monotonic() - idle >= VD_LINGER):
            self._unplug_virtual_display()

    def _unplug_virtual_display(self) -> None:
        vd = self._vd
        self._vd_idle_since = None
        if vd is not None:
            if not vd.close():
                if self._want_stream:
                    self._safety_stop("timed out releasing the virtual display")
                return
            self._vd = None
            self._vd_device = ""
            if not self.settings.readonly:
                self.settings.set("virtual_session_open", False)
            self.display_changed()
            self._log(tr("log_vd_unplugged"))

    def virtual_display_plugged(self) -> bool:
        return self._vd is not None and self._vd.plugged

    def _after_session(self, reason: str, address: str, instance: str) -> None:
        if reason == "capture_stalled":
            if not self.settings["capture_guard"]:
                self._safety_stop("virtual capture stalled", virtual=True)
        elif reason == "stopped":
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

    def _log_history(self) -> None:
        if self._history:
            log.error("Recent stream samples (time_s, fps, mbit, rtt_ms, blocked_pct, latency_ms): %s",
                      list(self._history))

    def _session_event(self, event: str, data: dict) -> None:
        if event == "virtual_capture_stalled":
            if data.get("gdi"):
                self.settings.set("avoid_virtual_gdi", True, save=False)
            self._safety_stop(data["detail"], virtual=True)
            return
        if event == "connected":
            self._history.clear()
            client = data["client"]
            self.settings.set("last_address", "%s:%d" % (client.address, self.session.port if self.session else P.DEFAULT_PORT))
            self._update_probe_targets()
            self._log(tr("log_connected") % (client.name or client.address, client.model or "?", client.width,
                                             client.height, client.refresh, tr("link_" + client.link_kind)))
        elif event == "starting":
            self._set_state("starting", pipeline=data["pipeline"])
        elif event == "streaming":
            self.settings.set("preferred_pipeline", data["pipeline_key"])
            self._stream_label = data["pipeline"]
            self._set_state("streaming", link=self.link_of_session(),
                            address=self.session.address if self.session else "", **data)
            self.monitor.snapshot_now()
            self._log(tr("log_streaming") % (data["width"], data["height"], data["fps"],
                                             data["bitrate"] / 1e6, data["pipeline"]))
        elif event == "pipeline_failed":
            self._log(tr("log_pipeline_failed") % (data["pipeline"], data.get("detail") or data.get("cause", "")), "warn")
        elif event == "capture_restart":
            self._log_history()
            self._log(tr("log_capture_restart") % (data.get("detail") or ""), "warn")
        elif event == "no_capture":
            self._log(tr("log_no_capture"), "error")
        elif event == "bitrate_raised":
            self._log(tr("log_bitrate_raised") % (data["bitrate"] / 1e6))
        elif event == "bitrate_reduced":
            self._log(tr("log_bitrate_reduced") % (data["bitrate"] / 1e6), "warn")
        elif event == "ffmpeg":
            self._log("ffmpeg: " + data["line"], "warn")
        elif event == "stats":
            self._stream_stats = data
            try:
                latency = round(float(data["client"].get("latency_ms", -1)), 1)
                if not 0 <= latency < 5_000:
                    latency = -1
            except (TypeError, ValueError):
                latency = -1
            self._history.append((int(time.time()), round(data["fps"], 1), round(data["mbit"], 2),
                                  round(data["rtt_ms"], 1), round(100 * data["blocked"], 1), latency))
        elif event == "ended":
            reason, detail = data["reason"], data.get("detail") or ""
            text = tr("end_" + reason)
            if detail and reason in ("lost", "connect_failed", "protocol"):
                text += " (%s)" % detail
            self._log(text, "info" if reason in ("stopped", "client_quit", "client_disconnect") else "warn")
        self._emit(event, **data)


def make_test_display(width: int = 1280, height: int = 800, refresh: int = 60) -> Display:
    return test_display(width, height, refresh)
