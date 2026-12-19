#!/bin/bash
# Installs DeckDisplay on a Steam Deck (or another Linux PC). The program itself needs no
# root: it goes into your home directory, so SteamOS updates do not remove it. Only the
# optional USB cable link (--usb) asks for your sudo password.
#
#   From the unpacked release:   ./install.sh [--usb]
#   Straight from the internet:  curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --usb
#
#   --usb        also set up the USB cable link (the Deck as a USB network adapter for the PC)
#   --no-usb     do not ask about the USB cable link
#   --uninstall  remove DeckDisplay again (the same as running uninstall.sh in its folder)
set -euo pipefail

REPO="Roskud/steamdeck-display"
ARCHIVE="DeckDisplay-SteamDeck.tar.gz"
PREFIX="${DECKDISPLAY_PREFIX:-$HOME/.local/share/deckdisplay}"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

# Messages in Russian when the system or Steam itself is set to Russian.
RU=0
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in ru*) RU=1 ;; esac
if [ "$RU" = 0 ] && grep -qs '"language"[[:space:]]*"russian"' "$HOME/.steam/registry.vdf" 2>/dev/null; then
    RU=1
fi
t() { if [ "$RU" = 1 ]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m  %s\n' "$*" >&2; }
die() { printf '\033[1;31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

USB=ask
UNINSTALL=0
for arg in "$@"; do
    case "$arg" in
        --uninstall) UNINSTALL=1 ;;
        --usb) USB=yes ;;
        --no-usb) USB=no ;;
        -h|--help) sed -n '2,12p' "${BASH_SOURCE[0]:-$0}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "$(t "unknown option: $arg" "неизвестный параметр: $arg")" ;;
    esac
done

if [ "$(id -u)" = "0" ]; then
    die "$(t "Run this as your normal user (deck), not with sudo." "Запускайте от обычного пользователя (deck), без sudo.")"
fi
if [ "$UNINSTALL" = 1 ]; then
    if [ -f "$PREFIX/uninstall.sh" ]; then
        exec bash "$PREFIX/uninstall.sh"
    fi
    if [ -f "${DECKDISPLAY_SYSROOT:-}/etc/deckdisplay/usb-gadget.sh" ]; then
        say "$(t "Only the USB cable link service is left; removing it needs your password." \
                 "Осталась только служба USB-связи; для её удаления нужен пароль.")"
        exec sudo "${DECKDISPLAY_SYSROOT:-}/etc/deckdisplay/usb-gadget.sh" uninstall
    fi
    say "$(t "DeckDisplay is not installed in" "DeckDisplay не установлен в") $PREFIX"
    exit 0
fi
[ "$(uname -m)" = "x86_64" ] || die "$(t "DeckDisplay is built for x86_64, this machine is $(uname -m)." "DeckDisplay собран для x86_64, а это $(uname -m).")"

# Where this script lives; empty or wrong when it is piped into bash, which is fine.
SRC=""
if here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd)"; then
    SRC="$here"
fi
TMP=""
cleanup() { [ -n "$TMP" ] && rm -rf "$TMP"; return 0; }
trap cleanup EXIT

if [ -z "$SRC" ] || [ ! -f "$SRC/deckdisplay-client" ]; then
    command -v curl >/dev/null 2>&1 || die "$(t "curl is needed to download DeckDisplay." "Для загрузки DeckDisplay нужен curl.")"
    TMP="$(mktemp -d)"
    say "$(t "Downloading the latest DeckDisplay release..." "Загружаю последнюю версию DeckDisplay...")"
    curl -fL --progress-bar -o "$TMP/$ARCHIVE" "https://github.com/$REPO/releases/latest/download/$ARCHIVE" \
        || die "$(t "Download failed. Check the internet connection, or download $ARCHIVE by hand from" "Загрузка не удалась. Проверьте интернет или скачайте $ARCHIVE вручную:") https://github.com/$REPO/releases"
    tar -xzf "$TMP/$ARCHIVE" -C "$TMP"
    SRC="$TMP/DeckDisplay-SteamDeck"
    [ -f "$SRC/deckdisplay-client" ] || die "$(t "The downloaded archive does not contain the client." "В загруженном архиве нет клиента.")"
fi

say "$(t "Installing into" "Устанавливаю в") $PREFIX"
# Stop a running copy so its executable can be replaced.
pkill -f '^(.*/)?deckdisplay-client( |$)' 2>/dev/null || true
mkdir -p "$PREFIX" "$APPS"
for f in deckdisplay-client deckdisplay.sh update.py uninstall.sh usb-gadget.sh dhcp-mini.py icon.png VERSION LICENSE THIRD-PARTY-NOTICES.txt; do
    [ -f "$SRC/$f" ] && install -m 0644 "$SRC/$f" "$PREFIX/$f"
done
chmod 0755 "$PREFIX/deckdisplay-client" "$PREFIX/deckdisplay.sh" "$PREFIX/uninstall.sh" "$PREFIX/usb-gadget.sh"

if ! "$PREFIX/deckdisplay-client" --version >/dev/null 2>&1; then
    warn "$(t "The client does not start on this system:" "Клиент не запускается на этой системе:")"
    "$PREFIX/deckdisplay-client" --version || true
    die "$(t "Installation stopped. Please report this at" "Установка остановлена. Сообщите об этом:") https://github.com/$REPO/issues"
fi
VERSION="$("$PREFIX/deckdisplay-client" --version)"

