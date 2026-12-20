"""Exercise the Steam Deck sender with a real, deliberately saturated socket."""
import shlex
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("pkg-config"), reason="Linux client toolchain")
def test_backlogged_input_preserves_releases_and_short_writes(tmp_path, repo_root):
    deps = subprocess.run(["pkg-config", "--cflags", "--libs", "sdl2", "libavcodec", "libavutil"],
                          capture_output=True, text=True)
    if deps.returncode:
        pytest.skip("SDL/FFmpeg development files unavailable")
    exe = str(tmp_path / "input-queue")
    subprocess.run(["cc", "-std=gnu11", "-O2", "-Werror", "tests/input_queue.c",
                    "client/src/util.c", "client/src/video.c", *shlex.split(deps.stdout), "-lm", "-o", exe],
                   cwd=repo_root, check=True)
    subprocess.run([exe], check=True, timeout=15)
