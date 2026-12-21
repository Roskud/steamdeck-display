"""Windows-only offline H.264 A/B probe; no app, display, input or network.

Requires Pillow and psutil. Feed the two verified
portable encoder executables explicitly. Windows CPU %, RSS and latency are for
the encoder path only, not for the host application or the Steam Deck decoder.
"""

from PIL import Image, ImageChops, ImageDraw, ImageFont
import argparse
import json
import math
import os
from pathlib import Path
import random
import statistics
import struct
import subprocess
import threading
import time
import psutil


WIDTH, HEIGHT, FPS, FRAMES = 1280, 800, 60, 360
w, h, fps, n = WIDTH, HEIGHT, FPS, FRAMES


def pattern_scene():
    canvas=Image.new("RGB",(w+96,h),"#182536"); draw=ImageDraw.Draw(canvas)
    for i in range(500):
        x,y=(97*i)%(w+96),(59*i)%h
        draw.rectangle((x,y,x+24,y+22),fill=(i%256,(i*3)%256,(i*7)%256))
    return [canvas.crop((x,0,x+w,h)) for x in range(0,96,4)]


def text_scroll_scene():
    """Deterministic in-memory editor UI; no installed fonts or desktop required."""
    background = (22, 27, 38)
    canvas = Image.new("RGB", (w, h + 108), background)
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.load_default(size=15)
    except TypeError:  # Older Pillow still supplies a deterministic built-in font.
        font = ImageFont.load_default()
    keywords = ("fn", "let", "match", "Some", "Result", "return")
    colors = ("#9fcbff", "#d0b6ff", "#91e1be")
    for row in range((h + 108) // 20):
        y = row * 20
        if row % 2:
            draw.rectangle((0, y, w, y + 19), fill="#1c2330")
        draw.text((13, y), f"{row + 1:3d}", font=font, fill="#7f8ea5")
        indent = row % 5 * 24
        prefix = keywords[row % len(keywords)]
        draw.text((66 + indent, y), prefix, font=font, fill=colors[row % len(colors)])
        draw.text((147 + indent, y), f"frame_{row:03d} = convert(source[{row * 3}], 0x{row * 7919:05x});",
                  font=font, fill="#e1e8f4")
        if row % 3 == 0:
            draw.text((635 + indent, y), "// queued payload and picture timestamp", font=font, fill="#8195a9")
    frames = []
    for offset in range(0, 96, 4):
        image = canvas.crop((0, offset, w, offset + h))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, w, 46), fill="#263346")
        draw.text((19, 13), "DECKDISPLAY / capture_pipeline.rs", font=font, fill="#edf6ff")
        draw.rectangle((w - 15, 55, w - 9, h - 17), fill="#384458")
        draw.rectangle((w - 15, 62 + offset, w - 9, 172 + offset), fill="#7f93aa")
        frames.append(image)
    return frames


def textured_motion_scene():
    """Seeded multiscale photo-like texture plus independent foreground motion."""
    rng = random.Random(460315)
    dims = w + 104, h
    layers = []
    for width, height in ((29, 18), (117, 74), (330, 208)):
        tile = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
        layers.append(tile.resize(dims, Image.Resampling.BICUBIC))
    texture = ImageChops.add(ImageChops.add(layers[0], layers[1], scale=2),
                             layers[2], scale=2)
    grain = Image.frombytes("RGB", dims, rng.randbytes(dims[0] * dims[1] * 3))
    texture = Image.blend(texture, grain, 0.12)
    frames = []
    for i, offset in enumerate(range(0, 96, 4)):
        image = texture.crop((offset, 0, offset + w, h))
        draw = ImageDraw.Draw(image)
        x, y = 110 + 19 * i, 153 + (i * 43) % 310
        draw.ellipse((x, y, x + 120, y + 90), fill="#2352a4", outline="#e6c253", width=5)
        draw.line((x + 14, y + 67, x + 109, y + 18), fill="#f3e5b3", width=6)
        frames.append(image)
    return frames


SCENARIOS = {
    "pattern": pattern_scene,
    "text-scroll": text_scroll_scene,
    "textured-motion": textured_motion_scene,
}


def packet_reader(read, container, encoded):
    """Return one encoded video frame's byte count and key flag per call."""
    if container not in ("flv", "native"):
        raise ValueError(f"unknown encoder container: {container}")
    first_setup = False

    def append(*chunks):
        if encoded is not None:
            encoded.extend(chunks)

    def output():
        nonlocal first_setup
        if container == "flv":
            if not first_setup:
                head = read(9)
                offset = int.from_bytes(head[5:9], "big")
                if head[:3] != b"FLV" or not 9 <= offset <= 65536:
                    raise RuntimeError("invalid FLV header")
                append(head, read(offset - 9 + 4))
                first_setup = True
            while True:
                head = read(11)
                size = int.from_bytes(head[1:4], "big")
                if size >= 8 * 1024 * 1024:
                    raise RuntimeError("oversized FLV packet")
                data = read(size)
                append(head, data, read(4))
                if head[0] == 9 and size >= 5 and data[1] == 1:
                    return size - 5, (data[0] >> 4) == 1
        while True:
            typ, _, size = struct.unpack("<BII", read(9))
            if typ not in (0, 1, 2) or not 0 < size < 8 * 1024 * 1024:
                raise RuntimeError("invalid native packet")
            append(read(size))
            if typ in (1, 2):
                return size, typ == 2

    return output


