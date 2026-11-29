"""Helper for the "Virtual Display Driver" project's settings file.

The driver (https://github.com/VirtualDrivers/Virtual-Display-Driver) reads the modes it
offers from C:\\VirtualDisplayDriver\\vdd_settings.xml. Out of the box that file lists
1920x1080, 2560x1440 and 3840x2160 but not the Steam Deck's own 1280x800, so this module
can add it. The file is edited as text - one <resolution> block is inserted and nothing
else is touched - and the previous version is kept next to it as a backup.
"""
from __future__ import annotations

import os
import re
import shutil

VDD_CONFIG = r"C:\VirtualDisplayDriver\vdd_settings.xml"

_ENTRY = r"<resolution>\s*<width>\s*%d\s*</width>\s*<height>\s*%d\s*</height>"


def has_resolution(xml_text: str, width: int, height: int) -> bool:
    return re.search(_ENTRY % (width, height), xml_text) is not None


def add_resolution(xml_text: str, width: int, height: int, refresh: int = 60) -> str:
    """Returns the text with a <resolution> entry added in front of </resolutions>."""
    if has_resolution(xml_text, width, height):
        return xml_text
    closing = re.search(r"^([ \t]*)</resolutions>", xml_text, re.MULTILINE)
    if closing is None:
        raise ValueError("no <resolutions> section in the settings file")
    newline = "\r\n" if "\r\n" in xml_text else "\n"
    # Indent like the entries that are already there.
    existing = re.search(r"^([ \t]*)<resolution>\s*?$\s*^([ \t]*)<width>", xml_text, re.MULTILINE)
    outer = existing.group(1) if existing else closing.group(1) + "    "
    inner = existing.group(2) if existing else outer + "    "
    block = newline.join([
        outer + "<resolution>",
        inner + "<width>%d</width>" % width,
        inner + "<height>%d</height>" % height,
        inner + "<refresh_rate>%d</refresh_rate>" % refresh,
        outer + "</resolution>",
    ]) + newline
    return xml_text[:closing.start()] + block + xml_text[closing.start():]


def ensure_resolution(width: int = 1280, height: int = 800, path: str = VDD_CONFIG) -> str:
    """Makes sure the driver offers width x height.

    Returns one of: "missing" (the driver's settings file does not exist), "present"
    (nothing to do), "added" (file updated, backup written), "denied" (no permission to
    write) or "invalid" (the file does not look like the driver's settings).
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "denied"
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = raw[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        return "invalid"
    if has_resolution(text, width, height):
        return "present"
    try:
        updated = add_resolution(text, width, height)
    except ValueError:
        return "invalid"
    try:
        shutil.copyfile(path, path + ".deckdisplay-backup")
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(bom + updated.encode("utf-8"))
        os.replace(tmp, path)
    except OSError:
        return "denied"
    return "added"
