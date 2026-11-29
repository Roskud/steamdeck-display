"""End-to-end test of the Windows installer. Run it on a throw-away Windows machine, as administrator.

    python tests/installer_smoke.py host/dist/DeckDisplay-Setup-x64.exe

It installs DeckDisplay silently, the way a person does with the default choices, and
checks what matters afterwards: the program is in place with its shortcuts, the virtual
display driver is installed without any prompt, Windows shows one more monitor in the
Steam Deck's 1280x800, the installed program recognises it as virtual and streams it to a
client. Installing a second time must be harmless. Finally it uninstalls and checks that
everything it added - the driver included - is gone again.
"""
import os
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


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(1.0)
    return predicate()


def stream_virtual_display(exe, work, device):
    log = os.path.join(work, "stream.log")
    with FakeClient(width=1280, height=800, refresh=60) as client:
        proc = subprocess.Popen([exe, "--headless", "--connect", "127.0.0.1:%d" % client.port, "--display", device,
                                 "--fps", "30", "--bitrate", "8", "--duration", "60", "--exit-when-ended",
                                 "--log-file", log])
        got = client.wait_frames(45, 120)
        if not got:
            proc.kill()
            print(read(log))
        check(got, "the installed program streams the virtual display (%d frames received)" % len(client.frames))
        size = (client.configs[-1]["width"], client.configs[-1]["height"]) if client.configs else None
        check(size == (1280, 800), "the stream is the Steam Deck's native 1280x800, unscaled (got %s)" % (size,))
        client.bye("quit")
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
    check("Traceback" not in read(log), "no Python errors while streaming")


def main():
    setup = os.path.abspath(sys.argv[1])
    version = read(os.path.join(ROOT, "VERSION")).strip()
    check(os.path.isfile(setup), "found %s (%.1f MB)" % (setup, os.path.getsize(setup) / 1e6))
    check(vdisplay.is_admin(), "running as administrator")
    check(not vdisplay.driver_installed(), "the machine starts without the virtual display driver")
    app = os.path.join(os.environ["ProgramFiles"], "DeckDisplay")
    exe = os.path.join(app, "DeckDisplay.exe")
    menu = os.path.join(os.environ["ProgramData"], r"Microsoft\Windows\Start Menu\Programs\DeckDisplay.lnk")
    desktop = os.path.join(os.environ["PUBLIC"], r"Desktop\DeckDisplay.lnk")

    with tempfile.TemporaryDirectory() as work:
        os.environ["DECKDISPLAY_CONFIG_DIR"] = os.path.join(work, "config")
        before = None

        # ---- install, with the choices the wizard offers by default -----------------------------
        log = os.path.join(work, "setup.log")
        done = subprocess.run([setup, *SILENT, "/LOG=" + log], timeout=900)
        if done.returncode != 0:
            print(read(log)[-4000:])
        check(done.returncode == 0, "the installer finishes without asking anything (exit code %d)" % done.returncode)
        check(os.path.isfile(exe) and os.path.isfile(os.path.join(app, "ffmpeg.exe")), "the program is in %s" % app)
        check(os.path.isfile(menu), "it is in the Start menu")
        check(os.path.isfile(desktop), "it has a desktop shortcut")
        entry = uninstall_entry()
        check(entry is not None and entry["DisplayVersion"] == version,
              "Windows lists DeckDisplay %s under installed programs (%s)" % (version, entry))

        driver_log = read(os.path.join(app, "virtual-display.log"))
        print(driver_log)
        check("RESULT installed" in driver_log, "the installer set up the virtual display")
        check(vdisplay.driver_installed() and vdisplay.installed_by_us(), "Windows knows the virtual display's device")
        settings = read(vdisplay.VDD_CONFIG)
        check(vdisplay.has_resolution(settings, 1280, 800), "the driver's settings offer 1280x800")

        lines = wait_for(lambda: [l for l in displays(exe, work) if "[virtual]" in l] and displays(exe, work), 60)
        print("\n".join(lines))
        virtual = [line for line in lines if "[virtual]" in line]
        check(len(virtual) == 1, "the installed program sees one more monitor and knows it is virtual")
        check("1280x800" in virtual[0], "the virtual monitor comes up in the Steam Deck's 1280x800")
        check(len(lines) >= 2 and "[primary]" not in virtual[0], "it extends the desktop instead of replacing the main screen")
        device = virtual[0].split()[1]
        before = len(lines)

        stream_virtual_display(exe, work, device)

        # ---- installing again (an update) must not disturb anything --------------------------------
        done = subprocess.run([setup, *SILENT, "/LOG=" + os.path.join(work, "setup2.log")], timeout=900)
        check(done.returncode == 0, "installing over the existing copy works")
        check("RESULT present" in read(os.path.join(app, "virtual-display.log")), "the second run leaves the driver alone")
        check(len([l for l in displays(exe, work) if "[virtual]" in l]) == 1, "there is still exactly one virtual monitor")

        # ---- uninstall ---------------------------------------------------------------------------------------
        uninstaller = os.path.join(app, "unins000.exe")
        check(os.path.isfile(uninstaller), "an uninstaller is installed")
        subprocess.run([uninstaller, *SILENT], timeout=600)
        gone = wait_for(lambda: not os.path.exists(exe) and not os.path.exists(uninstaller), 120)
        check(gone, "uninstalling removes the program")
        check(uninstall_entry() is None, "Windows no longer lists it")
        check(not os.path.exists(menu) and not os.path.exists(desktop), "the shortcuts are gone")
        check(wait_for(lambda: not vdisplay.driver_installed(), 30), "the virtual display's device is gone")
        check(not vdisplay.installed_by_us(), "nothing is left recorded in the registry")
        check(not os.path.exists(vdisplay.VDD_CONFIG), "the driver's settings file is removed")
        left = [name for name in os.listdir(app)] if os.path.isdir(app) else []
        check(not left, "the program folder is empty or gone (left: %s)" % left)

        # the display list comes from the source tree now: the installed program is gone
        from deckdisplay_host.displays import list_displays
        remaining = wait_for(lambda: [d for d in list_displays() if d.virtual] == [] and list_displays(), 30)
        check(remaining and len(remaining) == before - 1 and not any(d.virtual for d in remaining),
              "Windows is back to the monitors it had before")
    print("RESULT PASS")


if __name__ == "__main__":
    main()
