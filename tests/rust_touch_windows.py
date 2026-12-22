"""Hosted-only native-touch acceptance for the packaged DeckDisplay Windows host.

    python tests/rust_touch_windows.py path/to/DeckDisplay.exe [--extend]

Default is mirror (no driver required). --extend uses the single compatible,
parked MttVDD monitor installed by DeckDisplay. This test never installs a driver.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from deckdisplay_host import displays, protocol, winapi  # noqa: E402
from fake_client import FakeClient  # noqa: E402

WM_POINTERDOWN, WM_POINTERUP, WM_PAINT = 0x0246, 0x0247, 0x000F
PT_TOUCH = 2
LRESULT = ctypes.c_ssize_t
FIXTURE_W, FIXTURE_H = 320, 220


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def hosted_only():
    require(
        os.name == "nt" and os.getenv("GITHUB_ACTIONS") == "true"
        and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted",
        "Native touch smoke may run only on a disposable GitHub-hosted Windows desktop",
    )


def signed_word(value):
    return ctypes.c_short(value & 0xFFFF).value


def normal_pixel(offset, size):
    edge = size - 1
    require(0 <= offset <= edge and edge != 0, "tap is outside the capture screen")
    return (offset * 65535 + edge // 2) // edge


class CursorInfo(ctypes.Structure):
    _fields_ = [
        ("size", W.DWORD), ("flags", W.DWORD), ("handle", W.HANDLE), ("point", W.POINT),
    ]


def win32():
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    # The host also uses per-monitor awareness. Client, cursor and native
    # pointer screen coordinates must all refer to the same physical pixels.
    user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    user.GetCursorPos.argtypes = [ctypes.POINTER(W.POINT)]
    user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user.GetCursorInfo.argtypes = [ctypes.POINTER(CursorInfo)]
    user.WindowFromPoint.argtypes = [W.POINT]
    user.WindowFromPoint.restype = W.HWND
    return user


def cursor_position(user):
    point = W.POINT()
    require(user.GetCursorPos(ctypes.byref(point)), "GetCursorPos failed")
    return point.x, point.y


def cursor_flags(user):
    info = CursorInfo()
    info.size = ctypes.sizeof(info)
    # Cursor suppression and visibility are Windows-owned. Report this
    # observation without requiring a visible cursor in a headless-ish VM.
    return hex(info.flags) if user.GetCursorInfo(ctypes.byref(info)) else "unavailable"


class TouchWindow:
    def __init__(self, user, x, y):
        gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        proc_type = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

        class WindowClass(ctypes.Structure):
            _fields_ = [
                ("style", W.UINT), ("proc", proc_type), ("class_extra", ctypes.c_int),
                ("window_extra", ctypes.c_int), ("instance", W.HINSTANCE), ("icon", W.HICON),
                ("cursor", W.HANDLE), ("background", W.HBRUSH), ("menu", W.LPCWSTR), ("name", W.LPCWSTR),
            ]

        class Paint(ctypes.Structure):
            _fields_ = [
                ("dc", W.HDC), ("erase", W.BOOL), ("rect", W.RECT),
                ("restore", W.BOOL), ("update", W.BOOL), ("reserved", ctypes.c_byte * 32),
            ]

        self.user = user
        self.events = []
        self.paint_phase = 0
        self.callback_error = None

        def bind(lib, name, returns, *args):
            fn = getattr(lib, name)
            fn.argtypes = list(args)
            fn.restype = returns
            return fn

        self.def_proc = bind(user, "DefWindowProcW", LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        pointer_type = bind(user, "GetPointerType", W.BOOL, W.UINT, ctypes.POINTER(W.UINT))
        begin_paint = bind(user, "BeginPaint", W.HDC, W.HWND, ctypes.POINTER(Paint))
        end_paint = bind(user, "EndPaint", W.BOOL, W.HWND, ctypes.POINTER(Paint))
        fill_rect = bind(user, "FillRect", ctypes.c_int, W.HDC, ctypes.POINTER(W.RECT), W.HBRUSH)
        brush = bind(gdi, "CreateSolidBrush", W.HBRUSH, W.DWORD)
        self.delete_brush = bind(gdi, "DeleteObject", W.BOOL, W.HANDLE)
        self.brushes = [brush(0x484825), brush(0x875B24)]
        self.get_message = bind(user, "PeekMessageW", W.BOOL, ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
        self.dispatch = bind(user, "DispatchMessageW", LRESULT, ctypes.POINTER(W.MSG))
        self.invalidate = bind(user, "InvalidateRect", W.BOOL, W.HWND, ctypes.POINTER(W.RECT), W.BOOL)
        self.destroy = bind(user, "DestroyWindow", W.BOOL, W.HWND)
        self.unregister = bind(user, "UnregisterClassW", W.BOOL, W.LPCWSTR, W.HINSTANCE)
        register = bind(user, "RegisterClassW", W.WORD, ctypes.POINTER(WindowClass))
        create = bind(user, "CreateWindowExW", W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      W.HWND, W.HMENU, W.HINSTANCE, ctypes.c_void_p)
        self.instance = bind(kernel, "GetModuleHandleW", W.HINSTANCE, W.LPCWSTR)(None)
        self.class_name = "DeckDisplayTouchFixture_%d" % os.getpid()
        self.registered = False
        self.hwnd = None
        try:
            require(all(self.brushes), "could not allocate fixture brushes")

            @proc_type
            def procedure(hwnd, msg, wparam, lparam):
                try:
                    if msg in (WM_POINTERDOWN, WM_POINTERUP):
                        pointer = wparam & 0xFFFF
                        kind = W.UINT()
                        if pointer_type(pointer, ctypes.byref(kind)) and kind.value == PT_TOUCH:
                            self.events.append((msg, pointer, signed_word(lparam), signed_word(lparam >> 16)))
                            # Do not let this fixture promote the touch to a mouse.
                            return 0
                    elif msg == WM_PAINT:
                        paint = Paint()
                        dc = begin_paint(hwnd, ctypes.byref(paint))
                        try:
                            if dc:
                                fill_rect(dc, ctypes.byref(paint.rect), self.brushes[self.paint_phase])
                        finally:
                            end_paint(hwnd, ctypes.byref(paint))
                        return 0
                except Exception as exc:
                    self.callback_error = exc
                return self.def_proc(hwnd, msg, wparam, lparam)

            self.procedure = procedure  # Windows owns its address until class destruction.
            wc = WindowClass(0, procedure, 0, 0, self.instance, None, None, None, None, self.class_name)
            require(register(ctypes.byref(wc)), f"RegisterClassW failed: {ctypes.get_last_error()}")
            self.registered = True
            # WS_EX_TOPMOST | WS_EX_TOOLWINDOW, WS_POPUP | WS_VISIBLE.
            self.hwnd = create(0x00000088, self.class_name, "DeckDisplay native touch fixture", 0x90000000,
                               x, y, FIXTURE_W, FIXTURE_H, None, None, self.instance, None)
            require(self.hwnd, f"CreateWindowExW failed: {ctypes.get_last_error()}")
        except BaseException:
            self.close()
            raise

    def step(self):
        self.paint_phase ^= 1
        self.invalidate(self.hwnd, None, False)
        msg = W.MSG()
        while self.get_message(ctypes.byref(msg), None, 0, 0, 1):
            self.dispatch(ctypes.byref(msg))
        if self.callback_error:
            raise self.callback_error
        time.sleep(0.018)

    def close(self):
        if self.hwnd:
            self.destroy(self.hwnd)
            self.hwnd = None
        if self.registered:
            self.unregister(self.class_name, self.instance)
            self.registered = False
        for handle in self.brushes:
            if handle:
                self.delete_brush(handle)
        self.brushes = []


def screens():
    return displays.list_displays(include_dxgi=False)


def wait_until(predicate, seconds, proc, step):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and proc.poll() is None:
        result = predicate()
        if result:
            return result
        step()
    return None


def move_virtual_below(target, primary):
    """Move only the owned virtual output, as Windows display settings would."""
    mode = winapi.DEVMODEW()
    mode.dmSize = ctypes.sizeof(mode)
    require(winapi.user32.EnumDisplaySettingsW(target.device, winapi.ENUM_CURRENT_SETTINGS,
                                               ctypes.byref(mode)),
            "could not read the virtual display mode")
    mode.dmPositionX = primary.x
    mode.dmPositionY = primary.y + primary.height
    mode.dmFields |= 0x00000020  # DM_POSITION; keep every other current mode field.
    result = winapi.user32.ChangeDisplaySettingsExW(
        target.device, ctypes.byref(mode), None, winapi.CDS_UPDATEREGISTRY, None)
    require(result == 0, f"Windows rejected virtual-display placement below primary: {result}")


def verify_layout_restart(exe, profile, primary, baseline):
    settings_path = profile / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    layout = settings.get("virtual_display_layout")
    require(layout and layout.get("placement") == "below",
            f"Stop did not persist the user-selected below placement: {layout}")
    expected = (primary.x, primary.y + primary.height)
    require((layout.get("abs_x"), layout.get("abs_y")) == expected,
            f"saved virtual position {layout.get('abs_x')},{layout.get('abs_y')} != {expected}")

    log = profile / "layout-restart.log"
    proc = None
    with FakeClient(refresh=60) as peer:
        try:
            proc = subprocess.Popen([
                str(exe), "--headless", "--connect", f"127.0.0.1:{peer.port}",
                "--fps", "30", "--duration", "45", "--log-file", str(log),
            ], env=dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(profile)))
            require(wait_until(lambda: peer.configs and peer.frames, 26, proc,
                               lambda: time.sleep(.075)),
                    "restart with the saved layout did not start video")
            candidates = [d for d in screens() if not d.primary and d.device not in baseline]
            require(len(candidates) == 1, "restart did not activate exactly one owned virtual monitor")
            target = candidates[0]
            require((target.x, target.y) == expected,
                    f"restart reset virtual position to {target.x},{target.y}; expected below at {expected}")
            require((target.width, target.height) == (1280, 800),
                    "restart changed the saved virtual mode")
            require(next(d for d in screens() if d.primary).x == primary.x
                    and next(d for d in screens() if d.primary).y == primary.y,
                    "physical primary monitor moved during layout restore")
            peer.bye("user")
            require(proc.wait(timeout=12) == 0, "layout restart host did not stop cleanly")
            deadline = time.monotonic() + 8
            while {d.device for d in screens()} != baseline and time.monotonic() < deadline:
                time.sleep(.075)
            require({d.device for d in screens()} == baseline,
                    "layout restart left the virtual display attached")
            print(f"RESULT PASS MttVDD layout: below at {expected} survived full host restart", flush=True)
        except Exception:
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace")[-6000:], flush=True)
            raise
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    peer.bye("user")
                except OSError:
                    pass
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=8)


def run_touch(user, exe, profile, extend):
    log = profile / "deckdisplay.log"
    monitors = screens()
    primary, = [display for display in monitors if display.primary]
    previous_virtual = {display.hmonitor for display in monitors if display.virtual}
    require(not extend or not previous_virtual, "unexpected virtual monitors before isolated test")
    original_cursor = cursor_position(user)
    window = None
    proc = None
    down = False
    (profile / "settings.json").write_text(json.dumps({
        "allow_input": True, "touch_mode": "touch", "draw_cursor": True,
        "virtual_display": extend, "auto_update": False,
    }), encoding="utf-8")
    env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(profile))
    if extend:
        env.pop("DECKDISPLAY_VDD_TARGET", None)
    label = "MttVDD" if extend else "mirror"
    baseline = {display.device for display in monitors}
    with FakeClient(refresh=60) as peer:
        try:
            argv = [str(exe), "--headless", "--connect", f"127.0.0.1:{peer.port}",
                    "--fps", "30", "--duration", "45", "--log-file", str(log)]
            if not extend:
                argv.append("--mirror")
            proc = subprocess.Popen(argv, env=env)
            if extend:
                # The first enumerated monitor can still have its initial mode.
                # Sample the capture geometry only after the video path starts.
                require(wait_until(lambda: peer.configs and peer.frames, 26, proc, lambda: time.sleep(.075)),
                        f"{label} did not start video")
                candidates = [d for d in screens() if not d.primary and d.device not in baseline]
                require(len(candidates) == 1, "expected exactly one new secondary monitor")
                target = candidates[0]
                identity = (target.name + target.adapter_name).lower()
                require("mtt" in identity or "virtual display driver" in identity,
                        "unexpected virtual display driver")
                cfg = peer.configs[-1]
                require((target.width, target.height) == (cfg["width"], cfg["height"]) == (1280, 800),
                        f"unexpected {label} geometry: {target.width}x{target.height} vs "
                        f"video {cfg['width']}x{cfg['height']}")
            else:
                target = primary

            left, top = target.x + 82, target.y + 82
            require(target.width >= 82 + FIXTURE_W and target.height >= 82 + FIXTURE_H,
                    "capture monitor too small for native touch fixture")
            window = TouchWindow(user, left, top)
            require(wait_until(lambda: peer.configs and len(peer.frames) >= 8, 12, proc, window.step),
                    "packaged host did not send frames from the fixture monitor")
            require(any((d.hmonitor, d.device, d.x, d.y, d.width, d.height) ==
                        (target.hmonitor, target.device, target.x, target.y, target.width, target.height)
                        for d in screens()), "monitor geometry changed before native tap")
            # Establish the tap target and hardware-pointer park position separately.
            tap = (left + 145, top + 92)
            park = (primary.x + 28, primary.y + 48)
            require(user.WindowFromPoint(W.POINT(*tap)) == window.hwnd,
                    f"tap target {tap} is not the native fixture window")
            require(user.SetCursorPos(*park), "could not park the desktop pointer")
            require(cursor_position(user) == park, "Windows did not park the pointer")
            nx, ny = normal_pixel(tap[0] - target.x, target.width), normal_pixel(tap[1] - target.y, target.height)
            before = cursor_flags(user)
            peer.send_input([protocol.InputEvent(1, 0, 1, nx, ny)])
            down = True

            def check_pointer():
                window.step()
                position = cursor_position(user)
                require(position == park, f"native touch moved the desktop pointer from {park} to {position}")

            def native_event(message):
                return next((event for event in window.events if event[0] == message), None)

            pdown = wait_until(lambda: native_event(WM_POINTERDOWN), 4, proc, check_pointer)
            require(pdown, "tap did not deliver WM_POINTERDOWN of type PT_TOUCH")
            during = cursor_flags(user)
            peer.send_input([protocol.InputEvent(3, 0, 0, nx, ny)])
            down = False
            pup = wait_until(lambda: native_event(WM_POINTERUP), 4, proc, check_pointer)
            require(pup, "tap did not deliver WM_POINTERUP of type PT_TOUCH")
            require(pdown[1] == pup[1], f"tap pointer IDs differ: {pdown} vs {pup}")
            require(all(abs(a - b) <= 1 for event in (pdown, pup) for a, b in zip(event[2:], tap)),
                    f"native tap delivered at the wrong actual point: wanted {tap}; got {pdown}, {pup}")
            check_pointer()
            after = cursor_flags(user)
            if extend:
                # Exercise the same user topology change that used to be lost.
                # The touch fixture belongs to the old coordinates and is no longer needed.
                window.close()
                window = None
                move_virtual_below(target, primary)
                expected = (primary.x, primary.y + primary.height)
                moved = wait_until(
                    lambda: next((d for d in screens()
                                  if not d.primary and d.device not in baseline
                                  and (d.x, d.y) == expected), None),
                    8, proc, lambda: time.sleep(.075))
                require(moved is not None, "virtual display did not move below the primary monitor")
                previous_frames = len(peer.frames)
                require(wait_until(lambda: len(peer.frames) >= previous_frames + 3, 8, proc,
                                   lambda: time.sleep(.075)),
                        "video stopped after moving the virtual display below primary")
            peer.bye("user")
            require(proc.wait(timeout=12) == 0, "packaged host did not cleanly stop after native touch")
            if extend:
                deadline = time.monotonic() + 5
                while {d.device for d in screens()} != baseline:
                    require(time.monotonic() < deadline, "touch fixture's virtual display was left attached")
                    window.step()
            print(f"RESULT PASS {label}: "
                  f"native down/up at {tap}, desktop pointer stationary at {park}; "
                  f"cursor flags (before/during/after) {before}/{during}/{after}", flush=True)
        except Exception:
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace")[-6000:], flush=True)
            raise
        finally:
            if down:
                try:
                    peer.send_input([protocol.InputEvent(4, 0, 0, 0, 0)])
                except OSError:
                    pass
            if proc is not None and proc.poll() is None:
                try:
                    peer.bye("user")
                except OSError:
                    pass
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=8)
            if window is not None:
                window.close()
            user.SetCursorPos(*original_cursor)
            if extend and {d.device for d in screens()} != baseline:
                raise AssertionError("display topology did not return to baseline after touch probe")
    if extend:
        verify_layout_restart(exe, profile, primary, baseline)


def main():
    hosted_only()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    parser.add_argument("--extend", action="store_true", help="probe an explicitly selected virtual display")
    options = parser.parse_args()
    exe = options.exe.resolve(strict=True)
    require((exe.parent / "deckdisplay-video.exe").exists(), "expected the packaged DeckDisplay host")
    with tempfile.TemporaryDirectory(prefix="deckdisplay-touch-") as work:
        run_touch(win32(), exe, Path(work), options.extend)


if __name__ == "__main__":
    main()
