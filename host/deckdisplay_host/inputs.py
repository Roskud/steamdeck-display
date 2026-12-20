"""Turns the client's input events into real Windows input (touch, mouse, keyboard)."""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from . import protocol as P

log = logging.getLogger("deckdisplay.input")

# USB HID keyboard usage -> (PS/2 set 1 scan code, extended flag). SDL scancodes on the
# client are these HID usages, so the PC sees the same physical keys whatever its layout.
HID_TO_SCANCODE: Dict[int, Tuple[int, bool]] = {
    0x04: (0x1E, False), 0x05: (0x30, False), 0x06: (0x2E, False), 0x07: (0x20, False),  # A B C D
    0x08: (0x12, False), 0x09: (0x21, False), 0x0A: (0x22, False), 0x0B: (0x23, False),  # E F G H
    0x0C: (0x17, False), 0x0D: (0x24, False), 0x0E: (0x25, False), 0x0F: (0x26, False),  # I J K L
    0x10: (0x32, False), 0x11: (0x31, False), 0x12: (0x18, False), 0x13: (0x19, False),  # M N O P
    0x14: (0x10, False), 0x15: (0x13, False), 0x16: (0x1F, False), 0x17: (0x14, False),  # Q R S T
    0x18: (0x16, False), 0x19: (0x2F, False), 0x1A: (0x11, False), 0x1B: (0x2D, False),  # U V W X
    0x1C: (0x15, False), 0x1D: (0x2C, False),                                            # Y Z
    0x1E: (0x02, False), 0x1F: (0x03, False), 0x20: (0x04, False), 0x21: (0x05, False),  # 1 2 3 4
    0x22: (0x06, False), 0x23: (0x07, False), 0x24: (0x08, False), 0x25: (0x09, False),  # 5 6 7 8
    0x26: (0x0A, False), 0x27: (0x0B, False),                                            # 9 0
    0x28: (0x1C, False), 0x29: (0x01, False), 0x2A: (0x0E, False), 0x2B: (0x0F, False),  # Enter Esc Bksp Tab
    0x2C: (0x39, False), 0x2D: (0x0C, False), 0x2E: (0x0D, False), 0x2F: (0x1A, False),  # Space - = [
    0x30: (0x1B, False), 0x31: (0x2B, False), 0x32: (0x2B, False), 0x33: (0x27, False),  # ] \ # ;
    0x34: (0x28, False), 0x35: (0x29, False), 0x36: (0x33, False), 0x37: (0x34, False),  # ' ` , .
    0x38: (0x35, False), 0x39: (0x3A, False),                                            # / CapsLock
    0x3A: (0x3B, False), 0x3B: (0x3C, False), 0x3C: (0x3D, False), 0x3D: (0x3E, False),  # F1-F4
    0x3E: (0x3F, False), 0x3F: (0x40, False), 0x40: (0x41, False), 0x41: (0x42, False),  # F5-F8
    0x42: (0x43, False), 0x43: (0x44, False), 0x44: (0x57, False), 0x45: (0x58, False),  # F9-F12
    0x46: (0x37, True), 0x47: (0x46, False),                                             # PrtSc ScrollLock
    0x49: (0x52, True), 0x4A: (0x47, True), 0x4B: (0x49, True), 0x4C: (0x53, True),      # Ins Home PgUp Del
    0x4D: (0x4F, True), 0x4E: (0x51, True),                                              # End PgDn
    0x4F: (0x4D, True), 0x50: (0x4B, True), 0x51: (0x50, True), 0x52: (0x48, True),      # Right Left Down Up
    0x53: (0x45, True), 0x54: (0x35, True), 0x55: (0x37, False), 0x56: (0x4A, False),    # NumLock KP/ KP* KP-
    0x57: (0x4E, False), 0x58: (0x1C, True),                                             # KP+ KPEnter
    0x59: (0x4F, False), 0x5A: (0x50, False), 0x5B: (0x51, False), 0x5C: (0x4B, False),  # KP1-KP4
    0x5D: (0x4C, False), 0x5E: (0x4D, False), 0x5F: (0x47, False), 0x60: (0x48, False),  # KP5-KP8
    0x61: (0x49, False), 0x62: (0x52, False), 0x63: (0x53, False),                       # KP9 KP0 KP.
    0x64: (0x56, False), 0x65: (0x5D, True),                                             # ISO \ Menu
    0xE0: (0x1D, False), 0xE1: (0x2A, False), 0xE2: (0x38, False), 0xE3: (0x5B, True),   # LCtrl LShift LAlt LWin
    0xE4: (0x1D, True), 0xE5: (0x36, False), 0xE6: (0x38, True), 0xE7: (0x5C, True),     # RCtrl RShift RAlt RWin
}


