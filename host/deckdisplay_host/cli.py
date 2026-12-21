"""Command line entry point: the window by default, or headless streaming and diagnostics."""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
from typing import List, Optional

from . import APP_NAME, __version__
from . import i18n
from .discovery import probe_once
from .displays import Display, list_displays, test_display
from .encoder import EncoderProcess, PipelinePlan, StreamParams, build_pipelines
from .flv import VideoFrame
from .inputs import RecordingInjector, create_injector
from .service import HostService
from .settings import Settings, config_dir

log = logging.getLogger("deckdisplay")


def _fix_std_streams() -> None:
    """A windowed (no console) build has no stdout/stderr at all; give print() somewhere to go."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def _system_name() -> str:
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        return "Windows %d.%d build %d" % (version.major, version.minor, version.build)
    return sys.platform


def setup_logging(log_file: str = "", verbose: bool = False, console: bool = True) -> None:
    root = logging.getLogger("deckdisplay")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    if console:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(fmt)
        root.addHandler(handler)
    if log_file:
        handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
    else:
        # The log that is always kept (see resources.py): enough room for several days of use.
        handler = logging.handlers.RotatingFileHandler(os.path.join(config_dir(), "deckdisplay.log"),
                                                       maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root.addHandler(handler)


def _display_from_arg(text: str, fps: int) -> Optional[Display]:
    """"test", "test:1920x1080", a position in the list ("0", "1") or a device name."""
    if text.startswith("test"):
        width, height = 1280, 800
        if ":" in text:
            try:
                width, height = (int(v) for v in text.split(":", 1)[1].lower().split("x"))
            except ValueError:
                raise SystemExit("bad test display size %r (expected test:WIDTHxHEIGHT)" % text)
        return test_display(width, height, fps or 60)
    displays = list_displays()
    if text.isdigit() and int(text) < len(displays):
        return displays[int(text)]
    for d in displays:
        if text.lower() in (d.device.lower(), d.number.lower(), d.key().lower()):
            return d
    raise SystemExit("display %r not found; --list-displays shows what is available" % text)


def _print_displays() -> int:
    displays = list_displays()
    if not displays:
        print("no displays found")
        return 1
    for index, d in enumerate(displays):
        flags = ", ".join(f for f, on in (("primary", d.primary), ("virtual", d.virtual)) if on)
        print("%d: %s  %dx%d @ %d Hz at (%d, %d)  %s%s" % (index, d.device, d.width, d.height, d.refresh, d.x, d.y,
                                                             d.name, "  [%s]" % flags if flags else ""))
        if d.adapter_index is not None:
            print("     adapter %d output %s: %s (vendor 0x%04X)" % (d.adapter_index, d.output_index, d.adapter_name, d.vendor_id))
    return 0


def run_selftest(settings: Settings, display_arg: str, seconds: float = 3.0) -> int:
    """Checks every part that does not need a Steam Deck: ffmpeg, displays, capture + encode."""
    from .displays import choose_display, gpu_vendors
    from .encoder import find_ffmpeg, probe_ffmpeg

    ok = True
    print("%s %s self-test" % (APP_NAME, __version__))
    path = find_ffmpeg(settings["ffmpeg_path"])
    info = probe_ffmpeg(path) if path else None
    if info is None:
        print("FAIL  video engine not found")
        return 1
    print("ok    video engine %s at %s" % (info.version, info.path))

    if sys.platform == "win32":
        from . import winapi
        awareness = winapi.dpi_awareness()
        print("%s  DPI awareness: %s" % ("ok  " if awareness == "per-monitor" else "FAIL", awareness))
        ok = ok and awareness == "per-monitor"
    displays = list_displays()
    print("ok    %d display(s)" % len(displays) if displays else "warn  no real displays found")
    for d in displays:
        print("        %s %dx%d @ %d Hz at (%d, %d) %s%s%s" % (d.device, d.width, d.height, d.refresh, d.x, d.y, d.name,
                                                                " [primary]" if d.primary else "", " [virtual]" if d.virtual else ""))
    display = _display_from_arg(display_arg, 0) if display_arg else choose_display(displays, settings["display"])
    if display is None:
        return 1
    vendors = gpu_vendors()
    print("ok    GPU vendors: %s" % (", ".join("0x%04X" % v for v in vendors) or "unknown"))

    params = StreamParams(fps=min(60, display.refresh or 60), bitrate=int(settings["bitrate_mbps"]) * 1_000_000,
                          encoder=settings["encoder"], capture=settings["capture"], x264_preset=settings["x264_preset"])
    plan = PipelinePlan(build_pipelines(display, params, info, vendors))
    print("      capturing %s, %d candidate pipeline(s)" % (display.device, len(plan)))
    working = None
    while working is None:
        pipeline = plan.next()
        if pipeline is None:
            break
        frames: List[int] = []
        encoder = EncoderProcess(info.path, pipeline, lambda item: frames.append(len(item.data)) if isinstance(item, VideoFrame) else None)
        encoder.start()
        deadline = time.monotonic() + 12.0
        while encoder.alive and not frames and time.monotonic() < deadline:
            time.sleep(0.05)
        if frames:
            first = len(frames)
            time.sleep(seconds)
            count, size = len(frames) - first, sum(frames[first:])
            encoder.stop()
            print("ok    %s: %d frames in %.0f s (%.1f fps, %.1f Mbit/s)" % (pipeline.label, count, seconds, count / seconds,
                                                                             size * 8 / 1e6 / seconds))
            working = pipeline
        else:
            tail = encoder.stderr_tail
            encoder.stop()
            cause = plan.fail(pipeline, tail)
            lines = [line for line in tail.splitlines() if line.strip()]
            print("skip  %s: %s failure - %s" % (pipeline.label, cause, lines[-1] if lines else "no output"))
    if working is None:
        print("FAIL  no capture pipeline produced video")
        ok = False

    injector = create_injector("touch", True)
    ready = getattr(injector, "touch_ready", None)
    print("ok    input: %s%s" % (type(injector).__name__, "" if ready is None else (", touch injection ready" if ready else ", touch falls back to the mouse")))
    injector.close()
    print("RESULT %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def run_headless(args: argparse.Namespace, settings: Settings) -> int:
    summary = {"streamed": False, "frames": 0.0, "pipeline": "", "ended": "", "client": "", "link": "", "address": ""}
    ended = threading.Event()
    recorders: List[RecordingInjector] = []

    def make_injector(touch_mode: str, allow_input: bool):
        injector = create_injector(touch_mode, allow_input)
        if isinstance(injector, RecordingInjector):
            recorders.append(injector)
        return injector

    def on_event(name: str, data: dict) -> None:
        if name == "streaming":
            summary["streamed"] = True
            summary["pipeline"] = data["pipeline"]
        elif name == "connected":
            summary["client"] = data["client"].name
            summary["link"], summary["address"] = data["client"].link_kind, data["client"].address
        elif name == "stats":
            summary["frames"] += data["fps"]
            client = data.get("client") or {}
            log.info("stats: %.0f fps sent, %.1f Mbit/s, rtt %.1f ms | client: %s fps, latency %s ms, decoder %s",
                     data["fps"], data["mbit"], data["rtt_ms"], client.get("fps", "?"), client.get("latency_ms", "?"),
                     client.get("decoder", "?"))
        elif name == "ended":
            summary["ended"] = data["reason"]
            ended.set()
        elif name == "state":
            log.info("state: %s%s", data["state"], " over %s (%s)" % (data["link"], data.get("address", ""))
                     if data.get("link") else "")

    service = HostService(settings, on_event, make_injector)
    if args.display:
        service.display_override = _display_from_arg(args.display, args.fps or 0)
    service.start()
    service.request_start(args.connect or "")

    deadline = time.monotonic() + args.duration if args.duration else None
    try:
        while deadline is None or time.monotonic() < deadline:
            if args.exit_when_ended and ended.wait(0.2):
                break
            time.sleep(0.2 if not args.exit_when_ended else 0)
    except KeyboardInterrupt:
        pass
    service.shutdown()

    if args.dump_input:
        actions = [list(a) for r in recorders for a in r.actions]
        with open(args.dump_input, "w", encoding="utf-8") as fh:
            json.dump(actions, fh)
    print("RESULT " + json.dumps(summary, ensure_ascii=False))
    sys.stdout.flush()
    return 0 if summary["streamed"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=APP_NAME, description="Streams a display of this PC to DeckDisplay on a Steam Deck.")
    p.add_argument("--version", action="version", version="%s %s" % (APP_NAME, __version__))
    p.add_argument("--minimized", action="store_true", help="start hidden in the notification area")
    p.add_argument("--lang", choices=("ru", "en"), help="interface language")
    p.add_argument("--log-file", default="", help="write the log to this file")
    p.add_argument("--verbose", action="store_true")
    g = p.add_argument_group("without a window")
    g.add_argument("--headless", action="store_true", help="stream without showing a window")
    g.add_argument("--connect", metavar="HOST[:PORT]", help="connect to this address instead of searching")
    g.add_argument("--display", metavar="N|NAME|test", help="display to stream (see --list-displays)")
    g.add_argument("--link", choices=("auto", "usb", "network"),
                   help="which connection to use: the USB cable when plugged in (auto), only the cable, only the network")
    g.add_argument("--fps", type=int, help="frames per second, at most 60 (default: automatic)")
    g.add_argument("--bitrate", type=int, metavar="MBIT", help="video bitrate in Mbit/s")
    g.add_argument("--encoder", choices=("auto", "nvenc", "amf", "qsv", "x264", "mf"))
    g.add_argument("--capture", choices=("auto", "ddagrab", "gfxcapture", "gdigrab"))
    g.add_argument("--scale", choices=("fit", "native"))
    g.add_argument("--touch", choices=("touch", "mouse", "off"), help="what touches on the Deck do")
    g.add_argument("--duration", type=float, default=0, help="stop after this many seconds")
    g.add_argument("--exit-when-ended", action="store_true", help="exit when the first session ends")
    g.add_argument("--dump-input", metavar="FILE", help=argparse.SUPPRESS)
    d = p.add_argument_group("diagnostics")
    d.add_argument("--list-displays", action="store_true", help="print the displays and exit")
    d.add_argument("--discover", action="store_true", help="search the network for Steam Decks and exit")
    d.add_argument("--selftest", action="store_true", help="check video engine, screen capture and encoding, then exit")
    v = p.add_argument_group("virtual display (needs administrator rights)")
    v.add_argument("--install-virtual-display", action="store_true",
                   help="install the bundled virtual display driver, so the Deck is a separate second screen")
    v.add_argument("--remove-virtual-display", action="store_true",
                   help="remove the virtual display again (only if DeckDisplay installed it)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    if raw_args[:1] == ["--gdi-worker"]:
        from .encoder import run_gdi_worker
        return run_gdi_worker(raw_args[1:])
    if raw_args == ["--display-worker"]:
        # No GUI, logging, settings, discovery or update checks in the helper.
        from .parsecvdd import serve_driver
        return serve_driver()
    _fix_std_streams()
    args = build_parser().parse_args(argv)
    if sys.platform == "win32":
        from . import winapi
        winapi.enable_dpi_awareness()

    driver_job = args.install_virtual_display or args.remove_virtual_display
    cli_mode = (args.headless or args.list_displays or args.discover or args.selftest or bool(args.connect)
                or driver_job)
    setup_logging(args.log_file, args.verbose, console=cli_mode)
    log.info("DeckDisplay %s starting on %s (%s)", __version__, _system_name(),
             "packaged" if getattr(sys, "frozen", False) else "from source")
    settings = Settings()
    i18n.set_language(args.lang or (settings["language"] if settings["language"] != "auto" else i18n.detect_language()))

    if args.log_file and cli_mode:
        # A windowed build has no console: mirror what would be printed into the log file.
        sys.stdout = _Tee(sys.stdout, args.log_file)

    if driver_job:
        from . import vdisplay
        action = vdisplay.install if args.install_virtual_display else vdisplay.remove
        result = action(print)
        print("RESULT %s" % result)
        return vdisplay.EXIT_CODES.get(result, 12)
    if args.list_displays:
        return _print_displays()
    if args.discover:
        devices = probe_once(wait=1.5)
        from .discovery import is_usb_address
        for device in devices:
            print("%s  %s:%d  %s  %dx%d @ %d Hz  [%s]  %s" % (
                device.name, device.address, device.port, device.model, device.width, device.height, device.refresh,
                device.state, "USB cable" if is_usb_address(device.address) else "network"))
        if not devices:
            print("no DeckDisplay clients answered")
        return 0 if devices else 1

    overrides = {"fps": args.fps, "bitrate_mbps": args.bitrate, "encoder": args.encoder, "capture": args.capture,
                 "scale": args.scale, "touch_mode": args.touch, "link_mode": args.link}
    if any(v is not None for v in overrides.values()) or cli_mode:
        settings.readonly = True
        for key, value in overrides.items():
            if value is not None:
                settings.set(key, value, save=False)

    if args.selftest:
        return run_selftest(settings, args.display or "")
    if cli_mode:
        return run_headless(args, settings)

    from .gui import run_gui
    return run_gui(settings, start_minimized=args.minimized)


class _Tee:
    """Writes to the original stream and appends to a file."""

    def __init__(self, stream, path: str) -> None:
        self._stream = stream
        self._file = open(path, "a", encoding="utf-8")

    def write(self, text: str) -> int:
        self._file.write(text)
        self._file.flush()
        return self._stream.write(text)

    def flush(self) -> None:
        self._file.flush()
        self._stream.flush()


if __name__ == "__main__":
    sys.exit(main())
