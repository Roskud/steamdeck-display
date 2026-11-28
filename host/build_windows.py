"""Builds the Windows release of DeckDisplay.

    python -m pip install -r requirements.txt pyinstaller
    python build_windows.py

Result: dist/DeckDisplay/ (run DeckDisplay.exe from there) and
dist/DeckDisplay-Windows-x64.zip (what gets published).
"""
import os
import shutil
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(HERE, "dist")
APP_DIR = os.path.join(DIST, "DeckDisplay")
ZIP_PATH = os.path.join(DIST, "DeckDisplay-Windows-x64.zip")

VERSION_INFO = """\
VSVersionInfo(
  ffi=FixedFileInfo(filevers=({v}, 0), prodvers=({v}, 0), mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'DeckDisplay Project'),
      StringStruct('FileDescription', 'DeckDisplay - Steam Deck as a second monitor'),
      StringStruct('FileVersion', '{version}'),
      StringStruct('InternalName', 'DeckDisplay'),
      StringStruct('LegalCopyright', 'MIT License'),
      StringStruct('OriginalFilename', 'DeckDisplay.exe'),
      StringStruct('ProductName', 'DeckDisplay'),
      StringStruct('ProductVersion', '{version}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""

README_TXT = """\
DeckDisplay {version} - Steam Deck as a second monitor
=====================================================

1. On the Steam Deck: install and start DeckDisplay (see the project page).
2. On this PC: run DeckDisplay.exe. It finds the Steam Deck on the network
   and starts streaming by itself.

Keep this folder together: DeckDisplay.exe needs ffmpeg.exe and _internal.

Project page, instructions, troubleshooting:
  https://github.com/Roskud/steamdeck-display

--------------------------------------------------------------------------

DeckDisplay {version} - Steam Deck как второй монитор
====================================================

1. На Steam Deck: установите и запустите DeckDisplay (см. страницу проекта).
2. На этом ПК: запустите DeckDisplay.exe. Программа сама найдёт Steam Deck
   в сети и начнёт трансляцию.

Не разделяйте папку: DeckDisplay.exe нужны ffmpeg.exe и _internal.

Страница проекта, инструкция, решение проблем:
  https://github.com/Roskud/steamdeck-display
"""

NOTICES = """\
Third-party software shipped with DeckDisplay
=============================================

DeckDisplay itself is released under the MIT License (see LICENSE.txt).

FFmpeg (ffmpeg.exe)
-------------------
ffmpeg.exe is an unmodified build of FFmpeg, run by DeckDisplay as a separate program
for screen capture and video encoding. This build is licensed under the GNU General
Public License version 3 (it includes GPL components such as x264).

  Build:   {ffmpeg_version}
  Source:  https://ffmpeg.org/download.html  and  https://www.gyan.dev/ffmpeg/builds/
  License: https://www.gnu.org/licenses/gpl-3.0.html

{ffmpeg_configuration}

Python packages (inside _internal)
----------------------------------
  Python            PSF License             https://www.python.org
  customtkinter     MIT License             https://github.com/TomSchimansky/CustomTkinter
  pystray           LGPL-3.0                https://github.com/moses-palmer/pystray
  Pillow            MIT-CMU License         https://python-pillow.org
  psutil            BSD-3-Clause            https://github.com/giampaolo/psutil
  darkdetect        BSD-3-Clause            https://github.com/albertosottile/darkdetect
  PyInstaller       GPL-2.0 with a bootloader exception that permits distributing
                    the bundled program under any license   https://pyinstaller.org
"""


def run(cmd, **kwargs):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kwargs)


def main() -> int:
    if sys.platform != "win32":
        print("The Windows release has to be built on Windows.")
        return 1
    version = open(os.path.join(ROOT, "VERSION"), encoding="utf-8").read().strip()
    sys.path.insert(0, HERE)
    import deckdisplay_host
    if deckdisplay_host.__version__ != version:
        print("VERSION (%s) and deckdisplay_host.__version__ (%s) differ" % (version, deckdisplay_host.__version__))
        return 1

    os.makedirs(os.path.join(HERE, "build"), exist_ok=True)
    numbers = ", ".join((version.split(".") + ["0", "0", "0"])[:3])
    with open(os.path.join(HERE, "build", "version_info.txt"), "w", encoding="utf-8") as fh:
        fh.write(VERSION_INFO.format(v=numbers, version=version))

    shutil.rmtree(APP_DIR, ignore_errors=True)
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", DIST,
         "--workpath", os.path.join(HERE, "build"), os.path.join(HERE, "DeckDisplay.spec")], cwd=HERE)

    import imageio_ffmpeg
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    shutil.copy2(ffmpeg, os.path.join(APP_DIR, "ffmpeg.exe"))
    banner = subprocess.run([ffmpeg, "-hide_banner", "-version"], capture_output=True, text=True).stdout.splitlines()
    ffmpeg_version = banner[0] if banner else "unknown"
    configuration = next((line for line in banner if line.startswith("configuration:")), "")
    with open(os.path.join(APP_DIR, "THIRD-PARTY-NOTICES.txt"), "w", encoding="utf-8") as fh:
        fh.write(NOTICES.format(ffmpeg_version=ffmpeg_version, ffmpeg_configuration=configuration))
    shutil.copy2(os.path.join(ROOT, "LICENSE"), os.path.join(APP_DIR, "LICENSE.txt"))
    with open(os.path.join(APP_DIR, "README.txt"), "w", encoding="utf-8-sig") as fh:
        fh.write(README_TXT.format(version=version))

    if os.path.exists(ZIP_PATH):
        os.remove(ZIP_PATH)
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for folder, _dirs, files in os.walk(APP_DIR):
            for name in files:
                path = os.path.join(folder, name)
                archive.write(path, os.path.join("DeckDisplay", os.path.relpath(path, APP_DIR)))
    size = os.path.getsize(ZIP_PATH) / (1024 * 1024)
    print("built %s (%.1f MB) with %s" % (ZIP_PATH, size, ffmpeg_version))
    return 0


if __name__ == "__main__":
    sys.exit(main())
