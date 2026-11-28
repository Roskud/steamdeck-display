"""Start DeckDisplay together with Windows (a value under the user's Run registry key)."""
from __future__ import annotations

import os
import sys

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "DeckDisplay"


def supported() -> bool:
    return sys.platform == "win32"


def command_line() -> str:
    """How to start this program hidden in the notification area."""
    if getattr(sys, "frozen", False):
        return '"%s" --minimized' % sys.executable
    launcher = sys.executable
    windowless = os.path.join(os.path.dirname(launcher), "pythonw.exe")
    if os.path.exists(windowless):
        launcher = windowless
    host_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return '"%s" "%s" --minimized' % (launcher, os.path.join(host_dir, "run_host.pyw"))


def is_enabled() -> bool:
    if not supported():
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
            return bool(value)
    except OSError:
        return False


def set_enabled(enabled: bool) -> bool:
    """Returns True on success."""
    if not supported():
        return False
    import winreg
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command_line())
            else:
                try:
                    winreg.DeleteValue(key, VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
