# DeckDisplay client (Steam Deck / Linux).
#
#   make                 build against the system SDL2 and FFmpeg (development)
#   make STATIC=1        link SDL2 and FFmpeg statically (release builds; point
#                        PKG_CONFIG_PATH at a prefix that only holds static libraries)
#
# Needs: a C compiler, pkg-config, SDL2 >= 2.0.18 and FFmpeg >= 5.1 (libavcodec, libavutil).

CC ?= cc
PKG_CONFIG ?= pkg-config
PKGS := sdl2 libavcodec libavutil
VERSION := $(shell cat ../VERSION 2>/dev/null || echo dev)
BUILD ?= build

ifeq ($(STATIC),1)
PKG_LIBS := $(shell $(PKG_CONFIG) --static --libs $(PKGS))
else
PKG_LIBS := $(shell $(PKG_CONFIG) --libs $(PKGS))
endif

CFLAGS ?= -O2 -g
CFLAGS += -std=gnu11 -Wall -Wextra -Wshadow -Wno-unused-parameter -Wno-missing-field-initializers
CPPFLAGS += -DDD_VERSION=\"$(VERSION)\" $(shell $(PKG_CONFIG) --cflags $(PKGS))
LDLIBS += $(PKG_LIBS) -lm -lpthread

SRC := src/main.c src/net.c src/video.c src/gfx.c src/util.c
OBJ := $(SRC:src/%.c=$(BUILD)/%.o)
BIN := $(BUILD)/deckdisplay-client

all: $(BIN)

$(BIN): $(OBJ)
	$(CC) $(LDFLAGS) -o $@ $(OBJ) $(LDLIBS)

$(BUILD)/%.o: src/%.c $(wildcard src/*.h) ../VERSION | $(BUILD)
	$(CC) $(CPPFLAGS) $(CFLAGS) -c -o $@ $<

$(BUILD):
	mkdir -p $(BUILD)

# Regenerates the embedded font atlas (needs Python 3 with Pillow and the DejaVu fonts).
font:
	python3 tools/gen_font.py

clean:
	rm -rf $(BUILD)

.PHONY: all clean font
