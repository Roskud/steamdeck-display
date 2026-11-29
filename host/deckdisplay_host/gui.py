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

from . import APP_NAME, __version__, autostart, i18n
from .discovery import Device
from .displays import Display
from .i18n import tr
from .service import HostService
from .settings import Settings, config_dir
from .tray import Tray

log = logging.getLogger("deckdisplay.gui")

VDD_URL = "https://github.com/nomi-san/parsec-vdd#readme"
PROJECT_URL = "https://github.com/Roskud/steamdeck-display"

BG, CARD, CARD_ALT = "#0e131d", "#161d2b", "#1d2637"
TEXT, DIM, FAINT = "#e9eef6", "#9dabc0", "#6b7a92"
ACCENT, ACCENT_HOVER = "#1f8ae0", "#1873bd"
GREEN, AMBER, RED = "#3ddc84", "#ffb74d", "#ff6b6b"
STOP, STOP_HOVER = "#c2463f", "#a23a34"

i18n.register({
    "subtitle": ("Second monitor on your Steam Deck", "Второй монитор на Steam Deck"),
    "tab_main": ("Main", "Главная"),
    "tab_settings": ("Settings", "Настройки"),
    "tab_log": ("Log", "Журнал"),
    "start": ("Start", "Старт"),
    "stop": ("Stop", "Стоп"),
    "state_idle": ("Stopped", "Остановлено"),
    "state_searching": ("Looking for a Steam Deck (USB cable or network)…", "Поиск Steam Deck (кабель USB или сеть)…"),
    "state_searching_usb": ("Waiting for a Steam Deck on the USB cable…", "Жду Steam Deck по кабелю USB…"),
    "state_searching_network": ("Looking for a Steam Deck on the network…", "Поиск Steam Deck в сети…"),
    "state_connecting": ("Connecting to %s…", "Подключение к %s…"),
    "state_starting": ("Starting the stream…", "Запуск трансляции…"),
    "state_streaming": ("Streaming to %s  ·  %s", "Идёт трансляция на %s  ·  %s"),
    "state_no_ffmpeg": ("FFmpeg not found", "FFmpeg не найден"),
    "card_device": ("Steam Deck", "Steam Deck"),
    "device_none": ("No device found yet. Start DeckDisplay on the Steam Deck.",
                    "Устройство пока не найдено. Запустите DeckDisplay на Steam Deck."),
    "dev_cable": ("USB cable", "кабель USB"),
    "dev_network": ("network", "сеть"),
    "dev_both": ("USB cable + network", "кабель USB + сеть"),
    "link_label": ("Connection:", "Подключение:"),
    "link_auto": ("Automatic", "Авто"),
    "link_usb_only": ("USB cable", "Кабель USB"),
    "link_network_only": ("Wi-Fi / network", "Wi-Fi / сеть"),
    "link_hint_auto": ("The USB cable is used whenever it is plugged in, otherwise Wi-Fi or Ethernet.",
                       "Если кабель USB подключён, трансляция идёт по нему, иначе — по Wi-Fi или Ethernet."),
    "link_hint_usb": ("Only the USB cable is used. Without the cable nothing is streamed.",
                      "Только кабель USB. Без кабеля трансляция не идёт."),
    "link_hint_network": ("Only Wi-Fi or Ethernet is used, even while the cable is plugged in.",
                          "Только Wi-Fi или Ethernet, даже если кабель подключён."),
    "link_missing_usb": ("The Steam Deck is not reachable by cable right now: check the cable and that the USB link "
                         "is enabled on the Deck.",
                         "По кабелю Steam Deck сейчас не виден: проверьте кабель и что на Deck включена USB-связь."),
    "link_missing_network": ("The Steam Deck is not reachable over the network right now (only by cable).",
                             "По сети Steam Deck сейчас не виден (только по кабелю)."),
    "device_auto": ("First one found", "Первое найденное"),
    "manual_label": ("Or enter its address:", "Или введите адрес вручную:"),
    "manual_placeholder": ("for example 192.168.1.50", "например 192.168.1.50"),
    "connect": ("Connect", "Подключить"),
    "card_display": ("Screen to show", "Что показывать"),
    "display_auto": ("Automatic (virtual, else second, else main screen)",
                     "Автоматически (виртуальный → второй → основной экран)"),
    "display_primary": ("main", "основной"),
    "display_virtual": ("virtual", "виртуальный"),
    "refresh": ("Refresh", "Обновить"),
    "display_hint": ("To use the Deck as an extra monitor (not a copy of the main one), Windows needs a virtual display.",
                     "Чтобы Deck стал дополнительным монитором (а не копией основного), Windows нужен виртуальный дисплей."),
    "display_help": ("How to add one", "Как его добавить"),
    "display_hint_ok": ("The virtual display is installed: while a Deck is connected, it is a separate screen you can drag windows onto.",
                        "Виртуальный дисплей установлен: пока Deck подключён, это отдельный экран, на который можно перетаскивать окна."),
    "vdd_about": ("Virtual display…", "Виртуальный дисплей…"),
    "vdd_install": ("Install the virtual display", "Установить виртуальный дисплей"),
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
    "card_now": ("Right now", "Сейчас"),
    "now_idle": ("Nothing is being streamed.", "Трансляция не идёт."),
    "now_link": ("Connection: %s  (%s)", "Подключение: %s  (%s)"),
    "now_line1": ("%(fps).0f fps  ·  %(mbit).1f Mbit/s  ·  %(size)s  ·  %(pipeline)s",
                  "%(fps).0f кадр/с  ·  %(mbit).1f Мбит/с  ·  %(size)s  ·  %(pipeline)s"),
    "now_line2": ("On the Deck: %(cfps)s fps  ·  latency %(lat)s ms  ·  network %(rtt).1f ms  ·  decoder %(dec)s",
                  "На Deck: %(cfps)s кадр/с  ·  задержка %(lat)s мс  ·  сеть %(rtt).1f мс  ·  декодер %(dec)s"),
    "sec_quality": ("Picture", "Изображение"),
    "fps": ("Frames per second", "Кадров в секунду"),
    "auto": ("Auto", "Авто"),
    "bitrate": ("Bitrate", "Битрейт"),
    "bitrate_value": ("%d Mbit/s", "%d Мбит/с"),
    "auto_bitrate": ("Lower the bitrate automatically when the network is slow",
                     "Автоматически снижать битрейт, если сеть не успевает"),
    "encoder": ("Video encoder", "Кодировщик видео"),
    "enc_auto": ("Automatic", "Автоматически"),
    "enc_x264": ("Processor (x264)", "Процессор (x264)"),
    "capture": ("Capture method", "Способ захвата экрана"),
    "scale": ("Picture size", "Размер картинки"),
    "scale_fit": ("Fit the Deck's screen", "Под экран Deck"),
    "scale_native": ("As is", "Без изменения"),
    "cursor": ("Show the mouse pointer", "Показывать курсор мыши"),
    "sec_input": ("Control from the Deck", "Управление с Deck"),
    "touch": ("Touch screen", "Сенсорный экран"),
    "touch_touch": ("Windows touch", "Касания Windows"),
    "touch_mouse": ("Acts as mouse", "Как мышь"),
    "touch_off": ("Off", "Выключен"),
    "allow_input": ("Mouse and keyboard from the Deck", "Мышь и клавиатура с Deck"),
    "sec_app": ("Program", "Программа"),
    "auto_connect": ("Start streaming as soon as a Steam Deck is found", "Начинать трансляцию, как только найден Steam Deck"),
    "autostart": ("Start together with Windows", "Запускать вместе с Windows"),
    "minimize_to_tray": ("Closing the window keeps the program running in the notification area",
                         "При закрытии окна оставаться в области уведомлений"),
    "virtual_display": ("Add a virtual screen for the Deck while it is connected (Parsec virtual display)",
                        "Добавлять виртуальный экран для Deck, пока он подключён (виртуальный дисплей Parsec)"),
    "keep_awake": ("While streaming, do not let the PC sleep or turn its screens off",
                   "Во время трансляции не давать ПК засыпать и гасить экраны"),
    "start_minimized": ("Start minimised", "Запускаться свёрнутой"),
    "language": ("Language", "Язык"),
    "language_note": ("The language changes after a restart.", "Язык изменится после перезапуска программы."),
    "diagnostics": ("Run diagnostics", "Диагностика"),
    "open_folder": ("Open the log folder", "Открыть папку с журналом"),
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

_ENCODERS = [("auto", "enc_auto"), ("nvenc", "NVIDIA NVENC"), ("amf", "AMD AMF"), ("qsv", "Intel QuickSync"),
             ("x264", "enc_x264"), ("mf", "Media Foundation")]
_CAPTURES = [("auto", "enc_auto"), ("ddagrab", "Desktop Duplication"), ("gfxcapture", "Windows Graphics Capture"),
             ("gdigrab", "GDI")]
_FPS = [(0, "auto"), (30, "30"), (60, "60")]
_TOUCH = [("touch", "touch_touch"), ("mouse", "touch_mouse"), ("off", "touch_off")]
_SCALES = [("fit", "scale_fit"), ("native", "scale_native")]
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


class Choice:
    """An option menu bound to one setting: shows labels, stores values."""

    def __init__(self, parent, options, value, on_change, width=250):
        self._values = [v for v, _ in options]
        self._labels = [_label(key) for _, key in options]
        self._on_change = on_change
        self.widget = ctk.CTkOptionMenu(parent, values=self._labels, width=width, command=self._changed,
                                        fg_color=CARD_ALT, button_color=CARD_ALT, button_hover_color="#2a3650")
        self.widget.set(self._labels[self._values.index(value)] if value in self._values else self._labels[0])

    def _changed(self, label: str) -> None:
        self._on_change(self._values[self._labels.index(label)])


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
        self._tray_tip_shown = False
        self._ffmpeg_ok = True

        self.title(APP_NAME)
        self.geometry("860x690")
        self.minsize(780, 600)
        self._set_icon()

        self.service = HostService(settings, lambda name, data: self._events.put((name, data)))
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.tray = Tray(asset("icon.png"), APP_NAME, tr, on_show=lambda: self.after(0, self.show_window),
                         on_toggle=lambda: self.after(0, self._toggle), on_quit=lambda: self.after(0, self.quit_app),
                         is_active=lambda: self.service.wants_stream)
        self.tray.start()

        self._refresh_displays()
        self._update_state()
        self.service.start()
        self.after(100, self._poll)
        self.after(3000, self._periodic)
        if (start_minimized or settings["start_minimized"]) and self.tray.available:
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
        header = ctk.CTkFrame(self, fg_color=CARD, corner_radius=0, height=84)
        header.pack(fill="x")
        header.pack_propagate(False)
        titles = ctk.CTkFrame(header, fg_color="transparent")
        titles.pack(side="left", padx=22)
        ctk.CTkLabel(titles, text=APP_NAME, font=ctk.CTkFont(size=24, weight="bold"), text_color=TEXT).pack(anchor="w")
        ctk.CTkLabel(titles, text=tr("subtitle"), font=ctk.CTkFont(size=12), text_color=DIM).pack(anchor="w")
        self.toggle_button = ctk.CTkButton(header, text=tr("start"), width=130, height=42, corner_radius=10,
                                           font=ctk.CTkFont(size=15, weight="bold"), command=self._toggle)
        self.toggle_button.pack(side="right", padx=22)
        status = ctk.CTkFrame(header, fg_color=CARD_ALT, corner_radius=18)
        status.pack(side="right", padx=4)
        self.status_dot = ctk.CTkLabel(status, text="●", font=ctk.CTkFont(size=15), text_color=FAINT)
        self.status_dot.pack(side="left", padx=(14, 6), pady=7)
        self.status_text = ctk.CTkLabel(status, text="", font=ctk.CTkFont(size=13), text_color=TEXT)
        self.status_text.pack(side="left", padx=(0, 16))

        self.tabs = ctk.CTkTabview(self, fg_color=BG, segmented_button_fg_color=CARD,
                                   segmented_button_selected_color=ACCENT, segmented_button_selected_hover_color=ACCENT_HOVER,
                                   segmented_button_unselected_color=CARD, corner_radius=10)
        self.tabs.pack(fill="both", expand=True, padx=14, pady=(6, 4))
        self._tab_names = [tr("tab_main"), tr("tab_settings"), tr("tab_log")]
        for name in self._tab_names:
            self.tabs.add(name)
        self._build_main(self.tabs.tab(self._tab_names[0]))
        self._build_settings(self.tabs.tab(self._tab_names[1]))
        self._build_log(self.tabs.tab(self._tab_names[2]))

        footer = ctk.CTkLabel(self, text="%s %s" % (APP_NAME, __version__), font=ctk.CTkFont(size=11), text_color=FAINT)
        footer.pack(side="bottom", anchor="e", padx=18, pady=(0, 6))

    def _card(self, parent, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=12)
        card.pack(fill="x", padx=4, pady=(0, 10))
        ctk.CTkLabel(card, text=title, font=ctk.CTkFont(size=15, weight="bold"), text_color=TEXT).pack(
            anchor="w", padx=16, pady=(12, 6))
        return card

    def _build_main(self, tab) -> None:
        device = self._card(tab, tr("card_device"))
        self.device_menu = ctk.CTkOptionMenu(device, values=[tr("device_none")], command=self._device_chosen, width=520,
                                             fg_color=CARD_ALT, button_color=CARD_ALT, button_hover_color="#2a3650",
                                             dynamic_resizing=False)
        self.device_menu.pack(anchor="w", padx=16, pady=(0, 6))
        link = ctk.CTkFrame(device, fg_color="transparent")
        link.pack(fill="x", padx=16, pady=(0, 2))
        ctk.CTkLabel(link, text=tr("link_label"), text_color=DIM).pack(side="left")
        self._link_modes = [("auto", tr("link_auto")), ("usb", tr("link_usb_only")), ("network", tr("link_network_only"))]
        self.link_buttons = ctk.CTkSegmentedButton(link, values=[label for _mode, label in self._link_modes],
                                                   command=self._link_chosen, fg_color=CARD_ALT,
                                                   unselected_color=CARD_ALT, unselected_hover_color="#2a3650")
        self.link_buttons.pack(side="left", padx=10)
        self.link_buttons.set(dict(self._link_modes).get(self.service.link_mode, self._link_modes[0][1]))
        self.link_hint = ctk.CTkLabel(device, text="", text_color=FAINT, font=ctk.CTkFont(size=12), wraplength=760,
                                      justify="left")
        self.link_hint.pack(anchor="w", padx=18, pady=(0, 6))
        manual = ctk.CTkFrame(device, fg_color="transparent")
        manual.pack(fill="x", padx=16, pady=(0, 14))
        ctk.CTkLabel(manual, text=tr("manual_label"), text_color=DIM).pack(side="left")
        self.manual_entry = ctk.CTkEntry(manual, width=220, placeholder_text=tr("manual_placeholder"),
                                         fg_color=CARD_ALT, border_color="#2a3650")
        self.manual_entry.pack(side="left", padx=10)
        if self.settings["manual_address"]:
            self.manual_entry.insert(0, self.settings["manual_address"])
        self.manual_entry.bind("<Return>", lambda _e: self._connect_manual())
        ctk.CTkButton(manual, text=tr("connect"), width=110, command=self._connect_manual,
                      fg_color=CARD_ALT, hover_color="#2a3650").pack(side="left")

        display = self._card(tab, tr("card_display"))
        row = ctk.CTkFrame(display, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 8))
        self.display_menu = ctk.CTkOptionMenu(row, values=[tr("display_auto")], command=self._display_chosen, width=520,
                                              fg_color=CARD_ALT, button_color=CARD_ALT, button_hover_color="#2a3650",
                                              dynamic_resizing=False)
        self.display_menu.pack(side="left")
        ctk.CTkButton(row, text=tr("refresh"), width=110, command=lambda: self._refresh_displays(force=True),
                      fg_color=CARD_ALT, hover_color="#2a3650").pack(side="left", padx=10)
        hint = ctk.CTkFrame(display, fg_color="transparent")
        hint.pack(fill="x", padx=16, pady=(0, 14))
        self.display_hint = ctk.CTkLabel(hint, text=tr("display_hint"), text_color=DIM, wraplength=520, justify="left")
        self.display_hint.pack(side="left")
        self.vdd_button = ctk.CTkButton(hint, text=tr("display_help"), width=230, command=self._vdd_button_pressed)
        self.vdd_button.pack(side="right")

        now = self._card(tab, tr("card_now"))
        self.now_link = ctk.CTkLabel(now, text="", text_color=GREEN, font=ctk.CTkFont(size=14, weight="bold"))
        self.now_line1 = ctk.CTkLabel(now, text=tr("now_idle"), text_color=TEXT, font=ctk.CTkFont(size=14))
        self.now_line1.pack(anchor="w", padx=16)
        self.now_line2 = ctk.CTkLabel(now, text="", text_color=DIM)
        self.now_line2.pack(anchor="w", padx=16, pady=(0, 14))

    def _row(self, parent, label: str) -> ctk.CTkFrame:
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=5)
        ctk.CTkLabel(row, text=label, text_color=TEXT, width=230, anchor="w").pack(side="left")
        return row

    def _switch(self, parent, label: str, value: bool, command) -> ctk.CTkSwitch:
        switch = ctk.CTkSwitch(parent, text=label, command=lambda: command(bool(switch.get())), text_color=TEXT,
                               progress_color=ACCENT)
        switch.pack(anchor="w", padx=16, pady=6)
        if value:
            switch.select()
        return switch

    def _build_settings(self, tab) -> None:
        s = self.settings
        scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        scroll.pack(fill="both", expand=True)

        quality = self._card(scroll, tr("sec_quality"))
        row = self._row(quality, tr("fps"))
        labels = [_label(key) for _, key in _FPS]
        self.fps_buttons = ctk.CTkSegmentedButton(row, values=labels, selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
                                                  command=lambda label: self._set("fps", _FPS[labels.index(label)][0]))
        self.fps_buttons.set(labels[[v for v, _ in _FPS].index(s["fps"])] if s["fps"] in [v for v, _ in _FPS] else labels[0])
        self.fps_buttons.pack(side="left")

        row = self._row(quality, tr("bitrate"))
        self.bitrate_slider = ctk.CTkSlider(row, from_=2, to=80, number_of_steps=78, width=300, command=self._bitrate_moved,
                                            progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_HOVER)
        self.bitrate_slider.set(min(80, int(s["bitrate_mbps"])))
        self.bitrate_slider.pack(side="left")
        self.bitrate_label = ctk.CTkLabel(row, text=tr("bitrate_value") % int(s["bitrate_mbps"]), text_color=DIM, width=110)
        self.bitrate_label.pack(side="left", padx=10)
        self._switch(quality, tr("auto_bitrate"), s["auto_bitrate"], lambda v: self._set("auto_bitrate", v))

        row = self._row(quality, tr("scale"))
        Choice(row, _SCALES, s["scale"], lambda v: self._set("scale", v)).widget.pack(side="left")
        row = self._row(quality, tr("encoder"))
        Choice(row, _ENCODERS, s["encoder"], lambda v: self._set("encoder", v)).widget.pack(side="left")
        row = self._row(quality, tr("capture"))
        Choice(row, _CAPTURES, s["capture"], lambda v: self._set("capture", v)).widget.pack(side="left")
        self._switch(quality, tr("cursor"), s["draw_cursor"], lambda v: self._set("draw_cursor", v))
        ctk.CTkFrame(quality, fg_color="transparent", height=6).pack()

        control = self._card(scroll, tr("sec_input"))
        row = self._row(control, tr("touch"))
        Choice(row, _TOUCH, s["touch_mode"], lambda v: self._set("touch_mode", v)).widget.pack(side="left")
        self._switch(control, tr("allow_input"), s["allow_input"], lambda v: self._set("allow_input", v))
        ctk.CTkFrame(control, fg_color="transparent", height=6).pack()

        app = self._card(scroll, tr("sec_app"))
        self._switch(app, tr("auto_connect"), s["auto_connect"], lambda v: self._set("auto_connect", v, restart=False))
        autostart_switch = self._switch(app, tr("autostart"), autostart.is_enabled(), self._set_autostart)
        if not autostart.supported():
            autostart_switch.configure(state="disabled")
        self._switch(app, tr("keep_awake"), s["keep_awake"], lambda v: self._set("keep_awake", v, restart=False))
        if sys.platform == "win32":
            self._switch(app, tr("virtual_display"), s["virtual_display"],
                         lambda v: self._set("virtual_display", v, restart=False))
        self._switch(app, tr("minimize_to_tray"), s["minimize_to_tray"], lambda v: self._set("minimize_to_tray", v, restart=False))
        self._switch(app, tr("start_minimized"), s["start_minimized"], lambda v: self._set("start_minimized", v, restart=False))
        row = self._row(app, tr("language"))
        Choice(row, _LANGS, s["language"], self._set_language, width=160).widget.pack(side="left")
        self.language_note = ctk.CTkLabel(row, text="", text_color=AMBER)
        self.language_note.pack(side="left", padx=10)
        buttons = ctk.CTkFrame(app, fg_color="transparent")
        buttons.pack(fill="x", padx=16, pady=(8, 14))
        self.diag_button = ctk.CTkButton(buttons, text=tr("diagnostics"), width=170, command=self._run_diagnostics,
                                         fg_color=CARD_ALT, hover_color="#2a3650")
        self.diag_button.pack(side="left")
        ctk.CTkButton(buttons, text=tr("open_folder"), width=220, command=self._open_log_folder,
                      fg_color=CARD_ALT, hover_color="#2a3650").pack(side="left", padx=10)

    def _build_log(self, tab) -> None:
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.pack(fill="x", pady=(0, 6))
        ctk.CTkButton(bar, text=tr("copy"), width=110, command=self._copy_log, fg_color=CARD_ALT,
                      hover_color="#2a3650").pack(side="left", padx=(4, 8))
        ctk.CTkButton(bar, text=tr("clear"), width=110, command=self._clear_log, fg_color=CARD_ALT,
                      hover_color="#2a3650").pack(side="left")
        self.log_box = ctk.CTkTextbox(tab, fg_color="#0a0e16", text_color="#c7d2e2", wrap="word",
                                      font=ctk.CTkFont(family="Consolas" if sys.platform == "win32" else "monospace", size=12))
        self.log_box.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.log_box.configure(state="disabled")

    # ---- settings ---------------------------------------------------------------------------
    def _set(self, key: str, value, restart: bool = True) -> None:
        self.settings.set(key, value)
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

    def _link_chosen(self, label: str) -> None:
        mode = next((mode for mode, text in self._link_modes if text == label), "auto")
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
        displays = self.service.displays(refresh=True)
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
        if force:
            self.service.display_changed()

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
            self.vdd_button.configure(text=tr("vdd_about"), fg_color=CARD_ALT, hover_color="#2a3650")
        elif self._can_install_vdd():
            self.display_hint.configure(text=tr("display_hint"), text_color=DIM)
            self.vdd_button.configure(text=tr("vdd_install"), fg_color=ACCENT, hover_color=ACCENT_HOVER)
        else:
            self.display_hint.configure(text=tr("display_hint"), text_color=DIM)
            self.vdd_button.configure(text=tr("display_help"), fg_color=ACCENT, hover_color=ACCENT_HOVER)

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
                ctk.CTkButton(buttons, text=tr("vdd_remove"), fg_color=CARD_ALT, hover_color="#2a3650",
                              command=lambda: self._run_vdd("remove", report)).pack(side="left", padx=(0, 10))
        else:
            ctk.CTkButton(buttons, text=tr("vdd_download"), fg_color=CARD_ALT, hover_color="#2a3650",
                          command=lambda: webbrowser.open(VDD_URL)).pack(side="left", padx=(0, 10))
        if vdisplay.driver_installed() and not vdisplay.installed_by_us():
            # Someone else's old-style Virtual Display Driver: it can be given the Deck's resolution.
            ctk.CTkButton(buttons, text=tr("vdd_add"), fg_color=CARD_ALT, hover_color="#2a3650",
                          command=add_mode).pack(side="left", padx=(0, 10))
        if sys.platform == "win32":
            ctk.CTkButton(buttons, text=tr("vdd_settings"), fg_color=CARD_ALT, hover_color="#2a3650",
                          command=lambda: os.startfile("ms-settings:display")).pack(side="left")  # noqa: S606
        ctk.CTkButton(buttons, text=tr("close"), width=100, fg_color=CARD_ALT, hover_color="#2a3650",
                      command=dialog.destroy).pack(side="right")
        dialog.after(150, dialog.lift)

    def _run_diagnostics(self) -> None:
        from .cli import run_selftest
        self.diag_button.configure(state="disabled")
        self.tabs.set(self._tab_names[2])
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
    def _poll(self) -> None:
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
            self.after(100, self._poll)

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
        if name == "log":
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
        """The line that says how the Deck is connected right now: by cable or over the network."""
        link = self._stream.get("link") if self._stream else ""
        if not link:
            self.now_link.pack_forget()
            return
        self.now_link.configure(text=tr("now_link") % (tr("link_" + link), self._stream.get("address", "")),
                                text_color=GREEN if link == "usb" else TEXT)
        self.now_link.pack(anchor="w", padx=16, before=self.now_line1)

    def _show_stats(self, data: Optional[dict]) -> None:
        if not data or not self._stream:
            self._show_link()
            self.now_line1.configure(text=tr("now_idle"))
            self.now_line2.configure(text="")
            return
        client = data.get("client") or {}
        latency = client.get("latency_ms", "")
        try:
            latency = "%.0f" % float(latency) if float(latency) >= 0 else "—"
        except ValueError:
            latency = "—"
        self.now_line1.configure(text=tr("now_line1") % {
            "fps": data["fps"], "mbit": data["mbit"], "pipeline": self._stream.get("pipeline", ""),
            "size": "%s × %s" % (self._stream.get("width", "?"), self._stream.get("height", "?"))})
        self.now_line2.configure(text=tr("now_line2") % {
            "cfps": client.get("fps", "—"), "lat": latency, "rtt": data["rtt_ms"], "dec": client.get("decoder", "—")})

    def _update_state(self) -> None:
        state, active = self._state, self.service.wants_stream
        if not self._ffmpeg_ok:
            text, colour, tray_state = tr("state_no_ffmpeg"), RED, "error"
        elif state == "streaming":
            link = tr("link_" + (self._stream.get("link") or "network"))
            text, colour, tray_state = tr("state_streaming") % (self._client_name or "Steam Deck", link), GREEN, "streaming"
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
        self.status_dot.configure(text_color=colour)
        if active:
            self.toggle_button.configure(text=tr("stop"), fg_color=STOP, hover_color=STOP_HOVER)
        else:
            self.toggle_button.configure(text=tr("start"), fg_color=ACCENT, hover_color=ACCENT_HOVER)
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
    return 0
