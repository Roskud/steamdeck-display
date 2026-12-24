"""The look of the DeckDisplay window: its colours, its font and its line icons.

Kept apart from gui.py so that tests can check colours without starting a window. The
icons are drawn here with Pillow - thin rounded strokes on a 24-unit grid, like the
common line-icon sets - at several times their size and then scaled down, so they stay
crisp at any DPI and need no image files.
"""
from __future__ import annotations

import sys
from functools import lru_cache
from typing import Tuple

# ---- colours ------------------------------------------------------------------------------------
BG = "#0d1012"              # the window
CARD = "#141925"            # cards
CARD_BORDER = "#262f42"
FIELD = "#20283a"           # inputs, menus, inactive buttons
FIELD_HOVER = "#2b3850"
FIELD_BORDER = "#35435c"
SEPARATOR = "#273a50"
LOG_BG = "#090f19"

TEXT = "#f5f8ff"
DIM = "#bcc9e1"
FAINT = "#98a9c5"

ACCENT = "#c7f36b"          # primary action
ACCENT_HOVER = "#3374ec"
ACCENT_SOFT = "#172745"     # the selected tab
ACCENT_SOFT_BORDER = "#2a4674"
ACCENT_ICON = "#80bdff"     # the icons in card titles

GREEN = "#49e7b0"
GREEN_SOFT = "#102e2b"      # the "connected" pill
GREEN_SOFT_BORDER = "#22554b"
GREEN_BADGE = "#11664e"
AMBER = "#ffc77b"
RED = "#ff8787"

if sys.platform == "win32":
    FONT_FAMILY = "Segoe UI"
elif sys.platform == "darwin":
    FONT_FAMILY = "SF Pro Text"
else:
    FONT_FAMILY = "Inter"

# ---- icons --------------------------------------------------------------------------------------
GRID = 24
SCALE = 8                    # drawn at GRID * SCALE pixels, then scaled down
STROKE = 1.9

Point = Tuple[float, float]


def _rgba(colour: str) -> Tuple[int, int, int, int]:
    colour = colour.lstrip("#")
    return int(colour[0:2], 16), int(colour[2:4], 16), int(colour[4:6], 16), 255


class _Pen:
    """Strokes in grid units on a large canvas."""

    def __init__(self, colour: str) -> None:
        from PIL import Image, ImageDraw
        self.image = Image.new("RGBA", (GRID * SCALE, GRID * SCALE), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.image)
        self.colour = _rgba(colour)
        self.width = int(round(STROKE * SCALE))

    def _p(self, x: float, y: float) -> Point:
        return x * SCALE, y * SCALE

    def line(self, *points: Point) -> None:
        pts = [self._p(x, y) for x, y in points]
        self.draw.line(pts, fill=self.colour, width=self.width, joint="curve")
        r = self.width / 2
        for x, y in (pts[0], pts[-1]):       # round caps
            self.draw.ellipse((x - r, y - r, x + r, y + r), fill=self.colour)

    def rect(self, x0: float, y0: float, x1: float, y1: float, radius: float = 2, fill: bool = False) -> None:
        box = (x0 * SCALE, y0 * SCALE, x1 * SCALE, y1 * SCALE)
        if fill:
            self.draw.rounded_rectangle(box, radius=radius * SCALE, fill=self.colour)
        else:
            self.draw.rounded_rectangle(box, radius=radius * SCALE, outline=self.colour, width=self.width)

    def circle(self, cx: float, cy: float, r: float, fill: bool = False) -> None:
        box = ((cx - r) * SCALE, (cy - r) * SCALE, (cx + r) * SCALE, (cy + r) * SCALE)
        if fill:
            self.draw.ellipse(box, fill=self.colour)
        else:
            self.draw.ellipse(box, outline=self.colour, width=self.width)

    def arc(self, cx: float, cy: float, r: float, start: float, end: float) -> None:
        """Degrees clockwise from three o'clock, as Pillow counts them; the stroke is centred on r."""
        import math
        outer = r + STROKE / 2               # Pillow draws an arc's width inwards from its box
        box = ((cx - outer) * SCALE, (cy - outer) * SCALE, (cx + outer) * SCALE, (cy + outer) * SCALE)
        self.draw.arc(box, start, end, fill=self.colour, width=self.width)
        half = self.width / 2
        for angle in (start, end):
            x = (cx + r * math.cos(math.radians(angle))) * SCALE
            y = (cy + r * math.sin(math.radians(angle))) * SCALE
            self.draw.ellipse((x - half, y - half, x + half, y + half), fill=self.colour)

    def polygon(self, *points: Point) -> None:
        self.draw.polygon([self._p(x, y) for x, y in points], fill=self.colour)


