DeckDisplay for Steam Deck
==========================

Install (Desktop Mode): open this folder in Dolphin, right-click an empty
spot > "Open Terminal Here", then run

    ./install.sh

DeckDisplay is copied into your home folder, gets a desktop icon and is added
to your Steam library (Non-Steam section). Start it from Gaming Mode or from
the desktop, then run DeckDisplay.exe on the PC: the picture appears by itself.

USB cable (the Deck plugged straight into the PC): run "./install.sh --usb"
instead. Before that, once: set "USB Dual-Role Device" to DRD in the BIOS
(power off, hold Volume+ and press Power > Setup Utility > Advanced > USB
Configuration) and give your user a password with "passwd".

Updating: run ./install.sh from the new version again. If the USB cable link
is set up, its service is updated too (sudo asks for your password).

While it runs: Start + Select (or a three-finger tap) opens the menu.

Full instructions and troubleshooting:
    https://github.com/Roskud/steamdeck-display

--------------------------------------------------------------------------

DeckDisplay для Steam Deck
==========================

Установка (режим рабочего стола): откройте эту папку в Dolphin, щёлкните
правой кнопкой по пустому месту > «Открыть терминал», затем выполните

    ./install.sh

DeckDisplay скопируется в домашнюю папку, появится значок на рабочем столе и
ярлык в библиотеке Steam (раздел «Сторонние»). Запустите его из игрового
режима или с рабочего стола, затем запустите DeckDisplay.exe на ПК —
изображение появится само.

USB-кабель (Deck напрямую к ПК): запустите "./install.sh --usb". Перед этим
один раз включите в BIOS режим "USB Dual-Role Device" = DRD (выключить Deck,
зажать «Громкость +» и нажать питание > Setup Utility > Advanced > USB
Configuration) и задайте пароль пользователя командой "passwd".

Обновление: запустите ./install.sh из новой версии ещё раз. Если подключение
по USB-кабелю настроено, его служба тоже обновится (sudo спросит пароль).

Во время работы: Start + Select (или касание тремя пальцами) открывает меню.

Полная инструкция и решение проблем:
    https://github.com/Roskud/steamdeck-display
