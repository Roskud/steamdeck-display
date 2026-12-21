"""Manual test on a fresh GitHub-hosted Windows VM only. Changes display topology."""
import ctypes
import os
import statistics
import sys
import tempfile
import threading
import time
import tkinter as tk
import zipfile
from pathlib import Path
from types import SimpleNamespace

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
import build_windows as build
from deckdisplay_host import gdi_capture, parsecvdd, vdisplay, winapi
from deckdisplay_host.displays import list_displays
from deckdisplay_host.encoder import _CaptureWorkerStop

VDD = {
    "url": "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/"
           "26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip",
    "sha256": "9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066",
}


def screen():
    return next((d for d in list_displays(include_dxgi=False) if d.virtual and not d.primary), None)


def wait(active=True):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        d = screen()
        if bool(d) == active:
            return d
        time.sleep(.1)
    raise RuntimeError(winapi.display_adapters())


def toggle(d, active):
    assert not d.primary and d.virtual
    mode = winapi.DEVMODEW()
    mode.dmSize = ctypes.sizeof(mode)
    if active:
        print("adapters", winapi.display_adapters())
        # Use a full mode advertised by the detached adapter.
        for index in range(512):
            if not winapi.user32.EnumDisplaySettingsW(d.device, index, ctypes.byref(mode)):
                raise RuntimeError("no matching mode on detached adapter")
            if (mode.dmPelsWidth, mode.dmPelsHeight, mode.dmDisplayFrequency, mode.dmBitsPerPel) == (1280, 800, 60, 32):
                break
        else:
            raise RuntimeError("no matching mode")
    mode.dmFields = winapi.DM_PELSWIDTH | winapi.DM_PELSHEIGHT | 0x20
    if active:
        mode.dmFields |= winapi.DM_DISPLAYFREQUENCY | 0x40000
        mode.dmPositionX, mode.dmPositionY = d.x, d.y
        mode.dmPelsWidth, mode.dmPelsHeight = 1280, 800
    code = winapi.user32.ChangeDisplaySettingsExW(d.device, ctypes.byref(mode), None, 1, None)
    print("toggle", active, code)
    if active and code != 0:
        # Lab only: a global Extend would disrupt real multi-monitor layouts.
        # Finish measuring the alternative, recording the targeted attach failure.
        assert os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
        assert len(winapi.display_adapters()) == 2 and not screen()
        code = winapi.user32.SetDisplayConfig(0, None, 0, None, 0x80 | 0x04)
        print("VM-only global extend", code)
    assert code == 0
    wait(active)


def cpu():
    total = 0
    for p in psutil.process_iter(["name", "cpu_times"]):
        if p.pid == os.getpid() or (p.info["name"] or "").lower() in ("dwm.exe", "wudfhost.exe"):
            t = p.info["cpu_times"]
            if t:
                total += t.user + t.system
    return total


def measure(name, root):
    d = wait()
    if (d.width, d.height, d.refresh) != (1280, 800, 60):
        assert winapi.set_mode(d.device, 1280, 800, 60) == 0
    time.sleep(1)
    d = wait()
    print(name, d)
    assert (d.width, d.height, d.refresh) == (1280, 800, 60)
    root.geometry(f"1280x800+{d.x}+{d.y}")
    root.deiconify()
    root.update()
    class Stop(threading.Event):
        def wait(self, timeout):
            _CaptureWorkerStop.wait(timeout)
            return self.is_set()

    stop = Stop()
    changes, reads, failures = [], [], []

    class Sink:
        def write(self, data):
            reads.append((time.perf_counter(), data[4 * (400 * 1280 + 640)] > 128))
            return len(data)

    def capture():
        cfg = SimpleNamespace(x=d.x, y=d.y, width=1280, height=800, fps=60,
                              draw_cursor=False, device=d.device)
        try:
            gdi_capture.capture_frames(cfg, Sink(), stop)
        except Exception as exc:
            failures.append(exc)
            stop.set()

    worker = threading.Thread(target=capture, daemon=True)
    worker.start()
    try:
        start_cpu = cpu()
        start = time.perf_counter()
        for i in range(110):
            changes.append((time.perf_counter(), i % 2 == 0))
            root.configure(bg="white" if i % 2 == 0 else "black")
            root.update()
            stop.wait(.15)
            if stop.is_set():
                break
        elapsed = time.perf_counter() - start
        usage = cpu() - start_cpu
    finally:
        stop.set()
        worker.join(3)
        root.withdraw()
        root.update()
    assert not failures and not worker.is_alive(), failures
    delays = []
    for (t, white), (end, _) in zip(changes[9:], changes[10:]):
        first = next((r for r, value in reads if t <= r < end and value == white), None)
        if first:
            delays.append((first - t) * 1000)
    gaps = [(b[0] - a[0]) * 1000 for a, b in zip(reads, reads[1:])]
    print(f"RESULT {name} changes={len(delays)}/100 fps={len(reads)/elapsed:.1f} "
          f"median_ms={statistics.median(delays):.2f} p95_ms={statistics.quantiles(delays,n=20)[18]:.2f} "
          f"max_gap_ms={max(gaps):.2f} cpu_seconds={usage:.2f}")
    assert len(delays) >= 95 and max(gaps) < 1000
    return d


def main():
    if os.getenv("RUNNER_ENVIRONMENT") != "github-hosted" or os.getenv("GITHUB_ACTIONS") != "true":
        raise SystemExit("Requires a disposable hosted runner")
    winapi.enable_dpi_awareness()
    assert not screen() and not parsecvdd.driver_installed() and not vdisplay.driver_installed()
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    assert parsecvdd.install(print) == "installed"
    for i in range(3):
        monitor = parsecvdd.VirtualDisplay()
        try:
            monitor.plug()
            measure(f"Parsec-{i}", root)
        finally:
            assert monitor.close()
            wait(False)
    assert parsecvdd.uninstall(print) == "removed"
    with tempfile.TemporaryDirectory() as work:
        build.add_virtual_display(work)
        path = Path(work) / "drivers" / "vdd"
        os.environ["DECKDISPLAY_VDD_DIR"] = str(path)
        with zipfile.ZipFile(build.fetch(VDD)) as z:
            for ext in ("dll", "inf", "cat"):
                target = path / ("MttVDD." + ext)
                member = next(m for m in z.namelist() if m.lower() == target.name.lower())
                target.write_bytes(z.read(member))
                if ext != "inf":
                    trusted, signer = parsecvdd.signature(str(target))
                    print(ext, trusted, signer)
                    assert trusted and "SignPath Foundation" in signer
        assert vdisplay.install_legacy(print) == "installed"
        try:
            for i in range(3):
                d = measure(f"MttVDD-{i}", root)
                try:
                    toggle(d, False)
                    if i < 2:
                        toggle(d, True)
                except (AssertionError, RuntimeError) as exc:
                    print("Reconnection failed", exc, winapi.display_adapters())
                    raise
        finally:
            vdisplay.remove_legacy(print)


if __name__ == "__main__":
    main()
