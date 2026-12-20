"""The DeckDisplay window (customtkinter) and its notification-area icon."""
from __future__ import annotations

import contextlib
import io
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Dict, List, Optional

import customtkinter as ctk

from . import APP_NAME, __version__, autostart, i18n, update
from .discovery import Device
from .displays import Display
from .i18n import tr
from .service import HostService
from .settings import Settings, config_dir
from .tray import Tray

log = logging.getLogger("deckdisplay.gui")

VDD_URL = "https://github.com/nomi-san/parsec-vdd#readme"
PROJECT_URL = "https://github.com/Roskud/steamdeck-display"

from . import theme  # noqa: E402
from .theme import (ACCENT, ACCENT_HOVER, ACCENT_ICON, ACCENT_SOFT, ACCENT_SOFT_BORDER, AMBER, BG, CARD,  # noqa: E402
                    CARD_BORDER, DIM, FAINT, FIELD, FIELD_BORDER, FIELD_HOVER, FONT_FAMILY, GREEN, GREEN_BADGE,
                    GREEN_SOFT, GREEN_SOFT_BORDER, LOG_BG, RED, SEPARATOR, TEXT)

CARD_ALT = FIELD


def font(size: int, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_FAMILY, size=size, weight=weight)


_ICONS: Dict[tuple, ctk.CTkImage] = {}


def icon(name: str, colour: str = TEXT, size: int = 18) -> ctk.CTkImage:
    """A line icon from theme.py, drawn at three times its size so it stays sharp on high-DPI screens."""
    key = (name, colour, size)
    if key not in _ICONS:
        image = theme.icon_image(name, colour, size * 3)
        _ICONS[key] = ctk.CTkImage(light_image=image, dark_image=image, size=(size, size))
    return _ICONS[key]


class Segmented:
    """A row of buttons where one is chosen, each with an optional icon - the reference's toggle."""

    def __init__(self, parent, options, value, command, height: int = 38, size: int = 14) -> None:
        self._command = command
        self.frame = ctk.CTkFrame(parent, fg_color=FIELD, corner_radius=11, border_width=1, border_color=FIELD_BORDER)
        self._buttons = {}
        for item, label, glyph in options:
            button = ctk.CTkButton(self.frame, text=label, height=height - 8, corner_radius=8, font=font(size),
                                   fg_color="transparent", hover_color=FIELD_HOVER, text_color=DIM, compound="left",
                                   width=10, command=lambda v=item: self._pressed(v))
            button.pack(side="left", padx=3, pady=3)
            self._buttons[item] = (button, glyph)
        self.value = None
        self.set(value)

    def set(self, value) -> None:
        if value not in self._buttons:
            value = next(iter(self._buttons))
        self.value = value
        for item, (button, glyph) in self._buttons.items():
            chosen = item == value
            button.configure(fg_color=ACCENT if chosen else "transparent", hover_color=ACCENT_HOVER if chosen else FIELD_HOVER,
                             text_color=TEXT if chosen else DIM,
                             image=icon(glyph, TEXT if chosen else DIM, size=17) if glyph else None)
            button.configure(width=54 if glyph is None else 124)

    def _pressed(self, value) -> None:
        if value != self.value:
            self.set(value)
            self._command(value)

