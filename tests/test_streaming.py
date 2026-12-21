"""Streams a test pattern to the Python stand-in client and checks the whole protocol.

These run on every platform: the "display" is ffmpeg's built-in test pattern, so no real
screen or GPU is needed.
"""
import threading
import time

import pytest

from deckdisplay_host import discovery
from deckdisplay_host import protocol as P
from deckdisplay_host.discovery import Device
from deckdisplay_host.displays import test_display as make_test_display
from deckdisplay_host.inputs import RecordingInjector
from deckdisplay_host.service import HostService
from deckdisplay_host.session import SessionConfig, StreamSession
from deckdisplay_host.settings import Settings
from fake_client import FakeClient


class Events:
    """Collects the events a session or service emits."""

    def __init__(self):
        self.items = []
        self._cond = threading.Condition()

    def __call__(self, name, data):
        with self._cond:
            self.items.append((name, data))
            self._cond.notify_all()

    def names(self):
        with self._cond:
            return [name for name, _ in self.items]

    def last(self, name):
        with self._cond:
            for item_name, data in reversed(self.items):
                if item_name == name:
                    return data
        return None

    def wait(self, name, timeout=30.0, count=1, **fields):
        deadline = time.monotonic() + timeout
        with self._cond:
            while sum(1 for n, data in self.items if n == name
                      and all(data.get(key) == value for key, value in fields.items())) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
        return True


class SessionRunner:
    """Runs a StreamSession on a thread so the test can poke at it."""

    def __init__(self, client, ffmpeg_info, config=None, display=None):
        self.events = Events()
        self.injectors = []
        self.display = display or make_test_display(640, 360, 30)
        self.session = StreamSession("127.0.0.1", client.port, config or SessionConfig(bitrate=4_000_000),
                                     ffmpeg_info, lambda: self.display, [], self._make_injector, self.events)
        self.reason = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _make_injector(self, touch_mode, allow_input):
        injector = RecordingInjector(touch_mode, allow_input)
        self.injectors.append(injector)
        return injector

    def _run(self):
        self.reason = self.session.run()

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.session.stop()
        self._thread.join(timeout=15)

    def join(self, timeout=20.0):
        self._thread.join(timeout)
        return self.reason


def test_video_reaches_the_client_and_decodes(ffmpeg_info, tmp_path):
    with FakeClient(width=1280, height=800, refresh=30) as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(40), "no video arrived: %s" % run.events.names()
        assert run.events.wait("streaming")
        streaming = run.events.last("streaming")
        assert (streaming["width"], streaming["height"], streaming["fps"]) == (640, 360, 30)

        assert client.host_hello["proto"] == str(P.PROTO_VERSION) and client.host_hello["role"] == "host"
        config = client.configs[0]
        assert (config["codec"], config["width"], config["height"], config["fps"]) == (P.CODEC_H264, 640, 360, 30)
        assert config["encoder"] == "x264" and config["extradata"].startswith(b"\x00\x00\x00\x01")
        assert config["first_frame"] == 0, "the stream configuration must precede the first frame"

        keyframe, index, _pts, host_us, _size = client.frames[0]
        assert keyframe and index == 0 and host_us > 0
        assert [f[1] for f in client.frames[:40]] == list(range(40)), "frames must arrive in order, none missing"
        assert sum(1 for f in client.frames[:40] if f[0]) == 1, "only the first frame should be a keyframe"

        # timing: the encoder runs at 30 fps and every frame is forwarded as it is produced
        span = (client.frames[39][3] - client.frames[9][3]) / 1e6
        assert 0.8 < span < 1.3, "30 frames took %.2f s on the host clock" % span

        run.session.stop()
        assert run.join() == "stopped"
        assert client.wait_for(lambda: "stopped" in client.byes, 5), "the host must say goodbye when it stops"

        frames, width, height = client.decode_check(ffmpeg_info.path, str(tmp_path / "received.h264"))
        assert (width, height) == (640, 360)
        assert frames == len(client.frames), "every forwarded frame must be decodable"


