"""Windows CI only. Exercise the real widgets with no driver, network, or installer."""
import os
import threading
import time
from unittest.mock import patch


def check_window(work, screenshot):
    from PIL import Image, ImageGrab
    from deckdisplay_host import gui, i18n, update, winapi
    from deckdisplay_host.settings import Settings

    def settle(delay=.35):
        end = time.monotonic() + delay
        while time.monotonic() < end:
            app.update()
            time.sleep(.01)
        assert not errors, errors

    def capture():
        x, y = app.winfo_rootx(), app.winfo_rooty()
        return ImageGrab.grab((x, y, x + app.winfo_width(), y + app.winfo_height()))

    i18n.set_language("ru")
    gui.ctk.set_appearance_mode("dark")
    cfg = Settings(os.path.join(work, "test-ui.json"))
    cfg.set("auto_update", False)
    errors = []
    with patch.object(gui, "HostService") as service, patch.object(gui, "Tray"), \
            patch.object(winapi, "watch_end_session"), patch.object(update, "installed_windows", return_value=True), \
            patch.object(gui.MainWindow, "_vdd_present", return_value=True), \
            patch.object(gui, "motion_enabled", return_value=True), patch.object(update, "check_once") as check:
        host = service.return_value
        host.display_failed = host.recovered = False
        host.link_mode = "auto"
        host.display_snapshot.return_value = []
        app = gui.MainWindow(cfg)
        app.report_callback_exception = lambda cls, exc, tb: errors.append(repr(exc))
        try:
            app.geometry("+10+0")
            app.lift()
            app._client_name = "Steam Deck"
            app._handle("state", dict(state="streaming", link="wifi", width=1280, height=800, pipeline="GDI + x264"))
            app.device_menu.set("Steam Deck LCD")
            app._handle("stats", dict(fps=60, rtt_ms=1.2, mbit=18.6,
                                      client=dict(fps="60", decoder="VA-API", latency_ms="6")))
            settle(.6)
            assert app.now_items[1].cget("text") == "60.0 кадр/с"
            assert app.now_items[2].cget("text") == "6.0 мс"
            assert app.now_items[-1].winfo_ismapped()
            if app._roomy:
                assert app.live_card.winfo_height() >= app.live_card.winfo_reqheight()
            stream = capture()
            app._toggle_manual()
            settle(.1)
            assert app.manual_entry.winfo_ismapped() and not app.device_menu.winfo_ismapped()
            app._toggle_manual()
            settle(.1)
            assert app.device_menu.winfo_ismapped() and not app.manual_entry.winfo_ismapped()
            for index in (1, 0, 2, 1):
                app._tab_buttons[index].invoke()
            settle()
            assert app._active_tab == 1 and not app._animations
            assert app.update_button.winfo_ismapped()
            assert app.update_button.cget("text") == "Проверить обновления"
            assert app.fps_buttons.frame.winfo_ismapped()
            assert app.update_button.winfo_rooty() + app.update_button.winfo_height() < app.winfo_screenheight()
            assert app.auto_switch.winfo_ismapped()
            assert app.language_note.winfo_rooty() < app.update_button.winfo_rooty()
            gate = threading.Event()

            def probe(*args):
                assert threading.current_thread() is not threading.main_thread()
                assert gate.wait(5)
                return "current", None

            check.side_effect = probe
            app.update_button.invoke()
            app._update_clicked()
            assert app.update_button.cget("state") == "disabled"
            gate.set()
            settle(.65)
            check.assert_called_once()
            assert app.update_note.cget("text") == gui.tr("up_to_date")
            assert not app._animations and not cfg["auto_update"]
            settings = capture()
            check.side_effect = OSError("simulated offline check")
            app.update_button.invoke()
            settle(.5)
            assert app.update_note.cget("text") == gui.tr("check_failed")
            check.side_effect = None
            check.return_value = ("ready", ("example", "3.0.0", 1, "digest"))
            app.update_button.invoke()
            settle(.5)
            assert app.update_button.cget("text") == gui.tr("install_exit")
            with patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
                app.update_button.invoke()
                confirm.assert_called_once()
            assert not app._quitting and not app._install_requested
            host.request_stop.assert_not_called()
            print("ok    Russian settings, tab transitions, single check, offline retry and cancelled update")
            if screenshot:
                with Image.open(screenshot) as first:
                    panels = (first, stream, settings)
                    combined = Image.new("RGB", (max(im.width for im in panels), sum(im.height for im in panels)))
                    y = 0
                    for panel in panels:
                        combined.paste(panel, (0, y))
                        y += panel.height
                combined.save(screenshot)
        finally:
            app.destroy()
