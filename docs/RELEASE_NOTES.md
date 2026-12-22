## DeckDisplay 3.0.2

- Окно Windows теперь можно изменять по размеру: интерфейс масштабируется целиком на High-DPI дисплеях, а координаты нажатий корректно преобразуются в логическую раскладку. Добавлена проверка реального увеличения окна в packaged smoke-тесте.
- При вводе неверного IP или `IP:порт` поле сразу показывает понятную ошибку вместо молчаливого отказа сохранить адрес. В режиме ожидания уменьшено число пробуждений интерфейса и его фоновая нагрузка.
- Windows и Steam Deck используют Rust. Захват работает через Windows Graphics Capture, кодирование — через Media Foundation H.264, декодирование на Deck — через OpenH264. FFmpeg во время работы не требуется.
- Для отдельного рабочего стола используется подписанный MttVDD 26.12.3 и только явно выделенный отключённый монитор. DeckDisplay не переключает глобально весь рабочий стол в Extend и не использует опасный `SETDISPLAYCOUNT`. Установка не добавляет доверенные сертификаты, не отключает Secure Boot и не включает тестовый режим Windows; Windows может один раз запросить подтверждение издателя SignPath Foundation.
- Автоматического перехода на Parsec нет. Резервный режим доступен только после отдельной явной настройки.
- Добавлены восстановление установившегося стрима после краткого обрыва TCP, повторный ключевой кадр, защита от смены Deck во время reconnect и очистка выделенного монитора после Stop, аварийного завершения или истечения окна восстановления.
- Нативные касания Windows не подменяются эмуляцией мыши. Доступны режимы дублирования физического экрана и расширения на выделенный VDD.
- **Windows 10 (2004 и новее) или Windows 11, x64:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz` и один раз вручную запустите `./install.sh` из нового архива. Не удаляйте прежнюю версию; после установки перезапустите клиент. Для новой настройки кабеля используйте `./install.sh --usb`. Обычный `./install.sh` также обновляет существующую USB-службу, а `./install.sh --no-usb` пропускает её обновление.
- Лаборатория подтвердила 30 циклов 1280×800 при 60 Гц в SDR, WGC, аварийную очистку, быстрый Stop/Start, TCP reconnect и установленный пакет. Это не заменяет проверку на вашем оборудовании. Причина ранее наблюдавшегося зависания Windows на AMD не доказана; при повторении прекратите использование отдельного виртуального экрана и проверьте дублирование физического монитора. Режимы 90 Гц и HDR этим выпуском не квалифицированы.

### English

- The Windows window is now resizable with consistent High-DPI scaling and logical mouse-coordinate conversion. The packaged smoke test verifies a real window resize.
- Invalid IP and `IP:port` input now shows a clear error instead of silently refusing to save. Idle GUI wakeups and background work are reduced.
- Windows and Steam Deck use Rust. Windows Graphics Capture feeds Media Foundation H.264, and the Deck decodes with OpenH264. FFmpeg is not required at runtime.
- A separate desktop uses signed MttVDD 26.12.3 and only an explicitly selected, disabled monitor. DeckDisplay does not globally switch the desktop to Extend and never uses the unsafe `SETDISPLAYCOUNT`. Installation does not add trusted certificates, disable Secure Boot, or enable Windows test mode. Windows may ask once to approve the SignPath Foundation publisher.
- There is no automatic Parsec fallback. The backup backend requires separate explicit configuration.
- An established stream can recover from a brief TCP interruption with a fresh keyframe. Reconnect rejects a changed Deck identity, and Stop, forced termination, or reconnect timeout releases the dedicated monitor.
- Native Windows touch input is not replaced with mouse emulation. Both physical-display mirroring and a dedicated VDD desktop are available.
- On **Windows 10 (2004 or later) or Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh` from the new archive once. Do not uninstall first; restart the client after updating. Use `./install.sh --usb` for a new cable setup. A plain `./install.sh` also refreshes an existing USB service; `./install.sh --no-usb` skips that service update.
- Laboratory checks covered 30 cycles at 1280×800, 60 Hz, SDR, WGC, crash cleanup, immediate Stop/Start, TCP reconnect, and the installed package. They do not replace testing on your hardware. The cause of the previously reported AMD Windows freeze is unproven; if it recurs, stop using the separate virtual display and test physical-display mirroring. This release does not qualify 90 Hz or HDR.