i18n.register({
    "subtitle": ("Second monitor on your Steam Deck", "Второй монитор на Steam Deck"),
    "auto_update": ("Update on exit", "Обновлять при выходе"),
    "check_updates": ("Check for updates", "Проверить обновления"),
    "checking": ("Checking…", "Проверяю…"),
    "up_to_date": ("You're up to date", "Установлена последняя версия"),
    "check_failed": ("Check failed. Try again.", "Не удалось проверить. Повторите позже."),
    "update_ready": ("Version %s will install on exit", "Версия %s установится при выходе"),
    "available": ("Version %s is available", "Доступна версия %s"),
    "get_update": ("Open release", "Открыть релиз"),
    "install_exit": ("Install and quit", "Установить и выйти"),
    "confirm_update": ("Quit DeckDisplay and install %s? This will stop streaming.",
                       "Выйти из DeckDisplay и установить %s? Трансляция остановится."),
    "status_online": ("CONNECTED", "ПОДКЛЮЧЕНО"),
    "status_idle": ("STANDBY", "ОЖИДАНИЕ"),
    "status_busy": ("CONNECTING", "ПОДКЛЮЧЕНИЕ"),
    "status_error": ("NEEDS ATTENTION", "ТРЕБУЕТСЯ ВНИМАНИЕ"),
    "vd_recovered": ("Unclean shutdown. Auto-connect and virtual display are off. Select a screen before connecting.",
                     "После сбоя автоподключение и виртуальный экран отключены. Выберите экран перед подключением."),
    "mirror_hint": ("The Deck will mirror the selected screen.", "Deck будет показывать копию выбранного экрана."),
    "tab_main": ("Main", "Главная"),
    "tab_settings": ("Settings", "Настройки"),
    "tab_log": ("Log", "Журнал"),
    "start": ("Connect", "Подключить"),
    "stop": ("Stop", "Остановить"),
    "state_display_stalled": ("Display error · Restart DeckDisplay", "Сбой экрана · Перезапустите DeckDisplay"),
    "state_idle": ("Ready to connect", "Готов к подключению"),
    "state_searching": ("Looking for Steam Deck…", "Поиск Steam Deck…"),
    "state_searching_usb": ("Waiting for a Steam Deck on the USB cable…", "Жду Steam Deck по кабелю USB…"),
    "state_searching_network": ("Looking for a Steam Deck on the network…", "Поиск Steam Deck в сети…"),
    "state_connecting": ("Connecting to %s…", "Подключение к %s…"),
    "state_starting": ("Starting the stream…", "Запуск трансляции…"),
    "state_streaming": ("Streaming to %s  ·  %s", "Идёт трансляция на %s  ·  %s"),
    "state_no_ffmpeg": ("FFmpeg not found", "FFmpeg не найден"),
    "card_device": ("Steam Deck", "Steam Deck"),
    "device_none": ("Open DeckDisplay on your Steam Deck",
                    "Запустите DeckDisplay на Steam Deck"),
    "dev_cable": ("USB cable", "кабель USB"),
    "dev_network": ("network", "сеть"),
    "dev_both": ("USB cable + network", "кабель USB + сеть"),
    "link_label": ("Connection", "Подключение"),
    "link_auto": ("Automatic", "Авто"),
    "link_usb_only": ("USB cable", "Кабель USB"),
    "link_network_only": ("Wi-Fi / network", "Wi-Fi / сеть"),
    "link_hint_auto": ("USB takes priority, then Wi-Fi or Ethernet.", "Сначала USB, затем Wi-Fi или Ethernet."),
    "link_hint_usb": ("Only connect via USB.", "Только подключение по USB."),
    "link_hint_network": ("Use Wi-Fi or Ethernet even when plugged in.", "Wi-Fi или Ethernet, даже если подключён USB."),
    "link_missing_usb": ("The Steam Deck is not reachable by cable right now: check the cable and that the USB link "
                         "is enabled on the Deck.",
                         "По кабелю Steam Deck сейчас не виден: проверьте кабель и что на Deck включена USB-связь."),
    "link_missing_network": ("The Steam Deck is not reachable over the network right now (only by cable).",
                             "По сети Steam Deck сейчас не виден (только по кабелю)."),
    "device_auto": ("First one found", "Первое найденное"),
    "manual_label": ("IP address", "По IP"),
    "manual_placeholder": ("for example 192.168.1.50", "например 192.168.1.50"),
    "connect": ("Connect", "Подключить"),
    "card_display": ("Screen to show", "Что показывать"),
    "display_auto": ("Automatic · Prefer virtual display",
                     "Авто · Сначала виртуальный экран"),
    "display_primary": ("main", "основной"),
    "display_virtual": ("virtual", "виртуальный"),
    "refresh": ("Refresh", "Обновить"),
    "display_hint": ("Add a virtual display to extend your desktop.", "Для второго рабочего стола нужен виртуальный экран."),
    "display_help": ("How to add one", "Как его добавить"),
    "display_hint_ok": ("Drag windows onto the Deck.", "Перетащите нужные окна на Deck."),
    "vdd_about": ("Virtual display…", "Виртуальный дисплей…"),
    "vdd_install": ("Add display", "Добавить экран"),
    "vdd_remove": ("Remove the virtual display", "Удалить виртуальный дисплей"),
    "vdd_working": ("Working… Windows will ask for permission.", "Выполняю… Windows запросит разрешение."),
    "vdd_res_installed": ("The virtual display is installed: Windows has one more monitor, and it is selected automatically.",
                          "Виртуальный дисплей установлен: в Windows появился ещё один монитор, он выбирается автоматически."),
    "vdd_res_present": ("The virtual display is already installed.", "Виртуальный дисплей уже установлен."),
    "vdd_res_removed": ("The virtual display is removed.", "Виртуальный дисплей удалён."),
    "vdd_res_absent": ("There is no virtual display to remove.", "Виртуального дисплея нет — удалять нечего."),
    "vdd_res_not_ours": ("This virtual display was not installed by DeckDisplay, so it is left in place.",
                         "Этот виртуальный дисплей установлен не DeckDisplay, поэтому он оставлен."),
    "vdd_res_not_admin": ("Windows did not grant permission (the question was declined).",
                          "Windows не дала разрешения (запрос был отклонён)."),
    "vdd_res_no_files": ("This copy of DeckDisplay has no driver installer, and Parsec's server could not be reached. "
                         "Use the full installer (DeckDisplay-Setup-x64.exe) from the release page.",
                         "В этой копии DeckDisplay нет установщика драйвера, а сервер Parsec недоступен. "
                         "Воспользуйтесь полным установщиком (DeckDisplay-Setup-x64.exe) со страницы релиза."),
    "vdd_res_untrusted": ("The driver installer is not signed by Parsec (or Windows does not trust it), so it was not run.",
                          "Установщик драйвера не подписан Parsec (или Windows не доверяет подписи), поэтому он не запущен."),
    "vdd_res_failed": ("That did not work; the details are in the Log tab.",
                       "Не получилось; подробности — на вкладке «Журнал»."),
    "card_now": ("Live stream", "Трансляция"),
    "now_idle": ("Nothing is being streamed.", "Трансляция не идёт."),
    "now_active": ("Active", "Активно"),
    "now_fps": ("%.0f fps", "%.0f кадр/с"),
    "now_on_deck": ("On the Deck: %(cfps)s fps  ·  latency %(lat)s ms  ·  network %(rtt).1f ms  ·  %(mbit).1f Mbit/s  ·  decoder %(dec)s",
                    "На Deck: %(cfps)s кадр/с  ·  задержка %(lat)s мс  ·  сеть %(rtt).1f мс  ·  %(mbit).1f Мбит/с  ·  декодер %(dec)s"),
    "state_streaming_short": ("%s  ·  %s", "%s  ·  %s"),
    "now_link": ("Connection: %s  (%s)", "Подключение: %s  (%s)"),
    "now_line1": ("%(fps).0f fps  ·  %(mbit).1f Mbit/s  ·  %(size)s  ·  %(pipeline)s",
                  "%(fps).0f кадр/с  ·  %(mbit).1f Мбит/с  ·  %(size)s  ·  %(pipeline)s"),
    "now_line2": ("On the Deck: %(cfps)s fps  ·  latency %(lat)s ms  ·  network %(rtt).1f ms  ·  decoder %(dec)s",
                  "На Deck: %(cfps)s кадр/с  ·  задержка %(lat)s мс  ·  сеть %(rtt).1f мс  ·  декодер %(dec)s"),
    "sec_quality": ("Picture", "Изображение"),
    "fps": ("Frame rate", "Частота кадров"),
    "auto": ("Auto", "Авто"),
    "bitrate": ("Bitrate", "Битрейт"),
    "bitrate_value": ("%d Mbit/s", "%d Мбит/с"),
    "cursor": ("Show pointer", "Показывать курсор"),
    "sec_input": ("Control from the Deck", "Управление с Deck"),
    "touch": ("Touch screen", "Касания"),
    "touch_touch": ("Windows touch", "Касания Windows"),
    "touch_mouse": ("Acts as mouse", "Как мышь"),
    "touch_off": ("Off", "Выключен"),
    "allow_input": ("Mouse and keyboard", "Мышь и клавиатура"),
    "sec_app": ("Program", "Программа"),
    "auto_connect": ("Auto-connect", "Автоподключение"),
    "autostart": ("Start with Windows", "Запуск с Windows"),
    "minimize_to_tray": ("Close to tray", "При закрытии сворачивать в трей"),
    "virtual_display": ("Virtual screen for Deck", "Виртуальный экран для Deck"),
    "start_minimized": ("Start minimised", "Запускаться свёрнутой"),
    "language": ("Language", "Язык"),
    "language_note": ("Restart to apply", "После перезапуска"),
    "diagnostics": ("Run diagnostics", "Диагностика"),
    "open_folder": ("Open log folder", "Папка журнала"),
    "copy": ("Copy", "Копировать"),
    "clear": ("Clear", "Очистить"),
    "copied": ("Log copied to the clipboard.", "Журнал скопирован в буфер обмена."),
    "diag_running": ("Diagnostics are running, this takes about ten seconds…", "Идёт диагностика, это займёт секунд десять…"),
    "tray_open": ("Open DeckDisplay", "Открыть DeckDisplay"),
    "tray_start": ("Start streaming", "Начать трансляцию"),
    "tray_stop": ("Stop streaming", "Остановить трансляцию"),
    "tray_quit": ("Quit", "Выход"),
    "tray_hidden_title": ("DeckDisplay is still running", "DeckDisplay продолжает работать"),
    "tray_hidden_text": ("Find it in the notification area. Right-click the icon to quit.",
                         "Значок находится в области уведомлений. Правый щелчок по нему — выход."),
    "already_running": ("DeckDisplay is already running - look for its icon in the notification area.",
                        "DeckDisplay уже запущен — найдите его значок в области уведомлений."),
    "vdd_title": ("A virtual display for Windows", "Виртуальный дисплей для Windows"),
    "vdd_text": (
        "Windows only extends the desktop onto a monitor it believes is connected. DeckDisplay uses the free "
        "Parsec Virtual Display Driver (by Parsec, the game streaming app) to add such a monitor - the Steam Deck "
        "then is a separate screen you can drag windows onto.\n\n"
        "Install.  Press \"Install the virtual display\" below. Windows asks for permission once; the driver "
        "comes with DeckDisplay and runs only once Windows has confirmed Parsec's signature.\n\n"
        "How it works.  The virtual monitor appears in the Deck's own 1280 x 800 at 60 Hz when a Deck connects, "
        "and goes away 20 seconds after it disconnects (or at once when you press Stop). If DeckDisplay quits "
        "or hangs, the driver removes the monitor by itself within a second - Windows is never left with a "
        "screen nobody can see. The switch in Settings turns this off.\n\n"
        "Where it sits.  Windows Settings > System > Display, while the Deck is connected: drag the rectangle "
        "of the new monitor to the side of the main screen where the Deck stands. Windows remembers it.\n\n"
        "Remove.  Press \"Remove the virtual display\" below, or uninstall DeckDisplay. A Parsec driver you "
        "installed yourself (for example with the Parsec app) is used as it is and never removed.\n\n"
        "No driver?  A cheap HDMI or DisplayPort \"dummy plug\" does the same job, or simply show a copy of the "
        "main screen.",
        "Windows расширяет рабочий стол только на монитор, который считает подключённым. DeckDisplay добавляет "
        "такой монитор с помощью бесплатного драйвера Parsec Virtual Display Driver (от Parsec — приложения для "
        "стриминга игр), и Steam Deck становится отдельным экраном, на который можно перетаскивать окна.\n\n"
        "Установка.  Нажмите ниже «Установить виртуальный дисплей». Windows один раз спросит разрешение; драйвер "
        "входит в DeckDisplay и запускается, только если Windows подтверждает подпись Parsec.\n\n"
        "Как это работает.  Виртуальный монитор появляется в родном разрешении Deck 1280 × 800 при 60 Гц, когда "
        "Deck подключается, и исчезает через 20 секунд после отключения (или сразу по кнопке «Стоп»). Если "
        "DeckDisplay закроется или зависнет, драйвер сам уберёт монитор в течение секунды — Windows не останется "
        "с экраном, которого никто не видит. Отключается переключателем в настройках.\n\n"
        "Расположение.  Параметры Windows → Система → Дисплей, пока Deck подключён: перетащите прямоугольник "
        "нового монитора на ту сторону от основного экрана, где стоит Deck. Windows это запомнит.\n\n"
        "Удаление.  Кнопка «Удалить виртуальный дисплей» ниже или удаление DeckDisplay. Драйвер Parsec, который вы "
        "поставили сами (например, вместе с приложением Parsec), используется как есть и не удаляется.\n\n"
        "Без драйвера.  То же самое делает недорогая HDMI/DisplayPort-заглушка («эмулятор монитора»), либо можно "
        "просто показывать копию основного экрана."),
    "vdd_text_manual": (
        "Windows only extends the desktop onto a monitor it believes is connected. A small free driver adds "
        "such a monitor, and DeckDisplay then shows it on the Steam Deck.\n\n"
        "The DeckDisplay installer (DeckDisplay-Setup-x64.exe) and the program from the release archive install "
        "this driver for you. This copy has no driver files, so do it by hand:\n\n"
        "1.  Download \"Virtual Driver Control\" from the Virtual Display Driver project (button below), "
        "unpack it, run it and press Install.\n"
        "     Or run in a terminal:  winget install --id=VirtualDrivers.Virtual-Display-Driver -e\n\n"
        "2.  Open Windows Settings > System > Display. A new monitor appears: choose \"Extend these displays\".\n\n"
        "3.  Come back here, press Refresh and pick the new monitor (it is marked \"virtual\").\n\n"
        "Resolution. The driver offers 1920 x 1080 and larger by default; DeckDisplay shrinks the picture to "
        "fit the Deck. For a pixel-sharp picture press \"Add 1280 x 800\" below (it adds the Deck's resolution "
        "to C:\\VirtualDisplayDriver\\vdd_settings.xml), restart the driver or the PC and choose 1280 x 800 in "
        "the Windows display settings.\n\n"
        "No driver? A cheap HDMI or DisplayPort \"dummy plug\" does the same job, or simply show a copy of the "
        "main screen.",
        "Windows расширяет рабочий стол только на монитор, который считает подключённым. Небольшой бесплатный "
        "драйвер добавляет такой монитор, а DeckDisplay показывает его на Steam Deck.\n\n"
        "Установщик DeckDisplay (DeckDisplay-Setup-x64.exe) и программа из архива релиза ставят этот драйвер "
        "сами. В этой копии файлов драйвера нет, поэтому вручную:\n\n"
        "1.  Скачайте «Virtual Driver Control» из проекта Virtual Display Driver (кнопка ниже), распакуйте, "
        "запустите и нажмите Install.\n"
        "     Либо выполните в терминале:  winget install --id=VirtualDrivers.Virtual-Display-Driver -e\n\n"
        "2.  Откройте Параметры Windows → Система → Дисплей. Появится новый монитор: выберите «Расширить эти "
        "экраны».\n\n"
        "3.  Вернитесь сюда, нажмите «Обновить» и выберите новый монитор (он помечен «виртуальный»).\n\n"
        "Разрешение. По умолчанию драйвер предлагает 1920 × 1080 и больше; DeckDisplay уменьшает картинку под "
        "экран Deck. Чтобы изображение было попиксельно чётким, нажмите ниже «Добавить 1280 × 800» (разрешение "
        "Deck добавится в C:\\VirtualDisplayDriver\\vdd_settings.xml), перезапустите драйвер или ПК и выберите "
        "1280 × 800 в параметрах дисплея Windows.\n\n"
        "Без драйвера: то же самое делает недорогая HDMI/DisplayPort-заглушка («эмулятор монитора»), либо можно "
        "просто показывать копию основного экрана."),
    "vdd_download": ("Open the download page", "Открыть страницу загрузки"),
    "vdd_settings": ("Open Windows display settings", "Открыть параметры дисплея Windows"),
    "vdd_add": ("Add 1280 x 800", "Добавить 1280 × 800"),
    "vdd_added": ("Added. Restart the driver (or reboot), then choose 1280 x 800 in the Windows display settings.",
                  "Добавлено. Перезапустите драйвер (или ПК) и выберите 1280 × 800 в параметрах дисплея Windows."),
    "vdd_present": ("1280 x 800 is already in the driver's settings.", "1280 × 800 уже есть в настройках драйвера."),
    "vdd_missing": ("The driver's settings file was not found - install the driver first.",
                    "Файл настроек драйвера не найден — сначала установите драйвер."),
    "vdd_denied": ("Windows did not allow changing the file. Start DeckDisplay as administrator once, or add the "
                   "block by hand.",
                   "Windows не разрешила изменить файл. Запустите DeckDisplay один раз от имени администратора "
                   "или добавьте блок вручную."),
    "vdd_invalid": ("The settings file has an unexpected format - please add the block by hand.",
                    "У файла настроек неожиданный формат — добавьте блок вручную."),
    "close": ("Close", "Закрыть"),
})

