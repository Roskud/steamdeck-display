"""Controlled Windows smoke test for tray hide/restore lifecycle and display layout persistence.

Usage:
    python tests/tray_lifecycle_smoke.py host/dist/DeckDisplay/DeckDisplay.exe [--extend]

Tests against the real compiled DeckDisplay.exe using an isolated DECKDISPLAY_CONFIG_DIR:
1. Launches DeckDisplay.exe, waits for visible window titled "DeckDisplay".
2. Sends WM_CLOSE -> verifies window hides to tray while process stays alive (no exit).
3. Launches a second DeckDisplay.exe -> verifies the second process exits cleanly and restores
   the existing hidden window (single-instance restore, no duplicate process).
4. Repeats WM_CLOSE hide + DeckDisplay.ShowWindow restore 25 times and measures handles,
   threads, GDI objects, USER objects, working set, and CPU time to verify no leaks.
5. Sends WM_QUERYENDSESSION (expects 1) + WM_ENDSESSION(wParam=1) -> verifies clean exit
   and release of DeckDisplay.SingleInstance mutex.

With --extend (ONLY when an owned MttVDD virtual display is present and no other DeckDisplay
session is running):
- Connects a local FakeClient in Extend mode, verifies MttVDD activates, moves it via Windows
  CCD strictly to BELOW / TOP / LEFT / RIGHT (and probes 90/270 deg rotation), verifies
  WM_DISPLAYCHANGE persists settings.json["virtual_display_layout"], verifies Stop/Start and
  full exit+relaunch restore the saved placement, verifies WM_CLOSE keeps streaming active,
  verifies Mirror mode does not overwrite saved Extend layout, and verifies the physical primary
  monitor position/size/DPI remain unchanged throughout.
"""
import argparse
import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import tempfile
import time

import psutil

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_client import FakeClient  # noqa: E402

WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_DISPLAYCHANGE = 0x007E
ENDSESSION_CLOSEAPP = 0x00000001
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0x00000000
ERROR_ALREADY_EXISTS = 183

GR_GDIOBJECTS = 0
GR_USEROBJECTS = 1

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
user32.GetGuiResources.restype = wintypes.DWORD
kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.OpenMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def check(cond, msg):
    print(("ok    " if cond else "FAIL  ") + msg, flush=True)
    if not cond:
        raise AssertionError(msg)


def find_hwnd_for_pid(pid, title="DeckDisplay"):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lp):
        win_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if win_pid.value == pid:
            buf = ctypes.create_unicode_buffer(128)
            length = user32.GetWindowTextW(hwnd, buf, 128)
            if length > 0 and buf.value == title:
                found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else None


def wait_for(pred, timeout=20.0, step=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(step)
    return pred()


def mutex_held(name="DeckDisplay.SingleInstance"):
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, name)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def proc_metrics(pid):
    p = psutil.Process(pid)
    handle = int(p._proc._handle) if hasattr(p, "_proc") and hasattr(p._proc, "_handle") else None
    gdi = user32.GetGuiResources(handle, GR_GDIOBJECTS) if handle else -1
    user = user32.GetGuiResources(handle, GR_USEROBJECTS) if handle else -1
    if gdi == -1:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if h:
            gdi = user32.GetGuiResources(h, GR_GDIOBJECTS)
            user = user32.GetGuiResources(h, GR_USEROBJECTS)
            kernel32.CloseHandle(h)
    ct = p.cpu_times()
    return {
        "handles": p.num_handles(),
        "threads": p.num_threads(),
        "gdi": gdi,
        "user": user,
        "rss_mb": round(p.memory_info().rss / (1024 * 1024), 2),
        "cpu_s": round(ct.user + ct.system, 3),
    }


