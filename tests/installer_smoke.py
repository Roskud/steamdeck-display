"""End-to-end test of the Windows installer. Run it on a throw-away Windows machine, as administrator.

    python tests/installer_smoke.py host/dist/DeckDisplay-Setup-x64.exe

On hosted Windows, a fresh default install and an ordinary update from 3.0.0
must install the pinned MttVDD automatically. The owned target is tested and
removed by the owned-device lifecycle.
The installed program then streams to a client: the virtual screen appears in
the Deck's 1280x800 at 60 Hz, and when the program is killed outright, the driver takes the
screen away by itself. Then the program runs the way a person runs it - window, tray icon,
search - and streams the virtual screen for a few minutes while the picture on it keeps
changing: its own log must show that neither it, nor its encoder, nor the driver's host
process keeps growing. Installing a second time must be harmless. Uninstalling removes
everything it added, the driver included. Finally the copy of the program that is not
installed (the one in the release archive) installs and removes the virtual display by
itself, the way its button in the window does.
"""
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import winreg

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from deckdisplay_host import vdisplay  # noqa: E402
from fake_client import FakeClient  # noqa: E402

APP_ID = "{6B1F3C52-7B0A-4E0B-9D5C-DECCD15B1A20}_is1"
UNINSTALL_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + APP_ID
SILENT = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"]
PREVIOUS = "https://github.com/Roskud/steamdeck-display/releases/download/v3.0.0/DeckDisplay-Setup-x64.exe"


_LAST_CHECK = ""
_ACTIVE_LOG = ""
# Center of the main-screen Auto-connect switch: gui.rs `toggle` rect (482, 400, 246, 54).
AUTO_CONNECT_TOGGLE_CENTER = (482 + 246 // 2, 400 + 54 // 2)


def check(condition, message):
    global _LAST_CHECK
    _LAST_CHECK = ("ok: " if condition else "FAIL: ") + message
    print(("ok    " if condition else "FAIL  ") + message, flush=True)
    if not condition:
        sys.exit(1)


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def uninstall_entry():
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UNINSTALL_KEY) as key:
            return {name: winreg.QueryValueEx(key, name)[0] for name in ("DisplayName", "DisplayVersion", "UninstallString")}
    except OSError:
        return None


def displays(exe, work):
    """What the installed program reports: the lines of --list-displays."""
    out = os.path.join(work, "displays-%d.txt" % int(time.time() * 1000))
    subprocess.run([exe, "--list-displays", "--log-file", out], timeout=120)
    return [line for line in read(out).splitlines() if re.match(r"\d+: \S+ +\d+x\d+ @ ", line)]


def offered_modes(device):
    """Every (width, height, refresh rate) Windows offers for a display such as \\\\.\\DISPLAY2."""
    import ctypes
    from deckdisplay_host import winapi
    modes, index = set(), 0
    mode = winapi.DEVMODEW()
    mode.dmSize = ctypes.sizeof(winapi.DEVMODEW)
    while winapi.user32.EnumDisplaySettingsW(device, index, ctypes.byref(mode)):
        modes.add((mode.dmPelsWidth, mode.dmPelsHeight, mode.dmDisplayFrequency))
        index += 1
    return modes


def press_button(exe, action, log_file):
    """What the button in the program's window does: the program starts an elevated copy of itself."""
    saved = sys.executable, getattr(sys, "frozen", None)
    sys.executable, sys.frozen = exe, True      # as inside the built program
    try:
        return vdisplay.run_elevated(action, log_file)
    finally:
        sys.executable = saved[0]
        if saved[1] is None:
            del sys.frozen
        else:
            sys.frozen = saved[1]


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(1.0)
    return predicate()


def virtual_screens():
    from deckdisplay_host.displays import list_displays
    return [d for d in list_displays() if d.virtual]


def moving_frames(client, count, timeout):
    """WGC may deliver no frames for an unchanged desktop. Exercise real damage."""
    import tkinter
    screen = wait_for(lambda: next(iter(virtual_screens()), None), 20)
    if not screen:
        return False
    root = tkinter.Tk()
    root.overrideredirect(True)
    root.geometry("480x320+%d+%d" % (screen.x + 10, screen.y + 10))
    root.attributes("-topmost", True)
    try:
        until = time.monotonic() + timeout
        initial = len(client.frames)
        i = 0
        while len(client.frames) - initial < count and time.monotonic() < until:
            root.configure(background="#%06x" % (i * 148171 % 16777216))
            root.update()
            i += 1
            time.sleep(.018)
        return len(client.frames) - initial >= count
    finally:
        root.destroy()


