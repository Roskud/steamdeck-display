"""The virtual display: a driver that makes Windows believe one more monitor is connected.

Since 2.2 DeckDisplay uses the Parsec Virtual Display Driver (see parsecvdd.py): install()
sets it up, and the display exists only while a Steam Deck is connected. What follows below
about the "Virtual Display Driver" (MttVDD) is what versions up to 2.1 installed; it is kept
so that an update or an uninstall can take that driver away again (remove_legacy()).

DeckDisplay ships the "Virtual Display Driver" (https://github.com/VirtualDrivers/Virtual-Display-Driver,
MIT licence) and can install it, so that the Steam Deck becomes a separate second screen
instead of a copy of the main one. Installing follows that project's own unattended
procedure: the certificates of the driver's signature go into the machine's "trusted
publishers" (Windows then installs the driver without a prompt), and nefcon
(https://github.com/nefarius/nefcon) creates the device and installs the driver.

The driver reads the modes it offers from C:\\VirtualDisplayDriver\\vdd_settings.xml. The
first mode listed there is the one Windows starts with, so the file written here begins
with the Steam Deck's own 1280x800.

Everything this module adds is recorded under HKLM\\SOFTWARE\\DeckDisplay, and removing the
display takes away exactly that: a driver the user installed some other way is left alone.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, List, Optional, Tuple

VDD_DIR = r"C:\VirtualDisplayDriver"
VDD_CONFIG = VDD_DIR + r"\vdd_settings.xml"
HARDWARE_ID = r"Root\MttVDD"
DISPLAY_CLASS_GUID = "4d36e968-e325-11ce-bfc1-08002be10318"
REGISTRY_KEY = r"SOFTWARE\DeckDisplay"
STORE = "TrustedPublisher"
STORE_KEY = r"SOFTWARE\Microsoft\SystemCertificates\TrustedPublisher\Certificates"

# Exit codes of "DeckDisplay.exe --install-virtual-display" / "--remove-virtual-display".
EXIT_CODES = {"installed": 0, "present": 0, "removed": 0, "absent": 0, "not_ours": 0, "reboot": 0,
              "no_files": 10, "not_admin": 11, "failed": 12, "untrusted": 13}

# What the driver offers. The first resolution is the mode Windows starts with; its refresh
# rate is the starting one, the global list is offered for every resolution. Kept to what
# is least likely to upset a graphics driver: 60 Hz only, and the cursor drawn into the
# picture rather than as a hardware cursor.
DEFAULT_SETTINGS = """<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>1</count>
    </monitors>
    <gpu>
        <friendlyname>default</friendlyname>
    </gpu>
    <global>
        <g_refresh_rate>60</g_refresh_rate>
    </global>
    <resolutions>
        <resolution>
            <width>1280</width>
            <height>800</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>1920</width>
            <height>1200</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>1920</width>
            <height>1080</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>2560</width>
            <height>1600</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>2560</width>
            <height>1440</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
    </resolutions>
    <options>
        <CustomEdid>false</CustomEdid>
        <PreventSpoof>false</PreventSpoof>
        <EdidCeaOverride>false</EdidCeaOverride>
        <HardwareCursor>false</HardwareCursor>
        <SDR10bit>false</SDR10bit>
        <HDRPlus>false</HDRPlus>
        <logging>false</logging>
        <debuglogging>false</debuglogging>
    </options>