def test_input_events_are_mapped_onto_the_display(ffmpeg_info):
    display = make_test_display(640, 360, 30)
    display.x, display.y = 1920, -200  # a monitor to the right of and above the primary one
    with FakeClient() as client, SessionRunner(client, ffmpeg_info, display=display) as run:
        assert client.wait_frames(3)
        client.send_input([P.InputEvent(P.IN_TOUCH_DOWN, 0, 30000, 0, 0),
                           P.InputEvent(P.IN_TOUCH_MOVE, 0, 30000, 65535, 65535),
                           P.InputEvent(P.IN_TOUCH_UP, 0, 0, 65535, 65535)])
        client.send_input([P.InputEvent(P.IN_MOUSE_ABS, 0, 0, 32768, 32768), P.InputEvent(P.IN_MOUSE_BUTTON, 3, 1, 0, 0),
                           P.InputEvent(P.IN_MOUSE_BUTTON, 3, 0, 0, 0), P.InputEvent(P.IN_KEY, 0, 1, 0x2C, 0),
                           P.InputEvent(P.IN_KEY, 0, 0, 0x2C, 0)])
        injector = run.injectors[-1]
        deadline = time.monotonic() + 5
        while len(injector.actions) < 8 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert injector.actions == [
            ("touch", "down", 0, 1920, -200), ("touch", "move", 0, 1920 + 639, -200 + 359),
            ("touch", "up", 0, 1920 + 639, -200 + 359),
            ("mouse_move", 1920 + 320, -200 + 180), ("mouse_button", 3, True), ("mouse_button", 3, False),
            ("key", 0x2C, True), ("key", 0x2C, False)]


def test_ping_reports_round_trip_and_clock_offset(ffmpeg_info):
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_for(lambda: len(client.pings) >= 3, 10)
        seq, rtt_us, offset_us = client.pings[-1]
        assert seq >= 3
        assert 0 < rtt_us < 200_000, "loopback round trip should be well under 200 ms (got %d us)" % rtt_us
        # both ends use the same clock in this test, so the estimated offset must be tiny
        assert abs(offset_us) < 100_000
        assert run.events.wait("stats", 5)
        assert run.events.last("stats")["rtt_ms"] < 200


def test_keyframe_request_restarts_the_stream(ffmpeg_info):
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(1)  # A damaged first keyframe needs immediate recovery.
        assert run.events.wait("streaming", 5)
        before = len(client.configs)
        client.send(P.MSG_REQUEST_IDR)
        assert client.wait_for(lambda: len(client.configs) > before, 20), "no new stream after the keyframe request"
        first = client.configs[-1]["first_frame"]
        assert client.wait_for(lambda: len(client.frames) > first + 5, 20)
        assert client.frames[first][0], "the restarted stream must begin with a keyframe"
        assert client.frames[first][1] == 0, "frame numbering restarts with the stream"
        assert any(s.get("state") == "starting" for s in client.statuses)
        assert run.events.wait("streaming", 5, count=2)
        assert client.connections == 1


def test_client_goodbyes_end_the_session_with_the_right_reason(ffmpeg_info):
    for text, reason in (("quit", "client_quit"), ("user", "client_disconnect")):
        with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
            assert client.wait_frames(3)
            client.bye(text)
            assert run.join() == reason


def test_busy_and_wrong_version_clients(ffmpeg_info):
    with FakeClient(busy=True) as client, SessionRunner(client, ffmpeg_info) as run:
        assert run.join() == "busy"
    with FakeClient(proto=99) as client, SessionRunner(client, ffmpeg_info) as run:
        assert run.join() == "protocol"
        assert client.wait_for(lambda: "protocol" in client.byes, 5), "the host should say why it hangs up"
        assert not client.frames


def test_connection_refused_and_dead_client(ffmpeg_info):
    with FakeClient() as client:
        port = client.port
    events = Events()
    session = StreamSession("127.0.0.1", port, SessionConfig(), ffmpeg_info, lambda: make_test_display(), [],
                            RecordingInjector, events)
    assert session.run() == "connect_failed"
    assert events.last("ended")["reason"] == "connect_failed"

    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(3)
        client._conn.close()  # the client vanishes without a word
        assert run.join() == "lost"


def test_scaling_to_a_smaller_client(ffmpeg_info, tmp_path):
    display = make_test_display(1920, 1080, 30)
    with FakeClient(width=1280, height=800) as client, SessionRunner(client, ffmpeg_info, display=display) as run:
        assert client.wait_frames(5)
        assert (client.configs[0]["width"], client.configs[0]["height"]) == (1280, 720)
        run.session.stop()
        run.join()
        _frames, width, height = client.decode_check(ffmpeg_info.path, str(tmp_path / "scaled.h264"))
        assert (width, height) == (1280, 720)


def test_settings_change_restarts_with_new_parameters(ffmpeg_info):
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(5)
        run.session.update_config(SessionConfig(bitrate=2_000_000, fps=15, touch_mode="off", allow_input=False))
        assert client.wait_for(lambda: len(client.configs) >= 2, 20)
        assert client.configs[-1]["fps"] == 15 and client.configs[-1]["kbps"] == 2000
        client.send_input([P.InputEvent(P.IN_TOUCH_DOWN, 0, 0, 0, 0), P.InputEvent(P.IN_KEY, 0, 1, 4, 0)])
        time.sleep(0.5)
        assert run.injectors[-1].actions == [], "input is disabled in the new settings"
        assert ("release_all",) in run.injectors[0].actions, "the old injector must let go of everything"


