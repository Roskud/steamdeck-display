"""End to end on Linux: the reference host streams to the Rust client under virtual X servers.

Needs the client built (client/build-release.sh), Xvfb and ffmpeg. The client runs with its test
hooks (--screenshot, --test-touch) so that what it rendered can be inspected.
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
# DECKDISPLAY_CLIENT points the tests at another build, e.g. the statically linked release binary.
CLIENT = os.environ.get("DECKDISPLAY_CLIENT") or os.path.join(ROOT, "client", "build", "deckdisplay-client")

pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux"),
    pytest.mark.skipif(not os.path.exists(CLIENT), reason="client is not built (run: client/build-release.sh)"),
    pytest.mark.skipif(shutil.which("Xvfb") is None, reason="Xvfb is not installed"),
]

PORT = 47955


class XServer:
    """A throw-away X server on a free display number."""

    def __init__(self, width=1280, height=800):
        read_fd, write_fd = os.pipe()
        self.proc = subprocess.Popen(["Xvfb", "-displayfd", str(write_fd), "-screen", "0", "%dx%dx24" % (width, height),
                                      "-nolisten", "tcp"], pass_fds=[write_fd], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        os.close(write_fd)
        with os.fdopen(read_fd) as fh:
            self.display = ":" + fh.readline().strip()

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)


@pytest.fixture
def client_screen():
    server = XServer()
    yield server
    server.close()


def read_bmp(path):
    """Minimal reader for the 24-bit BMP screenshots the client writes: returns pixel(x, y) -> (r, g, b)."""
    data = open(path, "rb").read()
    offset, = struct.unpack_from("<I", data, 10)
    width, height = struct.unpack_from("<ii", data, 18)
    bpp, = struct.unpack_from("<H", data, 28)
    assert bpp == 24
    stride = (width * 3 + 3) & ~3
    top_down = height < 0
    height = abs(height)

    def pixel(x, y):
        row = y if top_down else height - 1 - y
        b, g, r = data[offset + row * stride + x * 3: offset + row * stride + x * 3 + 3]
        return r, g, b

    return width, height, pixel


def close_to(colour, expected, tolerance=6):
    return all(abs(a - b) <= tolerance for a, b in zip(colour, expected))


def start_client(display, tmp_path, *args):
    log = open(tmp_path / "client.log", "w")
    env = dict(os.environ, DISPLAY=display, DECKDISPLAY_LANG="en")
    proc = subprocess.Popen([CLIENT, "--windowed=1280x800", "--port", str(PORT), "--no-discovery", "--test-timeout", "60",
                             *args], env=env, stdout=subprocess.PIPE, stderr=log, text=True)
    time.sleep(1.0)
    return proc


def run_host(tmp_path, *args, display_env=None, timeout=90):
    env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(tmp_path / "hostcfg"))
    if display_env:
        env["DISPLAY"] = display_env
    else:
        env.pop("DISPLAY", None)
    dump = tmp_path / "input.json"
    proc = subprocess.run([sys.executable, "-m", "deckdisplay_host", "--headless", "--connect", "127.0.0.1:%d" % PORT,
                           "--exit-when-ended", "--duration", "40", "--dump-input", str(dump), *args],
                          cwd=os.path.join(ROOT, "host"), env=env, capture_output=True, text=True, timeout=timeout)
    result = None
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            result = json.loads(line[7:])
    actions = json.loads(dump.read_text()) if dump.exists() else []
    return proc, result, actions


def finish_client(proc, tmp_path):
    try:
        out, _ = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    log = (tmp_path / "client.log").read_text()
    result = {}
    for line in out.splitlines():
        if line.startswith("RESULT "):
            result = dict(item.split("=", 1) for item in line[7:].split())
    return proc.returncode, result, log


def test_test_pattern_is_shown_with_correct_colours_and_touch_comes_back(client_screen, tmp_path):
    shot = tmp_path / "stream.bmp"
    client = start_client(client_screen.display, tmp_path, "--screenshot", str(shot), "--screenshot-after", "45",
                          "--test-touch", "--stats")
    host, host_result, actions = run_host(tmp_path, "--display", "test", "--fps", "30")
    code, result, log = finish_client(client, tmp_path)
    assert code == 0, log
    assert host.returncode == 0 and host_result["streamed"], host.stderr[-2000:]
    assert host_result["ended"] == "client_quit", "the client's exit must reach the host as a clean goodbye"
    assert host_result["link"] == "local", "the client tells the host which link the connection uses"
    assert int(result["rendered"]) >= 45 and result["size"] == "1280x800" and result["decoder"] == "CPU"
    assert result["queue"] == "0", "the decoder must hand back every frame immediately (no added delay)"

    width, height, pixel = read_bmp(shot)
    assert (width, height) == (1280, 800)
    # testsrc2 starts with vertical bars of the pure primaries; any wrong YUV matrix or range
    # (limited vs full) would shift these well beyond the tolerance.
    bars = {100: (255, 0, 0), 320: (0, 255, 0), 530: (255, 255, 0), 750: (0, 0, 255), 960: (255, 0, 255), 1170: (0, 255, 255)}
    for x, expected in bars.items():
        # testsrc2 moves shapes over the bars. A single pixel can be orange
        # on an otherwise cyan bar, depending on which frame SDL presents.
        samples = [pixel(x, y) for y in range(200, 441, 40)]
        assert sum(close_to(rgb, expected) for rgb in samples) >= 5, (x, samples, expected)
    # the statistics overlay darkens the top-left corner
    assert sum(pixel(30, 70)) < sum(pixel(30, 300)) - 100

    # the client's synthetic drag (25%,25%) -> (50%,50%) arrives as host pixel coordinates
    touches = [a for a in actions if a[0] == "touch"]
    down, intermediate = ["touch", "down", 0, 320, 200], ["touch", "move", 0, 512, 320]
    final, up = ["touch", "move", 0, 640, 400], ["touch", "up", 0, 640, 400]
    # The asynchronous writer may coalesce the two consecutive moves, but it
    # must preserve the final position and both edges of the drag in order.
    assert touches in ([down, intermediate, final, up], [down, final, up]), touches


def test_real_x11_screen_is_captured_and_mouse_and_keys_come_back(client_screen, tmp_path):
    needed = ("display", "convert", "xdotool", "xrandr")
    if any(shutil.which(tool) is None for tool in needed):
        pytest.skip("this test needs: " + ", ".join(needed))
    source = XServer(1280, 800)
    painter = None
    try:
        # Fill the source screen with one known colour: a borderless window showing a flat image.
        flat = tmp_path / "flat.png"
        subprocess.run(["convert", "-size", "1280x800", "xc:#3060C0", str(flat)], check=True)
        painter = subprocess.Popen(["display", "-display", source.display, "-geometry", "+0+0", str(flat)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        shot = tmp_path / "screen.bmp"
        client = start_client(client_screen.display, tmp_path, "--screenshot", str(shot), "--screenshot-after", "210")
        # While frames flow, move the pointer over the client's window, click and type.
        poke = subprocess.Popen(["sh", "-c", "sleep 4; xdotool mousemove 320 200 sleep 0.2 mousemove 640 400 "
                                 "sleep 0.2 click 1 sleep 0.2 key a"],
                                env=dict(os.environ, DISPLAY=client_screen.display))
        host, host_result, actions = run_host(tmp_path, "--fps", "30", display_env=source.display)
        poke.wait(timeout=30)
        code, result, log = finish_client(client, tmp_path)
    finally:
        if painter is not None:
            painter.terminate()
        source.close()
    assert host.returncode == 0 and host_result["streamed"], host.stderr[-2000:]
    assert host_result["pipeline"].startswith("X11")
    assert code == 0, log

    _w, _h, pixel = read_bmp(shot)
    # (the centre is avoided: the source screen's own mouse pointer rests there and is captured too)
    for x, y in ((200, 150), (1000, 200), (300, 650), (1100, 700)):
        assert close_to(pixel(x, y), (0x30, 0x60, 0xC0)), "captured screen colour at %s is %s" % ((x, y), pixel(x, y))

    moves = [a for a in actions if a[0] == "mouse_move"]
    assert moves, "no mouse movement reached the host: %s" % actions
    assert any(abs(a[1] - 640) <= 2 and abs(a[2] - 400) <= 2 for a in moves), moves
    assert ["mouse_button", 1, True] in actions and ["mouse_button", 1, False] in actions
    assert ["key", 4, True] in actions and ["key", 4, False] in actions  # USB usage 4 is the A key


def test_waiting_screen_and_menu_render(client_screen, tmp_path):
    shot = tmp_path / "menu.bmp"
    client = start_client(client_screen.display, tmp_path, "--screenshot", str(shot), "--test-menu")
    code, _result, log = finish_client(client, tmp_path)
    assert code == 0, log
    width, height, pixel = read_bmp(shot)
    assert (width, height) == (1280, 800)
    background, panel, button = pixel(40, 40), pixel(360, 400), pixel(640, 322)
    assert sum(background) < 60, "the area outside the menu should be dimmed, got %s" % (background,)
    assert sum(panel) > sum(background), "the menu panel should stand out from the dimmed background"
    # the accent of the interface: blue (36, 99, 221), much bluer than red or green
    assert button[2] > 150 and button[2] > button[0] + 60 and button[2] > button[1] + 60, \
        "the selected menu item should be highlighted in the accent colour, got %s" % (button,)


def test_usb_link_state_reaches_the_waiting_screen(client_screen, tmp_path):
    """The Deck's USB service publishes its state in a file; the client shows it and logs every change."""
    state = tmp_path / "usb-state"
    log = open(tmp_path / "client.log", "w")
    env = dict(os.environ, DISPLAY=client_screen.display, DECKDISPLAY_LANG="en", DECKDISPLAY_USB_STATE_FILE=str(state))
    proc = subprocess.Popen([CLIENT, "--windowed=1280x800", "--port", str(PORT), "--no-discovery", "--test-timeout", "60"],
                            env=env, stdout=subprocess.DEVNULL, stderr=log)

    def logged(text, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if text in (tmp_path / "client.log").read_text():
                return True
            time.sleep(0.2)
        return False

    try:
        assert logged("USB cable link: not set up"), "no state file: the service is not installed"
        for written, shown in (("ready", "ready"), ("connected", "connected to a PC"), ("host", "port is a USB host"),
                               ("failed", "the kernel did not start it"), ("no-controller", "no device-capable controller")):
            state.write_text("state=%s\naddress=10.77.77.2\n" % written)
            assert logged("USB cable link: " + shown), "state %r was not picked up" % written
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_client_recovers_after_bad_keyframe_and_unanswered_request(client_screen, tmp_path, ffmpeg_info):
    """Feed the shipping client a damaged first frame and ignore its first recovery request."""
    import socket
    from deckdisplay_host import protocol as P
    from deckdisplay_host.flv import FlvDemuxer, VideoConfig, VideoFrame

    flv = subprocess.check_output([ffmpeg_info.path, "-loglevel", "error", "-f", "lavfi", "-i",
                                   "color=c=red:size=320x200:rate=30", "-frames:v", "1", "-c:v",
                                   "libx264", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
                                   "-f", "flv", "pipe:1"], timeout=15)
    items = FlvDemuxer().feed(flv)
    cfg = next(i for i in items if isinstance(i, VideoConfig))
    picture = next(i for i in items if isinstance(i, VideoFrame) and i.keyframe)
    config = P.pack_video_config(320, 200, 30, 2000, cfg.extradata, "x264")
    shot = tmp_path / "recovered.bmp"
    proc = start_client(client_screen.display, tmp_path, "--screenshot", str(shot), "--screenshot-after", "2")
    reader = P.MessageReader()
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=5) as conn:
            conn.settimeout(0.25)
            conn.sendall(P.pack_message(P.MSG_HELLO, P.pack_kv({"proto": P.PROTO_VERSION, "role": "host"}))
                         + config + P.pack_video_frame(0, 0, 1, b"broken frame", True))
            requests = []

            def collect(seconds, count):
                end = time.monotonic() + seconds
                while time.monotonic() < end and len(requests) < count:
                    try:
                        data = conn.recv(4096)
                    except socket.timeout:
                        continue
                    assert data, (tmp_path / "client.log").read_text()
                    for kind, _, _payload in reader.feed(data):
                        if kind == P.MSG_REQUEST_IDR:
                            requests.append(time.monotonic())

            collect(5, 2)
            assert len(requests) == 2, (tmp_path / "client.log").read_text()
            assert requests[1] - requests[0] >= 1.3, "the client flooded the host with restart requests"
            conn.sendall(config + P.pack_video_frame(0, 0, 2, picture.data, True))
            collect(3.5, 3)
            assert len(requests) == 2, "recovery requests continued after a good frame"
            conn.sendall(P.pack_video_frame(1, 33, 3, picture.data, True))
            code, result, log = finish_client(proc, tmp_path)
            assert code == 0 and int(result["rendered"]) >= 2, log
            width, height, pixel = read_bmp(shot)
            r, g, b = pixel(width // 2, height // 2)
            assert r > 215 and g < 30 and b < 30
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_native_media_foundation_frames_reach_deck(client_screen, tmp_path):
    """Fixture from the Rust Windows helper: 12 solid red 320x200 BGRA frames."""
    import socket
    from pathlib import Path
    from deckdisplay_host import protocol as P
    from deckdisplay_host.native_video import NativeReader

    stream = Path(__file__).with_name("native-red.ddvideo").read_bytes()
    cfg, *frames = NativeReader().feed(stream)
    assert len(frames) == 12 and frames[0].keyframe
    shot = tmp_path / "native.bmp"
    proc = start_client(client_screen.display, tmp_path, "--screenshot", str(shot), "--screenshot-after", "5")
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=5) as conn:
            conn.sendall(P.pack_message(P.MSG_HELLO, P.pack_kv({"proto": P.PROTO_VERSION, "role": "host"}))
                         + P.pack_video_config(320, 200, 30, 2000, cfg.extradata, "Media Foundation"))
            for i, frame in enumerate(frames):
                if proc.poll() is not None:
                    break
                conn.sendall(P.pack_video_frame(i, i * 33, 1, frame.data, frame.keyframe))
                time.sleep(.08)
            code, result, log = finish_client(proc, tmp_path)
            assert code == 0 and result["queue"] == "0" and int(result["rendered"]) >= 5, log
            width, height, pixel = read_bmp(shot)
            r, g, b = pixel(width // 2, height // 2)
            assert r > 215 and g < 30 and b < 30, (r, g, b)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_busy_reply_preserves_the_active_stream_and_allows_reconnect(client_screen, tmp_path):
    """A competing protocol-v1 host must not displace a healthy stream or wait for its timeout."""
    import socket
    from pathlib import Path
    from deckdisplay_host import protocol as P
    from deckdisplay_host.native_video import NativeReader

    stream = Path(__file__).with_name("native-red.ddvideo").read_bytes()
    cfg, first_frame, *_ = NativeReader().feed(stream)
    assert first_frame.keyframe
    config = P.pack_video_config(320, 200, 30, 2000, cfg.extradata, "Media Foundation")
    log_path = tmp_path / "client.log"

    def connect():
        return socket.create_connection(("127.0.0.1", PORT), timeout=5)

    def greet(sock, name):
        sock.sendall(P.pack_message(P.MSG_HELLO, P.pack_kv({
            "proto": P.PROTO_VERSION, "role": "host", "name": name,
        })))

    def expect(sock, reader, kind, timeout=4):
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                data = sock.recv(4096)
            except socket.timeout:
                break
            assert data, f"client closed before message {kind}: {log_path.read_text()}"
            for actual, _, payload in reader.feed(data):
                if actual == kind:
                    return payload
                assert actual != P.MSG_BYE, f"unexpected BYE: {payload!r}"
        pytest.fail(f"client did not send message {kind} in {timeout}s: {log_path.read_text()}")

    def video_and_ping(sock, reader, seq):
        sock.sendall(P.pack_video_frame(seq, seq * 33, 1, first_frame.data, True)
                     + P.pack_ping(seq, 0, seq, 0))
        assert P.PONG.unpack(expect(sock, reader, P.MSG_PONG))[:3] == (seq, 0, seq)

    proc = start_client(client_screen.display, tmp_path, "--local-test")
    try:
        with connect() as active:
            greet(active, "First host")
            active_reader = P.MessageReader()
            assert P.parse_kv(expect(active, active_reader, P.MSG_HELLO))["role"] == "client"
            active.sendall(config)
            video_and_ping(active, active_reader, seq=1)

            with connect() as competing:
                greet(competing, "Competing host")
                # A healthy and recently active session stays in control; do not allow
                # this greeting to wait for the established session's idle timeout.
                assert expect(competing, P.MessageReader(), P.MSG_BYE, timeout=1.5) == b"busy"

            video_and_ping(active, active_reader, seq=2)
            active.shutdown(socket.SHUT_WR)
            active.settimeout(4)
            while active.recv(4096):
                pass

        with connect() as replacement:
            greet(replacement, "Replacement host")
            replacement_reader = P.MessageReader()
            assert P.parse_kv(expect(replacement, replacement_reader, P.MSG_HELLO))["role"] == "client"
            replacement.sendall(config)
            video_and_ping(replacement, replacement_reader, seq=3)

        log = log_path.read_text()
        assert "picture from First host" in log and "picture from Replacement host" in log, log
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