</vdd_settings>
"""

_ENTRY = r"<resolution>\s*<width>\s*%d\s*</width>\s*<height>\s*%d\s*</height>"
Log = Callable[[str], None]


# ---- the settings file ------------------------------------------------------------------------

def has_resolution(xml_text: str, width: int, height: int) -> bool:
    return re.search(_ENTRY % (width, height), xml_text) is not None


def add_resolution(xml_text: str, width: int, height: int, refresh: int = 60) -> str:
    """Returns the text with a <resolution> entry added in front of </resolutions>."""
    if has_resolution(xml_text, width, height):
        return xml_text
    closing = re.search(r"^([ \t]*)</resolutions>", xml_text, re.MULTILINE)
    if closing is None:
        raise ValueError("no <resolutions> section in the settings file")
    newline = "\r\n" if "\r\n" in xml_text else "\n"
    # Indent like the entries that are already there.
    existing = re.search(r"^([ \t]*)<resolution>\s*?$\s*^([ \t]*)<width>", xml_text, re.MULTILINE)
    outer = existing.group(1) if existing else closing.group(1) + "    "
    inner = existing.group(2) if existing else outer + "    "
    block = newline.join([
        outer + "<resolution>",
        inner + "<width>%d</width>" % width,
        inner + "<height>%d</height>" % height,
        inner + "<refresh_rate>%d</refresh_rate>" % refresh,
        outer + "</resolution>",
    ]) + newline
    return xml_text[:closing.start()] + block + xml_text[closing.start():]


def ensure_resolution(width: int = 1280, height: int = 800, path: str = VDD_CONFIG) -> str:
    """Makes sure the driver offers width x height.

    Returns one of: "missing" (the driver's settings file does not exist), "present"
    (nothing to do), "added" (file updated, backup written), "denied" (no permission to
    write) or "invalid" (the file does not look like the driver's settings).
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "denied"
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        return "invalid"
    if has_resolution(text, width, height):
        return "present"
    try:
        updated = add_resolution(text, width, height)
    except ValueError:
        return "invalid"
    try:
        shutil.copyfile(path, path + ".deckdisplay-backup")
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(bom + updated.encode("utf-8"))
        os.replace(tmp, path)
    except OSError:
        return "denied"
    return "added"


def tune_settings(xml_text: str) -> str:
    """The settings with the cautious choices of DEFAULT_SETTINGS applied: no refresh rate but
    60 Hz, and no hardware cursor. Everything else is left as it is."""
    text = xml_text
    if re.search(r"<g_refresh_rate>\s*60\s*</g_refresh_rate>", text):
        text = re.sub(r"^[ \t]*<g_refresh_rate>\s*(?!60\s*<)\d+\s*</g_refresh_rate>[ \t]*\r?\n", "", text,
                      flags=re.MULTILINE)
    return re.sub(r"<HardwareCursor>\s*true\s*</HardwareCursor>", "<HardwareCursor>false</HardwareCursor>", text,
                  flags=re.IGNORECASE)


def apply_safe_settings(path: str = VDD_CONFIG) -> str:
    """Rewrites the driver's settings file with tune_settings().

    Returns "missing", "present" (nothing to change), "changed" (written; the first original
    is kept as a backup; the driver reads it when it next starts), "denied" or "invalid".
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "denied"
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        return "invalid"
    if "<vdd_settings>" not in text:
        return "invalid"
    updated = tune_settings(text)
    if updated == text:
        return "present"
    try:
        if not os.path.exists(path + ".deckdisplay-backup"):
            shutil.copyfile(path, path + ".deckdisplay-backup")
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(bom + updated.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        return "denied"
    return "changed"


# ---- the certificates of the driver's signature ----------------------------------------------------

def _der_items(data: bytes, start: int, end: int) -> List[Tuple[int, int, int, int]]:
    """The DER elements between start and end: (tag, start of the element, start of its content, end)."""
    items = []
    pos = start
    while pos < end:
        tag = data[pos]
        length = data[pos + 1]
        header = 2
        if length & 0x80:
            count = length & 0x7F
            if count == 0 or count > 4:
                raise ValueError("unsupported length encoding")
            length = int.from_bytes(data[pos + 2:pos + 2 + count], "big")
            header += count
        content = pos + header
        if content + length > end:
            raise ValueError("element runs past its container")
        items.append((tag, pos, content, content + length))
        pos = content + length
    return items


def certificates_in_catalog(data: bytes) -> List[bytes]:
    """The certificates (DER) carried in a signed catalog file: the signer's and those above it.

    A .cat file is a PKCS #7 "signed data" structure:
        ContentInfo { type, [0] SignedData { version, digests, content, [0] certificates, ..., signers } }
    """
    try:
        outer = _der_items(data, 0, len(data))
        if not outer or outer[0][0] != 0x30:
            return []
        info = _der_items(data, outer[0][2], outer[0][3])
        wrapped = next((item for item in info if item[0] == 0xA0), None)
        if wrapped is None:
            return []
        signed = _der_items(data, wrapped[2], wrapped[3])
        if not signed or signed[0][0] != 0x30:
            return []
        fields = _der_items(data, signed[0][2], signed[0][3])
        carried = next((item for item in fields[3:] if item[0] == 0xA0), None)
        if carried is None:
            return []
        return [data[begin:end] for tag, begin, _content, end in _der_items(data, carried[2], carried[3]) if tag == 0x30]
    except (ValueError, IndexError):
        return []


def thumbprint(certificate: bytes) -> str:
    """What Windows calls a certificate's thumbprint: the SHA-1 of its DER form, in upper-case hex."""
    return hashlib.sha1(certificate).hexdigest().upper()  # noqa: S324 - an identifier, not a security measure


# ---- what is installed ---------------------------------------------------------------------------------

def bundled_driver_dir() -> Optional[str]:
    """The folder with the driver tools shipped with DeckDisplay (nefconc.exe), if it is there."""
    candidates = [os.environ.get("DECKDISPLAY_VDD_DIR", "")]
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(os.path.dirname(sys.executable), "drivers", "vdd"))
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(os.path.dirname(here), "dist", "DeckDisplay", "drivers", "vdd"))
    for folder in candidates:
        # Since 2.2 only the tool that removes the old driver is shipped; the driver files
        # themselves are there only in builds that still carry them.
        if folder and os.path.isfile(os.path.join(folder, "nefconc.exe")):
            return folder
    return None


