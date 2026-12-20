"""Stable GitHub release updates. Also shipped as a standalone script on SteamOS."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import Request, urlopen

REPO = "Roskud/steamdeck-display"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
WINDOWS = "DeckDisplay-Setup-x64.exe"
DECK = "DeckDisplay-SteamDeck.tar.gz"
LIMIT = 128 * 1024 * 1024
log = logging.getLogger("deckdisplay.update")


def version(text):
    if not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", text):
        raise ValueError("invalid version")
    return tuple(map(int, text.split(".")))


def select(release, current, name):
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease") or not tag.startswith("v"):
        return None
    if version(tag[1:]) <= version(current):
        return None
    for asset in release["assets"]:
        if asset["name"] == name:
            digest = asset.get("digest") or ""
            if not re.fullmatch("sha256:[0-9a-f]{64}", digest) or not 0 < asset["size"] <= LIMIT:
                raise ValueError("missing release digest or invalid size")
            return tag[1:], asset["size"], digest[7:]
    return None


def fetch(url):
    response = urlopen(Request(url, headers={"User-Agent": "DeckDisplay-Updater"}), timeout=12)
    if not response.url.startswith("https://"):
        response.close()
        raise ValueError("insecure redirect")
    return response


def verify(path, size, digest):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        return False
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(262144), b""):
            sha.update(chunk)
    return sha.hexdigest() == digest


def latest(current, name):
    with fetch(API) as response:
        release = json.loads(response.read(1024 * 1024))
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease") or not tag.startswith("v"):
        raise ValueError("unexpected stable release")
    selected = select(release, current, name)
    if not selected and version(tag[1:]) > version(current):
        raise ValueError("missing release package")
    return selected


def download(current, name, directory):
    selected = latest(current, name)
    return stage(selected, name, directory) if selected else None


def stage(selected, name, directory):
    new, size, digest = selected
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    if not verify(target, size, digest):
        url = f"https://github.com/{REPO}/releases/download/v{new}/{name}"
        with tempfile.TemporaryDirectory(dir=directory) as work:
            part = Path(work) / "download"
            with fetch(url) as response, part.open("xb") as out:
                while True:
                    data = response.read(262144)
                    if not data:
                        break
                    if out.tell() + len(data) > size:
                        raise ValueError("oversized update")
                    out.write(data)
            if not verify(part, size, digest):
                raise ValueError("release checksum mismatch")
            os.replace(part, target)
    return target, new, size, digest


def install_deck(root, archive, new):
    # Extract by exact name. Never run an archive's installer or touch the USB service.
    names = ("deckdisplay-client", "icon.png", "update.py", "deckdisplay.sh", "VERSION")
    with tempfile.TemporaryDirectory(dir=root) as work, tarfile.open(archive, "r:gz") as package:
        stage = Path(work)
        for name in names:
            member = package.getmember("DeckDisplay-SteamDeck/" + name)
            if not member.isfile() or not 0 < member.size <= LIMIT:
                raise ValueError("invalid archive member")
            with package.extractfile(member) as src:
                (stage / name).write_bytes(src.read())
        if (stage / "VERSION").read_text().strip() != new:
            raise ValueError("wrong archive version")
        for binary in ("deckdisplay-client", "deckdisplay.sh"):
            (stage / binary).chmod(0o755)
        actual = subprocess.check_output([str(stage / "deckdisplay-client"), "--version"], timeout=8)
        if actual.decode().strip() != new:
            raise ValueError("client self-check failed")
        # Linux keeps the running executable open until exit. VERSION is committed last.
        for name in names:
            os.replace(stage / name, root / name)


def update_deck(root):
    import fcntl
    if os.geteuid() == 0 or (root / "no-auto-update").exists():
        return
    with (root / ".update-lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = root / ".last-check"
        if stamp.exists() and 0 <= time.time() - stamp.stat().st_mtime < 86400:
            return
        current = (root / "VERSION").read_text().strip()
        with tempfile.TemporaryDirectory(dir=root) as work:
            package = download(current, DECK, Path(work))
            if package:
                install_deck(root, package[0], package[1])
        stamp.touch()


def installed_windows():
    return (getattr(sys, "frozen", False) and sys.platform == "win32"
            and not os.getenv("DECKDISPLAY_CONFIG_DIR")
            and (Path(sys.executable).parent / "unins000.exe").is_file())


def check_once(current, installed):
    """Run on a worker thread. Portable copies only link to the release."""
    selected = latest(current, WINDOWS)
    if not selected:
        return "current", None
    if not installed:
        return "portable", selected[0]
    cache = Path(os.environ["LOCALAPPDATA"]) / "DeckDisplay" / "updates"
    return "ready", stage(selected, WINDOWS, cache)


def install_windows(package):
    path, new, size, digest = package
    try:
        if verify(path, size, digest):
            log.info("Starting update to %s", new)
            os.startfile(str(path), "runas", "/SILENT /NORESTART /MERGETASKS=!virtualdisplay")
    except OSError as exc:
        log.warning("Update cancelled or unavailable: %s", exc)


if __name__ == "__main__":
    try:
        update_deck(Path(__file__).resolve().parent)
    except Exception as exc:
        print("DeckDisplay update skipped:", exc, file=sys.stderr)