def scale_to_pixels(value: int, origin: int, size: int) -> int:
    """Maps 0..65535 across `size` pixels starting at `origin`."""
    value = max(0, min(65535, value))
    return origin + (value * (size - 1) + 32767) // 65535 if size > 1 else origin


class InputInjector:
    """Base class: remembers the target rectangle and dispatches events. Does nothing itself."""

    def __init__(self, touch_mode: str = "touch", allow_mouse_keyboard: bool = True) -> None:
        self.touch_mode = touch_mode  # touch | mouse | off
        self.allow_mouse_keyboard = allow_mouse_keyboard
        self._rect = (0, 0, 1, 1)

    def set_target(self, x: int, y: int, width: int, height: int) -> None:
        """The desktop rectangle (in pixels) that the streamed picture shows."""
        self._rect = (x, y, max(1, width), max(1, height))

    def to_pixels(self, vx: int, vy: int) -> Tuple[int, int]:
        x, y, w, h = self._rect
        return scale_to_pixels(vx, x, w), scale_to_pixels(vy, y, h)

    def handle(self, events: List[P.InputEvent]) -> None:
        for event in events:
            try:
                self._dispatch(event)
            except Exception:  # noqa: BLE001 - one bad event must not end the session
                log.exception("input event failed: %r", event)

    def _dispatch(self, e: P.InputEvent) -> None:
        if e.kind in (P.IN_TOUCH_DOWN, P.IN_TOUCH_MOVE, P.IN_TOUCH_UP, P.IN_TOUCH_CANCEL):
            if self.touch_mode != "off":
                self.touch(e)
        elif self.allow_mouse_keyboard:
            if e.kind == P.IN_MOUSE_ABS:
                self.mouse_move(*self.to_pixels(e.x, e.y))
            elif e.kind == P.IN_MOUSE_REL:
                self.mouse_move_relative(e.x, e.y)
            elif e.kind == P.IN_MOUSE_BUTTON:
                self.mouse_button(e.id, bool(e.state))
            elif e.kind == P.IN_MOUSE_WHEEL:
                self.mouse_wheel(e.x, e.y)
            elif e.kind == P.IN_KEY:
                self.key(e.x, bool(e.state))

    # The methods below are overridden by the real injector.
    def touch(self, e: P.InputEvent) -> None: ...
    def mouse_move(self, px: int, py: int) -> None: ...
    def mouse_move_relative(self, dx: int, dy: int) -> None: ...
    def mouse_button(self, button: int, down: bool) -> None: ...
    def mouse_wheel(self, dx: int, dy: int) -> None: ...
    def key(self, usage: int, down: bool) -> None: ...
    def release_all(self) -> None: ...

    def close(self) -> None:
        """Lets go of everything still held; the injector is not used afterwards."""
        self.release_all()


