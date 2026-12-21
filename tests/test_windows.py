"""Windows-only tests: they exercise the real Win32 calls on a real desktop.

Run on GitHub's Windows runners (and on any Windows PC): monitor enumeration, real screen
capture through the pipeline fallback chain, and input injection checked against what
Windows itself reports afterwards.
"""
import ctypes
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

from deckdisplay_host import protocol as P  # noqa: E402
from deckdisplay_host.settings import Settings  # noqa: E402
from fake_client import FakeClient  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def dpi_aware():
    from deckdisplay_host import winapi
    winapi.enable_dpi_awareness()


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_structure_layouts_match_the_windows_headers():
    from deckdisplay_host import winapi as w
    assert ctypes.sizeof(ctypes.c_void_p) == 8, "the host targets 64-bit Windows"
    assert ctypes.sizeof(w.DEVMODEW) == 220
    assert ctypes.sizeof(w.DISPLAY_DEVICEW) == 840
    assert ctypes.sizeof(w.MONITORINFOEXW) == 104
    assert ctypes.sizeof(w.DXGI_OUTPUT_DESC) == 96
    assert ctypes.sizeof(w.INPUT) == 40
    assert ctypes.sizeof(w.MOUSEINPUT) == 32 and ctypes.sizeof(w.KEYBDINPUT) == 24
    assert ctypes.sizeof(w.POINTER_INFO) == 96
    assert ctypes.sizeof(w.POINTER_TOUCH_INFO) == 144


def test_displays_are_enumerated_with_their_dxgi_location():
    from deckdisplay_host import winapi
    from deckdisplay_host.displays import choose_display, list_displays
    displays = list_displays()
    for d in displays:
        print("display:", d)
    assert displays, "no displays found"
    primaries = [d for d in displays if d.primary]
    assert len(primaries) == 1
    main = primaries[0]
    assert (main.x, main.y) == (0, 0), "the primary display defines the desktop origin"
    assert main.width >= 640 and main.height >= 480 and main.refresh >= 1
    assert main.hmonitor != 0 and main.device.upper().startswith("\\\\.\\DISPLAY")
    mode = winapi.current_mode(main.device)
    assert mode is not None and (mode[0], mode[1]) == (main.width, main.height), "sizes must be in physical pixels"
    assert main.adapter_index is not None and main.output_index is not None, "DXGI adapter/output not resolved"
    left, top, width, height = winapi.virtual_screen()
    assert width >= main.width and height >= main.height and left <= 0 and top <= 0
    assert choose_display(displays) is not None
    assert winapi.dxgi_outputs(), "DXGI reports no outputs"


