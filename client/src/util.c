/* DeckDisplay client - logging, time, host information and translations. */
#define _GNU_SOURCE
#include "common.h"

#include <arpa/inet.h>
#include <ctype.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

bool g_verbose = false;
int g_lang = LANG_EN;

void dd_log(const char *level, const char *fmt, ...) {
    char line[1024];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(line, sizeof(line), fmt, ap);
    va_end(ap);
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    struct tm tm;
    localtime_r(&ts.tv_sec, &tm);
    fprintf(stderr, "%02d:%02d:%02d.%03ld [%s] %s\n", tm.tm_hour, tm.tm_min, tm.tm_sec,
            ts.tv_nsec / 1000000, level, line);
    fflush(stderr);
}

uint64_t now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000ull + (uint64_t)ts.tv_nsec / 1000ull;
}

void util_hostname(char *out, size_t size) {
    if (gethostname(out, size) != 0 || out[0] == '\0') {
        snprintf(out, size, "steamdeck");
    }
    out[size - 1] = '\0';
}

static bool read_first_line(const char *path, char *out, size_t size) {
    FILE *f = fopen(path, "r");
    if (!f) {
        return false;
    }
    bool ok = fgets(out, (int)size, f) != NULL;
    fclose(f);
    if (ok) {
        out[strcspn(out, "\r\n")] = '\0';
    }
    return ok && out[0] != '\0';
}

void util_device_model(char *out, size_t size) {
    char product[64];
    if (!read_first_line("/sys/class/dmi/id/product_name", product, sizeof(product))) {
        snprintf(out, size, "Linux");
        return;
    }
    /* Valve's board names: Jupiter is the LCD Steam Deck, Galileo the OLED one. */
    if (strcmp(product, "Jupiter") == 0) {
        snprintf(out, size, "Steam Deck LCD");
    } else if (strcmp(product, "Galileo") == 0) {
        snprintf(out, size, "Steam Deck OLED");
    } else {
        snprintf(out, size, "%s", product);
    }
}

int util_local_addresses(char *out, size_t size) {
    struct ifaddrs *list = NULL;
    int count = 0;
    size_t used = 0;
    out[0] = '\0';
    if (getifaddrs(&list) != 0) {
        return 0;
    }
    for (struct ifaddrs *it = list; it; it = it->ifa_next) {
        if (!it->ifa_addr || it->ifa_addr->sa_family != AF_INET) {
            continue;
        }
        if (!(it->ifa_flags & IFF_UP) || (it->ifa_flags & IFF_LOOPBACK)) {
            continue;
        }
        char ip[INET_ADDRSTRLEN];
        struct sockaddr_in *sin = (struct sockaddr_in *)it->ifa_addr;
        if ((ntohl(sin->sin_addr.s_addr) >> 16) == 0xA9FE) {
            continue; /* 169.254.x.x: the cable link's self-assigned spare, nothing a person would type */
        }
        if (!inet_ntop(AF_INET, &sin->sin_addr, ip, sizeof(ip))) {
            continue;
        }
        int n = snprintf(out + used, size - used, "%s%s (%s)", count ? "  ·  " : "", ip, it->ifa_name);
        if (n < 0 || (size_t)n >= size - used) {
            out[used] = '\0';
            break;
        }
        used += (size_t)n;
        count++;
    }
    freeifaddrs(list);
    return count;
}

static bool file_contains(const char *path, const char *needle) {
    char text[512];
    FILE *f = fopen(path, "r");
    if (!f) {
        return false;
    }
    size_t len = fread(text, 1, sizeof(text) - 1, f);
    fclose(f);
    text[len] = '\0';
    return strstr(text, needle) != NULL;
}

void util_link_of_socket(int fd, char *kind, size_t size) {
    struct sockaddr_in local;
    socklen_t len = sizeof(local);
    snprintf(kind, size, "ethernet");
    if (getsockname(fd, (struct sockaddr *)&local, &len) != 0 || local.sin_family != AF_INET) {
        return;
    }
    uint32_t address = ntohl(local.sin_addr.s_addr);
    if ((address >> 24) == 127) {
        snprintf(kind, size, "local");
        return;
    }
    /* 10.77.77.2 and 169.254.77.2 are the addresses usb-gadget.sh gives the cable link. */
    bool cable_address = address == 0x0A4D4D02u || address == 0xA9FE4D02u;
    char name[IFNAMSIZ] = "";
    struct ifaddrs *list = NULL;
    if (getifaddrs(&list) == 0) {
        for (struct ifaddrs *it = list; it; it = it->ifa_next) {
            if (it->ifa_addr && it->ifa_addr->sa_family == AF_INET &&
                ((struct sockaddr_in *)it->ifa_addr)->sin_addr.s_addr == local.sin_addr.s_addr) {
                snprintf(name, sizeof(name), "%s", it->ifa_name);
                break;
            }
        }
        freeifaddrs(list);
    }
    char path[128];
    snprintf(path, sizeof(path), "/sys/class/net/%s/uevent", name);
    if (cable_address || (name[0] && file_contains(path, "DEVTYPE=gadget"))) {
        snprintf(kind, size, "usb");
        return;
    }
    snprintf(path, sizeof(path), "/sys/class/net/%s/wireless", name);
    if (name[0] && (access(path, F_OK) == 0 || file_contains("/proc/net/wireless", name))) {
        snprintf(kind, size, "wifi");
    }
}

