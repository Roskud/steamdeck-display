"""Windows CPU capture that avoids CAPTUREBLT's visible cursor flicker.

The caller owns the raw encoder pipe and should stop/close its reader when
shutting down: an Event cannot interrupt an in-progress synchronous pipe write.
"""
from __future__ import annotations

import ctypes as C
import errno
import math
import sys
import time
from typing import BinaryIO, Protocol

SRCCOPY = 0x00CC0020
_DIB_RGB_COLORS = 0
_CURSOR_SHOWING = 1
_CURSOR_SUPPRESSED = 2
_DI_NORMAL = 3
_DPI_PM_V2 = -4
_HGDI_ERROR = C.c_void_p(-1).value

_HANDLE = C.c_void_p
_DWORD = C.c_uint32
_LONG = C.c_int32
_WORD = C.c_uint16
_BOOL = C.c_int32


class _Config(Protocol):
    x: int
    y: int
    width: int
    height: int
    fps: int
    draw_cursor: bool
    device: str


class _Stop(Protocol):
    def is_set(self) -> bool: ...
    def wait(self, timeout: float) -> bool: ...


class _Point(C.Structure):
    _fields_ = [("x", _LONG), ("y", _LONG)]


class _BitmapInfoHeader(C.Structure):
    _fields_ = [
        ("biSize", _DWORD), ("biWidth", _LONG), ("biHeight", _LONG),
        ("biPlanes", _WORD), ("biBitCount", _WORD), ("biCompression", _DWORD),
        ("biSizeImage", _DWORD), ("biXPelsPerMeter", _LONG), ("biYPelsPerMeter", _LONG),
        ("biClrUsed", _DWORD), ("biClrImportant", _DWORD),
    ]


