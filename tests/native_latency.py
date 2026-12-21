"""Repeatable local, offline BGRA -> H.264 latency probe. No display, driver or network."""
import os
import statistics
import struct
import subprocess
import sys
import time
import psutil
from PIL import Image, ImageDraw


def run(exe, frames=360, fps=60):
    w, h = 1280, 800
    # Prepare a deterministic scrolling scene outside the measured interval.
    canvas = Image.new("RGB", (w + 96, h), "#182536")
    draw = ImageDraw.Draw(canvas)
    for i in range(500):
        x, y = (97 * i) % (w + 96), (59 * i) % h
        draw.rectangle((x, y, x + 24, y + 22), fill=(i % 256, (i * 3) % 256, (i * 7) % 256))
    scene = [canvas.crop((x, 0, x + w, h)).tobytes("raw", "BGRX") for x in range(0, 96, 4)]
    with subprocess.Popen([exe, "raw", "0", str(w), str(h), str(fps), "18000000", "1", str(w), str(h)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as p:
        proc = psutil.Process(p.pid)
        def read():
            kind, _, size = struct.unpack("<BII", p.stdout.read(9))
            assert 0 < size < 8 * 1024 * 1024
            assert len(p.stdout.read(size)) == size
            return kind
        times = []
        start = time.perf_counter()
        for i in range(frames):
            time.sleep(max(0., start + i / fps - time.perf_counter()))
            before = time.perf_counter()
            p.stdin.write(scene[i % len(scene)])
            kind = read()
            if kind == 0:
                kind = read()
            assert kind in (1, 2)
            elapsed = time.perf_counter() - before
            if i == 30:
                warm = time.perf_counter()
                initial = sum(proc.cpu_times()[:2])
            if i > 30:
                times.append(1000 * elapsed)
        wall = time.perf_counter() - warm
        load = 100 * (sum(proc.cpu_times()[:2]) - initial) / wall / os.cpu_count()
        print(f"{len(times)/wall:.1f} fps, CPU {load:.2f}%, RSS {proc.memory_info().rss / 1048576:.1f} MiB, "
              f"median {statistics.median(times):.2f} ms, p95 {statistics.quantiles(times,n=100)[94]:.2f} ms")
        p.stdin.close()
        assert p.wait(timeout=5) == 0


if __name__ == "__main__":
    run(sys.argv[1])
