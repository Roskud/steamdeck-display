#!/bin/bash
# DeckDisplay over a USB cable.
#
# Makes the Steam Deck show up on the PC as a USB network adapter, so one cable between
# the PC and the Deck's USB-C port carries the picture - no Wi-Fi or router involved.
#
# Needs:
#   * BIOS: "USB Dual-Role Device" set to DRD (power the Deck off, hold Volume+ and
#     press Power, then Setup Utility > Advanced > USB Configuration).
#   * Root: set a password once with "passwd" in Konsole, then use sudo.
#
#   sudo ./usb-gadget.sh install     turn the USB link on, now and after every boot
#   sudo ./usb-gadget.sh uninstall   turn it off and remove it
#        ./usb-gadget.sh status      show what state the link is in
#
# For testing by hand: "sudo ./usb-gadget.sh start" sets the link up once, "stop" removes
# it, "run" is the service loop that "install" starts.
set -u

# Test hook: every kernel and system path is looked up below this prefix (empty normally).
ROOT="${DECKDISPLAY_SYSROOT:-}"
GADGET="$ROOT/sys/kernel/config/usb_gadget/deckdisplay"
UDC_CLASS="$ROOT/sys/class/udc"
ROLE_CLASS="$ROOT/sys/class/usb_role"
DEBUG_USB="$ROOT/sys/kernel/debug/usb"
PLATFORM="$ROOT/sys/bus/platform/devices"
ETC="$ROOT/etc/deckdisplay"
UNIT="$ROOT/etc/systemd/system/deckdisplay-usb.service"
RUN="$ROOT/run/deckdisplay"

DECK_IP=10.77.77.2
PC_IP=10.77.77.1
PREFIX_LEN=30
NETMASK=255.255.255.252
DHCP="${DECKDISPLAY_DHCP:-auto}"          # auto | dnsmasq | builtin | none
FUNCTION="${DECKDISPLAY_USB_FUNCTION:-auto}"  # auto | ncm | rndis
SELF="$(readlink -f "${BASH_SOURCE[0]}")"
SELF_DIR="$(dirname "$SELF")"

say() { echo "[deckdisplay-usb] $*"; }
die() { echo "[deckdisplay-usb] error: $*" >&2; exit 1; }

need_root() {
    [ -n "$ROOT" ] || [ "$(id -u)" = "0" ] || die "this needs root: sudo $SELF $*"
}

# ---- what state is the port in --------------------------------------------------------

first_udc() {
    local entry
    for entry in "$UDC_CLASS"/*; do
        [ -e "$entry" ] && { basename "$entry"; return 0; }
    done
    return 1
}

wait_udc() { # tries (of 0.2 s)
    local i
    for ((i = 0; i < ${1:-15}; i++)); do
        first_udc >/dev/null && return 0
        sleep 0.2
    done
    return 1
}

# The dual-role controller is only present when the BIOS setting is DRD.
have_controller() {
    local entry
    first_udc >/dev/null && return 0
    for entry in "$PLATFORM"/dwc3.* "$ROLE_CLASS"/*; do
        [ -e "$entry" ] && return 0
    done
    return 1
}

# True while something (a dock, a USB stick) is plugged in and the port serves it as host.
host_port_in_use() {
    local dev
    for dev in "$PLATFORM"/dwc3.*/xhci-hcd.*/usb*/[0-9]*-[0-9]*; do
        [ -e "$dev" ] && return 0
    done
    return 1
}

client_running() {
    pgrep -f '(^|/)deckdisplay-client( |$)' >/dev/null 2>&1
}