def driver_installed() -> bool:
    """Is the old virtual display's (MttVDD) device known to Windows (installed by DeckDisplay or by anyone else)?"""
    return device_present(HARDWARE_ID)


def any_virtual_display_driver() -> bool:
    """Is a virtual display driver DeckDisplay can use installed: Parsec's, or the old one?"""
    from . import parsecvdd
    return parsecvdd.driver_installed() or driver_installed()


def device_present(hardware_id: str) -> bool:
    """Does Windows know a root-enumerated device with this hardware id?"""
    if sys.platform != "win32":
        return False
    import winreg
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Enum\ROOT")
    except OSError:
        return False
    with root:
        for group in _subkeys(root):
            try:
                with winreg.OpenKey(root, group) as devices:
                    for instance in _subkeys(devices):
                        try:
                            with winreg.OpenKey(devices, instance) as device:
                                ids, _kind = winreg.QueryValueEx(device, "HardwareID")
                        except OSError:
                            continue
                        if isinstance(ids, str):
                            ids = [ids]
                        if any(str(item).lower() == hardware_id.lower() for item in ids or ()):
                            return True
            except OSError:
                continue
    return False


def _subkeys(key) -> List[str]:
    import winreg
    names = []
    index = 0
    while True:
        try:
            names.append(winreg.EnumKey(key, index))
        except OSError:
            return names
        index += 1


def installed_by_us() -> bool:
    """Did DeckDisplay (2.1 and older) install the old virtual display driver?"""
    return sys.platform == "win32" and bool(_recorded("VirtualDisplay", 0))


def installed_parsec_by_us() -> bool:
    return sys.platform == "win32" and bool(_recorded("ParsecVirtualDisplay", 0))


def is_admin() -> bool:
    if sys.platform != "win32":
        return False
    import ctypes
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def _recorded(name: str, default):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return default


def _record(name: str, value) -> None:
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if isinstance(value, int):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)
        else:
            winreg.SetValueEx(key, name, 0, winreg.REG_MULTI_SZ, list(value))


def _forget() -> None:
    import winreg
    for name in ("VirtualDisplay", "VirtualDisplayCertificates", "VirtualDisplaySettings"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except OSError:
            pass
    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY)   # only succeeds once it is empty
    except OSError:
        pass


def _certificate_trusted(mark: str) -> bool:
    import winreg
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, STORE_KEY + "\\" + mark))
        return True
    except OSError:
        return False


def _run(command: List[str], log: Log, timeout: float = 120.0) -> int:
    """Runs a helper program without a console window; its output goes to the log."""
    try:
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        log("%s: %s" % (os.path.basename(command[0]), exc))
        return -1
    for line in done.stdout.decode("utf-8", "replace").splitlines():
        if line.strip():
            log("  " + line.strip())
    return done.returncode


# ---- installing and removing ---------------------------------------------------------------------------

