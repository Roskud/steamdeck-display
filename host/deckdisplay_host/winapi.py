"""Thin ctypes bindings for the Win32 pieces DeckDisplay needs (Windows only).

Covers: DPI awareness, monitor enumeration (user32), DXGI adapter/output enumeration,
and the structures for SendInput / touch injection. Importing this module on another
platform raises ImportError.
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import List, Optional, Tuple

if sys.platform != "win32":  # pragma: no cover
    raise ImportError("deckdisplay_host.winapi is only available on Windows")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t


# ---- DPI ------------------------------------------------------------------------------
def enable_dpi_awareness() -> None:
    """Per-monitor DPI awareness, so every coordinate we see is in physical pixels.

    Must run before any window is created. Each fallback covers an older Windows.
    """
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except (AttributeError, OSError):
        pass
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def dpi_awareness() -> str:
    """How this process sees coordinates: "per-monitor" is what DeckDisplay needs."""
    try:
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        value = user32.GetAwarenessFromDpiAwarenessContext(user32.GetThreadDpiAwarenessContext())
    except (AttributeError, OSError):
        return "unknown"
    return {0: "unaware", 1: "system", 2: "per-monitor"}.get(value, "unknown")


# ---- monitors (user32) ---------------------------------------------------------------------
class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", ctypes.c_wchar * 32), ("DeviceString", ctypes.c_wchar * 128),
                ("StateFlags", wintypes.DWORD), ("DeviceID", ctypes.c_wchar * 128), ("DeviceKey", ctypes.c_wchar * 128)]


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", wintypes.WORD), ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
        ("dmPositionX", ctypes.c_long), ("dmPositionY", ctypes.c_long),
        ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD), ("dmPelsHeight", wintypes.DWORD),
        ("dmDisplayFlags", wintypes.DWORD), ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD), ("dmICMIntent", wintypes.DWORD), ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD), ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD),
    ]


MONITORINFOF_PRIMARY = 0x1
DISPLAY_DEVICE_ATTACHED_TO_DESKTOP = 0x1
DISPLAY_DEVICE_MIRRORING_DRIVER = 0x8
ENUM_CURRENT_SETTINGS = 0xFFFFFFFF

MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(RECT), wintypes.LPARAM)

user32.EnumDisplayMonitors.argtypes = [wintypes.HANDLE, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.EnumDisplayDevicesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DISPLAY_DEVICEW), wintypes.DWORD]
user32.EnumDisplayDevicesW.restype = wintypes.BOOL
user32.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DEVMODEW)]
user32.EnumDisplaySettingsW.restype = wintypes.BOOL
user32.ChangeDisplaySettingsExW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(DEVMODEW), wintypes.HWND, wintypes.DWORD,
                                            ctypes.c_void_p]
user32.ChangeDisplaySettingsExW.restype = ctypes.c_long
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79


def enum_monitors() -> List[Tuple[int, str, Tuple[int, int, int, int], bool]]:
    """[(hmonitor, device name, (left, top, right, bottom), is_primary)] for the desktop."""
    found: List[Tuple[int, str, Tuple[int, int, int, int], bool]] = []

    def callback(hmonitor, _hdc, _rect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            r = info.rcMonitor
            found.append((int(hmonitor or 0), info.szDevice, (r.left, r.top, r.right, r.bottom),
                          bool(info.dwFlags & MONITORINFOF_PRIMARY)))
        return True

    proc = MONITORENUMPROC(callback)
    user32.EnumDisplayMonitors(None, None, proc, 0)
    return found


def display_adapters() -> List[Tuple[str, str, int]]:
    """[(device name such as \\\\.\\DISPLAY1, adapter description, state flags)]."""
    out = []
    index = 0
    while True:
        dev = DISPLAY_DEVICEW()
        dev.cb = ctypes.sizeof(dev)
        if not user32.EnumDisplayDevicesW(None, index, ctypes.byref(dev), 0):
            break
        out.append((dev.DeviceName, dev.DeviceString, int(dev.StateFlags)))
        index += 1
    return out


def monitor_of_adapter(device_name: str) -> Tuple[str, str]:
    """(monitor description, monitor device id) of the first monitor on a display device."""
    dev = DISPLAY_DEVICEW()
    dev.cb = ctypes.sizeof(dev)
    if user32.EnumDisplayDevicesW(device_name, 0, ctypes.byref(dev), 0):
        return dev.DeviceString, dev.DeviceID
    return "", ""


def current_mode(device_name: str) -> Optional[Tuple[int, int, int]]:
    """(width, height, refresh rate) of the current mode of a display device."""
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(mode)
    if user32.EnumDisplaySettingsW(device_name, ENUM_CURRENT_SETTINGS, ctypes.byref(mode)):
        return int(mode.dmPelsWidth), int(mode.dmPelsHeight), int(mode.dmDisplayFrequency)
    return None


DM_PELSWIDTH, DM_PELSHEIGHT, DM_DISPLAYFREQUENCY = 0x00080000, 0x00100000, 0x00400000
CDS_UPDATEREGISTRY = 0x1


def set_mode(device_name: str, width: int, height: int, refresh: int) -> int:
    """Switches a display device to width x height at refresh Hz and keeps it for next time.

    Returns ChangeDisplaySettingsEx's code: 0 is success (DISP_CHANGE_SUCCESSFUL)."""
    mode = DEVMODEW()
    mode.dmSize = ctypes.sizeof(mode)
    mode.dmPelsWidth, mode.dmPelsHeight, mode.dmDisplayFrequency = width, height, refresh
    mode.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    return int(user32.ChangeDisplaySettingsExW(device_name, ctypes.byref(mode), None, CDS_UPDATEREGISTRY, None))


