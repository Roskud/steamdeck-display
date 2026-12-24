"""Capture four real Windows GUI frames for visual review in CI."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile

from PIL import Image


def main(exe, output):
    exe = Path(exe).resolve()
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    cases = [
        ("en", False, (0, 0)),
        ("en", True, (1, 0)),
        ("ru", False, (0, 1)),
        ("ru", True, (1, 1)),
    ]
    with tempfile.TemporaryDirectory() as work:
        frames = {}
        for language, settings, (cx, cy) in cases:
            bmp = Path(work, f"{language}-{int(settings)}.bmp")
            config_dir = Path(work, f"cfg-{language}-{int(settings)}")
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "settings.json").write_text(
                '{"virtual_display": false, "auto_connect": false}',
                encoding="utf-8",
            )
            env = dict(os.environ, DECKDISPLAY_CONFIG_DIR=str(config_dir))
            args = [str(exe), f"--screenshot", str(bmp), "--lang", language]
            if settings:
                args.append("--settings")
            proc = subprocess.run(args, env=env, timeout=20)
            assert proc.returncode == 0, (args, proc.returncode)
            with Image.open(bmp) as image:
                rgb = image.convert("RGB")
                assert rgb.size == (760, 550), (args, rgb.size)
                extrema = rgb.getextrema()
                assert all(high - low > 40 for low, high in extrema), (args, extrema)
                frames[(cx, cy)] = rgb.copy()
        sheet = Image.new("RGB", (1520, 1100), (13, 16, 18))
        for pos, frame in frames.items():
            sheet.paste(frame, (pos[0] * 760, pos[1] * 550))
        sheet.save(output)
    print(f"RESULT PASS four real GUI screenshots -> {output}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
