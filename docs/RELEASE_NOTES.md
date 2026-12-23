## DeckDisplay 3.0.10

- Исправлено постоянное зависание картинки, когда `deckdisplay-video.exe` остаётся живым, но навсегда блокируется в `Media Foundation ProcessInput`, `ProcessOutput` или синхронной записи в stdout. Раньше после первого кадра host мог бессрочно ждать такой helper, а закрытие его stdout считалось окончательной ошибкой с `no_retry`.
- Helper теперь четыре раза в секунду передаёт служебный heartbeat и отдельные счётчики capture/convert/encode. Host различает неподвижный рабочий стол и живой, но зависший конвейер: отсутствие heartbeat 4 с или блокировка одной MF/pipe-стадии более 4 с приводит к перезапуску helper.
- После восстановления заново создаются WGC и Media Foundation; Deck получает новый codec config и fresh IDR. Обычный TCP reconnect и смена расположения виртуального монитора не требуются. Серия восстановлений ограничена тремя подряд; после 30 секунд стабильной работы счётчик сбрасывается. Неубившийся helper по-прежнему помещается в quarantine и не допускает небезопасного второго захвата.
- Неожиданное завершение helper и отсутствие первого кадра также получили ограниченное восстановление вместо немедленного окончательного зависания. Диагностика в `deckdisplay.log` указывает конкретную стадию и счётчики кадров.
- Добавлен end-to-end regression: реальный стрим останавливается внутри `ProcessInput` на 90-м кадре на 30 секунд. Host обязан обнаружить именно эту стадию, один раз восстановить helper, а реальный Deck client — декодировать 360 кадров и сохранить корректное изображение. Fault injection доступен только в loopback test-pattern и не действует в режимах monitor/window/raw.
- Полный CI повторно проверил три обычных loopback-стрима, сценарий зависшего MF, реальный WGC, native input, packaged smoke, 25 циклов tray и installer/soak. Отдельный MttVDD lab подтвердил первый IDR без драйвера, автоматическую установку pinned MttVDD, native touch и 30 циклов WGC/очистки.
- **Windows 10 (2004+) / Windows 11, x64:** `DeckDisplay-Setup-x64.exe` или `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** распакуйте `DeckDisplay-SteamDeck.tar.gz` в режиме рабочего стола и запустите `./install.sh`.
- Исправлен подтверждённый класс зависания, но hosted CI не заполняет VRAM RX 9070 XT и не запускает вашу локальную нейронку. Повторите вход в игру и нагрузку нейронкой на своём ПК; при повторении сохраните `deckdisplay.log` и F8-диагностику. 90 Гц и HDR отдельно не квалифицированы.

### English

- Fixed a permanent picture freeze when `deckdisplay-video.exe` remains alive but blocks indefinitely in Media Foundation `ProcessInput`, `ProcessOutput`, or synchronous stdout output. Previously the host could wait forever after the first frame, and encoder stdout closure was treated as a terminal `no_retry` failure.
- The helper now emits a health heartbeat four times per second with separate capture/convert/encode counters. The host distinguishes a static desktop from a live-but-stalled pipeline: no heartbeat for 4 seconds, or one MF/pipe stage blocked for over 4 seconds, restarts the helper.
- Recovery recreates WGC and Media Foundation and sends fresh codec configuration plus an IDR to the Deck. It does not require a TCP reconnect or virtual-monitor relocation. Recovery is capped at three consecutive restarts and resets after 30 stable seconds. An unconfirmed live worker remains quarantined to prevent unsafe concurrent capture.
- Unexpected helper exit and a missing first frame also receive bounded recovery. `deckdisplay.log` identifies the blocked stage and frame counters.
- A new end-to-end regression blocks the real helper inside `ProcessInput` at frame 90 for 30 seconds. The host must identify that stage and recover once, while the real Deck client must decode 360 frames and save a valid image. Fault injection is restricted to loopback test-pattern and is disabled for monitor/window/raw capture.
- Full CI repeated three ordinary loopback streams, the MF-stall scenario, real WGC, native input, packaged smoke, 25 tray cycles, and installer/soak. The isolated MttVDD lab also passed first IDR without a driver, pinned automatic provisioning, native touch, and 30 WGC/cleanup cycles.
- On **Windows 10 (2004+) / Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh`.
- This proves recovery for the reproduced pipeline-stall class. Hosted CI does not fill an RX 9070 XT's VRAM or run your local neural workload. Repeat game entry and the neural workload on your PC; if the freeze recurs, preserve `deckdisplay.log` and F8 diagnostics. 90 Hz and HDR remain separately unqualified.

