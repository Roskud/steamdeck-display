#!/bin/bash
# End-to-end test of the USB cable link, without a cable.
#
# The kernel's virtual USB controller (dummy_hcd) connects a USB device port straight back
# to a USB host port of the same machine. deck/usb-gadget.sh sets the device side up exactly
# as it would on a Steam Deck; the host side - the "PC" - shows up as a USB network adapter
# and is moved into its own network namespace, so traffic between the two really crosses
# the USB link. The test then checks: the adapter is enumerated, DHCP hands the PC its
# address, the two can reach each other, and the DeckDisplay host (in the PC namespace)
# finds the client by itself and streams to it over that link.
#
#   sudo env "PATH=$PATH" tests/usb_link_e2e.sh
#
# Prints SKIPPED and succeeds when the kernel has no virtual USB controller.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLIENT="${DECKDISPLAY_CLIENT:-$ROOT/client/build/deckdisplay-client}"
PYTHON="${PYTHON:-python3}"
OUT="${OUT:-$(mktemp -d)}"
GADGET_SCRIPT="$ROOT/deck/usb-gadget.sh"
NS=ddpc

skip() {
    echo "::warning::USB link test skipped: $*"
    echo "SKIPPED: $*"
    exit 0
}
fail() {
    echo "FAIL: $*" >&2
    echo "--- gadget status ---"; "$GADGET_SCRIPT" status || true
    echo "--- interfaces ---"; ip -brief addr || true
    [ -f "$OUT/client.log" ] && { echo "--- client log ---"; tail -n 40 "$OUT/client.log"; }
    [ -f "$OUT/host.log" ] && { echo "--- host log ---"; tail -n 40 "$OUT/host.log"; }
    dmesg 2>/dev/null | tail -n 25 || true
    exit 1
}
ok() { echo "ok    $*"; }

[ "$(id -u)" = "0" ] || { echo "run this as root (sudo)"; exit 1; }
[ -x "$CLIENT" ] || { echo "client not built: $CLIENT"; exit 1; }

cleanup() {
    set +e
    [ -n "${CLIENT_PID:-}" ] && kill "$CLIENT_PID" 2>/dev/null
    [ -n "${XVFB_PID:-}" ] && kill "$XVFB_PID" 2>/dev/null
    "$GADGET_SCRIPT" stop >/dev/null 2>&1
    ip netns del "$NS" 2>/dev/null
    modprobe -r dummy_hcd 2>/dev/null
}
trap cleanup EXIT

modprobe libcomposite 2>/dev/null || skip "this kernel has no USB gadget support (libcomposite)"
modprobe dummy_hcd 2>/dev/null || skip "this kernel has no virtual USB controller (dummy_hcd)"
modprobe usb_f_ncm 2>/dev/null || true
modprobe cdc_ncm 2>/dev/null || true
for _ in $(seq 20); do [ -e /sys/class/udc/dummy_udc.0 ] && break; sleep 0.1; done
[ -e /sys/class/udc/dummy_udc.0 ] || skip "the virtual USB controller did not appear"
ok "virtual USB controller: $(ls /sys/class/udc)"