def test_selftest_captures_the_real_screen(repo_root):
    """Runs the program's own diagnostics: real capture + encode through the fallback chain."""
    import os
    proc = subprocess.run([sys.executable, "-m", "deckdisplay_host", "--selftest"], cwd=os.path.join(repo_root, "host"),
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    print(proc.stdout)
    print(proc.stderr[-3000:])
    assert proc.returncode == 0 and "RESULT PASS" in proc.stdout
    assert "FAIL" not in proc.stdout


def test_mouse_injection_lands_on_the_exact_pixel():
    from deckdisplay_host import winapi
    from deckdisplay_host.displays import list_displays
    from deckdisplay_host.inputs import WindowsInjector
    main = next(d for d in list_displays() if d.primary)
    injector = WindowsInjector("off", True)
    try:
        injector.set_target(main.x, main.y, main.width, main.height)
        misses = []
        targets = [(0, 0), (1, 1), (2, 3), (main.width // 3, main.height // 3), (main.width // 2, main.height // 2),
                   (main.width - 2, main.height - 2), (main.width - 1, main.height - 1), (17, main.height - 5)]
        for px, py in targets:
            injector.mouse_move(px, py)
            if not _wait(lambda: winapi.cursor_pos() == (px, py), 1.0):
                misses.append(((px, py), winapi.cursor_pos()))
        print("counters:", injector.counters)
        assert injector.counters["input_rejected"] == 0, "Windows rejected SendInput"
        assert not misses, "cursor did not land where asked: %s" % misses

        # the same through the protocol path: 0..65535 across the display
        injector.handle([P.InputEvent(P.IN_MOUSE_ABS, 0, 0, 65535, 65535)])
        assert _wait(lambda: winapi.cursor_pos() == (main.width - 1, main.height - 1), 1.0), winapi.cursor_pos()
        injector.handle([P.InputEvent(P.IN_MOUSE_ABS, 0, 0, 0, 0)])
        assert _wait(lambda: winapi.cursor_pos() == (0, 0), 1.0), winapi.cursor_pos()
    finally:
        injector.close()


def test_keyboard_injection_is_seen_by_windows():
    from deckdisplay_host.inputs import WindowsInjector
    user32 = ctypes.WinDLL("user32")
    user32.GetAsyncKeyState.restype = ctypes.c_short
    VK_LSHIFT, VK_RCONTROL = 0xA0, 0xA3
    injector = WindowsInjector("off", True)
    try:
        assert not user32.GetAsyncKeyState(VK_LSHIFT) & 0x8000
        injector.handle([P.InputEvent(P.IN_KEY, 0, 1, 0xE1, 0)])          # left Shift down
        assert _wait(lambda: bool(user32.GetAsyncKeyState(VK_LSHIFT) & 0x8000)), "Shift down was not registered"
        injector.handle([P.InputEvent(P.IN_KEY, 0, 0, 0xE1, 0)])
        assert _wait(lambda: not user32.GetAsyncKeyState(VK_LSHIFT) & 0x8000), "Shift stayed down"

        injector.handle([P.InputEvent(P.IN_KEY, 0, 1, 0xE4, 0)])          # right Ctrl: an extended key
        assert _wait(lambda: bool(user32.GetAsyncKeyState(VK_RCONTROL) & 0x8000)), "right Ctrl was not registered"
        injector.release_all()                                            # must lift what is still held
        assert _wait(lambda: not user32.GetAsyncKeyState(VK_RCONTROL) & 0x8000), "release_all left Ctrl down"
        assert injector.counters["input_rejected"] == 0
    finally:
        injector.close()


def test_touch_injection_is_accepted():
    from deckdisplay_host.displays import list_displays
    from deckdisplay_host.inputs import WindowsInjector
    main = next(d for d in list_displays() if d.primary)
    injector = WindowsInjector("touch", True)
    try:
        injector.set_target(main.x, main.y, main.width, main.height)
        print("touch_ready:", injector.touch_ready)
        assert injector.touch_ready, "InitializeTouchInjection failed"
        mid = 32768
        # one finger: down, drag, up
        injector.handle([P.InputEvent(P.IN_TOUCH_DOWN, 0, 30000, mid, mid)])
        for step in range(1, 6):
            injector.handle([P.InputEvent(P.IN_TOUCH_MOVE, 0, 30000, mid + step * 500, mid)])
        injector.handle([P.InputEvent(P.IN_TOUCH_UP, 0, 0, mid + 2500, mid)])
        # two fingers (pinch), second one lifted first
        injector.handle([P.InputEvent(P.IN_TOUCH_DOWN, 0, 30000, 20000, 30000),
                         P.InputEvent(P.IN_TOUCH_DOWN, 1, 30000, 40000, 30000),
                         P.InputEvent(P.IN_TOUCH_MOVE, 0, 30000, 18000, 30000),
                         P.InputEvent(P.IN_TOUCH_MOVE, 1, 30000, 42000, 30000),
                         P.InputEvent(P.IN_TOUCH_UP, 1, 0, 42000, 30000)])
        time.sleep(0.4)  # the remaining finger rests: the keep-alive must keep it valid
        injector.handle([P.InputEvent(P.IN_TOUCH_MOVE, 0, 30000, 17000, 30000),
                         P.InputEvent(P.IN_TOUCH_UP, 0, 0, 17000, 30000)])
        # a gesture that is cancelled (the Deck's menu was opened)
        injector.handle([P.InputEvent(P.IN_TOUCH_DOWN, 2, 30000, mid, mid), P.InputEvent(P.IN_TOUCH_CANCEL, 0, 0, 0, 0)])
        print("counters:", injector.counters)
        assert injector.counters["touch_rejected"] == 0, "Windows rejected injected touch frames"
        assert injector.counters["touch_ok"] >= 16
        assert not injector._contacts, "contacts left behind"
    finally:
        injector.close()


def test_touch_as_mouse_mode_drags_the_pointer():
    from deckdisplay_host import winapi
    from deckdisplay_host.displays import list_displays
    from deckdisplay_host.inputs import WindowsInjector
    main = next(d for d in list_displays() if d.primary)
    injector = WindowsInjector("mouse", True)
    try:
        injector.set_target(main.x, main.y, main.width, main.height)
        injector.handle([P.InputEvent(P.IN_TOUCH_DOWN, 0, 0, 0, 0)])
        injector.handle([P.InputEvent(P.IN_TOUCH_MOVE, 0, 0, 65535, 0)])
        assert _wait(lambda: winapi.cursor_pos() == (main.width - 1, 0), 1.0), winapi.cursor_pos()
        assert 1 in injector._buttons, "the left button should be held while the finger is down"
        injector.handle([P.InputEvent(P.IN_TOUCH_UP, 0, 0, 65535, 0)])
        assert not injector._buttons
    finally:
        injector.close()


def test_real_screen_streams_to_a_client_and_input_comes_back(ffmpeg_info, tmp_path):
    """The whole host against the stand-in client: real capture, real encoder, real input."""
    from deckdisplay_host import winapi
    from deckdisplay_host.displays import list_displays
    from deckdisplay_host.inputs import create_injector
    from deckdisplay_host.service import HostService
    from test_streaming import Events

    main = next(d for d in list_displays() if d.primary)
    events, injectors = Events(), []

    def make_injector(touch_mode, allow_input):
        injectors.append(create_injector(touch_mode, allow_input))
        return injectors[-1]

    with FakeClient(width=1280, height=800, refresh=60) as client:
        settings = Settings(str(tmp_path / "settings.json"))
        settings.set("fps", 30)
        settings.set("bitrate_mbps", 8)
        settings.set("display", main.key())
        settings.set("manual_address", "127.0.0.1:%d" % client.udp_port)
        service = HostService(settings, events, make_injector)
        service.start()
        try:
            ok = client.wait_frames(60, 120)
            for name, data in events.items:
                if name in ("log", "pipeline_failed", "streaming", "ffmpeg"):
                    print(name, {k: v for k, v in data.items() if k != "client"})
            assert ok, "no video from the real screen"
            streaming = events.last("streaming")
            print("pipeline in use:", streaming["pipeline"])
            # the display fits inside the client's 1280x800 or is scaled down to it
            assert streaming["width"] <= 1280 and streaming["height"] <= 800
            assert streaming["width"] % 2 == 0 and streaming["height"] % 2 == 0

            client.send_input([P.InputEvent(P.IN_MOUSE_ABS, 0, 0, 65535, 0)])
            assert _wait(lambda: winapi.cursor_pos() == (main.x + main.width - 1, main.y), 2.0), winapi.cursor_pos()
            client.send_input([P.InputEvent(P.IN_TOUCH_DOWN, 0, 30000, 32768, 32768),
                               P.InputEvent(P.IN_TOUCH_MOVE, 0, 30000, 33000, 32768),
                               P.InputEvent(P.IN_TOUCH_UP, 0, 0, 33000, 32768)])
            injector = injectors[-1]
            assert _wait(lambda: injector.counters["touch_ok"] >= 3, 3.0), injector.counters
            assert injector.counters["touch_rejected"] == 0 and injector.counters["input_rejected"] == 0

            assert client.wait_for(lambda: len(client.pings) >= 2, 10)
            sent = len(client.frames)
            time.sleep(2.0)
            rate = (len(client.frames) - sent) / 2.0
            print("frames per second reaching the client: %.1f" % rate)
            assert rate > 10, "the stream stalled"
        finally:
            service.shutdown()
        frames, width, height = client.decode_check(ffmpeg_info.path, str(tmp_path / "screen.h264"))
        print("decoded %d frames of %dx%d" % (frames, width, height))
        assert (width, height) == (streaming["width"], streaming["height"])
        assert frames >= 60


# ---- the flight recorder (resources.py): what Windows itself is asked ------------------------------------
def test_resource_snapshot_reads_what_task_manager_shows():
    import os
    from deckdisplay_host import resources
    own = resources.process_usage()
    assert own["memory"] > 5 * resources.MB and own["handles"] > 10 and own["threads"] >= 1
    objects = resources.gui_objects()
    assert set(objects) == {"gdi", "user"} and objects["gdi"] >= 0
    system = resources.system_usage()
    assert system["commit_limit"] >= system["commit_used"] > 100 * resources.MB
    monitor = resources.ResourceMonitor(lambda: os.getpid(), lambda: "", lambda reason: None, lambda text: None)
    line = resources.describe(monitor.measure())
    print(line)
    assert "handles" in line and "GDI" in line and "commit" in line and "processor" in line


def test_graphics_memory_counters_are_read_without_leaking():
    """Read through the performance counters. They may be missing (no graphics adapter with
    such counters on a server), which must simply mean "no numbers" - and asking again and
    again, as the recorder does for hours, must not cost anything."""
    import os
    from deckdisplay_host import resources
    gpu = resources.GpuMemory()
    first = gpu.read([os.getpid()])
    print("graphics memory counters:", first or "not available on this machine")
    assert isinstance(first, dict) and all(isinstance(v, int) and v >= 0 for v in first.values())
    if first:
        assert "dedicated" in first or "shared" in first
    before = resources.process_usage()
    for _ in range(150):                    # two and a half hours' worth of snapshots
        again = gpu.read([os.getpid()])
        assert set(again) == set(first)
    after = resources.process_usage()
    print("150 more readings: memory %+d kB, handles %+d" % ((after["memory"] - before["memory"]) // 1024,
                                                           after["handles"] - before["handles"]))
    assert after["handles"] - before["handles"] < 40, "reading the counters leaks handles"
    assert after["memory"] - before["memory"] < 30 * resources.MB, "reading the counters leaks memory"


def test_windows_tells_the_program_about_sleep_and_screens():
    """The registration that puts "Windows is going to sleep" into the log. Windows answers a
    new subscriber at once with the current state of the screens."""
    from deckdisplay_host import resources
    seen = []
    events = resources.PowerEvents(seen.append)
    assert events.start(), "the power notifications could not be registered"
    try:
        assert _wait(lambda: bool(seen), 5.0), "Windows did not report the state of the screens"
        assert seen[0] in ("display_on", "display_off", "display_dimmed"), seen
    finally:
        events.stop()
    events.stop()                           # a second stop is harmless


def test_keeping_the_pc_awake_is_a_request_windows_knows_about():
    """`powercfg /requests` lists who keeps the screens on or the system awake (asks for administrator rights)."""
    from deckdisplay_host import resources

    def requests():
        done = subprocess.run(["powercfg", "/requests"], capture_output=True, text=True)
        if done.returncode != 0:
            return None
        sections, current = {}, ""
        for line in done.stdout.splitlines():
            if line.endswith(":") and line[:-1].isupper():
                current = line[:-1]
            elif line.strip():
                sections.setdefault(current, []).append(line.strip().lower())
        return sections

    assert resources.keep_awake(True)
    try:
        listed = requests()
        if listed is None:
            pytest.skip("powercfg /requests needs administrator rights here")
        print({key: listed.get(key, []) for key in ("DISPLAY", "SYSTEM")})
        assert any("python" in line for line in listed.get("DISPLAY", [])), "no request to keep the screens on"
        assert any("python" in line for line in listed.get("SYSTEM", [])), "no request to keep the system awake"
    finally:
        assert resources.keep_awake(False)
    listed = requests()
    assert not any("python" in line for key in ("DISPLAY", "SYSTEM") for line in listed.get(key, [])), \
        "the request must be gone once the stream has ended"


def test_session_notification_only_for_confirmed_shutdown():
    import tkinter
    from ctypes import wintypes
    from deckdisplay_host import winapi

    root = tkinter.Tk()
    root.withdraw()
    root.update_idletasks()
    calls = []
    try:
        handle, callback = winapi.watch_end_session(root.winfo_id(), lambda: calls.append(True))
        send = winapi.user32.SendMessageW
        send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        send.restype = winapi.LRESULT
        # The test sends only to this private Tk window, never to the desktop.
        assert send(handle, 0x0011, 0, 0) == 1
        send(handle, 0x0016, 0, 0)
        assert not calls
        send(handle, 0x0016, 1, 0)
        assert calls == [True]
    finally:
        root.destroy()


def test_device_request_rejected_immediately_does_not_wait_or_report_success(monkeypatch):
    from deckdisplay_host import parsecvdd as pv

    bindings = list(pv._win())

    class Rejected:
        def __getattr__(self, name):
            return getattr(kernel, name)

        def DeviceIoControl(self, *args):
            ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED, no pending completion
            return False

        def GetOverlappedResultEx(self, *args):
            pytest.fail("there is no pending I/O to wait for")

    kernel = bindings[3]
    bindings[3] = Rejected()
    monkeypatch.setattr(pv, "_win", lambda: bindings)
    with pytest.raises(OSError, match="error 5"):
        pv._ioctl(1234, pv.IOCTL_UPDATE)