_FPS = [(0, "auto"), (30, "30"), (60, "60")]
_TOUCH = [("touch", "touch_touch"), ("mouse", "touch_mouse"), ("off", "touch_off")]
_LANGS = [("auto", "auto"), ("ru", "Русский"), ("en", "English")]


def _label(key: str) -> str:
    """Option labels are either a translation key or a literal product name."""
    text = tr(key)
    return text


def asset(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", name)


def device_label(d: Device) -> str:
    """A Deck in the list, with the ways it can be reached right now."""
    where = "dev_both" if d.on_cable and d.on_network else "dev_cable" if d.on_cable else "dev_network"
    return "%s  —  %s" % (d.title, tr(where))


def display_label(d: Display) -> str:
    tags = [tr(key) for key, on in (("display_primary", d.primary), ("display_virtual", d.virtual)) if on]
    text = "%s:  %d × %d, %d Hz" % (d.number, d.width, d.height, d.refresh)
    if tags:
        text += "  (%s)" % ", ".join(tags)
    name = d.name if len(d.name) <= 46 else d.name[:45] + "…"
    return "%s  -  %s" % (text, name)


def option_menu(parent, values, command, width: int = 250) -> ctk.CTkOptionMenu:
    return ctk.CTkOptionMenu(parent, values=values, width=width, height=38, command=command, corner_radius=10,
                             fg_color=FIELD, button_color=FIELD, button_hover_color=FIELD_HOVER, text_color=TEXT,
                             font=font(14), dropdown_font=font(14), dropdown_fg_color=CARD,
                             dropdown_hover_color=FIELD_HOVER, dynamic_resizing=False)


def flat_button(parent, text: str, command, glyph: str = "", width: int = 120) -> ctk.CTkButton:
    return ctk.CTkButton(parent, text=text, command=command, width=width, height=38, corner_radius=10,
                         fg_color=FIELD, hover_color=FIELD_HOVER, border_width=1, border_color=FIELD_BORDER,
                         text_color=TEXT, font=font(14), image=icon(glyph, DIM, 16) if glyph else None, compound="left")


class Choice:
    """An option menu bound to one setting: shows labels, stores values."""

    def __init__(self, parent, options, value, on_change, width=250):
        self._values = [v for v, _ in options]
        self._labels = [_label(key) for _, key in options]
        self._on_change = on_change
        self.widget = option_menu(parent, self._labels, self._changed, width=width)
        self.widget.set(self._labels[self._values.index(value)] if value in self._values else self._labels[0])

    def _changed(self, label: str) -> None:
        self._on_change(self._values[self._labels.index(label)])


def motion_enabled():
    if sys.platform == "win32":
        import ctypes
        enabled = ctypes.c_int(1)
        if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
            return bool(enabled.value)
    return True


def blend(a, b, amount):
    return "#" + "".join("%02x" % round(int(a[i:i+2], 16)*(1-amount) + int(b[i:i+2], 16)*amount)
                        for i in (1, 3, 5))


class MainWindow(ctk.CTk):
    def __init__(self, settings: Settings, start_minimized: bool = False) -> None:
        super().__init__(fg_color=BG)
        self.settings = settings
        self._events: "queue.Queue" = queue.Queue()
        self._devices: List[Device] = []
        self._displays: List[Display] = []
        self._display_labels: List[str] = []
        self._state = "idle"
        self._state_data: Dict = {}
        self._client_name = ""
        self._stream: Dict = {}
        self._log_lines = 0
        self._bitrate_job = None
        self._quitting = False
        self._installed = update.installed_windows()
        self._update_busy = self._install_requested = False
        self._update_package = self._portable_version = None
        self._active_tab = None
        self._animations = {}
        self._motion = motion_enabled()
        self._tray_tip_shown = False
        self._ffmpeg_ok = True

        self.title(APP_NAME)
        # Leave room for the Windows taskbar and title bar.
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        width, height = min(930, max(760, screen_w - 40)), min(710, max(570, screen_h - 90))
        self.geometry("%dx%d" % (width, height))
        self._roomy = height >= 690
        self.minsize(min(800, width), 690 if self._roomy else min(590, height))
        self._set_icon()

        self.service = HostService(settings, lambda name, data: self._events.put((name, data)))
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.tray = Tray(asset("icon.png"), APP_NAME, tr, on_show=lambda: self.after(0, self.show_window),
                         on_toggle=lambda: self.after(0, self._toggle), on_quit=lambda: self.after(0, self.quit_app),
                         is_active=lambda: self.service.wants_stream)
        self.tray.start()

        self._refresh_displays()
        self._update_link_hint()
        self._update_state()
        self.service.ui_heartbeat = time.monotonic()
        if sys.platform == "win32":
            from . import winapi
            try:
                self._end_session_hook = winapi.watch_end_session(self.winfo_id(), self.service.end_windows_session)
            except OSError:
                log.warning("Windows logoff notifications unavailable", exc_info=True)
        self.service.start()
        if self._installed:
            self.after(1200, self._daily_check)
        self.after(350 if self.state() == "withdrawn" else 100, self._poll)
        self.after(3000, self._periodic)
        if not self.service.recovered and (start_minimized or settings["start_minimized"]) and self.tray.available:
            self.withdraw()

    # ---- construction ----------------------------------------------------------------------
    def _set_icon(self) -> None:
        try:
            if sys.platform == "win32":
                self.iconbitmap(asset("icon.ico"))
            else:
                from PIL import Image, ImageTk
                self._icon_image = ImageTk.PhotoImage(Image.open(asset("icon.png")))
                self.iconphoto(True, self._icon_image)
        except Exception:  # noqa: BLE001 - a missing icon is cosmetic
            log.debug("window icon not set", exc_info=True)

    def _build(self) -> None:
        from PIL import Image
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=24, pady=(16, 14))
        with Image.open(asset("icon.png")) as source:
            logo = ctk.CTkImage(light_image=source.copy(), size=(42, 42))
        ctk.CTkLabel(header, text="  " + APP_NAME, image=logo, compound="left",
                     font=font(24, "bold"), text_color=TEXT).pack(side="left")
        tabs = ctk.CTkFrame(header, fg_color=CARD, corner_radius=14)
        tabs.pack(side="right")
        status = self.banner = ctk.CTkFrame(self, fg_color=ACCENT_SOFT, border_color=ACCENT_SOFT_BORDER,
                                            corner_radius=18, border_width=1)
        status.pack(fill="x", padx=24)
        self.toggle_button = ctk.CTkButton(status, text=tr("start"), width=156, height=44, corner_radius=12,
                                           font=font(15, "bold"), compound="left", command=self._toggle)
        self.toggle_button.pack(side="right", padx=22, pady=22)
        art = ctk.CTkImage(light_image=theme.deck_art(), size=(128, 64))
        ctk.CTkLabel(status, text="", image=art).pack(side="left", padx=(18, 16), pady=12)
        title = ctk.CTkFrame(status, fg_color="transparent")
        title.pack(side="left")
        self.status_dot = ctk.CTkLabel(title, text="", font=font(11, "bold"), height=18, text_color=FAINT)
        self.status_dot.pack(anchor="w")
        self.status_text = ctk.CTkLabel(title, text="", font=font(20, "bold"), text_color=TEXT,
                                        wraplength=334, justify="left")
        self.status_text.pack(anchor="w", pady=(2, 0))
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.pack(side="bottom", fill="x", padx=24, pady=(8, 14))
        self.update_button = flat_button(footer, tr("check_updates"), self._update_clicked, "refresh", width=204)
        self.update_button.pack(side="right")
        ctk.CTkLabel(footer, text="DeckDisplay  " + __version__, font=font(13), text_color=FAINT).pack(side="left")
        self.update_note = ctk.CTkLabel(footer, text="", font=font(13), text_color=ACCENT_ICON, wraplength=310)
        self.update_note.pack(side="left", padx=18)
        self._tab_names = [tr("tab_main"), tr("tab_settings"), tr("tab_log")]
        self._tab_buttons, self._tab_frames = [], []
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=24, pady=(14, 0))
        for index, (name, glyph) in enumerate(zip(self._tab_names, ("home", "settings", "log"))):
            button = ctk.CTkButton(tabs, text=name, image=icon(glyph, DIM, 17), compound="left", height=36, width=124,
                                   corner_radius=10, font=font(14), text_color=DIM, fg_color=CARD, hover_color=FIELD,
                                   command=lambda i=index: self._select_tab(i))
            button.pack(side="left", padx=3, pady=4)
            self._tab_buttons.append(button)
            self._tab_frames.append(ctk.CTkFrame(body, fg_color="transparent"))
        self._build_main(self._page(0))
        self._build_settings(self._page(1))
        self._build_log(self._tab_frames[2])
        self._select_tab(0)

    def _page(self, index):
        parent = self._tab_frames[index]
        # The manual address field expands the first page even on large displays.
        if self._roomy and index == 1:
            return parent
        page = ctk.CTkScrollableFrame(parent, fg_color="transparent", scrollbar_button_color=FIELD,
                                      scrollbar_button_hover_color=FIELD_HOVER)
        page.pack(fill="both", expand=True)
        return page

    def _transition(self, key, draw):
        """One short ease-out. No polling, timers or redraws while idle."""
        pending = self._animations.pop(key, None)
        if pending is not None:
            self.after_cancel(pending)
        start = time.monotonic()

        def step():
            self._animations.pop(key, None)
            if self._quitting:
                return
            t = min(1., (time.monotonic() - start) / .16) if self._motion and self.winfo_viewable() else 1.
            draw(1 - (1 - t)**3)
            if t < 1:
                self._animations[key] = self.after(16, step)

        step()

    def _select_tab(self, index: int) -> None:
        if index == self._active_tab:
            return
        self._active_tab = index
        colours = []
        for i, (button, frame) in enumerate(zip(self._tab_buttons, self._tab_frames)):
            chosen = i == index
            colours.append((button, button.cget("fg_color"), ACCENT if chosen else CARD))
            glyph = ("home", "settings", "log")[i]
            button.configure(text_color=TEXT if chosen else DIM, image=icon(glyph, TEXT if chosen else DIM, 17),
                             hover_color=ACCENT_HOVER if chosen else FIELD)
            if chosen:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()

        def paint(t):
            for button, previous, target in colours:
                if previous != target:
                    button.configure(fg_color=blend(previous, target, t))

        self._transition("tabs", paint)

    def _card(self, parent, title: str, glyph: str = "") -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=16, border_width=1, border_color=CARD_BORDER)
        card.pack(fill="x", pady=(0, 10))
        ctk.CTkLabel(card, text="   " + title if glyph else title, image=icon(glyph, ACCENT_ICON, 24) if glyph else None,
                     compound="left", font=font(17, "bold"), text_color=TEXT).pack(anchor="w", padx=20, pady=(12, 8))
        return card

    def _build_main(self, tab) -> None:
        device = self._card(tab, tr("card_device"), "deck")
        device_row = ctk.CTkFrame(device, fg_color="transparent")
        device_row.pack(fill="x", padx=20, pady=(0, 12))
        flat_button(device_row, tr("manual_label"), self._toggle_manual, "network", width=132).pack(
            side="right", padx=(12, 0))
        self.device_menu = option_menu(device_row, [tr("device_none")], self._device_chosen, width=300)
        self.device_menu.pack(side="left", fill="x", expand=True)
        link = ctk.CTkFrame(device, fg_color="transparent")
        link.pack(fill="x", padx=20, pady=(0, 2))
        ctk.CTkLabel(link, text=tr("link_label"), text_color=TEXT, font=font(14)).pack(side="left", padx=(0, 14))
        self._link_modes = [("auto", tr("link_auto")), ("usb", tr("link_usb_only")), ("network", tr("link_network_only"))]
        self.link_buttons = Segmented(link, [("auto", tr("link_auto"), "auto"), ("usb", tr("link_usb_only"), "usb"),
                                             ("network", tr("link_network_only"), "wifi")],
                                      self.service.link_mode, self._link_chosen)
        self.link_buttons.frame.pack(side="left")
        self.link_row = link
        self.link_hint = ctk.CTkLabel(device, text="", text_color=FAINT, font=font(13), wraplength=630, justify="left")
        self.link_hint.pack(anchor="w", padx=20, pady=(4, 10))
        manual = self.manual_row = ctk.CTkFrame(device, fg_color="transparent")
        self.manual_entry = ctk.CTkEntry(manual, width=220, height=36, corner_radius=10, placeholder_text=tr("manual_placeholder"),
                                         fg_color=FIELD, border_color=FIELD_BORDER, text_color=TEXT, font=font(13))
        self.manual_entry.pack(side="left", fill="x", expand=True, padx=(0, 12))
        if self.settings["manual_address"]:
            self.manual_entry.insert(0, self.settings["manual_address"])
        self.manual_entry.bind("<Return>", lambda _e: self._connect_manual())
        flat_button(manual, tr("connect"), self._connect_manual, width=120).pack(side="left")

        display = self._card(tab, tr("card_display"), "monitor")
        row = ctk.CTkFrame(display, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 10))
        self.display_menu = option_menu(row, [tr("display_auto")], self._display_chosen, width=300)
        self.display_menu.pack(side="left", fill="x", expand=True)
        flat_button(row, tr("refresh"), lambda: self._refresh_displays(force=True), "refresh", width=132).pack(
            side="right", padx=(12, 0))
        hint = ctk.CTkFrame(display, fg_color="transparent")
        hint.pack(fill="x", padx=20, pady=(0, 16))
        self.display_hint = ctk.CTkLabel(hint, text=tr("display_hint"), text_color=DIM, font=font(13), wraplength=405,
                                         justify="left")
        self.display_hint.pack(side="left")
        self.vdd_button = ctk.CTkButton(hint, text=tr("display_help"), width=196, height=38, corner_radius=10,
                                        font=font(14), command=self._vdd_button_pressed)
        self.vdd_button.pack(side="right")

        now = self.live_card = self._card(tab, tr("card_now"), "pulse")
        now.pack_forget()
        row = ctk.CTkFrame(now, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(0, 16))
        self._now_row = row
        self.now_pill = ctk.CTkFrame(row, fg_color=FIELD, corner_radius=22, border_width=1, border_color=FIELD_BORDER)
        self.now_pill.pack(side="left")
        self.now_link = ctk.CTkLabel(self.now_pill, text=tr("now_idle"), font=font(15), text_color=DIM, compound="left")
        self.now_link.pack(side="left", padx=(16, 10), pady=8)
        self.now_badge = ctk.CTkLabel(self.now_pill, text=" %s " % tr("now_active"), font=font(12), text_color=TEXT,
                                      fg_color=GREEN_BADGE, corner_radius=8)
        self.now_items, self._now_parts = [], []
        for glyph in ("monitor", "layers", "gauge"):
            line = ctk.CTkFrame(row, fg_color=FIELD_BORDER, width=2, height=34, corner_radius=0, border_width=0)
            label = ctk.CTkLabel(row, text="—", image=icon(glyph, DIM, 22), compound="left", font=font(14), text_color=TEXT)
            self.now_items.append(label)
            self._now_parts += [(line, 12), (label, 0)]
        self.now_line2 = ctk.CTkLabel(now, text="", text_color=DIM, font=font(12), wraplength=638, justify="left")

    def _row(self, parent, label: str) -> ctk.CTkFrame:
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=5)
        ctk.CTkLabel(row, text=label, text_color=TEXT, font=font(14)).pack(side="left")
        return row

    def _switch(self, parent, label: str, value: bool, command) -> ctk.CTkSwitch:
        row = self._row(parent, label)
        switch = ctk.CTkSwitch(row, text="", width=44, switch_width=42, switch_height=22, button_length=2,
                               command=lambda: command(bool(switch.get())), progress_color=ACCENT,
                               button_color=TEXT, button_hover_color=TEXT, fg_color=FIELD_BORDER)
        switch.pack(side="right")
        caption = row.winfo_children()[0]
        caption.configure(cursor="hand2")
        caption.bind("<Button-1>", lambda _e: switch.toggle() if switch.cget("state") != "disabled" else None)
        if value:
            switch.select()
        return switch

    def _build_settings(self, tab) -> None:
        s = self.settings
        tab.grid_columnconfigure((0, 1), weight=1, uniform="settings")
        left = ctk.CTkFrame(tab, fg_color="transparent", width=1)
        left.grid(row=0, column=0, padx=(0, 6), sticky="new")
        right = ctk.CTkFrame(tab, fg_color="transparent", width=1)
        right.grid(row=0, column=1, padx=(6, 0), sticky="new")
        quality = self._card(left, tr("sec_quality"), "monitor")
        row = self._row(quality, tr("fps"))
        self.fps_buttons = Segmented(row, [(value, _label(key), None) for value, key in _FPS], s["fps"],
                                     lambda value: self._set("fps", value), height=36, size=13)
        self.fps_buttons.frame.pack(side="right")
        row = self._row(quality, tr("bitrate"))
        self.bitrate_label = ctk.CTkLabel(row, text=tr("bitrate_value") % int(s["bitrate_mbps"]),
                                          text_color=ACCENT_ICON, font=font(14, "bold"))
        self.bitrate_label.pack(side="right")
        ceiling = max(80, int(s["bitrate_mbps"]))
        self.bitrate_slider = ctk.CTkSlider(quality, from_=2, to=ceiling, number_of_steps=ceiling-2,
                                            command=self._bitrate_moved, progress_color=ACCENT,
                                            button_color=TEXT, button_hover_color=ACCENT_ICON, fg_color=FIELD_BORDER)
        self.bitrate_slider.set(int(s["bitrate_mbps"]))
        self.bitrate_slider.pack(fill="x", padx=18, pady=(0, 6))
        self._switch(quality, tr("cursor"), s["draw_cursor"], lambda v: self._set("draw_cursor", v))
        ctk.CTkFrame(quality, fg_color="transparent", height=10).pack()
        control = self._card(left, tr("sec_input"), "deck")
        row = self._row(control, tr("touch"))
        Choice(row, _TOUCH, s["touch_mode"], lambda v: self._set("touch_mode", v), width=174).widget.pack(side="right")
        self._switch(control, tr("allow_input"), s["allow_input"], lambda v: self._set("allow_input", v))
        ctk.CTkFrame(control, fg_color="transparent", height=10).pack()

        app = self._card(right, tr("sec_app"), "settings")
        self.auto_switch = self._switch(app, tr("auto_connect"), s["auto_connect"],
                                        lambda v: self._set("auto_connect", v, restart=False))
        if sys.platform == "win32":
            self._switch(app, tr("virtual_display"), s["virtual_display"],
                         lambda v: self._set("virtual_display", v, restart=False))
        if autostart.supported():
            self._switch(app, tr("autostart"), autostart.is_enabled(), self._set_autostart)
        self._switch(app, tr("start_minimized"), s["start_minimized"], lambda v: s.set("start_minimized", v))
        self._switch(app, tr("minimize_to_tray"), s["minimize_to_tray"], lambda v: s.set("minimize_to_tray", v))
        if self._installed:
            self._switch(app, tr("auto_update"), s["auto_update"], self._auto_update_changed)
        ctk.CTkFrame(app, height=1, fg_color=SEPARATOR).pack(fill="x", padx=20, pady=10)
        row = self._row(app, tr("language"))
        Choice(row, _LANGS, s["language"], self._set_language, width=155).widget.pack(side="right")
        self.language_note = ctk.CTkLabel(app, text="", text_color=AMBER, height=18, font=font(12))
        self.language_note.pack(anchor="e", padx=20, pady=(0, 8))

    def _build_log(self, tab) -> None:
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 10))
        self.diag_button = flat_button(bar, tr("diagnostics"), self._run_diagnostics, "check", width=160)
        self.diag_button.pack(side="left")
        flat_button(bar, tr("open_folder"), self._open_log_folder, "folder", width=166).pack(side="left", padx=10)
        flat_button(bar, tr("clear"), self._clear_log, "trash", width=120).pack(side="right")
        flat_button(bar, tr("copy"), self._copy_log, "copy", width=134).pack(side="right", padx=10)
        self.log_box = ctk.CTkTextbox(tab, fg_color=LOG_BG, text_color="#c9cde3", wrap="word", corner_radius=14,
                                      border_width=1, border_color=CARD_BORDER,
                                      font=ctk.CTkFont(family="Consolas" if sys.platform == "win32" else "monospace", size=12))
        self.log_box.pack(fill="both", expand=True, pady=(0, 10))
        self.log_box.configure(state="disabled")

    # ---- settings ---------------------------------------------------------------------------
    def _set(self, key: str, value, restart: bool = True) -> None:
        self.settings.set(key, value)
        if key in ("virtual_display", "auto_connect"):
            self.service.recovered = False
            self._update_vdd_button()
        self.service.settings_changed(restart_stream=restart)
        if key == "auto_connect" and value:
            self.service.request_start()

    def _bitrate_moved(self, value: float) -> None:
        self.bitrate_label.configure(text=tr("bitrate_value") % int(round(value)))
        if self._bitrate_job is not None:
            self.after_cancel(self._bitrate_job)
        # Apply once the slider has rested: every change restarts the encoder.
        self._bitrate_job = self.after(700, lambda: self._apply_bitrate(int(round(value))))

    def _apply_bitrate(self, value: int) -> None:
        self._bitrate_job = None
        self._set("bitrate_mbps", value)

    def _set_autostart(self, enabled: bool) -> None:
        if not autostart.set_enabled(enabled):
            self._append_log("autostart: the registry could not be changed", "warn")

    def _set_language(self, value: str) -> None:
        self.settings.set("language", value)
        self.language_note.configure(text=tr("language_note"))

    # ---- actions ------------------------------------------------------------------------------
    def _toggle(self) -> None:
        if self.service.wants_stream:
            self.service.request_stop()
        else:
            self.service.request_start()
        self.after(50, self._update_state)

    def _toggle_manual(self) -> None:
        if self.manual_row.winfo_manager():
            self.manual_row.pack_forget()
        else:
            self.manual_row.pack(fill="x", padx=20, pady=(0, 14), before=self.link_row)
            self.manual_entry.focus_set()

    def _connect_manual(self) -> None:
        address = self.manual_entry.get().strip()
        self.settings.set("manual_address", address)
        self.service.settings_changed(restart_stream=False)
        if address:
            self.service.request_start(address)
            self.after(50, self._update_state)

    def _device_chosen(self, label: str) -> None:
        for device in self._devices:
            if device_label(device) == label:
                self.service.select_device(device.instance)
                return
        self.service.select_device("")

    def _link_chosen(self, mode: str) -> None:
        self.settings.set("link_mode", mode)
        self.service.settings_changed(restart_stream=False)
        self._update_link_hint()
        self.after(50, self._update_state)

    def _update_link_hint(self) -> None:
        """Under the choice: what it means - or, when the chosen link is not there, what to check."""
        mode = self.service.link_mode
        text, colour = tr("link_hint_" + mode), FAINT
        if self._devices and self.service.wants_stream and self._state != "streaming":
            if mode == "usb" and not any(d.on_cable for d in self._devices):
                text, colour = tr("link_missing_usb"), AMBER
            elif mode == "network" and not any(d.on_network for d in self._devices):
                text, colour = tr("link_missing_network"), AMBER
        self.link_hint.configure(text=text, text_color=colour)

    def _display_chosen(self, label: str) -> None:
        key = ""
        if label in self._display_labels:
            index = self._display_labels.index(label)
            if index > 0:
                key = self._displays[index - 1].key()
        self.settings.set("display", key)
        self.service.display_changed()

    def _refresh_displays(self, force: bool = False) -> None:
        displays = self.service.display_snapshot(force=force)
        signature = [(d.key(), d.width, d.height, d.refresh, d.primary) for d in displays]
        if not force and signature == getattr(self, "_display_signature", None):
            return
        self._display_signature = signature
        self._displays = displays
        self._update_vdd_button()
        self._display_labels = [tr("display_auto")] + [display_label(d) for d in displays]
        self.display_menu.configure(values=self._display_labels)
        saved = self.settings["display"]
        chosen = next((i + 1 for i, d in enumerate(displays) if d.key() == saved), 0) if saved else 0
        self.display_menu.set(self._display_labels[chosen])

    # ---- the virtual display ---------------------------------------------------------------------
    def _can_install_vdd(self) -> bool:
        # The Parsec driver is downloaded when it is installed: every Windows copy can do it.
        return sys.platform == "win32"

    def _vdd_present(self) -> bool:
        if sys.platform != "win32":
            return False
        from . import vdisplay
        try:
            return vdisplay.any_virtual_display_driver()
        except OSError:
            return False

    def _update_vdd_button(self) -> None:
        if getattr(self, "_vdd_busy", False):
            return
        if any(d.virtual for d in self._displays) or self._vdd_present():
            self.display_hint.configure(text=tr("display_hint_ok"), text_color=DIM)
            self.vdd_button.configure(text=tr("vdd_about"), fg_color=CARD_ALT, hover_color=FIELD_HOVER)
        elif self._can_install_vdd():
            self.display_hint.configure(text=tr("display_hint"), text_color=DIM)
            self.vdd_button.configure(text=tr("vdd_install"), fg_color=ACCENT, hover_color=ACCENT_HOVER)
        else:
            self.display_hint.configure(text=tr("display_hint"), text_color=DIM)
            self.vdd_button.configure(text=tr("display_help"), fg_color=ACCENT, hover_color=ACCENT_HOVER)

        if self.service.recovered:
            self.display_hint.configure(text=tr("vd_recovered"), text_color=AMBER)
        elif not self.settings["virtual_display"]:
            self.display_hint.configure(text=tr("mirror_hint"), text_color=DIM)

    def _vdd_button_pressed(self) -> None:
        if self._can_install_vdd() and not any(d.virtual for d in self._displays) and not self._vdd_present():
            self._run_vdd("install")
        else:
            self._show_vdd_help()

    def _run_vdd(self, action: str, report=None) -> None:
        """Installs or removes the virtual display in an elevated copy of the program, without freezing the window."""
        from . import vdisplay
        if getattr(self, "_vdd_busy", False):
            return
        self._vdd_busy = True
        self.vdd_button.configure(state="disabled")
        self.display_hint.configure(text=tr("vdd_working"), text_color=AMBER)
        log_file = os.path.join(config_dir(), "virtual-display.log")

        def work() -> None:
            try:
                os.remove(log_file)
            except OSError:
                pass
            result = vdisplay.run_elevated(action, log_file)
            try:
                with open(log_file, encoding="utf-8", errors="replace") as fh:
                    details = fh.read().strip()
            except OSError:
                details = ""
            self._events.put(("virtual_display", {"result": result, "details": details, "report": report}))

        threading.Thread(target=work, name="virtual-display", daemon=True).start()

    def _vdd_finished(self, data: dict) -> None:
        self._vdd_busy = False
        self.vdd_button.configure(state="normal")
        result = data["result"]
        if data["details"]:
            self._append_log(data["details"], "info" if result in ("installed", "present", "removed") else "warn")
        text = tr("vdd_res_" + result)
        good = result in ("installed", "present", "removed")
        if result in ("installed", "present"):
            self.service.request_start()        # the virtual screen comes with the next connection
        self._update_vdd_button()
        self.display_hint.configure(text=text, text_color=GREEN if good else AMBER)
        if data.get("report"):
            data["report"](text, good)
        # Windows needs a moment to bring the new monitor up (or to take it away).
        for delay in (1500, 4000, 9000):
            self.after(delay, lambda: self._refresh_displays(force=True))

    def _show_vdd_help(self) -> None:
        dialog = ctk.CTkToplevel(self, fg_color=BG)
        dialog.title(tr("vdd_title"))
        dialog.geometry("760x640")
        dialog.transient(self)
        ctk.CTkLabel(dialog, text=tr("vdd_title"), font=ctk.CTkFont(size=18, weight="bold"), text_color=TEXT).pack(
            anchor="w", padx=20, pady=(18, 8))
        box = ctk.CTkTextbox(dialog, fg_color=CARD, text_color=TEXT, wrap="word", font=ctk.CTkFont(size=13))
        box.pack(fill="both", expand=True, padx=20)
        bundled = self._can_install_vdd()
        box.insert("1.0", tr("vdd_text" if bundled else "vdd_text_manual"))
        box.configure(state="disabled")
        result = ctk.CTkLabel(dialog, text="", text_color=AMBER, wraplength=660, justify="left")
        result.pack(anchor="w", padx=20, pady=(8, 0))
        buttons = ctk.CTkFrame(dialog, fg_color="transparent")
        buttons.pack(fill="x", padx=20, pady=14)
        from . import vdisplay

        def report(text: str, good: bool) -> None:
            if result.winfo_exists():
                result.configure(text=text, text_color=GREEN if good else AMBER)

        def add_mode() -> None:
            result.configure(text=tr("vdd_" + vdisplay.ensure_resolution(1280, 800)))

        from . import parsecvdd
        if bundled:
            parsec = parsecvdd.driver_installed()
            ours = vdisplay.installed_by_us() or vdisplay.installed_parsec_by_us()
            if not parsec or vdisplay.installed_by_us():
                # Also offered over the old driver of earlier versions: installing replaces it.
                ctk.CTkButton(buttons, text=tr("vdd_install"),
                              command=lambda: self._run_vdd("install", report)).pack(side="left", padx=(0, 10))
            if ours:
                ctk.CTkButton(buttons, text=tr("vdd_remove"), fg_color=CARD_ALT, hover_color=FIELD_HOVER,
                              command=lambda: self._run_vdd("remove", report)).pack(side="left", padx=(0, 10))
        else:
            ctk.CTkButton(buttons, text=tr("vdd_download"), fg_color=CARD_ALT, hover_color=FIELD_HOVER,
                          command=lambda: webbrowser.open(VDD_URL)).pack(side="left", padx=(0, 10))
        if vdisplay.driver_installed() and not vdisplay.installed_by_us():
            # Someone else's old-style Virtual Display Driver: it can be given the Deck's resolution.
            ctk.CTkButton(buttons, text=tr("vdd_add"), fg_color=CARD_ALT, hover_color=FIELD_HOVER,
                          command=add_mode).pack(side="left", padx=(0, 10))
        if sys.platform == "win32":
            ctk.CTkButton(buttons, text=tr("vdd_settings"), fg_color=CARD_ALT, hover_color=FIELD_HOVER,
                          command=lambda: os.startfile("ms-settings:display")).pack(side="left")  # noqa: S606
        ctk.CTkButton(buttons, text=tr("close"), width=100, fg_color=CARD_ALT, hover_color=FIELD_HOVER,
                      command=dialog.destroy).pack(side="right")
        dialog.after(150, dialog.lift)

    def _run_diagnostics(self) -> None:
        from .cli import run_selftest
        self.diag_button.configure(state="disabled")
        self._select_tab(2)
        self._append_log(tr("diag_running"))

        def work() -> None:
            buffer = io.StringIO()
            try:
                with contextlib.redirect_stdout(buffer):
                    run_selftest(self.settings, "")
            except BaseException as exc:  # noqa: BLE001 - report whatever went wrong, including SystemExit
                buffer.write("diagnostics failed: %s\n" % exc)
            self._events.put(("diagnostics", {"text": buffer.getvalue()}))

        threading.Thread(target=work, name="diagnostics", daemon=True).start()

    def _open_log_folder(self) -> None:
        folder = config_dir()
        try:
            if sys.platform == "win32":
                os.startfile(folder)  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", folder])
        except OSError:
            self._append_log(folder)

    # ---- log ------------------------------------------------------------------------------------
    def _append_log(self, text: str, level: str = "info") -> None:
        stamp = time.strftime("%H:%M:%S")
        prefix = {"warn": "! ", "error": "✖ "}.get(level, "")
        self.log_box.configure(state="normal")
        for line in text.rstrip().splitlines() or [""]:
            self.log_box.insert("end", "%s  %s%s\n" % (stamp, prefix, line))
            self._log_lines += 1
        if self._log_lines > 1500:
            self.log_box.delete("1.0", "500.0")
            self._log_lines -= 499
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _copy_log(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.log_box.get("1.0", "end"))
        self._append_log(tr("copied"))

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        self._log_lines = 0

    # ---- events from the service ------------------------------------------------------------------
    def _auto_update_changed(self, enabled):
        self.settings.set("auto_update", enabled)
        if self._update_package:
            self._show_update()
        elif enabled:
            self._check_update(manual=False)

    def _daily_check(self):
        if self._quitting:
            return
        if self.settings["auto_update"] and not self._update_package:
            self._check_update(manual=False)
        self.after(86400000, self._daily_check)

    def _update_clicked(self):
        if self._update_busy or self._quitting:
            return
        if self._portable_version:
            webbrowser.open(PROJECT_URL + "/releases/tag/v" + self._portable_version)
        elif self._update_package:
            from tkinter import messagebox
            if messagebox.askyesno(APP_NAME, tr("confirm_update") % self._update_package[1],
                                   parent=self, default="no"):
                self._install_requested = True
                self.quit_app()
        else:
            self._check_update(manual=True)

    def _check_update(self, manual):
        if self._update_busy or self._quitting or self._update_package:
            return
        self._update_busy = True
        self.update_button.configure(state="disabled", text=tr("checking"))
        self.update_note.configure(text="")

        def work():
            try:
                status, result = update.check_once(__version__, self._installed)
            except Exception:
                log.warning("Update check failed", exc_info=True)
                status, result = "error", None
            self._events.put(("update_result", dict(status=status, result=result, manual=manual)))

        threading.Thread(target=work, name="update-check", daemon=True).start()

    def _show_update(self, status="", result=None, manual=False):
        self._update_busy = False
        colour, note, label, glyph = ACCENT_ICON, "", "check_updates", "refresh"
        if status == "ready":
            self._update_package = result
        if self._update_package:
            key = "update_ready" if self.settings["auto_update"] else "available"
            note = tr(key) % self._update_package[1]
            label, glyph, colour = "install_exit", "check", GREEN
        elif status == "portable":
            self._portable_version = result
            note, label = tr("available") % result, "get_update"
        elif manual:
            if status == "current":
                note, colour = tr("up_to_date"), GREEN
            else:
                note, colour = tr("check_failed"), AMBER
        self.update_button.configure(state="normal", text=tr(label), image=icon(glyph, DIM, 16))
        self.update_note.configure(text=note, text_color=colour)
        if note:
            self._transition("update", lambda t: self.update_note.configure(text_color=blend(BG, colour, t)))

    def _poll(self) -> None:
        self.service.ui_heartbeat = time.monotonic()
        try:
            for _ in range(200):
                name, data = self._events.get_nowait()
                try:
                    self._handle(name, data)
                except Exception:  # noqa: BLE001 - one bad event must not stop the window
                    log.exception("handling %s failed", name)
        except queue.Empty:
            pass
        if not self._quitting:
            self.after(350 if self.state() == "withdrawn" else 100, self._poll)

    def _periodic(self) -> None:
        if self._quitting:
            return
        try:
            if self.state() == "normal":
                self._refresh_displays()
        except Exception:  # noqa: BLE001
            log.debug("display refresh failed", exc_info=True)
        self.after(3000, self._periodic)

    def _handle(self, name: str, data: dict) -> None:
        if name == "displays":
            self._refresh_displays()
        elif name in ("ui_stalled", "capture_stalled", "display_stalled"):
            self.auto_switch.deselect()
            if name == "display_stalled":
                self.auto_switch.configure(state="disabled")
                self.toggle_button.configure(state="disabled")
            self._append_log(tr(name), "warn")
            self._update_state()
        elif name == "update_result":
            self._show_update(**data)
        elif name == "log":
            self._append_log(data["text"], data.get("level", "info"))
        elif name == "state":
            self._state, self._state_data = data["state"], data
            if data["state"] != "streaming":
                self._stream = {}
                self._show_stats(None)
            else:
                self._stream = data
                self._show_link()
            self._update_state()
            self._update_link_hint()
        elif name == "devices":
            chosen = next((d.instance for d in self._devices if device_label(d) == self.device_menu.get()), "")
            self._devices = data["devices"]
            labels = [device_label(d) for d in self._devices] or [tr("device_none")]
            keep = next((device_label(d) for d in self._devices if d.instance and d.instance == chosen), labels[0])
            self.device_menu.configure(values=labels)
            self.device_menu.set(keep)
            self._update_link_hint()
        elif name == "virtual_display":
            self._vdd_finished(data)
        elif name == "connected":
            self._client_name = data["client"].name or data["client"].address
            self._update_state()
        elif name == "stats":
            self._show_stats(data)
        elif name == "ffmpeg_missing":
            self._ffmpeg_ok = False
            self._update_state()
        elif name == "ffmpeg_ready":
            self._ffmpeg_ok = True
            self._update_state()
        elif name == "diagnostics":
            self._append_log(data["text"])
            self.diag_button.configure(state="normal")

    def _show_link(self) -> None:
        """The pill in "Right now": how the Deck is connected - by cable or over the network - or that nothing runs."""
        link = self._stream.get("link") if self._stream else ""
        if not link:
            self.live_card.pack_forget()
            self.now_pill.configure(fg_color=FIELD, border_color=FIELD_BORDER)
            self.now_link.configure(text=tr("now_idle"), text_color=DIM, image=None)
            self.now_badge.pack_forget()
            for part, _pad in self._now_parts:
                part.pack_forget()
            return
        if not self.live_card.winfo_manager():
            self.live_card.pack(fill="x", pady=(0, 4))
        glyph = "usb" if link == "usb" else "wifi" if link == "wifi" else "network"
        self.now_pill.configure(fg_color=GREEN_SOFT, border_color=GREEN_SOFT_BORDER)
        self.now_link.configure(text="  " + tr("link_" + link),
                                text_color=TEXT, image=icon(glyph, GREEN, 22))
        self.now_badge.pack(side="left", padx=(0, 12), pady=8)
        if not self._now_parts[0][0].winfo_ismapped():
            for part, pad in self._now_parts:
                part.pack(side="left", padx=pad)
        self.now_items[0].configure(text="  %s × %s" % (self._stream.get("width", "?"), self._stream.get("height", "?")))
        self.now_items[1].configure(text="  " + (self._stream.get("pipeline", "") or "—"))

    def _show_stats(self, data: Optional[dict]) -> None:
        if not data or not self._stream:
            self._show_link()
            self.now_line2.pack_forget()
            self._now_row.pack_configure(pady=(0, 16))
            return
        client = data.get("client") or {}
        latency = client.get("latency_ms", "")
        try:
            latency = "%.0f" % float(latency) if float(latency) >= 0 else "—"
        except ValueError:
            latency = "—"
        self.now_items[2].configure(text="  " + tr("now_fps") % data["fps"])
        self.now_line2.configure(text=tr("now_on_deck") % {
            "cfps": client.get("fps", "—"), "lat": latency, "rtt": data["rtt_ms"], "mbit": data["mbit"],
            "dec": client.get("decoder", "—")})
        if not self.now_line2.winfo_manager():
            self.now_line2.pack(anchor="w", padx=22, pady=(0, 14))
            self._now_row.pack_configure(pady=(0, 6))

    def _update_state(self) -> None:
        state, active = self._state, self.service.wants_stream
        if self.service.display_failed:
            text, colour, tray_state = tr("state_display_stalled"), RED, "error"
        elif not self._ffmpeg_ok:
            text, colour, tray_state = tr("state_no_ffmpeg"), RED, "error"
        elif state == "streaming":
            link = tr("link_" + (self._stream.get("link") or "network"))
            text, colour, tray_state = tr("state_streaming_short") % (self._client_name or "Steam Deck", link), GREEN, "streaming"
        elif state == "starting":
            text, colour, tray_state = tr("state_starting"), AMBER, "busy"
        elif state == "connecting":
            text, colour, tray_state = tr("state_connecting") % self._state_data.get("address", ""), AMBER, "busy"
        elif state == "searching" or active:
            mode = self.service.link_mode
            text, colour, tray_state = tr("state_searching" + ("" if mode == "auto" else "_" + mode)), AMBER, "busy"
        else:
            text, colour, tray_state = tr("state_idle"), FAINT, "idle"
        self.status_text.configure(text=text)
        label = "status_online" if tray_state == "streaming" else "status_" + tray_state
        self.status_dot.configure(text="●   " + tr(label), text_color=colour)
        previous = self.banner.cget("border_color")
        target = GREEN_SOFT_BORDER if tray_state == "streaming" else ACCENT_SOFT_BORDER
        if tray_state == "error":
            target = RED
        if getattr(self, "_banner_target", None) != target:
            self._banner_target = target
            self._transition("status", lambda t: self.banner.configure(border_color=blend(previous, target, t)))
        if active:
            self.toggle_button.configure(text="  " + tr("stop"), image=icon("stop", TEXT, 18),
                                         fg_color=FIELD, hover_color=FIELD_HOVER)
        else:
            self.toggle_button.configure(text="  " + tr("start"), image=icon("play", TEXT, 18),
                                         fg_color=ACCENT, hover_color=ACCENT_HOVER)
        self.tray.set_state(tray_state, "%s - %s" % (APP_NAME, text))

    # ---- window life cycle --------------------------------------------------------------------------
    def show_window(self) -> None:
        self.deiconify()
        self.lift()
        try:
            self.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def _on_close(self) -> None:
        if self.settings["minimize_to_tray"] and self.tray.available:
            self.withdraw()
            if not self._tray_tip_shown:
                self._tray_tip_shown = True
                self.tray.notify(tr("tray_hidden_title"), tr("tray_hidden_text"))
        else:
            self.quit_app()

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        for job in self._animations.values():
            self.after_cancel(job)
        self._animations.clear()
        try:
            self.withdraw()
        except Exception:  # noqa: BLE001
            pass
        self.tray.stop()
        threading.Thread(target=self._shutdown_then_exit, daemon=True).start()

    def _shutdown_then_exit(self) -> None:
        try:
            self.service.shutdown()
        finally:
            self.after(0, self.destroy)


def run_gui(settings: Settings, start_minimized: bool = False) -> int:
    if sys.platform == "win32":
        from . import winapi
        if not winapi.acquire_single_instance("DeckDisplay.SingleInstance"):
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, tr("already_running"), APP_NAME, 0x40)
            return 0
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    window = MainWindow(settings, start_minimized)
    window.mainloop()
    if window._quitting and window._update_package and (settings["auto_update"] or window._install_requested):
        update.install_windows(window._update_package)
    return 0
