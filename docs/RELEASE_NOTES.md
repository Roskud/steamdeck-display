## DeckDisplay 3.0.6

- **Автоматическая парковка осиротевшего MttVDD:** при старте, после пробуждения (`PBT_APMRESUMEAUTOMATIC` / `PBT_APMRESUMESUSPEND`), перед запуском «Расширить» и при отложенной ошибке вроде `ERROR_ACCESS_DENIED (os error 5)` DeckDisplay безопасно паркует оставшийся активным owned MttVDD-монитор под мьютексом `Local\DeckDisplay.MttVDD.Lease`, не затрагивая физические мониторы, Parsec и сохранённую раскладку `virtual_display_layout`.
- **Корректная обработка сна Windows (`WM_POWERBROADCAST`):** при `PBT_APMSUSPEND` DeckDisplay останавливает активную трансляцию, снимает `ES_DISPLAY_REQUIRED`, блокирует гонку автопереподключения (`intent.stop()`) и даёт ограниченную попытку парковки до ухода системы в сон; `Display::drop()` теперь пытается парковать owned MttVDD даже если аварийный выход helper произошёл до сигнала `activated`.
- **Снижение риска зависаний DWM/WGC/CCD:**
  - В `deckdisplay-video.exe` масштабирование и конвертация BGRA → NV12 вынесены из callback `FrameArrived` в поток энкодера — единственный буфер кадра WGC сразу возвращается композитору после копирования/размапирования; при ошибке `Map` логируется `GetDeviceRemovedReason()`.
  - Запросы и применение топологии в `vdd.rs` теперь используют `QDC_VIRTUAL_MODE_AWARE` и `SDC_VIRTUAL_MODE_AWARE` с корректным чтением индекса режима (`source_mode_index`), сохраняя флаги виртуального режима физических мониторов, а проверка пересечений исключает собственный GDI-путь owned MttVDD.
  - Если `Encoder::drop()` уходит в карантин (`ENCODER_SLOT`), DeckDisplay больше не выдёргивает виртуальный монитор через `SetDisplayConfig` из-под ещё живого зависшего WGC-воркера.
  - В `tray_wndproc` ограниченные ожидания при `WM_ENDSESSION` и `PBT_APMSUSPEND` обслуживают межпоточные `SendMessage` (`PM_QS_SENDMESSAGE`), а флаг завершения потока обёрнут в panic-safe `FinishGuard`.
  - В `input.rs` ограничено число повторов `ERROR_NOT_READY` для удержания касаний (`InjectTouchInput`) и добавлено явное логирование неудачной отмены контактов Win32k.
- MttVDD остаётся единственным поддерживаемым драйвером виртуального дисплея (без Parsec и legacy fallback). Доверенные сертификаты, Secure Boot и тестовый режим Windows не изменяются.
- **Windows 10 (2004 и новее) или Windows 11, x64:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz` и один раз запустите `./install.sh` из нового архива. Прежнюю версию удалять не нужно; после установки перезапустите клиент.
- Ограничения: эти правки устраняют подтверждённые баги DeckDisplay и снижают нагрузку на связку DWM/WGC/MttVDD, но не меняют сам драйвер MttVDD 26.12.3 (где на Windows 11 Build 28000 по умолчанию включён `<D3D12SwapChain>true</D3D12SwapChain>` и остаётся открытым upstream issue #531/#532), драйверы AMD RX 9070 XT, MPO или сторонние IDD-драйверы (Parsec/RuDesktop/PICO).

### English

- **Automatic orphan MttVDD parking:** on startup, power resume (`PBT_APMRESUMEAUTOMATIC` / `PBT_APMRESUMESUSPEND`), before entering Extend, and on deferred retry after failures such as `ERROR_ACCESS_DENIED (os error 5)`, DeckDisplay safely parks any orphaned owned MttVDD output under `Local\DeckDisplay.MttVDD.Lease` without touching physical monitors, Parsec, or saved `virtual_display_layout` preferences.
- **Power suspend/resume handling (`WM_POWERBROADCAST`):** on `PBT_APMSUSPEND`, DeckDisplay stops active streaming, clears `ES_DISPLAY_REQUIRED`, calls `intent.stop()` to avoid reconnect races on wake, and attempts bounded parking before Windows suspends. `Display::drop()` now attempts orphan cleanup even if the helper exited before signaling `activated`.
- **Reduced DWM/WGC/CCD stall risk:**
  - `deckdisplay-video.exe` now moves BGRA resize and NV12 conversion off the WGC `FrameArrived` callback onto the encoder thread so the single WGC capture buffer is unmapped and released immediately after raw copy; `Map` errors now log `GetDeviceRemovedReason()`.
  - `vdd.rs` now uses `QDC_VIRTUAL_MODE_AWARE` and `SDC_VIRTUAL_MODE_AWARE` with `source_mode_index()` so existing physical monitor virtual-mode flags are preserved, and excludes the owned target's GDI device when checking overlap.
  - When `Encoder::drop()` quarantines an unconfirmed capture worker in `ENCODER_SLOT`, DeckDisplay no longer pulls the virtual monitor out via `SetDisplayConfig` underneath a live stuck WGC session.
  - Bounded `WM_ENDSESSION` and `PBT_APMSUSPEND` waits in `tray_wndproc` now service pending cross-thread `SendMessage` calls (`PM_QS_SENDMESSAGE`), and the stream-finished signal uses a panic-safe `FinishGuard`.
  - `input.rs` caps consecutive `ERROR_NOT_READY` touch hold retries (`InjectTouchInput`) and logs failed Win32k contact cancellations explicitly.
- MttVDD remains the sole supported virtual display driver (no Parsec or legacy fallback). No trusted certificates are added; Secure Boot and Windows test mode are not modified.
- On **Windows 10 (2004 or later) or Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh` from the new archive once. No prior uninstall is needed; restart the client after updating.
- Limits: these changes fix confirmed DeckDisplay defects and reduce DWM/WGC/MttVDD contention, but do not modify upstream MttVDD 26.12.3 (which enables `<D3D12SwapChain>true</D3D12SwapChain>` by default on Windows 11 Build 28000 and has open upstream issue #531/#532), AMD RX 9070 XT drivers, Windows MPO, or third-party IDD drivers (Parsec/RuDesktop/PICO).
