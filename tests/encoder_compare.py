"""Windows-only offline H.264 A/B probe; no app, display, input or network.

Requires Pillow and psutil (the existing test dependencies). Feed the two verified
portable encoder executables explicitly. Windows CPU %, RSS and latency are for
the encoder path only, not for the host application or the Steam Deck decoder.
"""

from PIL import Image, ImageChops, ImageDraw
import argparse
import json
import math
import os
import statistics
import struct
import subprocess
import threading
import time
import psutil


WIDTH, HEIGHT, FPS, FRAMES = 1280, 800, 60, 360
w, h, fps, n = WIDTH, HEIGHT, FPS, FRAMES


def make_scene():
    canvas=Image.new("RGB",(w+96,h),"#182536"); draw=ImageDraw.Draw(canvas)
    for i in range(500):
        x,y=(97*i)%(w+96),(59*i)%h
        draw.rectangle((x,y,x+24,y+22),fill=(i%256,(i*3)%256,(i*7)%256))
    return [canvas.crop((x,0,x+w,h)) for x in range(0,96,4)]


def run(name, cmd, scene):
    times=[]; rss=[]; sizes=[]; encoded=[]; key_frames=0
    t0=time.perf_counter()
    with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW) as p:
        watchdog=threading.Timer(30,lambda: p.kill() if p.poll() is None else None); watchdog.start()
        try:
            proc=psutil.Process(p.pid)
            def read(count):
                data=p.stdout.read(count)
                assert len(data)==count,(len(data),count,p.poll())
                return data
            first_setup=False
            def output():
                nonlocal first_setup, key_frames
                if name.startswith("stable"):
                    if not first_setup:
                        head=read(9); assert head[:3]==b"FLV"
                        encoded.extend((head, read(int.from_bytes(head[5:9],"big")-9+4)))
                        first_setup=True
                    while True:
                        head=read(11); size=int.from_bytes(head[1:4],"big"); assert size<8*1024*1024
                        data=read(size); encoded.extend((head,data,read(4)))
                        if head[0]==9 and len(data)>=5 and data[1]==1:
                            key_frames += data[0] >> 4 == 1
                            return size-5
                else:
                    while True:
                        typ,_,size=struct.unpack("<BII",read(9)); assert 0<size<8*1024*1024
                        encoded.append(read(size))
                        if typ in (1,2):
                            key_frames += typ == 2
                            return size
                        assert typ==0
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
                sizes.append(output())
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
            result=dict(fps=len(times)/wall,core_pct=100*cpu,total_pct=100*cpu/os.cpu_count(),RSS_median_MiB=statistics.median(rss),RSS_max_MiB=max(rss),first_spawn_ms=first[0],first_submit_ms=first[1],median_ms=statistics.median(times),p95_ms=statistics.quantiles(times,n=100)[94],p99_ms=statistics.quantiles(times,n=100)[98],over_budget_frames=sum(t>1000/fps for t in times),Mbit=sum(sizes)*8/(n/fps)/1e6)
            if p.wait(timeout=5):
                raise RuntimeError(f"encoder exited with {p.returncode}")
            print(name, json.dumps({**{k: round(v, 3) for k, v in result.items()},
                                    "key_frames": key_frames}), flush=True)
            return encoded
        finally:
            watchdog.cancel()
            if p.poll() is None: p.kill()
def commands(stable, candidate):
    old=[stable]+("-hide_banner -nostdin -nostats -loglevel error -f rawvideo -pixel_format bgr0 -video_size 1280x800 -framerate 60 -i pipe:0 -vf scale=out_color_matrix=bt709:out_range=tv,format=nv12 -c:v libx264 -preset superfast -tune zerolatency -threads 4 -x264-params scenecut=0 -b:v 18000000 -maxrate 18000000 -bufsize 4500000 -g 18000 -bf 0 -colorspace bt709 -color_primaries bt709 -color_trc bt709 -color_range tv -an -flush_packets 1 -flvflags no_sequence_end+no_metadata+no_duration_filesize -f flv pipe:1").split()
    new=[candidate,"raw","0","1280","800","60","18000000","1","1280","800"]
    return old, new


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stable_ffmpeg", help="ffmpeg.exe from the verified v2.5.4 Windows portable archive")
    parser.add_argument("candidate_helper", help="deckdisplay-video.exe from the Windows candidate archive")
    parser.add_argument("--rounds", default=1, type=int, help="number of ABBA blocks")
    parser.add_argument("--quality", action="store_true",
                        help="also measure default and Deck-color decoding, with a matched-GOP baseline")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be at least one")
    old, new = commands(os.path.abspath(args.stable_ffmpeg), os.path.abspath(args.candidate_helper))
    reference = make_scene()
    scene = [im.tobytes("raw", "BGRX") for im in reference]
    print(f"logical_cpus={os.cpu_count()}; 1280x800@60, 18 Mbit/s requested, {n} frames per run", flush=True)
    samples = {}
    for _ in range(args.rounds):
        for label, cmd in [("stable", old), ("rust", new), ("rust", new), ("stable", old)]:
            samples[label] = run(label, cmd, scene)
    if args.quality:
        # Also compare at the candidate's configured one-second GOP without
        # replacing the real, long-GOP v2.5.4 production baseline above.
        matched = old.copy()
        matched[matched.index("-g") + 1] = str(fps)
        samples["stable_gop_1s"] = run("stable_gop_1s", matched, scene)
        for label, fmt in [("stable", "flv"), ("stable_gop_1s", "flv"), ("rust", "h264")]:
            for mode in ("default", "deck_bt709"):
                scores = quality(old[0], fmt, samples[label], reference, deck_colors=mode == "deck_bt709")
                print(label, json.dumps({"color_mode": mode, **scores}), flush=True)


if __name__ == "__main__":
    main()