class _BitmapInfo(C.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", _DWORD * 1)]


class _Rect(C.Structure):
    _fields_ = [("left", _LONG), ("top", _LONG), ("right", _LONG), ("bottom", _LONG)]


class _MonitorInfo(C.Structure):
    _fields_ = [("cbSize", _DWORD), ("rcMonitor", _Rect), ("rcWork", _Rect), ("dwFlags", _DWORD),
                ("szDevice", C.c_wchar * 32)]


class _CursorInfo(C.Structure):
    _fields_ = [("cbSize", _DWORD), ("flags", _DWORD), ("hCursor", _HANDLE), ("ptScreenPos", _Point)]


class _IconInfo(C.Structure):
    _fields_ = [
        ("fIcon", _BOOL), ("xHotspot", _DWORD), ("yHotspot", _DWORD),
        ("hbmMask", _HANDLE), ("hbmColor", _HANDLE),
    ]


def _win_error(name: str) -> OSError:
    # Not every GDI failure sets last-error; keep the API name in either case.
    code = C.get_last_error()
    if code:
        return OSError(code, f"{name}: {C.FormatError(code).strip()}")
    return OSError(f"{name} failed")


def _bind(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.restype = result
    fn.argtypes = args
    return fn


class _Windows:
    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows GDI capture is only available on Windows")
        u, g = (C.WinDLL(name, use_last_error=True) for name in ("user32", "gdi32"))
        self.set_dpi = _bind(u, "SetThreadDpiAwarenessContext", _HANDLE, _HANDLE)
        self.monitor_from_rect = _bind(u, "MonitorFromRect", _HANDLE, C.POINTER(_Rect), _DWORD)
        self.monitor_info = _bind(u, "GetMonitorInfoW", _BOOL, _HANDLE, C.POINTER(_MonitorInfo))
        self.display_dc = _bind(g, "CreateDCW", _HANDLE, C.c_wchar_p, C.c_wchar_p, _HANDLE, _HANDLE)
        self.create_dc = _bind(g, "CreateCompatibleDC", _HANDLE, _HANDLE)
        self.delete_dc = _bind(g, "DeleteDC", _BOOL, _HANDLE)
        self.create_dib = _bind(
            g, "CreateDIBSection", _HANDLE, _HANDLE, C.POINTER(_BitmapInfo), C.c_uint,
            C.POINTER(_HANDLE), _HANDLE, _DWORD,
        )
        self.select_object = _bind(g, "SelectObject", _HANDLE, _HANDLE, _HANDLE)
        self.delete_object = _bind(g, "DeleteObject", _BOOL, _HANDLE)
        self.bit_blt = _bind(
            g, "BitBlt", _BOOL, _HANDLE, C.c_int, C.c_int, C.c_int, C.c_int,
            _HANDLE, C.c_int, C.c_int, _DWORD,
        )
        self.flush = _bind(g, "GdiFlush", _BOOL)
        self.cursor_info = _bind(u, "GetCursorInfo", _BOOL, C.POINTER(_CursorInfo))
        self.icon_info = _bind(u, "GetIconInfo", _BOOL, _HANDLE, C.POINTER(_IconInfo))
        self.draw_icon = _bind(
            u, "DrawIconEx", _BOOL, _HANDLE, C.c_int, C.c_int, _HANDLE, C.c_int, C.c_int,
            C.c_uint, _HANDLE, C.c_uint,
        )


def _source_monitor(api, rect: _Rect) -> tuple:
    monitor = api.monitor_from_rect(C.byref(rect), 0)  # MONITOR_DEFAULTTONULL
    mi = _MonitorInfo()
    mi.cbSize = C.sizeof(mi)
    if not monitor or not api.monitor_info(monitor, C.byref(mi)):
        raise OSError("GDI capture monitor is no longer available")
    bounds = mi.rcMonitor
    if not (bounds.left <= rect.left < rect.right <= bounds.right
            and bounds.top <= rect.top < rect.bottom <= bounds.bottom):
        raise OSError("GDI capture rectangle is outside its monitor")
    if not mi.szDevice:
        raise OSError("Missing monitor device name")
    return (monitor, bounds.left, bounds.top, bounds.right, bounds.bottom, mi.szDevice)


def _select_bitmap(api, dc, bitmap):
    previous = api.select_object(dc, bitmap)
    if not previous or previous == _HGDI_ERROR:
        raise _win_error("SelectObject")
    return previous


def _draw_cursor(api, dc, config: _Config, cursor_dc, bmp, old_bmp) -> None:
    ci = _CursorInfo()
    ci.cbSize = C.sizeof(ci)
    if not api.cursor_info(C.byref(ci)) or not ci.hCursor:
        return
    if not (ci.flags & _CURSOR_SHOWING) or ci.flags & _CURSOR_SUPPRESSED:
        return
    ii = _IconInfo()
    if not api.icon_info(ci.hCursor, C.byref(ii)):
        return
    # GetIconInfo creates caller-owned copies. DrawIconEx only needs the cursor
    # handle and hotspot, so free the copies before drawing; never free hCursor.
    for bitmap in (ii.hbmColor, ii.hbmMask):
        if bitmap:
            api.delete_object(bitmap)
    x = ci.ptScreenPos.x - config.x - ii.xHotspot
    y = ci.ptScreenPos.y - config.y - ii.yHotspot
    if x < config.width and y < config.height:
        # Negative offsets are intentional: the destination DC's selected DIB
        # clips the left/top edges, preserving the visible part of the cursor.
        # Zero dimensions without DI_DEFAULTSIZE use the icon's actual size.
        # On an indirect adapter DrawIconEx can return success yet leave
        # alpha cursors invisible. Render into the same DIB on a memory DC
        # independent of the capture adapter. Never select it into both.
        _select_bitmap(api, dc, old_bmp)
        previous = _select_bitmap(api, cursor_dc, bmp)
        try:
            api.draw_icon(cursor_dc, x, y, ci.hCursor, 0, 0, 0, None, _DI_NORMAL)
        finally:
            _select_bitmap(api, cursor_dc, previous)
            _select_bitmap(api, dc, bmp)


def _write_frame(sink: BinaryIO, data: memoryview, stop: _Stop) -> bool:
    offset = 0
    while offset < len(data) and not stop.is_set():
        try:
            n = sink.write(data[offset:])
        except (BrokenPipeError, ValueError):
            return False  # encoder closed the read side or sink was closed
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EPIPE, errno.EBADF) or getattr(exc, "winerror", None) in (109, 232, 233):
                return False
            raise
        if n is None or n <= 0:
            return False
        offset += n
    return offset == len(data)


class _IdleGate:
    """Thin exact repeats before the raw pipe. Never delay a changed frame."""

    def __init__(self, fps: int):
        self.reference = None
        self.cooldown = 0
        self.interval = max(1, fps // 4)
        self.repeats = 0

    def send(self, pixels: memoryview) -> bool:
        if self.cooldown:
            self.cooldown -= 1
            return True
        if self.reference is None:
            self.reference = bytearray(pixels)
            self.repeats = 0
            return True
        if self.reference != pixels:
            # During motion avoid copying every frame into a comparison buffer.
            self.reference = None
            self.cooldown = self.interval - 1
            return True
        self.repeats += 1
        return self.repeats <= 4 or self.repeats % 4 == 0


def capture_frames(config: _Config, sink: BinaryIO, stop: _Stop, probe=None) -> None:
    """Write tightly packed top-down BGR0 frames until stopped or the pipe closes.

    Coordinates are screen pixels (including negative virtual desktop origins).
    FFmpeg's bgr0 format ignores the fourth byte of each DIB pixel. The sink is
    unbuffered and remains caller-owned even on failure. Call on the producer
    thread; the DPI context and all GDI objects belong to that thread.
    """
    w, h, fps = config.width, config.height, config.fps
    if not (0 < w <= 0x7FFFFFFF and 0 < h <= 0x7FFFFFFF and w * h * 4 <= 0xFFFFFFFF):
        raise ValueError("Invalid GDI frame size")
    if fps <= 0 or not math.isfinite(fps):
        raise ValueError("Invalid GDI frame rate")
    if stop.is_set():
        return
    api = _Windows()
    dpi = api.set_dpi(_DPI_PM_V2)
    if not dpi:
        raise _win_error("SetThreadDpiAwarenessContext")
    desktop = dc = cursor_dc = bmp = old_bmp = None
    data = None
    try:
        rect = _Rect(config.x, config.y, config.x + w, config.y + h)
        monitor = _source_monitor(api, rect)
        # A desktop DC spans every output, including unrelated fullscreen
        # games. Read only the chosen output, in that monitor's coordinates.
        device = monitor[-1]
        if device.casefold() != config.device.casefold():
            raise OSError("Selected display changed before GDI capture started")
        src_x, src_y = config.x - monitor[1], config.y - monitor[2]
        desktop = api.display_dc(device, device, None, None)
        if not desktop:
            raise _win_error("CreateDCW")
        dc = api.create_dc(desktop)
        if not dc:
            raise _win_error("CreateCompatibleDC")
        info = _BitmapInfo()
        header = info.bmiHeader
        header.biSize = C.sizeof(_BitmapInfoHeader)
        header.biWidth, header.biHeight = w, -h
        header.biPlanes, header.biBitCount = 1, 32
        bits = _HANDLE()
        bmp = api.create_dib(desktop, C.byref(info), _DIB_RGB_COLORS, C.byref(bits), None, 0)
        if not bmp or not bits.value:
            raise _win_error("CreateDIBSection")
        old_bmp = _select_bitmap(api, dc, bmp)
        if config.draw_cursor:
            cursor_dc = api.create_dc(None)
            if not cursor_dc:
                raise _win_error("CreateCompatibleDC(cursor)")
        data = memoryview((C.c_ubyte * (w * h * 4)).from_address(bits.value)).cast("B")
        gate = _IdleGate(fps) if getattr(config, "thin_repeats", False) else None
        period = 1.0 / fps
        deadline = time.perf_counter()
        monitor_check = deadline + 1.0
        while not stop.is_set():
            now = time.perf_counter()
            if probe is not None:
                probe.stage = "monitor check"
            if now >= monitor_check:
                if _source_monitor(api, rect) != monitor:
                    raise OSError("GDI capture monitor changed during streaming")
                monitor_check = now + 1.0
            if probe is not None:
                probe.stage = "BitBlt"
            if not api.bit_blt(dc, 0, 0, w, h, desktop, src_x, src_y, SRCCOPY):
                raise _win_error("BitBlt")
            if probe is not None:
                probe.stage = "cursor / GdiFlush"
            if config.draw_cursor:
                _draw_cursor(api, dc, config, cursor_dc, bmp, old_bmp)
            if not api.flush():
                raise _win_error("GdiFlush")
            if probe is not None:
                probe.stage = "encoder pipe"
            if (gate is None or gate.send(data)) and not _write_frame(sink, data, stop):
                break
            if probe is not None:
                probe.stage = "frame pacing"
                probe.progress = time.monotonic()
            # Keep a stable cadence, but never burst frames to catch up after
            # encoder backpressure or a slow capture.
            deadline += period
            now = time.perf_counter()
            if now > deadline:
                deadline = now
            if stop.wait(max(0.0, deadline - now)):
                break
    finally:
        if data is not None:
            data.release()
        if cursor_dc:
            api.delete_dc(cursor_dc)
        if old_bmp and api.select_object(dc, old_bmp) in (None, 0, _HGDI_ERROR):
            # Delete the memory DC first if the bitmap could not be deselected.
            api.delete_dc(dc)
            dc = None
        if bmp:
            api.delete_object(bmp)
        if dc:
            api.delete_dc(dc)
        if desktop:
            api.delete_dc(desktop)
        api.set_dpi(dpi)