def test_broken_pipeline_falls_back_to_the_next_one(ffmpeg_info, monkeypatch):
    """A capture method that cannot start must not stop the stream: the next candidate is used."""
    from deckdisplay_host import encoder as enc
    from deckdisplay_host import session as session_module

    real_build = enc.build_pipelines

    def with_a_broken_first_candidate(display, params, info, vendors=()):
        good = real_build(display, params, info, vendors)
        bad_args = [a.replace("testsrc2", "no_such_source_filter") for a in good[0].args]
        bad = enc.Pipeline("ddagrab", "libx264", False, bad_args, good[0].width, good[0].height, good[0].fps, good[0].bitrate)
        return [bad] + good

    monkeypatch.setattr(session_module, "build_pipelines", with_a_broken_first_candidate)
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(5), run.events.names()
        failed = run.events.last("pipeline_failed")
        assert failed is not None and failed["pipeline"].startswith("Desktop Duplication")
        assert run.events.last("streaming")["pipeline"].startswith("test pattern")


def _service(tmp_path, events, **settings):
    s = Settings(str(tmp_path / "settings.json"))
    for key, value in {"bitrate_mbps": 4, **settings}.items():
        s.set(key, value)
    service = HostService(s, events, RecordingInjector)
    service.display_override = make_test_display(640, 360, 30)
    return service


def test_service_finds_the_client_and_connects_by_itself(ffmpeg_info, tmp_path):
    events = Events()
    with FakeClient() as client:
        service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_frames(5, 40), "auto-connect did not happen: %s" % events.names()
            assert client.probes >= 1
            # The encoder reader can deliver video before the supervisor emits
            # the streaming state; wait for the state independently.
            assert events.wait("streaming"), events.names()
            assert service.state == "streaming"
            assert [d.instance for d in service.devices()] == [client.instance]
            assert service.settings["last_address"] == "127.0.0.1:%d" % client.port

            # Stop means stop: no reconnect until Start is pressed again
            service.request_stop()
            assert events.wait("ended")
            assert client.wait_for(lambda: client._conn is None, 5)
            time.sleep(3.0)
            assert client.connections == 1 and service.state == "idle"

            service.request_start()
            assert client.wait_for(lambda: client.connections == 2, 20)
        finally:
            service.shutdown()


def test_service_respects_a_disconnect_chosen_on_the_deck(ffmpeg_info, tmp_path):
    events = Events()
    with FakeClient() as client:
        service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_frames(3, 40)
            client.bye("user")
            assert events.wait("ended")
            time.sleep(4.0)
            assert client.connections == 1, "the host reconnected although the Deck user disconnected"
            service.request_start()
            assert client.wait_for(lambda: client.connections == 2, 20)
        finally:
            service.shutdown()


def test_service_reconnects_after_a_lost_link(ffmpeg_info, tmp_path):
    events = Events()
    with FakeClient() as client:
        service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_frames(3, 40)
            client._conn.close()
            assert client.wait_for(lambda: client.connections == 2, 30), "no automatic reconnect: %s" % events.names()
        finally:
            service.shutdown()


def test_service_without_auto_connect_waits_for_start(ffmpeg_info, tmp_path):
    events = Events()
    with FakeClient() as client:
        service = _service(tmp_path, events, auto_connect=False, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_for(lambda: client.probes >= 2, 15), "the device list should still be kept fresh"
            assert client.connections == 0
            service.request_start("127.0.0.1:%d" % client.port)
            assert client.wait_frames(3, 40)
        finally:
            service.shutdown()


def test_service_moves_the_stream_onto_the_usb_cable(ffmpeg_info, tmp_path, monkeypatch):
    """The Deck is on Wi-Fi and gets plugged in: the same client now also answers on the cable."""
    monkeypatch.setattr(discovery, "USB_LINK_ADDRESS", "127.0.0.2")
    events = Events()
    with FakeClient(bind="0.0.0.0") as client:
        service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_frames(3, 40)
            assert client.reached_at == ["127.0.0.1"]

            def answer(address):   # what the scanner hears when this client answers from `address`
                service._scanner._merge([Device(address=address, port=client.port, instance=client.instance,
                                                state="busy", last_seen=time.monotonic())])

            answer("127.0.0.2")
            assert client.wait_for(lambda: client.connections == 2, 20), "the stream stayed on the network"
            assert client.reached_at[-1] == "127.0.0.2"
            assert client.wait_frames(len(client.frames) + 3, 40), "no picture after moving to the cable"

            answer("127.0.0.1")   # it still answers over Wi-Fi too: that must not pull the stream back
            time.sleep(3.0)
            assert client.connections == 2 and service.state == "streaming"
            assert [d.address for d in service.devices()] == ["127.0.0.2"]
        finally:
            service.shutdown()


class Cable:
    """Makes the stand-in client answer on the cable's address too, as a plugged-in Deck does."""

    def __init__(self, service, client, address="127.0.0.2"):
        self._service, self._client, self._address = service, client, address
        self._plugged = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            if self._plugged.is_set():
                self._service._scanner._merge([Device(address=self._address, port=self._client.port,
                                                      instance=self._client.instance, name=self._client.name,
                                                      state="idle", last_seen=time.monotonic())])
            self._stop.wait(0.4)

    def plug(self):
        self._plugged.set()

    def unplug(self):
        """The cable is pulled: the address goes quiet and whatever ran over it breaks."""
        self._plugged.clear()
        with self._service._scanner._lock:
            answers = self._service._scanner._seen.get(self._client.instance, {})
            if self._address in answers:
                answers[self._address].last_seen -= 60
        if self._client.reached_at and self._client.reached_at[-1] == self._address and self._client._conn is not None:
            self._client._conn.close()

    def close(self):
        self._stop.set()
        self._thread.join(timeout=3)


def _cabled_service(tmp_path, monkeypatch, events, client, **settings):
    monkeypatch.setattr(discovery, "USB_LINK_ADDRESS", "127.0.0.2")
    service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port, **settings)
    return service, Cable(service, client)


