"""The Parsec Virtual Display Driver: a virtual monitor that exists only while DeckDisplay keeps it.

The driver (Parsec VDD, by Parsec Cloud) is a signed indirect display driver. It shows no
monitor by itself: a program opens the driver's device, asks it to plug a display in, and
then has to "ping" it about ten times a second. When the pings stop for about a second -
the program quit, crashed or hung - the driver unplugs every display it was keeping. So a
DeckDisplay that stops working can never leave Windows with a monitor nobody can see.

The control codes and the order of the calls follow nomi-san/parsec-vdd (core/parsec-vdd.h,
BSD-style licence), which documents the driver's interface:
    https://github.com/nomi-san/parsec-vdd

Parsec's own driver installer ships with DeckDisplay (drivers\\parsec-vdd-0.45.0.0.exe, put
there at build time); install() falls back to downloading it from Parsec only when that
copy is missing. Either way it runs only after Windows has confirmed a signature by
Parsec, and silently.
"""
from __future__ import annotations

import functools
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Callable, List, Optional, Tuple

log = logging.getLogger("deckdisplay.parsecvdd")

HARDWARE_ID = r"Root\Parsec\VDA"
ADAPTER_NAME = "Parsec Virtual Display Adapter"
DISPLAY_NAME = "ParsecVDA"

# 0.45 is the release Parsec's own app installs today. It is a signed, unmodified download.
INSTALLER_URL = "https://builds.parsec.app/vdd/parsec-vdd-0.45.0.0.exe"
INSTALLER_NAME = "parsec-vdd-0.45.0.0.exe"
# Parsec belongs to Unity since 2021: its builds are signed by one or the other.
SIGNERS = ("Parsec", "Unity Technologies")

# DeviceIoControl codes: CTL_CODE(FILE_DEVICE_UNKNOWN, 0x800 + n, METHOD_BUFFERED, access).
IOCTL_ADD = 0x0022E004
IOCTL_REMOVE = 0x0022A008
IOCTL_UPDATE = 0x0022A00C
IOCTL_VERSION = 0x0022E010

PING_INTERVAL = 0.1        # the driver unplugs its displays after about a second without a ping
IO_TIMEOUT_MS = 5000
PLUG_TIMEOUT = 8.0
CLOSE_TIMEOUT = 1.0
PING_TIMEOUT = 2.0

Log = Callable[[str], None]


def ctl_code(function: int, access: int) -> int:
    """CTL_CODE(FILE_DEVICE_UNKNOWN, function, METHOD_BUFFERED, access)."""
    return (0x22 << 16) | (access << 14) | (function << 2)


def remove_payload(index: int) -> bytes:
    """REMOVE takes the display's index as a 16-bit big-endian number, in a 32-byte buffer."""
    return ((index & 0xFFFF).to_bytes(2, "big")).ljust(32, b"\0")


# ---- is it installed --------------------------------------------------------------------------------

def driver_installed() -> bool:
    if sys.platform != "win32":
        return False
    from .vdisplay import device_present
    return device_present(HARDWARE_ID)


def available() -> bool:
    """The driver is installed and its device can be opened, so displays can be plugged in."""
    if sys.platform != "win32":
        return False
    try:
        handle = _open_device()
    except OSError:
        return False
    _close(handle)
    return True


# ---- talking to the driver (Windows) ---------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def _win():
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8)]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", GUID), ("Flags", wintypes.DWORD),
                    ("Reserved", ctypes.c_size_t)]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(GUID),
                                                     wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [wintypes.HANDLE, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                          ctypes.c_void_p, wintypes.DWORD,
                                                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                         ctypes.POINTER(OVERLAPPED)]
    kernel32.DeviceIoControl.restype = wintypes.BOOL
    kernel32.GetOverlappedResultEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED),
                                               ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.BOOL]
    kernel32.GetOverlappedResultEx.restype = wintypes.BOOL
    kernel32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED),
                                             ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    kernel32.GetOverlappedResult.restype = wintypes.BOOL
    kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
    kernel32.CancelIoEx.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    adapter = GUID(0x00B41627, 0x04C4, 0x429E, (ctypes.c_ubyte * 8)(0xA2, 0x6E, 0x02, 0x65, 0xCF, 0x50, 0xC8, 0xFA))
    return ctypes, wintypes, setupapi, kernel32, adapter, SP_DEVICE_INTERFACE_DATA, OVERLAPPED


INVALID_HANDLE = (1 << 64) - 1 if sys.maxsize > 2 ** 32 else (1 << 32) - 1


