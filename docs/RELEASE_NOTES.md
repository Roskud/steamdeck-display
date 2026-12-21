## DeckDisplay 3.0.0

- Приложения Windows и Steam Deck перенесены на Rust. Windows использует Windows Graphics Capture и системный кодировщик Media Foundation H.264. Клиент Steam Deck декодирует через OpenH264 и показывает кадры через SDL2. Для запуска обоих приложений FFmpeg не нужен.
- Если кодировщик занят, перед ним ждёт только самый свежий необработанный кадр. Протокол v1 сохраняется. Для виртуального экрана используется драйвер Parsec.
- Windows ограничивает ожидание остановки захвата и после сбоя виртуального экрана ждёт ручного выбора режима. Закрытие программы само не запускает установщик.
- На Steam Deck после отключения последний кадр больше не закрывает экран ожидания.
- **Windows 10 (2004 и новее) или Windows 11, x64:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте портативный `DeckDisplay-Windows-x64.zip`. Драйвер Parsec нужен для отдельного виртуального рабочего стола, но не для дублирования физического монитора.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz`. Если DeckDisplay уже установлен, один раз запустите `./install.sh` из нового архива вручную. Не удаляйте прежнюю версию; после установки перезапустите клиент. Для новой настройки кабеля используйте `./install.sh --usb`. Если USB-служба уже настроена, обычный `./install.sh` обновит и её. `./install.sh --no-usb` не обновляет системную службу. Автообновление клиента системную службу не меняет.
- Тесты с виртуальным USB-кабелем не заменяют проверку на физическом Steam Deck. Причина ранее наблюдавшегося зависания рабочего стола Windows на AMD не подтверждена; если оно повторяется, оставьте виртуальный экран выключенным и используйте дублирование.

### English

- Both applications now use Rust. Windows Graphics Capture feeds Microsoft Media Foundation H.264, and the Steam Deck client uses OpenH264 to decode and SDL2 to display frames. Neither application requires FFmpeg at runtime.
- When the encoder is busy, only the newest raw frame waits. Protocol v1 is unchanged. The separate virtual desktop uses the Parsec driver.
- Windows limits the capture shutdown wait and requires you to choose a mode after a virtual display failure. Quitting DeckDisplay does not start Setup.
- On Steam Deck, the last frame no longer covers the waiting screen after disconnecting.
- On **Windows 10 (2004 or later) or Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip` for portable use. Parsec is optional for mirroring a physical display. On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode. If DeckDisplay is already installed, run `./install.sh` from the new archive manually once. Do not uninstall first; restart the client after updating. Use `./install.sh --usb` to set up a new cable link, or plain `./install.sh` to refresh an existing USB service. `./install.sh --no-usb` skips the system service update. The client auto-updater does not change the system service.
- Virtual USB testing does not verify physical Steam Deck hardware. The cause of the earlier AMD desktop freeze is unconfirmed. If it recurs, leave the virtual display off and mirror a physical display instead.