def test_cable_only_mode_waits_for_the_cable(ffmpeg_info, tmp_path, monkeypatch):
    events = Events()
    with FakeClient(bind="0.0.0.0") as client:
        service, cable = _cabled_service(tmp_path, monkeypatch, events, client, link_mode="usb")
        service.start()
        try:
            assert client.wait_for(lambda: client.probes >= 2, 20)
            time.sleep(3.0)
            assert client.connections == 0, "the Deck is on the network only: cable-only mode must not use that"
            assert service.state == "searching" and [d.address for d in service.devices()] == ["127.0.0.1"]

            cable.plug()
            assert client.wait_frames(3, 40), "plugging the cable in did not start the stream: %s" % events.names()
            assert client.reached_at == ["127.0.0.2"]
            # The encoder thread can send frames before the service publishes its state.
            assert events.wait("state", timeout=5.0, state="streaming", link="usb"), events.names()

            cable.unplug()                                # the stream breaks; the network must not take over
            assert client.wait_for(lambda: client._conn is None, 20)
            time.sleep(6.0)
            assert client.connections == 1, "cable-only mode fell back to the network"
            cable.plug()
            assert client.wait_for(lambda: client.connections == 2, 30) and client.reached_at[-1] == "127.0.0.2"
        finally:
            cable.close()
            service.shutdown()


def test_network_only_mode_ignores_the_cable(ffmpeg_info, tmp_path, monkeypatch):
    events = Events()
    with FakeClient(bind="0.0.0.0") as client:
        service, cable = _cabled_service(tmp_path, monkeypatch, events, client, link_mode="network")
        cable.plug()
        service.start()
        try:
            assert client.wait_frames(3, 40)
            time.sleep(3.0)
            assert client.reached_at == ["127.0.0.1"], "network-only mode used the cable"
            assert events.last("state")["link"] in ("network", "local")
            device, = service.devices()
            assert device.on_cable and device.on_network, "the window still shows that the cable is there"
        finally:
            cable.close()
            service.shutdown()


def test_changing_the_link_mode_moves_a_running_stream(ffmpeg_info, tmp_path, monkeypatch):
    events = Events()
    with FakeClient(bind="0.0.0.0") as client:
        service, cable = _cabled_service(tmp_path, monkeypatch, events, client)
        cable.plug()
        service.start()
        try:
            assert client.wait_frames(3, 40)
            assert client.reached_at == ["127.0.0.2"], "automatic mode takes the cable when it is there"

            service.settings.set("link_mode", "network")
            service.settings_changed(restart_stream=False)
            assert client.wait_for(lambda: client.connections == 2, 30), "the stream was not moved to the network"
            assert client.reached_at[-1] == "127.0.0.1"
            assert client.wait_frames(len(client.frames) + 3, 40)

            service.settings.set("link_mode", "usb")
            service.settings_changed(restart_stream=False)
            assert client.wait_for(lambda: client.connections == 3, 30), "the stream was not moved to the cable"
            assert client.reached_at[-1] == "127.0.0.2"

            service.settings.set("link_mode", "auto")     # nothing to do: the cable is the best link anyway
            service.settings_changed(restart_stream=False)
            time.sleep(3.0)
            assert client.connections == 3
        finally:
            cable.close()
            service.shutdown()


