#!/bin/bash
# Builds the release client for the Steam Deck.
#
# SDL2 and OpenH264 are compiled from source
# and linked in statically, so the resulting program depends only on things every SteamOS
# release has: glibc, and the X11/Wayland/OpenGL libraries SDL loads at run time.
# Build on an older distribution (CI uses Ubuntu 22.04) so that the glibc requirement
# stays below what SteamOS ships.
#
# Needs (Debian/Ubuntu names): build-essential nasm pkg-config cmake curl xz-utils
#   libva-dev libdrm-dev libx11-dev libxext-dev libxcursor-dev libxi-dev libxrandr-dev
#   libxfixes-dev libxss-dev libxkbcommon-dev libwayland-dev wayland-protocols
#   libegl1-mesa-dev libgles2-mesa-dev libgl1-mesa-dev libudev-dev libdbus-1-dev libdecor-0-dev
#
# Output: client/build/release/deckdisplay-client
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="${WORK:-$HERE/build/deps}"
PREFIX="$WORK/prefix"
JOBS="$(nproc)"

SDL_VERSION="${SDL_VERSION:-2.30.9}"
SDL_SHA256="${SDL_SHA256-24b574f71c87a763f50704bbb630cbe38298d544a1f890f099a4696b1d6beba4}"

mkdir -p "$WORK" "$PREFIX"

fetch() { # url file [sha256]
    if [ ! -s "$2" ]; then
        echo "downloading $1"
        curl -fL --retry 3 --retry-delay 2 -o "$2.part" "$1"
        mv "$2.part" "$2"
    fi
    local actual
    actual="$(sha256sum "$2" | cut -d' ' -f1)"
    echo "sha256 $actual  $(basename "$2")"
    if [ -n "${3:-}" ] && [ "$actual" != "$3" ]; then
        echo "error: $(basename "$2") does not have the expected checksum $3" >&2
        exit 1
    fi
}

if [ ! -f "$PREFIX/lib/libopenh264.a" ]; then
    fetch "https://codeload.github.com/cisco/openh264/tar.gz/refs/tags/v2.7.0" "$WORK/openh264.tar.gz" 5178775c8b440073e70920e97d195efff721c0e56d0a78cc82c919e95d54924d
    tar -C "$WORK" -xf "$WORK/openh264.tar.gz"
    make -C "$WORK/openh264-2.7.0" -j"$JOBS" PREFIX="$PREFIX" install-static
fi

if [ "${OPENH264_ONLY:-0}" = 1 ]; then exit 0; fi

if [ ! -f "$PREFIX/lib/libSDL2.a" ]; then
    fetch "https://github.com/libsdl-org/SDL/releases/download/release-$SDL_VERSION/SDL2-$SDL_VERSION.tar.gz" \
        "$WORK/SDL2-$SDL_VERSION.tar.gz" "$SDL_SHA256"
    rm -rf "$WORK/SDL2-$SDL_VERSION" "$WORK/sdl-build"
    tar -C "$WORK" -xf "$WORK/SDL2-$SDL_VERSION.tar.gz"
    cmake -S "$WORK/SDL2-$SDL_VERSION" -B "$WORK/sdl-build" -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX="$PREFIX" -DCMAKE_INSTALL_LIBDIR=lib \
        -DSDL_SHARED=OFF -DSDL_STATIC=ON -DSDL_STATIC_PIC=ON -DSDL_TEST=OFF \
        -DSDL_AUDIO=OFF -DSDL_HAPTIC=OFF -DSDL_SENSOR=OFF \
        -DSDL_X11=ON -DSDL_X11_SHARED=ON -DSDL_WAYLAND=ON -DSDL_WAYLAND_SHARED=ON \
        -DSDL_OPENGL=ON -DSDL_OPENGLES=ON -DSDL_VULKAN=OFF -DSDL_KMSDRM=OFF -DSDL_RPI=OFF -DSDL_VIVANTE=OFF
    cmake --build "$WORK/sdl-build" -j"$JOBS"
    cmake --install "$WORK/sdl-build"
fi

# The freshly built static libraries come first; libva and friends still come from the system.
export PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig"
make -C "$HERE" STATIC=1 BUILD=build/release CFLAGS="-O2" clean
make -C "$HERE" STATIC=1 BUILD=build/release CFLAGS="-O2" -j"$JOBS"

BIN="$HERE/build/release/deckdisplay-client"
strip "$BIN"

echo
echo "built $BIN ($(du -h "$BIN" | cut -f1)), version $("$BIN" --version)"
echo "shared libraries it needs:"
ldd "$BIN" | sed 's/^/  /'
if ldd "$BIN" | grep -Eq 'libSDL2|libopenh264|libav(codec|util)'; then
    echo "error: Media libraries were linked dynamically; the release build must be self-contained" >&2
    exit 1
fi
echo "newest glibc symbol version required: $(objdump -T "$BIN" | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -n1)"
