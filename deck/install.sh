#!/bin/bash
# Installs DeckDisplay on a Steam Deck (or another Linux PC). No root needed:
# everything goes into your home directory, so SteamOS updates do not remove it.
#
#   From the unpacked release:   ./install.sh
#   Straight from the internet:  curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash
set -euo pipefail

REPO="Roskud/steamdeck-display"
ARCHIVE="DeckDisplay-SteamDeck.tar.gz"
PREFIX="${DECKDISPLAY_PREFIX:-$HOME/.local/share/deckdisplay}"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

say() { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m  %s\n' "$*" >&2; }
die() { printf '\033[1;31mxx\033[0m  %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" = "0" ]; then
    die "Run this as your normal user (deck), not with sudo."
fi
[ "$(uname -m)" = "x86_64" ] || die "DeckDisplay is built for x86_64, this machine is $(uname -m)."

# Where this script lives; empty or wrong when it is piped into bash, which is fine.
SRC=""
if here="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd)"; then
    SRC="$here"
fi
TMP=""
cleanup() { [ -n "$TMP" ] && rm -rf "$TMP"; return 0; }
trap cleanup EXIT

if [ -z "$SRC" ] || [ ! -f "$SRC/deckdisplay-client" ]; then
    command -v curl >/dev/null 2>&1 || die "curl is needed to download DeckDisplay."
    TMP="$(mktemp -d)"
    say "Downloading the latest DeckDisplay release..."
    curl -fL --progress-bar -o "$TMP/$ARCHIVE" "https://github.com/$REPO/releases/latest/download/$ARCHIVE" \
        || die "Download failed. Check the internet connection, or download $ARCHIVE by hand from https://github.com/$REPO/releases"
    tar -xzf "$TMP/$ARCHIVE" -C "$TMP"
    SRC="$TMP/DeckDisplay-SteamDeck"
    [ -f "$SRC/deckdisplay-client" ] || die "The downloaded archive does not contain the client."
fi

say "Installing into $PREFIX"
# Stop a running copy so its executable can be replaced.
pkill -f '^(.*/)?deckdisplay-client( |$)' 2>/dev/null || true
mkdir -p "$PREFIX" "$APPS"
for f in deckdisplay-client deckdisplay.sh uninstall.sh usb-gadget.sh dhcp-mini.py icon.png VERSION LICENSE THIRD-PARTY-NOTICES.txt; do
    [ -f "$SRC/$f" ] && install -m 0644 "$SRC/$f" "$PREFIX/$f"
done
chmod 0755 "$PREFIX/deckdisplay-client" "$PREFIX/deckdisplay.sh" "$PREFIX/uninstall.sh" "$PREFIX/usb-gadget.sh"

if ! "$PREFIX/deckdisplay-client" --version >/dev/null 2>&1; then
    warn "The client does not start on this system:"
    "$PREFIX/deckdisplay-client" --version || true
    die "Installation stopped. Please report this at https://github.com/$REPO/issues"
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
    say "Adding DeckDisplay to your Steam library..."
    if steamos-add-to-steam "$DESKTOP_FILE" >/dev/null 2>&1; then
        ADDED=1
    fi
fi

echo
say "DeckDisplay $VERSION is installed."
if [ "$ADDED" = "1" ]; then
    echo "    It was added to Steam: look for \"DeckDisplay\" under Library > Non-Steam."
    echo "    (Not there? Steam > Games > Add a Non-Steam Game to My Library > DeckDisplay.)"
else
    echo "    To start it from Gaming Mode, add it to Steam once (in Desktop Mode):"
    echo "    Steam > Games > Add a Non-Steam Game to My Library > DeckDisplay."
fi
echo "    You can also start it from the DeckDisplay icon on the desktop."
echo
echo "    On the PC, run DeckDisplay.exe - the two find each other on the network."
echo "    Optional direct USB cable link:  sudo $PREFIX/usb-gadget.sh install"
echo "    To remove everything:            $PREFIX/uninstall.sh"
