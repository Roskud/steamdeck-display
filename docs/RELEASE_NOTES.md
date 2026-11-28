## DeckDisplay 2.0 — Steam Deck как второй монитор для ПК

Версия 2.0 — программа, написанная заново: старый прототип заменён рабочей связкой «программа для Windows + клиент для Steam Deck».

### Что скачать

| Файл | Куда |
|---|---|
| `DeckDisplay-Windows-x64.zip` | ПК с Windows 10/11: распакуйте и запустите `DeckDisplay.exe` (ffmpeg уже внутри) |
| `DeckDisplay-SteamDeck.tar.gz` | Steam Deck: распакуйте и запустите `./install.sh` |
| `install.sh` | то же самое одной командой в Konsole на Deck (см. ниже) |

Быстрая установка на Steam Deck (режим рабочего стола → Konsole):

```bash
curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash
```

Дальше: запустите DeckDisplay на Deck (он появится в библиотеке Steam в разделе «Сторонние») и `DeckDisplay.exe` на ПК — они сами найдут друг друга в сети, и картинка появится на экране Deck.

### Возможности

- Трансляция любого монитора Windows (в том числе виртуального — тогда Deck становится настоящим вторым экраном) по Wi‑Fi, LAN или USB‑кабелю.
- Аппаратное кодирование NVENC / AMF / QuickSync с автоматическим откатом на процессор; аппаратное декодирование VA‑API на Deck.
- Сенсорный экран Deck работает как мультитач Windows; мышь и клавиатура с Deck тоже передаются на ПК.
- Автопоиск устройства, автоподключение и автопереподключение; значок в области уведомлений, запуск вместе с Windows.
- Интерфейс на русском и английском.

Подробная инструкция и решение проблем — в [README](https://github.com/Roskud/steamdeck-display#readme).

---

## DeckDisplay 2.0 — your Steam Deck as a second monitor for a PC

Version 2.0 is a rewrite: the old prototype is replaced by a working pair — a Windows program and a Steam Deck client.

- **Windows 10/11:** unpack `DeckDisplay-Windows-x64.zip` and run `DeckDisplay.exe` (ffmpeg is included).
- **Steam Deck:** in Desktop Mode open Konsole and run
  `curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash`
  (or unpack `DeckDisplay-SteamDeck.tar.gz` and run `./install.sh`).

Start DeckDisplay on the Deck (it is added to your Steam library under Non‑Steam) and `DeckDisplay.exe` on the PC: they find each other on the network and the picture appears on the Deck.

See the [README](https://github.com/Roskud/steamdeck-display/blob/main/README_EN.md) for full instructions and troubleshooting.