def stream_virtual_display(exe, work):
    """The installed program connects to a client: the virtual screen comes with it, in 1280x800."""
    log = os.path.join(work, "stream.log")
    with FakeClient(width=1280, height=800, refresh=60) as client:
        proc = subprocess.Popen([exe, "--headless", "--connect", "127.0.0.1:%d" % client.port,
                                 "--fps", "30", "--bitrate", "8", "--duration", "90", "--exit-when-ended",
                                 "--log-file", log])
        got = moving_frames(client, 45, 120)
        if not got:
            proc.kill()
            print(read(log))
        check(got, "the installed program streams (%d frames received)" % len(client.frames))
        screens = virtual_screens()
        print("virtual screens while streaming: %s" % [(d.device, d.name, d.width, d.height, d.refresh) for d in screens])
        check(len(screens) == 1, "while a Deck is connected there is one virtual screen")
        identity = (screens[0].name + screens[0].adapter_name).lower()
        check("mtt" in identity or "virtual display driver" in identity,
              "the virtual screen belongs to MttVDD")
        check((screens[0].width, screens[0].height, screens[0].refresh) == (1280, 800, 60),
              "it runs in the Steam Deck's own 1280x800 at 60 Hz")
        check(screens[0].x != 0 or screens[0].y != 0, "it extends the desktop instead of replacing the main screen")
        size = (client.configs[-1]["width"], client.configs[-1]["height"]) if client.configs else None
        check(size == (1280, 800), "the stream is that screen, unscaled (got %s)" % (size,))
        check("Virtual display plugged in" in read(log), "the log says the virtual screen was plugged in")
        # Kill only the parent outright. The surviving display helper loses its
        # lease pipe and must park exactly the target owned by this session.
        proc.kill()
        proc.wait(timeout=10)
        started = time.monotonic()
        gone = wait_for(lambda: not virtual_screens(), 15)
        check(gone, "when the program is killed, the virtual screen goes away by itself (after %.0f s)"
              % (time.monotonic() - started))
    check("Traceback" not in read(log), "no Python errors while streaming")


def test_helper_loss(exe, work):
    """Stop only the child handling the driver on this disposable CI machine."""
    import psutil
    log = os.path.join(work, "helper-loss.log")
    with FakeClient() as client:
        proc = subprocess.Popen([exe, "--headless", "--connect", "127.0.0.1:%d" % client.port,
                                 "--fps", "30", "--duration", "90", "--exit-when-ended", "--log-file", log])
        try:
            check(moving_frames(client, 30, 30), "the installed app streams before helper loss")
            helpers = [child for child in psutil.Process(proc.pid).children()
                       if os.path.samefile(child.exe(), exe) and "--display-worker" in child.cmdline()]
            check(len(helpers) == 1, "one separate process owns the virtual monitor")
            helpers[0].kill()
            check(proc.wait(timeout=15) != 0, "the host reports MttVDD helper loss without hanging")
            check("Stopping capture" in read(log) and client.connections == 1, "no automatic retry after helper loss")
            check(wait_for(lambda: not virtual_screens(), 15), "no virtual screen left after helper loss")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


SOAK_WARMUP, SOAK_SECONDS = 40, 150
RESOURCES = re.compile(r"resources: program (\d+) MB, (\d+) handles, (\d+) threads, GDI (\d+), USER (\d+)"
                       r"(?: \| encoder (\d+) MB)?")


def processes_memory(*names):
    """Megabytes held by all processes with these names (the driver's host, the desktop compositor)."""
    import psutil
    total = 0
    for proc in psutil.process_iter(["name", "memory_info"]):
        if (proc.info["name"] or "").lower() in names and proc.info["memory_info"]:
            total += getattr(proc.info["memory_info"], "private", 0) or proc.info["memory_info"].rss
    return total // (1024 * 1024)


def capture_workers(host, exe):
    """Snapshot the installed host's native monitor capture/encoder children."""
    import psutil
    worker = os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(exe), "deckdisplay-video.exe")))
    result = {}
    for child in host.children():  # direct children, not another host or another run
        try:
            if os.path.normcase(os.path.realpath(child.exe())) != worker:
                continue
            command = child.cmdline()
            if command[1:2] != ["monitor"]:
                raise AssertionError(f"Native capture worker {child.pid} is not in monitor mode: {command}")
            memory = child.memory_info()
            # Creation time distinguishes a replacement even if Windows reuses its PID.
            identity = (child.pid, child.create_time())
            result[identity] = (getattr(memory, "private", 0) or memory.rss, child.num_handles())
        except psutil.NoSuchProcess:
            continue
    return result


def display_workers(host, exe):
    import psutil
    same_exe = os.path.normcase(os.path.realpath(exe))
    result = set()
    for child in host.children():
        try:
            if (os.path.normcase(os.path.realpath(child.exe())) == same_exe
                    and child.cmdline()[1:2] == ["--display-worker"]):
                result.add((child.pid, child.create_time()))
        except psutil.NoSuchProcess:
            continue
    return result


def power_requests():
    """Who asks Windows to keep the screens on / the system awake right now."""
    done = subprocess.run(["powercfg", "/requests"], capture_output=True, text=True)
    sections, current = {}, ""
    for line in done.stdout.splitlines():
        if line.endswith(":") and line[:-1].isupper():
            current = line[:-1]
        elif line.strip():
            sections.setdefault(current, []).append(line.strip().lower())
    return sections


