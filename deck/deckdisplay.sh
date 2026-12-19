#!/bin/bash
# Starts the DeckDisplay client. This is the file to add to Steam as a non-Steam game.
# Extra arguments are passed on to the client (try --help).

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"

# Steam launches non-Steam programs with its own runtime libraries and overlay
# hooks in the environment. The client is built against the system libraries
# and needs neither.
unset LD_LIBRARY_PATH LD_PRELOAD

# Started from Steam or a desktop icon there is no terminal: keep the messages in a log
# file. Started from a terminal they stay on the screen.
if [ ! -t 2 ]; then
    STATE="${XDG_STATE_HOME:-$HOME/.local/state}/deckdisplay"
    mkdir -p "$STATE" 2>/dev/null && exec 2>"$STATE/client.log"
fi

# Do not delay startup or interrupt an active stream. New binaries take effect next launch.
if [ -f "$DIR/update.py" ] && [ -f "$DIR/VERSION" ] && command -v python3 >/dev/null 2>&1; then
    python3 -I "$DIR/update.py" </dev/null >/dev/null &
fi

# Keep the session from being treated as idle while the picture is shown.
if command -v systemd-inhibit >/dev/null 2>&1; then
    exec systemd-inhibit --what=idle --who=DeckDisplay --why="Showing a PC screen" \
        "$DIR/deckdisplay-client" "$@"
fi
exec "$DIR/deckdisplay-client" "$@"
