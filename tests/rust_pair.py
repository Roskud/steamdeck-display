"""Run both production Rust binaries together over loopback without touching the desktop."""
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from PIL import Image

def main(folder, encoder_stall=False, supply_stall=False, oom_recovery=False):
    duration = "22" if oom_recovery else "20" if supply_stall else "14"
    with tempfile.TemporaryDirectory() as work, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
        sock.close()
        shot = Path(work, "test.bmp")
        # v2.5.4 stored 0 for automatic FPS. The upgraded app must not
        # silently negotiate 15 FPS from this settings file.
        Path(work, "settings.json").write_text('{"fps": 0}', encoding="utf-8")
        env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_RENDER_DRIVER="software",
                   DECKDISPLAY_CONFIG_DIR=work, DECKDISPLAY_RESOURCE_INTERVAL="2")
        client = subprocess.Popen([folder / "deckdisplay-client.exe", "--local-test", "--no-discovery",
                                   "--port", port, "--windowed", "--screenshot", shot,
                                   "--screenshot-after", "360", "--test-timeout", "24"], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(.6)
            host_args = [folder / "DeckDisplay.exe", "--test-pattern", "--headless", "--duration", duration,
                         "--connect", "127.0.0.1:" + port]
            if encoder_stall:
                host_args.append("--test-encoder-stall")
            if supply_stall:
                host_args.append("--test-supply-stall")
            if oom_recovery:
                host_args.append("--test-oom-recovery")
            host = subprocess.run(host_args, env=env, timeout=28)
            out, log = client.communicate(timeout=20)
            host_log = Path(work, "deckdisplay.log").read_text(encoding="utf-8")
            print(host_log, out, log)
            assert host.returncode == client.returncode == 0
            assert "Streaming 1280x800 at 60 fps" in host_log
            if encoder_stall:
                assert "test-only Media Foundation input stall at frame 90" in host_log
                assert "Media Foundation ProcessInput blocked" in host_log
                assert host_log.count("Streaming 1280x800 at 60 fps") == 1
                assert host_log.count("Capture helper recovery 1/3") == 1
            if supply_stall:
                assert "test-only frame supply stall at frame 90" in host_log
                assert "WGC/D3D11 recovery produced no new frame" in host_log
                assert host_log.count("Capture helper recovery 1/3") == 1
            if oom_recovery:
                assert host_log.count("test-only Media Foundation out-of-memory at frame 60") == 4
                assert host_log.count("Media Foundation reported E_OUTOFMEMORY") == 4
                for attempt in range(1, 5):
                    assert f"Capture resource recovery {attempt}:" in host_log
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
    args = sys.argv[2:]
    main(Path(sys.argv[1]).resolve(), "--encoder-stall" in args, "--supply-stall" in args,
         "--oom-recovery" in args)
