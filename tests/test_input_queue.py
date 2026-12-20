"""Exercise the Deck socket queue and H.264 decoder under backpressure."""
import shlex
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("pkg-config"), reason="Linux client toolchain")
@pytest.mark.parametrize("case", ["input_queue", "decoder_retry"])
def test_client_backpressure(case, tmp_path, repo_root):
    deps = subprocess.run(["pkg-config", "--cflags", "--libs", "sdl2", "libavcodec", "libavutil"],
                          capture_output=True, text=True)
    if deps.returncode:
        pytest.skip("SDL/FFmpeg development files unavailable")
    exe = str(tmp_path / case)
    wrappers = ["-Wl,--wrap=avcodec_send_packet,--wrap=avcodec_receive_frame"] if case == "decoder_retry" else ["-Wl,--wrap=recv"]
    subprocess.run(["cc", "-std=gnu11", "-O2", "-Werror", "tests/%s.c" % case, *wrappers,
                    "client/src/util.c", "client/src/video.c", *shlex.split(deps.stdout), "-lm", "-o", exe],
                   cwd=repo_root, check=True)
    subprocess.run([exe], check=True, timeout=15)
