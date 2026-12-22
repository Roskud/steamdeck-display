## DeckDisplay 3.0.4

- На Steam Deck убран активный опрос UI каждую миллисекунду. Новый декодированный кадр, подключение и завершение сеанса пробуждают рендеринг через событие; короткий ограниченный timeout сохранён только для SDL-ввода, статистики и служебной анимации.
- Исправлена гонка уведомлений между проверкой состояния и ожиданием. Кадр, поступивший в этот момент, не ждёт следующего таймера. Добавлены регрессионные тесты раннего пробуждения и периодической работы без события.
- Устранена гонка быстрого переподключения: новый хост больше не получает ошибочный `busy`, если прежний TCP-сеанс уже завершился, но его writer ещё очищается. Конкурирующее подключение по-прежнему не может вытеснить работающий сеанс.
- В Windows обычный фоновый поиск Deck выполняется реже, а быстрый интервал сохранён для ручного поиска, автоподключения и reconnect. Стабильный активный сеанс опрашивает состояние окна реже, чем анимированные переходы.
- Ручной ввод адреса теперь поддерживает IPv6 в форматах `[адрес]` и `[адрес]:порт`, включая шестнадцатеричные цифры и скобки. Для ручного IPv6 используется IPv6 UDP-сокет. Полный адрес помещается в поле за счёт адаптивного размера текста.
- Обязательная установка MttVDD, автоматический выбор выделенного монитора, режимы «Дублировать» и «Расширить», а также ownership-aware очистка сохранены без изменений. Доверенные сертификаты не добавляются, Secure Boot и тестовый режим не изменяются.
- **Windows 10 (2004 и новее) или Windows 11, x64:** запустите `DeckDisplay-Setup-x64.exe` или распакуйте `DeckDisplay-Windows-x64.zip`.
- **Steam Deck:** в режиме рабочего стола распакуйте `DeckDisplay-SteamDeck.tar.gz` и один раз запустите `./install.sh` из нового архива. Прежнюю версию удалять не нужно; после установки перезапустите клиент.
- Проверки CI и одноразовой Windows-лаборатории не заменяют тест на вашем ПК с RX 9070 XT и физическом Steam Deck. Двухчасовой стрим на этом оборудовании, 90 Гц и HDR не квалифицированы; причина ранее наблюдавшегося зависания Windows не доказана.

### English

- Removed the Steam Deck UI's former 1 ms polling loop. Decoded frames and connection transitions now wake rendering through an event; a short bounded timeout remains only for SDL input, statistics, and service animation.
- Fixed the notification race between checking state and sleeping. A frame arriving at that boundary no longer waits for the next timer. Regression tests cover immediate wakeups and bounded periodic work.
- Fixed a rapid-reconnect race where a replacement host could receive a stale `busy` after the previous TCP session had ended but its writer was still being cleaned up. A competing host still cannot displace a healthy session.
- Reduced routine Windows background discovery while retaining fast retries for manual search, auto-connect, and reconnect. Stable live sessions also poll window state less often than animated connection transitions.
- Manual address entry now accepts IPv6 as `[address]` or `[address]:port`, including hexadecimal digits and brackets, and uses an IPv6 UDP socket for discovery. Long addresses remain visible through adaptive text sizing.
- Mandatory MttVDD setup, automatic dedicated-monitor selection, Mirror and Extend, and ownership-aware cleanup are unchanged. No trusted certificates are added; Secure Boot and Windows test mode are not modified.
- On **Windows 10 (2004 or later) or Windows 11, x64**, run `DeckDisplay-Setup-x64.exe` or extract `DeckDisplay-Windows-x64.zip`.
- On **Steam Deck**, extract `DeckDisplay-SteamDeck.tar.gz` in Desktop Mode and run `./install.sh` from the new archive once. No prior uninstall is needed; restart the client after updating.
- CI and disposable Windows laboratory checks do not replace testing on your RX 9070 XT PC and physical Steam Deck. A two-hour stream on that hardware, 90 Hz, and HDR remain unqualified; the cause of the previously reported Windows freeze is unproven.