def test_an_address_typed_by_the_user_overrides_the_link_mode(ffmpeg_info, tmp_path, monkeypatch):
    events = Events()
    with FakeClient(bind="0.0.0.0") as client:
        service, cable = _cabled_service(tmp_path, monkeypatch, events, client, link_mode="usb", auto_connect=False)
        service.start()
        try:
            service.request_start("127.0.0.1:%d" % client.port)
            assert client.wait_frames(3, 40)
            time.sleep(3.0)
            assert client.connections == 1 and client.reached_at == ["127.0.0.1"], "an explicit address is respected"
        finally:
            cable.close()
            service.shutdown()


def test_an_encoder_that_keeps_growing_is_replaced_and_the_stream_goes_on(ffmpeg_info, tmp_path, monkeypatch):
    """The guard of the flight recorder: an ffmpeg far beyond its normal size is restarted, not left to eat the machine."""
    monkeypatch.setenv("DECKDISPLAY_RESOURCE_INTERVAL", "0.5")
    events = Events()
    with FakeClient() as client:
        service = _service(tmp_path, events, manual_address="127.0.0.1:%d" % client.udp_port)
        service.start()
        try:
            assert client.wait_frames(10, 40), "no stream: %s" % events.names()
            assert service.monitor.last.get("encoder", {}).get("memory", 0) > 1024 * 1024, \
                "the recorder measures the ffmpeg that is running"
            assert not [d for name, d in events.items if name == "log" and "restarted" in d["text"]]
            pid, before = service.session.encoder_pid, len(client.configs)

            service.monitor.encoder_memory_limit = 1024 * 1024       # pretend one megabyte were already too much
            assert client.wait_for(lambda: len(client.configs) > before, 20), "the encoder was not replaced"
            service.monitor.encoder_memory_limit = 2 ** 40
            first = client.configs[-1]["first_frame"]
            assert client.wait_for(lambda: len(client.frames) > first + 10, 20), "the stream did not go on"
            assert client.frames[first][0], "the new encoder starts with a keyframe"
            assert service.session.encoder_pid not in (None, pid), "a new ffmpeg process took over"
            warnings = [d["text"] for name, d in events.items if name == "log" and d["level"] == "warn"]
            assert any("restarted" in text and "of memory" in text for text in warnings), warnings
            assert client.connections == 1, "the connection to the client stays up through the restart"
        finally:
            service.shutdown()
        assert service.monitor._thread is not None and not service.monitor._thread.is_alive()


def test_stalled_gdi_restarts_without_reconnecting(ffmpeg_info, monkeypatch):
    from deckdisplay_host import session as module
    from deckdisplay_host.encoder import EncoderProcess

    class StuckOnce(EncoderProcess):
        starts = 0

        def start(self):
            type(self).starts += 1
            if self.starts == 1:
                self.pipeline.capture = "gdigrab"
                self.frames = 1
            else:
                super().start()

        @property
        def alive(self):
            return self.starts == 1 or super().alive

    monkeypatch.setattr(module, "EncoderProcess", StuckOnce)
    monkeypatch.setattr(module, "GDI_STALL_TIMEOUT", 0.3)
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(5, 15), run.events.names()
        assert run.events.names().count("capture_restart") == 1
        assert run.events.names().count("connected") == 1


@pytest.mark.parametrize("initial_frames", [0, 1])
def test_first_virtual_gdi_stall_stops_without_reopening_capture(ffmpeg_info, monkeypatch, initial_frames):
    from deckdisplay_host import session as module
    from deckdisplay_host.encoder import EncoderProcess

    class Stuck(EncoderProcess):
        def start(self):
            self.pipeline.capture = "gdigrab"
            self.frames = initial_frames

        @property
        def alive(self):
            return True

    monkeypatch.setattr(module, "EncoderProcess", Stuck)
    monkeypatch.setattr(module, "FIRST_FRAME_TIMEOUT", 0.1)
    monkeypatch.setattr(module, "GDI_STALL_TIMEOUT", 0.1)
    screen = make_test_display()
    screen.virtual = True
    with FakeClient() as client, SessionRunner(client, ffmpeg_info, display=screen) as run:
        assert run.join(3) == "capture_stalled"
        assert run.events.last("virtual_capture_stalled")["gdi"] is True
        assert run.events.names().index("virtual_capture_stalled") < run.events.names().index("ended")
        assert run.events.names().count("starting") == 1


def test_recovery_never_reopens_a_failed_virtual_pipeline(ffmpeg_info, monkeypatch):
    from deckdisplay_host import session as module
    monkeypatch.setattr(module, "build_pipelines", lambda *args: [])
    screen = make_test_display()
    screen.virtual = True
    cfg = SessionConfig(avoid_virtual_gdi=True)
    with FakeClient() as client, SessionRunner(client, ffmpeg_info, config=cfg, display=screen) as run:
        assert run.join(3) == "capture_stalled"
        assert run.events.names().count("virtual_capture_stalled") == 1
        assert "starting" not in run.events.names()


