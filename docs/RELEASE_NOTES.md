## DeckDisplay 3.0.13

- Полностью обновлён интерфейс Windows-приложения. Вместо похожих синих карточек и обычных кнопок — спокойный графитовый интерфейс в духе нативной утилиты: один лаймовый акцент, бирюзовый для спокойных состояний и янтарный для предупреждений, без декоративных градиентов и «нейросетевого» шаблона.
- На главном экране теперь один главный блок со статусом и понятной причиной ошибки, отдельной строкой реальных метрик `разрешение / FPS / RTT` и одной главной кнопкой действия. Подключённые кадры, неподвижный экран, поиск Deck, ожидание первого кадра и повреждённая последовательность описаны короткими человеческими формулировками.
- Режимы `Дублировать` и `Расширить` показаны двумя большими опциями с собственными линейными иконками и подсказками, что каждый режим делает. Переключение сопровождается плавной интерполяцией поверхности, рамки и скользящего акцентного индикатора. Подключение показывает мягкую пульсацию индикатора и короткую полосу активности — только пока соединение действительно запускается.
- Экран настроек переделан из пяти отдельных плавающих карточек в одну цельную панель с разделителями, поясняющими подписями и нормальными переключателями. Для режима касаний и языка используются компактные значения вместо длинных одинаковых кнопок.
- Поле ручного IP и переключатель автоподключения размещены в одной компактной строке без наезжающего текста. Подписи режимов и нижней секции разведены по сетке; все прежние зоны кликов, клавиши `1`/`2`, Enter/Space, Esc и F8 сохранены.
- Иконка в системном трее приведена к новому знаку программы: графитовая подложка, лаймовый монитор и бирюзовый второй экран; цветовые индикаторы состояния работы сохранены.
- В стабильном состоянии и в трее нет постоянного 60-Гц рендера ради декоративной анимации. Анимация 30 FPS запускается только во время запуска соединения; длительная интерполяция режима занимает доли секунды, после чего интерфейс возвращается к ограниченной частоте обновления.
- В CI добавлена генерация четырёх реальных кадров самим приложением: EN/RU, основной экран и настройки. Эти кадры были отдельно проверены визуально в два прохода; в частности исправлены слишком близкая подпись прямого подключения и наезжание подписи автоподключения на переключатель. Отдельный unit-тест проверяет монотонное завершение интерполяции режима и размеры/шаг зон настроек.
- **Windows 10 (2004+) / Windows 11, x64:** `DeckDisplay-Setup-x64.exe` или `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** распакуйте `DeckDisplay-SteamDeck.tar.gz` в режиме рабочего стола и запустите `./install.sh`.
- Это обновление меняет интерфейс и иконку tray на Windows; видеоконвейер, сохранение позиции виртуального монитора и установка pinned MttVDD не менялись. 90 Гц и HDR отдельно не квалифицированы.

### English

- Completely redesigned the Windows interface: a quiet graphite palette with one lime accent, teal for calm states and amber for warnings, replacing similar blue cards and generic buttons with a native-utility layout.
- One main connection surface now combines status, a clear failure explanation, real resolution/FPS/RTT metrics and one primary action. Two large Mirror/Extend options include line icons and plain descriptions of what each mode does.
- Mode switching uses interpolated surface/border colors and a sliding accent indicator. Connection startup gets a gentle indicator pulse and activity bar; idle/tray screens do not run a permanent 60 FPS render loop.
- Settings now form one coherent surface with dividers, helpful subtitles and real toggle switches. Manual IP and Auto-connect share a clean non-overlapping row. Existing hitboxes, `1`/`2`, Enter/Space, Escape and F8 behavior are preserved.
- Updated the tray icon to match the new graphite/lime/teal brand mark.
- CI now captures four real EN/RU application frames (main and settings), which were inspected in two visual passes. A unit test also covers mode interpolation and settings hitbox spacing.
- On **Windows 10 (2004+) / Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh`.
- This release changes the Windows interface and tray icon only. Video capture, saved MttVDD placement and pinned driver provisioning are unchanged. 90 Hz and HDR remain separately unqualified.

## DeckDisplay 3.0.12

