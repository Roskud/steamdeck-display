"""Display enumeration: which screens can be streamed, and where they sit on the desktop."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import List, Optional

VENDOR_NVIDIA = 0x10DE
VENDOR_AMD = 0x1002
VENDOR_INTEL = 0x8086

# Substrings (lower case) that give away a virtual / indirect display driver.
_VIRTUAL_HINTS = (
    "virtual", "idd", "mtt", "parsec", "usbmm", "amyuni", "sudovda", "sunshine", "dummy",
    "spacedesk", "superdisplay", "splashtop", "duet", "deckdisplay", "psccdd", "lnx0000", "rdp",
)


@dataclass
class Display:
    device: str                 # "\\\\.\\DISPLAY2" on Windows, ":0.0" on X11, "test" for the test pattern
    name: str                   # human readable
    x: int
    y: int
    width: int
    height: int
    refresh: int = 60
    primary: bool = False
    virtual: bool = False
    kind: str = "windows"       # windows | x11 | test
    monitor_id: str = ""        # stable id of the monitor model, survives renumbering
    hmonitor: int = 0
    adapter_index: Optional[int] = None
    output_index: Optional[int] = None
    vendor_id: int = 0
    adapter_name: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def number(self) -> str:
        m = re.search(r"DISPLAY(\d+)$", self.device, re.IGNORECASE)
        return m.group(1) if m else self.device

    def key(self) -> str:
        """Identifier stored in the settings to find this display again."""
        return self.monitor_id or self.device


def _looks_virtual(*texts: str) -> bool:
    blob = " ".join(texts).lower()
    return any(hint in blob for hint in _VIRTUAL_HINTS)


def _windows_displays(include_dxgi: bool = True) -> List[Display]:
    from . import winapi

    adapters = {name: (desc, flags) for name, desc, flags in winapi.display_adapters()}
    try:
        dxgi = {o["device"]: o for o in winapi.dxgi_outputs()} if include_dxgi else {}
    except OSError:
        dxgi = {}

    displays: List[Display] = []
    for hmonitor, device, (left, top, right, bottom), primary in winapi.enum_monitors():
        adapter_desc, _flags = adapters.get(device, ("", 0))
        monitor_desc, monitor_devid = winapi.monitor_of_adapter(device)
        mode = winapi.current_mode(device)
        refresh = mode[2] if mode and mode[2] > 1 else 60
        # MONITOR\GSM5B09\{guid}\0001 -> GSM5B09 identifies the monitor model
        parts = monitor_devid.split("\\")
        model = parts[1] if len(parts) > 1 else ""
        out = dxgi.get(device, {})
        name = monitor_desc or adapter_desc or device
        if adapter_desc and adapter_desc not in name:
            name = "%s (%s)" % (name, adapter_desc)
        displays.append(Display(
            device=device, name=name, x=left, y=top, width=right - left, height=bottom - top,
            refresh=refresh, primary=primary,
            virtual=_looks_virtual(adapter_desc, monitor_desc, model),
            kind="windows", monitor_id=("%s|%s" % (model, device)) if model else device, hmonitor=hmonitor,
            adapter_index=out.get("adapter_index"), output_index=out.get("output_index"),
            vendor_id=out.get("vendor_id", 0), adapter_name=out.get("adapter_name", adapter_desc),
        ))
    displays.sort(key=lambda d: (not d.primary, d.device))
    return displays


def _x11_displays() -> List[Display]:
    """Used for development and the automated tests on Linux."""
    name = os.environ.get("DISPLAY", "")
    if not name:
        return []
    displays: List[Display] = []
    if shutil.which("xrandr"):
        try:
            out = subprocess.run(["xrandr", "--current"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            m = re.match(r"^(\S+) connected (primary )?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
            if m:
                displays.append(Display(device=name, name=m.group(1), x=int(m.group(5)), y=int(m.group(6)),
                                        width=int(m.group(3)), height=int(m.group(4)), primary=bool(m.group(2)),
                                        kind="x11"))
    if not displays and shutil.which("xdpyinfo"):
        try:
            out = subprocess.run(["xdpyinfo"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        m = re.search(r"dimensions:\s+(\d+)x(\d+) pixels", out)
        if m:
            displays.append(Display(device=name, name="X11 screen", x=0, y=0, width=int(m.group(1)),
                                    height=int(m.group(2)), primary=True, kind="x11"))
    if displays and not any(d.primary for d in displays):
        displays[0].primary = True
    return displays


def test_display(width: int = 1280, height: int = 800, refresh: int = 60) -> Display:
    """A synthetic moving test pattern instead of a real screen (self-test, diagnostics)."""
    return Display(device="test", name="Test pattern", x=0, y=0, width=width, height=height, refresh=refresh,
                   primary=False, kind="test", monitor_id="test")


def list_displays(*, include_dxgi: bool = True) -> List[Display]:
    if sys.platform == "win32":
        try:
            return _windows_displays(include_dxgi)
        except OSError:
            return []
    return _x11_displays()


def gpu_vendors() -> List[int]:
    """Vendor ids of the installed hardware GPUs (empty when unknown)."""
    if sys.platform == "win32":
        try:
            from . import winapi
            return winapi.dxgi_adapter_vendors()
        except OSError:
            return []
    return []


def choose_display(displays: List[Display], saved_key: str = "") -> Optional[Display]:
    """The display to stream: the saved one if still present, else a virtual one, else the
    first non-primary one, else the primary."""
    if not displays:
        return None
    if saved_key:
        for d in displays:
            if d.key() == saved_key:
                return d
        # The same monitor model may have been renumbered, or the same number re-plugged.
        model = saved_key.split("|")[0]
        device = saved_key.split("|")[-1]
        for d in displays:
            if model and d.monitor_id.split("|")[0] == model:
                return d
        for d in displays:
            if d.device == device:
                return d
    for d in displays:
        if d.virtual:
            return d
    for d in displays:
        if not d.primary:
            return d
    return displays[0]