def test_failed_virtual_reader_does_not_restart(ffmpeg_info, monkeypatch):
    from deckdisplay_host import session as module
    from deckdisplay_host.encoder import EncoderProcess

    class Failed(EncoderProcess):
        def start(self):
            self.pipeline.capture = "gdigrab"

        @property
        def capture_returncode(self):
            return 1

    monkeypatch.setattr(module, "EncoderProcess", Failed)
    screen = make_test_display()
    screen.virtual = True
    with FakeClient() as client, SessionRunner(client, ffmpeg_info, display=screen) as run:
        assert run.join(2) == "capture_stalled"
        assert run.events.names().count("starting") == 1


def test_virtual_gdi_only_enumerates_on_request(ffmpeg_info, monkeypatch):
    from deckdisplay_host import session as module
    from deckdisplay_host.encoder import EncoderProcess

    class Running(EncoderProcess):
        def start(self):
            self.pipeline.capture = "gdigrab"
            self.pipeline.gdi = object()
            self.frames = 1

        @property
        def alive(self):
            return True

    monkeypatch.setattr(module, "EncoderProcess", Running)
    screen = make_test_display()
    screen.virtual = True
    queries = []
    with FakeClient() as client:
        run = SessionRunner(client, ffmpeg_info, display=screen)
        run.session._get_display = lambda: queries.append(1) or screen
        with run:
            assert run.events.wait("streaming", 2)
            time.sleep(2.4)
            assert len(queries) == 1
            run.session.request_display_check()
            time.sleep(0.5)
            assert len(queries) == 2


def test_blocked_supervisor_stops_encoder_while_gui_responds(ffmpeg_info, tmp_path, monkeypatch):
    from deckdisplay_host import parsecvdd as pv
    from test_units import _FakeDriver

    settings = Settings(str(tmp_path / "s.json"))
    settings.set("auto_connect", False)
    events = Events()
    svc = HostService(settings, events, RecordingInjector)
    svc._scanner.paused = True
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.make_virtual_display = lambda: vd
    svc.virtual_display_available = lambda: True
    screen = make_test_display()
    screen.virtual = True
    blocked, resume = threading.Event(), threading.Event()

    def displays(refresh=False):
        if svc.state == "streaming":
            blocked.set()
            resume.wait(12)
        return [screen] if vd.plugged else []

    monkeypatch.setattr(svc, "displays", displays)
    monkeypatch.setattr(svc, "_init_ffmpeg", lambda: setattr(svc, "ffmpeg", ffmpeg_info))
    with FakeClient() as client:
        svc.start()
        try:
            svc.request_start("127.0.0.1:%s" % client.port)
            assert client.wait_frames(5, 6)
            assert blocked.wait(5)
            svc.ui_heartbeat = time.monotonic()
            svc.session.supervisor_tick = time.monotonic() - 15
            assert events.wait("capture_stalled", 2)
            assert not svc.wants_stream
            encoder = svc.session._encoder
            deadline = time.monotonic() + 2
            while (encoder.returncode is None or vd.plugged) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert encoder.returncode is not None
            assert not vd.plugged
        finally:
            resume.set()
            svc.shutdown()


@pytest.mark.parametrize("reply", [{"busy": True}, {"proto": 99}])
def test_rejected_handshake_never_opens_driver(ffmpeg_info, tmp_path, reply):
    events = Events()
    service = _service(tmp_path, events, auto_connect=False)
    service._scanner.paused = True
    attempts = []
    service._plug_virtual_display = lambda: attempts.append(True)
    with FakeClient(**reply) as client:
        service.start()
        try:
            service.request_start("127.0.0.1:%s" % client.port)
            assert events.wait("ended", 10)
            assert not attempts and not client.frames
        finally:
            service.shutdown()


def test_slow_monitor_start_keeps_client_alive_before_video(ffmpeg_info, tmp_path):
    events = Events()
    service = _service(tmp_path, events, auto_connect=False)
    service._scanner.paused = True
    started, release = threading.Event(), threading.Event()

    def prepare():
        started.set()
        release.wait(10)

    service._plug_virtual_display = prepare
    with FakeClient() as client:
        service.start()
        try:
            service.request_start("127.0.0.1:%s" % client.port)
            assert started.wait(10)
            assert client.host_hello and events.last("connected")
            assert client.wait_for(lambda: len(client.pings) >= 2, 5)
            assert not client.frames
            release.set()
            assert client.wait_frames(5, 10)
        finally:
            release.set()
            service.shutdown()


