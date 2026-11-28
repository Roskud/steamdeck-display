"""One-off probe of the CI Windows runner: what capture/encode/input facilities exist.

Not part of the product; it only prints facts used to design the Windows tests.
"""
import ctypes
import os
import platform
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes


def section(title):
    print("\n" + "=" * 12 + " " + title + " " + "=" * 12, flush=True)


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return -999, "", repr(exc)


section("system")
print(platform.platform(), sys.version)
print("session:", os.environ.get("SESSIONNAME"), "user:", os.environ.get("USERNAME"))

import imageio_ffmpeg  # noqa: E402

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
section("ffmpeg")
print(FFMPEG, os.path.getsize(FFMPEG) // (1024 * 1024), "MB")
rc, out, err = run([FFMPEG, "-hide_banner", "-version"])
print(out.splitlines()[0] if out else err)
print("\n".join(l for l in out.splitlines() if l.startswith("configuration"))[:3000])
rc, out, err = run([FFMPEG, "-hide_banner", "-filters"])
print("filters:", [l.strip() for l in out.splitlines() if any(k in l for k in ("ddagrab", "gfxcapture", "hwdownload", "hwmap", "scale_d3d11", "vpp_amf", "vpp_qsv"))])
rc, out, err = run([FFMPEG, "-hide_banner", "-encoders"])
print("encoders:", [l.strip() for l in out.splitlines() if "264" in l or "hevc" in l.lower()])
rc, out, err = run([FFMPEG, "-hide_banner", "-devices"])
print("devices:", [l.strip() for l in out.splitlines() if "grab" in l or "dshow" in l or "lavfi" in l])
rc, out, err = run([FFMPEG, "-hide_banner", "-muxers"])
print("muxers:", [l.strip() for l in out.splitlines() if any(k in l for k in (" flv", " nut", " h264", " mpegts"))])

section("user32 monitors")
user32 = ctypes.WinDLL("user32", use_last_error=True)
try:
    print("SetProcessDpiAwarenessContext:", user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
except Exception as exc:  # noqa: BLE001
    print("dpi ctx failed", exc)


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(RECT), wintypes.LPARAM)
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
user32.EnumDisplayMonitors.argtypes = [wintypes.HANDLE, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM]
monitors = []


def _cb(hmon, hdc, rect, lparam):
    mi = MONITORINFOEXW()
    mi.cbSize = ctypes.sizeof(mi)
    user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
    monitors.append((mi.szDevice, mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom, mi.dwFlags))
    return True


print("EnumDisplayMonitors:", user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0), monitors)
print("virtual screen:", [user32.GetSystemMetrics(i) for i in (76, 77, 78, 79)], "primary:", [user32.GetSystemMetrics(i) for i in (0, 1)])

section("dxgi enumeration")


class GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]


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


def vcall(ptr, index, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(ptr, *args)


try:
    dxgi = ctypes.WinDLL("dxgi")
    iid_factory1 = GUID(0x770AAE78, 0xF26F, 0x4DBA, (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))
    factory = ctypes.c_void_p()
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long
    hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid_factory1), ctypes.byref(factory))
    print("CreateDXGIFactory1 hr=0x%08X" % (hr & 0xFFFFFFFF))
    ai = 0
    while True:
        adapter = ctypes.c_void_p()
        hr = vcall(factory, 12, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)], ai, ctypes.byref(adapter))
        if hr != 0:
            break
        desc = DXGI_ADAPTER_DESC1()
        vcall(adapter, 10, ctypes.c_long, [ctypes.POINTER(DXGI_ADAPTER_DESC1)], ctypes.byref(desc))
        print("adapter", ai, repr(desc.Description), "vendor=0x%04X flags=%d vram=%dMB" % (desc.VendorId, desc.Flags, desc.DedicatedVideoMemory >> 20))
        oi = 0
        while True:
            output = ctypes.c_void_p()
            hr = vcall(adapter, 7, ctypes.c_long, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)], oi, ctypes.byref(output))
            if hr != 0:
                break
            od = DXGI_OUTPUT_DESC()
            vcall(output, 7, ctypes.c_long, [ctypes.POINTER(DXGI_OUTPUT_DESC)], ctypes.byref(od))
            r = od.DesktopCoordinates
            print("   output", oi, od.DeviceName, (r.left, r.top, r.right, r.bottom), "attached", od.AttachedToDesktop, "rot", od.Rotation)
            vcall(output, 2, ctypes.c_ulong, [])
            oi += 1
        vcall(adapter, 2, ctypes.c_ulong, [])
        ai += 1
    vcall(factory, 2, ctypes.c_ulong, [])
except Exception as exc:  # noqa: BLE001
    print("dxgi probe failed:", repr(exc))