def run(name, cmd, scene, *, container, retain=False):
    times, rss, sizes = [], [], []
    encoded = [] if retain else None
    key_frames = 0
    t0 = time.perf_counter()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as p:
        watchdog = threading.Timer(30, lambda: p.kill() if p.poll() is None else None)
        watchdog.start()
        try:
            proc = psutil.Process(p.pid)

            def read(count):
                data = p.stdout.read(count)
                if len(data) != count:
                    raise RuntimeError(f"encoder ended with {len(data)}/{count} output bytes (exit {p.poll()})")
                return data

            output = packet_reader(read, container, encoded)
            submitted = []
            writer_errors = []
            complete = threading.Event()

            def feed():
                start = time.perf_counter()
                try:
                    for i in range(n):
                        time.sleep(max(0., start + i / fps - time.perf_counter()))
                        submitted.append(time.perf_counter())
                        p.stdin.write(scene[i % len(scene)])
                    # Let both encoders run as live pipes; allow EOF to drain anything queued.
                    complete.wait(0.25)
                    p.stdin.close()
                except OSError as exc:
                    writer_errors.append(exc)

            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
            for i in range(n):
                size, key_frame = output()
                sizes.append(size)
                key_frames += key_frame
                elapsed = time.perf_counter()
                latency_ms = 1000 * (elapsed - submitted[i])
                if i == 0:
                    first = (1000 * (elapsed - t0), latency_ms)
                if i == 30:
                    warm = elapsed
                    initial = sum(proc.cpu_times()[:2])
                if 30 < i <= n - 10:
                    times.append(latency_ms)
                    if i % 20 == 0:
                        rss.append(proc.memory_info().rss / 1048576)
                if i == n - 10:
                    wall = elapsed - warm
                    cpu = (sum(proc.cpu_times()[:2]) - initial) / wall

            complete.set()
            writer.join(timeout=3)
            if writer.is_alive() or writer_errors or len(submitted) != n:
                raise RuntimeError(f"raw input did not complete: {writer_errors}")
            result = dict(
                fps=len(times) / wall,
                core_pct=100 * cpu,
                total_pct=100 * cpu / os.cpu_count(),
                cpu_seconds=cpu * wall,
                steady_seconds=wall,
                RSS_median_MiB=statistics.median(rss),
                RSS_max_MiB=max(rss),
                first_spawn_ms=first[0],
                first_submit_ms=first[1],
                median_ms=statistics.median(times),
                p95_ms=statistics.quantiles(times, n=100)[94],
                p99_ms=statistics.quantiles(times, n=100)[98],
                over_budget_frames=sum(t > 1000 / fps for t in times),
                Mbit=sum(sizes) * 8 / (n / fps) / 1e6,
            )
            if p.wait(timeout=5):
                raise RuntimeError(f"encoder exited with {p.returncode}")
            metrics = {**{k: round(v, 3) for k, v in result.items()},
                       "key_frames": key_frames, "frames": len(sizes), "encoded_bytes": sum(sizes)}
            print(name, json.dumps(metrics), flush=True)
            return encoded, {**metrics, "frame_bytes": sizes}
        finally:
            watchdog.cancel()
            if p.poll() is None: p.kill()
def native_command(exe):
    return [exe, "raw", "0", str(w), str(h), str(fps), "18000000", "1", str(w), str(h)]


def legacy_commands(stable, candidate):
    old=[stable]+("-hide_banner -nostdin -nostats -loglevel error -f rawvideo -pixel_format bgr0 -video_size 1280x800 -framerate 60 -i pipe:0 -vf scale=out_color_matrix=bt709:out_range=tv,format=nv12 -c:v libx264 -preset superfast -tune zerolatency -threads 4 -x264-params scenecut=0 -b:v 18000000 -maxrate 18000000 -bufsize 4500000 -g 18000 -bf 0 -colorspace bt709 -color_primaries bt709 -color_trc bt709 -color_range tv -an -flush_packets 1 -flvflags no_sequence_end+no_metadata+no_duration_filesize -f flv pipe:1").split()
    return old, native_command(candidate)


