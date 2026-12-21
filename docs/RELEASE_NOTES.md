## DeckDisplay 3.0.0

- Приложения Windows и Steam Deck перенесены на Rust. Windows использует Windows Graphics Capture и системный кодировщик Media Foundation H.264. Клиент Steam Deck декодирует через OpenH264 и показывает кадры через SDL2. Для запуска обоих приложений FFmpeg не нужен.
- Если кодировщик занят, перед ним ждёт только самый свежий необработанный кадр. Протокол v1 сохраняется. Виртуальный экран по-прежнему использует драйвер Parsec.
- **Windows:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте портативный `DeckDisplay-Windows-x64.zip`. Драйвер Parsec нужен для отдельного виртуального рабочего стола, но не для дублирования физического монитора.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz`. Для установки только по сети запустите `./install.sh --no-usb`, для настройки кабеля — `./install.sh --usb`. Автообновление клиента не обновляет USB-службу; вручную установщик обновляет уже настроенную службу даже без параметров.
- Тесты с виртуальным USB-кабелем не заменяют проверку на физическом Steam Deck. Причина ранее наблюдавшегося зависания рабочего стола Windows на AMD не подтверждена; если оно повторяется, оставьте виртуальный экран выключенным и используйте дублирование.

### English

- Both applications now use Rust. Windows Graphics Capture feeds Microsoft Media Foundation H.264, and the Steam Deck client uses OpenH264 to decode and SDL2 to display frames. Neither application requires FFmpeg at runtime.
- When the encoder is busy, only the newest raw frame waits. Protocol v1 is unchanged. The separate virtual desktop still uses the Parsec driver.
- On **Windows**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip` for portable use. Parsec is optional for mirroring a physical display. On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh --no-usb` for network-only setup or `./install.sh --usb` to set up a cable connection. The client auto-updater does not refresh the USB service; a manual installer refreshes an existing service even without flags.
- Virtual USB testing does not verify physical Steam Deck hardware. The cause of the earlier AMD desktop freeze is unconfirmed. If it recurs, leave the virtual display off and mirror a physical display instead.

---

## DeckDisplay 2.5.5 — Steam Deck как второй монитор для ПК

### Что скачать

| Файл | Куда |
|---|---|
| **`DeckDisplay-Setup-x64.exe`** | ПК с Windows 10/11: установщик. Ставит программу, FFmpeg и драйвер виртуального дисплея Parsec — отдельно ничего скачивать не нужно, интернет не нужен |
| `DeckDisplay-Windows-x64.zip` | то же без установки: распакуйте и запустите `DeckDisplay.exe`; виртуальный дисплей ставится кнопкой в самой программе |
| `DeckDisplay-SteamDeck.tar.gz` | Steam Deck: распакуйте и запустите `./install.sh` |
| `install.sh` | то же самое одной командой в Konsole на Deck (см. ниже) |

Установка и обновление на Steam Deck (режим рабочего стола → Konsole):

```bash
curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --usb
```

**Обновление.** На ПК запустите новый установщик поверх старой версии с галочкой «Установить виртуальный дисплей». Старый драйвер виртуального дисплея установщик уберёт сам. На Deck выполните ту же команду установки ещё раз — она обновит и программу (новый экран), и службу USB‑связи, если та настроена (спросит пароль `sudo`). Версии 2.0 и 2.1 совместимы между собой; чтобы способ подключения был виден и на ПК, и на Deck, обновите обе стороны.

### Что нового в 2.5.5

После остановки захвата виртуального монитора через GDI программа запоминает сбой. Если вручную снова выбрать виртуальный экран, DeckDisplay использует Windows Graphics Capture и x264 без возврата к BitBlt или к аппаратному кодировщику. Версия 2.5.5 распознаёт сохранённую блокировку захвата 2.5.4 с последним способом GDI. Если новый захват недоступен, трансляция завершится. Программа не включает виртуальный монитор при обновлении.

Для GDI изменили способ отрисовки курсора с прозрачностью. Исправили ответ окна на запрос Windows о завершении сеанса.

Если на ПК зависал весь рабочий стол, оставьте виртуальный экран выключенным. Остановка BitBlt зафиксирована в журнале, но причина зависания Windows не установлена.

### Что нового в 2.5.4

Для виртуального экрана оставили Parsec 0.45.0.0. При сравнении на Windows он прошёл три подключения подряд. У MttVDD 26.12.3 не удалось повторно включить отдельный экран через ChangeDisplaySettingsEx. Переустанавливать Parsec не нужно.

На виртуальном экране с GDI и x264 программа отбрасывает точные повторы ещё до передачи в FFmpeg. В тесте на неподвижном изображении 1280×800 при 60 Гц за четыре секунды через канал передано 63 кадра вместо 240. Захват продолжает проверять каждый кадр. После аварийного завершения с активным виртуальным дисплеем или отказа драйвера требуется заново выбрать монитор или включить виртуальный экран.

Зависание рабочего стола при запуске игры на Radeon в лаборатории не воспроизводилось. Если ПК уже зависал, оставьте виртуальный экран выключенным.

### Что нового в 2.5.3

Если выбран доступный монитор, при подключении программа больше не создаёт лишний экран Parsec. При захвате виртуального экрана через GDI программа проверяет выбранный монитор без регулярного опроса остальных. Список можно обновить вручную.

При аварийном завершении процесса захвата или остановке кадров на виртуальном экране GDI программа прекращает трансляцию и запрашивает отключение своего экрана до ожидания завершения FFmpeg. После защитной остановки выберите монитор вручную. Причина зависания рабочего стола на Radeon пока не подтверждена.

### Что нового в 2.5.2

- В Windows захват GDI теперь открывает только выбранный монитор. Перед началом передачи проверяется имя устройства.
- При тайм-ауте кадров GDI на виртуальном экране программа останавливается без повторного запуска захвата. Автоподключение и виртуальный экран отключаются. Чтобы продолжить, выберите конкретный монитор или вручную включите виртуальный экран.
- В журнале фиксируется этап задержки. Причина системного зависания на Radeon пока не установлена. Если у вас зависал рабочий стол, оставьте виртуальный экран выключенным.

### Что нового в 2.5.1

- Исправлено быстрое мерцание указателя на мониторе Windows при программном захвате. Курсор по-прежнему виден на Steam Deck, если он включён в настройках.
- Программный захват работает в отдельном процессе. При остановке трансляции DeckDisplay может завершить захват и кодирование отдельно. На AMD для виртуального монитора по-прежнему используется GDI + x264.
- «Стоп» и выход отменяют ещё не начавшееся подключение и больше не ждут ответа от клиента, который принял соединение, но молчит. Ранее выбранный адрес не перехватывает более новую попытку. Установка драйвера не запускает остановленную трансляцию.
- Если Windows временно не принимает отпускание клавиши или кнопки мыши, DeckDisplay повторяет его при очистке ввода. Изменение битрейта сохраняется при выходе, не перезапуская поток.
- Установщик SteamOS проверяет комплектность пакета и версию клиента до замены установленной копии. При прерывании установки или ошибке замены установщик пытается вернуть прежние файлы и сохраняет резервную копию, если откат не удался. Клиент обрабатывает накопившиеся данные порциями, даже после большого ключевого кадра.
- В журнале отдельно видны память, нагрузка процессора и дескрипторы процесса GDI-захвата.
- Обновлены инструкции по установке, подключению и диагностике на [сайте DeckDisplay](https://roskud.github.io/steamdeck-display/).

### Что нового в 2.5.0

- В приложении для Windows обновлены главная страница и настройки. Короткие переходы учитывают системную настройку анимаций. Диагностика и папка журнала теперь на вкладке «Журнал».
- Нажмите «Проверить обновления» на любой вкладке. Установленная программа загрузит и проверит новую версию. Перед установкой через «Установить и выйти» программа запросит подтверждение. Версия из ZIP предложит открыть релиз.
- Захват, кодирование, подгонка размера, адаптация битрейта и запрет сна во время трансляции теперь работают автоматически, включая переход со старых ручных настроек. Сохраняются выбранный битрейт и настройки управления, подключения и обновлений. Для виртуального экрана на AMD остаётся GDI + x264.

### Что нового в 2.4.7

- Если Deck не смог декодировать первый кадр, ПК сразу принимает запрос на новый ключевой кадр. Пока нет изображения, клиент повторяет оставшийся без ответа запрос с растущими интервалами. После восстановления повторы прекращаются.
- Если декодер занят, клиент сначала забирает предыдущие кадры и повторно передаёт ему тот же пакет. Ошибки при получении кадра теперь тоже запускают восстановление.
- На ПК убраны лишние копии видеоданных при обработке обычного потока H.264 и сборке сетевого пакета.
- Показатель RTT теперь отражает последний замер. Для синхронизации часов по-прежнему используется самый быстрый ответ из десяти. Исправлено округление пикового времени отправки в журнале.

### Что нового в 2.4.6

- Исправлена утечка памяти при длительной трансляции. Сборщик статистики Windows теперь повторно использует структуры данных для счётчиков оперативной памяти и видеопамяти.
- При выходе из программы медленный запрос статистики видеопамяти сам освобождает свои ресурсы после завершения. Программа больше не пытается одновременно закрыть этот же запрос из другого потока.
- В журнале отдельно указана средняя загрузка процессора программой и кодировщиком за интервал между замерами. В строке трансляции есть время ответа сети, время декодирования и пиковые значения за последние 60 замеров. Время передачи видео считается от отправки кадра до его загрузки в текстуру на Deck. Полную задержку от нажатия до появления результата этот показатель не измеряет.

### Что нового в 2.4.5

- Окно Windows получает список экранов в фоне. Кнопка обновления списка больше не перезапускает кодировщик без изменения параметров. Для списка в режиме ожидания программа не запрашивает данные DXGI.
- Если определение видеокарт, перечисление мониторов или смена разрешения задерживается больше чем на пять секунд, программа останавливает трансляцию и отключает автоподключение. Для повторного подключения нужно закрыть DeckDisplay через «Выход» в трее и запустить программу снова.
- Если Deck отключился во время подготовки монитора, ПК отменяет оставшиеся шаги и освобождает уже созданный экран.
- Эта защита ограничивает ожидание внутри приложения. Причина редкого зависания рабочего стола Windows на Radeon с Parsec остаётся неподтверждённой.

### Что нового в 2.4.4

- При перегрузке сети Steam Deck заменяет ещё не отправленные подряд координаты одного указателя последними. Нажатия и отпускания сохраняют свой порядок.
- При перезапуске видео ПК отпускает зажатые клавиши, кнопки мыши и касания. Клиент возобновляет уведомления о кадрах после переполнения очереди событий.
- При программном захвате виртуального экрана без масштабирования ПК может пропускать одинаковые кадры перед кодированием. На неподвижном рабочем столе счётчик FPS может снижаться. Каждое изменение проверяется при захвате, а при несовместимости фильтра остаётся обычный программный захват.

### Что нового в 2.4.3

- Хост создаёт виртуальный экран только после ответа совместимого клиента. Пока Windows подключает экран, ПК поддерживает связь со Steam Deck.
- Вызовы драйвера Parsec выполняет отдельный процесс. Если он перестал отвечать, хост останавливает захват и может завершить зависший процесс. Это не гарантирует восстановление Windows при сбое графического драйвера.
- Автоматический битрейт постепенно возвращается к заданному лимиту после 30 стабильных замеров при достаточной нагрузке. Изменение битрейта кратковременно перезапускает кодировщик.
- При защитной остановке или перезапуске захвата в журнал попадают последние 60 замеров частоты кадров, битрейта и задержек. История не содержит изображения экрана и событий ввода.

### Что нового в 2.4.2

- Контроль отклика Parsec теперь работает в отдельном потоке. Если драйвер не отвечает две секунды во время трансляции, хост запрашивает остановку захвата. При зависании драйвера на подключении или отключении хост ограничивает ожидание и не создаёт второй монитор поверх первого.
- При подтверждённом завершении сеанса Windows программа останавливает захват и пытается отключить виртуальный экран. Если отключение завершилось, при следующем запуске сохраняются настройки автоподключения. При аварийном завершении по-прежнему действует защитный режим.
- Исправлена одновременная запись настроек из нескольких потоков.
- Причина редкого зависания рабочего стола Windows на AMD с Parsec остаётся неподтверждённой.

### Что нового в 2.4.1

- Если созданный программой монитор пропадает, драйвер трижды подряд возвращает ошибку или поток управления захватом не отвечает 10 секунд, хост останавливает передачу и отключает автоподключение.
- При повторной остановке кадров GDI на виртуальном экране за минуту хост завершает сеанс. При единичном сбое он пробует восстановить передачу.
- Окно использует список дисплеев из активного сеанса. Для программного захвата хост пропускает лишние запросы к DXGI.
- Причина редкого зависания рабочего стола Windows на AMD с Parsec ещё не подтверждена. Защита ограничивает работу приложения при сбое, но не гарантирует восстановление Windows.

### Что нового в 2.4.0

- Если окно ПК не отвечает 10 секунд, фоновый поток останавливает трансляцию и запрашивает отключение виртуального монитора. После аварийного завершения с активным виртуальным дисплеем при следующем запуске отключаются автоподключение и создание этого дисплея.
- **Известная проблема.** На Radeon RX 9070 XT с Windows 11 (сборка 28000) зависание графического интерфейса наблюдалось и при GDI + x264 с виртуальным экраном Parsec. Если это затронуло ваш ПК, не включайте виртуальный экран до выяснения причины. Защита приложения не гарантирует восстановление зависшего драйвера.

- Новый интерфейс и значок. Ручной ввод адреса открывается кнопкой «По IP». Статистика появляется во время трансляции.
- Для виртуального экрана на ПК с AMD автоматический режим выбирает GDI + x264. Так программа обходит сочетание захвата Windows Graphics Capture и AMF, которое использовалось перед зависаниями. Если GDI перестал выдавать кадры, хост перезапускает FFmpeg.
- Deck отправляет ввод сразу, даже пока декодирует видео. Экран ожидания больше не перерисовывается непрерывно.
- **Один раз обновите обе стороны вручную.** Начиная с 2.4.0 установленные приложения проверяют стабильные выпуски GitHub и SHA-256 файлов. На Windows полностью выйдите из программы через значок в трее и подтвердите запрос Windows. У портативной ZIP-версии обновление ручное. На Deck новая версия запускается при следующем открытии. USB-служба отдельно обновляется командой установки с `--usb`.

### Что нового в 2.3.0

Новый вид — на ПК и на Steam Deck в одном стиле. **Обновите обе стороны:** на ПК — новый установщик, на Deck — та же команда установки в Konsole.

- **Экран на Steam Deck.** Шрифт Inter, как на ПК, тот же тёмно-синий фон и фиолетовый акцент. Экран ожидания: заголовок с плашкой состояния («Ожидание ПК» / «Подключено · Wi‑Fi»), карточка «Подключение к ПК» с шагами, карточки «Сеть» (адрес и порт) и «USB‑кабель» (её рамка зеленеет, когда кабель подключён к ПК). Меню и статистика во время трансляции — с иконками.
- **Новое окно на ПК.** Тёмная тема с фиолетовым акцентом, иконки во вкладках, карточках и кнопках, переключатель подключения с иконками (Авто, Кабель USB, Wi‑Fi / сеть). В блоке «Сейчас» — как подключён Deck (зелёная плашка «Активно»), разрешение, способ захвата и кодирования, кадры в секунду, а строкой ниже — задержка, сеть, битрейт и декодер на Deck.

### Что нового в 2.2.1

- **Драйвер Parsec входит в установщик.** В 2.2.0 он скачивался с сервера Parsec, а тот доступен не из всех сетей — тогда виртуальный дисплей не ставился («Не удалось скачать драйвер»). Теперь официальный установщик драйвера лежит в DeckDisplay без изменений и запускается, только если Windows подтверждает подпись Parsec. Интернет для установки не нужен.

### Что нового в 2.2.0

- **Новый виртуальный дисплей — Parsec VDD.** Вместо прежнего драйвера (Virtual Display Driver) теперь используется драйвер виртуального дисплея Parsec — тот же, что ставит приложение Parsec для стриминга игр. Установщик проверяет подпись Parsec, ставит его, а старый драйвер убирает сам.
- **Монитор есть, только пока Deck подключён.** Виртуальный экран 1280×800 при 60 Гц появляется при подключении Deck и исчезает через 20 секунд после отключения (или сразу по «Стоп»); короткий обрыв связи окна не сбрасывает.
- **Защита от зависаний.** Программа каждые 0,1 с подтверждает драйверу, что жива. Если она закроется, упадёт или зависнет, драйвер сам уберёт виртуальный экран в течение секунды — Windows не останется с монитором, которого никто не видит.
- В настройках появился переключатель «Добавлять виртуальный экран для Deck, пока он подключён».

### Что нового в 2.1.3

- **Не больше 60 кадров в секунду.** В настройках остались «Авто», 30 и 60; 90 и 120 убраны, а «Авто» не поднимается выше 60. Если раньше было выбрано 90 или 120, программа переключится на «Авто».

### Что нового в 2.1.2

Для ПК, которые зависали во время трансляции (картинка замирает при живом звуке, иногда встаёт и курсор) — чаще всего с видеокартами AMD Radeon:

- **Виртуальный дисплей осторожнее.** Только 60 Гц (90 и 120 Гц убраны) и без аппаратного курсора — курсор рисуется в картинке. Новый установщик сам поправит настройки уже установленного виртуального дисплея; после установки перезагрузите ПК.
- **Кодировщик AMD получает кадры через процессор.** Прямая передача кадра с видеокарты в AMF падала с ошибкой `SubmitInput() failed` на ПК, которые потом зависали. Нагрузка на процессор чуть выше, задержка практически та же. NVIDIA работает как раньше.
- **Настройки не пропадают после жёсткой перезагрузки.** Раньше после зависания файл настроек мог оказаться пустым, и программа начинала с настроек по умолчанию.

### Что нового в 2.1.1

В самой трансляции ничего не изменилось. Добавлено то, что нужно, чтобы разобраться, если ПК зависает:

- **Журнал, который переживает зависание.** В файл `%APPDATA%\DeckDisplay\deckdisplay.log` во время трансляции каждые полминуты записывается, сколько памяти занимают программа и её кодировщик (ffmpeg), сколько занято видеопамяти и памяти системы, насколько загружен процессор, какая идёт трансляция, — а также моменты, когда Windows уходит в сон или гасит экраны. Запись сразу сбрасывается на диск: после зависания и перезагрузки по последним строкам видно, что происходило.
- **Кодировщик под присмотром.** Если ffmpeg занял намного больше памяти или видеопамяти, чем ему нужно, программа перезапускает его (трансляция продолжается) и пишет об этом в журнал.
- **ПК не засыпает во время трансляции.** Пока картинка идёт на Deck, Windows не уходит в сон и не гасит экраны, даже если мышь и клавиатуру ПК никто не трогает. Отключается в настройках.
- В README появился раздел «ПК зависает или сильно тормозит» с порядком проверки.

### Что нового в 2.1

- **Установщик для Windows.** Один файл ставит всё: программу, FFmpeg и [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver). После установки в Windows появляется ещё один монитор — сразу в режиме «расширить» и в родном разрешении Deck 1280×800 (с 2.1.2 — 60 Гц), и DeckDisplay показывает на Deck именно его. Удаление DeckDisplay убирает и драйвер. В версии из архива то же делает кнопка «Установить виртуальный дисплей».
- **Выбор подключения.** В окне на ПК появился переключатель «Подключение»: «Авто» (кабель USB, если он подключён, иначе сеть), «Кабель USB» (только кабель) и «Wi‑Fi / сеть» (только сеть). Смена режима переносит идущую трансляцию на нужную связь.
- **Видно, как подключено.** На ПК — в строке состояния («Идёт трансляция на steamdeck · кабель USB») и в строке «Подключение: кабель USB (10.77.77.2)»; на Deck — в подсказке при появлении картинки и в статистике. В списке устройств Deck помечен «кабель USB», «сеть» или «кабель USB + сеть».
- **USB‑связь на Deck.**
  - Команда `usb-gadget.sh status`, запущенная без `sudo`, писала «DHCP is not running», даже когда раздача адреса работала. Теперь она показывает настоящее состояние, а также кто получил адрес и с какого адреса ПК обращается к Deck.
  - У Deck на кабеле появился запасной адрес `169.254.77.2`: если Windows не взяла адрес у Deck и назначила адаптеру свой (`169.254.x.x`), программа всё равно находит Deck по кабелю.
  - Установщик на Deck при обновлении сам обновляет службу USB‑связи и сохраняет выбранный тип адаптера (RNDIS или NCM).

**Для подключения кабелем** один раз включите в BIOS Deck режим *USB Dual‑Role Device = DRD* (выключить Deck → «Громкость +» и питание → *Setup Utility* → *Advanced* → *USB Configuration*) и задайте пароль командой `passwd` — он нужен установщику для ключа `--usb`. Подробности — в [README](https://github.com/Roskud/steamdeck-display#подключение-кабелем-usbc). По Wi‑Fi и Ethernet всё работает без этих шагов.

Подробная инструкция, решение проблем и список того, что проверено, а что нет, — в [README](https://github.com/Roskud/steamdeck-display#readme).

---

## DeckDisplay 2.5.5 — your Steam Deck as a second monitor for a PC

- **Windows 10/11:** run **`DeckDisplay-Setup-x64.exe`**. It installs the program, FFmpeg and Parsec's virtual display driver — nothing else to download, no internet needed. (`DeckDisplay-Windows-x64.zip` is the same without installing; the virtual display is then set up with a button in the program.)
- **Steam Deck:** in Desktop Mode open Konsole and run
  `curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --usb`
  (or unpack `DeckDisplay-SteamDeck.tar.gz` and run `./install.sh`). Run the same command again to update: it brings the new screen and updates the USB link service too, if it is set up.

**Known issue.** A Windows desktop freeze was observed with a Radeon RX 9070 XT, Windows build 28000 and a Parsec virtual display even with GDI + x264. Keep virtual display creation off on affected PCs. The host now requests display removal when its GUI stops responding and disables automatic connection after an unclean virtual session. These measures cannot guarantee driver recovery.

New in 2.5.5 — After a virtual GDI stall, manually re-enabling the virtual screen uses Windows Graphics Capture with x264. The host recognizes a saved 2.5.4 capture guard with a GDI pipeline. If WGC is unavailable it stops without falling back to BitBlt or hardware encoding. The update does not enable virtual displays. Alpha cursors now render on an independent memory DC for GDI. The app accepts Windows session shutdown requests. If your desktop froze, leave virtual displays off. BitBlt blocked during a reported freeze, but the cause of the Windows freeze remains unconfirmed.

New in 2.5.4 — Parsec 0.45.0.0 remains the bundled driver after three successful reconnect cycles. MttVDD 26.12.3 failed targeted reattachment via ChangeDisplaySettingsEx. No driver reinstall is needed. The virtual GDI/x264 path now skips identical frames before FFmpeg while checking every capture. A four-second static 1280×800 test at 60 Hz passed 63 of 240 frames through the raw pipe. After an unclean exit or failed plug, select a screen or explicitly enable the virtual display. The Radeon desktop freeze during game launch remains unconfirmed in the lab.

New in 2.5.3 — Selecting an available monitor avoids creating an extra Parsec screen at connection time. Virtual GDI capture checks its own monitor without periodically enumerating unrelated displays. Manual refresh remains available. A virtual GDI reader crash or frame timeout now triggers a release request before waiting for FFmpeg cleanup. Select a display manually after a safety stop. The cause of the Radeon desktop freeze remains unconfirmed.

New in 2.5.2 — GDI reads only the selected monitor and checks its device name first. On a virtual GDI frame timeout the host stops without retrying, disables automatic connection and the virtual display, and requires a display choice. A diagnostic records where capture stalled. If your Windows desktop has frozen, keep the virtual display off. The underlying cause on Radeon remains unconfirmed.

New in 2.5.1 — fixes rapid Windows pointer flicker during GDI capture. The stream still draws the pointer when enabled. CPU capture runs in a separate worker that can be stopped independently of the encoder. Stop and Exit cancel pending connections, including clients that never reply. A newer manual address takes precedence over a pending connection or automatic USB switch. Driver setup does not resume a stopped stream. Windows retries input releases rejected by the OS during cleanup and saves pending bitrate changes without restarting video on exit. SteamOS checks the package before replacing the installed client and rolls back a cancelled or failed replacement, leaving a backup if rollback itself fails. The client now processes received data in bounded batches after large keyframes. The log shows GDI worker resource use separately. The [DeckDisplay site](https://roskud.github.io/steamdeck-display/) includes updated setup and troubleshooting guides.

New in 2.5.0 — a simpler Windows dashboard and settings, short transitions that respect Windows animation preferences, and a Check for updates button on every tab. Diagnostics moved to Log. Video capture, encoding, scaling, bitrate adaptation and keeping the display awake are automatic on upgrade. Virtual displays on AMD still use GDI + x264. Manual installation asks before quitting. Portable copies link to the release.

New in 2.4.7 — a failed first frame can trigger immediate recovery. The Deck retries unanswered keyframe requests with increasing intervals and resubmits packets after draining a busy decoder. The host avoids extra copies when converting and packing H.264 frames. RTT reflects the latest measurement, with the quickest sample kept for clock synchronization. The log preserves fractional peaks in send time.

New in 2.4.6 — Windows reuses memory counter types across samples to fix a long-session memory leak. A slow GPU statistics query now retains ownership of its handle through shutdown. Logs separate application and encoder CPU usage and record network and video latency peaks over the last 60 samples. Video time covers sending a frame through texture upload on the Deck. Full input-to-display latency remains unmeasured.

New in 2.4.5 — Windows refreshes the screen list in the background without idle DXGI queries. A five-second timeout for adapter detection, screen enumeration and mode changes stops capture and disables auto-connect. Exit DeckDisplay from the tray and restart it before reconnecting. If the Deck leaves during setup, the host cancels remaining steps and releases the new display. The cause of the rare Windows desktop freeze on Radeon with Parsec remains unconfirmed.

New in 2.4.4 — the Deck coalesces consecutive unsent positions for the same pointer on congested links. The host releases held input when video restarts. On supported virtual displays, native-size GDI capture with x264 skips redundant frames before encoding. Idle FPS may drop. The host still checks each capture for changes and falls back to regular GDI encoding if the filter fails.

New in 2.4.3 — the Windows host opens the virtual monitor after the client handshake. A dedicated process handles Parsec calls. Adaptive bitrate recovers after sustained demand on a stable connection. Capture recovery logs up to 60 recent samples, without screen contents or input events.

New in 2.4.2 — independent virtual display watchdog, bounded waits for driver startup and shutdown, Windows logoff handling and serialized settings writes. These changes cannot guarantee recovery from a frozen graphics driver.

New in 2.4.1 — the host stops streaming on loss of its virtual monitor, repeated driver errors, an unresponsive capture supervisor or repeated virtual GDI stalls. Software streaming makes fewer graphics API calls. The underlying Windows desktop freeze on AMD with Parsec remains unconfirmed.

New in 2.4.0 — redesigned windows and icons, immediate input dispatch, fewer idle redraws and GDI + x264 by default on AMD virtual displays. Stalled GDI capture restarts automatically.

Update both apps manually once. Future stable releases are downloaded and checked against GitHub release SHA-256 digests. Quit the installed Windows app from the tray and approve the Windows prompt. Portable ZIP copies stay manual. On Steam Deck, restart to use the new client. Update the optional USB service separately with `--usb`.

New in 2.3.0 — a new look, on the PC and on the Steam Deck alike. **Update both sides:** the new installer on the PC, the same install command in Konsole on the Deck.

- **The Steam Deck's screen.** The Inter font, as on the PC, the same dark navy and purple accent. The waiting screen: a title with a status pill ("Waiting for the PC" / "Connected · Wi‑Fi"), a "Connecting to the PC" card with the steps, and "Network" (address and port) and "USB cable" cards (the latter turns green once the cable reaches the PC). The menu and the statistics while streaming come with icons.
- **A new window on the PC.** A dark theme with a purple accent, icons on the tabs, cards and buttons, a connection switch with icons (Automatic, USB cable, Wi‑Fi / network). "Right now" shows how the Deck is connected (a green "Active" pill), the resolution, the capture and encoding method and the frame rate, with latency, network, bitrate and decoder on the Deck underneath.

New in 2.2.1:

- **The Parsec driver comes with the installer.** In 2.2.0 it was downloaded from Parsec's server, which cannot be reached from every network — the virtual display was then not installed ("could not download the driver"). Parsec's official driver installer now ships with DeckDisplay, unmodified, and runs only once Windows has confirmed Parsec's signature. No internet needed.

New in 2.2.0:

- **A new virtual display: Parsec VDD.** Instead of the previous driver (Virtual Display Driver), DeckDisplay now uses Parsec's virtual display driver — the one the Parsec game streaming app installs. The installer checks Parsec's signature, installs it, and takes the old driver away.
- **The monitor exists only while a Deck is connected.** The virtual 1280×800, 60 Hz screen appears when a Deck connects and goes away 20 seconds after it disconnects (or at once on Stop); a short drop moves no windows.
- **Safe against hangs.** The program tells the driver ten times a second that it is alive. If it quits, crashes or hangs, the driver removes the virtual screen by itself within a second — Windows is never left with a monitor nobody can see.
- A new switch in the settings: "Add a virtual screen for the Deck while it is connected".

New in 2.1.3:

- **No more than 60 frames a second.** The settings offer "Auto", 30 and 60; 90 and 120 are gone, and "Auto" never goes above 60. A saved 90 or 120 becomes "Auto".

New in 2.1.2 — for PCs that froze while streaming (the picture stops while the sound goes on, sometimes the cursor too), mostly with AMD Radeon cards:

- **A more cautious virtual display:** 60 Hz only (90 and 120 Hz are gone) and no hardware cursor — the cursor is drawn into the picture. The new installer updates the settings of a virtual display that is already installed; restart the PC afterwards.
- **The AMD encoder gets its frames through the processor.** Handing frames from the graphics card straight to AMF failed with `SubmitInput() failed` on PCs that later froze. Slightly more processor load, practically the same delay. NVIDIA works as before.
- **The settings survive a hard reset.** After a freeze the settings file could come back empty, and the program started with its defaults.

New in 2.1.1 — nothing about the stream itself changes; this adds what is needed to get to the bottom of a PC that freezes:

- **A flight recorder.** Every half a minute while streaming, `%APPDATA%\DeckDisplay\deckdisplay.log` records the memory of the program and of its encoder (ffmpeg), graphics and system memory in use, processor load and the state of the stream, and it notes when Windows goes to sleep or turns the screens off. Every entry is written through to the disk, so after a freeze and a restart the last lines show what was going on.
- **The encoder is watched.** An ffmpeg that has taken far more memory or graphics memory than it needs is restarted (the stream goes on) and the log says so.
- **The PC stays awake while streaming.** While a picture goes to the Deck, Windows neither sleeps nor turns the screens off, even when nobody touches the PC's own mouse and keyboard. There is a switch for it in the settings.
- The README has a new section, "The PC freezes or becomes very slow", with the order in which to check things.

New in 2.1:

- **A Windows installer.** One file sets up everything, including the [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver): Windows gets one more monitor, extending the desktop, in the Deck's native 1280×800 (60 Hz since 2.1.2), and DeckDisplay shows that monitor on the Deck. Uninstalling DeckDisplay removes the driver again.
- **A choice of connection.** The "Connection" switch in the window on the PC: "Automatic" (the USB cable when plugged in, otherwise the network), "USB cable" (the cable only) and "Wi‑Fi / network" (the network only). Changing it moves a running stream.
- **You can see how the two are connected** — on the PC in the status line and in "Connection: USB cable (10.77.77.2)", on the Deck in a note shown with the first picture and in the statistics.
- **The USB link on the Deck.** `usb-gadget.sh status` run without `sudo` used to say "DHCP is not running" even when it was; it now tells the real state, who took the address and where the PC talks from. The Deck also has a spare address on the cable, `169.254.77.2`, so a PC that did not take an address from the Deck still finds it. Updating keeps the USB service in step with the program.

**For the cable** set *USB Dual‑Role Device = DRD* in the Deck's BIOS once (power off → Volume + and Power → *Setup Utility* → *Advanced* → *USB Configuration*) and set a password with `passwd` — the installer needs it for `--usb`. Wi‑Fi and Ethernet work without these steps.

See the [README](https://github.com/Roskud/steamdeck-display/blob/main/README_EN.md) for full instructions, troubleshooting and what has and has not been verified.
