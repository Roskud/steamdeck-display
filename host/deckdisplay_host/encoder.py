"""ffmpeg discovery, capture/encode pipeline selection and the encoder process.

An ffmpeg child encodes H.264 and normally captures the screen; software GDI capture
runs in its own killable worker. This module works
out which ffmpeg command lines are worth trying on this machine ("pipelines", best first),
runs one of them, and turns its output into frames. If a pipeline cannot start, the next
one is tried, so an unsupported GPU or capture API only costs a moment at start-up.
"""
from __future__ import annotations

import collections
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Deque, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

from .displays import VENDOR_AMD, VENDOR_INTEL, VENDOR_NVIDIA, Display
from .native_video import MAGIC, NativeReader, executable
from .flv import FlvDemuxer, FlvError, VideoConfig, VideoFrame

CREATE_NO_WINDOW = 0x08000000
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000

ENCODER_LABELS = {
    "native_mf": "Media Foundation",
    "h264_nvenc": "NVENC",
    "h264_amf": "AMF",
    "h264_qsv": "QuickSync",
    "libx264": "x264",
    "h264_mf": "MediaFoundation",
    "libopenh264": "OpenH264",
}
ENCODER_ALIASES = {
    "nvenc": "h264_nvenc", "amf": "h264_amf", "qsv": "h264_qsv", "x264": "libx264", "cpu": "libx264",
    "mf": "h264_mf",
}
CAPTURE_LABELS = {
    "ddagrab": "Desktop Duplication", "gfxcapture": "Windows Graphics Capture", "gdigrab": "GDI",
    "x11grab": "X11", "test": "test pattern",
}
_VENDOR_ENCODER = {VENDOR_NVIDIA: "h264_nvenc", VENDOR_AMD: "h264_amf", VENDOR_INTEL: "h264_qsv"}
_SOFTWARE_ENCODERS = ("libx264", "h264_mf", "libopenh264")
_HARDWARE_ENCODERS = ("h264_nvenc", "h264_amf", "h264_qsv")


def _popen_flags(realtime: bool = False) -> int:
    if sys.platform != "win32":
        return 0
    return CREATE_NO_WINDOW | (ABOVE_NORMAL_PRIORITY_CLASS if realtime else 0)


def _run(cmd: Sequence[str], timeout: float = 15.0) -> Tuple[int, str]:
    """Runs a short ffmpeg query; returns (exit code, stdout + stderr)."""
    try:
        proc = subprocess.run(list(cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              timeout=timeout, creationflags=_popen_flags())
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)
    return proc.returncode, proc.stdout.decode("utf-8", "replace")


# ---- locating ffmpeg ---------------------------------------------------------------------------
def _candidate_paths(configured: str) -> List[str]:
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    paths: List[str] = []
    if configured:
        paths.append(configured)
    if os.environ.get("DECKDISPLAY_FFMPEG"):
        paths.append(os.environ["DECKDISPLAY_FFMPEG"])
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
    for base in (here, getattr(sys, "_MEIPASS", ""), os.path.join(here, "bin"), os.path.join(here, "ffmpeg")):
        if base:
            paths.append(os.path.join(base, exe))
    try:  # the copy bundled with the release build
        import imageio_ffmpeg
        paths.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:  # noqa: BLE001 - optional dependency; any failure just means "not bundled"
        pass
    found = shutil.which("ffmpeg")
    if found:
        paths.append(found)
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            paths.append(os.path.join(local, "Microsoft", "WinGet", "Links", exe))
        paths += [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"]
    return paths


def find_ffmpeg(configured: str = "") -> Optional[str]:
    """Path of the first usable ffmpeg executable, or None."""
    if sys.platform == "win32" and (getattr(sys, "frozen", False) or not os.getenv("DECKDISPLAY_TEST_REFERENCE")):
        return executable()
    seen = set()
    for path in _candidate_paths(configured):
        if not path or path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path):
            return path
    return None


@dataclass(frozen=True)
class FFmpegInfo:
    path: str
    version: str
    encoders: FrozenSet[str]
    filters: FrozenSet[str]
    devices: FrozenSet[str]
    _options: Dict[str, FrozenSet[str]] = field(default_factory=dict, compare=False, repr=False)

    def encoder_options(self, encoder: str) -> FrozenSet[str]:
        """Names of the private options this build's encoder accepts (cached)."""
        if encoder not in self._options:
            _rc, text = _run([self.path, "-hide_banner", "-h", "encoder=" + encoder])
            names = set()
            for line in text.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith("-") and parts[1].startswith("<"):
                    names.add(parts[0].lstrip("-"))
            self._options[encoder] = frozenset(names)
        return self._options[encoder]