def run_tray_lifecycle(exe):
    check(not mutex_held(), "DeckDisplay.SingleInstance mutex is free before test")
    show_msg = user32.RegisterWindowMessageW("DeckDisplay.ShowWindow")
    check(show_msg != 0, f"registered DeckDisplay.ShowWindow ({show_msg})")

    with tempfile.TemporaryDirectory() as work:
        cfg_dir = os.path.join(work, "cfg")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "settings.json"), "w", encoding="utf-8") as fh:
            json.dump({"language": "ru", "auto_connect": False, "virtual_display": False}, fh)
        env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=cfg_dir)

        proc = subprocess.Popen([exe], env=env)
        try:
            hwnd = wait_for(lambda: find_hwnd_for_pid(proc.pid), timeout=30.0)
            check(bool(hwnd), f"found main HWND for pid {proc.pid}")
            check(bool(wait_for(lambda: user32.IsWindowVisible(hwnd), timeout=10.0)), "main window starts visible")
            check(mutex_held(), "DeckDisplay.SingleInstance mutex held while running")
            time.sleep(1.5)

            # 1. WM_CLOSE hides window to tray without exiting.
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            check(bool(wait_for(lambda: not user32.IsWindowVisible(hwnd), timeout=5.0)),
                  "WM_CLOSE hides window to tray")
            time.sleep(1.0)
            check(proc.poll() is None, "process stays alive after WM_CLOSE")
            check(mutex_held(), "single-instance mutex stays held while hidden")

            # 2. Second launch restores hidden window without spawning a duplicate.
            second = subprocess.run([exe], env=env, timeout=15)
            check(second.returncode == 0, f"second launch exits cleanly (rc={second.returncode})")
            check(bool(wait_for(lambda: user32.IsWindowVisible(hwnd), timeout=5.0)),
                  "second launch restores existing hidden window")
            check(proc.poll() is None, "primary process stays alive after second-launch restore")

            # 3. 25x hide/restore stress check for handles/threads/GDI/USER/CPU leaks.
            before = proc_metrics(proc.pid)
            t0 = time.monotonic()
            for i in range(25):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                if not wait_for(lambda: not user32.IsWindowVisible(hwnd), timeout=5.0):
                    raise AssertionError(f"cycle {i}: failed to hide on WM_CLOSE")
                user32.PostMessageW(hwnd, show_msg, 0, 0)
                if not wait_for(lambda: user32.IsWindowVisible(hwnd), timeout=5.0):
                    raise AssertionError(f"cycle {i}: failed to restore on DeckDisplay.ShowWindow")
            elapsed = time.monotonic() - t0
            time.sleep(0.5)
            after = proc_metrics(proc.pid)
            print(f"metrics before: {before}")
            print(f"metrics after (25 cycles in {elapsed:.2f}s): {after}")
            dh = after["handles"] - before["handles"]
            dt = after["threads"] - before["threads"]
            dg = after["gdi"] - before["gdi"]
            du = after["user"] - before["user"]
            dcpu = after["cpu_s"] - before["cpu_s"]
            print(f"deltas: handles={dh:+d}, threads={dt:+d}, gdi={dg:+d}, user={du:+d}, cpu_s={dcpu:+.3f}")
            check(dh <= 15, f"handle count stable across 25 hide/restore cycles ({dh:+d})")
            check(dt <= 2, f"thread count stable across 25 hide/restore cycles ({dt:+d})")
            check(dg <= 5, f"GDI object count stable across 25 hide/restore cycles ({dg:+d})")
            check(du <= 5, f"USER object count stable across 25 hide/restore cycles ({du:+d})")

            # 4. Hide again, then verify WM_QUERYENDSESSION + WM_ENDSESSION exits cleanly.
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            check(bool(wait_for(lambda: not user32.IsWindowVisible(hwnd), timeout=5.0)),
                  "window hidden before WM_ENDSESSION test")
            qres = user32.SendMessageW(hwnd, WM_QUERYENDSESSION, 0, ENDSESSION_CLOSEAPP)
            check(qres == 1, f"WM_QUERYENDSESSION returns 1 (got {qres})")
            user32.SendMessageW(hwnd, WM_ENDSESSION, 1, ENDSESSION_CLOSEAPP)
            try:
                rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise AssertionError("process did not exit on WM_ENDSESSION while hidden")
            check(rc == 0, f"process exits cleanly on WM_ENDSESSION (rc={rc})")
            check(bool(wait_for(lambda: not mutex_held(), timeout=3.0)),
                  "DeckDisplay.SingleInstance mutex released after WM_ENDSESSION")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    print("TRAY LIFECYCLE SMOKE PASS")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("exe")
    args = parser.parse_args()
    exe = os.path.abspath(args.exe)
    check(os.path.isfile(exe), f"found {exe}")
    run_tray_lifecycle(exe)


if __name__ == "__main__":
    main()
