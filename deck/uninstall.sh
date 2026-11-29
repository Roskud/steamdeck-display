#!/bin/bash
# Removes DeckDisplay from this Steam Deck: the program, its menu and desktop icons, its log,
# and - if it was set up - the USB cable link service (that part asks for your sudo password).
#
#   ~/.local/share/deckdisplay/uninstall.sh
#   or, from anywhere:  curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --uninstall
set -u

PREFIX="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
SYSROOT="${DECKDISPLAY_SYSROOT:-}"
USB_UNIT="$SYSROOT/etc/systemd/system/deckdisplay-usb.service"
USB_DIR="$SYSROOT/etc/deckdisplay"

RU=0
case "${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}" in ru*) RU=1 ;; esac
if [ "$RU" = 0 ] && grep -qs '"language"[[:space:]]*"russian"' "$HOME/.steam/registry.vdf" 2>/dev/null; then
    RU=1
fi
t() { if [ "$RU" = 1 ]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m  %s\n' "$*" >&2; }

if [ "$(id -u)" = "0" ]; then
    warn "$(t "Run this as your normal user (deck), not with sudo." "Запускайте от обычного пользователя (deck), без sudo.")"
    exit 1
fi
# Only ever delete a folder that is a DeckDisplay installation.
if [ ! -f "$PREFIX/deckdisplay.sh" ] || { [ ! -f "$PREFIX/deckdisplay-client" ] && [ ! -f "$PREFIX/VERSION" ]; }; then
    warn "$(t "This does not look like a DeckDisplay installation:" "Это не похоже на папку DeckDisplay:") $PREFIX"
    exit 1
fi

say "$(t "Removing DeckDisplay from" "Удаляю DeckDisplay из") $PREFIX"
pkill -f '^(.*/)?deckdisplay-client( |$)' 2>/dev/null

FAILED=0
if [ -f "$USB_UNIT" ] || [ -d "$USB_DIR" ]; then
    say "$(t "The USB cable link service is installed; removing it needs your password." \
             "Установлена служба USB-связи; для её удаления нужен пароль.")"
    if ! sudo "$PREFIX/usb-gadget.sh" uninstall; then
        FAILED=1
        warn "$(t "The USB link service could not be removed. Later run:" "Не удалось удалить службу USB-связи. Позже выполните:")  sudo /etc/deckdisplay/usb-gadget.sh uninstall"
    fi
fi

rm -f "$APPS/deckdisplay.desktop" "$DESKTOP_DIR/DeckDisplay.desktop"
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPS" >/dev/null 2>&1 || true
fi
rm -rf "${XDG_STATE_HOME:-$HOME/.local/state}/deckdisplay"
rm -rf "$PREFIX"

echo
if [ "$FAILED" = 0 ]; then
    say "$(t "DeckDisplay was removed." "DeckDisplay удалён.")"
else
    say "$(t "DeckDisplay was removed, except for the USB link service (see above)." \
             "DeckDisplay удалён, кроме службы USB-связи (см. выше).")"
fi
echo "    $(t "If it is still listed in your Steam library, remove the shortcut there:" \
             "Если он ещё есть в библиотеке Steam, уберите ярлык там:")"
echo "    $(t "select it > Manage (gear) > Remove non-Steam game from your library." \
             "выберите его > Управление (шестерёнка) > Удалить стороннюю игру из библиотеки.")"
echo "    $(t "(Steam keeps that list itself; changing it behind Steam's back could damage it.)" \
             "(Этот список ведёт сам Steam; менять его в обход Steam небезопасно.)")"
exit "$FAILED"