def quality(ffmpeg, input_format, chunks, reference, deck_colors=False):
    """Measure default decoding and the limited BT.709 used by the Deck renderer."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                  "-f", input_format, "-i", "pipe:0", "-map", "0:v:0", "-fps_mode",
                  "passthrough"]
    if deck_colors:
        cmd += ["-vf", "scale=in_color_matrix=bt709:in_range=tv:out_range=pc"]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    count = squared_error = 0
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                creationflags=subprocess.CREATE_NO_WINDOW) as p:
        writer_errors = []
        def feed():
            try:
                with p.stdin:
                    for chunk in chunks:
                        p.stdin.write(chunk)
            except OSError as exc:
                writer_errors.append(exc)
        writer = threading.Thread(target=feed, daemon=True)
        watchdog = threading.Timer(45, lambda: p.kill() if p.poll() is None else None)
        writer.start()
        watchdog.start()
        try:
            while True:
                raw = p.stdout.read(w*h*3)
                if not raw:
                    break
                if len(raw) != w*h*3 or count >= n:
                    raise RuntimeError("decoder returned an unexpected frame")
                difference = ImageChops.difference(Image.frombytes("RGB", (w,h), raw),
                                                                                      reference[count % len(reference)])
                squared_error += sum((i % 256)**2 * freq for i, freq in enumerate(difference.histogram()))
                count += 1
            if p.wait(timeout=5) or writer_errors or count != n:
                raise RuntimeError(f"expected {n} decoded frames, got {count}; writer errors: {writer_errors}")
        finally:
            watchdog.cancel()
            if p.poll() is None:
                p.kill()
            writer.join(timeout=3)
    mse = squared_error / (count * w * h * 3)
    return dict(decoded_frames=count, RGB_PSNR_dB=round(10 * math.log10(255**2 / mse), 3) if mse else "lossless")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", help="verified v2.5.4 ffmpeg.exe (default) or verified native baseline helper")
    parser.add_argument("candidate_helper", help="deckdisplay-video.exe from the Windows candidate archive")
    parser.add_argument("--baseline-mode", choices=("legacy", "native"), default="legacy",
                        help="legacy: published v2.5.4 x264; native: compare two DeckDisplay helpers")
    parser.add_argument("--decoder-ffmpeg", type=Path,
                        help="decoder executable for quality checks (required in native mode with --quality)")
    parser.add_argument("--rounds", default=1, type=int, help="number of ABBA blocks")
    parser.add_argument("--scenario", choices=SCENARIOS, default="pattern",
                        help="deterministic source scene (default: original moving color pattern)")
    parser.add_argument("--quality", action="store_true",
                        help="also measure default and Deck-color decoding; add matched-GOP x264 in legacy mode")
    parser.add_argument("--json-out", type=Path, help="write per-run metrics/bytes and decoded quality as JSON")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be at least one")
    if args.baseline_mode == "native" and args.quality and args.decoder_ffmpeg is None:
        parser.error("--decoder-ffmpeg is required for native comparison with --quality")
    return args


def main(argv=None):
    args = parse_args(argv)
    baseline, candidate = os.path.abspath(args.baseline), os.path.abspath(args.candidate_helper)
    legacy = args.baseline_mode == "legacy"
    if legacy:
        old, new = legacy_commands(baseline, candidate)
        baseline_spec, candidate_spec = ("stable", "flv", old), ("rust", "native", new)
    else:
        baseline_spec = ("baseline", "native", native_command(baseline))
        candidate_spec = ("candidate", "native", native_command(candidate))
    reference = SCENARIOS[args.scenario]()
    scene = [im.tobytes("raw", "BGRX") for im in reference]
    print(f"logical_cpus={os.cpu_count()}; 1280x800@60, 18 Mbit/s requested, {n} frames per run", flush=True)
    samples, runs, decoded = {}, [], []

    def measure(spec, round_no):
        label, container, cmd = spec
        sample, metrics = run(label, cmd, scene, container=container, retain=args.quality)
        if args.quality:
            samples[label] = (len(runs) + 1, container, sample)
        runs.append({"run": len(runs) + 1, "round": round_no, "label": label,
                     "container": container, **metrics})

    for round_no in range(1, args.rounds + 1):
        for spec in (baseline_spec, candidate_spec, candidate_spec, baseline_spec):
            measure(spec, round_no)
    if args.quality:
        labels = [baseline_spec[0], candidate_spec[0]]
        if legacy:
            # Add matched one-second x264 GOP without replacing the real v2.5.4 baseline.
            matched = baseline_spec[2].copy()
            matched[matched.index("-g") + 1] = str(fps)
            measure(("stable_gop_1s", "flv", matched), None)
            labels.insert(1, "stable_gop_1s")
        decoder = os.path.abspath(args.decoder_ffmpeg) if args.decoder_ffmpeg else baseline
        # Decode the last measured sample per label independently of the timed A/B runs.
        for label in labels:
            run_no, container, sample = samples[label]
            fmt = "flv" if container == "flv" else "h264"
            for mode in ("default", "deck_bt709"):
                scores = quality(decoder, fmt, sample, reference, deck_colors=mode == "deck_bt709")
                entry = {"color_mode": mode, **scores}
                print(label, json.dumps(entry), flush=True)
                decoded.append({"run": run_no, "label": label, **entry})
    if args.json_out:
        report = {"schema": 1, "baseline_mode": args.baseline_mode, "scenario": args.scenario,
                  "input": {"width": w, "height": h, "fps": fps, "frames_per_run": n,
                            "requested_bitrate": 18_000_000},
                  "logical_cpus": os.cpu_count(), "runs": runs, "quality": decoded}
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
