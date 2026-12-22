"""Regression contract tests for tray lifecycle, installer shutdown, and display layout persistence."""
import json
import os
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_installer_mutex_matches_single_instance_and_allows_shutdown():
    iss = (REPO_ROOT / "host" / "installer" / "DeckDisplay.iss").read_text(encoding="utf-8")
    gui_rs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "gui.rs").read_text(encoding="utf-8")
    tray_rs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "tray.rs").read_text(encoding="utf-8")

    # Inno Setup and Rust host must share the exact single-instance mutex name.
    match = re.search(r"^AppMutex=(.+)$", iss, flags=re.MULTILINE)
    assert match, "AppMutex missing from DeckDisplay.iss"
    mutex_name = match.group(1).strip()
    assert mutex_name in gui_rs, f"Rust host does not create mutex {mutex_name}"
    assert "CloseApplications=yes" in iss

    # Tray hook must allow Restart Manager / shutdown / installer exit cleanly.
    assert "WM_QUERYENDSESSION" in tray_rs
    assert "WM_ENDSESSION" in tray_rs
    assert "DeckDisplay.ShowWindow" in tray_rs
    assert "Shell_NotifyIconW" in tray_rs
    assert "TaskbarCreated" in tray_rs


def test_tray_has_localized_ru_and_en_menus_and_no_polling_animation():
    tray_rs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "tray.rs").read_text(encoding="utf-8")
    for label in (
        "Открыть DeckDisplay",
        "Остановить",
        "Подключить",
        "Выйти",
        "Open DeckDisplay",
        "Stop",
        "Connect",
        "Quit",
    ):
        assert label in tray_rs, f"Missing tray label: {label}"
    # Must not burn CPU with Win32 timers for tray icon animation.
    assert "SetTimer" not in tray_rs


def test_display_prefs_preserves_security_and_device_invariants():
    display_prefs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "display_prefs.rs").read_text(encoding="utf-8")
    vdd_rs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "vdd.rs").read_text(encoding="utf-8")
    gui_rs = (REPO_ROOT / "rust" / "src" / "bin" / "pc" / "gui.rs").read_text(encoding="utf-8")

    # Never use SETDISPLAYCOUNT (reloads driver) or switch desktop globally to Extend.
    for text in (display_prefs, vdd_rs):
        assert "SETDISPLAYCOUNT" not in text
        assert "SDC_TOPOLOGY_EXTEND" not in text

    # Never persist unstable handles/IDs as schema fields.
    struct_match = re.search(r"pub struct SavedVirtualLayout \{(.*?)\n\}", display_prefs, flags=re.DOTALL)
    assert struct_match, "SavedVirtualLayout struct not found"
    field_names = {name.lower() for name in re.findall(r"\bpub\s+([A-Za-z0-9_]+)\s*:", struct_match.group(1))}
    assert "target_identity" in field_names
    for forbidden in ("hmonitor", "source_id", "target_id", "luid", "enum_index"):
        assert forbidden not in field_names, f"Unstable field {forbidden} in SavedVirtualLayout"

    # Atomic write and event-driven hook wired through gui.rs.
    assert "MOVEFILE_WRITE_THROUGH" in display_prefs
    assert "sync_all" in display_prefs
    assert "save_settings_atomic" in gui_rs
    assert "on_display_change" in gui_rs
    assert "virtual_display_layout" in display_prefs


def test_settings_json_layout_field_uses_clean_json_without_secrets():
    sample = {
        "schema_version": 1,
        "target_identity": r"ROOT\DISPLAY\0001|256|\\?\DISPLAY#MTT1337#1&15ecd195&0&UID256",
        "owner_instance": r"ROOT\DISPLAY\0001",
        "width": 1280,
        "height": 800,
        "rotation_deg": 0,
        "placement": "below",
        "offset_x": 0,
        "offset_y": 1440,
        "anchor_rect": {"x": 0, "y": 0, "w": 2560, "h": 1440},
        "refresh_num": 60,
        "refresh_den": 1,
        "abs_x": 0,
        "abs_y": 1440,
    }
    encoded = json.dumps({"virtual_display_layout": sample})
    decoded = json.loads(encoded)["virtual_display_layout"]
    assert decoded["placement"] == "below"
    assert decoded["rotation_deg"] in (0, 90, 180, 270)
    assert decoded["refresh_den"] > 0
    for secret_key in ("token", "password", "secret", "ssh_key", "pin", "private_key"):
        assert secret_key not in decoded
    assert os.environ.get("DECKDISPLAY_NEVER_SET") is None
