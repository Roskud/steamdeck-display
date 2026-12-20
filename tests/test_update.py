"""Exercise the release gate and staged installs without contacting the network."""
import hashlib
import io
import json
import os
import tarfile

import pytest

from deckdisplay_host import update


def release(data=b"setup"):
    return {"tag_name": "v2.10.0", "assets": [{"name": update.WINDOWS, "size": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}


def test_only_newer_stable_releases_with_a_digest():
    info = release()
    assert update.select(info, "2.9.9", update.WINDOWS)[0] == "2.10.0"
    assert not update.select(info, "2.10.0", update.WINDOWS)
    assert not update.select(info, "3.0.0", update.WINDOWS)
    assert not update.select(dict(info, prerelease=True), "2.4.0", update.WINDOWS)
    assert not update.select(dict(info, draft=True), "2.4.0", update.WINDOWS)
    assert not update.select(info, "2.4.0", update.DECK)
    info["assets"][0]["digest"] = None
    with pytest.raises(ValueError):
        update.select(info, "2.4.0", update.WINDOWS)


def test_corrupt_or_modified_update_never_runs(tmp_path, monkeypatch):
    body = b"wrong"
    monkeypatch.setattr(update, "fetch", lambda url: io.BytesIO(
        json.dumps(release()).encode() if url == update.API else body))
    with pytest.raises(ValueError):
        update.download("2.4.0", update.WINDOWS, tmp_path)
    assert not (tmp_path / update.WINDOWS).exists()
    body = b"setup"
    package = update.download("2.4.0", update.WINDOWS, tmp_path)
    called = []
    monkeypatch.setattr(os, "startfile", lambda *args: called.append(args), raising=False)
    package[0].write_bytes(b"other")
    update.install_windows(package)
    assert not called
    package[0].write_bytes(body)
    update.install_windows(package)
    assert len(called) == 1


def test_deck_client_checked_before_replacement(tmp_path, monkeypatch):
    archive = tmp_path / "package.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("deckdisplay-client", "deckdisplay.sh", "icon.png", "VERSION", "update.py", "usb-gadget.sh"):
            entry = tarfile.TarInfo("DeckDisplay-SteamDeck/" + name)
            entry.size = 5
            tar.addfile(entry, io.BytesIO(b"2.5.0"))
    client = tmp_path / "deckdisplay-client"
    client.write_bytes(b"old")
    monkeypatch.setattr(update.subprocess, "check_output", lambda *a, **k: b"0.0.0")
    with pytest.raises(ValueError):
        update.install_deck(tmp_path, archive, "2.5.0")
    assert client.read_bytes() == b"old"
    monkeypatch.setattr(update.subprocess, "check_output", lambda *a, **k: b"2.5.0")
    update.install_deck(tmp_path, archive, "2.5.0")
    assert client.read_bytes() == b"2.5.0"
    assert not (tmp_path / "usb-gadget.sh").exists()


def test_manual_check_works_with_automatic_updates_off(tmp_path, monkeypatch):
    calls = []

    def fetch(url):
        calls.append(url)
        return io.BytesIO(json.dumps(release()).encode() if url == update.API else b"setup")

    monkeypatch.setattr(update, "fetch", fetch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert update.check_once("2.10.0", installed=True) == ("current", None)
    assert update.check_once("2.9.9", installed=False) == ("portable", "2.10.0")
    assert calls == [update.API, update.API]
    status, package = update.check_once("2.9.9", installed=True)
    assert status == "ready" and package[1] == "2.10.0"
    assert package[0].read_bytes() == b"setup"
    assert len(calls) == 4
    assert update.check_once("2.9.9", installed=True) == ("ready", package)
    assert calls[-1] == update.API and len(calls) == 5


def test_partial_or_invalid_release_is_not_reported_as_current(monkeypatch):
    for broken in (dict(release(), assets=[]), dict(release(), draft=True), dict(release(), tag_name="oops")):
        monkeypatch.setattr(update, "fetch", lambda url: io.BytesIO(json.dumps(broken).encode()))
        with pytest.raises(ValueError):
            update.check_once("2.9.9", installed=False)