void util_random_hex(char *out, size_t size) {
    static const char digits[] = "0123456789abcdef";
    unsigned char raw[32];
    size_t want = (size - 1) / 2;
    if (want > sizeof(raw)) {
        want = sizeof(raw);
    }
    FILE *f = fopen("/dev/urandom", "rb");
    size_t got = f ? fread(raw, 1, want, f) : 0;
    if (f) {
        fclose(f);
    }
    if (got != want) {
        uint64_t seed = now_us() ^ ((uint64_t)getpid() << 32);
        for (size_t i = 0; i < want; i++) {
            seed = seed * 6364136223846793005ull + 1442695040888963407ull;
            raw[i] = (unsigned char)(seed >> 56);
        }
    }
    for (size_t i = 0; i < want; i++) {
        out[i * 2] = digits[raw[i] >> 4];
        out[i * 2 + 1] = digits[raw[i] & 15];
    }
    out[want * 2] = '\0';
}

int util_usb_link_state(void) {
    const char *path = getenv("DECKDISPLAY_USB_STATE_FILE");
    FILE *f = fopen(path && path[0] ? path : "/run/deckdisplay/state", "r");
    if (!f) {
        return USB_NOT_SET_UP; /* the USB link service is not installed (or not running) */
    }
    char text[256];
    size_t len = fread(text, 1, sizeof(text) - 1, f);
    fclose(f);
    char state[32] = "";
    util_kv_get(text, len, "state", state, sizeof(state));
    if (strcmp(state, "connected") == 0) {
        return USB_CONNECTED;
    }
    if (strcmp(state, "ready") == 0) {
        return USB_READY;
    }
    if (strcmp(state, "host") == 0) {
        return USB_HOST;
    }
    if (strcmp(state, "failed") == 0) {
        return USB_FAILED;
    }
    return USB_NO_CONTROLLER;
}

bool util_kv_get(const char *text, size_t len, const char *key, char *out, size_t size) {
    size_t klen = strlen(key);
    size_t pos = 0;
    while (pos < len) {
        size_t end = pos;
        while (end < len && text[end] != '\n') {
            end++;
        }
        if (end - pos > klen && memcmp(text + pos, key, klen) == 0 && text[pos + klen] == '=') {
            size_t vlen = end - pos - klen - 1;
            if (vlen > 0 && text[end - 1] == '\r') {
                vlen--;
            }
            if (vlen >= size) {
                vlen = size - 1;
            }
            memcpy(out, text + pos + klen + 1, vlen);
            out[vlen] = '\0';
            return true;
        }
        pos = end + 1;
    }
    return false;
}