def test_encoder_restart_releases_held_input_before_new_picture(ffmpeg_info):
    with FakeClient() as client, SessionRunner(client, ffmpeg_info) as run:
        assert client.wait_frames(5)
        held = [P.InputEvent(P.IN_KEY, 0, 1, 0x2C, 0),
                P.InputEvent(P.IN_MOUSE_BUTTON, 1, 1, 0, 0),
                P.InputEvent(P.IN_TOUCH_DOWN, 0, 5000, 300, 400)]
        client.send_input(held)
        actions = run.injectors[-1].actions
        assert client.wait_for(lambda: len(actions) == 3, 5)
        run.session.restart_encoder()
        assert client.wait_for(lambda: len(client.configs) == 2, 10)
        assert actions[3:] == [("release_all",)]
        assert client.wait_for(lambda: len(client.frames) >= client.configs[-1]["first_frame"] + 3, 5)
        client.send_input(held[:1])
        assert client.wait_for(lambda: len(actions) == 5, 5)
        assert actions[-1] == ("key", 0x2C, True)

@pytest.mark.parametrize("when", ["before_add", "before_mode"])
def test_deck_leaving_during_setup_cancels_monitor_changes(ffmpeg_info, tmp_path, monkeypatch, when):
    from deckdisplay_host import parsecvdd as pv, service
    from test_units import _FakeDriver, _windows_display

    events = Events()
    svc = HostService(Settings(str(tmp_path / "s.json")), events, RecordingInjector)
    svc._scanner.paused = True
    driver = _FakeDriver()
    vd = pv.VirtualDisplay(driver.open, driver.ioctl, driver.close)
    svc.virtual_display_available = lambda: True
    svc.make_virtual_display = lambda: vd
    entered, resume = threading.Event(), threading.Event()
    changes = []

    def screens(*, include_dxgi=True):
        if vd.plugged == (when == "before_mode"):
            entered.set()
            resume.wait(6)
        return [_windows_display(virtual=True, width=1920, height=1080)] if vd.plugged else []

    monkeypatch.setattr(service, "list_displays", screens)
    monkeypatch.setattr(svc, "_init_ffmpeg", lambda: setattr(svc, "ffmpeg", ffmpeg_info))
    monkeypatch.setattr(svc, "_set_mode", lambda *args: changes.append(args))
    with FakeClient() as client:
        svc.start()
        try:
            svc.request_start("127.0.0.1:%s" % client.port)
            assert entered.wait(5)
            client.bye("disconnect")
            assert client.wait_for(lambda: svc.session is not None and svc.session.stopping, 2)
            resume.set()
            assert events.wait("ended", 3)
            assert not changes and not client.frames and not vd.plugged
            assert driver.opened == driver.closed == (1 if when == "before_mode" else 0)
            assert not Settings(svc.settings.path)["virtual_session_open"]
        finally:
            resume.set()
            svc.shutdown()


def test_first_recovery_request_is_immediate_and_repeats_are_limited(monkeypatch):
    from deckdisplay_host import session as module
    session = StreamSession("127.0.0.1", 1, SessionConfig(), None, lambda: None, [], RecordingInjector, Events())
    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    session._encoder_started = now[0]
    session._handle(P.MSG_REQUEST_IDR, b"")
    assert session._restart is None
    session._frame_index = 1
    session._handle(P.MSG_REQUEST_IDR, b"")
    assert session._restart == "keyframe"
    session._restart = None
    now[0] += 0.1
    session._handle(P.MSG_REQUEST_IDR, b"")
    assert session._restart is None
    now[0] += 1.5
    session._handle(P.MSG_REQUEST_IDR, b"")
    assert session._restart == "keyframe"


def test_latency_spike_is_reported_without_moving_the_clock(monkeypatch):
    from deckdisplay_host import session as module
    session = StreamSession("127.0.0.1", 1, SessionConfig(), None, lambda: None, [], RecordingInjector, Events())
    monkeypatch.setattr(module, "clock_us", lambda: 1_000_000)
    session._handle(P.MSG_PONG, P.PONG.pack(1, 0, 999_000, 999_750))
    assert session._offset_us == 250
    session._handle(P.MSG_PONG, P.PONG.pack(2, 0, 920_000, 990_000))
    assert session._rtt_us == 80_000
    assert session._offset_us == 250



