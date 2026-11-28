"""Notification-area (tray) icon. Optional: everything works without it."""
from __future__ import annotations

import logging
from typing import Callable, Optional

log = logging.getLogger("deckdisplay.tray")

_STATE_COLOURS = {
    "streaming": (61, 220, 132, 255),
    "busy": (255, 183, 77, 255),
    "idle": (130, 145, 165, 255),
    "error": (255, 107, 107, 255),
}


class Tray:
    def __init__(self, icon_path: str, title: str, text: Callable[[str], str], on_show: Callable[[], None],
                 on_toggle: Callable[[], None], on_quit: Callable[[], None], is_active: Callable[[], bool]) -> None:
        self._icon = None
        self._base = None
        self._title = title
        self._text = text
        self._on_show, self._on_toggle, self._on_quit, self._is_active = on_show, on_toggle, on_quit, is_active
        self._icon_path = icon_path
        self._state = "idle"

    def start(self) -> bool:
        """Shows the icon; False if this system has no usable tray."""
        try:
            import pystray
            from PIL import Image
            self._base = Image.open(self._icon_path).convert("RGBA").resize((64, 64))
            menu = pystray.Menu(
                pystray.MenuItem(lambda _item: self._text("tray_open"), lambda: self._on_show(), default=True),
                pystray.MenuItem(lambda _item: self._text("tray_stop" if self._is_active() else "tray_start"),
                                 lambda: self._on_toggle()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda _item: self._text("tray_quit"), lambda: self._on_quit()),
            )
            self._icon = pystray.Icon("DeckDisplay", self._image("idle"), self._title, menu)
            self._icon.run_detached()
            return True
        except Exception as exc:  # noqa: BLE001 - no tray is not an error worth stopping for
            log.info("no notification-area icon: %s", exc)
            self._icon = None
            return False

    @property
    def available(self) -> bool:
        return self._icon is not None

    def _image(self, state: str):
        from PIL import ImageDraw
        image = self._base.copy()
        draw = ImageDraw.Draw(image)
        draw.ellipse([40, 40, 63, 63], fill=(12, 17, 27, 255))
        draw.ellipse([43, 43, 60, 60], fill=_STATE_COLOURS.get(state, _STATE_COLOURS["idle"]))
        return image

    def set_state(self, state: str, tooltip: str) -> None:
        if self._icon is None:
            return
        try:
            if state != self._state:
                self._state = state
                self._icon.icon = self._image(state)
            self._icon.title = tooltip[:120]
            self._icon.update_menu()
        except Exception:  # noqa: BLE001
            log.debug("tray update failed", exc_info=True)

    def notify(self, title: str, message: str) -> None:
        if self._icon is None:
            return
        try:
            self._icon.notify(message, title)
        except Exception:  # noqa: BLE001 - notifications are best effort
            log.debug("tray notification failed", exc_info=True)

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass
