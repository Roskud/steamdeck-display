"""Input lifecycle tests using a simulated SendInput result, never native input."""
from threading import RLock
from types import SimpleNamespace

import pytest

from deckdisplay_host import protocol as P
from deckdisplay_host.inputs import InputInjector, WindowsInjector


@pytest.fixture
def simulated_injector():
    injector = WindowsInjector.__new__(WindowsInjector)
    InputInjector.__init__(injector, "mouse", True)
    injector._lock = RLock()
    injector._contacts = {}
    injector._buttons = set()
    injector._keys = set()
    injector._mouse_finger = None
    injector._w = SimpleNamespace(
        KEYEVENTF_SCANCODE=8,
        KEYEVENTF_EXTENDEDKEY=1,
        KEYEVENTF_KEYUP=2,
        INPUT=lambda: SimpleNamespace(),
        KEYBDINPUT=lambda *args: args,
        INPUT_KEYBOARD=1,
    )
    injector._mouse_input = lambda flags, data=0: (flags, data)
    return injector


def _event(kind, down):
    if kind == "mouse":
        return P.InputEvent(P.IN_MOUSE_BUTTON, 1, int(down), 0, 0)
    return P.InputEvent(P.IN_KEY, 0, int(down), 0x04, 0)


@pytest.mark.parametrize("kind", ["mouse", "keyboard"])
def test_failed_release_is_retried_on_disconnect(simulated_injector, kind):
    outcomes = iter((True, False, True))  # down succeeds; up rejected until cleanup
    sent = []

    def send(item):
        sent.append(item)
        return next(outcomes)

    i = simulated_injector
    i._send = send
    i.handle([_event(kind, True), _event(kind, False)])
    i.release_all()
    assert len(sent) == 3, "disconnect must retry the rejected release"
    if kind == "mouse":
        assert sent[1] == sent[2] == (0x0004, 0)
    else:
        assert sent[1].ki == sent[2].ki == (0, 0x1E, 0x000A, 0, 0)
    assert not i._keys and not i._buttons
    i.release_all()
    assert len(sent) == 3, "successful release should not be sent twice"


@pytest.mark.parametrize("kind", ["mouse", "keyboard", "touch-fallback"])
def test_rejected_press_does_not_send_a_spurious_release(simulated_injector, kind):
    i = simulated_injector
    sent = []

    def send(item):
        sent.append(item)
        return False

    i._send = send
    if kind == "touch-fallback":
        i.touch_ready = False
        i.mouse_move = lambda *_: None  # no actual cursor movement
        i.handle([P.InputEvent(P.IN_TOUCH_DOWN, 0, 1, 0, 0)])
    else:
        i.handle([_event(kind, True)])
    i.release_all()
    assert len(sent) == 1, "cleanup must not release a press Windows rejected"