/* ---- translations ---------------------------------------------------------------- */
static const char *const strings[STR_COUNT][2] = {
    [STR_SUBTITLE] = {"Second monitor for your PC", "Второй монитор для ПК"},
    [STR_WAITING] = {"Waiting for the computer to connect…", "Ожидание подключения компьютера…"},
    [STR_HINT1] = {"Run DeckDisplay on your Windows PC.", "Запустите DeckDisplay на компьютере с Windows."},
    [STR_HINT2] = {"Keep the PC and this device on one network (Wi-Fi, LAN) or join them with a USB cable.",
                   "ПК и это устройство — в одной сети (Wi-Fi, LAN) или соединены USB-кабелем."},
    [STR_HINT3] = {"The picture appears here by itself.", "Изображение появится здесь само."},
    [STR_ADDRESS] = {"Address of this device:", "Адрес этого устройства:"},
    [STR_PORT] = {"port", "порт"},
    [STR_NO_NETWORK] = {"no network connection", "нет подключения к сети"},
    [STR_MENU_HINT] = {"Menu: Start + Select, or tap with three fingers",
                       "Меню: Start + Select или касание тремя пальцами"},
    [STR_CONNECTED_TO] = {"Connected to %s", "Подключено к %s"},
    [STR_STARTING] = {"Starting the stream…", "Запуск трансляции…"},
    [STR_NO_SIGNAL] = {"No signal from the PC…", "Нет сигнала от ПК…"},
    [STR_LOST] = {"Connection closed — waiting for the computer…", "Соединение закрыто — ожидание компьютера…"},
    [STR_MENU_TITLE] = {"Menu", "Меню"},
    [STR_MENU_RESUME] = {"Continue", "Продолжить"},
    [STR_MENU_STATS_ON] = {"Statistics: on", "Статистика: вкл"},
    [STR_MENU_STATS_OFF] = {"Statistics: off", "Статистика: выкл"},
    [STR_MENU_DISCONNECT] = {"Disconnect from the PC", "Отключиться от ПК"},
    [STR_MENU_QUIT] = {"Quit DeckDisplay", "Выйти из DeckDisplay"},
    [STR_FPS] = {"fps", "кадр/с"},
    [STR_MBIT] = {"Mbit/s", "Мбит/с"},
    [STR_LATENCY] = {"Latency", "Задержка"},
    [STR_NETWORK] = {"network", "сеть"},
    [STR_DECODE] = {"decode", "декод."},
    [STR_MS] = {"ms", "мс"},
    [STR_UNSUPPORTED] = {"Unsupported video format", "Неподдерживаемый формат видео"},
    [STR_BUFFER] = {"decoder buffer", "буфер декодера"},
    [STR_USB_NOT_SET_UP] = {"Not set up: run install.sh --usb once", "Не настроен: выполните install.sh --usb"},
    [STR_USB_NO_CONTROLLER] = {"Switch \"USB Dual-Role Device\" to DRD in the BIOS first",
                               "Сначала включите в BIOS «USB Dual-Role Device» = DRD"},
    [STR_USB_HOST] = {"The USB-C port is busy as a host right now", "Порт USB-C сейчас занят как хост"},
    [STR_USB_READY] = {"Ready — plug the cable into the PC", "Готов — подключите кабель к ПК"},
    [STR_USB_CONNECTED] = {"Connected to the PC", "Подключён к ПК"},
    [STR_USB_FAILED] = {"The system did not start the USB link (see: usb-gadget.sh status)",
                        "Система не запустила USB-связь (см. usb-gadget.sh status)"},
    [STR_CARD_CONNECT] = {"Connecting to the PC", "Подключение к ПК"},
    [STR_CARD_NETWORK] = {"Network", "Сеть"},
    [STR_CARD_USB] = {"USB cable", "USB-кабель"},
    [STR_PILL_WAITING] = {"Waiting for the PC", "Ожидание ПК"},
    [STR_PILL_CONNECTED] = {"Connected", "Подключено"},
    [STR_LINK_USB] = {"USB cable", "кабель USB"},
    [STR_LINK_WIFI] = {"Wi-Fi", "Wi-Fi"},
    [STR_LINK_ETHERNET] = {"Ethernet", "Ethernet"},
    [STR_LINK_OTHER] = {"network", "сеть"},
};

const char *tr(int id) {
    if (id < 0 || id >= STR_COUNT) {
        return "";
    }
    const char *s = strings[id][g_lang == LANG_RU ? 1 : 0];
    return s ? s : "";
}

static bool starts_with_ru(const char *s) {
    return s && tolower((unsigned char)s[0]) == 'r' && tolower((unsigned char)s[1]) == 'u';
}

/* The Steam client's own language is the best hint on SteamOS, where the system locale
 * usually stays en_US no matter which language the user picked. */
static bool steam_language_is_russian(void) {
    const char *home = getenv("HOME");
    if (!home) {
        return false;
    }
    const char *paths[] = {"%s/.steam/registry.vdf", "%s/.local/share/Steam/registry.vdf"};
    for (size_t i = 0; i < sizeof(paths) / sizeof(paths[0]); i++) {
        char path[512];
        snprintf(path, sizeof(path), paths[i], home);
        FILE *f = fopen(path, "r");
        if (!f) {
            continue;
        }
        char line[512];
        bool found = false, russian = false;
        while (!found && fgets(line, sizeof(line), f)) {
            char *key = strstr(line, "\"language\"");
            if (key) {
                found = true;
                russian = strstr(key + 10, "\"russian\"") != NULL;
            }
        }
        fclose(f);
        if (found) {
            return russian;
        }
    }
    return false;
}

int lang_detect(const char *override) {
    if (override && override[0]) {
        return starts_with_ru(override) ? LANG_RU : LANG_EN;
    }
    const char *vars[] = {"DECKDISPLAY_LANG", "LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"};
    for (size_t i = 0; i < sizeof(vars) / sizeof(vars[0]); i++) {
        const char *v = getenv(vars[i]);
        if (v && v[0]) {
            if (starts_with_ru(v)) {
                return LANG_RU;
            }
            if (i == 0) {
                return LANG_EN; /* an explicit DECKDISPLAY_LANG always wins */
            }
        }
    }
    return steam_language_is_russian() ? LANG_RU : LANG_EN;
}
