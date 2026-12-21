"""The program's "flight recorder": what it and its encoder use, written to the log on disk.

A machine that freezes cannot be asked what went wrong afterwards. So while the program
runs, a line every half minute records the numbers that tell the usual stories apart - the memory
of this process and of the encoder child, graphics memory, how full the system's memory is,
how busy the processor is - and Windows is asked to say when it goes to sleep or turns
the screen off. The log is flushed to the disk each time, so it is still there after a
reset: a number that kept growing, or a "going to sleep" as the last line, names the cause.

The same numbers guard the stream: an encoder that has grown far beyond anything normal is
restarted before it can exhaust the machine.
"""
from __future__ import annotations

from functools import lru_cache
import logging
import os
import sys
import threading
import time
from typing import Callable, Dict, List, Optional

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # ctypes caches pointer types by class identity. Defining these inside
    # a polling loop retains a new family of types on every sample.
    class _MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class _CounterValue(ctypes.Structure):
        _fields_ = [("status", wintypes.DWORD), ("large", ctypes.c_longlong)]

    class _CounterItem(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("value", _CounterValue)]


@lru_cache(maxsize=4)
def _windows_library(name: str):
    return ctypes.WinDLL(name)


log = logging.getLogger("deckdisplay.resources")

MB = 1024 * 1024
INTERVAL_STREAMING = 30.0         # seconds between snapshots while streaming
INTERVAL_IDLE = 300.0             # ... and while nothing is streamed
ENCODER_MEMORY_LIMIT = 2048 * MB  # encoder normally needs a few hundred megabytes
ENCODER_GPU_LIMIT = 3072 * MB     # ... and about as much graphics memory
OWN_MEMORY_WARNING = 1024 * MB
SYSTEM_MEMORY_WARNING = 95.0      # percent in use
GAP_WARNING = 20.0                # the loop woke this much later than planned: asleep or frozen


def _interval_override() -> Optional[float]:
    try:
        value = float(os.environ.get("DECKDISPLAY_RESOURCE_INTERVAL", ""))
    except ValueError:
        return None
    return max(0.2, value)


# ---- one process ----------------------------------------------------------------------------------
class _ProcessCpu:
    """Interval CPU as a share of the whole machine, with one baseline per role."""

    def __init__(self) -> None:
        self.previous = None
        self.cores = max(1, os.cpu_count() or 1)

    def sample(self, proc) -> Optional[float]:
        identity = (proc.pid, proc.create_time())
        times = proc.cpu_times()
        used, now = times.user + times.system, time.monotonic()
        previous = self.previous
        if previous is None or previous[0] != identity or used < previous[1] or now < previous[2]:
            self.previous = identity, used, now
            return None
        elapsed = now - previous[2]
        if elapsed < 1:
            return None
        self.previous = identity, used, now
        return min(100.0, 100.0 * (used - previous[1]) / (elapsed * self.cores))


def process_usage(pid: Optional[int] = None, *, cpu: Optional[_ProcessCpu] = None) -> Dict[str, float]:
    """{"memory": bytes this process alone holds, "handles": open handles or files, "threads": n}
    for a process (default: this one); {} when it cannot be asked."""
    try:
        import psutil
        proc = psutil.Process(pid) if pid else psutil.Process()
        with proc.oneshot():
            info = proc.memory_info()
            usage = {"memory": int(getattr(info, "private", 0) or info.rss), "threads": proc.num_threads()}
            if cpu is not None:
                try:
                    percent = cpu.sample(proc)
                    if percent is not None:
                        usage["cpu_percent"] = percent
                except Exception:  # CPU counters are optional, even when memory is available
                    pass
            try:
                usage["handles"] = proc.num_handles() if sys.platform == "win32" else proc.num_fds()
            except Exception:  # noqa: BLE001 - not every system lets one count them
                pass
        return usage
    except Exception:  # noqa: BLE001 - the process is gone, or psutil is missing
        return {}


