"""Unit tests for the platform-independent pieces of the host."""
import json
import socket
import subprocess
import threading

import pytest

from deckdisplay_host import protocol as P
from deckdisplay_host.discovery import (DEVICE_TTL, USB_LINK_ADDRESS, USB_LINK_FALLBACK, Device, Scanner, is_usb_address,
                                        link_allowed, link_rank, parse_address, probe_once)
from deckdisplay_host.displays import VENDOR_AMD, VENDOR_INTEL, VENDOR_NVIDIA, Display, choose_display
from deckdisplay_host.encoder import (FFmpegInfo, Pipeline, PipelinePlan, StreamParams, build_pipelines,
                                      classify_failure, fit_size)
from deckdisplay_host.flv import FlvDemuxer, FlvError, VideoConfig, VideoFrame, avcc_to_annexb, parse_avc_config
from deckdisplay_host.inputs import HID_TO_SCANCODE, RecordingInjector, scale_to_pixels
from deckdisplay_host.settings import DEFAULTS, Settings


# ---- protocol ------------------------------------------------------------------------------
def test_message_roundtrip_in_small_pieces():
    stream = (P.pack_message(P.MSG_HELLO, P.pack_kv({"proto": 1, "name": "PC"}))
              + P.pack_video_frame(7, 1234, 99, b"\x00\x00\x00\x01abc", True)
              + P.pack_message(P.MSG_REQUEST_IDR))
    reader, got = P.MessageReader(), []
    for i in range(0, len(stream), 3):  # arbitrary fragmentation must not matter
        got += reader.feed(stream[i:i + 3])
    assert [m[0] for m in got] == [P.MSG_HELLO, P.MSG_VIDEO_FRAME, P.MSG_REQUEST_IDR]
    assert P.parse_kv(got[0][2]) == {"proto": "1", "name": "PC"}
    assert got[1][1] == P.FLAG_KEYFRAME
    assert P.VIDEO_FRAME.unpack_from(got[1][2]) == (7, 1234, 99)
    assert got[1][2][P.VIDEO_FRAME.size:] == b"\x00\x00\x00\x01abc"
    assert got[2][2] == b""


def test_oversized_message_is_rejected():
    reader = P.MessageReader()
    with pytest.raises(P.ProtocolError):
        reader.feed(P.HEADER.pack(P.MAX_PAYLOAD + 1, P.MSG_VIDEO_FRAME, 0, 0))


def test_wire_sizes_match_the_c_client():
    # These constants are duplicated in client/src/proto.h.
    assert P.HEADER.size == 8
    assert P.VIDEO_CONFIG.size == 16
    assert P.VIDEO_FRAME.size == 16
    assert P.PING.size == 24 and P.PONG.size == 24
    assert P.INPUT_EVENT.size == 12


def test_proto_header_constants_match_python(repo_root):
    import os
    import re
    text = open(os.path.join(repo_root, "client", "src", "proto.h"), encoding="utf-8").read()
    constants = {name: int(value, 0) for name, value in re.findall(r"^\s*#define\s+(DD_\w+)\s+(0x[0-9A-Fa-f]+|\d+)\b", text, re.M)}
    constants.update({name: int(value) for name, value in re.findall(r"\b(DD_\w+) = (\d+)", text)})
    expected = {
        "DD_PROTO_VERSION": P.PROTO_VERSION, "DD_DEFAULT_PORT": P.DEFAULT_PORT, "DD_HEADER_SIZE": P.HEADER_SIZE,
        "DD_MSG_HELLO": P.MSG_HELLO, "DD_MSG_VIDEO_CONFIG": P.MSG_VIDEO_CONFIG, "DD_MSG_VIDEO_FRAME": P.MSG_VIDEO_FRAME,
        "DD_MSG_PING": P.MSG_PING, "DD_MSG_PONG": P.MSG_PONG, "DD_MSG_STATUS": P.MSG_STATUS, "DD_MSG_BYE": P.MSG_BYE,
        "DD_MSG_INPUT": P.MSG_INPUT, "DD_MSG_STATS": P.MSG_STATS, "DD_MSG_REQUEST_IDR": P.MSG_REQUEST_IDR,
        "DD_FLAG_KEYFRAME": P.FLAG_KEYFRAME, "DD_CODEC_H264": P.CODEC_H264,
        "DD_VIDEO_CONFIG_FIXED": P.VIDEO_CONFIG.size, "DD_VIDEO_FRAME_FIXED": P.VIDEO_FRAME.size,
        "DD_PING_SIZE": P.PING.size, "DD_PONG_SIZE": P.PONG.size, "DD_INPUT_EVENT_SIZE": P.INPUT_EVENT.size,
        "DD_IN_TOUCH_DOWN": P.IN_TOUCH_DOWN, "DD_IN_TOUCH_MOVE": P.IN_TOUCH_MOVE, "DD_IN_TOUCH_UP": P.IN_TOUCH_UP,
        "DD_IN_TOUCH_CANCEL": P.IN_TOUCH_CANCEL, "DD_IN_MOUSE_ABS": P.IN_MOUSE_ABS, "DD_IN_MOUSE_REL": P.IN_MOUSE_REL,
        "DD_IN_MOUSE_BUTTON": P.IN_MOUSE_BUTTON, "DD_IN_MOUSE_WHEEL": P.IN_MOUSE_WHEEL, "DD_IN_KEY": P.IN_KEY,
    }
    for name, value in expected.items():
        assert constants.get(name) == value, name
    assert '"%s"' % P.DISCOVERY_PROBE.decode() in text and '"%s"' % P.DISCOVERY_REPLY.decode() in text


def test_input_roundtrip():
    events = [P.InputEvent(P.IN_TOUCH_DOWN, 3, 40000, 65535, 0), P.InputEvent(P.IN_MOUSE_WHEEL, 0, 0, -120, 240)]
    reader = P.MessageReader()
    (msg_type, _flags, payload), = reader.feed(P.pack_input(events))
    assert msg_type == P.MSG_INPUT and P.parse_input(payload) == events


def test_kv_values_cannot_inject_lines():
    assert P.parse_kv(P.pack_kv({"text": "one\ntwo=3", "n": 5})) == {"text": "one two=3", "n": "5"}


# ---- FLV --------------------------------------------------------------------------------------
def _flv_tag(body: bytes, timestamp: int = 0, tag_type: int = 9) -> bytes:
    header = bytes([tag_type]) + len(body).to_bytes(3, "big") + (timestamp & 0xFFFFFF).to_bytes(3, "big") + bytes([timestamp >> 24]) + b"\0\0\0"
    return header + body + (len(body) + 11).to_bytes(4, "big")


AVC_CONFIG = bytes([1, 0x64, 0, 0x29, 0xFF, 0xE1, 0, 4]) + b"\x67\x64\x00\x29" + bytes([1, 0, 2]) + b"\x68\xEE"


def test_flv_demuxer_synthetic_stream():
    nal = lambda payload: len(payload).to_bytes(4, "big") + payload  # noqa: E731
    stream = (b"FLV\x01\x01" + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")
              + _flv_tag(b"\x12scriptdata", tag_type=18)
              + _flv_tag(b"\x17\x00\x00\x00\x00" + AVC_CONFIG)
              + _flv_tag(b"\x17\x01\x00\x00\x00" + nal(b"\x65AAAA") + nal(b"\x65BB"), timestamp=0)
              + _flv_tag(b"\x27\x01\x00\x00\x00" + nal(b"\x41CCC"), timestamp=0x01000010))
    demuxer, items = FlvDemuxer(), []
    for i in range(0, len(stream), 5):
        items += demuxer.feed(stream[i:i + 5])
    config, key, inter = items
    assert isinstance(config, VideoConfig) and config.profile == 0x64 and config.level == 0x29
    assert config.extradata == b"\x00\x00\x00\x01\x67\x64\x00\x29\x00\x00\x00\x01\x68\xEE"
    assert isinstance(key, VideoFrame) and key.keyframe and key.timestamp_ms == 0
    # keyframes carry the parameter sets again so that the stream is decodable from any of them
    assert key.data == config.extradata + b"\x00\x00\x00\x01\x65AAAA\x00\x00\x00\x01\x65BB"
    assert not inter.keyframe and inter.timestamp_ms == 0x01000010
    assert inter.data == b"\x00\x00\x00\x01\x41CCC"


def test_flv_rejects_garbage():
    with pytest.raises(FlvError):
        FlvDemuxer().feed(b"this is definitely not flv data")
    with pytest.raises(FlvError):
        avcc_to_annexb(b"\x00\x00\x00\x09ab")
    with pytest.raises(FlvError):
        parse_avc_config(b"\x00\x01\x02")