def _draw(name: str, pen: _Pen) -> None:
    if name == "home":
        pen.line((3, 10.5), (12, 3.5), (21, 10.5))
        pen.line((5.5, 9), (5.5, 20), (18.5, 20), (18.5, 9))
        pen.line((10, 20), (10, 14.5), (14, 14.5), (14, 20))
    elif name == "settings":
        import math
        outline = []
        for i in range(8):                  # eight teeth: out at the tooth, in between
            centre = i * 45.0
            for angle, radius in ((centre - 22.5 + 7, 7.0), (centre - 9, 9.8), (centre + 9, 9.8), (centre + 22.5 - 7, 7.0)):
                a = math.radians(angle)
                outline.append((12 + radius * math.cos(a), 12 + radius * math.sin(a)))
        pen.line(*(outline + outline[:1]))
        pen.circle(12, 12, 3.2)
    elif name == "log":
        pen.line((14, 3), (6.5, 3), (5, 4.5), (5, 19.5), (6.5, 21), (17.5, 21), (19, 19.5), (19, 8), (14, 3))
        pen.line((14, 3), (14, 8), (19, 8))
        pen.line((8.5, 12.5), (15.5, 12.5))
        pen.line((8.5, 16.5), (13.5, 16.5))
    elif name == "deck":
        pen.rect(1.5, 7, 22.5, 17, radius=3.5)
        pen.rect(7, 9.2, 17, 14.8, radius=1)
        pen.circle(4.4, 12, 0.9, fill=True)
        pen.circle(19.6, 12, 0.9, fill=True)
    elif name == "monitor":
        pen.rect(2.5, 3.5, 21.5, 16, radius=2)
        pen.line((12, 16), (12, 20.5))
        pen.line((8, 20.5), (16, 20.5))
    elif name == "pulse":
        pen.line((2, 12), (6, 12), (9, 4.5), (15, 19.5), (18, 12), (22, 12))
    elif name == "wifi":
        pen.arc(12, 19, 15, 233, 307)
        pen.arc(12, 19, 10.2, 230, 310)
        pen.arc(12, 19, 5.4, 225, 315)
        pen.circle(12, 19, 1.4, fill=True)
    elif name == "usb":
        pen.line((12, 4.5), (12, 20))
        pen.polygon((12, 1.8), (14.6, 5.6), (9.4, 5.6))
        pen.line((12, 15), (7, 11.5), (7, 9))
        pen.rect(5.6, 6.6, 8.4, 9.4, radius=0.4, fill=True)
        pen.line((12, 17.5), (17, 14), (17, 11.5))
        pen.circle(17, 10.2, 1.5, fill=True)
        pen.circle(12, 20.4, 1.6, fill=True)
    elif name == "layers":
        pen.line((12, 3), (21.5, 7.8), (12, 12.6), (2.5, 7.8), (12, 3))
        pen.line((2.5, 12.2), (12, 17), (21.5, 12.2))
        pen.line((2.5, 16.6), (12, 21.4), (21.5, 16.6))
    elif name == "gauge":
        pen.arc(12, 14, 9, 150, 390)
        pen.line((12, 14), (16.2, 9.2))
        pen.circle(12, 14, 1.3, fill=True)
    elif name == "info":
        pen.circle(12, 12, 9.5)
        pen.line((12, 11), (12, 16.5))
        pen.circle(12, 7.7, 1.2, fill=True)
    elif name == "stop":
        pen.rect(6, 6, 18, 18, radius=2.2, fill=True)
    elif name == "play":
        pen.polygon((7.5, 4.5), (19.5, 12), (7.5, 19.5))
    elif name == "refresh":
        pen.arc(12, 12, 8, 200, 470)
        pen.polygon((17.6, 3.2), (21.2, 8.6), (14.6, 9))
    elif name == "network":
        pen.circle(12, 12, 9.2)
        pen.line((2.8, 12), (21.2, 12))
        pen.draw.ellipse(((12 - 4) * SCALE, (12 - 9.2) * SCALE, (12 + 4) * SCALE, (12 + 9.2) * SCALE),
                         outline=pen.colour, width=pen.width)
    elif name == "auto":
        pen.polygon((13.5, 2.5), (5, 13.5), (11.5, 13.5), (10.5, 21.5), (19, 10.5), (12.5, 10.5))
    elif name == "copy":
        pen.rect(8.5, 8.5, 20.5, 20.5, radius=2)
        pen.line((15.5, 8.5), (15.5, 5.5), (13.5, 3.5), (5.5, 3.5), (3.5, 5.5), (3.5, 13.5), (5.5, 15.5), (8.5, 15.5))
    elif name == "trash":
        pen.line((3.5, 6.5), (20.5, 6.5))
        pen.line((9, 6.5), (9, 3.5), (15, 3.5), (15, 6.5))
        pen.line((5.5, 6.5), (6.8, 20.5), (17.2, 20.5), (18.5, 6.5))
    elif name == "folder":
        pen.line((2.5, 6), (2.5, 18.5), (4, 20), (20, 20), (21.5, 18.5), (21.5, 8.5), (20, 7), (11.5, 7), (9.5, 4.5),
                 (4, 4.5), (2.5, 6))
    elif name == "close":
        pen.line((6, 6), (18, 18))
        pen.line((18, 6), (6, 18))
    elif name == "check":
        pen.line((4.5, 12.5), (9.5, 17.5), (19.5, 6.5))
    else:
        raise KeyError(name)


