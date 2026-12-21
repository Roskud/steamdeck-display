"""Shared test setup: makes the host package importable and isolates its settings."""
import os
import sys

import pytest

os.environ["DECKDISPLAY_TEST_REFERENCE"] = "1"
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "host"))
sys.path.insert(0, os.path.dirname(__file__))


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Every test gets its own settings directory instead of the user's real one."""
    monkeypatch.setenv("DECKDISPLAY_CONFIG_DIR", str(tmp_path / "config"))
    yield


@pytest.fixture(scope="session")
def ffmpeg_info():
    from deckdisplay_host.encoder import find_ffmpeg, probe_ffmpeg
    path = find_ffmpeg()
    if not path:
        pytest.skip("ffmpeg is not installed")
    info = probe_ffmpeg(path)
    if info is None or "libx264" not in info.encoders:
        pytest.skip("ffmpeg with libx264 is required for this test")
    return info


@pytest.fixture
def repo_root():
    return ROOT
