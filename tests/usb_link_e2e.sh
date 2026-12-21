#!/bin/bash
# End-to-end test of the USB cable link, without a cable.
#
# A virtual cable connects a USB device port of this machine to one of its own USB host
# ports, so one kernel plays both ends: the "Deck", set up by deck/usb-gadget.sh exactly as
# on a real one (the same service loop), and the "PC", which sees a USB network adapter
# appear. Two kinds of virtual cable are supported, whichever the kernel has:
#
#   dummy_hcd   the kernel's loopback USB controller;
#   USB/IP      the gadget sits on the usbip-vudc controller, usbipd exports it and
#               "usbip attach" plugs it into the vhci-hcd host controller. This is what
#               Ubuntu's kernels ship; the tools come with linux-tools-$(uname -r).
#
# The PC's adapter is moved into its own network namespace, so traffic between the two
# really crosses the USB link. Checked, for RNDIS and for NCM, with both DHCP servers:
#   - the kernel accepts the gadget and the PC side enumerates a network adapter;
#   - the device answers the questions Windows asks to pick its driver without a prompt;
#   - DHCP hands the PC its address, asked the way Windows asks and the way others do;
#   - "status", run without root as the owner of a Deck runs it, tells what is going on;
#   - the DeckDisplay host, in the PC's namespace, finds the client on its own and streams;
#   - the link comes back by itself after the port stopped being a USB device for a while
#     (as it does when a dock was used in between) and the cable is plugged in again.
#
#   sudo env "PATH=$PATH" tests/usb_link_e2e.sh
#
# Prints SKIPPED and succeeds when the kernel offers no virtual cable.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLIENT="${DECKDISPLAY_CLIENT:-$ROOT/client/build/deckdisplay-client}"
PYTHON="${PYTHON:-python3}"
OUT="${OUT:-$(mktemp -d)}"
DHCP_BIN="${DECKDISPLAY_DHCP_BIN:-$ROOT/client/build/release/deckdisplay-dhcp}"
GADGET_SCRIPT="$OUT/usb-helper/usb-gadget.sh"
GADGET=/sys/kernel/config/usb_gadget/deckdisplay
STATE=/run/deckdisplay/state
NS=ddpc
FRAMES="${USB_E2E_FRAMES:-60}"
SUPERVISOR_PID="" USBIPD_PID="" CLIENT_PID="" XVFB_PID="" PC_IF="" PC_DRIVER="" CABLE="" UDC="" UDC_DRIVER="" TAG=""
USER_COPY=""

skip() {
    echo "::warning::USB link test skipped: $*"
    echo "SKIPPED: $*"
    exit 0
}
fail() {
    echo "FAIL: $*" >&2
    echo "--- gadget status ---"; "$GADGET_SCRIPT" status || true
    echo "--- interfaces ---"; ip -brief addr || true
    ip netns exec "$NS" ip -brief addr 2>/dev/null || true
    local log
    for log in supervisor usbipd usbip client host; do
        [ -s "$OUT/$log.log" ] && { echo "--- $log log ---"; tail -n 40 "$OUT/$log.log"; }
    done
    echo "--- kernel log ---"; dmesg 2>/dev/null | tail -n 30 || true
    exit 1
}
ok() { echo "ok    $*"; }

[ "$(id -u)" = "0" ] || { echo "run this as root (sudo)"; exit 1; }
[ -x "$CLIENT" ] || { echo "client not built: $CLIENT"; exit 1; }
[ -x "$DHCP_BIN" ] || { echo "DHCP helper not built: $DHCP_BIN"; exit 1; }
# Use the shipped relative layout, without copying generated artifacts into the source tree.
install -D -m 0755 "$ROOT/deck/usb-gadget.sh" "$GADGET_SCRIPT"
install -m 0755 "$DHCP_BIN" "$(dirname "$GADGET_SCRIPT")/deckdisplay-dhcp"

# ---- the virtual cable ---------------------------------------------------------------------

