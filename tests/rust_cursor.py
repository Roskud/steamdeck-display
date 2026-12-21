"""Hosted-Windows encoded cursor/picture acceptance. Not a physical flicker test.

python tests/rust_cursor.py host/dist/DeckDisplay/DeckDisplay.exe
"""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from fake_client import FakeClient  # noqa: E402


FIXTURE_W, FIXTURE_H = 460, 300
BACKGROUND = (21, 40, 61)
PATCHES = (
    (80, 65, (190, 45, 50)),
    (345, 65, (35, 155, 73)),
    (345, 220, (35, 79, 192)),
)
POINTER = (185, 140)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def color(rgb):
    return "#%02x%02x%02x" % rgb


def cursor_properties(user):
    user.CreateCursor.argtypes = [
        wintypes.HINSTANCE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    user.CreateCursor.restype = wintypes.HANDLE
    user.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user.LoadCursorW.restype = wintypes.HANDLE
    user.SetCursor.argtypes = [wintypes.HANDLE]
    user.SetCursor.restype = wintypes.HANDLE
    user.DestroyCursor.argtypes = [wintypes.HANDLE]
    user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]

    class CursorInfo(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
            ("handle", wintypes.HANDLE), ("point", wintypes.POINT),
        ]

    user.GetCursorInfo.argtypes = [ctypes.POINTER(CursorInfo)]
    # Known opaque white test cursor. The zero hotspot makes the image ROI
    # independent of installed themes, pointer shadows and arrow shape.
    width, height = user.GetSystemMetrics(13), user.GetSystemMetrics(14)
    require(width >= 16 and height >= 16, "Hosted desktop has no standard cursor dimensions")
    mask_size = ((width + 15) // 16) * 2 * height
    opaque = (ctypes.c_ubyte * mask_size)()
    white = (ctypes.c_ubyte * mask_size)(*([255] * mask_size))
    handle = user.CreateCursor(None, 0, 0, width, height, opaque, white)
    require(handle, f"Could not create fixture cursor: {ctypes.get_last_error()}")
    info = CursorInfo()
    info.size = ctypes.sizeof(info)
    arrow = user.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW; shared, not destroyed
    require(arrow, "Hosted desktop has no standard arrow cursor")
    return handle, arrow, width, height, info


def stream(exe, work, show, paint):
    log = work / f"cursor-{show}.log"
    profile = work / f"settings-{show}"
    profile.mkdir()
    (profile / "settings.json").write_text(json.dumps({
        "draw_cursor": show, "allow_input": False, "touch_mode": "off",
    }), encoding="utf-8")
    env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(profile))
    with FakeClient(refresh=60) as peer:
        proc = subprocess.Popen([
            str(exe), "--headless", "--connect", f"127.0.0.1:{peer.port}",
            "--mirror", "--fps", "30", "--bitrate", "16", "--duration", "45",
            "--log-file", str(log),
        ], env=env)
        try:
            deadline = time.monotonic() + 30
            tick = 0
            while len(peer.frames) < 14 and proc.poll() is None and time.monotonic() < deadline:
                paint(tick)
                tick += 1
                time.sleep(0.018)
            require(len(peer.frames) >= 14 and len(peer.configs) == 1,
                    f"cursor={show}: expected one stream and >=14 frames, got "
                    f"{len(peer.configs)} config(s), {len(peer.frames)} frame(s)")
            peer.bye("user")
            require(proc.wait(timeout=12) == 0, f"cursor={show}: host failed to close cleanly")
            cfg = peer.configs[0]
            clip = work / f"cursor-{show}.h264"
            clip.write_bytes(peer.h264)
            return clip, (cfg["width"], cfg["height"]), len(peer.frames)
        except Exception:
            if log.exists():
                print(log.read_text(encoding="utf-8", errors="replace")[-5000:], flush=True)
            raise
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=12)


