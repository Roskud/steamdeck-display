# -*- mode: python ; coding: utf-8 -*-
# PyInstaller recipe for DeckDisplay.exe. Use build_windows.py, which also adds deckdisplay-video.exe
# and the notices, rather than running PyInstaller on this file directly.
import os

from PyInstaller.utils.hooks import collect_data_files

datas = [(os.path.join(SPECPATH, "deckdisplay_host", "assets"), os.path.join("deckdisplay_host", "assets"))]
datas += collect_data_files("customtkinter")
version_file = os.path.join(SPECPATH, "build", "version_info.txt")

a = Analysis(
    [os.path.join(SPECPATH, "run_host.pyw")],
    pathex=[SPECPATH],
    binaries=[],
    datas=datas,
    hiddenimports=["pystray._win32"],
    # deckdisplay-video.exe is shipped once, next to DeckDisplay.exe, instead of inside this package.
    excludes=["imageio_ffmpeg", "numpy", "pytest", "setuptools", "pip"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DeckDisplay",
    console=False,
    upx=False,
    icon=os.path.join(SPECPATH, "deckdisplay_host", "assets", "icon.ico"),
    manifest=os.path.join(SPECPATH, "DeckDisplay.manifest"),
    version=version_file if os.path.exists(version_file) else None,
)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="DeckDisplay")
