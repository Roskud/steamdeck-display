#!/bin/bash
# Removes DeckDisplay from this Steam Deck.
set -u

PREFIX="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"

if [ ! -f "$PREFIX/deckdisplay-client" ]; then
    echo "This does not look like a DeckDisplay installation: $PREFIX" >&2
    exit 1
fi

pkill -f '^(.*/)?deckdisplay-client( |$)' 2>/dev/null

if [ -f /etc/systemd/system/deckdisplay-usb.service ] || [ -d /etc/deckdisplay ]; then
    echo "The USB link service is installed; removing it needs your password."
    sudo "$PREFIX/usb-gadget.sh" uninstall || echo "Could not remove it. Later run: sudo /etc/deckdisplay/usb-gadget.sh uninstall"
fi

rm -f "$APPS/deckdisplay.desktop" "$DESKTOP_DIR/DeckDisplay.desktop"
rm -rf "${XDG_STATE_HOME:-$HOME/.local/state}/deckdisplay"
rm -rf "$PREFIX"

echo "DeckDisplay was removed."
echo "If it is still listed in your Steam library, remove the shortcut there:"
echo "select it > Manage (gear) > Remove non-Steam game from your library."