def gui_objects() -> Dict[str, int]:
    """Windows only: the GDI and USER objects this process holds (a leaking window shows here)."""
    if sys.platform != "win32":
        return {}
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = _windows_library("kernel32")
        user32 = _windows_library("user32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        user32.GetGuiResources.restype = wintypes.DWORD
        process = kernel32.GetCurrentProcess()
        return {"gdi": int(user32.GetGuiResources(process, 0)), "user": int(user32.GetGuiResources(process, 1))}
    except Exception:  # noqa: BLE001
        return {}


# ---- the whole system ------------------------------------------------------------------------------
def system_usage() -> Dict[str, float]:
    """{"memory_percent", "memory_free" (bytes), "commit_used", "commit_limit" (bytes, Windows),
    "cpu_percent" (since the previous call)}; keys that cannot be measured are left out."""
    usage: Dict[str, float] = {}
    try:
        import psutil
        memory = psutil.virtual_memory()
        usage["memory_percent"] = float(memory.percent)
        usage["memory_free"] = float(memory.available)
        usage["cpu_percent"] = float(psutil.cpu_percent(interval=None))
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            status = _MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            kernel32 = _windows_library("kernel32")
            kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatus)]
            if kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                # "Page file" here is the commit limit: what Windows can promise to all programs together.
                usage["commit_limit"] = float(status.ullTotalPageFile)
                usage["commit_used"] = float(status.ullTotalPageFile - status.ullAvailPageFile)
        except Exception:  # noqa: BLE001
            pass
    return usage


class GpuMemory:
    """Graphics memory in use, from the counters Task Manager shows (Windows 10 and later).

    read(pids) returns {"dedicated", "shared"} for the whole system and {"process"} - the
    graphics memory of the given processes - in bytes; {} where the counters do not exist.
    """

    _PATHS = (("adapter_dedicated", r"\GPU Adapter Memory(*)\Dedicated Usage"),
              ("adapter_shared", r"\GPU Adapter Memory(*)\Shared Usage"),
              ("process_dedicated", r"\GPU Process Memory(*)\Dedicated Usage"),
              ("process_shared", r"\GPU Process Memory(*)\Shared Usage"))
    _FMT_LARGE = 0x00000400
    _MORE_DATA = 0x800007D2

    def __init__(self) -> None:
        self._pdh = None
        self._query = None
        self._counters: Dict[str, object] = {}
        self._failed = sys.platform != "win32"

    def _open(self) -> bool:
        if self._failed:
            return False
        if self._query is not None:
            return True
        try:
            import ctypes
            from ctypes import wintypes
            pdh = _windows_library("pdh")
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhOpenQueryW.restype = wintypes.DWORD
            pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t,
                                                  ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
            pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
            pdh.PdhCollectQueryData.restype = wintypes.DWORD
            pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                         ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
            pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
            pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
            pdh.PdhCloseQuery.restype = wintypes.DWORD
            query = wintypes.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                raise OSError("PdhOpenQuery failed")
            counters = {}
            for name, path in self._PATHS:
                counter = wintypes.HANDLE()
                if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) == 0:
                    counters[name] = counter
            if not counters:
                pdh.PdhCloseQuery(query)
                raise OSError("this system has no graphics memory counters")
            self._pdh, self._query, self._counters = pdh, query, counters
            return True
        except Exception as exc:  # noqa: BLE001 - simply no graphics numbers on this system
            log.debug("graphics memory is not measured: %s", exc)
            self._failed = True
            return False

    def _values(self, counter) -> Dict[str, int]:
        """{instance name: value} of a counter with a wildcard instance."""
        import ctypes
        from ctypes import wintypes

        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        status = self._pdh.PdhGetFormattedCounterArrayW(counter, self._FMT_LARGE, ctypes.byref(size), ctypes.byref(count), None)
        if status != self._MORE_DATA or size.value == 0:
            return {}
        buffer = ctypes.create_string_buffer(size.value)
        if self._pdh.PdhGetFormattedCounterArrayW(counter, self._FMT_LARGE, ctypes.byref(size), ctypes.byref(count),
                                                  buffer) != 0:
            return {}
        if count.value > ctypes.sizeof(buffer) // ctypes.sizeof(_CounterItem):
            return {}
        # buffer owns the memory until the loop ends. Casting its address
        # avoids creating a reference cycle through the ctypes buffer.
        items = ctypes.cast(ctypes.addressof(buffer), ctypes.POINTER(_CounterItem))
        values: Dict[str, int] = {}
        for index in range(count.value):
            if items[index].value.status in (0, 1):            # valid data / new data
                name = items[index].name or ""
                values[name] = values.get(name, 0) + max(0, int(items[index].value.large))
        return values

    def read(self, pids: List[int] = ()) -> Dict[str, int]:
        """Opens a fresh query each time, so that the processes behind the "*" are the current ones."""
        if not self._open():
            return {}
        try:
            if self._pdh.PdhCollectQueryData(self._query) != 0:
                return {}
            values = {name: self._values(counter) for name, counter in self._counters.items()}
            result: Dict[str, int] = {}
            if "adapter_dedicated" in values:
                result["dedicated"] = sum(values["adapter_dedicated"].values())
            if "adapter_shared" in values:
                result["shared"] = sum(values["adapter_shared"].values())
            prefixes = tuple("pid_%d_" % pid for pid in pids if pid)
            if prefixes and ("process_dedicated" in values or "process_shared" in values):
                result["process"] = sum(amount for kind in ("process_dedicated", "process_shared")
                                        for name, amount in values.get(kind, {}).items() if name.startswith(prefixes))
            return result
        except Exception as exc:  # noqa: BLE001
            log.debug("reading the graphics memory counters failed: %s", exc)
            return {}
        finally:
            self.close()

    def close(self) -> None:
        if self._query is not None:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:  # noqa: BLE001
                pass
            self._query = None
            self._counters = {}


