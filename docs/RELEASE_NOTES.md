## DeckDisplay 3.0.7

- **Оптимизация захвата и кодирования (`deckdisplay-video.exe`):**
  - Переиспользуется выходной NV12-буфер (убраны аллокации `~90 МБ/с` на `1280x800@60`).
  - В `mf.rs` добавлено восстановление после `MF_E_NOTACCEPTING` (`drain_output` + повтор `ProcessInput`), RAII-обёртка `BufferLock` для гарантированного `Unlock()` при ошибках/панике и запись 9-байтового заголовка одним `write_all`.
  - Перед `CopyResource` проверяются размеры и формат `raw_tex.GetDesc()` против staging-текстуры; последовательные ошибки конвертации ограничены (30) вместо бесконечного цикла.
- **Устранение блокировок UI и зависаний ввода/завершения:**
  - `park_if_orphaned()` и `on_display_change()` (с debounce `200 мс`) вынесены с UI-потока SDL в фон с защитой `InFlightGuard` (потоки не накапливаются), а запуск «Расширить» автоматически откладывается через `deferred_connect`, пока фоновый `park_if_orphaned` удерживает `Local\DeckDisplay.MttVDD.Lease`.
  - В `input.rs` добавлено отслеживание `win::display_generation()` для обновления геометрии монитора и сброса активных касаний при переносе/ресайзе, ограничено суммарное ожидание `ERROR_NOT_READY` на пакет (с ~768 мс до ~16 мс), а зависшие касания при молчании TCP сбрасываются через `2 с` вместо `8 с`.
  - В `stream.rs` `InputReader::drop()` ограничен `500 мс` через `Condvar` вместо бесконечного `worker.join()`; заголовок `DD_MSG_PING` переведён со stack-массивом `[0u8; 24]` без аллокации в куче.
- **VDD и диагностика:**
  - `selected_with_identity()` убирает повторные `DisplayConfigGetDeviceInfo` и обращения к реестру `HKLM` при активации, проверке готовности и парковке.
  - `park_if_orphaned("startup")` теперь ставит `ORPHAN_PARK_PENDING` и логирует, если lease занят завершающимся старым worker; ошибки `activate()` логируются в `worker()`.
  - Сообщения о пересечении раскладки теперь включают точные координаты `(x,y,wxh)` (без секретов).
- **Почему виртуальный дисплей виден в Диспетчере устройств при отключении:** в подписанном `MttVDD 26.12.3.103` нет команды per-output `ATTACH`/`DETACH` (только `RELOAD_DRIVER` и запрещённый `SETDISPLAYCOUNT`), поэтому DeckDisplay безопасно паркует путь через CCD (`active=false`, без `HMONITOR`), не прибегая к `SETDISPLAYCOUNT`, UAC-переключениям PnP или сторонним драйверам.
- **Windows 10 (2004 и новее) или Windows 11, x64:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz` и один раз запустите `./install.sh` из нового архива.

### English

- **Capture & encoder optimization (`deckdisplay-video.exe`):**
  - Reuses the NV12 output buffer, eliminating ~90 MB/s of per-frame allocation churn at `1280x800@60`.
  - `mf.rs` recovers from `MF_E_NOTACCEPTING` (`drain_output` + single retry), wraps `IMFMediaBuffer` locks in an RAII `BufferLock` guard, and writes the 9-byte packet header in one `write_all`.
  - Validates `raw_tex.GetDesc()` dimensions and format before `CopyResource`, and bounds consecutive `convert()` failures (30) instead of looping forever.
- **UI/input/shutdown stall fixes:**
  - Moves `park_if_orphaned()` and `200 ms`-debounced `on_display_change()` off the SDL UI thread under a single `InFlightGuard`, and defers Extend launch via `deferred_connect` while background parking holds `Local\DeckDisplay.MttVDD.Lease`.
  - Tracks `win::display_generation()` in `input.rs` to refresh monitor bounds and cancel active touch contacts on mid-session move/resize, caps per-batch `ERROR_NOT_READY` sleeps from ~768 ms to ~16 ms, and cancels held contacts after 2 s of TCP silence instead of 8 s.
  - Bounds `InputReader::drop()` to 500 ms via `Condvar` instead of unbounded `worker.join()`, and sends `DD_MSG_PING` from a stack `[0u8; 24]` buffer.
- **VDD & diagnostics:**
  - `selected_with_identity()` eliminates redundant `DisplayConfigGetDeviceInfo` and `HKLM` registry opens during activation, readiness checks, and detach.
  - `park_if_orphaned("startup")` sets `ORPHAN_PARK_PENDING` and logs when an exiting worker briefly holds the lease; `worker()` logs `activate()` failures.
  - Overlap errors now include candidate and colliding `(x,y,wxh)` rectangles (no secrets).
- **Why the virtual display node stays present when disconnected:** signed `MttVDD 26.12.3.103` exposes no per-output `ATTACH`/`DETACH` command (only `RELOAD_DRIVER` and forbidden `SETDISPLAYCOUNT`), so DeckDisplay safely parks the output in CCD (`active=false`, no `HMONITOR`) without `SETDISPLAYCOUNT`, elevated PnP cycling, or third-party drivers.
- On **Windows 10 (2004 or later) or Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh` from the new archive once.