def soak(exe, work):
    """A few minutes of the real thing, measured by the program's own flight recorder."""
    import psutil
    import tkinter
    from deckdisplay_host import winapi
    from deckdisplay_host.displays import list_displays
    from deckdisplay_host.service import VD_LINGER
    winapi.enable_dpi_awareness()
    config = os.path.join(work, "soak")
    os.makedirs(config)
    log = os.path.join(config, "deckdisplay.log")
    global _ACTIVE_LOG
    _ACTIVE_LOG = log
    env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=config, DECKDISPLAY_RESOURCE_INTERVAL="10")

    # The program is started first: the virtual screen exists only once it has found the client.
    client = FakeClient(width=1280, height=800, refresh=60).__enter__()
    with open(os.path.join(config, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump({"manual_address": "127.0.0.1:%d" % client.udp_port, "virtual_display": True, "bitrate_mbps": 12, "fps": 30}, fh)
    proc = subprocess.Popen([exe, "--lang", "en"], env=env)
    screen = wait_for(lambda: next(iter(virtual_screens()), None), 120)
    if screen is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        print(read(log))
    check(screen is not None, "the program in its window finds the client and plugs the virtual screen in")

    # Something that keeps changing on the virtual screen, so that Windows really composes
    # frames for the driver and the capture has work to do the whole time.
    root = tkinter.Tk()
    root.overrideredirect(True)
    root.geometry("%dx%d+%d+%d" % (screen.width, screen.height, screen.x, screen.y))
    root.attributes("-topmost", True)
    canvas = tkinter.Canvas(root, width=screen.width, height=screen.height, highlightthickness=0, bg="black")
    canvas.pack()

    paint_callback = None

    def paint():
        nonlocal paint_callback
        canvas.delete("all")
        for _ in range(100):
            x, y = random.randrange(screen.width), random.randrange(screen.height)
            canvas.create_rectangle(x, y, x + random.randrange(30, 320), y + random.randrange(30, 220),
                                    fill="#%06x" % random.randrange(1 << 24), outline="")
        paint_callback = root.after(12, paint)

    paint()

    def run_for(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            root.update()
            time.sleep(0.003)

    def samples():
        return [tuple(int(v) if v else 0 for v in m.groups()) for m in RESOURCES.finditer(read(log))]

    if True:
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline and len(client.frames) < 30:
                run_for(0.5)
            check(len(client.frames) >= 30, "the program in its window finds the client by itself and streams")
            run_for(SOAK_WARMUP)
            first, frames_then = samples()[-1], len(client.frames)
            host = psutil.Process(proc.pid)
            workers_then = capture_workers(host, exe)
            others_then = {name: processes_memory(name) for name in ("wudfhost.exe", "dwm.exe")}
            awake = power_requests()
            run_for(SOAK_SECONDS)
            last, frames_now = samples()[-1], len(client.frames)
            workers_now = capture_workers(host, exe)
            others_now = {name: processes_memory(name) for name in ("wudfhost.exe", "dwm.exe")}
            # Judge the actual measurement interval. Killing the tree can stop the
            # capture helper before the host, inducing a teardown-related failure.
            running_log = read(log)
            check(proc.poll() is None, "the host is still running at the end of the soak")
            client.bye("quit")
            # A real Deck quitting stops answering discovery as well. If the
            # fake keeps listening, the host may legitimately reconnect to it.
            client.stop()

            check(wait_for(lambda: not capture_workers(host, exe), 8),
                  "a normal Deck disconnect stops the packaged capture/encoder")
            # This is an explicit Deck quit, not a transient network loss.
            # Allow for asynchronous removal by Windows after the worker stops.
            monitor_released = wait_for(lambda: not virtual_screens(), VD_LINGER + 8)
            if not monitor_released:
                print(read(log)[-12000:])
            check(monitor_released and proc.poll() is None,
                  "the virtual monitor goes away after Deck quit while the host stays open")
            check(client.connections == 1, "quitting did not start another stream")
        finally:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            if paint_callback is not None:
                root.after_cancel(paint_callback)
            root.destroy()
            client.__exit__(None, None, None)
        megabits = sum(frame[-1] for frame in client.frames[frames_then:frames_now]) * 8 / 1e6 / SOAK_SECONDS

    text = read(log)
    print("\n".join(line for line in text.splitlines() if "resources:" in line or "power:" in line or "WARNING" in line))
    names = ("program MB", "handles", "threads", "GDI", "USER", "encoder MB")
    print("      after %d s: %s" % (SOAK_WARMUP, dict(zip(names, first))))
    print("      after %d s: %s" % (SOAK_WARMUP + SOAK_SECONDS, dict(zip(names, last))))
    print("      driver host and compositor, MB: %s -> %s" % (others_then, others_now))
    fps = (frames_now - frames_then) / SOAK_SECONDS
    check(fps > 20, "the stream ran the whole time: %.0f frames a second, %.1f Mbit/s of changing picture" % (fps, megabits))
    check(len(samples()) >= (SOAK_WARMUP + SOAK_SECONDS) // 10 - 3, "the recorder wrote a line every ten seconds")
    loads = re.findall(r"interval CPU: app ([0-9.]+) %, encoder ([0-9.]+) %", text)
    check(len(loads) >= 5 and all(0 <= float(value) <= 100 for pair in loads for value in pair),
          "the packaged recorder measured separate program and encoder CPU loads")
    check("peak RTT" in text and "peak send busy" in text, "the recorder includes recent network peaks")
    running = running_log.split("Streaming ", 1)[1] if "Streaming " in running_log else ""
    check("Traceback" not in text and running and not any(
        word in running for word in ("Streaming ", "did not work", "Screen capture stopped", "restarted", "lowered")),
        "once the stream ran, nothing failed, restarted or had to slow down")
    grown = [b - a for a, b in zip(first, last)]
    check(grown[0] < 30 and grown[5] < 100, "memory is steady: the program %+d MB, its encoder %+d MB" % (grown[0], grown[5]))
    check(grown[1] < 40 and grown[2] < 4, "so are handles (%+d) and threads (%+d)" % (grown[1], grown[2]))
    check(grown[3] < 20 and grown[4] < 20, "and the window's GDI (%+d) and USER (%+d) objects" % (grown[3], grown[4]))
    check(len(workers_then) == len(workers_now) == 1 and workers_then.keys() == workers_now.keys(),
          f"one unchanged packaged capture/encoder at both soak endpoints "
          f"(start={list(workers_then)}, end={list(workers_now)})")
    identity, (before_bytes, before_handles) = next(iter(workers_then.items()))
    after_bytes, after_handles = workers_now[identity]
    growth_mb = (after_bytes - before_bytes) / (1024 * 1024)
    growth_handles = after_handles - before_handles
    check(growth_mb < 35 and growth_handles < 30,
          "the packaged capture/encoder stays steady (%+.1f MiB, %+d handles)" % (growth_mb, growth_handles))
    check(all(others_now[name] - others_then[name] < 150 for name in others_now),
          "the driver's host and the desktop compositor do not grow either")
    check(wait_for(lambda: not virtual_screens(), 15), "the virtual screen is gone once the program is")
    check("kept awake" in text, "the program asks Windows to stay awake while it streams")
    check(any("deckdisplay" in line for line in awake.get("DISPLAY", []))
          and any("deckdisplay" in line for line in awake.get("SYSTEM", [])),
          "and Windows lists that request (powercfg /requests): %s" % {k: awake.get(k) for k in ("DISPLAY", "SYSTEM")})



def click_deckdisplay_button(pid, x, y):
    """Send a real mouse click, only to the installed program on the hosted VM."""
    if (os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise AssertionError("Native click is only authorized on a disposable GitHub runner")

    import ctypes
    from ctypes import wintypes
    from deckdisplay_host import winapi

    user = winapi.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    user.GetForegroundWindow.restype = wintypes.HWND
    user.WindowFromPoint.argtypes = [wintypes.POINT]
    user.WindowFromPoint.restype = wintypes.HWND
    user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user.GetAncestor.restype = wintypes.HWND
    user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]

    @callback_type
    def visit(handle, _):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(handle):
            title = ctypes.create_unicode_buffer(80)
            user.GetWindowTextW(handle, title, len(title))
            if title.value == "DeckDisplay":
                windows.append(handle)
        return True

    windows = []
    user.EnumWindows(visit, 0)
    if len(windows) != 1:
        raise AssertionError(f"expected exactly one visible DeckDisplay HWND, got {windows}")
    hwnd = windows[0]
    # The SDL window is fixed-size and the software renderer does not set a
    # logical scale. Confirm the button's client pixel is inside the window,
    # then resolve that pixel on the Windows desktop rather than guessing DPI.
    rect = wintypes.RECT()
    if not user.GetClientRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not (rect.left <= x < rect.right and rect.top <= y < rect.bottom):
        raise AssertionError(f"Auto-connect target ({x},{y}) outside client {rect.right}x{rect.bottom}")
    point = wintypes.POINT(x, y)
    if not user.ClientToScreen(hwnd, ctypes.byref(point)):
        raise ctypes.WinError(ctypes.get_last_error())

    user.SetForegroundWindow(hwnd)
    focus_deadline = time.monotonic() + 2
    while user.GetForegroundWindow() != hwnd:
        if time.monotonic() >= focus_deadline:
            raise AssertionError(f"hosted DeckDisplay HWND {hwnd} did not receive mouse focus")
        time.sleep(.025)
    if not user.SetCursorPos(point.x, point.y):
        raise ctypes.WinError(ctypes.get_last_error())
    # SDL on Windows can treat a posted button message as an unfocused mouse
    # action. Give it a real pointer move and explicitly verify the actual
    # foreground target before sending any button input.
    time.sleep(.075)
    located = wintypes.POINT()
    if not user.GetCursorPos(ctypes.byref(located)) or (located.x, located.y) != (point.x, point.y):
        raise AssertionError(f"hosted pointer did not land at {point.x},{point.y}")
    target = user.WindowFromPoint(point)
    if user.GetForegroundWindow() != hwnd or user.GetAncestor(target, 2) != hwnd:  # GA_ROOT
        raise AssertionError(f"refusing click: point {point.x},{point.y} does not hit foreground HWND {hwnd}")

    clicks = (winapi.INPUT * 2)()
    for index, flags in enumerate((winapi.MOUSEEVENTF_LEFTDOWN, winapi.MOUSEEVENTF_LEFTUP)):
        clicks[index].type = winapi.INPUT_MOUSE
        clicks[index].mi.dwFlags = flags
    sent = user.SendInput(len(clicks), clicks, ctypes.sizeof(winapi.INPUT))
    if sent != len(clicks):
        if sent == 1:  # avoid leaving the hosted desktop button pressed
            user.SendInput(1, ctypes.byref(clicks[1]), ctypes.sizeof(winapi.INPUT))
        raise AssertionError(f"hosted SendInput queued {sent}/2 mouse button events")



def reconnect_virtual_display(exe, work, case):
    """Exercise installed GUI recovery and reject out-of-intent auto-resume."""
    if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        print("Skipping hosted-only repeated virtual-display reconnect checks")
        return

    import psutil
    import tkinter
    from deckdisplay_host import winapi

    winapi.enable_dpi_awareness()
    profile = os.path.join(work, "reconnect-" + case)
    os.makedirs(profile)
    log = os.path.join(profile, "deckdisplay.log")
    global _ACTIVE_LOG
    _ACTIVE_LOG = log
    print(f"--- starting reconnect case: {case} ---", flush=True)
    with FakeClient(width=1280, height=800, refresh=60) as client:
        with open(os.path.join(profile, "settings.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "manual_address": f"127.0.0.1:{client.udp_port}", "auto_connect": True,
                "virtual_display": True, "auto_update": False, "allow_input": False,
                "touch_mode": "off", "fps": 30,
            }, fh)
        env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=profile)
        proc = subprocess.Popen([exe, "--lang", "en"], env=env)
        root = None
        try:
            host = psutil.Process(proc.pid)
            root = tkinter.Tk()
            root.withdraw()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            canvas = tkinter.Canvas(root, width=450, height=260, highlightthickness=0, bg="#184854")
            canvas.pack()
            marker = canvas.create_rectangle(30, 55, 410, 225, width=0)
            shown = False
            last_probe = 0.0
            monitors = []
            children, helpers = {}, set()
            tick = 0
            retained = None
            only_encoder = None

            def pump():
                nonlocal last_probe, monitors, children, helpers, shown, tick
                if proc.poll() is not None:
                    raise AssertionError(f"installed GUI exited during reconnect: {proc.returncode}")
                now = time.monotonic()
                if now >= last_probe + .15:
                    last_probe = now
                    monitors = virtual_screens()
                    children = capture_workers(host, exe)
                    helpers = display_workers(host, exe)
                    if len(monitors) > 1 or len(children) > 1 or len(helpers) > 1:
                        raise AssertionError(
                            f"overlapping capture resources: {len(monitors)} monitors, "
                            f"encoder={children}, display-helper={helpers}")
                    if only_encoder is not None and any(child != only_encoder for child in children):
                        raise AssertionError(f"{case}: a new encoder started without user intent")
                    if retained is not None and (
                        helpers != {retained[0]}
                        or [monitor.hmonitor for monitor in monitors] != [retained[1]]
                    ):
                        raise AssertionError(
                            f"recoverable outage replaced or removed the virtual display: "
                            f"expected {retained}, got {helpers}, "
                            f"{[monitor.hmonitor for monitor in monitors]}")
                    if monitors:
                        x, y = monitors[0].x + 25, monitors[0].y + 25
                        if not shown or (root.winfo_rootx(), root.winfo_rooty()) != (x, y):
                            root.geometry("450x260%+d%+d" % (x, y))
                        if not shown:
                            root.deiconify()
                            shown = True
                    elif shown:
                        root.withdraw()
                        shown = False
                canvas.itemconfigure(marker, fill="#ec902f" if tick % 2 else "#2152c8")
                tick += 1
                root.update()
                time.sleep(.025)

            def wait_state(predicate, seconds):
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    pump()
                    if predicate():
                        return True
                return False

            def live(connections, config_count, old_frame_count, previous_child=None):
                if (client.connections != connections or len(client.configs) <= config_count
                        or len(monitors) != 1 or len(children) != 1 or len(helpers) != 1
                        or previous_child in children):
                    return False
                cfg = client.configs[config_count]
                first = cfg["first_frame"]
                return ((cfg["width"], cfg["height"]) == (1280, 800)
                        and first >= old_frame_count and len(client.frames) >= first + 8
                        and client.frames[first][0])

            def released():
                return not monitors and not children and not helpers

            check(wait_state(lambda: live(1, 0, 0), 25),
                  f"{case}: installed GUI streams an IDR before cutting the TCP link")
            banned_connections = client.connections
            saved_configs = len(client.configs)
            peer_frame_limit = None
            if case == "retained":
                for cycle in range(1, 4):
                    connections, configs, frames = client.connections, len(client.configs), len(client.frames)
                    before = next(iter(children))
                    monitor = monitors[0].hmonitor
                    check(monitor != 0, "observed a real Windows virtual-monitor handle")
                    old_helper = next(iter(helpers))
                    # An attachment has one in-place recovery; a second drop
                    # must use ordinary cleanup and reconnect. A fresh
                    # attachment can then recover in place once again.
                    expect_retention = cycle != 2
                    if expect_retention:
                        retained = (old_helper, monitor)
                    client.disconnect()
                    check(wait_state(lambda: live(connections + 1, configs, frames, before)
                                     and (expect_retention or old_helper not in helpers), 20),
                          f"TCP loss {cycle}/3: {'same' if expect_retention else 'fresh'} "
                          "display helper, new encoder and IDR")
                    retained = None
                banned_connections = client.connections
                saved_configs = len(client.configs)
                only_encoder = next(iter(children))
                client.bye("user")
            elif case == "wrong-peer":
                only_encoder = next(iter(children))
                replacement = client.instance + "-replacement"
                client.disconnect(replacement_instance=replacement)
                check(wait_state(lambda: replacement in client.hello_frames, 12),
                      "replacement peer actually completes HELLO on the same TCP endpoint")
                peer_frame_limit = client.hello_frames[replacement]
                banned_connections += 1
            elif case == "auto-off":
                # Disable auto-connect by the same SDL mouse event used by the GUI.
                only_encoder = next(iter(children))
                click_deckdisplay_button(proc.pid, *AUTO_CONNECT_TOGGLE_CENTER)
                settings_file = os.path.join(profile, "settings.json")
                def auto_connect_off():
                    try:
                        return json.loads(read(settings_file)).get("auto_connect") is False
                    except (OSError, ValueError):
                        return False
                check(wait_state(auto_connect_off, 6),
                      "GUI persisted the user's Auto-connect off choice")
                # The interface may keep the active stream or stop it immediately.
                # Either way, the idle client must not trigger a new connection.
                client.disconnect()
            else:
                raise AssertionError(f"unknown reconnect case: {case}")

            check(wait_state(released, 18), f"{case}: display and both worker processes are released")
            # Leave discovery answering on the same endpoint through the negative
            # observation. A policy failure cannot pass because the faux Deck vanished.
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                pump()
                if peer_frame_limit is not None and len(client.frames) != peer_frame_limit:
                    raise AssertionError("the replacement Deck received a video frame")
                if client.connections != banned_connections or len(client.configs) != saved_configs or not released():
                    raise AssertionError(f"{case}: unauthorized new capture or connection attempt")
            check(client.connections == banned_connections and len(client.configs) == saved_configs,
                  f"{case}: no unauthorized connection or video configuration")
        except (Exception, SystemExit):
            print(read(log)[-3000:], flush=True)
            raise
        finally:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            if root is not None:
                root.destroy()

def default_install_without_driver(setup, work, app, exe, menu, desktop):
    """Prove the default installs only the app, without modifying drivers."""
    if (os.name != "nt" or os.getenv("GITHUB_ACTIONS") != "true"
            or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"):
        print("Skipping hosted-only default installer MttVDD check")
        return

    log = os.path.join(work, "setup-default.log")
    uninstaller = os.path.join(app, "unins000.exe")
    check(uninstall_entry() is None and not os.path.exists(app),
          "the default installer proof starts from a clean application state")
    try:
        # No /TASKS or /MERGETASKS: exercise exactly the installer's defaults.
        done = subprocess.run([setup, *SILENT, "/LOG=" + log], timeout=120)
        if done.returncode != 0:
            print(read(log)[-4000:])
        check(done.returncode == 0, "fresh default install succeeds")
        check(os.path.isfile(exe) and os.path.isfile(os.path.join(app, "deckdisplay-video.exe")),
              "fresh default install contains the app and its video helper")
        check(os.path.isfile(menu) and os.path.isfile(desktop),
              "fresh default install keeps the Start menu and desktop shortcuts")
        check(not vdisplay.driver_installed(), "fresh default install did not add MttVDD")
        check(not os.path.exists(os.path.join(app, "virtual-display.log")),
              "fresh default install did not invoke virtual-display setup")
    finally:
        if os.path.isfile(uninstaller):
            done = subprocess.run([uninstaller, *SILENT], timeout=90)
            check(done.returncode == 0, "default installation uninstalls cleanly")
    check(wait_for(lambda: not os.path.exists(app), 25) and uninstall_entry() is None,
          "default proof left no package or saved installer task selection before legacy upgrade")
    check(not os.path.exists(menu) and not os.path.exists(desktop),
          "default proof removed its shortcuts before the legacy install")
    check(not vdisplay.driver_installed(), "default uninstall left MttVDD absent")



def install_previous_release(work):
    """The release before this one, as a person had it: with the old virtual display driver."""
    import urllib.request
    path = os.path.join(work, "previous-setup.exe")
    with urllib.request.urlopen(PREVIOUS, timeout=300) as response, open(path, "wb") as out:
        out.write(response.read())
    done = subprocess.run([path, *SILENT, "/TASKS=desktopicon", "/LOG=" + os.path.join(work, "previous.log")], timeout=900)
    check(done.returncode == 0, "the previous release (%s) installs" % PREVIOUS.split("/")[-2])
    check(not vdisplay.driver_installed(), "3.0.0 installed without MttVDD")


def installer_uses_opt_in_mttvdd():
    """The installer has one explicit MttVDD path and no legacy driver task."""
    script = read(os.path.join(ROOT, "host", "installer", "DeckDisplay.iss"))
    check("parsec" not in script.lower(), "the installer contains no legacy driver integration")
    check("parsecrollback" not in script, "there is no optional driver rollback task")
    check(script.count("Parameters := '--install-virtual-display") == 1,
          "the installer has only one virtual-display setup command")
    check(re.search(r'^Name: "vdd";.*Flags: unchecked checkedonce$', script, re.MULTILINE)
          and "not WizardIsTaskSelected('vdd')" in script,
          "install and update leave the MttVDD task unchecked unless explicitly selected")
    check("CurStepChanged" in script and "ResultCode <> 0" in script,
          "a failed driver installation fails setup instead of silently finishing")
    build = read(os.path.join(ROOT, "host", "build_windows.py"))
    check("MTTVDD" in build and "9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066" in build,
          "the official pinned MttVDD archive is part of the Windows build")
    check("parsec" not in build.lower(), "the packaging path contains no legacy driver downloads")


def main():
    setup = os.path.abspath(sys.argv[1])
    installer_uses_opt_in_mttvdd()
    version = read(os.path.join(ROOT, "VERSION")).strip()
    check(os.path.isfile(setup), "found %s (%.1f MB)" % (setup, os.path.getsize(setup) / 1e6))
    check(vdisplay.is_admin(), "running as administrator")
    check(not vdisplay.driver_installed(), "the machine starts without MttVDD")
    app = os.path.join(os.environ["ProgramFiles"], "DeckDisplay")
    exe = os.path.join(app, "DeckDisplay.exe")
    menu = os.path.join(os.environ["ProgramData"], r"Microsoft\Windows\Start Menu\Programs\DeckDisplay.lnk")
    desktop = os.path.join(os.environ["PUBLIC"], r"Desktop\DeckDisplay.lnk")
    from deckdisplay_host.displays import list_displays
    monitors_before = len(list_displays())

    with tempfile.TemporaryDirectory() as work:
        os.environ["DECKDISPLAY_CONFIG_DIR"] = os.path.join(work, "config")

        default_install_without_driver(setup, work, app, exe, menu, desktop)

        # ---- upgrade the previous release and opt into the new virtual display ----------------------
        install_previous_release(work)
        os.makedirs(os.environ["DECKDISPLAY_CONFIG_DIR"], exist_ok=True)
        config_path = os.path.join(os.environ["DECKDISPLAY_CONFIG_DIR"], "settings.json")
        with open(config_path, "w") as cfg:
            json.dump({"virtual_display": True}, cfg)
        with open(config_path, "rb") as cfg:
            saved_config = cfg.read()
        log = os.path.join(work, "setup-no-driver.log")
        done = subprocess.run([setup, *SILENT, "/LOG=" + log], timeout=120)
        if done.returncode != 0:
            print(read(log)[-4000:])
        check(done.returncode == 0, "ordinary upgrade from 3.0.0 succeeds")
        check(not vdisplay.driver_installed() and not os.path.exists(os.path.join(app, "virtual-display.log")),
              "ordinary upgrade does not install MttVDD or run driver setup")
        with open(config_path, "rb") as cfg:
            check(cfg.read() == saved_config, "ordinary upgrade preserves the user's settings")

        log = os.path.join(work, "setup.log")
        done = subprocess.run([setup, *SILENT, "/MERGETASKS=vdd", "/LOG=" + log], timeout=900)
        if done.returncode != 0:
            print(read(log)[-4000:])
        check(done.returncode == 0, "the installer finishes without asking anything (exit code %d)" % done.returncode)
        check(os.path.isfile(exe) and os.path.isfile(os.path.join(app, "deckdisplay-video.exe")), "the program is in %s" % app)
        check(os.path.isfile(menu), "it is in the Start menu")
        check(os.path.isfile(desktop), "it has a desktop shortcut")
        entry = uninstall_entry()
        check(entry is not None and entry["DisplayVersion"] == version,
              "Windows lists DeckDisplay %s under installed programs (%s)" % (version, entry))

        driver_log = read(os.path.join(app, "virtual-display.log"))
        print(driver_log)
        check("RESULT installed" in driver_log, "the installer set up the virtual display")
        check("downloading" not in driver_log and "SignPath Foundation Authenticode" in driver_log,
              "from the shipped pinned MttVDD package, after checking Authenticode - no download")
        check(vdisplay.driver_installed(), "the explicitly selected MttVDD device is installed")
        targets = os.path.join(work, "installed-targets.log")
        subprocess.run([exe, "--list-vdd", "--log-file", targets], timeout=120, check=True)
        lines = [line for line in read(targets).splitlines() if line.startswith("DECKDISPLAY_VDD_TARGET=")]
        check(len(lines) == 1 and lines[0].endswith("active=false"),
              "Extend has one compatible MttVDD target without environment variables")
        check(wait_for(lambda: not virtual_screens(), 30) and len(list_displays()) == monitors_before,
              "no extra monitor while no Deck is connected")

        stream_virtual_display(exe, work)
        test_helper_loss(exe, work)
        soak(exe, work)
        for case in ("retained", "wrong-peer", "auto-off"):
            reconnect_virtual_display(exe, work, case)

        # ---- installing again (an update) must not disturb anything --------------------------------
        driver_log = read(os.path.join(app, "virtual-display.log"))
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\DeckDisplay") as key:
            device_record = winreg.QueryValueEx(key, "MttVDDDevice")
        done = subprocess.run([setup, *SILENT, "/LOG=" + os.path.join(work, "setup2.log")], timeout=120)
        check(done.returncode == 0, "installing over the existing copy works")
        check(read(os.path.join(app, "virtual-display.log")) == driver_log,
              "an update does not repeat the previously selected driver task")
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\DeckDisplay") as key:
            check(winreg.QueryValueEx(key, "MttVDDDevice") == device_record,
                  "an ordinary update preserves the owned device record")
        check(vdisplay.driver_installed() and not virtual_screens(), "MttVDD is still there, with no monitor")

        # ---- uninstall ---------------------------------------------------------------------------------------
        uninstaller = os.path.join(app, "unins000.exe")
        check(os.path.isfile(uninstaller), "an uninstaller is installed")
        subprocess.run([uninstaller, *SILENT], timeout=600)
        gone = wait_for(lambda: not os.path.exists(exe) and not os.path.exists(uninstaller), 120)
        check(gone, "uninstalling removes the program")
        check(uninstall_entry() is None, "Windows no longer lists it")
        check(not os.path.exists(menu) and not os.path.exists(desktop), "the shortcuts are gone")
        check(wait_for(lambda: not vdisplay.driver_installed(), 60), "the MttVDD device it installed is gone")
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\DeckDisplay") as key:
            try:
                winreg.QueryValueEx(key, "MttVDDDevice")
                owned = True
            except FileNotFoundError:
                owned = False
        check(not owned, "the owned MttVDD device record is gone")
        left = [name for name in os.listdir(app)] if os.path.isdir(app) else []
        check(not left, "the program folder is empty or gone (left: %s)" % left)
        check(len(list_displays()) == monitors_before and not virtual_screens(),
              "Windows is back to the monitors it had before")

        # ---- without the installer: the program from the archive and its own button ---------------
        portable = os.path.join(ROOT, "host", "dist", "DeckDisplay", "DeckDisplay.exe")
        check(os.path.isfile(portable), "the copy that goes into the archive is there (%s)" % portable)
        button_log = os.path.join(work, "button.log")
        result = press_button(portable, "install", button_log)
        print(read(button_log))
        check(result == "installed", "the program installs the virtual display by itself (%s)" % result)
        check(vdisplay.driver_installed(), "Windows knows the MttVDD device again")
        result = press_button(portable, "remove", button_log)
        print(read(button_log))
        check(result == "removed", "the program removes it again (%s)" % result)
        check(wait_for(lambda: not vdisplay.driver_installed(), 60), "and the owned MttVDD device is gone")
    print("RESULT PASS")


if __name__ == "__main__":
    try:
        main()
    except BaseException as exc:
        import traceback
        print("\n=== INSTALLER SMOKE FAILURE SUMMARY ===", flush=True)
        print(_LAST_CHECK, flush=True)
        for line in traceback.format_exception_only(type(exc), exc):
            print(line.strip()[-600:], flush=True)
        if _ACTIVE_LOG:
            lines = read(_ACTIVE_LOG).splitlines()
            print(f"--- last log lines ({os.path.basename(os.path.dirname(_ACTIVE_LOG))}, total {len(lines)}) ---", flush=True)
            for line in lines[-18:]:
                print(line[-200:], flush=True)
        print("=== END FAILURE SUMMARY ===", flush=True)
        raise