- Исправлена реальная ошибка владения quarantine, которая могла оставлять виртуальный монитор MttVDD навсегда активным. Раньше `Display` оставлял display-worker и его lease/heartbeat работать «до выхода quarantined encoder», но потока, который после этого выхода закрывал бы lease, в коде не было. Дополнительно `park_if_orphaned` при живом lease не ставил `orphan_park_pending` для reason `helper loss`.
- Теперь отдельный фоновый supervisor владеет как display object, так и quarantined encoder child. Он проверяет encoder раз в секунду и не закрывает lease и не выполняет `SetDisplayConfig` до подтверждённого выхода capture. После выхода lease штатно закрывается через обычный `Display::drop`, затем выполняется проверка orphan parking.
- Ошибки topology/target discovery в `helper loss`, `forced helper stop`, `quarantined worker exit` и `retry` больше не очищают `orphan_park_pending` в `false`: повторная очистка сохраняется до успеха. Для `startup`, `before extend` и `power resume` отсутствие VDD по-прежнему не запускает бесконечные попытки.
- Исправлен CCD-retry storm в GUI. Раньше любой сеанс, в котором прошёл хотя бы один кадр, сбрасывал backoff до 1.8 с, поэтому повторяющиеся обрывы могли бесконечно повторять reconnect с частотой примерно один раз в 1.8 с. Теперь backoff сбрасывается только после 30 секунд непрерывной работы с видео. При повторных коротких сессиях задержки растут `1.8 → 3.6 → 7.2 → 14.4 с` с максимумом 14.4 с, уменьшая нагрузку на WGC, драйвер и `SetDisplayConfig`.
- Добавлены unit-проверки порядка quarantine cleanup (несколько `running` и даже ошибки `try_wait` не вызывают очистку; cleanup выполняется только после `exited`), политики `orphan_park_pending` и сохранения нарастающего backoff.
- Изменения проверены полным CI и отдельным MttVDD lab: crash recovery, network recovery, 30 WGC cycles, native touch, сохранение позиции виртуального монитора, tray lifecycle и installer/soak.
- **Windows 10 (2004+) / Windows 11, x64:** `DeckDisplay-Setup-x64.exe` или `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** распакуйте `DeckDisplay-SteamDeck.tar.gz` в режиме рабочего стола и запустите `./install.sh`.
- Это устраняет конкретные программные пути к бесконечному виртуальному lease и частым CCD-переподключениям, но не является заявлением, что все аппаратные зависимости AMD исправлены без проверки на вашем ПК. При повторении сохраните `deckdisplay.log` и F8-диагностику. 90 Гц и HDR отдельно не квалифицированы.

### English

- Fixed a real quarantine ownership bug that could leave MttVDD attached forever. The old code kept the display worker, lease, and heartbeat alive “until the quarantined encoder exits”, but no thread existed to close the lease afterwards. In addition, `park_if_orphaned` returned `Ok(false)` for a live lease without setting retry-pending state for `helper loss`.
- A background supervisor now owns both the display object and quarantined encoder child. It never closes the lease or performs `SetDisplayConfig` before confirmed encoder exit. Afterwards the normal `Display::drop` closes the lease and an orphan-park check runs as a fallback.
- Topology/target selection errors in post-capture cleanup and retry paths now preserve `orphan_park_pending` instead of clearing it. Startup/pre-extend/power-resume paths still avoid endless attempts when VDD is absent.
- Fixed GUI CCD retry storms: backoff resets only after 30 seconds of continuous video, not after any single frame. Repeated short sessions back off `1.8 → 3.6 → 7.2 → 14.4 s` (14.4 s cap), reducing WGC, driver, and `SetDisplayConfig` churn.
- Full CI and isolated MttVDD qualification passed, including crash recovery, network recovery, 30 WGC cycles, native touch, saved layout, tray lifecycle, and installer/soak.
- On **Windows 10 (2004+) / Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh`.
- These are proven software lifecycle fixes, not a claim that AMD hardware/driver behavior is qualified on your machine without testing. Preserve `deckdisplay.log` and F8 diagnostics if a freeze recurs. 90 Hz and HDR remain separately unqualified.

## DeckDisplay 3.0.11