# ---- power: staying awake, and hearing about sleep ---------------------------------------------------
ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED, ES_CONTINUOUS = 0x00000001, 0x00000002, 0x80000000


def keep_awake(on: bool) -> bool:
    """While `on`, Windows neither goes to sleep nor turns the screens off for being idle.

    A screen that is being shown on the Deck is in use even when nobody touches the PC's own
    mouse and keyboard. The request belongs to the calling thread and ends with it, so it is
    made and withdrawn by one thread that lives as long as the program: the monitor's.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        kernel32 = _windows_library("kernel32")
        kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
        kernel32.SetThreadExecutionState.restype = ctypes.c_uint32
        flags = ES_CONTINUOUS | ((ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if on else 0)
        return kernel32.SetThreadExecutionState(flags) != 0
    except Exception:  # noqa: BLE001
        return False


class PowerEvents:
    """Calls on_event("suspend" | "resume" | "display_off" | "display_on" | "display_dimmed")
    when Windows changes its power state. The callback runs on a system thread and must be quick."""

    _PBT_SUSPEND, _PBT_RESUME_SUSPEND, _PBT_RESUME_AUTOMATIC, _PBT_SETTING = 0x0004, 0x0007, 0x0012, 0x8013
    _DEVICE_NOTIFY_CALLBACK = 2

    def __init__(self, on_event: Callable[[str], None]) -> None:
        self._on_event = on_event
        self._handles: list = []
        self._keep: list = []        # the callback and its parameters must outlive the registration

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            class Guid(ctypes.Structure):
                _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]

            class Setting(ctypes.Structure):
                _fields_ = [("guid", Guid), ("length", wintypes.DWORD), ("data", ctypes.c_ubyte * 4)]

            routine = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p)

            class Parameters(ctypes.Structure):
                _fields_ = [("callback", routine), ("context", ctypes.c_void_p)]

            def callback(_context, kind, setting):
                try:
                    if kind == self._PBT_SUSPEND:
                        self._on_event("suspend")
                    elif kind in (self._PBT_RESUME_SUSPEND, self._PBT_RESUME_AUTOMATIC):
                        self._on_event("resume")
                    elif kind == self._PBT_SETTING and setting:
                        data = ctypes.cast(setting, ctypes.POINTER(Setting)).contents
                        if data.length >= 1:
                            self._on_event({0: "display_off", 1: "display_on", 2: "display_dimmed"}.get(data.data[0], "display_on"))
                except Exception:  # noqa: BLE001 - never let an exception out into Windows
                    pass
                return 0

            parameters = Parameters(routine(callback), None)
            self._keep = [parameters, callback]
            powrprof = _windows_library("powrprof")
            powrprof.PowerRegisterSuspendResumeNotification.argtypes = [wintypes.DWORD, ctypes.c_void_p,
                                                                        ctypes.POINTER(ctypes.c_void_p)]
            powrprof.PowerRegisterSuspendResumeNotification.restype = wintypes.DWORD
            handle = ctypes.c_void_p()
            if powrprof.PowerRegisterSuspendResumeNotification(self._DEVICE_NOTIFY_CALLBACK, ctypes.byref(parameters),
                                                               ctypes.byref(handle)) == 0:
                self._handles.append(("suspend", handle))
            # GUID_CONSOLE_DISPLAY_STATE: the screens being turned off, on or dimmed by Windows
            display_state = Guid(0x6FE69556, 0x704A, 0x47A0, (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47))
            powrprof.PowerSettingRegisterNotification.argtypes = [ctypes.POINTER(Guid), wintypes.DWORD, ctypes.c_void_p,
                                                                  ctypes.POINTER(ctypes.c_void_p)]
            powrprof.PowerSettingRegisterNotification.restype = wintypes.DWORD
            handle = ctypes.c_void_p()
            if powrprof.PowerSettingRegisterNotification(ctypes.byref(display_state), self._DEVICE_NOTIFY_CALLBACK,
                                                         ctypes.byref(parameters), ctypes.byref(handle)) == 0:
                self._handles.append(("setting", handle))
            self._powrprof = powrprof
            return bool(self._handles)
        except Exception as exc:  # noqa: BLE001 - older Windows: simply no power messages in the log
            log.debug("power notifications are not available: %s", exc)
            return False

    def stop(self) -> None:
        handles, self._handles = self._handles, []
        for kind, handle in handles:
            try:
                if kind == "suspend":
                    self._powrprof.PowerUnregisterSuspendResumeNotification(handle)
                else:
                    self._powrprof.PowerSettingUnregisterNotification(handle)
            except Exception:  # noqa: BLE001
                pass


# ---- the recorder ---------------------------------------------------------------------------------------
def flush_logs() -> None:
    """Pushes the log through the operating system's cache onto the disk."""
    for handler in logging.getLogger("deckdisplay").handlers:
        try:
            handler.flush()
            stream = getattr(handler, "stream", None)
            if stream is not None and hasattr(stream, "fileno") and getattr(handler, "baseFilename", ""):
                os.fsync(stream.fileno())
        except Exception:  # noqa: BLE001 - a console, a closed file: nothing to sync
            pass


