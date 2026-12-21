"""The flight recorder: resource snapshots in the log, and the guard against a runaway encoder."""
import logging
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "host"))

from deckdisplay_host import resources  # noqa: E402
from deckdisplay_host.resources import MB, ResourceMonitor, describe, process_usage, system_usage  # noqa: E402


def make_monitor(pid=None, awake=lambda: False):
    calls = {"restart": [], "warn": []}
    monitor = ResourceMonitor(lambda: pid, lambda: "stream: 60 fps" if pid else "", calls["restart"].append,
                              calls["warn"].append, awake)
    return monitor, calls


def test_a_snapshot_measures_this_process_and_the_system():
    own = process_usage()
    assert own["memory"] > 5 * MB and own["threads"] >= 1 and own.get("handles", 1) > 0
    assert process_usage(2 ** 22 + 12345) == {}, "a process that does not exist has no numbers, and that is no error"
    system = system_usage()
    assert 0 < system["memory_percent"] < 100 and system["memory_free"] > 0 and 0 <= system["cpu_percent"] <= 100
    if sys.platform == "win32":
        assert system["commit_limit"] >= system["commit_used"] > 0

    monitor, _calls = make_monitor(os.getpid())
    line = describe(monitor.measure())
    assert line.startswith("program ") and " MB" in line and "| encoder " in line and "system: memory " in line
    assert line.endswith("stream: 60 fps")
    idle, _calls = make_monitor(None)
    assert "encoder" not in describe(idle.measure()), "no encoder is running: nothing to say about it"


def test_an_encoder_that_outgrew_its_limit_is_restarted():
    monitor, calls = make_monitor(os.getpid())
    monitor.check(monitor.measure())
    assert calls["restart"] == [], "a few megabytes are nothing to act on"
    monitor.encoder_memory_limit = 1 * MB
    monitor.check(monitor.measure())
    assert len(calls["restart"]) == 1 and "of memory" in calls["restart"][0] and "MB" in calls["restart"][0]

    # graphics memory is watched the same way, where it can be measured
    monitor, calls = make_monitor(os.getpid())
    monitor.check({"encoder": {"memory": 100 * MB}, "gpu": {"process": 5000 * MB}, "own": {}, "system": {}})
    assert len(calls["restart"]) == 1 and "graphics memory" in calls["restart"][0]


def test_the_program_and_the_system_running_out_of_memory_are_reported_not_repeated(monkeypatch):
    # also in the first minutes after the computer was switched on, when its clock still shows little
    monkeypatch.setattr(resources.time, "monotonic", lambda: 42.0)
    monitor, calls = make_monitor(None)
    snapshot = {"own": {"memory": 2000 * MB}, "encoder": {}, "gpu": {}, "system": {"memory_percent": 97.0}}
    monitor.check(snapshot)
    monitor.check(snapshot)
    assert len(calls["warn"]) == 2, "one warning about the program, one about the system - not one per snapshot"
    assert "DeckDisplay itself" in calls["warn"][0] and "almost out of memory" in calls["warn"][1]
    assert calls["restart"] == []


def test_the_recorder_writes_to_the_log_while_the_program_runs(monkeypatch, caplog):
    monkeypatch.setenv("DECKDISPLAY_RESOURCE_INTERVAL", "0.2")
    awake = {"wanted": False}
    switched = []
    monkeypatch.setattr(resources, "keep_awake", lambda on: switched.append(on) or True)
    monitor, _calls = make_monitor(os.getpid(), lambda: awake["wanted"])
    with caplog.at_level(logging.INFO, logger="deckdisplay.resources"):
        monitor.start()
        try:
            time.sleep(0.3)
            awake["wanted"] = True        # a stream starts ...
            deadline = time.time() + 6
            while time.time() < deadline and switched != [True]:
                time.sleep(0.1)
            awake["wanted"] = False       # ... and ends
            while time.time() < deadline and switched != [True, False]:
                time.sleep(0.1)
        finally:
            monitor.stop()
    lines = [record.getMessage() for record in caplog.records]
    assert len([line for line in lines if line.startswith("resources: program ")]) >= 2, lines
    assert switched == [True, False], "the PC is kept awake exactly while a stream runs"
    assert any("kept awake" in line for line in lines) and any("may sleep again" in line for line in lines)


def test_a_pause_in_which_the_program_did_not_run_is_noticed(monkeypatch, caplog):
    """After sleep - or after a freeze the machine recovered from - the log says how long it was away."""
    monkeypatch.setenv("DECKDISPLAY_RESOURCE_INTERVAL", "30")
    monitor, _calls = make_monitor(None)
    real = time.monotonic
    jump = {"by": 0.0}
    monkeypatch.setattr(resources.time, "monotonic", lambda: real() + jump["by"])
    with caplog.at_level(logging.INFO, logger="deckdisplay.resources"):
        monitor.start()
        try:
            time.sleep(0.5)
            jump["by"] = 600.0            # the clock moved on ten minutes while the loop slept two seconds
            deadline = time.time() + 6
            while time.time() < deadline and not any("did not run" in r.getMessage() for r in caplog.records):
                time.sleep(0.1)
        finally:
            monitor.stop()
    messages = [r.getMessage() for r in caplog.records if "did not run" in r.getMessage()]
    assert len(messages) == 1 and "60" in messages[0], messages


def test_the_log_reaches_the_disk(tmp_path):
    """flush_logs() is what makes the last lines survive a machine that never comes back."""
    root = logging.getLogger("deckdisplay")
    handler = logging.FileHandler(tmp_path / "deckdisplay.log", encoding="utf-8")
    root.addHandler(handler)
    try:
        logging.getLogger("deckdisplay.resources").warning("power: Windows is going to sleep")
        synced = []
        real = os.fsync
        os.fsync = lambda fd: synced.append(fd) or real(fd)
        try:
            resources.flush_logs()
        finally:
            os.fsync = real
        assert synced == [handler.stream.fileno()]
        assert "going to sleep" in (tmp_path / "deckdisplay.log").read_text()
    finally:
        root.removeHandler(handler)
        handler.close()


