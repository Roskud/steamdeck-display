"""Interface texts in English and Russian."""
from __future__ import annotations

import locale
import os
import sys
from typing import Dict, Tuple

_lang = "en"

# key -> (English, Russian)
_STRINGS: Dict[str, Tuple[str, str]] = {
    # ---- sent to the client and shown on its screen -----------------------------------
    "status_starting": ("Starting the stream…", "Запуск трансляции…"),
    "status_restarting": ("Restarting the stream…", "Перезапуск трансляции…"),
    "status_no_display": ("The PC has no display to show", "На ПК нет дисплея для показа"),
    "status_capture_failed": ("The PC screen cannot be captured right now (locked?)",
                              "Экран ПК сейчас недоступен для захвата (заблокирован?)"),

    # ---- log ----------------------------------------------------------------------------
    "display_stalled": ("Windows could not finish a display request. Auto-connect is off. Restart DeckDisplay before reconnecting.",
                        "Windows не завершила запрос к экрану. Автоподключение выключено. Перед подключением перезапустите DeckDisplay."),
    "capture_stalled": ("Virtual screen unavailable. Stream stopped and auto-connect disabled.",
                        "Виртуальный экран недоступен. Трансляция остановлена, автоподключение отключено."),
    "end_capture_stalled": ("Virtual capture stalled", "Захват виртуального экрана перестал выдавать кадры"),
    "ui_stalled": ("Window stopped responding. Stream stopped and auto-connect disabled.",
                   "Окно перестало отвечать. Трансляция остановлена, автоподключение отключено."),
    "log_ffmpeg_missing": ("FFmpeg was not found. It ships with DeckDisplay - re-download the program, or set the "
                           "path to ffmpeg.exe in the settings.",
                           "FFmpeg не найден. Он входит в комплект DeckDisplay — скачайте программу заново или "
                           "укажите путь к ffmpeg.exe в настройках."),
    "log_ffmpeg_found": ("FFmpeg %s: %s", "FFmpeg %s: %s"),
    "log_vd_plugged": ("Virtual display plugged in: %s, %s", "Виртуальный экран подключён: %s, %s"),
    "log_vd_unplugged": ("Virtual display unplugged", "Виртуальный экран отключён"),
    "log_vd_failed": ("The virtual display could not be plugged in (%s)",
                      "Не удалось подключить виртуальный экран (%s)"),
    "log_vd_mode": ("The virtual display did not switch to %s (code %d)", "Виртуальный экран не переключился на %s (код %d)"),
    "log_connected": ("Connected to %s (%s, %dx%d @ %d Hz) over %s", "Подключено к %s (%s, %dx%d @ %d Гц): %s"),
    "log_switch_to_cable": ("The Steam Deck is now plugged in by USB cable: moving the stream onto the cable",
                            "Steam Deck подключён кабелем USB: переношу трансляцию на кабель"),
    "log_switch_link": ("Moving the stream to the chosen connection: %s", "Переношу трансляцию на выбранное подключение: %s"),
    "log_link_unavailable": ("The Steam Deck cannot be reached the chosen way (%s) right now: waiting for it",
                             "Steam Deck сейчас недоступен выбранным способом (%s): жду"),
    "link_usb": ("USB cable", "кабель USB"),
    "link_wifi": ("Wi-Fi", "Wi-Fi"),
    "link_ethernet": ("Ethernet", "Ethernet"),
    "link_network": ("network", "сеть"),
    "link_local": ("this computer", "этот компьютер"),
    "link_mode_usb": ("USB cable only", "только кабель USB"),
    "link_mode_network": ("network only (Wi-Fi, Ethernet)", "только сеть (Wi-Fi, Ethernet)"),
    "log_streaming": ("Streaming %dx%d @ %d fps, %.0f Mbit/s - %s", "Трансляция %dx%d @ %d кадр/с, %.0f Мбит/с — %s"),
    "log_pipeline_failed": ("\"%s\" did not work (%s) - trying the next method",
                            "«%s» не заработал (%s) — пробую следующий способ"),
    "log_capture_restart": ("Screen capture stopped (%s) - restarting", "Захват экрана прервался (%s) — перезапуск"),
    "log_no_capture": ("No capture method works right now (is the screen locked?). Retrying…",
                       "Сейчас не работает ни один способ захвата (экран заблокирован?). Повтор…"),
    "log_encoder_outgrew": ("The encoder was restarted: %s, far more than it should need",
                            "Кодировщик перезапущен: %s — это намного больше, чем ему нужно"),
    "log_bitrate_raised": ("Connection stable. Bitrate raised to %.1f Mbit/s",
                           "Связь стабильна. Битрейт повышен до %.1f Мбит/с"),
    "log_bitrate_reduced": ("The network cannot keep up - bitrate lowered to %.0f Mbit/s",
                            "Сеть не успевает — битрейт снижен до %.0f Мбит/с"),
    "end_stopped": ("Streaming stopped", "Трансляция остановлена"),
    "end_client_quit": ("DeckDisplay was closed on the Steam Deck", "DeckDisplay на Steam Deck закрыт"),
    "end_client_disconnect": ("Disconnected from the Steam Deck's menu. Press Start to connect again.",
                              "Отключено из меню на Steam Deck. Нажмите «Старт», чтобы подключиться снова."),
    "end_busy": ("The Steam Deck is already showing another computer", "Steam Deck уже показывает другой компьютер"),
    "end_protocol": ("The versions on the PC and on the Steam Deck do not match - update both",
                     "Версии программы на ПК и на Steam Deck не совпадают — обновите обе"),
    "end_lost": ("Connection to the Steam Deck was lost", "Связь со Steam Deck потеряна"),
    "end_connect_failed": ("Could not connect to the Steam Deck", "Не удалось подключиться к Steam Deck"),
}


def set_language(lang: str) -> None:
    global _lang
    _lang = "ru" if str(lang).lower().startswith("ru") else "en"


def language() -> str:
    return _lang


def detect_language() -> str:
    """The language of the Windows interface (or the locale elsewhere): "ru" or "en"."""
    if sys.platform == "win32":
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "ru" if (lang_id & 0x3FF) == 0x19 else "en"
        except (AttributeError, OSError):
            pass
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(var, "")
        if value:
            return "ru" if value.lower().startswith("ru") else "en"
    try:
        code = locale.getlocale()[0] or ""
    except ValueError:
        code = ""
    return "ru" if code.lower().startswith("ru") else "en"


def register(strings: Dict[str, Tuple[str, str]]) -> None:
    """Lets other modules (the window) add their own texts."""
    _STRINGS.update(strings)


def tr(key: str) -> str:
    pair = _STRINGS.get(key)
    if pair is None:
        return key
    return pair[1] if _lang == "ru" else pair[0]