def _mb(value: float) -> str:
    return "%.0f MB" % (value / MB)


def _gb(value: float) -> str:
    return "%.1f GB" % (value / MB / 1024)


def describe(snapshot: Dict[str, dict]) -> str:
    """One log line for a snapshot."""
    own, encoder, capture, system, gpu = (snapshot.get(key) or {} for key in
                                         ("own", "encoder", "capture", "system", "gpu"))
    parts = []
    handles = "handles" if sys.platform == "win32" else "files"
    text = "program %s" % _mb(own.get("memory", 0))
    for key, label in (("handles", handles), ("threads", "threads")):
        if key in own:
            text += ", %d %s" % (own[key], label)
    if "gdi" in own:
        text += ", GDI %d, USER %d" % (own["gdi"], own["user"])
    parts.append(text)
    if encoder:
        text = "encoder %s" % _mb(encoder.get("memory", 0))
        if "process" in gpu:
            text += ", graphics memory %s" % _mb(gpu["process"])
        parts.append(text)
    if capture:
        text = "GDI capture %s" % _mb(capture.get("memory", 0))
        for key, label in (("handles", handles), ("threads", "threads")):
            if key in capture:
                text += ", %d %s" % (capture[key], label)
        parts.append(text)
    loads = ["%s %.2f %%" % (name, proc["cpu_percent"])
             for name, proc in (("app", own), ("encoder", encoder), ("GDI capture", capture)) if "cpu_percent" in proc]
    if loads:
        parts.append("interval CPU: " + ", ".join(loads))
    text = "system:"
    if "memory_percent" in system:
        text += " memory %.0f %% in use (%s free)" % (system["memory_percent"], _gb(system.get("memory_free", 0)))
    if "commit_limit" in system:
        text += ", commit %s of %s" % (_gb(system["commit_used"]), _gb(system["commit_limit"]))
    if "dedicated" in gpu:
        text += ", graphics memory %s dedicated + %s shared" % (_gb(gpu["dedicated"]), _gb(gpu.get("shared", 0)))
    if "cpu_percent" in system:
        text += ", processor %.0f %%" % system["cpu_percent"]
    parts.append(text)
    if snapshot.get("stream"):
        parts.append(snapshot["stream"])
    return " | ".join(parts)