def install_legacy(log: Log = lambda _text: None) -> str:
    """Installs the old virtual display (MttVDD), as versions up to 2.1 did. Needs administrator rights.

    Returns "installed", "present" (the driver was there already), "reboot" (installed, Windows
    wants a restart), "no_files" (this copy of DeckDisplay has no driver files), "not_admin"
    or "failed".
    """
    if sys.platform != "win32":
        return "failed"
    if driver_installed():
        log("the virtual display driver is already installed")
        state = ensure_resolution(1280, 800)
        if state == "added":
            log("added 1280x800 to %s (the old file is kept as a backup)" % VDD_CONFIG)
        if installed_by_us() and apply_safe_settings() == "changed":
            log("updated %s: 60 Hz only, no hardware cursor; restart Windows to apply" % VDD_CONFIG)
        return "present"
    folder = bundled_driver_dir()
    if folder is None or not os.path.isfile(os.path.join(folder, "MttVDD.inf")):
        log("the driver files are not part of this copy of DeckDisplay")
        return "no_files"
    if not is_admin():
        log("installing a driver needs administrator rights")
        return "not_admin"

    # 1. The modes: written before the driver starts, so that it comes up in 1280x800.
    try:
        if os.path.exists(VDD_CONFIG):
            state = ensure_resolution(1280, 800)
            log("settings file kept (%s): 1280x800 %s" % (VDD_CONFIG, state))
        else:
            os.makedirs(VDD_DIR, exist_ok=True)
            with open(VDD_CONFIG, "w", encoding="utf-8", newline="\r\n") as fh:
                fh.write(DEFAULT_SETTINGS)
            _record("VirtualDisplaySettings", 1)
            log("wrote %s" % VDD_CONFIG)
    except OSError as exc:
        log("could not write %s: %s" % (VDD_CONFIG, exc))

    # 2. The publisher of the driver becomes a trusted one: no "install this device software?" prompt.
    with open(os.path.join(folder, "mttvdd.cat"), "rb") as fh:
        certificates = certificates_in_catalog(fh.read())
    if not certificates:
        log("the driver's catalog carries no certificates")
        return "failed"
    added = list(_recorded("VirtualDisplayCertificates", []) or [])
    work = tempfile.mkdtemp(prefix="deckdisplay-vdd-")
    try:
        for certificate in certificates:
            mark = thumbprint(certificate)
            if _certificate_trusted(mark):
                continue
            path = os.path.join(work, mark + ".cer")
            with open(path, "wb") as fh:
                fh.write(certificate)
            if _run(["certutil.exe", "-addstore", "-f", STORE, path], log) != 0:
                log("could not add certificate %s to the trusted publishers" % mark)
                return "failed"
            added.append(mark)
            _record("VirtualDisplayCertificates", added)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 3. The device and its driver.
    code = _run([os.path.join(folder, "nefconc.exe"), "install", os.path.join(folder, "MttVDD.inf"), HARDWARE_ID], log)
    if code not in (0, 3010):
        log("the driver installer ended with code %d" % code)
        return "failed"
    _record("VirtualDisplay", 1)
    for _attempt in range(30):
        if driver_installed():
            break
        time.sleep(0.5)
    else:
        log("the driver was installed but its device did not appear")
        return "failed"
    log("the virtual display is installed")
    return "reboot" if code == 3010 else "installed"


def remove_legacy(log: Log = lambda _text: None, only_ours: bool = True) -> str:
    """Removes the old virtual display (MttVDD) again. Needs administrator rights.

    Returns "removed", "absent" (there was nothing to remove), "not_ours" (the driver is
    there but DeckDisplay did not install it, so it stays), "not_admin" or "failed".
    """
    if sys.platform != "win32":
        return "failed"
    present, ours = driver_installed(), installed_by_us()
    if not present and not ours:
        return "absent"
    if present and only_ours and not ours:
        log("the virtual display driver was not installed by DeckDisplay: leaving it in place")
        return "not_ours"
    if not is_admin():
        log("removing a driver needs administrator rights")
        return "not_admin"
    result = "removed"
    if present:
        tool = os.path.join(bundled_driver_dir() or "", "nefconc.exe")
        code = _run([tool, "--remove-device-node", "--hardware-id", HARDWARE_ID, "--class-guid", DISPLAY_CLASS_GUID], log)
        if code not in (0, 3010):
            log("the driver could not be removed (code %d)" % code)
            result = "failed"
    for mark in _recorded("VirtualDisplayCertificates", []) or []:
        _run(["certutil.exe", "-delstore", STORE, mark], log)
    if _recorded("VirtualDisplaySettings", 0):
        for name in (VDD_CONFIG, VDD_CONFIG + ".deckdisplay-backup"):
            try:
                os.remove(name)
            except OSError:
                pass
        try:
            os.rmdir(VDD_DIR)      # only if nothing else lives there
        except OSError:
            pass
    if result == "removed":
        _forget()
        log("the virtual display is removed")
    return result


