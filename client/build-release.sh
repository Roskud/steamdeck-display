#!/bin/bash
# Builds the release client for the Steam Deck.
#
# SDL2 and a minimal FFmpeg (only the H.264 decoder and VA-API) are compiled from source
# and linked in statically, so the resulting program depends only on things every SteamOS
# release has: glibc, libva, and the X11/Wayland/OpenGL libraries SDL loads at run time.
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

FFMPEG_VERSION="${FFMPEG_VERSION:-7.1.1}"
SDL_VERSION="${SDL_VERSION:-2.30.9}"

mkdir -p "$WORK" "$PREFIX"

fetch() { # url file
    if [ ! -s "$2" ]; then
        echo "downloading $1"
        curl -fL --retry 3 --retry-delay 2 -o "$2.part" "$1"
        mv "$2.part" "$2"
    fi
    echo "sha256 $(sha256sum "$2")"
}

if [ ! -f "$PREFIX/lib/libavcodec.a" ]; then
    fetch "https://ffmpeg.org/releases/ffmpeg-$FFMPEG_VERSION.tar.xz" "$WORK/ffmpeg-$FFMPEG_VERSION.tar.xz"
    rm -rf "$WORK/ffmpeg-$FFMPEG_VERSION"
    tar -C "$WORK" -xf "$WORK/ffmpeg-$FFMPEG_VERSION.tar.xz"
    (
        cd "$WORK/ffmpeg-$FFMPEG_VERSION"
        ./configure --prefix="$PREFIX" --enable-static --disable-shared --enable-pic \
            --disable-programs --disable-doc --disable-debug --disable-autodetect --disable-everything \
            --disable-avdevice --disable-avformat --disable-avfilter --disable-swscale --disable-swresample \
            --disable-network \
            --enable-decoder=h264 --enable-parser=h264 --enable-vaapi --enable-hwaccel=h264_vaapi
        # The whole point of this build: hardware decoding must really be compiled in.
        grep -q "#define CONFIG_H264_VAAPI_HWACCEL 1" config_components.h config.h 2>/dev/null \
            || { echo "FFmpeg was configured without the H.264 VA-API decoder" >&2; exit 1; }
        make -j"$JOBS"
        make install
    )
fi

if [ ! -f "$PREFIX/lib/libSDL2.a" ]; then
    fetch "https://github.com/libsdl-org/SDL/releases/download/release-$SDL_VERSION/SDL2-$SDL_VERSION.tar.gz" \
        "$WORK/SDL2-$SDL_VERSION.tar.gz"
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
if ldd "$BIN" | grep -Eq 'libSDL2|libav(codec|util)'; then
    echo "error: SDL2 or FFmpeg were linked dynamically; the release build must be self-contained" >&2
    exit 1
fi
ldd "$BIN" | grep -q 'libva\.so\.2' || { echo "error: the binary does not use libva (no hardware decoding)" >&2; exit 1; }
echo "newest glibc symbol version required: $(objdump -T "$BIN" | grep -o 'GLIBC_[0-9.]*' | sort -uV | tail -n1)"
