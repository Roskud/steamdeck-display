"""Builds the Windows release of DeckDisplay.

    python -m pip install -r requirements.txt pyinstaller
    python build_windows.py

Result: dist/DeckDisplay/ (run DeckDisplay.exe from there), dist/DeckDisplay-Windows-x64.zip
(the same folder, to unpack anywhere) and - when Inno Setup is installed -
dist/DeckDisplay-Setup-x64.exe, the installer, which also sets up the virtual display.
"""
import glob
import hashlib
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DIST = os.path.join(HERE, "dist")
APP_DIR = os.path.join(DIST, "DeckDisplay")
ZIP_PATH = os.path.join(DIST, "DeckDisplay-Windows-x64.zip")
SETUP_PATH = os.path.join(DIST, "DeckDisplay-Setup-x64.exe")

# The virtual display is Parsec's driver: its installer is fetched from Parsec at build time
# and shipped unmodified once its signature checks out (add_parsec_driver). Also shipped:
# the tool that takes away the driver earlier versions installed (MttVDD) - fetched as
# released, unmodified, and checked against this checksum.
NEFCON = {
    "name": "nefcon 1.14.0",
    "url": "https://github.com/nefarius/nefcon/releases/download/v1.14.0/nefcon_v1.14.0.zip",
    "sha256": "a15557da24a9efca203158de3b43b0eaf982db231f0194031f1ed428bc13e669",
    "files": {"x64/nefconc.exe": "nefconc.exe"},
}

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
2. On this PC: run DeckDisplay.exe. Connect the Deck with a USB-C cable or
   keep both on the same network: it is found and streaming starts by itself.
3. To make the Deck a separate second screen (not a copy of the main one),
   press "Install the virtual display" in the program (the Parsec virtual
   display driver comes with it, in the drivers folder).

Keep this folder together: DeckDisplay.exe needs ffmpeg.exe, _internal and
drivers.

Project page, instructions, troubleshooting:
  https://github.com/Roskud/steamdeck-display

--------------------------------------------------------------------------

DeckDisplay {version} - Steam Deck как второй монитор
====================================================

1. На Steam Deck: установите и запустите DeckDisplay (см. страницу проекта).
2. На этом ПК: запустите DeckDisplay.exe. Соедините Deck кабелем USB-C или
   оставьте оба устройства в одной сети: программа найдёт Deck и начнёт
   трансляцию сама.
3. Чтобы Deck стал отдельным вторым экраном (а не копией основного),
   нажмите в программе «Установить виртуальный дисплей» (драйвер
   виртуального дисплея Parsec лежит в папке drivers).

Не разделяйте папку: DeckDisplay.exe нужны ffmpeg.exe, _internal и drivers.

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

Parsec Virtual Display Driver (drivers\\parsec-vdd-0.45.0.0.exe)
---------------------------------------------------------------
Parsec's own driver installer, unmodified, as published at
{parsec_url}
(SHA-256 {parsec_sha256}). It is run only when you ask for the virtual
display (in the installer or in the program), and only after Windows has confirmed its
signature by Parsec Cloud, Inc. The driver is Parsec's software under Parsec's terms
(https://parsec.app). DeckDisplay talks to it the way
https://github.com/nomi-san/parsec-vdd documents (core/parsec-vdd.h, BSD-style licence,
Copyright (c) 2023 Nguyen Duy).

nefcon (drivers\\vdd\\nefconc.exe)
---------------------------------
The driver tool by Nefarius, unmodified; it removes the virtual display driver
(Virtual Display Driver, MttVDD) that DeckDisplay 2.1 and older installed.

  Version: {nefcon_name}
  Source:  https://github.com/nefarius/nefcon
  License: MIT License, Copyright (c) 2022-2026 Nefarius Software Solutions e.U.

The MIT License, under which nefcon is provided:

  Permission is hereby granted, free of charge, to any person obtaining a copy of this
  software and associated documentation files (the "Software"), to deal in the Software
  without restriction, including without limitation the rights to use, copy, modify,
  merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
  permit persons to whom the Software is furnished to do so, subject to the following
  conditions: The above copyright notice and this permission notice shall be included
  in all copies or substantial portions of the Software.

  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
  INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
  PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
  HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
  CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE
  OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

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


