"""Builds the Windows release of DeckDisplay.

    # Install the Rust toolchain, then from the repository root:
    python host/build_windows.py

Result: dist/DeckDisplay/ (run DeckDisplay.exe from there), dist/DeckDisplay-Windows-x64.zip
(the same folder, to unpack anywhere) and - when Inno Setup is installed -
dist/DeckDisplay-Setup-x64.exe, the installer, which can also install the MttVDD driver
for Extend when the user opts in on the tasks page.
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

# The signed MttVDD driver is fetched at build time, pinned by archive and per-file
# SHA-256, and shipped with every Windows package for offline installation.
MTTVDD = {
    "name": "MttVDD 26.12.3 (INF 26.12.3.103)",
    "url": "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip",
    "sha256": "9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066",
    "files": {
        "MttVDD.cat": "ee3501e3120210e16cf198b57cac55b23f4ad41a58f597199d99c47d6a5f5ac8",
        "MttVDD.dll": "b0e39e6ea01171f1dca7b047d09100400f40883ce6a4fe1b37eb80ac095d7828",
        "MttVDD.inf": "2cb2bbf71a3174bc37e5e12be245eb8b767b6b3aac0ab2b36da55ccc61f943b9",
        "vdd_settings.xml": "f2d9d56cb62ab7f406b47b0c351aebe8b22486e7567953d591f69d439e03a535",
    },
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
2. On Windows choose Mirror (1) or Extend (2). Mirror needs no driver.
   Extend needs the bundled signed MttVDD 26.12.3 driver: tick \"Install the
   MttVDD driver for Extend mode\" in setup, or run elevated:
       DeckDisplay.exe --install-virtual-display
   Extend uses its dedicated monitor without VDC or environment variables.
   Windows may ask once to approve the SignPath Foundation publisher. No
   trusted certificates, Secure Boot or test mode settings are changed.
3. Press Connect (or enable Auto-connect). Stop ends the session and parks
   the virtual monitor; closing the window hides it to the notification area.
   Use the tray icon menu to connect, stop or quit. F8 writes diagnostics.json.

Keep DeckDisplay.exe and deckdisplay-video.exe together.

Project page, instructions, troubleshooting:
  https://github.com/Roskud/steamdeck-display

--------------------------------------------------------------------------

DeckDisplay {version} - Steam Deck как второй монитор
====================================================

1. На Steam Deck: установите и запустите DeckDisplay (см. страницу проекта).
2. На ПК выберите «Дублировать» (1) или «Расширить» (2). Для дублирования драйвер
   не нужен. Для «Расширить» нужен встроенный подписанный MttVDD 26.12.3:
   отметьте галочку «Установить драйвер MttVDD для режима „Расширить“» в
   установщике или запустите от имени администратора:
       DeckDisplay.exe --install-virtual-display
   Режим «Расширить» использует выделенный монитор без VDC и переменных
   окружения. Windows может один раз запросить подтверждение издателя
   SignPath Foundation. Доверенные сертификаты, Secure Boot и тестовый режим
   не изменяются.
3. Нажмите «Подключить» (или включите «Автоподключение»). «Стоп» завершает
   сеанс и паркует виртуальный монитор, а крестик скрывает окно в область
   уведомлений. Подключить, остановить или выйти можно через меню значка в трее.
   F8 сохраняет diagnostics.json.

Держите DeckDisplay.exe и deckdisplay-video.exe в одной папке.

Страница проекта, инструкция, решение проблем:
  https://github.com/Roskud/steamdeck-display
"""

NOTICES = """\
Third-party software shipped with DeckDisplay
=============================================

DeckDisplay itself is released under the MIT License (see LICENSE.txt).

DeckDisplay Video (deckdisplay-video.exe)
------------------------------------------
Windows Graphics Capture and Media Foundation are Windows components.
See RUST-NOTICES.txt for dependencies of the native helper.

Virtual Display Driver / MttVDD (drivers\\vdd)
-----------------------------------------------
The signed driver package, unmodified, as published at
{mttvdd_url}
Archive SHA-256: {mttvdd_sha256}. Every packaged file is checked again by its
own pinned SHA-256 before installation; Windows Authenticode must accept the
catalog and driver DLL. DeckDisplay never adds a trusted publisher and asks
SetupAPI to create only its dedicated root-enumerated device.

  Version: {mttvdd_name}
  Source:  https://github.com/VirtualDrivers/Virtual-Display-Driver
  License: MIT License, Copyright (c) 2024 Virtual Display

The MIT License, under which MttVDD is provided:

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

Noto Sans (embedded in DeckDisplay.exe as the cross-platform UI fallback font)
------------------------------------------------------------------------------
Copyright 2022 The Noto Project Authors (https://github.com/notofonts/latin-greek-cyrillic)
Licensed under the SIL Open Font License, Version 1.1; full text in NotoSans-OFL.txt.
On Windows the UI prefers the system Segoe UI font, which is not redistributed.
UI text rasterization uses the fontdue Rust crate (MIT OR Apache-2.0 OR Zlib).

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


def add_virtual_display(app_dir: str) -> None:
    """Ship the complete pinned MttVDD package for offline default installation."""
    dest = os.path.join(app_dir, "drivers", "vdd")
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(fetch(MTTVDD)) as archive:
        for name, expected in MTTVDD["files"].items():
            data = archive.read(name)
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected:
                raise SystemExit("%s has checksum %s, expected %s" % (name, actual, expected))
            with open(os.path.join(dest, name), "wb") as out:
                out.write(data)
    print("Pinned MttVDD package and all four file hashes verified")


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
    if deckdisplay_host.__version__ != version:
        print("VERSION (%s) and deckdisplay_host.__version__ (%s) differ" % (version, deckdisplay_host.__version__))
        return 1

    os.makedirs(os.path.join(HERE, "build"), exist_ok=True)
    shutil.rmtree(APP_DIR, ignore_errors=True)
    os.makedirs(APP_DIR)
    rust = os.path.join(ROOT, "rust")
    os.environ.setdefault("CMAKE_POLICY_VERSION_MINIMUM", "3.5")
    run(["cargo", "build", "--release", "--locked", "--bin", "DeckDisplay"], cwd=rust)
    target = os.environ.get("CARGO_TARGET_DIR", os.path.join(rust, "target"))
    shutil.copy2(os.path.join(target, "release", "DeckDisplay.exe"), APP_DIR)
    shutil.copy2(os.path.join(ROOT, "rust", "fonts", "OFL.txt"), os.path.join(APP_DIR, "NotoSans-OFL.txt"))

    native = os.path.join(HERE, "native")
    run(["cargo", "build", "--release", "--locked"], cwd=native)
    target = os.environ.get("CARGO_TARGET_DIR", os.path.join(native, "target"))
    shutil.copy2(os.path.join(target, "release", "deckdisplay-video.exe"), APP_DIR)
    run([sys.executable, os.path.join(native, "notices.py"), APP_DIR], cwd=native)
    add_virtual_display(APP_DIR)
    with open(os.path.join(APP_DIR, "THIRD-PARTY-NOTICES.txt"), "w", encoding="utf-8") as fh:
        fh.write(NOTICES.format(
            mttvdd_url=MTTVDD["url"], mttvdd_sha256=MTTVDD["sha256"], mttvdd_name=MTTVDD["name"]))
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
    print("built %s (%.1f MB) with %s" % (ZIP_PATH, size, "Media Foundation"))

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