def _open_device() -> int:
    """A handle to the driver's adapter device, opened for overlapped I/O. Raises OSError."""
    ctypes, wintypes, setupapi, kernel32, adapter, SP_DEVICE_INTERFACE_DATA, _OVERLAPPED = _win()
    DIGCF_PRESENT, DIGCF_DEVICEINTERFACE = 0x2, 0x10
    devs = setupapi.SetupDiGetClassDevsW(ctypes.byref(adapter), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if not devs or devs == INVALID_HANDLE:
        raise OSError("the Parsec virtual display driver is not installed")
    try:
        index = 0
        while True:
            data = SP_DEVICE_INTERFACE_DATA()
            data.cbSize = ctypes.sizeof(data)
            if not setupapi.SetupDiEnumDeviceInterfaces(devs, None, ctypes.byref(adapter), index, ctypes.byref(data)):
                raise OSError("the Parsec virtual display driver is not running")
            index += 1
            size = wintypes.DWORD()
            setupapi.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(data), None, 0, ctypes.byref(size), None)
            if size.value < 8:
                continue
            buffer = ctypes.create_string_buffer(size.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA_W: a DWORD cbSize, then the path. cbSize is the size of the
            # structure with one character, padded: 8 on 64-bit Windows, 6 on 32-bit.
            ctypes.c_uint32.from_buffer(buffer).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(data), buffer, size,
                                                             ctypes.byref(size), None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buffer) + 4)
            GENERIC_RW = 0x80000000 | 0x40000000
            SHARE_RW = 0x1 | 0x2
            FLAGS = 0x80 | 0x20000000 | 0x40000000 | 0x80000000   # normal, no buffering, overlapped, write-through
            handle = kernel32.CreateFileW(path, GENERIC_RW, SHARE_RW, None, 3, FLAGS, None)
            if handle and handle != INVALID_HANDLE:
                return handle
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(devs)


def _close(handle: int) -> None:
    if handle and handle != INVALID_HANDLE:
        _win()[3].CloseHandle(handle)


def _ioctl(handle: int, code: int, payload: bytes = b"") -> int:
    """One request to the driver; returns the DWORD it answers. Raises OSError on failure or timeout."""
    ctypes, wintypes, _setupapi, kernel32, _adapter, _data, OVERLAPPED = _win()
    inbuf = ctypes.create_string_buffer(payload[:32].ljust(32, b"\0"), 32)
    outbuf = wintypes.DWORD(0)
    done = wintypes.DWORD(0)
    overlapped = OVERLAPPED()
    overlapped.hEvent = kernel32.CreateEventW(None, True, False, None)
    if not overlapped.hEvent:
        raise OSError("CreateEvent failed")
    try:
        if kernel32.DeviceIoControl(handle, code, inbuf, 32, ctypes.byref(outbuf), 4, None, ctypes.byref(overlapped)):
            return int(outbuf.value)
        error = ctypes.get_last_error()
        if error != 997:  # ERROR_IO_PENDING is the only asynchronous success case
            raise OSError("the driver rejected request 0x%08X (error %d)" % (code, error))
        if not kernel32.GetOverlappedResultEx(handle, ctypes.byref(overlapped), ctypes.byref(done), IO_TIMEOUT_MS, False):
            error = ctypes.get_last_error()
            # The request must be finished before its buffers go away.
            kernel32.CancelIoEx(handle, ctypes.byref(overlapped))
            kernel32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(done), True)
            raise OSError("the driver did not answer request 0x%08X (error %d)" % (code, error))
        return int(outbuf.value)
    finally:
        kernel32.CloseHandle(overlapped.hEvent)


# ---- one virtual display, kept alive -----------------------------------------------------------------