@pytest.mark.skipif(sys.platform == "win32", reason="what Windows offers is checked in test_windows.py")
def test_windows_only_parts_stay_quiet_elsewhere():
    assert resources.gui_objects() == {}
    assert resources.GpuMemory().read([os.getpid()]) == {}
    assert resources.keep_awake(True) is False
    events = resources.PowerEvents(lambda event: None)
    assert events.start() is False
    events.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows telemetry structures")
def test_long_session_snapshot_allocations():
    """Simulate 400 half-minute samples with four populated Windows GPU counters."""
    import ctypes
    from ctypes import wintypes
    import gc
    import tracemalloc

    class Value(ctypes.Structure):
        _fields_ = [("status", wintypes.DWORD), ("large", ctypes.c_longlong)]

    class Item(ctypes.Structure):
        _fields_ = [("name", wintypes.LPWSTR), ("value", Value)]

    sample = Item("pid_42_example", Value(0, 123456789))

    class Counters:
        def PdhGetFormattedCounterArrayW(self, counter, fmt, size, count, buffer):
            size._obj.value = ctypes.sizeof(sample)
            count._obj.value = 1
            if buffer is None:
                return resources.GpuMemory._MORE_DATA
            ctypes.memmove(buffer, ctypes.byref(sample), ctypes.sizeof(sample))
            return 0

    gpu = resources.GpuMemory()
    gpu._pdh = Counters()

    def snapshot():
        assert system_usage()["commit_limit"] > 0
        for counter in range(4):
            assert gpu._values(counter) == {"pid_42_example": 123456789}

    def retained_types():
        gc.collect()
        return sum(1 for obj in gc.get_objects()
                   if isinstance(obj, type) and obj.__module__ == resources.__name__)

    snapshot()
    before = retained_types()
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        initial = tracemalloc.get_traced_memory()[0]
        for _ in range(400):
            snapshot()
        extra = retained_types() - before
        growth = tracemalloc.get_traced_memory()[0] - initial
        print("400 recorder samples: %+d retained types, %+.1f KiB traced" % (extra, growth / 1024))
    finally:
        if not tracing:
            tracemalloc.stop()
    assert extra == 0, "the monitor retained new ctypes classes for each resource sample"


def test_cpu_load_tracks_each_process_across_samples_and_resets_on_pid_reuse(monkeypatch):
    from types import SimpleNamespace
    now = [100.0]
    monkeypatch.setattr(resources.time, "monotonic", lambda: now[0])
    app, encoder = resources._ProcessCpu(), resources._ProcessCpu()
    app.cores = encoder.cores = 4
    started, consumed = [1], [1.0]
    proc = SimpleNamespace(pid=200, create_time=lambda: started[0],
                           cpu_times=lambda: SimpleNamespace(user=consumed[0], system=0.25))
    assert app.sample(proc) is None
    now[0] += 0.1
    assert app.sample(proc) is None
    now[0] = 110
    consumed[0] += 2
    assert app.sample(proc) == pytest.approx(5.0)
    assert encoder.sample(proc) is None
    now[0] = 120
    consumed[0] += 6
    assert encoder.sample(proc) == pytest.approx(15.0)
    started[0] += 1
    now[0] = 130
    assert encoder.sample(proc) is None
    line = describe({"own": {"cpu_percent": 5}, "encoder": {"cpu_percent": 15}, "system": {"cpu_percent": 70}})
    assert "interval CPU: app 5.00 %, encoder 15.00 %" in line
    assert "processor 70 %" in line


def test_slow_gpu_counter_is_only_closed_by_its_reader():
    from types import SimpleNamespace
    monitor, _ = make_monitor()
    closed = []
    monitor._thread = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: True)
    monitor._gpu = SimpleNamespace(close=lambda: closed.append(True))
    monitor.stop()
    assert not closed


def test_snapshot_tracks_gdi_worker_separately_and_resets_its_cpu_sample(monkeypatch):
    calls = []
    worker = [123]

    def usage(pid=None, *, cpu):
        calls.append((pid, cpu))
        if pid == 123:
            cpu.previous = ("sampled",)
        return {"memory": (32 if pid == 123 else 16) * MB, "threads": 2, "handles": 7, "cpu_percent": 1.5}

    monkeypatch.setattr(resources, "process_usage", usage)
    monkeypatch.setattr(resources, "gui_objects", lambda: {})
    monkeypatch.setattr(resources, "system_usage", lambda: {})
    monitor = ResourceMonitor(lambda: 42, lambda: "", lambda reason: None, lambda message: None,
                              capture_pid=lambda: worker[0])
    monkeypatch.setattr(monitor._gpu, "read", lambda pids: {})
    snapshot = monitor.measure()
    assert [pid for pid, _ in calls] == [None, 42, 123]
    assert len({id(cpu) for _, cpu in calls}) == 3
    assert snapshot["capture_pid"] == 123 and snapshot["capture"]["memory"] == 32 * MB
    line = describe(snapshot)
    handles = "handles" if sys.platform == "win32" else "files"
    assert f"| GDI capture 32 MB, 7 {handles}, 2 threads" in line
    assert "encoder 1.50 %, GDI capture 1.50 %" in line

    worker[0] = None
    idle = monitor.measure()
    assert idle["capture"] == {} and idle["capture_pid"] is None
    assert "GDI capture" not in describe(idle)
    assert calls[2][1].previous is None