# ---- what the installer and the window call --------------------------------------------------------

def install(log: Log = lambda _text: None) -> str:
    """Sets up the virtual display: the Parsec driver goes in, the old one DeckDisplay put in
    earlier comes out. Needs administrator rights unless there is nothing to do.

    Returns "installed", "present", "no_files" (the driver could not be downloaded),
    "untrusted" (the download is not signed by Parsec), "not_admin" or "failed".
    """
    from . import parsecvdd
    if sys.platform != "win32":
        return "failed"
    if parsecvdd.driver_installed() and not installed_by_us():
        log("the Parsec virtual display driver is already installed")
        return "present"
    if not is_admin():
        log("installing a driver needs administrator rights")
        return "not_admin"
    if installed_by_us():
        log("taking away the virtual display driver earlier versions of DeckDisplay installed")
        if remove_legacy(log) == "failed":
            log("the old virtual display driver could not be removed; carrying on")
    result = parsecvdd.install(log)
    if result == "installed":
        _record("ParsecVirtualDisplay", 1)
    return result


def remove(log: Log = lambda _text: None, only_ours: bool = True) -> str:
    """Takes away what install() set up (and the old driver of earlier versions).

    Returns "removed", "absent", "not_ours" (a driver is there, but DeckDisplay did not
    install it, so it stays), "not_admin" or "failed".
    """
    from . import parsecvdd
    if sys.platform != "win32":
        return "failed"
    parsec_ours = installed_parsec_by_us()
    legacy_work = installed_by_us() or (driver_installed() and not only_ours)
    parsec_work = parsec_ours or (parsecvdd.driver_installed() and not only_ours)
    if not legacy_work and not parsec_work:
        if parsecvdd.driver_installed() or driver_installed():
            log("the virtual display driver was not installed by DeckDisplay: leaving it in place")
            return "not_ours"
        return "absent"
    if not is_admin():
        log("removing a driver needs administrator rights")
        return "not_admin"
    results = []
    if legacy_work:
        results.append(remove_legacy(log, only_ours))
    if parsec_work:
        result = parsecvdd.uninstall(log)
        results.append(result)
        if result in ("removed", "absent"):
            _forget_value("ParsecVirtualDisplay")
            _forget_value("")       # drops the key once it is empty
    if "failed" in results:
        return "failed"
    return "removed" if "removed" in results else "absent"


def _forget_value(name: str) -> None:
    import winreg
    if name:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except OSError:
            pass
        return
    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, REGISTRY_KEY)   # only succeeds once it is empty
    except OSError:
        pass


def run_elevated(action: str, log_file: str = "") -> str:
    """Runs "install" or "remove" in a copy of this program started as administrator (Windows asks).

    Returns what install()/remove() returned there, or "not_admin" if the question was declined.
    """
    if sys.platform != "win32":
        return "failed"
    import ctypes
    from ctypes import wintypes

    class ShellExecuteInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                    ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                    ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

    arguments = ["--%s-virtual-display" % action]
    if log_file:
        arguments += ["--log-file", log_file]
    if getattr(sys, "frozen", False):
        program = sys.executable
    else:
        program = sys.executable
        arguments = ["-m", "deckdisplay_host"] + arguments
    info = ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040          # SEE_MASK_NOCLOSEPROCESS: hand back the process to wait for
    info.lpVerb = "runas"
    info.lpFile = program
    info.lpParameters = subprocess.list2cmdline(arguments)
    info.lpDirectory = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if not getattr(sys, "frozen", False) else None
    info.nShow = 0
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(info)) or not info.hProcess:
        return "not_admin"           # the person said no at the Windows prompt
    kernel32.WaitForSingleObject(wintypes.HANDLE(info.hProcess), 0xFFFFFFFF)
    code = wintypes.DWORD()
    kernel32.GetExitCodeProcess(wintypes.HANDLE(info.hProcess), ctypes.byref(code))
    kernel32.CloseHandle(wintypes.HANDLE(info.hProcess))
    if code.value == 0:
        return "installed" if action == "install" else "removed"
    return {10: "no_files", 11: "not_admin", 13: "untrusted"}.get(code.value, "failed")
