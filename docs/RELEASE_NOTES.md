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
