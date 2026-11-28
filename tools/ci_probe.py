"""One-off probe of the CI Windows runner (round 2): exact ffmpeg option names and
candidate pipelines. Not part of the product; removed once the real tests exist.
"""
import subprocess
import sys
import threading
import time

import imageio_ffmpeg

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def section(title):
    print("\n" + "=" * 12 + " " + title + " " + "=" * 12, flush=True)


def run(cmd, timeout=60):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return -999, "", repr(exc)


for topic in ("filter=ddagrab", "filter=gfxcapture", "filter=scale_d3d11", "filter=hwmap", "demuxer=gdigrab",
              "muxer=flv", "encoder=h264_mf", "encoder=h264_amf", "encoder=h264_qsv", "encoder=h264_nvenc"):
    section("help " + topic)
    rc, out, err = run([FFMPEG, "-hide_banner", "-h", topic])
    print(out.strip() or err.strip(), flush=True)


def flv_run(name, cmd, seconds=6):
    section(name)
    print("$", " ".join(cmd[1:]), flush=True)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    errbuf = []
    threading.Thread(target=lambda: errbuf.append(p.stderr.read()), daemon=True).start()
    buf = bytearray()
    t0 = time.perf_counter()
    pos = None
    tags = []
    try:
        while time.perf_counter() - t0 < seconds:
            chunk = p.stdout.read1(1 << 16)
            if not chunk:
                break
            buf += chunk
            now = time.perf_counter() - t0
            if pos is None:
                if len(buf) < 13:
                    continue
                pos = int.from_bytes(buf[5:9], "big") + 4
            while len(buf) >= pos + 11:
                ttype = buf[pos]
                size = int.from_bytes(buf[pos + 1:pos + 4], "big")
                ts = int.from_bytes(buf[pos + 4:pos + 7], "big") | (buf[pos + 7] << 24)
                if len(buf) < pos + 11 + size + 4:
                    break
                body = bytes(buf[pos + 11:pos + 11 + size])
                tags.append((round(now, 4), ttype, ts, size, body[:2].hex(), body[:48].hex() if len(tags) < 3 else ""))
                pos += 11 + size + 4
    finally:
        p.kill()
    time.sleep(0.3)
    err = (errbuf[0] if errbuf else b"").decode("utf-8", "replace")
    video = [t for t in tags if t[1] == 9]
    print("tags total", len(tags), "video", len(video))
    for t in tags[:4]:
        print("  ", t)
    frames = [t for t in video if t[4][2:] == "01"]
    if len(frames) > 3:
        gaps = sorted((b[0] - a[0]) * 1000 for a, b in zip(frames, frames[1:]))
        print("  inter-arrival ms: min %.1f median %.1f p95 %.1f max %.1f" % (gaps[0], gaps[len(gaps) // 2], gaps[int(len(gaps) * 0.95)], gaps[-1]))
        print("  frames/s: %.1f  avg bytes/frame: %d" % (len(frames) / max(frames[-1][0] - frames[0][0], 0.001), sum(t[3] for t in frames) // len(frames)))
    print("  stderr:\n   " + "\n   ".join(l for l in err.strip().splitlines() if not l.startswith("frame="))[-2500:])


OUT = ["-an", "-flush_packets", "1", "-flvflags", "no_duration_filesize+no_metadata+no_sequence_end", "-f", "flv", "pipe:1"]
COLOR = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv"]
X264 = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-profile:v", "high", "-bf", "0", "-g", "36000",
        "-b:v", "20M", "-maxrate", "20M", "-bufsize", "2M", "-x264-params", "nal-hrd=none:scenecut=0:intra-refresh=0"]
GDI = ["-f", "gdigrab", "-framerate", "60", "-draw_mouse", "1", "-offset_x", "0", "-offset_y", "0",
       "-video_size", "1024x768", "-i", "desktop"]
BASE = [FFMPEG, "-hide_banner", "-loglevel", "info", "-nostdin", "-fflags", "+nobuffer"]

flv_run("gdigrab region 60fps -> x264", BASE + GDI + ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=nv12"] + X264 + COLOR + OUT)
flv_run("gdigrab -> scale 800x600 -> x264", BASE + GDI + ["-vf", "scale=800:600:flags=bilinear:out_color_matrix=bt709:out_range=tv,format=nv12"] + X264 + COLOR + OUT)
flv_run("gdigrab -> h264_mf", BASE + GDI + ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=nv12", "-c:v", "h264_mf",
                                              "-b:v", "20M", "-g", "36000", "-bf", "0"] + COLOR + OUT)
flv_run("gfxcapture -> hwdownload -> x264", BASE + ["-filter_complex", "gfxcapture=monitor_idx=0,hwdownload,format=bgra,format=nv12"] + X264 + OUT)
flv_run("lavfi testsrc2 -> x264 (reference)", BASE + ["-re", "-f", "lavfi", "-i", "testsrc2=size=1280x800:rate=60", "-vf", "format=nv12"] + X264 + COLOR + OUT)
print("done", sys.version)