class ResourceMonitor:
    """Writes a snapshot to the log every half minute (every five when idle) and acts on the numbers.

    encoder_pid()      the pid of the running encoder, or None
    capture_pid()      the pid of the separate GDI worker, or None
    stream_text()      a few words about the stream for the log line ("" when idle)
    restart_encoder(reason_text)   called when the encoder has outgrown its limit
    warn(text)         shown to the user (the log tab) as well as written to the log
    wants_awake()      True while the PC should neither sleep nor turn its screens off
    """

    def __init__(self, encoder_pid: Callable[[], Optional[int]], stream_text: Callable[[], str],
                 restart_encoder: Callable[[str], None], warn: Callable[[str], None],
                 wants_awake: Callable[[], bool] = lambda: False, *,
                 capture_pid: Callable[[], Optional[int]] = lambda: None) -> None:
        self._encoder_pid = encoder_pid
        self._capture_pid = capture_pid
        self._stream_text = stream_text
        self._restart_encoder = restart_encoder
        self._warn = warn
        self._wants_awake = wants_awake
        self._awake = False
        self._own_cpu = _ProcessCpu()
        self._encoder_cpu = _ProcessCpu()
        self._capture_cpu = _ProcessCpu()
        self._gpu = GpuMemory()
        self._power = PowerEvents(self._power_event)
        self._stop = threading.Event()
        self._kick = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._warned_own = False
        self._warned_system = float("-inf")   # not 0: the clock starts at boot, and the first minutes count too
        self.encoder_memory_limit = ENCODER_MEMORY_LIMIT
        self.encoder_gpu_limit = ENCODER_GPU_LIMIT
        self.last: Dict[str, dict] = {}

    def start(self) -> None:
        self._power.start()
        self._thread = threading.Thread(target=self._run, name="resources", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        self._power.stop()
        if self._thread is not None:
            self._thread.join(timeout=3)
        # A slow PDH query may still be using its handle. Its own finally
        # block closes it, so do not close it from two threads.
        if self._thread is None or not self._thread.is_alive():
            self._gpu.close()

    def snapshot_now(self) -> None:
        """Take a snapshot right away (a stream has just started or ended)."""
        self._kick.set()

    # ---- measuring ----------------------------------------------------------------------------------
    def measure(self) -> Dict[str, dict]:
        pid, capture_pid = self._encoder_pid(), self._capture_pid()
        own = process_usage(cpu=self._own_cpu)
        own.update(gui_objects())
        if not pid:
            self._encoder_cpu.previous = None
        if not capture_pid:
            self._capture_cpu.previous = None
        snapshot = {"own": own, "encoder": process_usage(pid, cpu=self._encoder_cpu) if pid else {},
                    "capture": process_usage(capture_pid, cpu=self._capture_cpu) if capture_pid else {},
                    "capture_pid": capture_pid, "system": system_usage(),
                    "gpu": self._gpu.read([pid] if pid else []), "stream": self._stream_text(), "encoder_pid": pid}
        self.last = snapshot
        return snapshot

    def check(self, snapshot: Dict[str, dict]) -> None:
        """Acts on a snapshot: restarts an encoder that has outgrown its limits, warns about the rest."""
        encoder, gpu, own, system = (snapshot.get(key) or {} for key in ("encoder", "gpu", "own", "system"))
        if encoder.get("memory", 0) > self.encoder_memory_limit:
            self._restart_encoder("encoder was using %s of memory" % _mb(encoder["memory"]))
        elif gpu.get("process", 0) > self.encoder_gpu_limit:
            self._restart_encoder("encoder was using %s of graphics memory" % _mb(gpu["process"]))
        if own.get("memory", 0) > OWN_MEMORY_WARNING and not self._warned_own:
            self._warned_own = True
            self._warn("DeckDisplay itself is using %s of memory, which should never happen - please report it "
                       "with this log." % _mb(own["memory"]))
        now = time.monotonic()
        if system.get("memory_percent", 0) >= SYSTEM_MEMORY_WARNING and now - self._warned_system > 600:
            self._warned_system = now
            capture = snapshot.get("capture") or {}
            extra = ", its GDI capture %s" % _mb(capture["memory"]) if "memory" in capture else ""
            self._warn("The computer is almost out of memory (%.0f %% in use). DeckDisplay holds %s, its encoder %s%s."
                       % (system["memory_percent"], _mb(own.get("memory", 0)), _mb(encoder.get("memory", 0)), extra))

    def _run(self) -> None:
        log.info("resources: %s", describe(self.measure()))
        flush_logs()
        last_tick = time.monotonic()
        next_snapshot = time.monotonic() + self._interval()
        while not self._stop.is_set():
            self._kick.wait(2.0)
            if self._stop.is_set():
                break
            # A loop that sleeps two seconds and wakes much later was not running: the machine
            # slept, or it was frozen and came back. (On Windows this clock runs on during sleep.)
            now = time.monotonic()
            gap = now - last_tick
            if gap > GAP_WARNING:
                log.warning("the computer did not run this program for %.0f seconds (asleep, or not responding)", gap)
            self._apply_awake()
            last_tick = time.monotonic()
            kicked = self._kick.is_set()
            self._kick.clear()
            if not kicked and time.monotonic() < next_snapshot:
                continue
            try:
                snapshot = self.measure()
                log.info("resources: %s", describe(snapshot))
                self.check(snapshot)
            except Exception:  # noqa: BLE001 - the recorder must never take the program down
                log.exception("the resource snapshot failed")
            flush_logs()
            next_snapshot = time.monotonic() + self._interval()

    def _apply_awake(self) -> None:
        try:
            wanted = bool(self._wants_awake())
        except Exception:  # noqa: BLE001
            wanted = False
        if wanted != self._awake:
            self._awake = wanted
            if keep_awake(wanted):
                log.info("power: %s", "the PC is kept awake while the stream runs" if wanted
                         else "the PC may sleep again")

    def _interval(self) -> float:
        override = _interval_override()
        if override is not None:
            return override
        return INTERVAL_STREAMING if self._encoder_pid() else INTERVAL_IDLE

    def _power_event(self, event: str) -> None:
        text = {"suspend": "Windows is going to sleep", "resume": "Windows woke up from sleep",
                "display_off": "Windows turned the screens off (power saving)",
                "display_on": "the screens are on", "display_dimmed": "Windows dimmed the screens"}.get(event, event)
        log.info("power: %s", text)
        flush_logs()        # a machine that does not come back from this must still have the line on disk
        if event == "resume":
            self._kick.set()
