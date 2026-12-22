<div align="center">

# DeckDisplay

**Второй экран для Windows на твоём Steam Deck**

[Скачать для Windows](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe) · [Скачать для Steam Deck](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz) · [Сайт](https://roskud.github.io/steamdeck-display/) · [English](README_EN.md)

[![CI](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml)
[![Релиз](https://img.shields.io/github/v/release/Roskud/steamdeck-display?label=релиз)](https://github.com/Roskud/steamdeck-display/releases/latest)
[![Лицензия MIT](https://img.shields.io/badge/license-MIT-35bc98)](LICENSE)

</div>

Перетащи на Deck чат, музыку или карту игры. Можно расширить рабочий стол или показать копию основного монитора. Управляй ПК касаниями, мышью и клавиатурой с Deck.

| Windows | Steam Deck |
|:---:|:---:|
| ![Окно подключения на ПК](docs/images/pc-ru.png) | ![Экран ожидания Steam Deck](docs/images/waiting-ru.png) |

> Инструкция для [версии 3.0.0](https://github.com/Roskud/steamdeck-display/releases/tag/v3.0.0). Кнопки скачивания ведут на [последний опубликованный релиз](https://github.com/Roskud/steamdeck-display/releases/latest). Переход на MikeTheTech VDD тестируется отдельно в `main`. В 3.0.0 этот драйвер не входит.

## Первое подключение

Требуется Windows 10 версии 2004 или новее либо Windows 11 (x64) и SteamOS на Deck.

1. **На ПК** запусти [установщик](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe). В опубликованной 3.0.4 подписанный MttVDD 26.12.3 устанавливается по умолчанию. В новых тестовых сборках драйвер устанавливается только при явном выборе «Установить драйвер MttVDD для режима „Расширить“»; для «Дублировать» он не нужен. Windows может один раз запросить подтверждение издателя SignPath Foundation. Если Windows уже зависала с виртуальным экраном, начни с дублирования физического монитора.
2. **На Steam Deck** перейди в режим рабочего стола. Распакуй [архив](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz), открой терминал в папке `DeckDisplay-SteamDeck` и выполни `./install.sh --no-usb`, если подключаешься только по сети. Запусти DeckDisplay.
3. **В одной сети** открой DeckDisplay на ПК, выбери режим экрана и нажми **Подключить**. Для первого запуска подойдёт Wi-Fi или Ethernet. Если поиск не видит Deck, нажми **Ввести IP вручную**, укажи адрес Deck и нажми Enter.
4. **В Windows** открой «Параметры → Система → Дисплей» и перетащи второй монитор туда, где лежит Deck. Так курсор будет переходить между экранами с нужной стороны.

Для связи используй доверенную сеть. Протокол v1 передаёт изображение и ввод без шифрования и проверки личности устройства. Не открывай порт 47800 в интернет.

<a name="usb-c"></a>
<details>
<summary><b>Подключение напрямую по USB-C</b></summary>

Нужен кабель с передачей данных. На выключенном Deck зажми «Громкость +» и нажми питание. В **Setup Utility → Advanced → USB Configuration → USB Dual-Role Device** выбери **DRD** и сохрани настройки. Если такого пункта нет, используй локальную сеть.

В режиме рабочего стола выполни в распакованной папке `./install.sh --usb`. Для установки системной службы нужен пароль пользователя Deck. Если пароль ещё не задан, создай его командой `passwd`.

Подключи Deck напрямую к ПК. Для ручного подключения попробуй `10.77.77.2`, затем `169.254.77.2`. Проверить состояние службы можно командой

```bash
~/.local/share/deckdisplay/usb-gadget.sh status
```

</details>

## Управление

| Действие | Как выполнить |
|---|---|
| Открыть меню Deck | Коснуться экрана тремя пальцами или нажать Start + Select |
| Проверить плавность | В меню Deck включить «Статистика». RTT показывает время туда и обратно по сети |
| Изменить ввод | На ПК открыть «Настройки», выбрать режим касаний и разрешения для мыши и клавиатуры перед подключением |
| Завершить трансляцию | Нажать «Отключить» на ПК или «Отключиться» в меню Deck. Виртуальный экран исчезнет |

## Обновление и удаление

Если на Steam Deck уже установлен DeckDisplay, один раз запусти установщик из нового архива вручную. Удалять DeckDisplay заранее не нужно. После установки перезапусти клиент. Для уже настроенного USB не используй `--no-usb`, если нужно обновить и системную службу.

На ПК нажми **Проверить обновления**. После загрузки и сверки SHA-256 заверши трансляцию, выбери **Установить и выйти** и подтверди запрос Windows. Обычное закрытие не запускает установку. Переносная версия открывает страницу релизов.

На Deck запускай программу через ярлык. Обновление загружается в фоне и применяется при следующем запуске. Автообновление не меняет системную службу USB. Чтобы настроить или обновить её, запусти `./install.sh --usb` вручную. Если служба уже настроена, установщик обновит её и без параметров; `--no-usb` пропустит этот шаг.

Для удаления на ПК используй «Установленные приложения». На Deck выполни `~/.local/share/deckdisplay/uninstall.sh`.

## Если изображение остановилось

- Если проблема возникла на виртуальном экране, сохрани работу и проверь режим **Дублировать** без виртуального монитора.
- Если завис весь рабочий стол Windows, не повторяй тест с виртуальным экраном. Укажи время сбоя, модель видеокарты и режим экрана в [сообщении об ошибке](https://github.com/Roskud/steamdeck-display/issues).
- Журналы находятся в `%APPDATA%\DeckDisplay\deckdisplay.log` и `~/.local/state/deckdisplay/client.log`. Публикуй только текст ошибки без имён устройств, IP-адресов, секретов и истории ввода.

## Как устроена 3.0

Оба приложения написаны на Rust. Windows Graphics Capture передаёт кадры системному кодировщику H.264 Media Foundation. Если он занят, в очереди остаётся один свежий необработанный кадр. На Deck OpenH264 декодирует видео, SDL2 выводит его на экран. Для виртуального дисплея целевой режим составляет 1280×800 при 60 Гц. Кодирование и декодирование выполняются на CPU. Приложения работают без FFmpeg.

| Компонент | Исходники |
|---|---|
| ПК и графический интерфейс | [DeckDisplay.rs](rust/src/bin/DeckDisplay.rs) · [Модули Windows](rust/src/bin/pc) |
| Захват и кодирование | [host/native](host/native) |
| Клиент Steam Deck | [deckdisplay-client.rs](rust/src/bin/deckdisplay-client.rs) |
| Формат сообщений | [Протокол v1](docs/PROTOCOL.md) · [Константы Rust](rust/src/protocol.rs) |

<details>
<summary><b>Сборка и проверки</b></summary>

Для Windows нужны Rust MSVC, Visual Studio Build Tools с C++, Windows SDK и CMake. В PowerShell из корня проекта выполни

```powershell
$env:CMAKE_POLICY_VERSION_MINIMUM = "3.5"
cargo build --locked --release --manifest-path rust/Cargo.toml --bin DeckDisplay
cargo build --locked --release --manifest-path host/native/Cargo.toml
Copy-Item host/native/target/release/deckdisplay-video.exe rust/target/release/
```

На Linux установи Rust и [зависимости сборки](client/build-release.sh). Выполни `client/build-release.sh`. Готовый клиент появится в `client/build/release/`.

[GitHub Actions](.github/workflows/ci.yml) проверяет установку, виртуальный монитор, передачу кадров, ввод и USB. Python используется для упаковки, проверки совместимости и служебных скриптов. Старый хост в тестах позволяет проверить протокол с предыдущими версиями. FFmpeg используется в некоторых тестах как внешний источник видео и декодер для проверки результата.

</details>

[Лицензия MIT](LICENSE) · [Выпуски](https://github.com/Roskud/steamdeck-display/releases) · [Сообщить о проблеме](https://github.com/Roskud/steamdeck-display/issues)