class VirtualDisplay:
    """Plugs one Parsec virtual display in and keeps it there until close().

    plug() opens the driver, adds a display and starts the thread that pings the driver.
    close() unplugs the display and stops; if this process dies instead, the driver
    unplugs it by itself about a second later.
    """

    def __init__(self, opener=_open_device, ioctl=_ioctl, closer=_close) -> None:
        self._open, self._ioctl, self._close = opener, ioctl, closer
        self._index: Optional[int] = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error: Optional[OSError] = None
        self._worker = threading.Thread(target=self._run, name="parsec-vdd", daemon=True)
        self.failures = 0
        self.last_ping = 0.0
        self.keep_display: Optional[Callable[[], bool]] = None

    @property
    def plugged(self) -> bool:
        return self._index is not None and not self._stop.is_set()

    @property
    def closing(self) -> bool:
        return self._stop.is_set()

    def plug(self) -> int:
        """One worker per monitor. Never transfer its handle while Windows owns an I/O buffer."""
        if self._stop.is_set():
            raise OSError("the previous virtual display is closing")
        if self._worker.ident is None:
            self._worker.start()
        if not self._ready.wait(PLUG_TIMEOUT):
            self._stop.set()
            raise OSError("timed out waiting for the virtual display")
        if self._error:
            raise self._error
        index = self._index
        if index is None or self._stop.is_set():
            raise OSError("the virtual display was closed during startup")
        return index

    def _run(self) -> None:
        handle = None
        try:
            handle = self._open()
            if self._stop.is_set():
                return
            index = self._ioctl(handle, IOCTL_ADD)
            if index > 0xFFFF:
                raise OSError("the driver refused to add a display")
            self._index = index
            if self._stop.is_set():
                return
            self._ioctl(handle, IOCTL_UPDATE)
            self.last_ping = time.monotonic()
            if self.keep_display:
                threading.Thread(target=self._watch, name="parsec-watch", daemon=True).start()
            self._ready.set()
            while not self._stop.wait(PING_INTERVAL):
                try:
                    self._ioctl(handle, IOCTL_UPDATE)
                    self.last_ping = time.monotonic()
                    self.failures = 0
                except OSError as exc:
                    self.failures += 1
                    if self.failures == 1:
                        log.warning("the virtual display driver did not take a ping: %s", exc)
        except OSError as exc:
            self._error = exc
        finally:
            self._stop.set()
            try:
                if handle is not None:
                    if self._index is not None:
                        try:
                            self._ioctl(handle, IOCTL_REMOVE, remove_payload(self._index))
                            self._ioctl(handle, IOCTL_UPDATE)
                        except OSError as exc:
                            log.warning("could not unplug the virtual display: %s", exc)
                    self._close(handle)
            finally:
                self._index = None
                self._ready.set()

    def _watch(self) -> None:
        # This thread must never make a driver call, even on shutdown.
        while not self._stop.wait(0.2):
            try:
                if self.keep_display is not None and self.keep_display():
                    continue
            except Exception:
                log.exception("virtual display watchdog failed")
            self._stop.set()
            return

    def request_close(self) -> None:
        """Stop keepalives without joining the driver thread."""
        self._stop.set()

    def close(self) -> bool:
        """Request release. False means the worker still owns the device."""
        self._stop.set()
        if self._worker.ident is not None:
            self._worker.join(timeout=CLOSE_TIMEOUT)
        return not self._worker.is_alive()


# The helper owns exactly one device and one display. The parent sends the
# keepalives, so a dead or suspended host cannot leave a self-pinging helper.
def _worker_command() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--display-worker"]
    launcher = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run_host.pyw")
    return [sys.executable, launcher, "--display-worker"]


def serve_driver() -> int:
    """Private pipe protocol. Only the helper knows the device handle and screen index."""
    if sys.stdin is None or sys.stdout is None:
        return 2
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    handle, index = None, None
    try:
        if source.read(1) != b"A":
            return 2
        handle = _open_device()
        added = _ioctl(handle, IOCTL_ADD)
        if added > 0xFFFF:
            return 1
        index = added
        sink.write(b"%d\n" % index)
        sink.flush()
        while True:
            command = source.read(1)
            if not command:
                return 0
            try:
                if command == b"P":
                    _ioctl(handle, IOCTL_UPDATE)
                elif command == b"R" and index is not None:
                    _ioctl(handle, IOCTL_REMOVE, remove_payload(index))
                    index = None
                else:
                    return 2
                reply = b"0\n"
            except OSError:
                reply = b"-1\n"
            sink.write(reply)
            sink.flush()
    except OSError:
        return 1
    finally:
        if handle is not None:
            if index is not None:
                try:
                    _ioctl(handle, IOCTL_REMOVE, remove_payload(index))
                    _ioctl(handle, IOCTL_UPDATE)
                except OSError:
                    pass
            _close(handle)


