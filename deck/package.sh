#!/bin/bash
# Assembles the Steam Deck release archive.
#
#   deck/package.sh <path to deckdisplay-client> <output directory>
#
# Writes DeckDisplay-SteamDeck.tar.gz (one folder with the client and its scripts) and a
# copy of install.sh, which can also be run on its own to download and install the archive.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
CLIENT="${1:?usage: package.sh <deckdisplay-client> <output directory>}"
OUT="${2:?usage: package.sh <deckdisplay-client> <output directory>}"
[ -x "$CLIENT" ] || { echo "not an executable: $CLIENT" >&2; exit 1; }

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
PKG="$STAGE/DeckDisplay-SteamDeck"
mkdir -p "$PKG" "$OUT"

HELPERS="$(dirname "$CLIENT")"
install -m 0755 "$CLIENT" "$PKG/deckdisplay-client"
install -m 0755 "$HELPERS/deckdisplay-maintenance" "$HELPERS/deckdisplay-dhcp" "$PKG/"
install -m 0755 "$HERE/deckdisplay.sh" "$HERE/install.sh" "$HERE/uninstall.sh" "$HERE/usb-gadget.sh" "$PKG/"
install -m 0644 "$HERE/THIRD-PARTY-NOTICES.txt" "$HERE/README.txt" "$PKG/"
install -m 0644 "$ROOT/VERSION" "$ROOT/LICENSE" "$PKG/"
install -m 0644 "$ROOT/host/deckdisplay_host/assets/icon.png" "$PKG/icon.png"
cat "$ROOT/client/third_party/Inter-LICENSE.txt" >> "$PKG/THIRD-PARTY-NOTICES.txt"
printf '\n--------------------------------------------------------------------------------------\n\n' >> "$PKG/THIRD-PARTY-NOTICES.txt"
cat "$ROOT/client/third_party/DejaVu-LICENSE.txt" >> "$PKG/THIRD-PARTY-NOTICES.txt"

# Reproducible, root-owned archive whatever user builds it.
tar -C "$STAGE" --owner=0 --group=0 --numeric-owner -czf "$OUT/DeckDisplay-SteamDeck.tar.gz" DeckDisplay-SteamDeck
install -m 0755 "$HERE/install.sh" "$OUT/install.sh"
echo "wrote $OUT/DeckDisplay-SteamDeck.tar.gz ($(du -h "$OUT/DeckDisplay-SteamDeck.tar.gz" | cut -f1))"
tar -tzvf "$OUT/DeckDisplay-SteamDeck.tar.gz"
