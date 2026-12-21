"""Collect the licence texts for the exact locked native dependency graph."""
import json
from pathlib import Path
import subprocess
import sys

metadata = json.loads(subprocess.check_output([
    "cargo", "metadata", "--locked", "--format-version", "1",
    "--filter-platform", "x86_64-pc-windows-msvc",
]))
with (Path(sys.argv[1]) / "RUST-NOTICES.txt").open("w", encoding="utf-8") as out:
    for pkg in metadata["packages"]:
        name = pkg["name"]
        if name == "deckdisplay-video":
            continue
        print(name, pkg["version"], pkg["license"], pkg.get("repository"), file=out)
        folder = Path(pkg["manifest_path"]).parent
        files = sorted(p for p in folder.iterdir() if p.is_file()
                       and p.name.upper().startswith(("LICENSE", "LICENCE", "COPYING", "NOTICE")))
        if name == "windows-capture" and not files:
            files = [Path("windows-capture-LICENSE")]
        if not files:
            raise RuntimeError(f"No licence for {name}")
        for path in files:
            print(path.read_text(encoding="utf-8"), file=out)