class IsolatedDisplay(VirtualDisplay):
    """Use a separate process for potentially blocking Windows driver calls."""

    def __init__(self) -> None:
        self.process: Optional[subprocess.Popen] = None
        super().__init__(self._launch, self._request, self._finish)

    def _launch(self):
        self.process = subprocess.Popen(_worker_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log.info("Started virtual display helper pid=%d", self.process.pid)
        return self.process

    @staticmethod
    def _request(proc, code, payload=b"") -> int:
        command = {IOCTL_ADD: b"A", IOCTL_UPDATE: b"P", IOCTL_REMOVE: b"R"}[code]
        proc.stdin.write(command)
        proc.stdin.flush()
        answer = proc.stdout.readline(16)
        # Accept both a binary LF and a Windows text-mode CRLF.
        digits = answer[:-2] if answer.endswith(b"\r\n") else answer[:-1]
        if not answer.endswith(b"\n") or not digits.isdigit():
            raise OSError("virtual display helper failed on %s" % command.decode())
        return int(digits)

    @staticmethod
    def _finish(proc) -> None:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)
        finally:
            proc.stdout.close()

    def close(self) -> bool:
        done = super().close()
        if done and (self.process is None or self.process.poll() is not None):
            return True
        # The pipe reader can be stuck behind a driver request that never
        # completes. Terminate only this helper. Its caller never owns the I/O.
        proc = self.process
        if proc is not None and proc.poll() is None:
            log.error("Terminating unresponsive virtual display helper pid=%d", proc.pid)
            try:
                proc.kill()
            except OSError:
                log.exception("Could not terminate display helper")
        return False


# ---- installing the driver -------------------------------------------------------------------------

def signature(path: str) -> Tuple[bool, str]:
    """(trusted, signer): whether Windows trusts the file's Authenticode signature - the same
    check Windows makes before it runs a downloaded program - and who signed it.

    Uses WinVerifyTrust directly. The signer's certificate is read from the verified state:
    WTHelperProvDataFromStateData -> the first signer -> its certificate -> its display name.
    """
    if sys.platform != "win32":
        return False, ""
    import ctypes
    from ctypes import wintypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8)]

    class WINTRUST_FILE_INFO(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pcwszFilePath", wintypes.LPCWSTR), ("hFile", wintypes.HANDLE),
                    ("pgKnownSubject", ctypes.c_void_p)]

    class WINTRUST_DATA(ctypes.Structure):
        _fields_ = [("cbStruct", wintypes.DWORD), ("pPolicyCallbackData", ctypes.c_void_p),
                    ("pSIPClientData", ctypes.c_void_p), ("dwUIChoice", wintypes.DWORD),
                    ("fdwRevocationChecks", wintypes.DWORD), ("dwUnionChoice", wintypes.DWORD),
                    ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)), ("dwStateAction", wintypes.DWORD),
                    ("hWVTStateData", wintypes.HANDLE), ("pwszURLReference", wintypes.LPCWSTR),
                    ("dwProvFlags", wintypes.DWORD), ("dwUIContext", wintypes.DWORD),
                    ("pSignatureSettings", ctypes.c_void_p)]

    wintrust = ctypes.WinDLL("wintrust", use_last_error=True)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    wintrust.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(WINTRUST_DATA)]
    wintrust.WinVerifyTrust.restype = ctypes.c_long
    wintrust.WTHelperProvDataFromStateData.argtypes = [wintypes.HANDLE]
    wintrust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    wintrust.WTHelperGetProvSignerFromChain.restype = ctypes.c_void_p
    wintrust.WTHelperGetProvCertFromChain.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    wintrust.WTHelperGetProvCertFromChain.restype = ctypes.c_void_p
    crypt32.CertGetNameStringW.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                           wintypes.LPWSTR, wintypes.DWORD]
    crypt32.CertGetNameStringW.restype = wintypes.DWORD

    action = GUID(0x00AAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE))
    info = WINTRUST_FILE_INFO(ctypes.sizeof(WINTRUST_FILE_INFO), path, None, None)
    data = WINTRUST_DATA()
    data.cbStruct = ctypes.sizeof(WINTRUST_DATA)
    data.dwUIChoice = 2              # WTD_UI_NONE
    data.fdwRevocationChecks = 0     # WTD_REVOKE_NONE
    data.dwUnionChoice = 1           # WTD_CHOICE_FILE
    data.pFile = ctypes.pointer(info)
    data.dwStateAction = 1           # WTD_STATEACTION_VERIFY
    status = wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))
    signer = ""
    try:
        provider = wintrust.WTHelperProvDataFromStateData(data.hWVTStateData) if data.hWVTStateData else None
        first = wintrust.WTHelperGetProvSignerFromChain(provider, 0, False, 0) if provider else None
        cert = wintrust.WTHelperGetProvCertFromChain(first, 0) if first else None
        if cert:
            # CRYPT_PROVIDER_CERT: DWORD cbStruct, then (aligned) PCCERT_CONTEXT pCert.
            context = ctypes.c_void_p.from_address(cert + ctypes.sizeof(ctypes.c_void_p)).value
            if context:
                name = ctypes.create_unicode_buffer(512)
                crypt32.CertGetNameStringW(context, 4, 0, None, name, 512)   # CERT_NAME_SIMPLE_DISPLAY_TYPE
                signer = name.value
    finally:
        data.dwStateAction = 2       # WTD_STATEACTION_CLOSE
        wintrust.WinVerifyTrust(None, ctypes.byref(action), ctypes.byref(data))
    return status == 0, signer


