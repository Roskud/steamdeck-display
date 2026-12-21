"""Run both production Rust binaries together over loopback without touching the desktop."""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from PIL import Image

def main(folder):
    with tempfile.TemporaryDirectory() as work, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
        sock.close()
        shot = Path(work, "test.bmp")
        env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_RENDER_DRIVER="software",
                   DECKDISPLAY_CONFIG_DIR=work, DECKDISPLAY_RESOURCE_INTERVAL="2")
        client = subprocess.Popen([folder / "deckdisplay-client.exe", "--local-test", "--no-discovery",
                                   "--port", port, "--windowed", "--screenshot", shot,
                                   "--screenshot-after", "360", "--test-timeout", "18"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(.6)
            host = subprocess.run([folder / "DeckDisplay.exe", "--test-pattern", "--headless", "--duration", "14",
                                   "--connect", "127.0.0.1:" + port, "--fps", "60"], env=env, timeout=20)
            out, log = client.communicate(timeout=20)
            print(Path(work, "deckdisplay.log").read_text(encoding="utf-8"), out, log)
            assert host.returncode == client.returncode == 0
            assert "rendered=360" in out and "queue=0" in out
            with Image.open(shot) as im:
                assert im.size == (1280,800)
                lo, hi = im.convert("L").getextrema()
                assert hi-lo > 22
        finally:
            if client.poll() is None:
                client.kill()
                client.wait()

if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
