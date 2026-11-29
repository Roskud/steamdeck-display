#!/usr/bin/env python3
"""Generate client/src/font_data.h: an RLE-packed alpha atlas of Inter glyphs and line icons.

The client draws all of its on-screen text (waiting screen, menu, statistics) from this
atlas, so it needs neither SDL_ttf nor any font installed on the Steam Deck. The font is
Inter, the one the PC window uses; the few symbols Inter lacks come from DejaVu Sans. The
icons are the PC window's own (host/deckdisplay_host/theme.py), stored as characters in
the private use area (see ICONS below and gfx.h), so that they are drawn like text, in
any colour.

    python3 client/tools/gen_font.py            # regenerates client/src/font_data.h

Requires Pillow, Inter (Debian/Ubuntu: fonts-inter) and DejaVu (fonts-dejavu-core). The
generated header is committed, so this only has to be re-run to change sizes, the
character set or the icons.
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

FONT_DIRS = ["/usr/share/fonts/opentype/inter", "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/TTF",
             "/usr/share/fonts/dejavu", "/usr/share/fonts/inter", "/usr/share/fonts/OTF"]
FALLBACK = {"regular": "DejaVuSans.ttf", "bold": "DejaVuSans-Bold.ttf"}

HOST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "host")
# Private-use code points of the icons; the same list is in gfx.h (ICON_*).
ICONS = ["wifi", "usb", "monitor", "pulse", "deck", "gauge", "layers", "info", "play", "stop", "close", "network",
         "check", "log"]
ICON_BASE = 0xE000

ASCII = "".join(chr(c) for c in range(32, 127))
CYRILLIC = "".join(chr(c) for c in range(0x410, 0x450)) + "Ёё"
SYMBOLS = "«»—–…·•×°№→←↑↓✓⚠"
CHARS = ASCII + CYRILLIC + SYMBOLS

# name, font file, pixel size, fallback
FACES = [
    ("small", "Inter-Regular.otf", 21, "regular"),
    ("body", "Inter-Regular.otf", 28, "regular"),
    ("title", "Inter-Bold.otf", 56, "bold"),
    ("label", "Inter-SemiBold.otf", 26, "bold"),
]

ATLAS_W = 1024
PAD = 1


def find_font(name):
    for d in FONT_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    sys.exit("font %s not found; install fonts-inter and fonts-dejavu-core" % name)


def _ink(font, ch, size):
    """(image, w, h, ox, oy) of one character's ink, or None when it leaves no mark."""
    # Draw on a generous canvas with the pen at (size, 2*size) and crop to the ink box:
    # font.getbbox() reports the advance box, not the ink, so it cannot be used here.
    canvas = Image.new("L", (size * 3, size * 3), 0)
    ImageDraw.Draw(canvas).text((size, size * 2), ch, font=font, fill=255, anchor="ls")
    box = canvas.getbbox()
    if not box:
        return None
    img = canvas.crop(box)
    return img, img.size[0], img.size[1], box[0] - size, box[1] - size * 2


def render_face(font_file, size, fallback):
    font = ImageFont.truetype(find_font(font_file), size)
    spare = ImageFont.truetype(find_font(FALLBACK[fallback]), size)
    missing = _ink(font, "\uFFFF", size)       # what the font draws for a character it lacks
    ascent, descent = font.getmetrics()
    glyphs = []
    for ch in CHARS:
        use = font
        ink = _ink(font, ch, size)
        if ink and missing and ink[0].tobytes() == missing[0].tobytes() and ink[1:] == missing[1:]:
            use, ink = spare, _ink(spare, ch, size)
        adv = use.getlength(ch)
        img, w, h, ox, oy = ink if ink else (None, 0, 0, 0, 0)
        glyphs.append({"cp": ord(ch), "w": w, "h": h, "ox": ox, "oy": oy, "adv64": int(round(adv * 64)), "img": img})
    glyphs += render_icons(size)
    return {"size": size, "ascent": ascent, "descent": descent, "glyphs": glyphs}


def render_icons(size):
    """The PC window's line icons as characters: as tall as a capital letter and a bit, centred on it."""
    sys.path.insert(0, HOST)
    from deckdisplay_host import theme
    side = int(round(size * 0.92))
    centre = size * 0.36                        # half the cap height above the baseline
    out = []
    for index, name in enumerate(ICONS):
        img = theme.icon_image(name, "#ffffff", side).getchannel("A")
        out.append({"cp": ICON_BASE + index, "w": side, "h": side, "ox": int(round(size * 0.04)),
                    "oy": -int(round(centre + side / 2)), "adv64": int(round((side + size * 0.08) * 64)), "img": img})
    return out


