"""Smoke test of the packaged Windows build.

    python tests/exe_smoke.py host/dist/DeckDisplay/DeckDisplay.exe [screenshot.png]

Checks that the frozen program really works on its own: its diagnostics pass, it streams
the real screen to a client with the native helper, and its window opens
and paints. Exits non-zero on the first failure.
"""
import ctypes
import os
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fake_client import FakeClient  # noqa: E402


def check(condition, message):
    print(("ok    " if condition else "FAIL  ") + message, flush=True)
    if not condition:
        sys.exit(1)


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def selftest(exe, work, env):
    log = os.path.join(work, "selftest.log")
    proc = subprocess.run([exe, "--selftest", "--log-file", log], env=env, timeout=300)
    text = read(log)
    print(text)
    check(proc.returncode == 0 and "RESULT PASS" in text, "the packaged program passes its own diagnostics")
    check("DPI awareness: per-monitor" in text, "the executable's manifest makes it per-monitor DPI aware")
    check(os.path.join(os.path.dirname(exe), "deckdisplay-video.exe").lower() in text.lower(), "it uses the deckdisplay-video.exe shipped with it")


def headless_stream(exe, work, env):
    log = os.path.join(work, "headless.log")
    with FakeClient(width=1280, height=800, refresh=60) as client:
        # Mirror the real CI desktop via the same capture path used in the GUI.
        proc = subprocess.Popen([exe, "--headless", "--connect", "127.0.0.1:%d" % client.port, "--fps", "30",
                                 "--mirror", "--bitrate", "8",
                                 "--duration", "60", "--exit-when-ended", "--log-file", log], env=env)
        got = client.wait_frames(60, 120)
        if not got:
            proc.kill()
            print(read(log))
        check(got, "the packaged program streams the real screen (%d frames received)" % len(client.frames))
        client.bye("quit")
        try:
            code = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = None
        text = read(log)
        print(text[-3000:])
        check(code == 0, "it exits cleanly when the client quits (exit code %s)" % code)
        check("Traceback" not in text, "no Python errors in its log")
        import imageio_ffmpeg
        frames, width, height = client.decode_check(imageio_ffmpeg.get_ffmpeg_exe(),
                                                    os.path.join(work, "stream.h264"))
        check(frames >= 60 and width > 0, "the received video decodes: %d frames of %dx%d" % (frames, width, height))


def window(exe, work, env, screenshot):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
    user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_uint]

    proc = subprocess.Popen([exe, "--lang", "en"], env=env)
    try:
        hwnd = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and proc.poll() is None:
            hwnd = user32.FindWindowW(None, "DeckDisplay")
            if hwnd and user32.IsWindowVisible(hwnd):
                break
            time.sleep(0.5)
        check(proc.poll() is None, "the window process keeps running")
        check(bool(hwnd) and bool(user32.IsWindowVisible(hwnd)), "a visible window titled DeckDisplay appears")
        # Top-left corner and on top: the whole window must be on the screen to be photographed.
        user32.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0001 | 0x0040)  # TOPMOST, NOSIZE | SHOWWINDOW
        user32.SetForegroundWindow(hwnd)
        time.sleep(4.0)  # let it paint and let the service start up

        rect, origin = RECT(), POINT(0, 0)
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        user32.ClientToScreen(hwnd, ctypes.byref(origin))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        check(width >= 700 and height >= 500, "the window has a sensible size (%dx%d)" % (width, height))
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        screen_w, screen_h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
        check(origin.x + width <= screen_w and origin.y + height <= screen_h,
              "the window fits on the %dx%d screen (client area %dx%d at %d, %d)" % (screen_w, screen_h, width, height,
                                                                                   origin.x, origin.y))
        initial_size = (width, height)
        user32.SetWindowPos(hwnd, None, 0, 0, min(900, screen_w), min(650, screen_h), 0x0040)
        time.sleep(2.0)
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        check(width > initial_size[0] and height > initial_size[1],
              "the window is resizable and repaints at a larger size (%dx%d -> %dx%d)" %
              (initial_size[0], initial_size[1], width, height))

        from PIL import ImageGrab
        w = width & ~1
        shot = ImageGrab.grab((origin.x, origin.y, origin.x + w, origin.y + (height & ~1))).convert("RGB")
        raw = shot.tobytes()
        if screenshot:
            shot.save(screenshot)
        check(len(raw) == w * (height & ~1) * 3, "the window could be photographed")

        def pixel(x, y):
            i = (y * w + x) * 3
            return raw[i], raw[i + 1], raw[i + 2]

        def near(colour, expected, tolerance=10):
            return all(abs(a - b) <= tolerance for a, b in zip(colour, expected))

        from deckdisplay_host import theme

        def rgb(colour):
            return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))

        header, body = pixel(w // 2, 12), pixel(8, height - 60)
        print("      header pixel %s, body pixel %s" % (header, body))
        check(near(header, rgb(theme.BG)), "the window is painted in the interface's own dark colour")
        check(near(body, rgb(theme.BG)), "all the way down")
        # The 760x550 logical layout scales with the client area; search the
        # complete scaled logo rather than a fixed number of physical pixels.
        logo_w = min(w, round(120 * width / 760))
        logo_h = min(height, round(100 * height / 550))
        accent = [pixel(x, y) for y in range(0, logo_h, 2) for x in range(0, logo_w, 2)]
        check(any(near(p, rgb(theme.ACCENT), 24) for p in accent), "the branded application icon is in the header")
    finally:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    text = read(os.path.join(env["DECKDISPLAY_CONFIG_DIR"], "deckdisplay.log"))
    print(text[-2000:])
    check("Traceback" not in text, "no Python errors in the window's log")
    check("windows-media-foundation" in text, "the window's engine started and found the native helper")


def main():
    exe = os.path.abspath(sys.argv[1])
    screenshot = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 else ""
    check(os.path.isfile(exe), "found %s" % exe)
    check(os.path.isfile(os.path.join(os.path.dirname(exe), "deckdisplay-video.exe")), "deckdisplay-video.exe ships next to it")
    check(not os.path.exists(os.path.join(os.path.dirname(exe), "ffmpeg.exe")), "no bundled FFmpeg")
    with tempfile.TemporaryDirectory() as work:
        env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=os.path.join(work, "config"))
        # The packaged program must not lean on anything from the build machine.
        env.pop("DECKDISPLAY_FFMPEG", None)
        selftest(exe, work, env)
        headless_stream(exe, work, env)
        window(exe, work, env, screenshot)
        from gui_preview import check_window
        check_window(work, screenshot)
    print("RESULT PASS")


if __name__ == "__main__":
    main()