ICONS = ("home", "settings", "log", "deck", "monitor", "pulse", "wifi", "usb", "layers", "gauge", "info", "stop",
         "play", "refresh", "network", "auto", "copy", "trash", "folder", "check", "close")


@lru_cache(maxsize=None)
def icon_image(name: str, colour: str, size: int):
    """A PIL image of the icon, size x size pixels."""
    from PIL import Image
    pen = _Pen(colour)
    _draw(name, pen)
    return pen.image.resize((size, size), Image.LANCZOS)


@lru_cache(maxsize=1)
def deck_art():
    """Small, static high-DPI illustration shared by all connection states."""
    from PIL import Image, ImageDraw
    from math import sin
    s = 4
    im = Image.new("RGBA", (144 * s, 72 * s))
    pen = ImageDraw.Draw(im)

    def rect(x, y, w, h, radius, fill, edge=None):
        pen.rounded_rectangle((int(x*s), int(y*s), int((x+w)*s), int((y+h)*s)),
                              int(radius*s), fill=fill, outline=edge, width=3)

    def disc(x, y, r, fill):
        pen.ellipse(tuple(int(a*s) for a in (x-r, y-r, x+r, y+r)), fill=fill)

    # Recessed bezel, edge highlights and grips.
    for x in (4, 115):
        rect(x, 6, 25, 60, 11, "#0b1325", "#607dac")
    rect(3, 8, 138, 55, 11, "#18263e", "#8baae1")
    rect(5, 10, 134, 51, 10, "#263955")
    rect(28, 8, 88, 55, 3, "#091323")
    rect(32, 11, 80, 49, 2, "#445ddc")
    # Draw the landscape once, at start-up. No timers or animated bitmap.
    for y in range(47*s):
        t = y / (47*s)
        rgb = tuple(round(a+(b-a)*t) for a, b in zip((47, 88, 223), (69, 224, 252)))
        pen.line((33*s, 12*s+y, 111*s, 12*s+y), fill=rgb)
    disc(87, 28, 9.5, "#cffaff")
    for x, y in ((48, 23), (54, 17), (63, 26), (104, 20), (37, 30)):
        disc(x, y, .55, "#d3eeff")
    for level, phase, colour in ((36, .3, "#7975ef"), (41, 2, "#3b4ace"), (47, 4, "#172d87"), (53, 5, "#102457")):
        ridge = [(x, int(s * (level + 4*sin(x/(s*9)+phase) + 2*sin(x/(s*5)+phase))))
                 for x in range(33*s, 111*s+1)]
        pen.polygon(ridge + [(111*s, 59*s), (33*s, 59*s)], fill=colour)
    for x in (16, 128):
        disc(x, 32, 6, "#101c2f")
        disc(x, 32, 4.5, "#869dbf")
        disc(x, 32.5, 4, "#415979")
        rect(x-6, 42, 12, 12, 3, "#192943", "#475e83")
    for dx, dy in ((0, -4), (4, 0), (0, 4), (-4, 0)):
        disc(128+dx, 17.5+dy, 1.65, "#b8d7ff")
    rect(10.5, 16, 11, 3.5, 1, "#b8d7ff")
    rect(14, 12.5, 4, 10.5, 1, "#b8d7ff")
    return im