def fetch(item) -> str:
    """Downloads one pinned third-party archive (once) and checks it against its checksum."""
    folder = os.path.join(HERE, "build", "downloads")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, item["url"].rsplit("/", 1)[1])
    if not os.path.exists(path):
        print("downloading", item["url"], flush=True)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(item["url"], timeout=120) as response, open(path + ".part", "wb") as out:
                    shutil.copyfileobj(response, out)
                os.replace(path + ".part", path)
                break
            except OSError as exc:
                if attempt == 2:
                    raise
                print("  retrying after: %s" % exc, flush=True)
    with open(path, "rb") as fh:
        actual = hashlib.sha256(fh.read()).hexdigest()
    if item.get("sha256") and actual != item["sha256"]:
        os.remove(path)
        raise SystemExit("%s has checksum %s, expected %s" % (os.path.basename(path), actual, item["sha256"]))
    return path


def add_parsec_driver(app_dir: str) -> str:
    """Puts Parsec's own, unmodified driver installer into <app>/drivers, so that installing
    the virtual display needs no download (Parsec's server is not reachable everywhere).
    It must carry a signature by Parsec that Windows trusts - checked here and again before
    it is run on a PC."""
    from deckdisplay_host.parsecvdd import INSTALLER_NAME, INSTALLER_URL, SIGNERS, signature
    path = fetch({"url": INSTALLER_URL})
    trusted, signer = signature(path)
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    print("Parsec driver installer: %s, %s, signed by %s" % (digest, "trusted" if trusted else "NOT trusted", signer))
    if not (trusted and any(name.lower() in signer.lower() for name in SIGNERS)):
        raise SystemExit("the downloaded Parsec driver installer is not signed by Parsec")
    os.makedirs(os.path.join(app_dir, "drivers"), exist_ok=True)
    shutil.copy2(path, os.path.join(app_dir, "drivers", INSTALLER_NAME))
    return digest


def add_virtual_display(app_dir: str) -> None:
    """Puts the tool that removes the old virtual display driver into <app>/drivers/vdd."""
    dest = os.path.join(app_dir, "drivers", "vdd")
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(fetch(NEFCON)) as archive:
        for member, name in NEFCON["files"].items():
            with archive.open(member) as source, open(os.path.join(dest, name), "wb") as out:
                shutil.copyfileobj(source, out)


def find_inno_setup() -> str:
    found = shutil.which("iscc") or shutil.which("ISCC")
    if found:
        return found
    for pattern in (r"C:\Program Files (x86)\Inno Setup*\ISCC.exe", r"C:\Program Files\Inno Setup*\ISCC.exe"):
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[-1]
    return ""


def main() -> int:
    if sys.platform != "win32":
        print("The Windows release has to be built on Windows.")
        return 1
    version = open(os.path.join(ROOT, "VERSION"), encoding="utf-8").read().strip()
    sys.path.insert(0, HERE)
    import deckdisplay_host
    from deckdisplay_host.parsecvdd import INSTALLER_URL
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
    add_virtual_display(APP_DIR)
    parsec_sha256 = add_parsec_driver(APP_DIR)
    with open(os.path.join(APP_DIR, "THIRD-PARTY-NOTICES.txt"), "w", encoding="utf-8") as fh:
        fh.write(NOTICES.format(ffmpeg_version=ffmpeg_version, ffmpeg_configuration=configuration,
                                parsec_url=INSTALLER_URL, parsec_sha256=parsec_sha256, nefcon_name=NEFCON["name"]))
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

    compiler = find_inno_setup()
    if not compiler:
        print("Inno Setup is not installed: no installer built (https://jrsoftware.org/isinfo.php)")
        return 2 if "--installer" in sys.argv else 0
    if os.path.exists(SETUP_PATH):
        os.remove(SETUP_PATH)
    run([compiler, "/Qp", "/DAppVersion=" + version, "/DSourceDir=" + APP_DIR, "/DOutputDir=" + DIST,
         os.path.join(HERE, "installer", "DeckDisplay.iss")], cwd=HERE)
    print("built %s (%.1f MB)" % (SETUP_PATH, os.path.getsize(SETUP_PATH) / (1024 * 1024)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