def pack(faces):
    """Shelf-pack every glyph bitmap into one atlas; returns the atlas image."""
    items = [g for f in faces for g in f["glyphs"] if g["img"] is not None]
    items.sort(key=lambda g: -g["h"])
    x = y = PAD
    shelf_h = 0
    for g in items:
        if x + g["w"] + PAD > ATLAS_W:
            x = PAD
            y += shelf_h + PAD
            shelf_h = 0
        g["x"], g["y"] = x, y
        x += g["w"] + PAD
        shelf_h = max(shelf_h, g["h"])
    height = y + shelf_h + PAD
    height = (height + 15) // 16 * 16
    atlas = Image.new("L", (ATLAS_W, height), 0)
    for g in items:
        atlas.paste(g["img"], (g["x"], g["y"]))
    return atlas


def rle(data):
    """(count, value) byte pairs; alpha is quantised to 16 levels to lengthen runs."""
    out = bytearray()
    prev, count = None, 0
    for v in data:
        v = (v >> 4) * 17
        if v == prev and count < 255:
            count += 1
        else:
            if prev is not None:
                out += bytes((count, prev))
            prev, count = v, 1
    out += bytes((count, prev))
    return bytes(out)


def main():
    faces = [dict(render_face(file, size, fallback), name=name) for name, file, size, fallback in FACES]
    atlas = pack(faces)
    packed = rle(atlas.tobytes())

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src", "font_data.h")
    lines = [
        "/* Generated by client/tools/gen_font.py - do not edit.",
        " * Glyphs are rendered from Inter (client/third_party/Inter-LICENSE.txt), the few it lacks from",
        " * DejaVu Sans (client/third_party/DejaVu-LICENSE.txt); icons from host/deckdisplay_host/theme.py. */",
        "#ifndef DECKDISPLAY_FONT_DATA_H",
        "#define DECKDISPLAY_FONT_DATA_H",
        "",
        "#include <stdint.h>",
        "",
        "#define FONT_ATLAS_W %d" % atlas.width,
        "#define FONT_ATLAS_H %d" % atlas.height,
        "",
        "typedef struct {",
        "    uint32_t cp;      /* Unicode code point */",
        "    uint16_t x, y;    /* position in the atlas */",
        "    uint8_t w, h;     /* bitmap size */",
        "    int8_t ox, oy;    /* bitmap offset from the pen position on the baseline */",
        "    int16_t adv64;    /* horizontal advance in 1/64 px */",
        "} FontGlyph;",
        "",
        "typedef struct {",
        "    int size, ascent, descent;",
        "    int count;",
        "    const FontGlyph *glyphs; /* sorted by code point */",
        "} FontFace;",
        "",
    ]
    for f in faces:
        lines.append("static const FontGlyph font_glyphs_%s[] = {" % f["name"])
        for g in sorted(f["glyphs"], key=lambda g: g["cp"]):
            lines.append("    {0x%04X, %d, %d, %d, %d, %d, %d, %d}," % (
                g["cp"], g.get("x", 0), g.get("y", 0), g["w"], g["h"], g["ox"], g["oy"], g["adv64"]))
        lines.append("};")
        lines.append("")
    lines.append("enum { FONT_SMALL = 0, FONT_BODY = 1, FONT_TITLE = 2, FONT_LABEL = 3, FONT_FACE_COUNT = 4 };")
    lines.append("")
    lines.append("static const FontFace font_faces[FONT_FACE_COUNT] = {")
    for f in faces:
        lines.append("    {%d, %d, %d, %d, font_glyphs_%s}," % (f["size"], f["ascent"], f["descent"], len(f["glyphs"]), f["name"]))
    lines.append("};")
    lines.append("")
    lines.append("/* (run length, alpha) pairs; decodes to FONT_ATLAS_W * FONT_ATLAS_H bytes */")
    lines.append("static const unsigned char font_atlas_rle[%d] = {" % len(packed))
    for i in range(0, len(packed), 24):
        lines.append("    " + ",".join(str(b) for b in packed[i:i + 24]) + ",")
    lines.append("};")
    lines.append("")
    lines.append("#endif")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("atlas %dx%d, %d glyphs, rle %d bytes -> %s (%d KB)" % (
        atlas.width, atlas.height, sum(len(f["glyphs"]) for f in faces), len(packed),
        os.path.normpath(out_path), os.path.getsize(out_path) // 1024))


if __name__ == "__main__":
    main()
