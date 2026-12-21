# MttVDD 26.12.3 для DeckDisplay

Проверка на Linux охватывает скачанный [официальный архив x64](https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/download/26.12.3/VirtualDisplayDriver-x64.Driver.Only.zip) и исходники. Драйвер не загружался. Результаты не подтверждают работу в Windows.

## Пакет

В MttVDD.inf указаны NTamd64, DriverVer 12/03/2026,26.12.3.103 и идентификаторы `Root\MttVDD`, `MttVDD`. SHA-256 архива совпал с [метаданными GitHub](https://api.github.com/repos/VirtualDrivers/Virtual-Display-Driver/releases/tags/26.12.3).

| Файл | SHA-256 |
| --- | --- |
| VirtualDisplayDriver-x64.Driver.Only.zip | `9238068c6288e05445381e7bfb111d71e1a554d44f5f9293d5156d181c83c066` |
| MttVDD.cat | `ee3501e3120210e16cf198b57cac55b23f4ad41a58f597199d99c47d6a5f5ac8` |
| MttVDD.dll | `b0e39e6ea01171f1dca7b047d09100400f40883ce6a4fe1b37eb80ac095d7828` |
| MttVDD.inf | `2cb2bbf71a3174bc37e5e12be245eb8b767b6b3aac0ab2b36da55ccc61f943b9` |

osslsigncode 2.9 подтвердил подписи SignPath Foundation для CAT и DLL, метки времени DigiCert и членство DLL в CAT. SHA-256 INF вручную сверен с полем подписанного каталога через OpenSSL asn1parse. Проверка с системным хранилищем Debian не нашла доверенного корня. Для отдельной сверки цепочки использован [эталон GlobalSign Code Signing Root R45](https://secure.globalsign.com/cacert/codesigningrootr45.crt) через параметр процесса `-CAfile` в формате PEM. Хранилище не менялось. Сетевые запросы CRL проходили нестабильно, повторяемая локальная проверка с `-ignore-crl` не подтверждает текущий статус отзыва. До установки в лаборатории нужна отдельная проверка политики Windows и отзыва с включённым Secure Boot. При отказе остановиться.

## Управление

Сверены [Virtual Driver Control 2.0.1](https://github.com/VirtualDrivers/Virtual-Driver-Control/blob/072b47b5bce5bfcb4dfe8180780672fc38e8f64f/VirtualDriverControl/src/main/services/pipe-client.ts#L57-L141) и [обработчик драйвера](https://github.com/VirtualDrivers/Virtual-Display-Driver/blob/baae153a41ab5f2fae47a29268456116ecc12599/Virtual%20Display%20Driver%20%28HDR%29/MttVDD/Driver.cpp#L2154-L2389).

- VDC последовательно открывает `\\.\pipe\MTTVirtualDisplayPipe` на одну команду в UTF-16LE. Для ответа чтение запускается до записи из-за немедленного отключения сервера. Ответы UTF-8, кроме GETSETTINGS в UTF-16LE.
- Без ReloadDriver работают PING, GETSETTINGS (только DEBUG и LOG), GETIDDCXFEATURES, запросы GPU и версии IddCx, LOG_DEBUG, LOGGING. SETREENCODECOUNT требует поддержки IddCx и прав администратора. Успешная запись PING не подтверждает наличие экрана.
- SETDISPLAYCOUNT переписывает общий count и вызывает ReloadDriver даже при ошибке XML. Загрузчик заменяет ноль единицей (Driver.cpp, строки 2725–2728). SETGPU, HDRPLUS, SDR10, CUSTOMEDID, PREVENTSPOOF, CEAOVERRIDE и HARDWARECURSOR также вызывают ReloadDriver. VDC блокирует прямой RELOAD_DRIVER из-за неопределённого поведения. Команд владения, добавления и удаления отдельного монитора нет.
- Путь к vdd_settings.xml задаёт VDDPATH в `HKLM\SOFTWARE\MikeTheTech\VirtualDisplayDriver`, по умолчанию `C:\VirtualDisplayDriver`. В архиве count равен 1, частота 60 Гц есть, 1280×800 отсутствует. При явной подготовке выделенного адаптера в лаборатории добавить в resolutions элемент `<resolution><width>1280</width><height>800</height><refresh_rate>60</refresh_rate></resolution>` и проверить доступность режима и SDR средствами Windows.

## Граница безопасного управления

[CreateMonitor](https://github.com/VirtualDrivers/Virtual-Display-Driver/blob/baae153a41ab5f2fae47a29268456116ecc12599/Virtual%20Display%20Driver%20%28HDR%29/MttVDD/Driver.cpp#L3902-L3955) создаёт новый MonitorContainerId и указывает HDMI. Тип выхода, имя DISPLAYn и ответ канала не дают права отключать экран. Для первой проверки нужен явно выделенный неактивный выход. Сопоставить PnP-устройство адаптера, путь цели и разъём, исключить неоднозначность и клонирование. После активации повторно проверить активный путь, режим источника и соответствующий HMONITOR перед WGC. Отдельно дождаться первого кадра. При завершении повторно сверить идентичность и отключать только активированный этой попыткой выход. Если соответствие потеряно, сообщить о невозможности безопасной очистки. Отсутствие активного пути после остановки следует подтвердить повторным запросом топологии.

## Однократная подготовка изолированной Windows x64

`vdd_lab` собирается из каталога rust командой `cargo build --locked --release --example vdd_lab`. Это отдельный лабораторный пример. Установщик DeckDisplay его не запускает.

1. В чистой одноразовой VM сохранить контрольную точку. Не запускать на основном ПК. Программа проверяет отсутствие конфигурации и устройств MttVDD, но не определяет, запущена ли она в виртуальной машине.
2. Распаковать официальный x64 ZIP в отдельную папку проекта. Положить рядом с INF файл x64/nefconc.exe из [nefcon 1.14.0](https://github.com/nefarius/nefcon/releases/download/v1.14.0/nefcon_v1.14.0.zip). Сверить доверие Windows к пакету, не добавляя сертификаты. При отказе остановиться.
3. В повышенной консоли VM явно выполнить `vdd_lab.exe --install-in-disposable-vm <папка-пакета>`. Утилита проверяет SHA-256 всех пяти файлов, создаёт только новый каталог `C:\VirtualDisplayDriver`, добавляет 1280×800 при 60 Гц в копию XML и однократно вызывает nefconc. Если Windows предлагает всегда доверять издателю, не ставить эту отметку.
4. После установки проверить состояние устройства и режим в Windows. Если отдельный виртуальный экран уже активен, отключить только его в параметрах дисплея VM до тестирования. Зафиксировать исходную топологию. Сначала проверить возврат к ней после «Стоп», затем после обрыва. Успешный код установщика сам по себе этих проверок не заменяет.
5. После эксперимента или незавершённой установки восстановить контрольную точку VM. Утилита не удаляет узлы по общему идентификатору и не выполняет откат автоматически.