def test_flv_demuxer_with_real_encoder_output(ffmpeg_info, tmp_path):
    cmd = [ffmpeg_info.path, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
           "-frames:v", "45", "-vf", "format=nv12", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
           "-bf", "0", "-g", "300", "-an", "-flush_packets", "1",
           "-flvflags", "no_sequence_end+no_metadata+no_duration_filesize", "-f", "flv", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
    demuxer, items = FlvDemuxer(), []
    while True:
        chunk = proc.stdout.read(1777)
        if not chunk:
            break
        items += demuxer.feed(chunk)
    proc.wait()
    frames = [i for i in items if isinstance(i, VideoFrame)]
    assert len([i for i in items if isinstance(i, VideoConfig)]) == 1
    assert len(frames) == 45 and frames[0].keyframe and sum(f.keyframe for f in frames) == 1
    assert [f.timestamp_ms for f in frames] == sorted(f.timestamp_ms for f in frames)
    raw = tmp_path / "out.h264"
    raw.write_bytes(b"".join(f.data for f in frames))
    check = subprocess.run([ffmpeg_info.path, "-hide_banner", "-i", str(raw), "-f", "null", "-"], capture_output=True)
    assert check.returncode == 0 and b"frame=   45" in check.stderr.replace(b"\r", b"\n")


# ---- pipelines ---------------------------------------------------------------------------------
def _windows_ffmpeg() -> FFmpegInfo:
    info = FFmpegInfo(path="ffmpeg.exe", version="9.0",
                      encoders=frozenset({"libx264", "h264_nvenc", "h264_amf", "h264_qsv", "h264_mf"}),
                      filters=frozenset({"ddagrab", "gfxcapture", "hwdownload", "scale", "format"}),
                      devices=frozenset({"gdigrab", "lavfi"}))
    for encoder in ("h264_nvenc", "h264_amf", "h264_qsv", "h264_mf"):
        info._options[encoder] = frozenset()  # unknown: pass every option
    return info


def _windows_display(vendor=VENDOR_NVIDIA, width=1280, height=800, **kw) -> Display:
    return Display(device="\\\\.\\DISPLAY2", name="Virtual", x=1920, y=0, width=width, height=height, refresh=60,
                   kind="windows", hmonitor=65539, adapter_index=kw.pop("adapter_index", 0), output_index=1,
                   vendor_id=vendor, **kw)


def test_pipelines_prefer_gpu_path_and_end_with_software():
    pipes = build_pipelines(_windows_display(), StreamParams(fps=60), _windows_ffmpeg(), [VENDOR_NVIDIA, VENDOR_INTEL])
    keys = [p.key for p in pipes]
    assert keys[0] == "ddagrab/h264_nvenc/gpu"
    assert keys[1] == "ddagrab/h264_nvenc/cpu"
    assert keys[:4] == ["ddagrab/h264_nvenc/gpu", "ddagrab/h264_nvenc/cpu", "ddagrab/h264_qsv/cpu", "ddagrab/libx264/cpu"]
    assert keys[-1] == "gdigrab/libx264/cpu"
    assert "gfxcapture/libx264/cpu" in keys
    gpu = " ".join(pipes[0].args)
    assert "-init_hw_device d3d11va=dd:0 -filter_hw_device dd" in gpu
    assert "ddagrab=output_idx=1:framerate=60:draw_mouse=1 -c:v h264_nvenc" in gpu  # no download, no conversion
    assert gpu.endswith("-f flv pipe:1")
    cpu = " ".join(pipes[1].args)
    assert "hwdownload,format=bgra,scale=out_color_matrix=bt709:out_range=tv,format=nv12" in cpu
    gdi = " ".join(pipes[-1].args)
    assert "-f rawvideo -pixel_format bgr0 -video_size 1280x800 -framerate 60 -i pipe:0" in gdi
    assert "-f gdigrab" not in gdi
    assert pipes[-1].gdi.worker_args() == ("1920", "0", "1280", "800", "60", "1", r"\\.\DISPLAY2")
    assert all(p.gdi is None for p in pipes if p.capture != "gdigrab")


def test_gdi_worker_does_not_depend_on_ffmpegs_gdigrab_demuxer():
    from dataclasses import replace
    info = replace(_windows_ffmpeg(), devices=frozenset())
    display = replace(_windows_display(virtual=True, vendor=VENDOR_AMD), x=-1280, y=-800)
    pipes = build_pipelines(display, StreamParams(draw_cursor=False), info)
    assert [pipeline.key for pipeline in pipes] == ["gdigrab/libx264/cpu"]
    assert pipes[0].gdi.worker_args() == ("-1280", "-800", "1280", "800", "60", "0", r"\\.\DISPLAY2")


def test_gdi_worker_ffmpeg_pipe_streams_and_reaps_both_children(ffmpeg_info, monkeypatch):
    import sys
    import time
    from deckdisplay_host.encoder import EncoderProcess, GDICapture

    video = (
        "import sys, time\n"
        "frame = bytes([0, 0, 255, 0]) * (64 * 32) + bytes([255, 0, 0, 0]) * (64 * 32)\n"
        "for _ in range(250):\n"
        "    sys.stdout.buffer.write(frame)\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.01)\n"
    )
    monkeypatch.setattr(GDICapture, "command", lambda self: [sys.executable, "-B", "-c", video])
    display = _windows_display(virtual=True, vendor=VENDOR_AMD, width=64, height=64)
    pipeline = build_pipelines(display, StreamParams(fps=30), ffmpeg_info)[0]
    items = []
    proc = EncoderProcess(ffmpeg_info.path, pipeline, items.append)
    proc.start()
    try:
        until = time.monotonic() + 8
        while proc.alive and proc.frames < 5 and time.monotonic() < until:
            time.sleep(0.02)
        assert proc.frames >= 5, proc.stderr_tail
    finally:
        proc.stop()

    assert proc.returncode is not None
    assert proc._capture_proc.poll() is not None
    assert all(not thread.is_alive() for thread in proc._threads)
    output = b"".join(item.data for item in items if isinstance(item, VideoFrame))
    decoded = subprocess.run([ffmpeg_info.path, "-v", "error", "-f", "h264", "-i", "pipe:0",
                              "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                             input=output, capture_output=True, timeout=8, check=True).stdout
    assert len(decoded) == 64 * 64 * 3
    assert decoded[0] > 220 and decoded[2] < 30
    bottom = 63 * 64 * 3
    assert decoded[bottom] < 30 and decoded[bottom + 2] > 220


def test_gdi_worker_is_reaped_if_encoder_cannot_start(tmp_path, monkeypatch):
    import sys
    from deckdisplay_host.encoder import EncoderProcess, GDICapture

    monkeypatch.setattr(GDICapture, "command",
                        lambda self: [sys.executable, "-B", "-c", "import time; time.sleep(30)"])
    display = _windows_display(virtual=True, vendor=VENDOR_AMD)
    pipeline = build_pipelines(display, StreamParams(), _windows_ffmpeg())[0]
    proc = EncoderProcess(str(tmp_path / "missing-ffmpeg.exe"), pipeline, lambda _: None)
    with pytest.raises(OSError):
        proc.start()
    assert proc._capture_proc.poll() is not None


def test_no_gpu_path_when_scaling_or_foreign_gpu():
    info = _windows_ffmpeg()
    scaled = build_pipelines(_windows_display(width=1920, height=1080), StreamParams(width=1280, height=720), info, [VENDOR_NVIDIA])
    assert all(not p.zero_copy for p in scaled)
    assert "scale=1280:720:flags=bilinear" in " ".join(scaled[0].args)
    assert (scaled[0].width, scaled[0].height) == (1280, 720)
    # the display hangs off an Intel GPU, NVENC is on another card: frames must be downloaded
    foreign = build_pipelines(_windows_display(vendor=VENDOR_INTEL), StreamParams(), info, [VENDOR_INTEL, VENDOR_NVIDIA])
    assert all(not p.zero_copy for p in foreign)
    assert [p.encoder for p in foreign[:3]] == ["h264_qsv", "h264_nvenc", "libx264"]


def test_forced_encoder_and_capture():
    info = _windows_ffmpeg()
    pipes = build_pipelines(_windows_display(vendor=VENDOR_AMD), StreamParams(encoder="x264", capture="gdigrab"), info, [VENDOR_AMD])
    assert pipes[0].key == "gdigrab/libx264/cpu"
    assert len(pipes) == 1
    amf = build_pipelines(_windows_display(vendor=VENDOR_AMD), StreamParams(), info, [VENDOR_AMD])
    assert amf[0].key == "ddagrab/h264_amf/cpu" and "-usage ultralowlatency" in " ".join(amf[0].args)
    assert not any(p.zero_copy for p in amf), "AMF always gets frames through the processor"


@pytest.mark.parametrize("vendor,vendors", [(0, [VENDOR_AMD]), (VENDOR_AMD, [])])
def test_virtual_amd_auto_ignores_saved_gpu_pipeline_even_after_failure(vendor, vendors):
    display = _windows_display(virtual=True, vendor=vendor)
    pipes = build_pipelines(display, StreamParams(), _windows_ffmpeg(), vendors)
    plan = PipelinePlan(pipes, "gfxcapture/h264_amf/cpu")
    assert plan.next().key == "gdigrab/libx264/cpu"
    plan.fail(plan.next())
    assert plan.next() is None


def test_static_screen_filter_fallback_stays_on_software():
    from dataclasses import replace
    info = _windows_ffmpeg()
    info = replace(info, filters=info.filters | {"mpdecimate", "pad", "crop"})
    display = _windows_display(virtual=True, vendor=VENDOR_AMD)
    pipes = build_pipelines(display, StreamParams(), info)
    plan = PipelinePlan(pipes, "gdigrab/libx264/cpu")
    assert "mpdecimate=" in " ".join(plan.next().args)
    assert "--thin-repeats" in plan.next().gdi.command()
    plan.fail(plan.next(), "Error initializing filter mpdecimate with gdigrab and libx264")
    assert plan.next().key == "gdigrab/libx264/cpu"
    assert "mpdecimate" not in " ".join(plan.next().args)
    assert "--thin-repeats" not in plan.next().gdi.command()
    plan.fail(plan.next())
    assert plan.next() is None
    for old in (replace(info, version="6.1"), replace(info, version="unknown")):
        assert len(build_pipelines(display, StreamParams(), old)) == 1
    assert len(build_pipelines(display, StreamParams(width=1278), info)) == 1


def test_virtual_static_screen_retains_every_corner_change(ffmpeg_info):
    from dataclasses import replace
    major = ffmpeg_info.version.split(".")[0]
    if not major.isdigit() or int(major) < 7 or "mpdecimate" not in ffmpeg_info.filters:
        pytest.skip("requires a recent FFmpeg with mpdecimate")
    info = replace(ffmpeg_info, devices=ffmpeg_info.devices | {"gdigrab"})
    display = _windows_display(virtual=True, vendor=VENDOR_AMD, width=64, height=64)
    pipe = build_pipelines(display, StreamParams(fps=60), info)[0]
    # Replace just the desktop source. Exercise the shipping filter, x264 and FLV muxer.
    cmd = [info.path, "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
           "-s", "64x64", "-framerate", "60", "-i", "pipe:0"] + pipe.args[pipe.args.index("-vf"):]
    black = bytes(64 * 64 * 3)
    raw = bytearray(black * 120)
    changed = []
    for pixel in (0, 63, 64 * 63, 64 * 64 - 1):
        changed.append(len(raw) // len(black))
        white = bytearray(black)
        white[pixel * 3:pixel * 3 + 3] = bytes([255] * 3)
        raw.extend(white + black * 35)
    start = len(raw) // len(black)
    raw.extend((bytes([255]) * len(black) + black) * 30)
    from deckdisplay_host.gdi_capture import _IdleGate
    gate = _IdleGate(60)
    source = memoryview(raw)
    frames = [source[i:i + len(black)] for i in range(0, len(raw), len(black))]
    kept = [i for i, frame in enumerate(frames) if gate.send(frame)]
    proc = subprocess.run(cmd, input=b"".join(frames[i] for i in kept), capture_output=True, timeout=15)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    ticks = [kept[round(item.timestamp_ms * 60 / 1000)] for item in FlvDemuxer().feed(proc.stdout)
             if isinstance(item, VideoFrame)]
    idle = [t for t in ticks if t < 120]
    print("static screen: %d/120 encoded, motion: %d/60, FFmpeg %s" %
          (len(idle), sum(t >= start for t in ticks), info.version))
    assert 6 <= len(idle) < 65 and idle[0] == 0
    assert max(b - a for a, b in zip(ticks, ticks[1:])) <= 16
    assert all(t in ticks and t + 1 in ticks for t in changed)
    assert ticks[-60:] == list(range(start, start + 60))


def test_virtual_amd_allows_explicit_hardware_choice():
    display = _windows_display(virtual=True, vendor=0)
    params = StreamParams(encoder="amf", capture="gfxcapture")
    pipes = build_pipelines(display, params, _windows_ffmpeg(), [VENDOR_AMD])
    assert pipes[0].key == "gfxcapture/h264_amf/cpu"


def test_display_without_dxgi_mapping_skips_ddagrab():
    pipes = build_pipelines(_windows_display(adapter_index=None), StreamParams(), _windows_ffmpeg(), [VENDOR_NVIDIA])
    assert pipes and all(p.capture != "ddagrab" for p in pipes)


def test_only_known_encoder_options_are_passed():
    info = _windows_ffmpeg()
    info._options["h264_nvenc"] = frozenset({"preset", "rc"})  # an old build without "tune" and friends
    args = " ".join(build_pipelines(_windows_display(), StreamParams(), info, [VENDOR_NVIDIA])[0].args)
    assert "-preset p1" in args and "-rc cbr" in args
    assert "-tune" not in args and "-zerolatency" not in args


def test_failure_classification_and_pruning():
    pipes = build_pipelines(_windows_display(), StreamParams(), _windows_ffmpeg(), [VENDOR_NVIDIA])
    plan = PipelinePlan(pipes)
    # 1. NVENC cannot start on the GPU path: only that one candidate goes away
    first = plan.next()
    assert first.key == "ddagrab/h264_nvenc/gpu"
    assert plan.fail(first, "[h264_nvenc @ 0x1] OpenEncodeSessionEx failed: unsupported device (2)") == "encoder"
    second = plan.next()
    assert second.key == "ddagrab/h264_nvenc/cpu"
    # 2. it fails on the CPU path as well: NVENC is dropped everywhere
    assert plan.fail(second, "[h264_nvenc @ 0x1] Cannot load nvEncodeAPI64.dll\nError while opening encoder") == "encoder"
    third = plan.next()
    assert third.key == "ddagrab/libx264/cpu"
    # 3. Desktop Duplication itself is unavailable: every ddagrab candidate is dropped
    stderr = ("[Parsed_ddagrab_0 @ 000] Failed to create D3D11VA device.\n"
              "[vost#0:0/libx264 @ 000] [enc:libx264 @ 000] Could not open encoder before EOF")
    assert plan.fail(third, stderr) == "capture"
    assert plan.next().key == "gfxcapture/libx264/cpu"
    assert all(p.capture != "ddagrab" and p.encoder != "h264_nvenc" for p in plan._queue)
    plan.reset(prefer_key="gdigrab/libx264/cpu")
    assert plan.next().key == "gdigrab/libx264/cpu" and len(plan) == len(pipes)


def test_unknown_failure_only_removes_that_candidate():
    pipes = build_pipelines(_windows_display(), StreamParams(), _windows_ffmpeg(), [VENDOR_NVIDIA])
    plan = PipelinePlan(pipes)
    assert plan.fail(plan.next(), "Unrecognized option 'frobnicate'.") == "unknown"
    assert len(plan) == len(pipes) - 1
    assert classify_failure("", Pipeline("gdigrab", "libx264", False, [], 0, 0, 0, 0)) == "unknown"


def test_fit_size():
    assert fit_size(1280, 800, 1280, 800) == (1280, 800)
    assert fit_size(1920, 1080, 1280, 800) == (1280, 720)
    assert fit_size(2560, 1600, 1280, 800) == (1280, 800)
    assert fit_size(3440, 1440, 1280, 800) == (1280, 536)
    assert fit_size(800, 600, 1280, 800) == (800, 600)          # never upscaled
    assert fit_size(1365, 767, 4096, 4096) == (1364, 766)       # even dimensions


def test_choose_display():
    primary = Display("\\\\.\\DISPLAY1", "Main", 0, 0, 2560, 1440, primary=True, monitor_id="DEL1|\\\\.\\DISPLAY1")
    second = Display("\\\\.\\DISPLAY2", "Second", 2560, 0, 1920, 1080, monitor_id="GSM2|\\\\.\\DISPLAY2")
    virtual = Display("\\\\.\\DISPLAY3", "VDD", 4480, 0, 1280, 800, virtual=True, monitor_id="MTT1337|\\\\.\\DISPLAY3")
    assert choose_display([]) is None
    assert choose_display([primary]) is primary
    assert choose_display([primary, second]) is second                  # an extra screen beats mirroring the main one
    assert choose_display([primary, second, virtual]) is virtual        # a virtual display beats both
    assert choose_display([primary, second, virtual], second.key()) is second
    renumbered = Display("\\\\.\\DISPLAY5", "VDD", 0, 0, 1280, 800, virtual=True, monitor_id="MTT1337|\\\\.\\DISPLAY5")
    assert choose_display([primary, renumbered], virtual.key()) is renumbered
    assert choose_display([primary], virtual.key()) is primary           # saved display is gone


# ---- input -------------------------------------------------------------------------------------
def test_scale_to_pixels_hits_both_edges():
    assert scale_to_pixels(0, 1920, 1280) == 1920
    assert scale_to_pixels(65535, 1920, 1280) == 1920 + 1279
    assert scale_to_pixels(32768, 0, 1280) == 640
    assert scale_to_pixels(-5, -1280, 1280) == -1280 and scale_to_pixels(99999, -1280, 1280) == -1
    assert [scale_to_pixels(round(px * 65535 / 1279), 0, 1280) for px in (0, 1, 77, 640, 1278, 1279)] == [0, 1, 77, 640, 1278, 1279]


def test_recording_injector_respects_modes():
    events = [P.InputEvent(P.IN_TOUCH_DOWN, 0, 0, 0, 0), P.InputEvent(P.IN_MOUSE_ABS, 0, 0, 65535, 65535),
              P.InputEvent(P.IN_MOUSE_BUTTON, 1, 1, 0, 0), P.InputEvent(P.IN_MOUSE_WHEEL, 0, 0, 0, -120),
              P.InputEvent(P.IN_KEY, 0, 1, 0x04, 0), P.InputEvent(99, 0, 0, 0, 0)]
    full = RecordingInjector("touch", True)
    full.set_target(-1280, 200, 1280, 800)
    full.handle(events)
    assert full.actions == [("touch", "down", 0, -1280, 200), ("mouse_move", -1, 999), ("mouse_button", 1, True),
                            ("mouse_wheel", 0, -120), ("key", 0x04, True)]
    view_only = RecordingInjector("off", False)
    view_only.handle(events)
    assert view_only.actions == []


def test_scancode_table_is_sane():
    assert HID_TO_SCANCODE[0x04] == (0x1E, False) and HID_TO_SCANCODE[0x28] == (0x1C, False)   # A, Enter
    assert HID_TO_SCANCODE[0x4F] == (0x4D, True) and HID_TO_SCANCODE[0xE7] == (0x5C, True)     # Right arrow, right Win
    plain = [scan for usage, (scan, ext) in HID_TO_SCANCODE.items() if not ext and usage != 0x32]
    assert len(plain) == len(set(plain)), "two different keys map to the same scan code"
    assert all(0 < scan < 0x80 for scan, _ in HID_TO_SCANCODE.values())


# ---- settings ---------------------------------------------------------------------------------
def test_settings_validate_and_persist(tmp_path):
    path = str(tmp_path / "s.json")
    s = Settings(path)
    assert s.as_dict() == DEFAULTS
    s.set("bitrate_mbps", 500)
    s.set("fps", 77)
    s.set("encoder", "quantum")
    s.set("touch_mode", "mouse")
    assert (s["bitrate_mbps"], s["fps"], s["encoder"], s["touch_mode"]) == (150, 0, "auto", "mouse")
    with pytest.raises(KeyError):
        s.set("nope", 1)
    again = Settings(path)
    assert again["touch_mode"] == "mouse" and again["bitrate_mbps"] == 150
    with open(path, "w") as fh:
        fh.write("{ not json")
    assert Settings(path).as_dict() == DEFAULTS
    with open(path, "w") as fh:
        json.dump({"fps": "ninety", "unknown": 1, "auto_connect": 0}, fh)
    odd = Settings(path)
    assert odd["fps"] == 0 and odd["auto_connect"] is False


def test_readonly_settings_are_not_written(tmp_path):
    path = tmp_path / "s.json"
    s = Settings(str(path))
    s.readonly = True
    s.set("fps", 30)
    assert s["fps"] == 30 and not path.exists()


# ---- discovery -----------------------------------------------------------------------------------
def test_parse_address():
    assert parse_address("") is None and parse_address("   ") is None
    assert parse_address("192.168.1.5") == ("192.168.1.5", P.DEFAULT_PORT)
    assert parse_address(" 10.77.77.2:5000 ") == ("10.77.77.2", 5000)
    assert parse_address("steamdeck.local") == ("steamdeck.local", P.DEFAULT_PORT)


def test_probe_finds_a_responder_by_unicast():
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(5)
    port = udp.getsockname()[1]

    def responder():
        data, sender = udp.recvfrom(2048)
        assert data.startswith(P.DISCOVERY_PROBE)
        udp.sendto(P.DISCOVERY_REPLY + b"\nname=deck\nport=4242\ninstance=abc\nmodel=Steam Deck OLED\n"
                   b"state=idle\nwidth=1280\nheight=800\nrefresh=90\n", sender)

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    devices = [d for d in probe_once([("127.0.0.1", port)], wait=2.0) if d.instance == "abc"]
    thread.join(timeout=5)
    udp.close()
    assert len(devices) == 1
    d = devices[0]
    assert (d.address, d.port, d.name, d.model, d.refresh, d.state) == ("127.0.0.1", 4242, "deck", "Steam Deck OLED", 90, "idle")


def test_version_numbers_agree(repo_root):
    import os
    import deckdisplay_host
    version = open(os.path.join(repo_root, "VERSION"), encoding="utf-8").read().strip()
    assert deckdisplay_host.__version__ == version


# ---- virtual display driver settings ------------------------------------------------------------
VDD_SAMPLE = """<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>1</count>
    </monitors>
    <global>
        <!-- these apply to every resolution -->
        <g_refresh_rate>60</g_refresh_rate>
        <g_refresh_rate>90</g_refresh_rate>
    </global>
    <resolutions>
        <resolution>
            <width>1920</width>
            <height>1080</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
        <resolution>
            <width>2560</width>
            <height>1440</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
    </resolutions>
    <logging>false</logging>
</vdd_settings>
"""


def test_vdd_settings_gain_exactly_one_resolution_block(tmp_path):
    import xml.etree.ElementTree as ET
    from deckdisplay_host.vdisplay import add_resolution, ensure_resolution, has_resolution

    assert not has_resolution(VDD_SAMPLE, 1280, 800) and has_resolution(VDD_SAMPLE, 1920, 1080)
    updated = add_resolution(VDD_SAMPLE, 1280, 800)
    # still well-formed, one more entry, everything else byte-for-byte the same
    modes = [(int(r.findtext("width")), int(r.findtext("height")), int(r.findtext("refresh_rate")))
             for r in ET.fromstring(updated).iter("resolution")]
    assert modes == [(1920, 1080, 60), (2560, 1440, 60), (1280, 800, 60)]
    block = ("        <resolution>\n            <width>1280</width>\n            <height>800</height>\n"
             "            <refresh_rate>60</refresh_rate>\n        </resolution>\n")
    assert updated.replace(block, "") == VDD_SAMPLE, "only the new block may differ, indented like its neighbours"
    assert add_resolution(updated, 1280, 800) == updated, "adding twice must change nothing"
    with pytest.raises(ValueError):
        add_resolution("<vdd_settings></vdd_settings>", 1280, 800)

    path = tmp_path / "vdd_settings.xml"
    assert ensure_resolution(path=str(path)) == "missing"
    path.write_bytes(b"\xef\xbb\xbf" + VDD_SAMPLE.replace("\n", "\r\n").encode())   # BOM + Windows line ends
    assert ensure_resolution(path=str(path)) == "added"
    written = path.read_bytes()
    assert written.startswith(b"\xef\xbb\xbf") and b"<width>1280</width>\r\n" in written and b"\n\n" not in written
    assert (tmp_path / "vdd_settings.xml.deckdisplay-backup").read_bytes() == b"\xef\xbb\xbf" + VDD_SAMPLE.replace("\n", "\r\n").encode()
    assert ensure_resolution(path=str(path)) == "present"
    path.write_text("not the driver's file")
    assert ensure_resolution(path=str(path)) == "invalid"



# ---- one client, several addresses ---------------------------------------------------------------

def _seen(address, ago=0.0, instance="deck-1"):
    import time
    return Device(address=address, port=47800, name="steamdeck", instance=instance, last_seen=time.monotonic() - ago)


def test_the_usb_cable_is_the_preferred_way_to_reach_a_deck():
    assert USB_LINK_ADDRESS == "10.77.77.2" and link_rank(USB_LINK_ADDRESS) < link_rank("192.168.1.20")
    assert is_usb_address(USB_LINK_FALLBACK), "the self-assigned address of the cable link counts as the cable too"
    assert _seen(USB_LINK_ADDRESS).label.endswith("10.77.77.2, USB") and "USB" not in _seen("192.168.1.20").label

    changes = []
    scanner = Scanner(lambda devices: changes.append([d.addresses for d in devices]))
    scanner._merge([_seen("192.168.1.20")])                       # on Wi-Fi only
    assert [d.address for d in scanner.devices()] == ["192.168.1.20"]
    scanner._merge([_seen("192.168.1.20"), _seen(USB_LINK_ADDRESS)])   # plugged in: answers on both
    device, = scanner.devices()
    assert device.address == USB_LINK_ADDRESS and device.addresses == (USB_LINK_ADDRESS, "192.168.1.20")
    assert device.on_cable and device.on_network
    scanner._merge([_seen("192.168.1.20")])                       # one answer over the cable got lost
    assert [d.address for d in scanner.devices()] == [USB_LINK_ADDRESS], "a single missed answer must not change the link"

    # the cable is unplugged: its address goes quiet and the network one takes over at once
    scanner._seen["deck-1"][USB_LINK_ADDRESS].last_seen -= DEVICE_TTL + 1
    scanner._merge([_seen("192.168.1.20")])
    device, = scanner.devices()
    assert device.address == "192.168.1.20" and not device.on_cable
    assert changes == [[("192.168.1.20",)], [(USB_LINK_ADDRESS, "192.168.1.20")], [("192.168.1.20",)]]


def test_a_deck_with_two_network_addresses_keeps_the_one_in_use():
    scanner = Scanner()
    scanner._merge([_seen("192.168.1.20")])                        # Wi-Fi
    assert [d.address for d in scanner.devices()] == ["192.168.1.20"]
    scanner._merge([_seen("192.168.1.20"), _seen("192.168.1.77")])   # the same Deck on a dock's Ethernet as well
    assert [d.address for d in scanner.devices()] == ["192.168.1.20"], "no hopping between equal links"
    scanner._merge([_seen("192.168.1.77", instance="deck-2")])     # a different Deck is a different entry
    assert sorted(d.instance for d in scanner.devices()) == ["deck-1", "deck-2"]


def test_the_link_mode_decides_which_address_is_used():
    scanner = Scanner()
    scanner._merge([_seen("192.168.1.20"), _seen(USB_LINK_ADDRESS)])
    assert [d.address for d in scanner.devices("auto")] == [USB_LINK_ADDRESS]
    assert [d.address for d in scanner.devices("usb")] == [USB_LINK_ADDRESS]
    assert [d.address for d in scanner.devices("network")] == ["192.168.1.20"]
    scanner.link_mode = "network"
    assert [d.address for d in scanner.devices()] == ["192.168.1.20"], "the scanner's own mode is the default"
    assert link_allowed(USB_LINK_ADDRESS, "usb") and not link_allowed("192.168.1.20", "usb")
    assert link_allowed("192.168.1.20", "network") and not link_allowed(USB_LINK_FALLBACK, "network")
    assert link_allowed("192.168.1.20", "auto") and link_allowed(USB_LINK_ADDRESS, "auto")

    wifi_only = Scanner()
    wifi_only._merge([_seen("192.168.1.20")])
    assert wifi_only.devices("usb") == [], "no cable: nothing to stream to in cable-only mode"
    assert [d.address for d in wifi_only.known()] == ["192.168.1.20"], "...but the Deck is still known and shown"

    cable_only = Scanner()
    cable_only._merge([_seen(USB_LINK_FALLBACK)])                  # the PC got no address from DHCP
    assert [d.address for d in cable_only.devices("usb")] == [USB_LINK_FALLBACK]
    assert cable_only.devices("network") == []
    cable_only._merge([_seen(USB_LINK_FALLBACK), _seen(USB_LINK_ADDRESS)])
    assert [d.address for d in cable_only.devices()] == [USB_LINK_ADDRESS], "the regular cable address comes first"


# ---- the virtual display driver ------------------------------------------------------------------

def _der(tag, content):
    size = len(content)
    if size < 0x80:
        head = bytes([size])
    else:
        encoded = size.to_bytes((size.bit_length() + 7) // 8, "big")
        head = bytes([0x80 | len(encoded)]) + encoded
    return bytes([tag]) + head + content


def test_certificates_are_read_from_a_signed_catalog():
    """The driver's signature carries its publisher's certificates; they are what Windows has to trust."""
    from deckdisplay_host.vdisplay import certificates_in_catalog, thumbprint
    small = _der(0x30, _der(0x02, b"\x05"))
    large = _der(0x30, _der(0x04, b"x" * 300))                      # needs the long form of a length
    signed = _der(0x30, _der(0x02, b"\x01") + _der(0x31, b"") + _der(0x30, _der(0x06, b"\x2a"))
                  + _der(0xA0, small + large) + _der(0x31, b""))
    catalog = _der(0x30, _der(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02") + _der(0xA0, signed))
    assert certificates_in_catalog(catalog) == [small, large]
    assert len(thumbprint(small)) == 40 and thumbprint(small) == thumbprint(small).upper()

    unsigned = _der(0x30, _der(0x06, b"\x2a") + _der(0xA0, _der(0x30, _der(0x02, b"\x01") + _der(0x31, b"")
                                                                 + _der(0x30, b"") + _der(0x31, b""))))
    assert certificates_in_catalog(unsigned) == []
    for broken in (b"", b"not a catalog", catalog[:40], b"\x30\x84\xff\xff\xff\xff"):
        assert certificates_in_catalog(broken) == []


def test_the_virtual_display_starts_in_the_decks_own_mode():
    from deckdisplay_host import vdisplay
    import xml.dom.minidom
    document = xml.dom.minidom.parseString(vdisplay.DEFAULT_SETTINGS)
    first = document.getElementsByTagName("resolution")[0]
    values = {name: first.getElementsByTagName(name)[0].firstChild.data for name in ("width", "height", "refresh_rate")}
    assert values == {"width": "1280", "height": "800", "refresh_rate": "60"}, "the first mode is the one Windows starts with"
    rates = [node.firstChild.data for node in document.getElementsByTagName("g_refresh_rate")]
    assert rates == ["60"], "60 Hz only: fewer modes for the graphics driver to switch between"
    assert document.getElementsByTagName("HardwareCursor")[0].firstChild.data == "false"
    assert vdisplay.tune_settings(vdisplay.DEFAULT_SETTINGS) == vdisplay.DEFAULT_SETTINGS
    assert document.getElementsByTagName("count")[0].firstChild.data == "1"
    assert vdisplay.has_resolution(vdisplay.DEFAULT_SETTINGS, 1280, 800)
    assert vdisplay.add_resolution(vdisplay.DEFAULT_SETTINGS, 1280, 800) == vdisplay.DEFAULT_SETTINGS
    assert set(vdisplay.EXIT_CODES) >= {"installed", "present", "removed", "no_files", "not_admin", "failed"}
    assert vdisplay.EXIT_CODES["installed"] == 0 and vdisplay.EXIT_CODES["failed"] != 0


def test_tune_settings_of_an_installed_virtual_display(tmp_path):
    from deckdisplay_host import vdisplay
    old = vdisplay.DEFAULT_SETTINGS.replace(
        "<g_refresh_rate>60</g_refresh_rate>\n",
        "<g_refresh_rate>60</g_refresh_rate>\n        <g_refresh_rate>90</g_refresh_rate>\n"
        "        <g_refresh_rate>120</g_refresh_rate>\n").replace(
        "<HardwareCursor>false</HardwareCursor>", "<HardwareCursor>true</HardwareCursor>")
    assert old != vdisplay.DEFAULT_SETTINGS
    assert vdisplay.tune_settings(old) == vdisplay.DEFAULT_SETTINGS
    assert vdisplay.tune_settings(old.replace("\n", "\r\n")) == vdisplay.DEFAULT_SETTINGS.replace("\n", "\r\n")
    # without a 60 Hz entry the rates are left alone: the driver must keep offering something
    only_high = "<vdd_settings><global>\n<g_refresh_rate>90</g_refresh_rate>\n</global></vdd_settings>"
    assert vdisplay.tune_settings(only_high) == only_high
    path = tmp_path / "vdd_settings.xml"
    assert vdisplay.apply_safe_settings(str(path)) == "missing"
    path.write_bytes(b"\xef\xbb\xbf" + old.encode("utf-8"))
    assert vdisplay.apply_safe_settings(str(path)) == "changed"
    assert path.read_bytes() == b"\xef\xbb\xbf" + vdisplay.DEFAULT_SETTINGS.encode("utf-8")
    assert (tmp_path / "vdd_settings.xml.deckdisplay-backup").read_bytes().endswith(old.encode("utf-8"))
    assert vdisplay.apply_safe_settings(str(path)) == "present"
    path.write_text("not the driver's settings")
    assert vdisplay.apply_safe_settings(str(path)) == "invalid"


def test_frame_rate_is_at_most_60(tmp_path):
    import json
    path = tmp_path / "settings.json"
    for old in (90, 120):
        path.write_text(json.dumps({"fps": old}))
        assert Settings(str(path))["fps"] == 0, "a saved 90/120 from an older version becomes automatic"
    path.write_text(json.dumps({"fps": 30}))
    assert Settings(str(path))["fps"] == 30


def test_the_stream_never_runs_above_60_fps():
    from types import SimpleNamespace
    from deckdisplay_host.session import SessionConfig, StreamSession
    fast = _windows_display(width=1280, height=800)
    fast.refresh = 144
    for wanted, client_refresh, expected in ((0, 90, 60), (0, 60, 60), (120, 90, 60), (30, 90, 30)):
        fake = SimpleNamespace(_config=SessionConfig(fps=wanted), _bitrate=20_000_000,
                               client=SimpleNamespace(refresh=client_refresh, width=1280, height=800))
        assert StreamSession._params_for(fake, fast).fps == expected, (wanted, client_refresh)


# ---- the Parsec virtual display -----------------------------------------------------------------
def test_parsec_control_codes_and_remove_payload():
    from deckdisplay_host import parsecvdd as pv
    read_write, write = 3, 2
    assert pv.ctl_code(0x801, read_write) == pv.IOCTL_ADD
    assert pv.ctl_code(0x802, write) == pv.IOCTL_REMOVE
    assert pv.ctl_code(0x803, write) == pv.IOCTL_UPDATE
    assert pv.ctl_code(0x804, read_write) == pv.IOCTL_VERSION
    assert pv.remove_payload(1)[:2] == b"\x00\x01" and len(pv.remove_payload(1)) == 32
    assert pv.remove_payload(0x0102)[:2] == b"\x01\x02"


class _FakeDriver:
    def __init__(self, fail_add=False):
        self.calls, self.opened, self.closed, self.fail_add = [], 0, 0, fail_add

    def open(self):
        self.opened += 1
        return 1234

    def close(self, handle):
        assert handle == 1234
        self.closed += 1

    def ioctl(self, handle, code, payload=b""):
        from deckdisplay_host import parsecvdd as pv
        assert handle == 1234
        self.calls.append((code, payload[:2]))
        if code == pv.IOCTL_ADD and self.fail_add:
            raise OSError("no")
        return 3 if code == pv.IOCTL_ADD else 0


def test_parsec_display_is_kept_alive_and_unplugged():
    import time as _time
    from deckdisplay_host import parsecvdd as pv
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    assert vd.plug() == 3 and vd.plugged
    assert driver.calls[:2] == [(pv.IOCTL_ADD, b""), (pv.IOCTL_UPDATE, b"")]
    _time.sleep(0.45)
    pings = [c for c in driver.calls[2:] if c[0] == pv.IOCTL_UPDATE]
    assert len(pings) >= 3, "the driver is pinged about ten times a second"
    assert vd.plug() == 3 and driver.opened == 1, "plugging twice adds no second display"
    vd.close()
    assert (pv.IOCTL_REMOVE, b"\x00\x03") in driver.calls and driver.closed == 1 and not vd.plugged
    count = len(driver.calls)
    _time.sleep(0.25)
    assert len(driver.calls) == count, "no pings after close()"
    vd.close()                                    # a second close is harmless
    failing = _FakeDriver(fail_add=True)
    broken = pv.VirtualDisplay(failing.open, failing.ioctl, failing.close)
    try:
        broken.plug()
        raise AssertionError("plug() must fail")
    except OSError:
        pass
    assert failing.closed == 1 and not broken.plugged


def test_service_plugs_the_virtual_display_for_a_stream_and_lets_it_go(tmp_path, monkeypatch):
    from deckdisplay_host import service as service_module
    from deckdisplay_host.service import HostService
    events = []
    s = Settings(str(tmp_path / "s.json"))
    svc = HostService(s, lambda e, d: events.append((e, d)))
    main = Display(device="\\\\.\\DISPLAY1", name="Main", x=0, y=0, width=1920, height=1080, primary=True)
    parsec = Display(device="\\\\.\\DISPLAY9", name="ParsecVDA", x=1920, y=0, width=1920, height=1080, virtual=True)
    screens = [main]
    monkeypatch.setattr(svc, "displays", lambda refresh=False: list(screens))
    modes = []

    def set_mode(device, w, h, hz):
        modes.append((device, w, h, hz))
        screens[1] = Display(device=device, name="ParsecVDA", x=1920, y=0, width=w, height=h, refresh=hz, virtual=True)
        return 0
    monkeypatch.setattr(svc, "_set_mode", set_mode)
    driver = _FakeDriver()
    from deckdisplay_host import parsecvdd as pv

    def make():
        screens.append(parsec)                    # the monitor shows up once the driver adds it
        return pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.make_virtual_display = make
    svc.virtual_display_available = lambda: True

    s.set("display", main.key())
    svc._plug_virtual_display()
    assert driver.opened == 0 and svc.current_display() == main
    s.set("display", "")
    svc._plug_virtual_display()
    assert svc.virtual_display_plugged()
    assert Settings(s.path)["virtual_session_open"]
    assert modes == [("\\\\.\\DISPLAY9", 1280, 800, 60)], "switched to the Deck's own 1280x800 at 60 Hz"
    assert any(e == "log" and "DISPLAY9, 1280x800 @ 60" in d["text"] for e, d in events)
    svc._plug_virtual_display()                   # the next connection keeps the same display
    assert driver.opened == 1
    # after a stream: kept for a while (a short drop moves no windows), then let go
    svc._vd_idle_since = service_module.time.monotonic()
    svc._want_stream = True
    svc._linger_virtual_display()
    assert svc.virtual_display_plugged()
    svc._vd_idle_since -= service_module.VD_LINGER + 1
    svc._linger_virtual_display()
    assert not svc.virtual_display_plugged() and driver.closed == 1
    assert not Settings(s.path)["virtual_session_open"]
    # Stop unplugs it at once
    svc._plug_virtual_display()
    svc._want_stream = False
    svc._linger_virtual_display()
    assert not svc.virtual_display_plugged()
    # switched off in the settings, or no driver: nothing is plugged
    s.set("virtual_display", False)
    svc._plug_virtual_display()
    assert not svc.virtual_display_plugged()
    s.set("virtual_display", True)
    svc.virtual_display_available = lambda: False
    svc._plug_virtual_display()
    assert not svc.virtual_display_plugged()


def test_after_virtual_display_crash_no_automatic_reconnect_or_mirroring(tmp_path):
    from deckdisplay_host.service import HostService
    s = Settings(str(tmp_path / "s.json"))
    s.set("start_minimized", True)
    s.set("virtual_session_open", True)
    service = HostService(Settings(s.path), lambda e, d: None)
    assert service.recovered and not service.wants_stream
    saved = Settings(s.path)
    assert not any(saved[k] for k in ("auto_connect", "start_minimized", "virtual_display", "virtual_session_open"))
    assert saved["capture_guard"] and not saved["display"]
    service.request_start()
    assert not service.wants_stream and service.current_display() is None
    assert not HostService(saved, lambda e, d: None).recovered


def test_virtual_capture_stall_blocks_next_connection_until_user_choice(tmp_path, monkeypatch):
    from deckdisplay_host.service import HostService
    s = Settings(str(tmp_path / "s.json"))
    svc = HostService(s, lambda e, d: None)
    svc._after_session("capture_stalled", "", "")
    again = Settings(s.path)
    assert not again["auto_connect"] and not again["virtual_display"]
    assert again["capture_guard"]
    restored = HostService(again, lambda e, d: None)
    monkeypatch.setattr(restored, "displays", lambda refresh=False: pytest.fail("no desktop fallback"))
    assert restored.current_display() is None
    restored.request_start()
    assert not restored.wants_stream


def test_a_failed_plug_is_not_retried_at_once(tmp_path, monkeypatch):
    from deckdisplay_host.service import HostService
    from deckdisplay_host import parsecvdd as pv
    svc = HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    monkeypatch.setattr(svc, "displays", lambda refresh=False: [])
    driver = _FakeDriver(fail_add=True)
    tries = []

    def make():
        tries.append(1)
        return pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.make_virtual_display = make
    svc.virtual_display_available = lambda: True
    svc._plug_virtual_display()
    svc._plug_virtual_display()
    assert len(tries) == 1 and not svc.virtual_display_plugged()
    assert Settings(svc.settings.path)["capture_guard"]
    assert not svc.wants_stream


def test_blocked_gui_releases_virtual_display_without_waiting_for_ui(tmp_path, monkeypatch):
    import time
    from deckdisplay_host import parsecvdd as pv
    from deckdisplay_host.service import HostService

    events = []
    s = Settings(str(tmp_path / "s.json"))
    svc = HostService(s, lambda e, d: events.append(e))
    driver = _FakeDriver()
    released = threading.Event()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, lambda handle: released.set())
    svc.make_virtual_display = lambda: vd
    svc.virtual_display_available = lambda: True
    screen = _windows_display(virtual=True)
    monkeypatch.setattr(svc, "displays", lambda refresh=False: [screen] if vd.plugged else [])
    svc.ui_heartbeat = time.monotonic()
    try:
        svc._plug_virtual_display()
        assert vd.plugged and svc.wants_stream
        svc.ui_heartbeat -= 11
        assert released.wait(3)
        assert not svc.wants_stream and not Settings(s.path)["auto_connect"]
        assert Settings(s.path)["capture_guard"]
        assert "ui_stalled" in events
        assert (pv.IOCTL_REMOVE, b"\x00\x03") in driver.calls
    finally:
        svc._unplug_virtual_display()


def test_managed_screen_never_falls_back_to_real_desktop(tmp_path):
    from deckdisplay_host import parsecvdd as pv
    from deckdisplay_host.service import HostService

    service = HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    service.make_virtual_display = lambda: vd
    service.virtual_display_available = lambda: True
    main = Display("main", "Main", 0, 0, 1920, 1080, primary=True)
    virtual = _windows_display(virtual=True)
    service.displays = lambda refresh=False: [main, virtual] if vd.plugged else [main]
    try:
        service._plug_virtual_display()
        assert service.current_display() == virtual
        service.displays = lambda refresh=False: [main]
        assert service.current_display() is None
        assert not service.wants_stream and not Settings(service.settings.path)["auto_connect"]
    finally:
        service._unplug_virtual_display()


def test_lost_driver_stops_stream_after_consecutive_failed_pings(tmp_path):
    from deckdisplay_host import parsecvdd as pv
    from deckdisplay_host.service import HostService

    service = HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    driver = _FakeDriver()
    broken, closed = threading.Event(), threading.Event()

    def ioctl(handle, code, payload=b""):
        if code == pv.IOCTL_UPDATE and broken.is_set():
            raise OSError("device lost")
        return driver.ioctl(handle, code, payload)

    vd = pv.VirtualDisplay(driver.open, ioctl, lambda h: closed.set())
    service.make_virtual_display = lambda: vd
    service.virtual_display_available = lambda: True
    service.displays = lambda refresh=False: [_windows_display(virtual=True)] if vd.plugged else []
    try:
        service._plug_virtual_display()
        broken.set()
        assert closed.wait(2)
        assert not service.wants_stream and not Settings(service.settings.path)["auto_connect"]
    finally:
        service._unplug_virtual_display()


@pytest.mark.parametrize("stage", ["before", "after", "mode", "active"])
def test_slow_graphics_call_cannot_resume_capture_or_add_a_second_screen(stage, tmp_path, monkeypatch):
    from deckdisplay_host import parsecvdd as pv, service

    events, calls = [], []
    entered, resume, finished = threading.Event(), threading.Event(), threading.Event()
    s = Settings(str(tmp_path / "s.json"))
    svc = service.HostService(s, lambda name, data: events.append(name))
    svc.vendors = [VENDOR_AMD]
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.virtual_display_available = lambda: True
    svc.make_virtual_display = lambda: vd
    screen = _windows_display(virtual=True, width=1920, height=1080)
    main = Display("main", "Main", 0, 0, 1920, 1080, primary=True)

    def stall():
        entered.set()
        resume.wait(8)
        finished.set()

    def screens(*, include_dxgi=True):
        calls.append(include_dxgi)
        if ((stage == "before" and not vd.plugged) or (stage == "after" and vd.plugged)
                or (stage == "active" and svc.state == "streaming")):
            stall()
        return [main, screen] if vd.plugged else [main]

    def mode(*args):
        if stage == "mode":
            stall()
        return 0

    monkeypatch.setattr(service, "DISPLAY_TIMEOUT", 0.3)
    monkeypatch.setattr(service, "list_displays", screens)
    monkeypatch.setattr(svc, "_set_mode", mode)
    try:
        svc._plug_virtual_display()
        if stage == "active":
            assert svc.current_display() == screen
            svc.state = "streaming"
            svc._displays_at = 0
            assert svc.current_display() is None
        assert entered.is_set() and not finished.is_set()
        assert "display_stalled" in events
        assert not svc.wants_stream and not Settings(s.path)["auto_connect"]
        svc._linger_virtual_display()
        assert not vd.plugged and driver.closed == driver.opened
        assert not any(calls), "the automatic Radeon path should avoid DXGI even before ADD"
        count = len(calls)
        svc.request_start()
        assert not svc.wants_stream and svc.current_display() is None
        assert len(calls) == count
        resume.set()
        assert finished.wait(2)
        assert svc.current_display() is None and len(calls) == count
        assert driver.opened == (0 if stage == "before" else 1)
    finally:
        resume.set()
        svc.shutdown()


def test_graphics_probe_timeout_prevents_connection(tmp_path, monkeypatch):
    from deckdisplay_host import service
    resume = threading.Event()
    events = []
    svc = service.HostService(Settings(str(tmp_path / "s.json")), lambda name, data: events.append(name))
    monkeypatch.setattr(service, "find_ffmpeg", lambda path: "ffmpeg")
    monkeypatch.setattr(service, "probe_ffmpeg", lambda path: _windows_ffmpeg())
    monkeypatch.setattr(service, "gpu_vendors", lambda: resume.wait(6))
    monkeypatch.setattr(service, "DISPLAY_TIMEOUT", 0.3)
    try:
        svc._init_ffmpeg()
        assert svc.display_failed and not svc.wants_stream and svc.ffmpeg is None
        assert "display_stalled" in events
        svc.settings.set("auto_connect", True)
        svc.request_start("127.0.0.1")
        assert not svc.wants_stream and not Settings(svc.settings.path)["auto_connect"]
    finally:
        resume.set()
        svc.shutdown()


def test_gui_refresh_uses_cached_screens_while_enumeration_is_blocked(tmp_path, monkeypatch):
    from deckdisplay_host import service
    started, resume, refreshed = threading.Event(), threading.Event(), threading.Event()
    svc = service.HostService(Settings(str(tmp_path / "s.json")),
                              lambda name, data: refreshed.set() if name == "displays" else None)
    screen = _windows_display()
    calls = []

    def screens(*, include_dxgi=True):
        calls.append((threading.get_ident(), include_dxgi))
        started.set()
        resume.wait(6)
        return [screen]

    monkeypatch.setattr(service, "list_displays", screens)
    monkeypatch.setattr(svc, "_init_ffmpeg", lambda: None)
    svc._scanner.paused = True
    svc.start()
    try:
        assert svc.display_snapshot(force=True) == []
        assert started.wait(2)
        for _ in range(50):
            assert svc.display_snapshot(force=True) == []
        assert len(calls) == 1 and calls[0][0] != threading.get_ident() and not calls[0][1]
        resume.set()
        assert refreshed.wait(2)
        assert svc.display_snapshot() == [screen]
    finally:
        resume.set()
        svc.shutdown()


def test_virtual_gdi_recovery_is_persistent_and_excludes_gpu_encoders(tmp_path):
    from dataclasses import replace
    from deckdisplay_host.service import HostService
    settings = Settings(str(tmp_path / "s.json"))
    settings.set("preferred_pipeline", "gdigrab/libx264/cpu")
    settings.set("capture_guard", True)
    migrated = Settings(settings.path)
    assert migrated["avoid_virtual_gdi"]
    migrated.set("capture_guard", False)
    service = HostService(Settings(settings.path), lambda *args: None)
    assert service._session_config().avoid_virtual_gdi
    screen = _windows_display(virtual=True, vendor=VENDOR_AMD)
    params = StreamParams(avoid_virtual_gdi=True)
    info = _windows_ffmpeg()
    pipes = build_pipelines(screen, params, info, [VENDOR_AMD])
    assert [(p.capture, p.encoder, p.gdi) for p in pipes] == [("gfxcapture", "libx264", None)]
    assert "capture_cursor=1" in " ".join(pipes[0].args)
    assert not build_pipelines(screen, params, replace(info, filters=frozenset()))
    assert not build_pipelines(replace(screen, hmonitor=0), params, info)
    assert not build_pipelines(screen, params, replace(info, encoders=frozenset({"h264_amf"})))
    assert build_pipelines(replace(screen, virtual=False), params, info)[0].capture == "ddagrab"


def test_saved_parsec_output_stays_off_dxgi(tmp_path, monkeypatch):
    from deckdisplay_host import service
    calls = []
    screen = _windows_display(virtual=True, monitor_id="PSCCDD0|DISPLAY2")
    monkeypatch.setattr(service, "list_displays", lambda include_dxgi: calls.append(include_dxgi) or [screen])
    h = service.HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    h.vendors = [VENDOR_AMD]
    h.settings.set("display", screen.key())
    h._preparing_virtual = True
    assert h.current_display() == screen and calls == [False]


def test_gdi_enumeration_does_not_open_dxgi(tmp_path, monkeypatch):
    from deckdisplay_host import service
    calls = []
    def screens(*, include_dxgi=True):
        calls.append(include_dxgi)
        return [_windows_display(virtual=True)]

    monkeypatch.setattr(service, "list_displays", screens)
    h = service.HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    h.settings.set("capture", "gdigrab")
    h.settings.set("encoder", "x264")
    assert h.current_display().virtual and calls == [False]
    h.settings.set("capture", "ddagrab")
    assert h.displays(refresh=True) and calls == [False, True]


@pytest.mark.parametrize("operation", ["ping", "remove", "add"])
def test_blocked_driver_never_traps_host_or_allows_second_monitor(tmp_path, monkeypatch, operation):
    from deckdisplay_host import parsecvdd as pv
    from deckdisplay_host.service import HostService

    entered, resume, stopped = threading.Event(), threading.Event(), threading.Event()
    s = Settings(str(tmp_path / "s.json"))
    svc = HostService(s, lambda e, d: stopped.set() if e == "capture_stalled" else None)
    driver = _FakeDriver()
    monkeypatch.setattr(pv, "PLUG_TIMEOUT", 0.4, raising=False)

    def ioctl(handle, code, payload=b""):
        if ((operation == "ping" and code == pv.IOCTL_UPDATE and len(driver.calls) >= 2)
                or (operation == "add" and code == pv.IOCTL_ADD)
                or (operation == "remove" and code == pv.IOCTL_REMOVE)):
            entered.set()
            resume.wait(12)
        return driver.ioctl(handle, code, payload)

    vd = pv.VirtualDisplay(driver.open, ioctl, driver.close)
    svc.make_virtual_display = lambda: vd
    svc.virtual_display_available = lambda: True
    svc.displays = lambda refresh=False: [_windows_display(virtual=True)] if vd.plugged else []
    plug = threading.Thread(target=svc._plug_virtual_display, daemon=True)
    plug.start()
    try:
        plug.join(2)
        assert not plug.is_alive(), "driver add blocked the host"
        if operation == "ping":
            assert entered.wait(1)
            assert stopped.wait(4), "the monitor watchdog stopped with the driver"
        close = threading.Thread(target=svc._unplug_virtual_display, daemon=True)
        close.start()
        assert entered.wait(1)
        close.join(2)
        assert not close.is_alive(), "driver cleanup blocked the host"
        assert not driver.closed and Settings(s.path)["virtual_session_open"]
        svc.request_start()
        svc._plug_virtual_display()
        assert not svc.wants_stream and driver.opened == 1
    finally:
        resume.set()
        plug.join(2)
        svc._unplug_virtual_display()
    assert driver.closed == 1 and not Settings(s.path)["virtual_session_open"]


def test_confirmed_end_session_stops_capture_without_disabling_preferences(tmp_path):
    from deckdisplay_host import parsecvdd as pv
    from deckdisplay_host.service import HostService

    s = Settings(str(tmp_path / "s.json"))
    svc = HostService(s, lambda e, d: None)
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.make_virtual_display = lambda: vd
    svc.virtual_display_available = lambda: True
    svc.displays = lambda refresh=False: [_windows_display(virtual=True)] if vd.plugged else []
    try:
        svc._plug_virtual_display()
        assert Settings(s.path)["virtual_session_open"]
        svc.end_windows_session()
        assert not svc.wants_stream and not vd.plugged
        saved = Settings(s.path)
        assert not saved["virtual_session_open"]
        assert saved["virtual_display"] and saved["auto_connect"]
        assert not HostService(saved, lambda e, d: None).recovered
    finally:
        svc._unplug_virtual_display()


def test_simultaneous_shutdown_and_preferences_save_are_serialized(tmp_path, monkeypatch):
    from deckdisplay_host import settings as module

    s = Settings(str(tmp_path / "s.json"))
    s.set("virtual_session_open", True)
    first, release, overlap = threading.Event(), threading.Event(), threading.Event()
    real_replace = module.os.replace

    def slow_replace(src, dest):
        if not first.is_set():
            first.set()
            release.wait(5)
        elif not release.is_set():
            overlap.set()
        real_replace(src, dest)

    monkeypatch.setattr(module.os, "replace", slow_replace)
    save = threading.Thread(target=s.set, args=("bitrate_mbps", 80))
    save.start()
    assert first.wait(2)
    shutdown = threading.Thread(target=s.set, args=("virtual_session_open", False))
    shutdown.start()
    try:
        assert not overlap.wait(0.25), "both writers are replacing the same temp file"
    finally:
        release.set()
        save.join(2)
        shutdown.join(2)
    saved = Settings(s.path)
    assert not saved["virtual_session_open"] and saved["bitrate_mbps"] == 80


def test_isolated_display_owns_driver_and_reaps_worker(monkeypatch, tmp_path):
    import sys
    from pathlib import Path
    from deckdisplay_host import parsecvdd as pv

    # Launch a real helper process with a synthetic driver. Record the order of
    # operations outside the host, including cleanup on a broken command pipe.
    log = tmp_path / "driver.log"
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from deckdisplay_host import parsecvdd as p
def ioctl(handle, code, payload=b""):
    with open(sys.argv[2], "a") as f:
        print(code, payload[:2].hex(), file=f)
    return 17 if code == p.IOCTL_ADD else 0
p._open_device = lambda: 123
p._ioctl = ioctl
p._close = lambda h: None
sys.exit(p.serve_driver())
"""
    command = [sys.executable, "-c", script, str(Path(pv.__file__).resolve().parents[1]), str(log)]
    monkeypatch.setattr(pv, "_worker_command", lambda: command)
    vd = pv.IsolatedDisplay()
    try:
        assert vd.plug() == 17
        worker = vd.process
        assert worker.poll() is None
    finally:
        assert vd.close()
    assert worker.returncode == 0
    calls = log.read_text().splitlines()
    assert calls[0].strip() == str(pv.IOCTL_ADD)
    assert calls[-2] == "%s 0011" % pv.IOCTL_REMOVE
    assert calls[-1].strip() == str(pv.IOCTL_UPDATE)
    assert len([line for line in calls if line.startswith(str(pv.IOCTL_REMOVE))]) == 1

    # An unexpected host exit closes stdin without an explicit remove.
    log.write_text("")
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        proc.stdin.write(b"A")
        proc.stdin.flush()
        assert proc.stdout.readline() == b"17\n"
        proc.stdin.close()
        assert proc.wait(timeout=5) == 0
        assert "%s 0011" % pv.IOCTL_REMOVE in log.read_text()
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()


def test_periodic_log_retains_short_latency_spikes_without_client_text(tmp_path):
    from types import SimpleNamespace
    from deckdisplay_host.service import HostService

    host = HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    host.session = SimpleNamespace(client=SimpleNamespace(link_kind="wifi"))
    host.state = "streaming"
    host._stream_label = "GDI + x264"
    host._session_event("stats", dict(fps=60, mbit=40, blocked=0.8, rtt_ms=41,
                                      client={"latency_ms": "91.2", "fps": "60"}))
    host._session_event("stats", dict(fps=60, mbit=20, blocked=0.04, rtt_ms=3,
                                      client={"latency_ms": "7.4", "fps": "59.9", "decode_ms": "1.25"}))
    line = host._stream_text()
    assert "shown at 59.9 fps (GDI + x264)" in line
    assert "RTT 3.0 ms, video 7.4 ms, decode 1.25 ms, send busy 4.0 %" in line
    assert "last 2 samples: peak RTT 41.0 ms, peak video 91.2 ms, peak send busy 80.0 %" in line
    for _ in range(60):
        host._session_event("stats", dict(fps=60, mbit=20, blocked=0.02, rtt_ms=5,
                                          client={"latency_ms": "NaN", "fps": "PRIVATE", "decode_ms": "inf"}))
    line = host._stream_text()
    assert "PRIVATE" not in line and "91.2" not in line
    assert "video ? ms, decode ? ms" in line and "peak video ? ms" in line
    for _ in range(60):
        host._session_event("stats", dict(fps=60, mbit=20, blocked=0.003, rtt_ms=2, client={}))
    line = host._stream_text()
    assert "send busy 0.3 %" in line and "peak send busy 0.3 %" in line
    host.state = "idle"
    assert not host._stream_text()


def test_driver_history_only_records_numeric_stats_for_last_minute(tmp_path, caplog):
    import logging
    from deckdisplay_host.service import HostService

    host = HostService(Settings(str(tmp_path / "s.json")), lambda e, d: None)
    for i in range(75):
        host._session_event("stats", dict(fps=i, mbit=3, blocked=0.1, rtt_ms=1,
                                          client={"latency_ms": "5.1", "other": "PRIVATE"}))
    assert len(host._history) == 60
    assert host._history[0][1] == 15
    with caplog.at_level(logging.ERROR):
        host._safety_stop("simulated stall")
    assert "PRIVATE" not in caplog.text
    assert "latency_ms" in caplog.text


def test_bitrate_recovers_only_under_stable_demand_and_never_overshoots():
    from deckdisplay_host.session import BitrateControl
    control = BitrateControl()
    cap = 20_000_000
    rate = cap
    for _ in range(2):
        rate = control.observe(rate, cap, 0.8, 8_000_000)
        assert rate == cap
    rate = control.observe(rate, cap, 0.8, 8_000_000)
    assert rate == 12_000_000
    for _ in range(90):
        assert control.observe(rate, cap, 0.01, 100_000) == rate
    for _ in range(29):
        assert control.observe(rate, cap, 0.02, rate) == rate
    rate = control.observe(rate, cap, 0.02, rate)
    assert 12_000_000 < rate < cap
    for _ in range(180):
        rate = control.observe(rate, cap, 0.03, rate)
        assert rate <= cap
    assert rate == cap
    for _ in range(60):
        rate = control.observe(rate, cap, 0.9, rate)
    assert rate == 2_000_000


def test_isolated_display_kills_only_its_stuck_child(monkeypatch):
    import sys
    from deckdisplay_host import parsecvdd as pv

    # The helper completes startup but hangs on REMOVE.
    script = """
import sys, time
for expected in (b'A', b'P'):
    assert sys.stdin.buffer.read(1) == expected
    print(0, flush=True)
while sys.stdin.buffer.read(1) == b'P':
    print(0, flush=True)
time.sleep(60)
"""
    monkeypatch.setattr(pv, "_worker_command", lambda: [sys.executable, "-c", script])
    vd = pv.IsolatedDisplay()
    try:
        assert vd.plug() == 0
        assert not vd.close()
        assert vd.process.wait(timeout=4) is not None
        assert vd.close()
    finally:
        if vd.process is not None:
            vd.process.kill()
            vd.process.wait()


@pytest.mark.parametrize("reply", [b"17\n", b"17\r\n", b"-1\n", b"1", b"", b" 1\n"])
def test_worker_replies_accept_only_complete_numeric_lines(reply):
    import io
    from types import SimpleNamespace
    from deckdisplay_host import parsecvdd as pv

    proc = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(reply))
    if reply.startswith(b"17"):
        assert pv.IsolatedDisplay._request(proc, pv.IOCTL_ADD) == 17
    else:
        with pytest.raises(OSError):
            pv.IsolatedDisplay._request(proc, pv.IOCTL_ADD)


def test_video_packet_uses_one_large_output_buffer_and_preserves_wire_format():
    import tracemalloc
    payload = b"x" * (1024 * 1024)
    if not tracemalloc.is_tracing():
        tracemalloc.start()
        try:
            packed = P.pack_video_frame(0x100000003, 0x100000004, 5678, payload, True)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < len(payload) + 128 * 1024, "packet builder copied the whole frame twice"
    else:
        packed = P.pack_video_frame(3, 4, 5678, payload, True)
    assert packed == P.pack_message(P.MSG_VIDEO_FRAME, P.VIDEO_FRAME.pack(3, 4, 5678) + payload, P.FLAG_KEYFRAME)
    with pytest.raises(P.ProtocolError):
        P.pack_video_frame(1, 2, 3, bytes(P.MAX_PAYLOAD + 1 - P.VIDEO_FRAME.size), False)


def test_demuxer_rewrites_only_its_private_buffer():
    payload = bytearray(b"\x00\x00\x00\x03abc\x00\x00\x00\x02de")
    wanted = b"\x00\x00\x00\x01abc\x00\x00\x00\x01de"
    assert avcc_to_annexb(payload) == wanted
    assert payload[:4] == b"\x00\x00\x00\x03"
    demux = FlvDemuxer()
    body = b"\x17\x01\x00\x00\x00" + payload
    tag = b"\x09" + len(body).to_bytes(3, "big") + bytes(7) + body + bytes(4)
    stream = bytearray(b"FLV\x01\x01\x00\x00\x00\x09" + bytes(4) + tag + tag)
    before = bytes(stream)
    frames = demux.feed(stream[:30]) + demux.feed(stream[30:])
    assert stream == before
    assert [f.data for f in frames] == [wanted, wanted]
    assert avcc_to_annexb(b"\x03abc\x02de", 1) == wanted
    assert avcc_to_annexb(b"\x00\x03abc\x00\x02de", 2) == wanted
    with pytest.raises(FlvError):
        avcc_to_annexb(payload + b"\x00")


def test_legacy_video_overrides_are_retired_without_reenabling_connect(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(dict(encoder="amf", capture="gfxcapture", preferred_pipeline="old",
                                    auto_bitrate=False, keep_awake=False, scale="native",
                                    auto_connect=False, virtual_display=False, allow_input=False,
                                    auto_update=False, bitrate_mbps=43)))
    cfg = Settings(str(path))
    assert (cfg["encoder"], cfg["capture"], cfg["preferred_pipeline"]) == ("auto", "auto", "")
    assert cfg["auto_bitrate"] and cfg["keep_awake"] and cfg["scale"] == "fit"
    assert not any(cfg[k] for k in ("allow_input", "auto_connect", "auto_update", "virtual_display"))
    assert cfg["bitrate_mbps"] == 43
    cfg.set("capture", "gdigrab", save=False)
    assert cfg["capture"] == "gdigrab"  # runtime/CLI overrides still work