def _names(text: str, min_columns: int) -> FrozenSet[str]:
    """Second column of ffmpeg's " flags name description" listings."""
    names = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= min_columns and line.startswith(" ") and not parts[0].startswith("-") and parts[1] != "=":
            names.add(parts[1])
    return frozenset(names)


def probe_ffmpeg(path: str) -> Optional[FFmpegInfo]:
    if os.path.basename(path).lower() == "deckdisplay-video.exe":
        return FFmpegInfo(path, MAGIC, frozenset({"native_mf"}), frozenset(), frozenset())
    """Asks an ffmpeg binary what it supports. None if it cannot be run."""
    rc, text = _run([path, "-hide_banner", "-version"])
    if rc != 0:
        return None
    first = text.splitlines()[0] if text else ""
    version = first.split(" version ", 1)[1].split(" ")[0] if " version " in first else "unknown"
    return FFmpegInfo(
        path=path,
        version=version,
        encoders=_names(_run([path, "-hide_banner", "-encoders"])[1], 3),
        filters=_names(_run([path, "-hide_banner", "-filters"])[1], 3),
        devices=_names(_run([path, "-hide_banner", "-devices"])[1], 3),
    )


# ---- pipelines ------------------------------------------------------------------------------------
@dataclass
class StreamParams:
    fps: int = 60
    bitrate: int = 20_000_000       # bits per second
    width: int = 0                  # output size; 0 = same as the display
    height: int = 0
    encoder: str = "auto"           # auto | nvenc | amf | qsv | x264 | mf
    capture: str = "auto"           # auto | ddagrab | gfxcapture | gdigrab
    x264_preset: str = "superfast"
    draw_cursor: bool = True
    avoid_virtual_gdi: bool = False


@dataclass(frozen=True)
class GDICapture:
    x: int
    y: int
    width: int
    height: int
    fps: int
    draw_cursor: bool
    device: str
    thin_repeats: bool = False

    def worker_args(self) -> Tuple[str, ...]:
        return tuple(str(value) for value in (self.x, self.y, self.width, self.height, self.fps, int(self.draw_cursor), self.device))

    def command(self) -> List[str]:
        if getattr(sys, "frozen", False):
            launcher = [sys.executable]
        else:
            host = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            launcher = [sys.executable, os.path.join(host, "run_host.pyw")]
        return [*launcher, "--gdi-worker", *self.worker_args()] + (["--thin-repeats"] if self.thin_repeats else [])


class _CaptureWorkerStop:
    """The parent ends this worker by closing the pipe or terminating the process."""

    def __init__(self):
        self.progress = time.monotonic()
        self.stage = "initializing"

    def monitor(self, done):
        # The GDI calls and pipe writes release the GIL. Report the blocked
        # operation once, without saving any screen content or per-frame logs.
        reported = False
        while not done.wait(1):
            elapsed = time.monotonic() - self.progress
            if elapsed >= 2 and not reported and sys.stderr is not None:
                print("GDI stall: %s (%.1f s)" % (self.stage, elapsed), file=sys.stderr, flush=True)
                reported = True
            elif elapsed < 2:
                reported = False

    @staticmethod
    def is_set() -> bool:
        return False

    @staticmethod
    def wait(timeout: float) -> bool:
        # On Windows, Python 3.11+ uses a high-resolution waitable timer for
        # sleep(); Event.wait() may round a short wait to a whole scheduler tick.
        if timeout > 0:
            time.sleep(timeout)
        return False