def test_service_stop_cancels_pending_client_greeting(tmp_path, monkeypatch):
    """Stop can be pressed while a client accepts TCP but hasn't sent HELLO."""
    import socket
    from deckdisplay_host import session as session_module

    monkeypatch.setattr(session_module, "HELLO_TIMEOUT", 60.0)
    events = Events()
    service = _service(tmp_path, events, auto_connect=False, virtual_display=False)
    monkeypatch.setattr(service, "_init_ffmpeg", lambda: setattr(service, "ffmpeg", object()))
    for component, methods in ((service._scanner, ("start", "scan_now", "stop")),
                               (service.monitor, ("start", "snapshot_now", "stop"))):
        for method in methods:
            monkeypatch.setattr(component, method, lambda: None)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(4.0)
        service.start()
        try:
            service.request_start("127.0.0.1:%s" % listener.getsockname()[1])
            peer, _address = listener.accept()
            with peer:
                peer.settimeout(2.0)
                reader = P.MessageReader()
                greeting = []
                while not greeting:
                    chunk = peer.recv(4096)
                    assert chunk, "host disconnected before sending HELLO"
                    greeting.extend(reader.feed(chunk))
                assert greeting[0][0] == P.MSG_HELLO
                service.request_stop()
                assert events.wait("ended", timeout=1.5), "Stop waited for the pending HELLO timeout"
                assert events.last("ended")["reason"] == "stopped"
                assert "connected" not in events.names()
                assert peer.recv(4096) == b""
        finally:
            service.shutdown()



@pytest.mark.parametrize("cancel", ["request_stop", "shutdown"])
def test_service_cancels_connection_before_session_is_published(tmp_path, monkeypatch, cancel):
    """Stop/Exit can race between choosing a Deck and publishing its session."""
    from deckdisplay_host import service as service_module

    events = Events()
    service = _service(tmp_path, events, auto_connect=False, virtual_display=False)
    monkeypatch.setattr(service, "_init_ffmpeg", lambda: setattr(service, "ffmpeg", object()))
    monkeypatch.setattr(service, "_unplug_virtual_display", lambda: None)
    for component, methods in ((service._scanner, ("scan_now", "stop")), (service.monitor, ("stop",))):
        for method in methods:
            monkeypatch.setattr(component, method, lambda: None)
    service.request_start("127.0.0.1:12345")

    class UnpublishedSession:
        def __init__(self, *args, **kwargs):
            # The GUI processed the cancellation just before _run hands the
            # newly constructed session to self.session.
            getattr(service, cancel)()

        def run(self):
            pytest.fail("A connection started after cancellation")

    def idle_wait(timeout):
        service._shutdown.set()
        return True

    monkeypatch.setattr(service_module, "StreamSession", UnpublishedSession)
    monkeypatch.setattr(service._wake, "wait", idle_wait)
    service._run()
    assert service.session is None
    assert "connecting" not in [data.get("state") for name, data in events.items if name == "state"]



@pytest.mark.parametrize("stop_first", [False, True])
def test_latest_manual_address_supersedes_unpublished_connection(tmp_path, monkeypatch, stop_first):
    from deckdisplay_host import service as service_module

    events = Events()
    service = _service(tmp_path, events, auto_connect=False, virtual_display=False)
    monkeypatch.setattr(service, "_init_ffmpeg", lambda: setattr(service, "ffmpeg", object()))
    monkeypatch.setattr(service._scanner, "scan_now", lambda: None)
    monkeypatch.setattr(service.monitor, "snapshot_now", lambda: None)
    service.request_start("127.0.0.1:12341")
    connections = []

    class PlannedSession:
        client = None

        def __init__(self, _address, port, *_args, **_kwargs):
            self.port = port
            if port == 12341:
                if stop_first:
                    service.request_stop()
                service.request_start("127.0.0.1:12342")

        def run(self):
            connections.append((self.port, service._manual_session))
            if self.port == 12342:
                service._shutdown.set()
            return "stopped"

    def idle_wait(_timeout):
        service._shutdown.set()
        return True

    monkeypatch.setattr(service_module, "StreamSession", PlannedSession)
    monkeypatch.setattr(service._wake, "wait", idle_wait)
    service._run()
    assert connections == [(12342, True)], "a stale destination must not be contacted"


@pytest.mark.parametrize("already_pending", [False, True])
def test_usb_handoff_cannot_overwrite_a_manual_address(tmp_path, monkeypatch, already_pending):
    from types import SimpleNamespace

    service = _service(tmp_path, Events())
    monkeypatch.setattr(service._scanner, "scan_now", lambda: None)
    stopped = []
    service.session = SimpleNamespace(address="192.0.2.3", client=SimpleNamespace(instance="A"),
                                      stop=stopped.append)
    address = "127.0.0.1:12342"

    def devices(_mode):
        if not already_pending:
            service.request_start(address)
        return [Device(address=discovery.USB_LINK_ADDRESS, port=12341, instance="A")]

    monkeypatch.setattr(service._scanner, "devices", devices)
    if already_pending:
        service.request_start(address)
    service._follow_link_mode()
    assert service._direct == ("127.0.0.1", 12342)
    assert service._direct_by_user
    assert not stopped, "an old automatic decision must not stop another session"