- Найдена и закрыта отдельная причина «helper и heartbeat живы, но картинка мёртва»: вызов `TryGetNextFrame()` и пересоздание frame pool внутри WGC выполняются **до** `on_frame_arrived`. Если они зависают или перестают выдавать кадры, 200-мс `Map` timeout и старый MF watchdog не видят проблему. Добавлен отдельный stage telemetry для WGC acquisition, `CopyResource`/readback и внутреннего WGC recovery.
- Новые ограничения по стадиям: 5 с для acquisition/frame-pool и `CopyResource`/readback, 10 с для внутреннего WGC recovery без готового нового кадра. После срабатывания перезапускается весь helper с новым Media Foundation, fresh codec config и IDR, без обязательного TCP reconnect. На здоровом неподвижном экране стадия сразу возвращается в `IDLE` и таймер не срабатывает. Блокирующий teardown старого capture также контролируется временем recovery.
- `E_OUTOFMEMORY` в Media Foundation получил отдельный машинный exit code, а не общий `exit(1)`. Известная нехватка памяти больше не упирается в общий предел трёх восстановлений: применяется ограниченный backoff 250 мс → 500 мс → 1 с → 2 с → максимум 4 с и повторяются попытки. Неизвестные фатальные ошибки по-прежнему ограничены тремя перезапусками и `no_retry`, бесконечного цикла неизвестных ошибок нет.
- Исправлен Mirror при смене разрешения во время входа в игру. Раньше helper отвечал `size changed`, но повторные запуски получали старые размеры монитора и исчерпывали лимит. Теперь специальный mode-change сигнал заставляет host перечитать текущую геометрию физического монитора, пересчитать размер видео и перезапустить захват внутри той же TCP-сессии. В Extend идентичность и режим owned MttVDD по-прежнему проверяются строго и произвольно не подменяются.
- Снижено фоновое потребление скрытого Windows GUI: опрос состояния активного стрима в трее замедлен с 30 до 100 мс, неактивного окна — с 80 до 150 мс. Потоки стрима, захвата и сети от этого не зависят; действия tray и открытие окна остаются отзывчивыми.
- Расширены проверки: регрессия silent frame-supply stall на неизменённом 3.0.10 сначала воспроизведена в CI, затем прошла с исправлением; отдельно проверены блок 30 с в `ProcessInput`, 30 с в WGC recovery, четыре последовательных `E_OUTOFMEMORY` с пятым успешным helper, три обычных loopback, реальное переключение физического разрешения с последующим восстановлением исходного режима, 25 tray cycles и installer/soak. Все fault injection режимы ограничены loopback test-pattern и не включаются для обычных monitor/window/raw.
- **Windows 10 (2004+) / Windows 11, x64:** `DeckDisplay-Setup-x64.exe` или `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** распакуйте `DeckDisplay-SteamDeck.tar.gz` в режиме рабочего стола и запустите `./install.sh`.
- Это закрывает дополнительные доказанные программные причины зависаний, но hosted Windows VM не доказывает состояние конкретной RX 9070 XT и драйвера AMD при вашей игре/локальной нейронке. Повторите оба сценария на своём ПК; при повторении сохраните `deckdisplay.log` и F8-диагностику — теперь лог различает WGC acquisition, copy/readback, recovery, MF input/output/pipe и mode change. 90 Гц и HDR отдельно не квалифицированы.

### English

- Fixed another independent cause of “helper and heartbeat are alive, picture is dead”: `TryGetNextFrame()` and frame-pool recreation run **before** `on_frame_arrived`, where the previous readback and Media Foundation watchdogs cannot see a stall. Added separate WGC stage telemetry for acquisition, `CopyResource`/readback, and internal WGC recovery.
- Stage limits are 5 s for acquisition/frame-pool and copy/readback, and 10 s for internal WGC recovery without a fresh frame. Timeout restarts the complete helper with fresh Media Foundation, codec config, and IDR without requiring a TCP reconnect. A healthy static desktop immediately returns to `IDLE`. Recovery also bounds time spent in blocking teardown.
- Media Foundation `E_OUTOFMEMORY` now has a dedicated machine exit code. Known memory pressure no longer stops at the generic three-restart limit: it retries with bounded backoff from 250 ms to 4 s. Unknown fatal errors remain capped at three restarts plus `no_retry`.
- Fixed Mirror display-mode changes during game startup. The host now re-reads physical monitor geometry, recalculates video dimensions, and restarts capture inside the same TCP session. Extend retains strict owned-MttVDD identity and mode checks.
- Reduced hidden Windows GUI background polling: active-stream polling drops from 30 to 100 ms and idle polling from 80 to 150 ms, without moving any capture, stream, or network work into the GUI thread.
- Regression coverage includes the silent frame-supply stall that failed on unchanged 3.0.10 and passes with the fix, 30 s `ProcessInput` stall, 30 s WGC recovery stall, four consecutive `E_OUTOFMEMORY` exits followed by a fifth successful helper, three ordinary loopbacks, a real physical resolution change with unconditional restore, 25 tray cycles, and installer/soak. Fault injection is restricted to loopback test-pattern.
- On **Windows 10 (2004+) / Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh`.
- These are additional proven software causes, but hosted VMs do not reproduce the exact RX 9070 XT/driver state of your game or local neural workload. Repeat both on your PC; if it recurs, preserve `deckdisplay.log` and F8 diagnostics. 90 Hz and HDR remain separately unqualified.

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
