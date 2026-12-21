"""Persistent settings (a small JSON file in the user's profile)."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
from typing import Any, Dict

log = logging.getLogger("deckdisplay.settings")

DEFAULTS: Dict[str, Any] = {
    "language": "auto",          # auto | ru | en
    "auto_update": True,
    "avoid_virtual_gdi": False,  # persistent after a virtual GDI timeout
    "capture_guard": False,  # require explicit display selection after a stall
    "virtual_session_open": False,  # cleared on clean virtual display shutdown
    "auto_connect": True,        # start streaming as soon as a Deck shows up
    "manual_address": "",        # optional "ip[:port]" that is always probed
    "link_mode": "auto",         # auto (the USB cable when plugged in) | usb (only the cable) | network (only Wi-Fi/LAN)
    "last_address": "",
    "display": "",               # Display.key() of the chosen screen; "" = pick automatically
    "virtual_display": True,     # plug in a Parsec virtual display while a Deck is connected (when the driver is there)
    "fps": 0,                    # 0 = automatic
    "bitrate_mbps": 20,
    "auto_bitrate": True,
    "encoder": "auto",           # auto | nvenc | amf | qsv | x264 | mf
    "capture": "auto",           # auto | ddagrab | gfxcapture | gdigrab
    "x264_preset": "superfast",
    "scale": "fit",              # fit | native
    "draw_cursor": True,
    "touch_mode": "touch",       # touch | mouse | off
    "allow_input": True,
    "keep_awake": True,          # while streaming, Windows neither sleeps nor turns the screens off
    "minimize_to_tray": True,
    "start_minimized": False,
    "ffmpeg_path": "",
    "preferred_pipeline": "",
}

_CHOICES = {
    "language": ("auto", "ru", "en"),
    "encoder": ("auto", "nvenc", "amf", "qsv", "x264", "mf"),
    "capture": ("auto", "ddagrab", "gfxcapture", "gdigrab"),
    "x264_preset": ("ultrafast", "superfast", "veryfast", "faster"),
    "scale": ("fit", "native"),
    "touch_mode": ("touch", "mouse", "off"),
}


def config_dir() -> str:
    override = os.environ.get("DECKDISPLAY_CONFIG_DIR")
    if override:
        path = override
    elif sys.platform == "win32":
        path = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "DeckDisplay")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        path = os.path.join(base, "deckdisplay-host")
    os.makedirs(path, exist_ok=True)
    return path


class Settings:
    """Dictionary-like access with validation; save() writes atomically."""

    def __init__(self, path: str = "") -> None:
        self.path = path or os.path.join(config_dir(), "settings.json")
        self.readonly = False  # command-line overrides must not be written back
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()
        self._data: Dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                stored = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("cannot read %s (%s); using default settings", self.path, exc)
            return
        if isinstance(stored, dict):
            with self._lock:
                for key, value in stored.items():
                    if key in DEFAULTS:
                        self._data[key] = self._clean(key, value)
                # 2.5.4 recorded the stop and last pipeline separately.
                if (self._data["capture_guard"]
                        and self._data["preferred_pipeline"].startswith("gdigrab/")):
                    self._data["avoid_virtual_gdi"] = True
                # Retire overrides saved by the old UI. Explicit command-line
                # overrides are applied later. Never undo crash recovery flags.
                if self._data["encoder"] != "auto" or self._data["capture"] != "auto":
                    self._data["preferred_pipeline"] = ""
                for key in ("encoder", "capture", "auto_bitrate", "keep_awake", "scale"):
                    self._data[key] = DEFAULTS[key]

    @staticmethod
    def _clean(key: str, value: Any) -> Any:
        default = DEFAULTS[key]
        if isinstance(default, bool):
            return bool(value)
        if isinstance(default, int):
            try:
                value = int(value)
            except (TypeError, ValueError):
                return default
            if key == "fps":
                return value if value in (0, 30, 60) else default    # 90/120 from older versions -> auto
            if key == "bitrate_mbps":
                return max(2, min(150, value))
            return value
        value = str(value) if value is not None else ""
        if key in _CHOICES and value not in _CHOICES[key]:
            return default
        return value

    def save(self) -> None:
        if self.readonly:
            return
        # Serialize the snapshot AND replacement, keeping readers independent of disk I/O.
        with self._save_lock:
            self._save_snapshot()

    def _save_snapshot(self) -> None:
        with self._lock:
            snapshot = dict(self._data)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, indent=2, ensure_ascii=False)
                # On the disk before the rename: after a hard reset NTFS can otherwise keep the
                # rename but not the data, and the settings file comes back empty.
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("cannot save settings to %s: %s", self.path, exc)

    def get(self, key: str) -> Any:
        with self._lock:
            return self._data[key]

    def set(self, key: str, value: Any, save: bool = True) -> None:
        if key not in DEFAULTS:
            raise KeyError(key)
        with self._lock:
            self._data[key] = self._clean(key, value)
        if save:
            self.save()

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def as_dict(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)