host_interface() {
    local n driver
    for n in /sys/class/net/*; do
        driver="$(basename "$(readlink -f "$n/device/driver" 2>/dev/null)" 2>/dev/null)"
        case "$driver" in cdc_ncm|cdc_ether|rndis_host) basename "$n"; return 0 ;; esac
    done
    return 1
}

# One round: set the link up with the given DHCP server and check the PC end gets its address.
link_up() { # dhcp: builtin | dnsmasq
    ip netns del "$NS" 2>/dev/null || true
    "$GADGET_SCRIPT" stop >/dev/null 2>&1 || true
    DECKDISPLAY_DHCP="$1" "$GADGET_SCRIPT" start

    [ "$(cat /sys/kernel/config/usb_gadget/deckdisplay/UDC)" = "dummy_udc.0" ] || fail "the gadget is not attached to the controller"
    local deck_if pc_if lease
    deck_if="$(cat /sys/kernel/config/usb_gadget/deckdisplay/functions/*/ifname)"
    ip -4 addr show dev "$deck_if" | grep -q "inet 10.77.77.2/30" || fail "the Deck side ($deck_if) has no address"
    ok "[$1] Deck side: $deck_if 10.77.77.2/30"

    pc_if=""
    for _ in $(seq 50); do pc_if="$(host_interface)" && break; sleep 0.2; done
    [ -n "$pc_if" ] || fail "the USB host did not enumerate a network adapter"
    ok "[$1] the PC side sees a USB network adapter: $pc_if ($(basename "$(readlink -f "/sys/class/net/$pc_if/device/driver")"))"
    for _ in $(seq 25); do [ "$(cat /sys/class/udc/dummy_udc.0/state)" = configured ] && break; sleep 0.2; done
    "$GADGET_SCRIPT" status | grep -q "connected to a PC" || fail "status does not report the PC as connected"

    ip netns add "$NS"
    ip link set "$pc_if" netns "$NS"
    ip netns exec "$NS" ip link set lo up
    ip netns exec "$NS" ip link set "$pc_if" up
    lease="$(ip netns exec "$NS" "$PYTHON" "$ROOT/tests/dhcp_probe.py" "$pc_if")" || fail "the PC side got no DHCP lease ($1)"
    echo "      lease: $lease"
    case "$lease" in
        "address=10.77.77.1 netmask=255.255.255.252 router=- dns=- server=10.77.77.2"*) ;;
        *) fail "unexpected lease: $lease (wanted 10.77.77.1/30 with no router and no DNS)" ;;
    esac
    ok "[$1] DHCP gives the PC 10.77.77.1/30 and no router or DNS (its internet connection is left alone)"
    ip netns exec "$NS" ip addr add 10.77.77.1/30 dev "$pc_if"
    ip netns exec "$NS" ping -c 3 -W 2 -q 10.77.77.2 >/dev/null || fail "the PC cannot reach the Deck over the link"
    ok "[$1] the PC reaches the Deck over the USB link"
}

link_up builtin
if command -v dnsmasq >/dev/null 2>&1; then
    link_up dnsmasq
else
    echo "      (dnsmasq is not installed: only the built-in DHCP server was tested)"
fi

# ---- the real thing: the host finds the client over the link and streams to it ----------------
command -v Xvfb >/dev/null 2>&1 || skip "Xvfb is not installed (link checks above passed)"
Xvfb :91 -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &
XVFB_PID=$!
sleep 1
DISPLAY=:91 DECKDISPLAY_LANG=en "$CLIENT" --windowed=1280x800 --screenshot "$OUT/usb.bmp" --screenshot-after 60 \
    --test-timeout 90 > "$OUT/client.out" 2> "$OUT/client.log" &
CLIENT_PID=$!
sleep 1.5

# No address is given to the host: it has to discover the client through the USB adapter.
( cd "$ROOT/host" && ip netns exec "$NS" env DECKDISPLAY_CONFIG_DIR="$OUT/hostcfg" "$PYTHON" -m deckdisplay_host \
    --headless --display test --fps 30 --duration 60 --exit-when-ended > "$OUT/host.out" 2> "$OUT/host.log" ) \
    || fail "the host did not stream"
wait "$CLIENT_PID" || fail "the client exited with an error"
CLIENT_PID=""

grep -q "incoming connection from 10.77.77.1" "$OUT/client.log" || fail "the connection did not come through the USB link"
ok "the host found the client by itself and connected from 10.77.77.1 (through the USB adapter)"
grep -q '"streamed": true' "$OUT/host.out" || fail "the host reports no stream"
grep -q '"ended": "client_quit"' "$OUT/host.out" || fail "the session did not end with the client's goodbye"
rendered="$(sed -n 's/^RESULT rendered=\([0-9]*\).*/\1/p' "$OUT/client.out")"
[ "${rendered:-0}" -ge 60 ] || fail "the client rendered only ${rendered:-0} frames"
ok "the client rendered $rendered frames received over the USB link"
"$PYTHON" - "$OUT/usb.bmp" <<'PY' || fail "the picture that arrived over the link is wrong"
import struct, sys
data = open(sys.argv[1], "rb").read()
offset, = struct.unpack_from("<I", data, 10)
width, height = struct.unpack_from("<ii", data, 18)
stride = (width * 3 + 3) & ~3
def pixel(x, y):
    row = y if height < 0 else abs(height) - 1 - y
    b, g, r = data[offset + row * stride + x * 3: offset + row * stride + x * 3 + 3]
    return r, g, b
for x, want in ((100, (255, 0, 0)), (320, (0, 255, 0)), (750, (0, 0, 255))):
    got = pixel(x, 300)
    assert all(abs(a - b) <= 6 for a, b in zip(got, want)), (x, got, want)
PY
ok "the picture on the client is the one the host sent (colour bars match)"

"$GADGET_SCRIPT" stop >/dev/null
[ ! -d /sys/kernel/config/usb_gadget/deckdisplay ] || fail "stop left the gadget behind"
ok "stop removes the gadget cleanly"
echo "RESULT PASS"
