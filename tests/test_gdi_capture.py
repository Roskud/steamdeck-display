import ctypes
import io
from threading import Event
from types import SimpleNamespace

import pytest

from deckdisplay_host import gdi_capture as g


def _config(**kwargs):
    config = dict(device=r"\\.\DISPLAY6", x=-7, y=12, width=2, height=2, fps=30, draw_cursor=True)
    config.update(kwargs)
    return SimpleNamespace(**config)


class _Gdi:
    def __init__(self):
        self.calls = []
        self.bitmap = (ctypes.c_ubyte * 16)(*range(16))
        self.flags = g._CURSOR_SHOWING
        self.monitor = 81
        self.blt_ok = True
        self.select_result = 23

    def set_dpi(self, handle):
        self.calls.append(("dpi", handle))
        return 17

    def monitor_from_rect(self, rect, flags):
        assert flags == 0
        q = rect._obj
        assert (q.left, q.top, q.right, q.bottom) == (-7, 12, -5, 14)
        return self.monitor

    def monitor_info(self, monitor, ptr):
        assert monitor == self.monitor
        assert ptr._obj.cbSize == ctypes.sizeof(g._MonitorInfo)
        ptr._obj.szDevice = r"\\.\DISPLAY6"
        ptr._obj.rcMonitor = g._Rect(-10, 0, 0, 20)
        return 1

    def display_dc(self, driver, device, output, init):
        assert driver == device == r"\\.\DISPLAY6" and not output and not init
        return 21

    def create_dc(self, dc):
        if dc is None:
            return 25
        assert dc == 21
        return 22

    def create_dib(self, dc, info, colors, bits, section, offset):
        h = info._obj.bmiHeader
        assert (h.biSize, h.biWidth, h.biHeight, h.biPlanes, h.biBitCount, h.biCompression) == (40, 2, -2, 1, 32, 0)
        assert colors == 0 and section is None and offset == 0
        bits._obj.value = ctypes.addressof(self.bitmap)
        return 24

    def select_object(self, dc, obj):
        self.calls.append(("select", dc, obj))
        return self.select_result

    def delete_object(self, obj):
        self.calls.append(("delete", obj))
        return 1

    def delete_dc(self, dc):
        self.calls.append(("delete_dc", dc))
        return 1

    def release_dc(self, hwnd, dc):
        self.calls.append(("release_dc", hwnd, dc))
        return 1

    def bit_blt(self, *args):
        self.calls.append(("blt", *args))
        return self.blt_ok

    def flush(self):
        self.calls.append(("flush",))
        return 1

    def cursor_info(self, ptr):
        ci = ptr._obj
        assert ci.cbSize == ctypes.sizeof(g._CursorInfo)
        ci.flags = self.flags
        ci.hCursor = 61
        ci.ptScreenPos = g._Point(-6, 12)
        self.calls.append(("cursor",))
        return 1

    def icon_info(self, cursor, ptr):
        assert cursor == 61
        ptr._obj.xHotspot = 2
        ptr._obj.yHotspot = 1
        ptr._obj.hbmMask = 62
        ptr._obj.hbmColor = 63
        return 1

    def draw_icon(self, *args):
        self.calls.append(("draw", *args))
        return 1


def test_frame_uses_only_srccopy_flushes_and_releases_owned_objects(monkeypatch):
    api = _Gdi()
    monkeypatch.setattr(g, "_Windows", lambda: api)
    stop = Event()

    class Pipe(io.BytesIO):
        def write(self, data):
            assert api.calls[-1] == ("flush",)
            n = super().write(data[:4])
            if self.tell() == 16:
                stop.set()
            return n

    p = Pipe()
    g.capture_frames(_config(), p, stop)
    assert p.getvalue() == bytes(range(16))
    assert not p.closed
    assert api.calls == [
        ("dpi", -4), ("select", 22, 24),
        ("blt", 22, 0, 0, 2, 2, 21, 3, 12, 0x00CC0020),
        ("cursor",), ("delete", 63), ("delete", 62),
        ("select", 22, 23), ("select", 25, 24),
        ("draw", 25, -1, -1, 61, 0, 0, 0, None, 3),
        ("select", 25, 23), ("select", 22, 24), ("flush",),
        ("delete_dc", 25),
        ("select", 22, 23), ("delete", 24), ("delete_dc", 22), ("delete_dc", 21), ("dpi", 17),
    ]


@pytest.mark.parametrize("flags,draw", [(0, True), (3, True), (1, False)])
def test_hidden_suppressed_or_disabled_cursor_is_never_drawn(monkeypatch, flags, draw):
    api = _Gdi()
    api.flags = flags
    monkeypatch.setattr(g, "_Windows", lambda: api)

    class ClosedPipe:
        def write(self, data):
            raise BrokenPipeError

    g.capture_frames(_config(draw_cursor=draw), ClosedPipe(), Event())
    assert ("cursor",) in api.calls if draw else ("cursor",) not in api.calls
    assert not [event for event in api.calls if event[0] == "draw"]
    assert api.calls[-3:] == [("delete_dc", 22), ("delete_dc", 21), ("dpi", 17)]