class RecordingInjector(InputInjector):
    """Keeps what it is asked to do instead of doing it (tests and non-Windows hosts)."""

    def __init__(self, touch_mode: str = "touch", allow_mouse_keyboard: bool = True) -> None:
        super().__init__(touch_mode, allow_mouse_keyboard)
        self.actions: List[tuple] = []

    def touch(self, e: P.InputEvent) -> None:
        names = {P.IN_TOUCH_DOWN: "down", P.IN_TOUCH_MOVE: "move", P.IN_TOUCH_UP: "up", P.IN_TOUCH_CANCEL: "cancel"}
        self.actions.append(("touch", names[e.kind], e.id) + self.to_pixels(e.x, e.y))

    def mouse_move(self, px: int, py: int) -> None:
        self.actions.append(("mouse_move", px, py))

    def mouse_move_relative(self, dx: int, dy: int) -> None:
        self.actions.append(("mouse_rel", dx, dy))

    def mouse_button(self, button: int, down: bool) -> None:
        self.actions.append(("mouse_button", button, down))

    def mouse_wheel(self, dx: int, dy: int) -> None:
        self.actions.append(("mouse_wheel", dx, dy))

    def key(self, usage: int, down: bool) -> None:
        self.actions.append(("key", usage, down))

    def release_all(self) -> None:
        self.actions.append(("release_all",))