## DeckDisplay 3.0.9

- Исправлен опасный путь захвата при нехватке VRAM/RAM и перегрузке GPU: `D3D11_MAP_READ` больше не вызывается в WGC callback с нулевыми флагами и бессрочным ожиданием драйвера. Используется документированный `D3D11_MAP_FLAG_DO_NOT_WAIT`, повтор при `DXGI_ERROR_WAS_STILL_DRAWING` и жёсткий предел ожидания 200 мс.
- При timeout readback, `E_OUTOFMEMORY`, `DXGI_ERROR_DEVICE_REMOVED`, `DEVICE_HUNG` или `DEVICE_RESET` пересоздаются только WGC/D3D11-устройство, frame pool и dispatcher. Media Foundation, TCP и уже отправленные codec-заголовки сохраняются. Повтор выполняется с backoff от 250 мс до 2 с, без дополнительного reconnect и без изменения настроек драйвера AMD.
- При нехватке памяти старый непрочитанный кадр освобождается, а выделение полноразмерного BGRA readback-буфера использует `try_reserve_exact` вместо потенциального abort при обычном `Vec::resize`.
- Fatal capture errors по-прежнему не зацикливаются: автоматическое восстановление разрешено только для распознанных resource-pressure/device-loss условий. Добавлены тесты повторного busy-map, ограниченного timeout, немедленной фатальной ошибки и классификации recovery через слои `windows-capture`.
- Сохранены tray, закрытие крестиком без остановки стрима, восстановление положения виртуального монитора, MttVDD и все исправления 3.0.8.
- **Windows 10 (2004+) / Windows 11, x64:** `DeckDisplay-Setup-x64.exe` или `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** распакуйте `DeckDisplay-SteamDeck.tar.gz` в режиме рабочего стола и запустите `./install.sh`.
- Обычный WGC, MttVDD cycles, native touch, layout restart и installer/soak проверяются в CI. Hosted-тесты не воспроизводят заполнение VRAM вашей RX 9070 XT; если зависание повторится, сохраните `deckdisplay.log` и F8-диагностику. 90 Гц и HDR отдельно не квалифицированы.

### English

- Fixed a hazardous capture path under VRAM/RAM pressure and GPU overload: WGC no longer calls `D3D11_MAP_READ` with zero flags and an unbounded driver wait inside its callback. It now uses `D3D11_MAP_FLAG_DO_NOT_WAIT`, retries `DXGI_ERROR_WAS_STILL_DRAWING`, and enforces a 200 ms deadline.
- On readback timeout, `E_OUTOFMEMORY`, `DXGI_ERROR_DEVICE_REMOVED`, `DEVICE_HUNG`, or `DEVICE_RESET`, only the WGC/D3D11 device, frame pool, and dispatcher are recreated. Media Foundation, TCP, and emitted codec headers remain alive. Retry backoff ranges from 250 ms to 2 s, without another reconnect or AMD driver changes.
- Stale unread frames are released before recovery, and full-size BGRA readback allocation uses `try_reserve_exact` rather than risking an allocator abort in `Vec::resize`.
- Fatal capture errors are not blindly retried: automatic recovery is restricted to recognized resource-pressure/device-loss conditions. Tests cover busy-map retry, bounded timeout, immediate fatal errors, and recovery classification through the `windows-capture` layers.
- Tray behavior, close-to-tray without stopping the stream, virtual-monitor layout persistence, MttVDD, and all 3.0.8 fixes are preserved.
- On **Windows 10 (2004+) / Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh`.
- CI covers ordinary WGC, MttVDD cycles, native touch, layout restart, and installer/soak. Hosted tests cannot reproduce a full RX 9070 XT VRAM condition; if the freeze recurs, preserve `deckdisplay.log` and F8 diagnostics. 90 Hz and HDR remain separately unqualified.