def test_select_object_failure_cleans_unselected_dib_and_dcs(monkeypatch):
    api = _Gdi()
    api.select_result = g._HGDI_ERROR
    monkeypatch.setattr(g, "_Windows", lambda: api)
    monkeypatch.setattr(g, "_win_error", lambda n: OSError(n))
    with pytest.raises(OSError, match="SelectObject"):
        g.capture_frames(_config(), io.BytesIO(), Event())
    assert api.calls[-4:] == [("delete", 24), ("delete_dc", 22), ("delete_dc", 21), ("dpi", 17)]


def test_monitor_move_aborts_and_releases_dc(monkeypatch):
    api = _Gdi()
    monkeypatch.setattr(g, "_Windows", lambda: api)
    clock = iter((0.0, 0.0, 0.0, 1.01))
    monkeypatch.setattr(g.time, "perf_counter", lambda: next(clock))

    class SimulatedStop:
        def is_set(self):
            return False

        def wait(self, seconds):
            assert seconds == pytest.approx(1 / 30)
            api.monitor += 1
            return False

    with pytest.raises(OSError, match="monitor changed"):
        g.capture_frames(_config(draw_cursor=False), io.BytesIO(), SimulatedStop())
    assert len([c for c in api.calls if c[0] == "blt"]) == 1
    assert api.calls[-2:] == [("delete_dc", 21), ("dpi", 17)]


def test_wrong_monitor_never_opens_a_dc(monkeypatch):
    api = _Gdi()
    monkeypatch.setattr(g, "_Windows", lambda: api)
    with pytest.raises(OSError, match="Selected display changed"):
        g.capture_frames(_config(device="another"), io.BytesIO(), Event())
    assert api.calls == [("dpi", -4), ("dpi", 17)]


def test_partial_pipe_write_stops_when_event_set():
    stop = Event()

    class Pipe:
        def write(self, data):
            stop.set()
            return 1

    assert not g._write_frame(Pipe(), memoryview(b"abcd"), stop)


@pytest.mark.parametrize("options", [dict(width=0), dict(height=-1), dict(fps=0), dict(fps=float("nan"))])
def test_bad_configuration_does_not_acquire_windows_resources(monkeypatch, options):
    monkeypatch.setattr(g, "_Windows", lambda: pytest.fail("acquired resources"))
    with pytest.raises(ValueError):
        g.capture_frames(_config(**options), io.BytesIO(), Event())


@pytest.mark.skipif(g.sys.platform != "win32", reason="Windows GDI")
def test_windows_arrow_changes_pixels_on_independent_dc():
    api = g._Windows()
    load = ctypes.WinDLL("user32").LoadCursorW
    load.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    load.restype = ctypes.c_void_p
    arrow = load(None, 32512)
    assert arrow

    def cursor(ptr):
        ci = ptr._obj
        ci.flags, ci.hCursor = g._CURSOR_SHOWING, arrow
        ci.ptScreenPos.x = ci.ptScreenPos.y = 8
        return 1

    api.cursor_info = cursor
    dc, overlay = api.create_dc(None), api.create_dc(None)
    info = g._BitmapInfo()
    info.bmiHeader.biSize = ctypes.sizeof(g._BitmapInfoHeader)
    info.bmiHeader.biWidth, info.bmiHeader.biHeight = 64, -64
    info.bmiHeader.biPlanes, info.bmiHeader.biBitCount = 1, 32
    bits = g._HANDLE()
    bmp = api.create_dib(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
    try:
        assert dc and overlay and bmp and bits.value
        original = g._select_bitmap(api, dc, bmp)
        ctypes.memset(bits, 128, 64 * 64 * 4)
        cfg = _config(width=64, height=64, x=0, y=0)
        g._draw_cursor(api, dc, cfg, overlay, bmp, original)
        assert api.flush()
        assert any(v != 128 for v in ctypes.string_at(bits, 64 * 64 * 4)[::4])
        assert api.select_object(dc, original) == bmp
    finally:
        api.delete_dc(overlay)
        api.delete_dc(dc)
        api.delete_object(bmp)


def test_idle_gate_forwards_the_first_changed_pixel_and_heartbeat():
    data = memoryview(bytearray(4096))
    gate = g._IdleGate(60)
    sent = [i for i in range(120) if gate.send(data)]
    assert sent[0] == 0 and len(sent) <= 35
    assert max(y - x for x, y in zip(sent, sent[1:])) <= 4
    for pos in (0, 2048, 4095):
        data[pos] ^= 1
        assert gate.send(data)
        data[pos] ^= 1
        assert gate.send(data)
        for _ in range(40):
            gate.send(data)
    for i in range(120):
        data[-1] ^= 1
        assert gate.send(data)