find_tool() { # usbip | usbipd
    local candidate
    for candidate in "/usr/lib/linux-tools/$(uname -r)/$1" /usr/lib/linux-tools/*/"$1" /usr/lib/linux-*tools-*/"$1" \
            "$(command -v "$1" 2>/dev/null || true)"; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done
    return 1
}

plug() {
    [ "$CABLE" = usbip ] || return 0          # dummy_hcd: the two ports are wired together for good
    "$USBIPD" --device -4 >> "$OUT/usbipd.log" 2>&1 &
    USBIPD_PID=$!
    local i
    for ((i = 0; i < 50; i++)); do
        (exec 3<> /dev/tcp/127.0.0.1/3240) 2>/dev/null && break
        sleep 0.1
    done
    for ((i = 0; i < 20; i++)); do    # right after a disconnect the controller is busy for a moment
        "$USBIP" attach --remote 127.0.0.1 --device "$UDC" >> "$OUT/usbip.log" 2>&1 && return 0
        sleep 0.3
    done
    fail "usbip attach failed"
}

unplug() {
    [ "$CABLE" = usbip ] || return 0
    local port
    for port in $("$USBIP" port 2>/dev/null | sed -n 's/^Port \([0-9]*\):.*/\1/p'); do
        "$USBIP" detach --port "$port" >> "$OUT/usbip.log" 2>&1 || true
    done
    if [ -n "$USBIPD_PID" ]; then
        kill "$USBIPD_PID" 2>/dev/null || true
        wait "$USBIPD_PID" 2>/dev/null || true
        USBIPD_PID=""
    fi
}

# The network interface the "PC" got: the one driven by a USB network class driver.
adapter() {
    local n driver
    for n in /sys/class/net/*; do
        driver="$(readlink -f "$n/device/driver" 2>/dev/null || true)"
        case "${driver##*/}" in
            cdc_ncm|cdc_ether|rndis_host) PC_IF="${n##*/}"; PC_DRIVER="${driver##*/}"; return 0 ;;
        esac
    done
    PC_IF=""
    return 1
}

# ---- the Deck side: the same loop the systemd service runs --------------------------------------

supervisor_start() { # dhcp function
    : > "$OUT/supervisor.log"
    DECKDISPLAY_DHCP="$1" DECKDISPLAY_USB_FUNCTION="$2" DECKDISPLAY_USB_INTERVAL=0.3 \
        "$GADGET_SCRIPT" run >> "$OUT/supervisor.log" 2>&1 &
    SUPERVISOR_PID=$!
}

supervisor_stop() {
    if [ -n "$SUPERVISOR_PID" ]; then
        kill "$SUPERVISOR_PID" 2>/dev/null || true
        wait "$SUPERVISOR_PID" 2>/dev/null || true
        SUPERVISOR_PID=""
    fi
    "$GADGET_SCRIPT" stop >/dev/null 2>&1 || true     # what ExecStopPost does
}

wait_state() { # regex [tries of 0.25 s]
    local i
    for ((i = 0; i < ${2:-80}; i++)); do
        grep -Eqx "state=($1)" "$STATE" 2>/dev/null && return 0
        sleep 0.25
    done
    return 1
}

# "status" the way the owner of a Deck runs it: as an ordinary user, from a copy of the
# script that is not the service's own.
status_as_user() {
    if [ -z "$USER_COPY" ]; then
        USER_COPY="$(mktemp -d)"
        cp "$GADGET_SCRIPT" "$(dirname "$GADGET_SCRIPT")/deckdisplay-dhcp" "$USER_COPY/"
        chmod -R a+rX "$USER_COPY"
    fi
    if command -v setpriv >/dev/null 2>&1; then
        setpriv --reuid=65534 --regid=65534 --clear-groups "$USER_COPY/usb-gadget.sh" status
    else
        "$USER_COPY/usb-gadget.sh" status
    fi
}