def virtual_screen() -> Tuple[int, int, int, int]:
    """(left, top, width, height) of the whole desktop in pixels."""
    return (user32.GetSystemMetrics(SM_XVIRTUALSCREEN), user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def cursor_pos() -> Tuple[int, int]:
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


# ---- DXGI: which adapter and output drives each display ------------------------------------------
class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", ctypes.c_long)]


class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", ctypes.c_uint), ("DeviceId", ctypes.c_uint),
                ("SubSysId", ctypes.c_uint), ("Revision", ctypes.c_uint), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", LUID), ("Flags", ctypes.c_uint)]


class DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("DesktopCoordinates", RECT), ("AttachedToDesktop", wintypes.BOOL),
                ("Rotation", ctypes.c_uint), ("Monitor", wintypes.HANDLE)]


DXGI_ADAPTER_FLAG_SOFTWARE = 2
_IID_IDXGIFactory1 = GUID(0x770AAE78, 0xF26F, 0x4DBA, (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))


def _vcall(obj: ctypes.c_void_p, index: int, restype, argtypes, *args):
    """Calls method number `index` of a COM object through its vtable."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])
    return method(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj:
        _vcall(obj, 2, ctypes.c_ulong, [])


def dxgi_outputs() -> List[dict]:
    """One entry per DXGI output: adapter/output indices, adapter name and vendor, device name.

    The indices are what ffmpeg's d3d11va device (adapter) and ddagrab (output_idx) expect.
    """
    results: List[dict] = []
    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long
    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory1), ctypes.byref(factory)) != 0 or not factory:
        return results
    try:
        adapter_index = 0
        while True:
            adapter = ctypes.c_void_p()
            # IDXGIFactory1::EnumAdapters1 is slot 12
            if _vcall(factory, 12, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                      adapter_index, ctypes.byref(adapter)) != 0 or not adapter:
                break
            try:
                desc = DXGI_ADAPTER_DESC1()
                _vcall(adapter, 10, ctypes.c_long, [ctypes.POINTER(DXGI_ADAPTER_DESC1)], ctypes.byref(desc))  # GetDesc1
                output_index = 0
                while True:
                    output = ctypes.c_void_p()
                    # IDXGIAdapter::EnumOutputs is slot 7
                    if _vcall(adapter, 7, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                              output_index, ctypes.byref(output)) != 0 or not output:
                        break
                    try:
                        out_desc = DXGI_OUTPUT_DESC()
                        _vcall(output, 7, ctypes.c_long, [ctypes.POINTER(DXGI_OUTPUT_DESC)], ctypes.byref(out_desc))  # GetDesc
                        results.append({
                            "adapter_index": adapter_index,
                            "output_index": output_index,
                            "adapter_name": desc.Description,
                            "vendor_id": int(desc.VendorId),
                            "software": bool(desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE),
                            "device": out_desc.DeviceName,
                            "attached": bool(out_desc.AttachedToDesktop),
                            "rotation": int(out_desc.Rotation),
                        })
                    finally:
                        _release(output)
                    output_index += 1
            finally:
                _release(adapter)
            adapter_index += 1
    finally:
        _release(factory)
    return results


def dxgi_adapter_vendors() -> List[int]:
    """Vendor ids of the hardware graphics adapters (0x10DE NVIDIA, 0x1002 AMD, 0x8086 Intel)."""
    vendors: List[int] = []
    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long
    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory1), ctypes.byref(factory)) != 0 or not factory:
        return vendors
    try:
        index = 0
        while True:
            adapter = ctypes.c_void_p()
            if _vcall(factory, 12, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                      index, ctypes.byref(adapter)) != 0 or not adapter:
                break
            try:
                desc = DXGI_ADAPTER_DESC1()
                _vcall(adapter, 10, ctypes.c_long, [ctypes.POINTER(DXGI_ADAPTER_DESC1)], ctypes.byref(desc))
                if not desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE and int(desc.VendorId) not in vendors:
                    vendors.append(int(desc.VendorId))
            finally:
                _release(adapter)
            index += 1
    finally:
        _release(factory)
    return vendors


# ---- input structures (used by inputs.py) -----------------------------------------------------------
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP = 0x0080, 0x0100
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_ABSOLUTE = 0x4000, 0x8000
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE = 0x0001, 0x0002, 0x0008

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT


class POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", ctypes.c_uint32), ("pointerId", ctypes.c_uint32), ("frameId", ctypes.c_uint32),
        ("pointerFlags", ctypes.c_uint32), ("sourceDevice", wintypes.HANDLE), ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", POINT), ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT), ("ptHimetricLocationRaw", POINT),
        ("dwTime", wintypes.DWORD), ("historyCount", ctypes.c_uint32), ("InputData", ctypes.c_int32),
        ("dwKeyStates", wintypes.DWORD), ("PerformanceCount", ctypes.c_uint64), ("ButtonChangeType", ctypes.c_int32),
    ]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", ctypes.c_uint32), ("touchMask", ctypes.c_uint32),
                ("rcContact", RECT), ("rcContactRaw", RECT), ("orientation", ctypes.c_uint32),
                ("pressure", ctypes.c_uint32)]


PT_TOUCH = 2
POINTER_FLAG_INRANGE, POINTER_FLAG_INCONTACT = 0x0002, 0x0004
POINTER_FLAG_CANCELED = 0x8000
POINTER_FLAG_DOWN, POINTER_FLAG_UPDATE, POINTER_FLAG_UP = 0x10000, 0x20000, 0x40000
TOUCH_MASK_CONTACTAREA, TOUCH_MASK_ORIENTATION, TOUCH_MASK_PRESSURE = 0x1, 0x2, 0x4
TOUCH_FEEDBACK_DEFAULT = 0x1
MAX_TOUCH_COUNT = 10


def touch_injection_available() -> bool:
    return hasattr(user32, "InitializeTouchInjection") and hasattr(user32, "InjectTouchInput")


if touch_injection_available():
    user32.InitializeTouchInjection.argtypes = [ctypes.c_uint32, wintypes.DWORD]
    user32.InitializeTouchInjection.restype = wintypes.BOOL
    user32.InjectTouchInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(POINTER_TOUCH_INFO)]
    user32.InjectTouchInput.restype = wintypes.BOOL


# ---- single instance ---------------------------------------------------------------------------------
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
ERROR_ALREADY_EXISTS = 183


def acquire_single_instance(name: str) -> bool:
    """True if this is the only running instance (the mutex lives until the process exits)."""
    handle = kernel32.CreateMutexW(None, False, name)
    return bool(handle) and ctypes.get_last_error() != ERROR_ALREADY_EXISTS


def watch_end_session(widget: int, on_end):
    """Attach to Tk's outer window on the UI thread. Keep the returned callback until destruction."""
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    hwnd = user32.GetAncestor(widget, 2)  # GA_ROOT
    controls = ctypes.WinDLL("comctl32", use_last_error=True)
    args = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    proc_type = ctypes.WINFUNCTYPE(LRESULT, *args, ULONG_PTR, ULONG_PTR)
    controls.SetWindowSubclass.argtypes = [wintypes.HWND, proc_type, ULONG_PTR, ULONG_PTR]
    controls.SetWindowSubclass.restype = wintypes.BOOL
    controls.RemoveWindowSubclass.argtypes = [wintypes.HWND, proc_type, ULONG_PTR]
    controls.RemoveWindowSubclass.restype = wintypes.BOOL
    controls.DefSubclassProc.argtypes = args
    controls.DefSubclassProc.restype = LRESULT

    @proc_type
    def callback(window, msg, wparam, lparam, subclass_id, _data):
        if msg == 0x0011:  # WM_QUERYENDSESSION: never veto Windows shutdown
            return 1
        if msg == 0x0016:  # WM_ENDSESSION, also sent when logoff was cancelled
            if wparam:
                try:
                    on_end()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Windows session cleanup failed")
            return 0
        if msg == 0x0082:  # WM_NCDESTROY
            controls.RemoveWindowSubclass(window, callback, subclass_id)
        return controls.DefSubclassProc(window, msg, wparam, lparam)

    if not hwnd or not controls.SetWindowSubclass(hwnd, callback, 1, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return hwnd, callback