section("gdigrab -> libx264 -> flv pipe timing")


def flv_timing(cmd, seconds=8):
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    errbuf = []
    threading.Thread(target=lambda: errbuf.append(p.stderr.read()), daemon=True).start()
    buf = b""
    t0 = time.perf_counter()
    arrivals = []
    pos = None
    try:
        while time.perf_counter() - t0 < seconds:
            chunk = p.stdout.read1(1 << 16) if hasattr(p.stdout, "read1") else p.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            now = time.perf_counter() - t0
            if pos is None:
                if len(buf) < 13:
                    continue
                pos = struct.unpack(">I", buf[5:9])[0] + 4
            while len(buf) >= pos + 11:
                ttype = buf[pos]
                size = int.from_bytes(buf[pos + 1:pos + 4], "big")
                ts = int.from_bytes(buf[pos + 4:pos + 7], "big") | (buf[pos + 7] << 24)
                if len(buf) < pos + 11 + size + 4:
                    break
                body = buf[pos + 11:pos + 11 + size]
                if ttype == 9:
                    arrivals.append((now, ts, size, body[0] >> 4, body[1]))
                pos += 11 + size + 4
    finally:
        p.kill()
    time.sleep(0.3)
    err = (errbuf[0] if errbuf else b"").decode("utf-8", "replace")
    return arrivals, err


def report(name, cmd):
    print("$", " ".join(cmd), flush=True)
    arrivals, err = flv_timing(cmd)
    print(name, "video tags:", len(arrivals))
    if len(arrivals) > 5:
        frames = [a for a in arrivals if a[4] == 1]
        gaps = [b[0] - a[0] for a, b in zip(frames, frames[1:])]
        lag = [(a[0] - frames[0][0]) * 1000 - (a[1] - frames[0][1]) for a in frames]
        print("  first tags:", arrivals[:4])
        if gaps:
            gaps_ms = sorted(g * 1000 for g in gaps)
            print("  inter-arrival ms: min %.1f median %.1f max %.1f" % (gaps_ms[0], gaps_ms[len(gaps_ms) // 2], gaps_ms[-1]))
            print("  arrival-vs-pts drift ms: min %.1f max %.1f" % (min(lag), max(lag)))
    print("  stderr tail:", "\n   ".join(err.strip().splitlines()[-12:]))


report("gdigrab", [FFMPEG, "-hide_banner", "-loglevel", "info", "-f", "gdigrab", "-framerate", "30", "-draw_mouse", "1",
                   "-i", "desktop", "-vf", "format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                   "-g", "300", "-flush_packets", "1", "-f", "flv", "pipe:1"])

section("ddagrab")
report("ddagrab+hwdownload", [FFMPEG, "-hide_banner", "-loglevel", "info", "-filter_complex",
                              "ddagrab=output_idx=0:framerate=30:draw_mouse=1,hwdownload,format=bgra,format=yuv420p",
                              "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "300",
                              "-flush_packets", "1", "-f", "flv", "pipe:1"])
report("ddagrab+init_hw_device", [FFMPEG, "-hide_banner", "-loglevel", "info", "-init_hw_device", "d3d11va=dd:0",
                                  "-filter_hw_device", "dd", "-filter_complex",
                                  "ddagrab=output_idx=0:framerate=30:draw_mouse=1,hwdownload,format=bgra,format=yuv420p",
                                  "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-g", "300",
                                  "-flush_packets", "1", "-f", "flv", "pipe:1"])

section("other encoders")
for enc in ("h264_mf", "h264_nvenc", "h264_amf", "h264_qsv", "libopenh264"):
    rc, out, err = run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x800:rate=30",
                        "-frames:v", "10", "-c:v", enc, "-f", "null", "-"], timeout=60)
    print(enc, "rc=", rc, "|", " / ".join(err.strip().splitlines()[-3:]))

section("input injection")


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


pt = POINT()
print("GetCursorPos:", user32.GetCursorPos(ctypes.byref(pt)), pt.x, pt.y)
print("SetCursorPos:", user32.SetCursorPos(200, 150), "err", ctypes.get_last_error())
print("GetCursorPos:", user32.GetCursorPos(ctypes.byref(pt)), pt.x, pt.y)
ctypes.set_last_error(0)
print("InitializeTouchInjection:", user32.InitializeTouchInjection(10, 1), "err", ctypes.get_last_error())
print("GetSystemMetrics(SM_DIGITIZER=94):", user32.GetSystemMetrics(94), "SM_MAXIMUMTOUCHES(95):", user32.GetSystemMetrics(95))
print("desktop:", user32.GetDesktopWindow(), "foreground:", user32.GetForegroundWindow())
print("done")