cleanup() {
    set +e
    [ -n "$USER_COPY" ] && rm -rf "$USER_COPY"
    [ -n "$CLIENT_PID" ] && kill "$CLIENT_PID" 2>/dev/null
    [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null
    ip netns del "$NS" 2>/dev/null
    unplug
    supervisor_stop
    [ "$CABLE" = dummy_hcd ] && modprobe -r dummy_hcd 2>/dev/null
    return 0
}
trap cleanup EXIT

modprobe libcomposite 2>/dev/null || skip "this kernel has no USB gadget support (libcomposite)"
if modprobe dummy_hcd 2>/dev/null; then
    CABLE=dummy_hcd UDC_DRIVER=dummy_udc
elif modprobe usbip-vudc 2>/dev/null && modprobe vhci-hcd 2>/dev/null; then
    CABLE=usbip UDC_DRIVER=usbip-vudc
    { USBIP="$(find_tool usbip)" && USBIPD="$(find_tool usbipd)" && "$USBIP" version >/dev/null 2>&1; } \
        || skip "the kernel has USB/IP but its tools are missing (install linux-tools-$(uname -r))"
else
    skip "this kernel has no virtual USB cable (neither dummy_hcd nor usbip-vudc with vhci-hcd)"
fi
modprobe -a usb_f_ncm usb_f_rndis cdc_ncm rndis_host 2>/dev/null || true
for _ in $(seq 30); do
    for entry in /sys/class/udc/*; do
        [ -e "$entry" ] && UDC="${entry##*/}"
    done
    [ -n "$UDC" ] && break
    sleep 0.1
done
[ -n "$UDC" ] || skip "the virtual USB controller did not appear"
ok "virtual cable: $CABLE (kernel $(uname -r), controller $UDC)"

# ---- the checks ----------------------------------------------------------------------------------------

# Waits for the PC side's adapter and moves it into the PC's network namespace.
pc_takes_adapter() {
    ip netns del "$NS" 2>/dev/null || true
    ip netns add "$NS"
    ip netns exec "$NS" ip link set lo up
    local i
    for ((i = 0; i < 80; i++)); do
        if adapter && ip link set "$PC_IF" netns "$NS" 2>/dev/null; then
            break
        fi
        PC_IF=""
        sleep 0.25
    done
    [ -n "$PC_IF" ] || fail "[$TAG] the USB host did not enumerate a network adapter"
    ip netns exec "$NS" ip link set "$PC_IF" up
    wait_state connected || fail "[$TAG] the Deck side does not see the PC ($(head -n 1 "$STATE" 2>/dev/null))"
}

# DHCP both ways, then real traffic.
pc_gets_address() {
    local style lease
    for style in broadcast unicast; do
        lease="$(ip netns exec "$NS" "$PYTHON" "$ROOT/tests/dhcp_probe.py" "--$style" "$PC_IF")" \
            || fail "[$TAG] the PC got no DHCP lease (asked for $style answers)"
        case "$lease" in
            "address=10.77.77.1 netmask=255.255.255.252 router=- dns=- server=10.77.77.2"*) ;;
            *) fail "[$TAG] unexpected lease: $lease (wanted 10.77.77.1/30 with no router and no DNS)" ;;
        esac
        case "$lease" in
            *" from=10.77.77.2") ;;
            *) fail "[$TAG] the DHCP answer does not come from the Deck's main address: $lease" ;;
        esac
    done
    ip netns exec "$NS" ip addr replace 10.77.77.1/30 dev "$PC_IF"
    ip netns exec "$NS" ping -c 3 -W 2 -q 10.77.77.2 >/dev/null || fail "[$TAG] the PC cannot reach the Deck over the link"
}