def run_gdi_worker(argv: Sequence[str]) -> int:
    """Private entry point. The worker's stdout is nothing but BGR0 pixels."""
    thin = len(argv) == 8 and argv[-1] == "--thin-repeats"
    if sys.platform != "win32" or sys.stdout is None or (len(argv) != 7 and not thin):
        return 2
    from .gdi_capture import capture_frames

    try:
        x, y, width, height, fps, cursor = map(int, argv[:6])
        if not (0 < width <= 16384 and 0 < height <= 16384 and 0 < fps <= 60 and cursor in (0, 1)):
            raise ValueError("invalid GDI capture format")
        cfg = GDICapture(x, y, width, height, fps, bool(cursor), argv[6], thin)
        with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as sink:
            worker = _CaptureWorkerStop()
            done = threading.Event()
            observer = threading.Thread(target=worker.monitor, args=(done,), daemon=True)
            observer.start()
            try:
                capture_frames(cfg, sink, worker, worker)
            finally:
                done.set()
                observer.join(timeout=0.3)
    except BrokenPipeError:
        return 0  # FFmpeg intentionally closed its input.
    except (OSError, ValueError) as exc:
        if sys.stderr is not None:
            print("gdigrab capture failed: %s" % exc, file=sys.stderr, flush=True)
        return 1
    return 0


@dataclass
class Pipeline:
    capture: str
    encoder: str
    zero_copy: bool
    args: List[str]
    width: int
    height: int
    fps: int
    bitrate: int
    skip_duplicates: bool = False
    gdi: Optional[GDICapture] = None

    @property
    def encoder_label(self) -> str:
        return ENCODER_LABELS.get(self.encoder, self.encoder)

    @property
    def label(self) -> str:
        text = "%s + %s" % (CAPTURE_LABELS.get(self.capture, self.capture), self.encoder_label)
        return text + (" (GPU)" if self.zero_copy else "")

    @property
    def key(self) -> str:
        return "%s/%s/%s" % (self.capture, self.encoder, "gpu" if self.zero_copy else "cpu")


def fit_size(src_w: int, src_h: int, max_w: int, max_h: int) -> Tuple[int, int]:
    """Largest size with the source's aspect ratio that fits max_w x max_h (never upscaled),
    rounded down to even numbers as 4:2:0 video requires."""
    w, h = src_w, src_h
    if max_w > 0 and max_h > 0 and (w > max_w or h > max_h):
        scale = min(max_w / w, max_h / h)
        w, h = int(w * scale + 0.5), int(h * scale + 0.5)
    return max(2, w & ~1), max(2, h & ~1)


def _pick_options(info: FFmpegInfo, encoder: str, wanted: Sequence[Tuple[str, str]]) -> List[str]:
    """Only passes the private options this ffmpeg build knows, so one option that was
    renamed between ffmpeg releases cannot break an otherwise working encoder."""
    known = info.encoder_options(encoder)
    args: List[str] = []
    for name, value in wanted:
        if not known or name in known:
            args += ["-" + name, value]
    return args


