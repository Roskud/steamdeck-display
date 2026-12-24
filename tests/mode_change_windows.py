"""Hosted-only mirror resolution-change recovery with unconditional mode restore."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))
from deckdisplay_host import winapi  # noqa: E402
from fake_client import FakeClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rust_touch_windows import hosted_only, screens, wait_until  # noqa: E402

DM_PELSWIDTH, DM_PELSHEIGHT, DM_DISPLAYFREQUENCY = 0x00080000, 0x00100000, 0x00400000


def apply_mode(device, width, height, refresh):
    mode = winapi.DEVMODEW()
    mode.dmSize = ctypes.sizeof(mode)
    mode.dmPelsWidth, mode.dmPelsHeight, mode.dmDisplayFrequency = width, height, refresh
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    # Flags=0 changes the current session only; the test never writes a display setting permanently.
    result = int(winapi.user32.ChangeDisplaySettingsExW(
        device, ctypes.byref(mode), None, 0, None
    ))
    if result != 0:
        raise AssertionError(f"ChangeDisplaySettingsExW({width}x{height}@{refresh}) failed: {result}")


def another_mode(device, original):
    for index in range(128):
        mode = winapi.DEVMODEW()
        mode.dmSize = ctypes.sizeof(mode)
        if not winapi.user32.EnumDisplaySettingsW(device, index, ctypes.byref(mode)):
            break
        candidate = (int(mode.dmPelsWidth), int(mode.dmPelsHeight), int(mode.dmDisplayFrequency))
        if (candidate[0] != original[0] or candidate[1] != original[1]) \
                and candidate[2] == original[2] and min(candidate[:2]) >= 600:
            return candidate
    raise AssertionError(f"No alternate display mode available beside {original}")


def main(exe):
    hosted_only()
    exe = Path(exe).resolve()
    require_host = [d for d in screens() if d.primary]
    assert len(require_host) == 1
    primary = require_host[0]
    device = primary.device
    original = winapi.current_mode(device)
    assert original is not None
    target = another_mode(device, original)
    proc = None
    changed = False
    with tempfile.TemporaryDirectory() as work:
        profile = Path(work)
        log = profile / "mode-change.log"
        (profile / "settings.json").write_text(json.dumps({
            "virtual_display": False, "auto_update": False, "allow_input": False,
        }), encoding="utf-8")
        env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(profile))
        try:
            with FakeClient(refresh=original[2]) as peer:
                proc = subprocess.Popen([
                    str(exe), "--mirror", "--headless", "--connect",
                    f"127.0.0.1:{peer.port}", "--fps", "30", "--duration", "26",
                    "--log-file", str(log),
                ], env=env)
                try:
                    assert wait_until(lambda: peer.configs and len(peer.frames) >= 5, 12, proc,
                                      lambda: time.sleep(.05)), "initial mirror stream did not start"
                    before = len(peer.frames)
                    apply_mode(device, *target)
                    changed = True
                    assert wait_until(
                        lambda: log.exists() and "Display mode changed" in log.read_text(
                            encoding="utf-8", errors="replace"
                        ),
                        12, proc, lambda: time.sleep(.05),
                    ), "host did not recognize physical display mode change"
                    resumed = wait_until(
                        lambda: len(peer.configs) >= 2 and len(peer.frames) >= before + 30,
                        16, proc, lambda: time.sleep(.05)
                    )
                    assert resumed, "stream did not resume with a fresh config after mode change"
                    cfg = peer.configs[-1]
                    scale = min(1280 / target[0], 800 / target[1])
                    expected_size = (round(target[0] * scale) & ~1, round(target[1] * scale) & ~1)
                    assert (cfg["width"], cfg["height"]) == expected_size, (cfg, expected_size)
                    peer.bye("user")
                    assert proc.wait(timeout=12) == 0, "mirror host did not exit cleanly"
                finally:
                    if changed:
                        apply_mode(device, *original)
                        changed = False
                    assert winapi.current_mode(device) == original, "original display mode was not restored"
        except Exception:
            if log.exists():
                print("MODE-CHANGE HOST LOG:\n" + log.read_text(encoding="utf-8", errors="replace")[-10000:])
            raise
        finally:
            if changed:
                apply_mode(device, *original)
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=8)
    assert original == winapi.current_mode(device)
    print(f"RESULT PASS mirror mode change {original[:2]} -> {target[:2]} and clean recovery", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