# One configuration from a cold start: service loop, plug, driver questions, address, traffic.
link_up() { # dhcp function-asked-for function-expected
    TAG="$3, $1 DHCP"
    supervisor_start "$1" "$2"
    wait_state ready || fail "[$TAG] the link did not become ready"
    [ "$(cat "$GADGET/UDC")" = "$UDC" ] || fail "[$TAG] the gadget is not attached to the controller"
    [ -d "$GADGET/functions/$3.usb0" ] || fail "[$TAG] the gadget does not use the $3 function"
    local deck_if status answers want
    deck_if="$(tr -d '\0' < "$(echo "$GADGET"/functions/*/ifname)")"
    case "$(ip -4 addr show dev "$deck_if")" in
        *"inet 10.77.77.2/30"*) ;;
        *) fail "[$TAG] the Deck side ($deck_if) has no address" ;;
    esac
    [ "$(cat "/proc/sys/net/ipv6/conf/$deck_if/disable_ipv6")" = 1 ] || fail "[$TAG] the Deck side still speaks IPv6 on the link"
    plug
    pc_takes_adapter
    status="$("$GADGET_SCRIPT" status)"
    case "$status" in *"connected to a PC"*) ;; *) fail "[$TAG] status does not report the PC as connected" ;; esac
    ok "[$TAG] the PC enumerates a USB network adapter ($PC_IF, driver $PC_DRIVER) and the Deck ($deck_if) sees the PC"

    answers="$("$PYTHON" "$ROOT/tests/usb_windows_probe.py")" || fail "[$TAG] the device does not answer the driver questions"
    case "$3" in
        rndis) want="id=1d6b:0104 device=ef/02/01 function=e0/01/03 interface=02/02/ff os_string=MSFT100 vendor_code=0xcd compatible=RNDIS sub_compatible=5162001" ;;
        *) want="id=1d6b:0103 device=ef/02/01 function=02/0d/00 interface=02/0d/00 os_string=MSFT100 vendor_code=0xcd compatible=WINNCM sub_compatible=-" ;;
    esac
    [ "$answers" = "$want" ] || fail "[$TAG] Windows would not recognise the adapter: got '$answers', wanted '$want'"
    ok "[$TAG] the device tells Windows which driver to use: ${answers#* device=* }"

    pc_gets_address
    ok "[$TAG] DHCP gives the PC 10.77.77.1/30 with no router or DNS, and the two reach each other"

    status="$(status_as_user)" || fail "[$TAG] status does not work for an ordinary user"
    case "$status" in
        *"DHCP      : running"*"gives the PC 10.77.77.1 - taken by "*) ;;
        *) fail "[$TAG] status, run by an ordinary user, does not show the DHCP server and who took the address:
$status" ;;
    esac
    case "$status" in
        *"PC        : talking to the Deck from 10.77.77.1"*) ;;
        *) fail "[$TAG] status does not show where the PC talks from:
$status" ;;
    esac
    ok "[$TAG] status, run without root, shows the DHCP server, who took the address and that the PC is talking"
}

# Read through EOF. With pipefail, grep -q can close the pipe early and
# turn a successful match into a dmesg SIGPIPE on a long kernel log.
last_start_failure() {
    dmesg | awk -v controller="$UDC:" '
        index($0, controller) && /failed to start deckdisplay:/ { last = $0 }
        END { print last }
    '
}

# The port stops being a USB device and becomes one again - what happens on a Steam Deck
# when a dock or a USB stick was used in between - and the cable is plugged in again.
#
# Linux 7.0 has a bug that the virtual controllers of this test run into: a controller that
# returns in the same piece of memory as an earlier one accepts no network gadget at all
# ("failed to start ...: -2" in the kernel log), because the kernel still keeps a stale
# record of the old one. The service has to sit that out without making things worse - it
# reports "failed" and waits - and the test lets the controller return a few more times.
port_comes_back() {
    local attempt i previous latest
    ip netns del "$NS" 2>/dev/null || true
    unplug
    for attempt in 1 2 3 4 5 6; do
        echo "$UDC" > "/sys/bus/platform/drivers/$UDC_DRIVER/unbind"
        wait_state "host|no-controller" || fail "[$TAG] the service did not notice that the controller went away"
        for ((i = 0; i < 40; i++)); do      # discarded on the service's next pass
            [ -d "$GADGET" ] || break
            sleep 0.25
        done
        [ ! -d "$GADGET" ] || fail "[$TAG] the gadget was kept although its controller is gone"
        previous="$(last_start_failure)"
        echo "$UDC" > "/sys/bus/platform/drivers/$UDC_DRIVER/bind"
        if wait_state ready 40; then
            plug
            pc_takes_adapter
            pc_gets_address
            ok "[$TAG] after the port changed role and back, the link and DHCP recover by themselves"
            return 0
        fi
        grep -qx "state=failed" "$STATE" || fail "[$TAG] the link did not come back when the controller returned"
        latest="$(last_start_failure)"
        # Only a fresh -2 for this controller justifies a retry, never a
        # stale message from another attempt or a different error like -22.
        if [[ "$latest" == "$previous" || "$latest" != *"failed to start deckdisplay: -2" ]]; then
            fail "[$TAG] the kernel refused the gadget for an unknown reason ($latest)"
        fi
        echo "      (the kernel accepts no gadget on the controller that returned - its known bug; letting it return again, $attempt of 6)"
    done
    fail "[$TAG] the virtual controller still refuses the gadget after six attempts. USB recovery was not verified."
}

link_down() {
    ip netns del "$NS" 2>/dev/null || true
    unplug
    supervisor_stop
    [ ! -d "$GADGET" ] || fail "[$TAG] stopping left the gadget behind"
}

# NCM, the optional kind of adapter.
link_up builtin ncm ncm
link_down

if command -v dnsmasq >/dev/null 2>&1; then
    link_up dnsmasq rndis rndis
    link_down
else
    echo "      (dnsmasq is not installed: only the built-in DHCP server is tested)"
fi

# What a fresh install does: nothing chosen, which must mean RNDIS.
link_up builtin auto rndis

# ---- the real thing: the host finds the client over the link and streams to it ----------------
command -v Xvfb >/dev/null 2>&1 || skip "Xvfb is not installed (the link checks above passed)"
Xvfb :91 -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &
XVFB_PID=$!
sleep 1
DISPLAY=:91 DECKDISPLAY_LANG=en "$CLIENT" --windowed=1280x800 --screenshot "$OUT/usb.bmp" --screenshot-after "$FRAMES" \
    --test-timeout 150 > "$OUT/client.out" 2> "$OUT/client.log" &
CLIENT_PID=$!
sleep 1.5

# No address is given to the host: it has to discover the client through the USB adapter.
( cd "$ROOT/host" && ip netns exec "$NS" env DECKDISPLAY_CONFIG_DIR="$OUT/hostcfg" "$PYTHON" -m deckdisplay_host \
    --headless --display test --fps 30 --duration 120 --exit-when-ended > "$OUT/host.out" 2> "$OUT/host.log" ) \
    || fail "the host did not stream"
wait "$CLIENT_PID" || fail "the client exited with an error"
CLIENT_PID=""

grep -q "incoming connection from 10.77.77.1" "$OUT/client.log" || fail "the connection did not come through the USB link"
ok "the host found the client by itself and connected from 10.77.77.1 (through the USB adapter)"
grep -q '"streamed": true' "$OUT/host.out" || fail "the host reports no stream"
grep -q '"link": "usb"' "$OUT/host.out" || fail "the client did not tell the host that this is the USB cable"
grep -q 'picture from .* over usb' "$OUT/client.log" || fail "the client does not know it is on the USB cable"
ok "both sides know the connection is the USB cable (shown on the PC and on the Deck)"
grep -q '"ended": "client_quit"' "$OUT/host.out" || fail "the session did not end with the client's goodbye"
rendered="$(sed -n 's/^RESULT rendered=\([0-9]*\).*/\1/p' "$OUT/client.out")"
[ "${rendered:-0}" -ge "$FRAMES" ] || fail "the client rendered only ${rendered:-0} frames"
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

port_comes_back

link_down
ok "stopping the service removes the gadget cleanly"
echo "RESULT PASS"