interface_name() {
    local f name
    for f in "$GADGET"/functions/*/ifname; do
        if [ -r "$f" ]; then
            name="$(cat "$f")"
            case "$name" in *%*|"") ;; *) echo "$name"; return 0 ;; esac
        fi
    done
    return 1
}

gadget_bound() {
    [ -d "$GADGET" ] && [ -n "$(cat "$GADGET/UDC" 2>/dev/null)" ]
}

udc_state() {
    local udc
    udc="$(first_udc)" || return 1
    cat "$UDC_CLASS/$udc/state" 2>/dev/null || echo unknown
}

# ---- role of the USB-C port --------------------------------------------------------------
# SteamOS normally switches the port between host and device by itself. These two are for
# kernels that leave it in host mode: the role is forced only while the DeckDisplay client
# is running and nothing is plugged in, and given back afterwards.

force_device_role() {
    local f
    mkdir -p "$RUN"
    : > "$RUN/forced"
    for f in "$ROLE_CLASS"/*/role; do
        [ -w "$f" ] || continue
        echo "role $f $(cat "$f" 2>/dev/null)" >> "$RUN/forced"
        echo device > "$f" 2>/dev/null
    done
    wait_udc 15 && return 0
    if [ -z "$ROOT" ] && ! mountpoint -q /sys/kernel/debug; then
        mount -t debugfs none /sys/kernel/debug 2>/dev/null
    fi
    for f in "$DEBUG_USB"/*/mode; do
        [ -w "$f" ] || continue
        echo "mode $f $(cat "$f" 2>/dev/null)" >> "$RUN/forced"
        echo device > "$f" 2>/dev/null
    done
    wait_udc 15
}

release_role() {
    [ -s "$RUN/forced" ] || { rm -f "$RUN/forced"; return 0; }
    local kind file previous
    while read -r kind file previous; do
        case "$kind" in
            role) echo "${previous:-none}" > "$file" 2>/dev/null ;;
            mode) echo "${previous:-otg}" > "$file" 2>/dev/null ;;
        esac
    done < "$RUN/forced"
    rm -f "$RUN/forced"
}

# ---- the gadget ------------------------------------------------------------------------------

prepare_kernel() {
    [ -n "$ROOT" ] && return 0
    modprobe libcomposite 2>/dev/null
    if ! mountpoint -q /sys/kernel/config; then
        mount -t configfs none /sys/kernel/config 2>/dev/null
    fi
    [ -d /sys/kernel/config/usb_gadget ] || die "this kernel has no USB gadget support (libcomposite)"
}

create_gadget() {
    [ -d "$GADGET/configs/c.1" ] && return 0
    mkdir -p "$GADGET" || die "cannot create the gadget"
    cd "$GADGET" || die "cannot enter $GADGET"
    mkdir -p functions configs strings os_desc 2>/dev/null   # the kernel has made these already
    echo 0x1d6b > idVendor          # Linux Foundation
    echo 0x0104 > idProduct         # multifunction composite gadget
    echo 0x0200 > bcdDevice
    echo 0xEF > bDeviceClass        # interface association: what Windows expects
    echo 0x02 > bDeviceSubClass
    echo 0x01 > bDeviceProtocol

    local id
    id="$(md5sum "$ROOT/etc/machine-id" 2>/dev/null | cut -c1-12)"
    [ ${#id} -eq 12 ] || id=0123456789ab
    mkdir -p strings/0x409
    echo "$id" > strings/0x409/serialnumber
    echo "DeckDisplay" > strings/0x409/manufacturer
    echo "Steam Deck USB link" > strings/0x409/product
    mkdir -p configs/c.1/strings/0x409
    echo "USB network" > configs/c.1/strings/0x409/configuration
    echo 250 > configs/c.1/MaxPower

    # NCM is the modern, fast choice with a built-in driver in Windows 11 and in Windows 10
    # since version 2004. RNDIS works with every Windows but is slower.
    local func="" compatible="" subcompatible=""
    if [ "$FUNCTION" != rndis ] && mkdir functions/ncm.usb0 2>/dev/null; then
        func=ncm.usb0; compatible=WINNCM
    elif [ "$FUNCTION" != ncm ] && mkdir functions/rndis.usb0 2>/dev/null; then
        func=rndis.usb0; compatible=RNDIS; subcompatible=5162001
    else
        cd /
        remove_gadget
        die "this kernel does not offer the USB network function (wanted: $FUNCTION)"
    fi

    # Fixed addresses derived from the machine id: the PC recognises the same adapter every time.
    echo "02:${id:0:2}:${id:2:2}:${id:4:2}:${id:6:2}:01" > "functions/$func/host_addr"
    echo "02:${id:0:2}:${id:2:2}:${id:4:2}:${id:6:2}:02" > "functions/$func/dev_addr"

    # Microsoft OS descriptors make Windows load its own driver without asking.
    echo 1 > os_desc/use
    echo 0xcd > os_desc/b_vendor_code
    echo MSFT100 > os_desc/qw_sign
    local desc
    for desc in "functions/$func"/os_desc/interface.*; do
        [ -d "$desc" ] || continue
        echo "$compatible" > "$desc/compatible_id"
        [ -n "$subcompatible" ] && echo "$subcompatible" > "$desc/sub_compatible_id"
    done
    ln -s "functions/$func" configs/c.1/
    ln -s configs/c.1 os_desc/
    cd /
}

remove_gadget() {
    [ -d "$GADGET" ] || return 0
    echo "" > "$GADGET/UDC" 2>/dev/null
    sleep 0.3
    rm -f "$GADGET/os_desc/c.1" 2>/dev/null
    find "$GADGET/configs/c.1" -maxdepth 1 -type l -delete 2>/dev/null
    rmdir "$GADGET/configs/c.1/strings/0x409" "$GADGET/configs/c.1" 2>/dev/null
    rmdir "$GADGET"/functions/* 2>/dev/null
    rmdir "$GADGET/strings/0x409" 2>/dev/null
    rmdir "$GADGET" 2>/dev/null
    return 0
}

bind_gadget() {
    local udc
    udc="$(first_udc)" || return 1
    [ "$(cat "$GADGET/UDC" 2>/dev/null)" = "$udc" ] && return 0
    echo "$udc" > "$GADGET/UDC" 2>/dev/null
}

# ---- network -------------------------------------------------------------------------------------

network_up() {
    local ifname
    ifname="$(interface_name)" || return 1
    if ! ip -4 addr show dev "$ifname" 2>/dev/null | grep -q "inet $DECK_IP/"; then
        if command -v nmcli >/dev/null 2>&1; then
            nmcli device set "$ifname" managed no >/dev/null 2>&1   # keep NetworkManager off this link
        fi
        ip link set "$ifname" up || return 1
        ip addr replace "$DECK_IP/$PREFIX_LEN" dev "$ifname" || return 1
    fi
    start_dhcp "$ifname"
}

dhcp_alive() {
    local pidfile
    for pidfile in "$RUN/dnsmasq.pid" "$RUN/dhcp.pid"; do
        [ -r "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null && return 0
    done
    return 1
}

# Hands the PC its address. No router and no DNS are offered, so the PC keeps using its
# normal internet connection.
start_dhcp() { # interface
    [ "$DHCP" = none ] && return 0
    dhcp_alive && return 0
    mkdir -p "$RUN"
    if [ "$DHCP" != builtin ] && command -v dnsmasq >/dev/null 2>&1 && dnsmasq --conf-file=/dev/null --port=0 \
            --interface="$1" --bind-interfaces --dhcp-range="$PC_IP,$PC_IP,$NETMASK,12h" --dhcp-option=3 \
            --dhcp-option=6 --dhcp-authoritative --dhcp-leasefile="$RUN/dnsmasq.leases" \
            --pid-file="$RUN/dnsmasq.pid" 2>/dev/null; then
        return 0
    fi
    if [ "$DHCP" != dnsmasq ] && command -v python3 >/dev/null 2>&1 && [ -r "$SELF_DIR/dhcp-mini.py" ]; then
        python3 "$SELF_DIR/dhcp-mini.py" "$1" "$DECK_IP" "$PC_IP" "$NETMASK" >/dev/null 2>&1 &
        echo $! > "$RUN/dhcp.pid"
        return 0
    fi
    return 1
}

stop_dhcp() {
    local pidfile
    for pidfile in "$RUN/dnsmasq.pid" "$RUN/dhcp.pid"; do
        if [ -r "$pidfile" ]; then
            kill "$(cat "$pidfile")" 2>/dev/null
            rm -f "$pidfile"
        fi
    done
}

# One word describing the link, for "status" and for the client's waiting screen:
#   no-controller  the port cannot be a USB device (BIOS setting is not DRD)
#   host           the port is acting as a USB host right now (or waiting to be switched)
#   ready          set up, waiting for a PC at the other end of the cable
#   connected      a PC is attached and has configured the adapter
link_state() {
    if ! have_controller; then
        echo no-controller
    elif ! first_udc >/dev/null || ! gadget_bound; then
        echo host
    elif [ "$(udc_state)" = configured ]; then
        echo connected
    else
        echo ready
    fi
}

write_state() {
    local state
    state="$(link_state)"
    if [ "$state" != "${LAST_STATE:-}" ]; then
        LAST_STATE="$state"
        printf 'state=%s\naddress=%s\n' "$state" "$DECK_IP" > "$RUN/state.tmp" && mv "$RUN/state.tmp" "$RUN/state"
        say "$state"
    fi
}

# One pass of the service loop: bring the link up whenever the port can be a USB device.
step() {
    if first_udc >/dev/null; then
        bind_gadget && network_up
    elif client_running && ! host_port_in_use && [ ! -e "$RUN/forced" ] && have_controller; then
        # DeckDisplay is on screen, nothing is plugged in, yet the port sits in host mode.
        say "asking the USB-C port to act as a device"
        if force_device_role; then
            bind_gadget && network_up
        else
            release_role
            : > "$RUN/forced"   # do not retry every second; cleared when the client exits
        fi
    fi
    if [ -e "$RUN/forced" ] && ! client_running; then
        say "giving the USB-C port back"
        release_role
    fi
    write_state
}

# ---- commands ---------------------------------------------------------------------------------------

start() {
    need_root start
    prepare_kernel
    mkdir -p "$RUN"
    create_gadget
    step
}

stop() {
    release_role
    stop_dhcp
    remove_gadget
    rm -f "$RUN/state"
}

run() {
    need_root run
    prepare_kernel
    mkdir -p "$RUN"
    create_gadget
    trap 'exit 0' TERM INT
    while true; do
        step
        sleep "${DECKDISPLAY_USB_INTERVAL:-1}"
    done
}

status() {
    local udc ifname state
    state="$(link_state)"
    case "$state" in
        no-controller)
            echo "USB link : not possible yet - the USB-C port is host-only."
            echo "           Enable it in the BIOS: power off, hold Volume+ and press Power, then"
            echo "           Setup Utility > Advanced > USB Configuration > USB Dual-Role Device = DRD." ;;
        host) echo "USB link : waiting - the USB-C port is acting as a USB host right now" ;;
        ready) echo "USB link : ready - plug the cable into the PC" ;;
        connected) echo "USB link : connected to a PC" ;;
    esac
    if udc="$(first_udc)"; then
        echo "Controller: $udc ($(udc_state))"
    fi
    if ifname="$(interface_name)"; then
        echo "Interface : $ifname  $(ip -4 -brief addr show dev "$ifname" 2>/dev/null | awk '{print $2, $3}')"
        echo "PC address: $PC_IP (handed out by $(dhcp_alive && echo "the DHCP server here" || echo "nobody - DHCP is not running"))"
    fi
    if [ -f "$UNIT" ]; then
        echo "Service   : $(systemctl is-active deckdisplay-usb.service 2>/dev/null), $(systemctl is-enabled deckdisplay-usb.service 2>/dev/null) at boot"
    else
        echo "Service   : not installed (sudo $SELF install)"
    fi
}

install_service() {
    need_root install
    mkdir -p "$ETC" "$(dirname "$UNIT")"
    # Root-owned copies: the service must not run a file that an ordinary user can change.
    install -m 0755 "$SELF" "$ETC/usb-gadget.sh"
    [ -r "$SELF_DIR/dhcp-mini.py" ] && install -m 0644 "$SELF_DIR/dhcp-mini.py" "$ETC/dhcp-mini.py"
    cat > "$UNIT" <<UNITFILE
[Unit]
Description=DeckDisplay USB link (the Deck as a USB network adapter for the PC)
After=network.target

[Service]
Type=simple
ExecStart=/etc/deckdisplay/usb-gadget.sh run
ExecStopPost=/etc/deckdisplay/usb-gadget.sh stop
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITFILE
    [ -n "$ROOT" ] && return 0
    systemctl daemon-reload
    systemctl enable deckdisplay-usb.service >/dev/null 2>&1
    systemctl restart deckdisplay-usb.service || die "the service did not start: journalctl -u deckdisplay-usb.service"
    sleep 2
    say "installed. The link comes up by itself after every boot."
    status
}

uninstall_service() {
    need_root uninstall
    if [ -z "$ROOT" ]; then
        systemctl disable --now deckdisplay-usb.service >/dev/null 2>&1
    fi
    stop
    rm -f "$UNIT"
    rm -rf "$ETC" "$RUN"
    [ -z "$ROOT" ] && systemctl daemon-reload
    say "removed"
}

case "${1:-}" in
    install) install_service ;;
    uninstall) uninstall_service ;;
    status) status ;;
    start) start; status ;;
    stop) need_root stop; stop; say "stopped" ;;
    run) run ;;
    *)
        sed -n '2,17p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 64
        ;;
esac