class WindowsInjector(InputInjector):
    """SendInput for mouse and keyboard, InjectTouchInput for real multi-touch."""

    _BUTTON_FLAGS = {  # button -> (down flag, up flag, mouseData)
        1: (0x0002, 0x0004, 0), 3: (0x0008, 0x0010, 0), 2: (0x0020, 0x0040, 0),
        4: (0x0080, 0x0100, 1), 5: (0x0080, 0x0100, 2),
    }

    def __init__(self, touch_mode: str = "touch", allow_mouse_keyboard: bool = True) -> None:
        super().__init__(touch_mode, allow_mouse_keyboard)
        from . import winapi
        self._w = winapi
        self._lock = threading.RLock()
        self._contacts: Dict[int, Tuple[int, int]] = {}   # finger id -> last position
        self._buttons: set = set()
        self._keys: set = set()
        self._mouse_finger: Optional[int] = None           # finger driving the mouse in "mouse" mode
        self._last_touch_time = 0.0
        self._warned: set = set()
        self._closed = False
        self.counters = {"input_ok": 0, "input_rejected": 0, "touch_ok": 0, "touch_rejected": 0}
        self.touch_ready = False
        if touch_mode == "touch":
            self.touch_ready = self._init_touch()
        self._keepalive = threading.Thread(target=self._keepalive_loop, name="touch-keepalive", daemon=True)
        self._keepalive.start()

    # -- helpers ------------------------------------------------------------------------
    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message)

    def _init_touch(self) -> bool:
        w = self._w
        if not w.touch_injection_available():
            log.warning("this Windows version has no touch injection; touches will act as a mouse")
            return False
        if not w.user32.InitializeTouchInjection(w.MAX_TOUCH_COUNT, w.TOUCH_FEEDBACK_DEFAULT):
            log.warning("InitializeTouchInjection failed (error %d); touches will act as a mouse",
                        w.ctypes.get_last_error())
            return False
        return True

    def _send(self, *inputs) -> bool:
        w = self._w
        array = (w.INPUT * len(inputs))(*inputs)
        sent = w.user32.SendInput(len(inputs), array, w.ctypes.sizeof(w.INPUT))
        if sent != len(inputs):
            # Typically UIPI: the foreground window belongs to an elevated program.
            self.counters["input_rejected"] += 1
            self._warn_once("sendinput", "Windows rejected simulated input (error %d). To control programs that "
                            "run as administrator, start DeckDisplay as administrator too." % w.ctypes.get_last_error())
            return False
        self.counters["input_ok"] += 1
        return True

    def _mouse_input(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0):
        w = self._w
        item = w.INPUT()
        item.type = w.INPUT_MOUSE
        item.mi = w.MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
        return item

    # -- mouse ----------------------------------------------------------------------------
    def mouse_move(self, px: int, py: int) -> None:
        w = self._w
        left, top, width, height = w.virtual_screen()
        # Absolute coordinates are 0..65535 over the whole desktop; aim at the pixel's centre.
        nx = int((px - left + 0.5) * 65536 / max(1, width))
        ny = int((py - top + 0.5) * 65536 / max(1, height))
        nx, ny = max(0, min(65535, nx)), max(0, min(65535, ny))
        self._send(self._mouse_input(w.MOUSEEVENTF_MOVE | w.MOUSEEVENTF_ABSOLUTE | w.MOUSEEVENTF_VIRTUALDESK, nx, ny))

    def mouse_move_relative(self, dx: int, dy: int) -> None:
        self._send(self._mouse_input(self._w.MOUSEEVENTF_MOVE, dx, dy))

    def mouse_button(self, button: int, down: bool) -> None:
        flags = self._BUTTON_FLAGS.get(button)
        if not flags:
            return
        with self._lock:
            if not self._send(self._mouse_input(flags[0] if down else flags[1], data=flags[2])):
                return
            # Track what Windows accepted, not what the client attempted. A
            # rejected release stays pending so lifecycle cleanup can retry it.
            if down:
                self._buttons.add(button)
            else:
                self._buttons.discard(button)

    def mouse_wheel(self, dx: int, dy: int) -> None:
        w = self._w
        if dy:
            self._send(self._mouse_input(w.MOUSEEVENTF_WHEEL, data=dy))
        if dx:
            self._send(self._mouse_input(w.MOUSEEVENTF_HWHEEL, data=dx))

    # -- keyboard -------------------------------------------------------------------------
    def key(self, usage: int, down: bool) -> None:
        w = self._w
        mapping = HID_TO_SCANCODE.get(usage)
        if not mapping:
            return
        scan, extended = mapping
        flags = w.KEYEVENTF_SCANCODE | (w.KEYEVENTF_EXTENDEDKEY if extended else 0) | (0 if down else w.KEYEVENTF_KEYUP)
        item = w.INPUT()
        item.type = w.INPUT_KEYBOARD
        item.ki = w.KEYBDINPUT(0, scan, flags, 0, 0)
        with self._lock:
            if not self._send(item):
                return
            if down:
                self._keys.add(usage)
            else:
                self._keys.discard(usage)

    # -- touch ----------------------------------------------------------------------------
    def touch(self, e: P.InputEvent) -> None:
        if self.touch_mode == "touch" and self.touch_ready:
            self._touch_native(e)
        else:
            self._touch_as_mouse(e)

    def _touch_as_mouse(self, e: P.InputEvent) -> None:
        """One finger drives the pointer: touch = left button held."""
        if e.kind == P.IN_TOUCH_CANCEL:
            if self._mouse_finger is not None:
                self._mouse_finger = None
                self.mouse_button(1, False)
            return
        if e.kind == P.IN_TOUCH_DOWN and self._mouse_finger is None:
            self._mouse_finger = e.id
            self.mouse_move(*self.to_pixels(e.x, e.y))
            self.mouse_button(1, True)
        elif e.id == self._mouse_finger:
            self.mouse_move(*self.to_pixels(e.x, e.y))
            if e.kind == P.IN_TOUCH_UP:
                self._mouse_finger = None
                self.mouse_button(1, False)

    def _contact(self, finger: int, pos: Tuple[int, int], flags: int):
        w = self._w
        info = w.POINTER_TOUCH_INFO()
        info.pointerInfo.pointerType = w.PT_TOUCH
        info.pointerInfo.pointerId = finger
        info.pointerInfo.pointerFlags = flags
        info.pointerInfo.ptPixelLocation = w.POINT(pos[0], pos[1])
        info.touchFlags = 0
        info.touchMask = w.TOUCH_MASK_CONTACTAREA | w.TOUCH_MASK_ORIENTATION | w.TOUCH_MASK_PRESSURE
        info.rcContact = w.RECT(pos[0] - 2, pos[1] - 2, pos[0] + 2, pos[1] + 2)
        info.orientation = 90
        info.pressure = 512
        return info

    def _inject(self, frame: List) -> bool:
        w = self._w
        array = (w.POINTER_TOUCH_INFO * len(frame))(*frame)
        ok = bool(w.user32.InjectTouchInput(len(frame), array))
        self._last_touch_time = time.monotonic()
        self.counters["touch_ok" if ok else "touch_rejected"] += 1
        if not ok:
            self._warn_once("touch", "Windows rejected a simulated touch (error %d)" % w.ctypes.get_last_error())
        return ok

    def _touch_native(self, e: P.InputEvent) -> None:
        w = self._w
        held = w.POINTER_FLAG_INRANGE | w.POINTER_FLAG_INCONTACT
        with self._lock:
            if e.kind == P.IN_TOUCH_CANCEL:
                self._cancel_touches()
                return
            finger = e.id
            if not 0 <= finger < w.MAX_TOUCH_COUNT:
                return
            pos = self.to_pixels(e.x, e.y)
            known = finger in self._contacts
            if e.kind == P.IN_TOUCH_DOWN and known:
                kind_flags = held | w.POINTER_FLAG_UPDATE   # a repeated "down" is just a move
            elif e.kind == P.IN_TOUCH_DOWN:
                kind_flags = held | w.POINTER_FLAG_DOWN
            elif not known:
                return                                       # move/up of a finger we never saw go down
            elif e.kind == P.IN_TOUCH_MOVE:
                kind_flags = held | w.POINTER_FLAG_UPDATE
            else:
                kind_flags = w.POINTER_FLAG_UP
            # Every frame lists all fingers on the screen, not only the one that changed.
            frame = [self._contact(finger, pos, kind_flags)]
            frame += [self._contact(other, where, held | w.POINTER_FLAG_UPDATE)
                      for other, where in self._contacts.items() if other != finger]
            ok = self._inject(frame)
            if e.kind == P.IN_TOUCH_UP or not ok:
                self._contacts.pop(finger, None)
                if not ok:
                    self._cancel_touches()
            else:
                self._contacts[finger] = pos

    def _cancel_touches(self) -> None:
        w = self._w
        if not self._contacts:
            return
        contacts = dict(self._contacts)
        self._contacts.clear()
        for flags in (w.POINTER_FLAG_UP | w.POINTER_FLAG_CANCELED, w.POINTER_FLAG_UP):
            frame = [self._contact(finger, pos, flags) for finger, pos in contacts.items()]
            array = (w.POINTER_TOUCH_INFO * len(frame))(*frame)
            if w.user32.InjectTouchInput(len(frame), array):
                break

    def _keepalive_loop(self) -> None:
        """Windows drops injected contacts that stop reporting, so a resting finger is
        re-sent a few times per second - exactly what a real touch screen does."""
        w = self._w
        held = w.POINTER_FLAG_INRANGE | w.POINTER_FLAG_INCONTACT | w.POINTER_FLAG_UPDATE
        while not self._closed:
            time.sleep(0.05)
            with self._lock:
                if self._contacts and time.monotonic() - self._last_touch_time >= 0.1:
                    self._inject([self._contact(f, pos, held) for f, pos in self._contacts.items()])

    # -- lifecycle --------------------------------------------------------------------------
    def release_all(self) -> None:
        with self._lock:
            self._cancel_touches()
            buttons, keys = list(self._buttons), list(self._keys)
            self._mouse_finger = None
        for button in buttons:
            self.mouse_button(button, False)
        for usage in keys:
            self.key(usage, False)

    def close(self) -> None:
        self.release_all()
        self._closed = True


def create_injector(touch_mode: str = "touch", allow_mouse_keyboard: bool = True) -> InputInjector:
    """The real injector on Windows, a recording stand-in elsewhere."""
    if sys.platform == "win32":
        try:
            return WindowsInjector(touch_mode, allow_mouse_keyboard)
        except Exception:  # noqa: BLE001
            log.exception("cannot set up input injection; input from the Deck is disabled")
            return InputInjector("off", False)
    return RecordingInjector(touch_mode, allow_mouse_keyboard)