DESKTOP_FILE="$APPS/deckdisplay.desktop"
cat > "$DESKTOP_FILE" <<ENTRY
[Desktop Entry]
Type=Application
Name=DeckDisplay
Comment=Use this Steam Deck as a second monitor for a PC
Comment[ru]=Steam Deck как второй монитор для ПК
Exec="$PREFIX/deckdisplay.sh"
Icon=$PREFIX/icon.png
Terminal=false
Categories=Utility;Network;
StartupNotify=false
ENTRY
chmod 0755 "$DESKTOP_FILE"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DESKTOP_DIR" ]; then
    install -m 0755 "$DESKTOP_FILE" "$DESKTOP_DIR/DeckDisplay.desktop"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPS" >/dev/null 2>&1 || true
fi

ADDED=0
if command -v steamos-add-to-steam >/dev/null 2>&1 && pgrep -x steam >/dev/null 2>&1; then
    say "$(t "Adding DeckDisplay to your Steam library..." "Добавляю DeckDisplay в библиотеку Steam...")"
    if steamos-add-to-steam "$DESKTOP_FILE" >/dev/null 2>&1; then
        ADDED=1
    fi
fi

# ---- the USB cable link (optional, needs root) ---------------------------------------------
# Already set up by an earlier version: its service runs a root-owned copy of the script,
# which has to be replaced together with the rest - and it keeps the kind of adapter chosen.
USB_UNIT="${DECKDISPLAY_SYSROOT:-}/etc/systemd/system/deckdisplay-usb.service"
USB_OPTION=""
if [ -f "$USB_UNIT" ]; then
    [ "$USB" = ask ] && USB=yes
    grep -qs 'DECKDISPLAY_USB_FUNCTION=ncm' "$USB_UNIT" && USB_OPTION=--ncm
fi
if [ "$USB" = ask ]; then
    USB=no
    # Ask on the terminal itself: stdin is the script when it is piped in from curl.
    # (Opening /dev/tty fails when there is no terminal at all - then nothing is asked.)
    if { true > /dev/tty; } 2>/dev/null; then
        printf '\n%s ' "$(t "Set up the USB cable link too, so the Deck can be plugged straight into the PC? It needs your sudo password. [y/N]" \
                            "Настроить также подключение по USB-кабелю (Deck прямо к ПК)? Понадобится пароль sudo. [y/N]")" > /dev/tty
        answer=""
        read -r answer < /dev/tty || true
        case "$answer" in [yYдД]*) USB=yes ;; esac
    fi
fi
USB_DONE=0
if [ "$USB" = yes ]; then
    if passwd -S 2>/dev/null | awk '{print $2}' | grep -q '^NP'; then
        warn "$(t "Your user has no password yet, so sudo cannot be used. Set one with:  passwd" \
                  "У пользователя ещё нет пароля, поэтому sudo не работает. Задайте его командой:  passwd")"
        warn "$(t "then run:" "затем выполните:")  sudo $PREFIX/usb-gadget.sh install"
    else
        say "$(t "Setting up the USB cable link (sudo will ask for your password)..." \
                 "Настраиваю подключение по USB-кабелю (sudo спросит пароль)...")"
        if sudo "$PREFIX/usb-gadget.sh" install $USB_OPTION; then
            USB_DONE=1
        else
            warn "$(t "The USB link could not be set up. Try again later with:" "Не удалось настроить USB-связь. Повторить позже:")  sudo $PREFIX/usb-gadget.sh install"
        fi
    fi
fi

echo
say "DeckDisplay $VERSION $(t "is installed." "установлен.")"
if [ "$ADDED" = "1" ]; then
    echo "    $(t 'It was added to Steam: look for "DeckDisplay" under Library > Non-Steam.' \
                 'Ярлык добавлен в Steam: ищите «DeckDisplay» в Библиотека > Сторонние.')"
    echo "    $(t '(Not there? Steam > Games > Add a Non-Steam Game to My Library > DeckDisplay.)' \
                 '(Нет? Steam > Игры > Добавить стороннюю игру в мою библиотеку > DeckDisplay.)')"
else
    echo "    $(t 'To start it from Gaming Mode, add it to Steam once (in Desktop Mode):' \
                 'Чтобы запускать из игрового режима, один раз добавьте его в Steam (в режиме рабочего стола):')"
    echo "    $(t 'Steam > Games > Add a Non-Steam Game to My Library > DeckDisplay.' \
                 'Steam > Игры > Добавить стороннюю игру в мою библиотеку > DeckDisplay.')"
fi
echo "    $(t 'You can also start it from the DeckDisplay icon on the desktop.' \
             'Запустить можно и значком DeckDisplay на рабочем столе.')"
echo
echo "    $(t 'On the PC, run DeckDisplay.exe - the two find each other by themselves.' \
             'На ПК запустите DeckDisplay.exe - программы найдут друг друга сами.')"
if [ "$USB_DONE" = "1" ]; then
    echo "    $(t 'USB cable: connect a USB port of the PC to the USB-C port of the Deck.' \
                 'USB-кабель: соедините порт USB компьютера с портом USB-C на Deck.')"
else
    echo "    $(t 'USB cable link (Deck plugged straight into the PC):' \
                 'Подключение по USB-кабелю (Deck прямо к ПК):')  sudo $PREFIX/usb-gadget.sh install"
fi
echo "    $(t 'To remove everything:' 'Удалить всё:')  $PREFIX/uninstall.sh"