def signed_by_parsec(path: str) -> bool:
    trusted, signer = signature(path)
    return trusted and any(name.lower() in signer.lower() for name in SIGNERS)


def local_installer() -> Optional[str]:
    """The installer shipped with DeckDisplay (drivers\\), or one placed next to it, if there is one."""
    candidates = [os.environ.get("DECKDISPLAY_PARSEC_VDD", "")]
    base = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    candidates += [os.path.join(base, INSTALLER_NAME), os.path.join(base, "drivers", INSTALLER_NAME)]
    return next((c for c in candidates if c and os.path.isfile(c)), None)


def download_installer(log_: Log, folder: Optional[str] = None) -> Optional[str]:
    folder = folder or tempfile.mkdtemp(prefix="deckdisplay-parsec-")
    path = os.path.join(folder, INSTALLER_NAME)
    log_("downloading %s" % INSTALLER_URL)
    try:
        request = urllib.request.Request(INSTALLER_URL, headers={"User-Agent": "DeckDisplay"})
        with urllib.request.urlopen(request, timeout=120) as response, open(path, "wb") as out:  # noqa: S310
            while True:
                block = response.read(1 << 16)
                if not block:
                    break
                out.write(block)
    except OSError as exc:
        log_("could not download the Parsec virtual display driver: %s" % exc)
        return None
    return path


def install(log_: Log, wait: Callable[[float], None] = time.sleep) -> str:
    """Installs the driver (administrator rights needed). Returns "installed", "present",
    "no_files" (no installer could be had: offline), "untrusted" or "failed"."""
    if driver_installed():
        log_("the Parsec virtual display driver is already installed")
        return "present"
    path = local_installer() or download_installer(log_)
    if path is None:
        return "no_files"
    trusted, signer = signature(path)
    log_("signature of %s: %s, signed by %s" % (os.path.basename(path), "trusted" if trusted else "NOT trusted",
                                                signer or "nobody"))
    if not (trusted and any(name.lower() in signer.lower() for name in SIGNERS)):
        log_("not running it: it must carry a signature by %s that Windows trusts" % " or ".join(SIGNERS))
        return "untrusted"
    try:
        code = subprocess.run([path, "/S"], timeout=300).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        log_("the Parsec driver installer could not run: %s" % exc)
        return "failed"
    for _attempt in range(60):
        if driver_installed():
            log_("the Parsec virtual display driver is installed")
            return "installed"
        wait(0.5)
    log_("the Parsec driver installer ended with code %d, but its device did not appear" % code)
    return "failed"


def uninstall_commands() -> List[str]:
    """The uninstall command lines Windows lists for the Parsec virtual display driver."""
    if sys.platform != "win32":
        return []
    import winreg
    found = []
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                                  0, winreg.KEY_READ | view)
        except OSError:
            continue
        with root:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                try:
                    with winreg.OpenKey(root, name) as entry:
                        title = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                        command = str(winreg.QueryValueEx(entry, "UninstallString")[0])
                except OSError:
                    continue
                if "parsec" in title.lower() and "virtual display" in title.lower() and command not in found:
                    found.append(command)
    return found


def uninstall(log_: Log, wait: Callable[[float], None] = time.sleep) -> str:
    """Runs the driver's own uninstaller silently. Returns "removed", "absent" or "failed"."""
    commands = uninstall_commands()
    if not commands and not driver_installed():
        return "absent"
    if not commands:
        # No uninstaller registered: take the device away directly, as for the old driver.
        from .vdisplay import DISPLAY_CLASS_GUID, bundled_driver_dir
        tool = os.path.join(bundled_driver_dir() or "", "nefconc.exe")
        if os.path.isfile(tool):
            log_("removing the device %s" % HARDWARE_ID)
            subprocess.run([tool, "--remove-device-node", "--hardware-id", HARDWARE_ID, "--class-guid",
                            DISPLAY_CLASS_GUID], timeout=120, capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for command in commands:
        log_("running %s /S" % command)
        try:
            subprocess.run(command + " /S", timeout=300, shell=False)
        except (OSError, subprocess.SubprocessError) as exc:
            log_("the Parsec driver's uninstaller could not run: %s" % exc)
    for _attempt in range(40):
        if not driver_installed():
            log_("the Parsec virtual display driver is removed")
            return "removed"
        wait(0.5)
    log_("the Parsec virtual display driver is still there")
    return "failed"