def _encoder_args(info: FFmpegInfo, encoder: str, p: StreamParams) -> List[str]:
    gop = str(min(p.fps * 300, 60000))
    rate = ["-b:v", str(p.bitrate), "-maxrate", str(p.bitrate), "-bufsize", str(max(p.bitrate // 4, 500_000)),
            "-g", gop, "-bf", "0"]
    color = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
    if encoder == "h264_nvenc":
        opts = _pick_options(info, encoder, [("preset", "p1"), ("tune", "ull"), ("rc", "cbr"), ("zerolatency", "1"),
                                             ("delay", "0"), ("rc-lookahead", "0"), ("forced-idr", "1")])
    elif encoder == "h264_amf":
        opts = _pick_options(info, encoder, [("usage", "ultralowlatency"), ("quality", "speed"), ("rc", "cbr"),
                                             ("async_depth", "1"), ("forced_idr", "1")])
    elif encoder == "h264_qsv":
        opts = _pick_options(info, encoder, [("preset", "veryfast"), ("async_depth", "1"), ("low_delay_brc", "1"),
                                             ("look_ahead", "0"), ("scenario", "displayremoting"), ("forced_idr", "1")])
    elif encoder == "libx264":
        opts = ["-preset", p.x264_preset or "superfast", "-tune", "zerolatency", "-threads", "4",
                "-x264-params", "scenecut=0"]
    elif encoder == "h264_mf":
        opts = _pick_options(info, encoder, [("rate_control", "ld_vbr"), ("scenario", "display_remoting")])
    else:
        opts = []
    return ["-c:v", encoder] + opts + rate + color


def _convert_filter(src_w: int, src_h: int, out_w: int, out_h: int, fmt: str = "nv12") -> str:
    """RGB -> YUV (BT.709, limited range) on the CPU, scaling only when sizes differ."""
    if (src_w, src_h) != (out_w, out_h):
        scale = "scale=%d:%d:flags=bilinear:out_color_matrix=bt709:out_range=tv" % (out_w, out_h)
    else:
        scale = "scale=out_color_matrix=bt709:out_range=tv"
    return scale + ",format=" + fmt


_OUTPUT_ARGS = ["-an", "-flush_packets", "1", "-flvflags", "no_sequence_end+no_metadata+no_duration_filesize",
                "-f", "flv", "pipe:1"]
_GLOBAL_ARGS = ["-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"]
_LIVE_INPUT_ARGS = ["-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0"]


def _capture_args(display: Display, p: StreamParams, capture: str, zero_copy: bool, out_w: int, out_h: int) -> List[str]:
    cursor = "1" if p.draw_cursor else "0"
    convert = _convert_filter(display.width, display.height, out_w, out_h)
    if capture == "ddagrab":
        source = "ddagrab=output_idx=%d:framerate=%d:draw_mouse=%s" % (display.output_index or 0, p.fps, cursor)
        graph = source if zero_copy else source + ",hwdownload,format=bgra," + convert
        device = ["-init_hw_device", "d3d11va=dd:%d" % display.adapter_index, "-filter_hw_device", "dd"]
        return device + ["-filter_complex", graph]
    if capture == "gfxcapture":
        source = "gfxcapture=hmonitor=%d:max_framerate=%d:capture_cursor=%s:display_border=0" % (
            display.hmonitor, p.fps, cursor)
        return ["-filter_complex", source + ",hwdownload,format=bgra," + convert]
    if capture == "gdigrab":
        # FFmpeg's gdigrab unconditionally uses CAPTUREBLT, which can flash the
        # physical hardware cursor. Our worker uses SRCCOPY and draws its own cursor.
        return ["-f", "rawvideo", "-pixel_format", "bgr0", "-video_size",
                "%dx%d" % (display.width, display.height), "-framerate", str(p.fps), "-i", "pipe:0",
                "-vf", convert]
    if capture == "x11grab":
        return _LIVE_INPUT_ARGS + ["-f", "x11grab", "-framerate", str(p.fps), "-draw_mouse", cursor,
                                   "-video_size", "%dx%d" % (display.width, display.height),
                                   "-i", "%s+%d,%d" % (display.device, display.x, display.y), "-vf", convert]
    if capture == "test":
        # "realtime" paces the pattern like a live source; -re would start with a burst.
        return ["-f", "lavfi", "-i", "testsrc2=size=%dx%d:rate=%d,realtime" % (display.width, display.height, p.fps),
                "-vf", convert]
    raise ValueError("unknown capture method %r" % capture)


def capture_methods(display: Display, info: FFmpegInfo, preference: str = "auto") -> List[str]:
    """Capture methods usable for this display with this ffmpeg, best first."""
    if display.kind == "test":
        return ["test"]
    if display.kind == "x11":
        return ["x11grab"] if "x11grab" in info.devices else []
    methods = []
    if "ddagrab" in info.filters and display.adapter_index is not None and display.output_index is not None:
        methods.append("ddagrab")
    if "gfxcapture" in info.filters and display.hmonitor:
        methods.append("gfxcapture")
    if display.kind == "windows":
        methods.append("gdigrab")
    if preference != "auto" and preference in methods:
        # The chosen method first, the others stay as fallbacks.
        methods = [preference] + [m for m in methods if m != preference]
    return methods


def encoder_order(display: Display, info: FFmpegInfo, vendors: Sequence[int], preference: str = "auto") -> List[str]:
    """Encoders worth trying, best first; always ends with a software encoder."""
    order: List[str] = []
    wanted = ENCODER_ALIASES.get(preference, preference)
    if wanted != "auto" and wanted in info.encoders:
        order.append(wanted)
    else:
        # The GPU that drives the display comes first: only it can encode without a copy.
        for vendor in [display.vendor_id] + list(vendors):
            enc = _VENDOR_ENCODER.get(vendor)
            if enc and enc in info.encoders and enc not in order:
                order.append(enc)
    for enc in _SOFTWARE_ENCODERS:
        if enc in info.encoders:
            if enc not in order:
                order.append(enc)
            break
    return order


def _idle_filter(info: FFmpegInfo, width: int, height: int, fps: int) -> str:
    """Compare every capture before encoding, with bounded gaps even when idle."""
    major = info.version.partition(".")[0]
    if (not major.isdigit() or int(major) < 7 or width % 8 or height % 8 or min(width, height) < 16
            or not {"mpdecimate", "pad", "crop"}.issubset(info.filters)):
        return ""
    # Some mpdecimate versions skip the leftmost 8 samples of each plane.
    # Pad by 16 luma pixels to cover subsampled chroma too, then crop it off.
    # The worker forwards one in four idle frames. Bound the total gap to
    # about a quarter second including both stages.
    return (_convert_filter(width, height, width, height, "yuv420p")
            + ",pad=iw+16:ih:16:0,mpdecimate=hi=0:lo=0:frac=0:keep=4:max=%d,crop=iw-16:ih:16:0"
            % max(1, round(fps / 16) - 1))


def build_pipelines(display: Display, params: StreamParams, info: FFmpegInfo, vendors: Sequence[int] = ()) -> List[Pipeline]:
    """Every capture/encoder combination worth trying for this display, best first."""
    out_w = params.width or display.width
    out_h = params.height or display.height
    out_w, out_h = max(2, out_w & ~1), max(2, out_h & ~1)
    same_size = (out_w, out_h) == (display.width, display.height)
    pipelines: List[Pipeline] = []
    # On Radeon systems with a virtual screen, WGC + AMF has stopped delivering
    # frames just before hard resets. The virtual adapter may have no AMD ID.
    # Restrict the candidates themselves so neither a cached key nor a retry
    # can bring the GPU path back. Keep explicit hardware choices available.
    amd_virtual = display.virtual and (display.vendor_id == VENDOR_AMD or VENDOR_AMD in vendors)
    if info.version == MAGIC:
        # Windows releases always use Media Foundation. Hyper-V test machines
        # may not have a Direct3D device. Never retry a stalled GDI monitor.
        if display.kind == "test":
            modes = ["test"]
        elif display.kind != "windows":
            return []
        else:
            modes = ["monitor"] if display.hmonitor else []
            allow_gdi = not (display.virtual and (amd_virtual or params.avoid_virtual_gdi))
            if allow_gdi:
                if params.capture == "gdigrab" or not set(vendors).intersection(_VENDOR_ENCODER):
                    modes = ["raw"]
                else:
                    modes.append("raw")
        for mode in modes:
            method = {"monitor": "gfxcapture", "raw": "gdigrab", "test": "test"}[mode]
            raw = (GDICapture(display.x, display.y, display.width, display.height, params.fps,
                              params.draw_cursor, display.device, thin_repeats=display.virtual)
                   if mode == "raw" else None)
            args = [mode, str(display.hmonitor or 0), str(out_w), str(out_h), str(params.fps),
                    str(params.bitrate), str(int(params.draw_cursor)), str(display.width), str(display.height)]
            pipelines.append(Pipeline(method, "native_mf", False, args, out_w, out_h,
                                      params.fps, params.bitrate, gdi=raw))
        return pipelines
    software_only = (params.capture == "gdigrab" and params.encoder == "x264") or (
        amd_virtual and params.capture in ("auto", "gdigrab") and params.encoder in ("auto", "x264")
    )
    if display.kind == "windows" and display.virtual and params.avoid_virtual_gdi:
        # Never route a previously stalled monitor back through BitBlt or AMF.
        if not display.hmonitor or "gfxcapture" not in info.filters or "libx264" not in info.encoders:
            return []
        captures, encoders = ["gfxcapture"], ["libx264"]
    elif display.kind == "windows" and software_only:
        if "libx264" not in info.encoders:
            return []
        captures, encoders = ["gdigrab"], ["libx264"]
    else:
        captures = capture_methods(display, info, params.capture)
        encoders = encoder_order(display, info, vendors, params.encoder)
    for capture in captures:
        gdi = (GDICapture(display.x, display.y, display.width, display.height, params.fps, params.draw_cursor, display.device)
               if capture == "gdigrab" else None)
        for enc in encoders:
            variants = [False]
            # ddagrab frames can go straight from the GPU into NVENC when no scaling is
            # needed and the encoder belongs to the GPU that owns the display. Not into AMF:
            # there that path failed (SubmitInput error 18) on PCs that later froze whole.
            if (capture == "ddagrab" and same_size and enc == "h264_nvenc"
                    and _VENDOR_ENCODER.get(display.vendor_id) == enc):
                variants = [True, False]
            for zero_copy in variants:
                args = (_GLOBAL_ARGS + _capture_args(display, params, capture, zero_copy, out_w, out_h)
                        + _encoder_args(info, enc, params) + _OUTPUT_ARGS)
                if display.virtual and same_size and capture == "gdigrab" and enc == "libx264":
                    graph = _idle_filter(info, out_w, out_h, params.fps)
                    if graph:
                        filtered = args.copy()
                        i = filtered.index("-vf") + 1
                        filtered[i:i + 1] = [graph, "-fps_mode", "passthrough"]
                        pipelines.append(Pipeline(capture, enc, zero_copy, filtered, out_w, out_h,
                                                  params.fps, params.bitrate, skip_duplicates=True,
                                                  gdi=replace(gdi, thin_repeats=True)))
                pipelines.append(Pipeline(capture, enc, zero_copy, args, out_w, out_h,
                                          params.fps, params.bitrate, gdi=gdi))
    return pipelines


_ERROR_WORDS = ("error", "fail", "cannot", "could not", "unable", "denied", "invalid", "not supported",
                "unsupported", "no such", "not found", "unrecognized", "not available")
_CAPTURE_WORDS = {
    "ddagrab": ("ddagrab", "d3d11va", "duplication"),
    "gfxcapture": ("gfxcapture",),
    "gdigrab": ("gdigrab", "error opening input file pipe:0"),
    "x11grab": ("x11grab", "xcb"),
    "test": ("lavfi", "testsrc"),
}
_ENCODER_WORDS = {
    "h264_nvenc": ("nvenc", "nvidia", "cuda"),
    "h264_amf": ("amf",),
    "h264_qsv": ("qsv", "mfx", "libvpl"),
    "libx264": ("x264",),
    "h264_mf": ("h264_mf", "mft"),
    "libopenh264": ("openh264",),
}


def classify_failure(stderr: str, pipeline: Pipeline) -> str:
    """Guesses from ffmpeg's messages which half of a pipeline failed: "capture", "encoder"
    or "unknown". A capture failure also makes ffmpeg complain about the encoder ("could not
    open encoder before EOF"), so capture is checked first."""
    lines = [line.lower() for line in stderr.splitlines()]
    errors = [line for line in lines if any(word in line for word in _ERROR_WORDS)]
    if any(word in line for line in errors for word in _CAPTURE_WORDS.get(pipeline.capture, ())):
        return "capture"
    if any(word in line for line in errors for word in _ENCODER_WORDS.get(pipeline.encoder, ())):
        return "encoder"
    return "unknown"


class PipelinePlan:
    """Walks the candidate list; a failure also drops the candidates sharing its broken half."""

    def __init__(self, candidates: Sequence[Pipeline], prefer_key: str = "") -> None:
        self._all = list(candidates)
        self._queue: List[Pipeline] = []
        self.reset(prefer_key)

    def reset(self, prefer_key: str = "") -> None:
        self._queue = list(self._all)
        if prefer_key:
            preferred = [p for p in self._queue if p.key == prefer_key]
            self._queue = preferred + [p for p in self._queue if p.key != prefer_key]

    def __len__(self) -> int:
        return len(self._queue)

    def next(self) -> Optional[Pipeline]:
        return self._queue[0] if self._queue else None

    def fail(self, pipeline: Pipeline, stderr: str = "") -> str:
        """Removes the failed pipeline (and its doomed relatives); returns the diagnosis."""
        cause = classify_failure(stderr, pipeline)
        self._queue = [p for p in self._queue if p is not pipeline]
        if pipeline.skip_duplicates:
            # A filter initialization failure can also mention the input or encoder.
            # Always try the unfiltered software path before excluding either.
            return cause
        if cause == "capture":
            self._queue = [p for p in self._queue if p.capture != pipeline.capture]
        elif cause == "encoder" and not pipeline.zero_copy:
            # A zero-copy failure may just be the GPU path; the CPU path gets its own try.
            self._queue = [p for p in self._queue if p.encoder != pipeline.encoder]
        return cause


# ---- the encoder process ------------------------------------------------------------------------------
class EncoderProcess:
    """Runs one pipeline and reports its output through on_item(config or frame).

    on_item is called on the reader thread; if it raises, reading stops and `error` holds
    the exception (this is how a dead client connection ends the encoder).
    """

    def __init__(self, ffmpeg_path: str, pipeline: Pipeline,
                 on_item: Callable[[Union[VideoConfig, VideoFrame]], None],
                 on_log: Optional[Callable[[str], None]] = None,
                 on_exit: Optional[Callable[[], None]] = None) -> None:
        self.pipeline = pipeline
        self.command = [ffmpeg_path] + pipeline.args
        self.frames = 0
        self.error: Optional[BaseException] = None
        self._on_item = on_item
        self._on_log = on_log
        self._on_exit = on_exit
        self._proc: Optional[subprocess.Popen] = None
        self._capture_proc: Optional[subprocess.Popen] = None
        self._tail: Deque[str] = collections.deque(maxlen=60)
        self._threads: List[threading.Thread] = []
        self._finished = threading.Event()
        self._stopping = False

    def start(self) -> None:
        if self._stopping:
            raise OSError("encoder start was cancelled")
        capture = self.pipeline.gdi
        source = subprocess.DEVNULL
        if capture is not None:
            self._capture_proc = subprocess.Popen(capture.command(), stdin=subprocess.DEVNULL,
                                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                                  creationflags=_popen_flags())
            source = self._capture_proc.stdout
        try:
            if self._stopping:
                raise OSError("encoder start was cancelled")
            self._proc = subprocess.Popen(self.command, stdin=source, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, bufsize=0, creationflags=_popen_flags(realtime=True))
        except OSError:
            self.stop()
            raise
        finally:
            # Keep only FFmpeg's read handle. Closing the parent duplicate makes
            # the worker see BrokenPipe immediately on encoder exit.
            if self._capture_proc is not None:
                self._capture_proc.stdout.close()
        if self._stopping:
            self.stop()
            raise OSError("encoder start was cancelled")
        readers = [(self._read_stdout, "ffmpeg-out"), (self._read_stderr, "ffmpeg-err")]
        if self._capture_proc is not None:
            readers.append((self._read_capture_stderr, "gdi-err"))
        for target, name in readers:
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    @property
    def alive(self) -> bool:
        """True while ffmpeg is running and its output is still being read."""
        return self._proc is not None and self._proc.poll() is None and not self._finished.is_set()

    @property
    def returncode(self) -> Optional[int]:
        return self._proc.poll() if self._proc else None

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    @property
    def capture_returncode(self) -> Optional[int]:
        return self._capture_proc.poll() if self._capture_proc is not None else None

    @property
    def capture_pid(self) -> Optional[int]:
        return self._capture_proc.pid if self._capture_proc is not None else None

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._tail)

    def terminate(self) -> None:
        self._stopping = True
        for proc in (self._proc, self._capture_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def stop(self) -> None:
        self.terminate()
        procs = [proc for proc in (self._proc, self._capture_proc) if proc is not None]
        for proc in procs:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    pass
        current = threading.current_thread()
        for thread in self._threads:
            if thread is not current:
                thread.join(timeout=3)
        for proc in procs:
            for stream in (proc.stdout, proc.stderr):
                # If termination timed out and a reader may still be blocked,
                # closing it here would wait for that read rather than bound stop.
                if proc.poll() is not None and stream:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _read_stdout(self) -> None:
        demuxer = NativeReader() if self.pipeline.encoder == "native_mf" else FlvDemuxer()
        stream = self._proc.stdout
        try:
            while True:
                chunk = stream.read(262144)
                if not chunk:
                    break
                for item in demuxer.feed(chunk):
                    if isinstance(item, VideoFrame):
                        self.frames += 1
                    self._on_item(item)
        except FlvError as exc:
            self._tail.append("DeckDisplay: bad encoder output: %s" % exc)
            self.error = exc
        except (OSError, ValueError) as exc:
            if not self._stopping:
                self.error = exc
        except Exception as exc:  # noqa: BLE001 - whatever on_item raised ends this encoder
            self.error = exc
        finally:
            self._finished.set()
            if self._on_exit:
                self._on_exit()

    def _read_stderr(self) -> None:
        self._read_log(self._proc.stderr)

    def _read_capture_stderr(self) -> None:
        self._read_log(self._capture_proc.stderr)

    def _read_log(self, stream) -> None:
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                self._tail.append(line)
                if self._on_log:
                    self._on_log(line)
        except (OSError, ValueError):
            pass