def evaluate(clip, dimensions, desktop, origin, cursor_size, arrow=False):
    import imageio_ffmpeg
    width, height = dimensions
    screen_w, screen_h = desktop
    scale = min(1280 / screen_w, 800 / screen_h)
    require(abs(width - screen_w * scale) < 3 and abs(height - screen_h * scale) < 3,
            f"unexpected mirror dimensions: {width}x{height} for {screen_w}x{screen_h}")
    info, frames = imageio_ffmpeg.read_frames(str(clip), pix_fmt="rgb24"), []
    try:
        meta = next(info)
        require(meta["size"] == dimensions, f"decoder size {meta['size']} != {dimensions}")
        for frame in info:
            frames.append(frame)
            if len(frames) == 14:
                break
    finally:
        info.close()
    require(len(frames) >= 12, f"expected >=12 decoded frames, got {len(frames)}")

    ox, oy = origin
    sx, sy = width / screen_w, height / screen_h

    def sample(frame, rect):
        left, top, right, bottom = rect
        x0, x1 = round((ox + left) * sx), round((ox + right) * sx)
        y0, y1 = round((oy + top) * sy), round((oy + bottom) * sy)
        require(0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height, "fixture ROI outside capture")
        return [tuple(frame[(y * width + x) * 3:(y * width + x) * 3 + 3])
                for y in range(y0, y1) for x in range(x0, x1)]

    px, py = POINTER
    cw, ch = cursor_size
    pointer_roi = ((px, py, px + cw, py + ch) if arrow else
                   (px + cw // 4, py + ch // 4, px + cw * 3 // 4, py + ch * 3 // 4))
    patch_errors, pointer_occupancy = [], []
    # Ignore encoder startup and test individual frames, not a single lucky screenshot.
    for frame in frames[4:]:
        def patch_error(x, y, expected):
            pixels = sample(frame, (x - 10, y - 10, x + 10, y + 10))
            rendered = [statistics.median(c) for c in zip(*pixels)]
            return max(abs(a - b) for a, b in zip(rendered, expected))

        patch_errors.append(max(patch_error(*p) for p in PATCHES))
        pixels = sample(frame, pointer_roi)
        pointer_occupancy.append(sum(min(p) >= 180 for p in pixels) / len(pixels))
    return len(frames), patch_errors, pointer_occupancy


def wake_test_pointer(user):
    """Select mouse input mode on the disposable runner, without clicking."""
    class Motion(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD),
            ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
            ("extra", ctypes.c_size_t),
        ]

    class Input(ctypes.Structure):
        _fields_ = [("kind", wintypes.DWORD), ("motion", Motion)]

    user.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
    user.SendInput.restype = wintypes.UINT
    motion = Input(0, Motion(4, 0, 0, 0x0001, 0, 0))  # INPUT_MOUSE / MOUSEEVENTF_MOVE
    return user.SendInput(1, ctypes.byref(motion), ctypes.sizeof(motion))


def main():
    if (os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise SystemExit("Only run on a disposable GitHub-hosted Windows desktop")
    import tkinter

    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("exe")
    args.add_argument("--colors-only", action="store_true")
    options = args.parse_args()
    exe = Path(options.exe).resolve(strict=True)
    require((exe.parent / "deckdisplay-video.exe").is_file(), "not the packaged Windows host")
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    desktop = (user.GetSystemMetrics(0), user.GetSystemMetrics(1))
    require(desktop[0] >= FIXTURE_W + 80 and desktop[1] >= FIXTURE_H + 80,
            f"hosted desktop too small: {desktop}")

    original = wintypes.POINT()
    handle, arrow, cw, ch, info = cursor_properties(user)
    user.GetCursorPos(ctypes.byref(original))
    root = tkinter.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.geometry(f"{FIXTURE_W}x{FIXTURE_H}+40+40")
    canvas = tkinter.Canvas(root, bg=color(BACKGROUND), highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    for x, y, rgb in PATCHES:
        canvas.create_rectangle(x - 35, y - 35, x + 35, y + 35, fill=color(rgb), width=0)
    marker = canvas.create_rectangle(25, 180, 95, 235, fill="#ffffff", width=0)
    root.update()
    origin = (canvas.winfo_rootx(), canvas.winfo_rooty())
    point = (origin[0] + POINTER[0], origin[1] + POINTER[1])
    previous = None
    cursor_shows = 0
    observed = None
    try:
        if not options.colors_only:
            count = wake_test_pointer(user)
            print(f"Hosted mouse input events: {count}", flush=True)
            root.update()
            time.sleep(0.10)
            require(user.SetCursorPos(*point), "could not position the hosted fixture pointer")
        root.update()
        if not options.colors_only:
            previous = user.SetCursor(handle)
            # Balance each ShowCursor call in teardown.
            for _ in range(32):
                cursor_shows += 1
                if user.ShowCursor(True) >= 0:
                    break
            else:
                raise AssertionError("Hosted cursor display count did not become nonnegative")

        def paint(tick):
            nonlocal observed
            canvas.itemconfigure(marker, fill="#c059ac" if tick % 2 else "#32bfbe")
            root.update()
            if options.colors_only:
                return
            user.SetCursor(handle)
            # Win32 requires cbSize to be supplied on every call. Read into a
            # freshly initialized struct to avoid carrying stale output over.
            for _ in range(3):
                state = type(info)()
                state.size = ctypes.sizeof(state)
                ctypes.set_last_error(0)
                ok = user.GetCursorInfo(ctypes.byref(state))
                if ok:
                    break
                time.sleep(0.005)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
            require(state.flags & 1 and state.handle in (handle, arrow)
                    and (state.point.x, state.point.y) == point,
                    f"hosted fixture pointer unavailable: GetCursorInfo={ok}, "
                    f"last_error={ctypes.get_last_error()}, flags={state.flags:#x}, "
                    f"handle={state.handle!r} (expected {handle!r} or {arrow!r}), "
                    f"point={(state.point.x, state.point.y)} (expected {point})")
            if observed is None:
                observed = state.handle
                print(f"Fixture cursor is {'system arrow' if observed == arrow else 'white square'}", flush=True)
            require(state.handle == observed, "Hosted Windows changed the native cursor during capture")

        with tempfile.TemporaryDirectory(prefix="deckdisplay-cursor-") as directory:
            for show in ((False,) if options.colors_only else (False, True)):
                clip, dimensions, packets = stream(exe, Path(directory), show, paint)
                using_arrow = observed == arrow
                count, errors, cursor = evaluate(clip, dimensions, desktop, origin, (cw, ch), arrow=using_arrow)
                print(f"cursor={show}, {dimensions[0]}x{dimensions[1]}, packets={packets}, "
                      f"decoded={count}, max_patch_error={max(errors):.1f}, "
                      f"white_cursor_roi={min(cursor):.2f}..{max(cursor):.2f}", flush=True)
                require(max(errors) <= 32, "decoded color patch exceeds 32 RGB levels of error")
                if not options.colors_only:
                    # The stock arrow occupies only a small fraction of its bitmap.
                    visible_min, hidden_max = (0.025, 0.005) if using_arrow else (0.70, 0.10)
                    require(all(value >= visible_min if show else value <= hidden_max for value in cursor),
                            f"draw_cursor={show}: unexpected pointer coverage per frame: {cursor}")
    finally:
        if not options.colors_only:
            user.SetCursor(previous)
            for _ in range(cursor_shows):
                user.ShowCursor(False)
            user.SetCursorPos(original.x, original.y)
        root.destroy()
        user.DestroyCursor(handle)
    scope = "encoded picture only" if options.colors_only else "encoded picture and cursor"
    print(f"RESULT PASS ({scope}; not physical display flicker)", flush=True)


if __name__ == "__main__":
    main()
