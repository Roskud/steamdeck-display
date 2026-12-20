"""GUI settings lifecycle tests that do not open a window or modify real settings."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("customtkinter")
from deckdisplay_host import gui
from deckdisplay_host.settings import Settings


def fake_window(settings):
    jobs = {}

    def after(delay, callback):
        assert delay == 700
        jobs["bitrate"] = callback
        return "bitrate"

    window = SimpleNamespace(settings=settings, _bitrate_job=None, _pending_bitrate=None,
                             _quitting=False, _animations={}, bitrate_label=Mock(), tray=Mock(),
                             after=after, after_cancel=jobs.pop, withdraw=Mock(), service=Mock())
    window._set = lambda key, value: gui.MainWindow._set(window, key, value)
    window._apply_bitrate = lambda value: gui.MainWindow._apply_bitrate(window, value)
    window._shutdown_then_exit = Mock()
    return window, jobs


def test_quit_persists_pending_bitrate_without_restarting_stream(monkeypatch):
    settings = Settings()
    window, jobs = fake_window(settings)
    create_thread = Mock()
    monkeypatch.setattr(gui.threading, "Thread", create_thread)

    gui.MainWindow._bitrate_moved(window, 44.6)
    assert settings["bitrate_mbps"] != 45
    gui.MainWindow.quit_app(window)

    assert Settings()["bitrate_mbps"] == 45
    assert not jobs
    window.service.settings_changed.assert_not_called()
    create_thread.return_value.start.assert_called_once_with()


def test_bitrate_return_to_same_integer_does_not_restart_stream():
    settings = Settings()
    window, jobs = fake_window(settings)

    gui.MainWindow._bitrate_moved(window, settings["bitrate_mbps"] + 0.1)
    jobs.pop("bitrate")()

    window.service.settings_changed.assert_not_called()


def test_pending_slider_change_replaces_previous_value_and_applies_once():
    settings = Settings()
    window, jobs = fake_window(settings)

    gui.MainWindow._bitrate_moved(window, 42.8)
    gui.MainWindow._bitrate_moved(window, 55.1)
    jobs.pop("bitrate")()

    assert Settings()["bitrate_mbps"] == 55
    window.service.settings_changed.assert_called_once_with(restart_stream=True)


@pytest.mark.parametrize("result", ["installed", "present"])
def test_driver_setup_completion_does_not_start_a_stopped_stream(result):
    window = SimpleNamespace(_vdd_busy=True, vdd_button=Mock(), display_hint=Mock(),
                             _update_vdd_button=Mock(), _append_log=Mock(), service=Mock(),
                             after=Mock())
    window.service.wants_stream = False

    gui.MainWindow._vdd_finished(window, dict(result=result, details=""))

    window.service.request_start.assert_not_called()
    window.vdd_button.configure.assert_called_once_with(state="normal")
