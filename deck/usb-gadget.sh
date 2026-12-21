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
# The PC sees an RNDIS network adapter, which every Windows has a driver for. With
# "install --ncm" it sees an NCM adapter instead (Windows 11, Windows 10 from version 2004).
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
NET_CLASS="$ROOT/sys/class/net"
IPV6_CONF="$ROOT/proc/sys/net/ipv6/conf"
ETC="$ROOT/etc/deckdisplay"
UNIT="$ROOT/etc/systemd/system/deckdisplay-usb.service"
RUN="$ROOT/run/deckdisplay"

DECK_IP=10.77.77.2
PC_IP=10.77.77.1
PREFIX_LEN=30
NETMASK=255.255.255.252
# A second, self-assigned address. A PC that for any reason does not get its address from
# the DHCP server here gives itself one in 169.254.x.x - and still reaches the Deck at this one.
# It is added after the main address and with the same scope, so the main one stays the
# first on the interface: that is the address the kernel sends broadcasts (DHCP answers) from.
LINK_LOCAL=169.254.77.2/16
DHCP="${DECKDISPLAY_DHCP:-auto}"          # auto | dnsmasq | builtin | none
FUNCTION="${DECKDISPLAY_USB_FUNCTION:-auto}"  # auto (RNDIS if the kernel has it) | rndis | ncm
SELF="$(readlink -f "${BASH_SOURCE[0]}")"
SELF_DIR="$(dirname "$SELF")"

say() { echo "[deckdisplay-usb] $*"; }
die() { echo "[deckdisplay-usb] error: $*" >&2; exit 1; }

need_root() {
    [ -n "$ROOT" ] || [ "$(id -u)" = "0" ] || die "this needs root: sudo $SELF $*"
}

# The first line of a file. Done with the shell's own "read": the service loop asks many
# such questions every second and should not start a program for each. (It also drops the
# NUL byte some kernels append to an attribute.)
attribute() {
    local line=""
    [ -r "$1" ] && IFS= read -r line < "$1" 2>/dev/null
    printf '%s\n' "$line"
}

# ---- what state is the port in --------------------------------------------------------

first_udc() {
    local entry
    for entry in "$UDC_CLASS"/*; do
        [ -e "$entry" ] && { echo "${entry##*/}"; return 0; }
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
            name="$(attribute "$f")"
            case "$name" in *%*|"") ;; *) echo "$name"; return 0 ;; esac
        fi
    done
    return 1
}

# Is the gadget really running on this controller? The gadget's own "UDC" entry is not
# enough: it keeps the controller's name even when the kernel failed to start the gadget
# on it. The controller's "function" entry names the gadget only while it is running.
gadget_attached() { # controller
    [ "$(attribute "$GADGET/UDC")" = "$1" ] || return 1
    [ ! -e "$UDC_CLASS/$1/function" ] || [ -n "$(attribute "$UDC_CLASS/$1/function")" ]
}

udc_state() {
    local udc state
    udc="$(first_udc)" || return 1
    state="$(attribute "$UDC_CLASS/$udc/state")"
    echo "${state:-unknown}"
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
    # Normally the kernel loads these by itself when the function is created.
    modprobe usb_f_rndis 2>/dev/null
    modprobe usb_f_ncm 2>/dev/null
    if ! mountpoint -q /sys/kernel/config; then
        mount -t configfs none /sys/kernel/config 2>/dev/null
    fi
    [ -d /sys/kernel/config/usb_gadget ] || die "this kernel has no USB gadget support (libcomposite)"
}

create_gadget() {
    mkdir -p "$GADGET" || die "cannot create the gadget"
    cd "$GADGET" || die "cannot enter $GADGET"
    mkdir -p functions configs strings os_desc 2>/dev/null   # the kernel has made these already
    echo 0x1d6b > idVendor          # Linux Foundation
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

    # RNDIS is what every Windows has a driver for (it is what phones use for USB tethering)
    # and each packet goes out at once. NCM is the newer protocol, known to Windows 11 and
    # to Windows 10 since version 2004. The product id differs, so that Windows never
    # mistakes one kind of adapter for the other.
    local func="" compatible="" subcompatible=""
    if [ "$FUNCTION" != ncm ] && mkdir functions/rndis.usb0 2>/dev/null; then
        func=rndis.usb0; compatible=RNDIS; subcompatible=5162001
        echo 0x0104 > idProduct     # multifunction composite gadget
        # The function class Windows binds its RNDIS driver to even without the
        # descriptors below (older kernels have no such setting: the descriptors do it).
        if [ -w functions/rndis.usb0/class ]; then
            echo e0 > functions/rndis.usb0/class
            echo 01 > functions/rndis.usb0/subclass
            echo 03 > functions/rndis.usb0/protocol
        fi
    elif [ "$FUNCTION" != rndis ] && mkdir functions/ncm.usb0 2>/dev/null; then
        func=ncm.usb0; compatible=WINNCM
        echo 0x0103 > idProduct     # NCM (Ethernet) gadget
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
    [ -n "$ROOT" ] && rm -rf "$GADGET"     # the test tree is made of ordinary files
    return 0
}

# Gets the gadget running on the controller. A gadget that is not running there - new, or
# left over from before the port was a USB host - is never started a second time: it is
# thrown away and built from scratch, which is the one path every kernel handles well.
# (Linux 7.0 can refuse to restart a gadget, and crashes if asked again.)
attach_gadget() {
    local udc
    udc="$(first_udc)" || return 1
    gadget_attached "$udc" && return 0
    if [ "${ATTACH_HOLD_OFF:-0}" -gt 0 ]; then    # it failed a moment ago: give the kernel a rest
        ATTACH_HOLD_OFF=$((ATTACH_HOLD_OFF - 1))
        return 1
    fi
    discard_gadget
    [ -d "$GADGET" ] && return 1                  # the old one is still being torn down: next pass
    create_gadget
    echo "$udc" > "$GADGET/UDC" 2>/dev/null
    if gadget_attached "$udc"; then
        ATTACH_FAILURES=0
        rm -f "$RUN/failed"
        return 0
    fi
    remove_gadget
    ATTACH_FAILURES=$((${ATTACH_FAILURES:-0} + 1))
    ATTACH_HOLD_OFF=$((ATTACH_FAILURES < 6 ? 5 * ATTACH_FAILURES : 30))
    echo "$udc" > "$RUN/failed"
    say "the kernel did not start the gadget on $udc (attempt $ATTACH_FAILURES). Its last messages:"
    [ -n "$ROOT" ] || dmesg 2>/dev/null | tail -n 4 | sed 's/^/    /'
    return 1
}

discard_gadget() {
    [ -d "$GADGET" ] || return 0
    stop_dhcp
    remove_gadget
}

# ---- network -------------------------------------------------------------------------------------

network_up() {
    local ifname
    ifname="$(interface_name)" || return 1
    case "$(ip -4 addr show dev "$ifname" 2>/dev/null)" in
        *"inet $DECK_IP/"*) ;;
        *)
            if command -v nmcli >/dev/null 2>&1; then
                # keep NetworkManager off this link (it leaves USB gadget interfaces alone by default)
                timeout 5 nmcli device set "$ifname" managed no >/dev/null 2>&1
            fi
            # The link carries IPv4 only. Without this the Deck would start talking IPv6 to
            # itself the moment a cable is plugged in, while the PC is still setting the adapter up.
            if [ -w "$IPV6_CONF/$ifname/disable_ipv6" ]; then
                echo 1 > "$IPV6_CONF/$ifname/disable_ipv6"
            fi
            ip link set "$ifname" up || return 1
            ip addr replace "$DECK_IP/$PREFIX_LEN" dev "$ifname" || return 1
            ip addr replace "$LINK_LOCAL" dev "$ifname" 2>/dev/null
            ;;
    esac
    start_dhcp "$ifname"
}

# Identifies one incarnation of a network interface. Newer kernels create the interface
# anew each time the port becomes a USB device again; a DHCP server started for the
# previous one keeps running but hears nothing, so it has to be replaced.
interface_id() {
    echo "$1 $(attribute "$NET_CLASS/$1/ifindex")"
}

# Running, and not merely a dead process nobody has collected yet. Asked through /proc and
# not with a signal: "status" is run by an ordinary user, who may not signal the server.
process_alive() { # pid
    local key value
    [ -n "$1" ] && [ -r "/proc/$1/status" ] || return 1
    while read -r key value; do
        if [ "$key" = "State:" ]; then
            case "$value" in Z*) return 1 ;; *) return 0 ;; esac
        fi
    done 2>/dev/null < "/proc/$1/status"
    return 0
}

dhcp_alive() { # [interface]: is a DHCP server running (and serving this very interface)?
    local pidfile
    if [ -n "${1:-}" ] && [ "$(attribute "$RUN/dhcp.interface")" != "$(interface_id "$1")" ]; then
        return 1
    fi
    for pidfile in "$RUN/dnsmasq.pid" "$RUN/dhcp.pid"; do
        [ -r "$pidfile" ] && process_alive "$(attribute "$pidfile")" && return 0
    done
    return 1
}

# Hands the PC its address. No router and no DNS are offered, so the PC keeps using its
# normal internet connection.
start_dhcp() { # interface
    [ "$DHCP" = none ] && return 0
    dhcp_alive "$1" && return 0
    stop_dhcp
    mkdir -p "$RUN"
    interface_id "$1" > "$RUN/dhcp.interface"
    # The address is reserved for the adapter itself (its hardware address is the one set
    # above), so every PC and every system on it gets it at once - whoever held it before.
    local f pc_mac="" reserve=()
    for f in "$GADGET"/functions/*/host_addr; do
        [ -r "$f" ] && pc_mac="$(attribute "$f")"
    done
    [ -n "$pc_mac" ] && reserve=(--dhcp-host="$pc_mac,$PC_IP")
    if [ "$DHCP" != builtin ] && command -v dnsmasq >/dev/null 2>&1 && dnsmasq --conf-file=/dev/null --port=0 \
            --interface="$1" --bind-interfaces --dhcp-range="$PC_IP,$PC_IP,$NETMASK,12h" --dhcp-option=3 \
            --dhcp-option=6 --dhcp-authoritative --no-ping ${reserve[@]+"${reserve[@]}"} \
            --dhcp-leasefile="$RUN/dnsmasq.leases" --pid-file="$RUN/dnsmasq.pid" 2>/dev/null; then
        echo dnsmasq > "$RUN/dhcp.server"
        return 0
    fi
    if [ "$DHCP" != dnsmasq ] && [ -x "$SELF_DIR/deckdisplay-dhcp" ]; then
        "$SELF_DIR/deckdisplay-dhcp" "$1" "$DECK_IP" "$PC_IP" "$NETMASK" > "$RUN/dhcp.log" 2>&1 &
        echo $! > "$RUN/dhcp.pid"
        echo built-in > "$RUN/dhcp.server"
        return 0
    fi
    return 1
}

stop_dhcp() {
    local pidfile
    for pidfile in "$RUN/dnsmasq.pid" "$RUN/dhcp.pid"; do
        if [ -r "$pidfile" ]; then
            kill "$(attribute "$pidfile")" 2>/dev/null
            rm -f "$pidfile"
        fi
    done
    rm -f "$RUN/dhcp.interface" "$RUN/dnsmasq.leases" "$RUN/dhcp.server" "$RUN/dhcp.log"
}

# Who has taken the PC's address from the DHCP server here ("" if nobody has yet).
lease_holder() {
    local word mac address name last=""
    if [ -r "$RUN/dnsmasq.leases" ]; then        # expiry, hardware address, address, host name, ...
        while read -r _ mac address name _; do
            [ "$address" = "$PC_IP" ] && last="$name ($mac)"
        done < "$RUN/dnsmasq.leases"
    elif [ -r "$RUN/dhcp.log" ]; then             # "lease", address, hardware address, host name
        while read -r word address mac name _; do
            [ "$word" = lease ] && last="$name ($mac)"
        done < "$RUN/dhcp.log"
    fi
    echo "${last/#\*/a PC}"
}

# The address the PC has been heard from on this link ("" if it has not spoken yet).
pc_heard_at() { # interface
    local neighbours address word mac state rest
    neighbours="$(ip -4 neigh show dev "$1" 2>/dev/null)"
    while read -r address word mac state rest; do
        [ "$word" = lladdr ] || continue
        case "$state $rest" in *FAILED*|*INCOMPLETE*) continue ;; esac
        echo "$address"
        return 0
    done <<< "$neighbours"
    return 1
}

# One word describing the link, for "status" and for the client's waiting screen:
#   no-controller  the port cannot be a USB device (BIOS setting is not DRD)
#   host           the port is acting as a USB host right now (or waiting to be switched)
#   failed         the port could be a device, but the kernel does not start the gadget
#   ready          set up, waiting for a PC at the other end of the cable
#   connected      a PC is attached and has configured the adapter
link_state() {
    local udc
    if ! have_controller; then
        echo no-controller
    elif ! udc="$(first_udc)"; then
        echo host
    elif ! gadget_attached "$udc"; then
        [ -e "$RUN/failed" ] && echo failed || echo host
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
        attach_gadget && network_up
    else
        # The port is a USB host now (or cannot be a device at all). Nothing is kept for
        # later: when the controller returns, the gadget is built anew.
        discard_gadget
        ATTACH_HOLD_OFF=0 ATTACH_FAILURES=0
        rm -f "$RUN/failed"
        if client_running && ! host_port_in_use && [ ! -e "$RUN/forced" ] && have_controller; then
            # DeckDisplay is on screen, nothing is plugged in, yet the port sits in host mode.
            say "asking the USB-C port to act as a device"
            if force_device_role; then
                attach_gadget && network_up
            else
                release_role
                : > "$RUN/forced"   # do not retry every second; cleared when the client exits
            fi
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
    # A gadget left by an earlier run may be of the other kind: start from a clean slate.
    if [ "$FUNCTION" != auto ] && [ -d "$GADGET" ] && [ ! -d "$GADGET/functions/$FUNCTION.usb0" ]; then
        discard_gadget
    fi
    step
}

stop() {
    release_role
    stop_dhcp
    remove_gadget
    rm -f "$RUN/state" "$RUN/failed"
}

run() {
    need_root run
    prepare_kernel
    mkdir -p "$RUN"
    discard_gadget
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
        failed) echo "USB link : the kernel does not start the USB gadget - details: sudo dmesg | tail -n 20" ;;
        ready) echo "USB link : ready - plug the cable into the PC" ;;
        connected) echo "USB link : connected to a PC" ;;
    esac
    if udc="$(first_udc)"; then
        echo "Controller: $udc ($(udc_state))"
    fi
    if ifname="$(interface_name)"; then
        local addresses holder heard server
        addresses="$(ip -4 -brief addr show dev "$ifname" 2>/dev/null)"
        echo "Interface : $ifname  $(echo "$addresses" | awk '{$1 = ""; print}' | sed 's/^ *//')"
        if dhcp_alive; then
            holder="$(lease_holder)"
            server="$(attribute "$RUN/dhcp.server")"
            echo "DHCP      : running${server:+ ($server)}, gives the PC $PC_IP${holder:+ - taken by $holder}"
        elif [ "$DHCP" = none ]; then
            echo "DHCP      : switched off"
        else
            echo "DHCP      : NOT running - try: sudo systemctl restart deckdisplay-usb.service"
            [ -s "$RUN/dhcp.log" ] && sed 's/^/            /' "$RUN/dhcp.log" | tail -n 3
        fi
        if [ "$state" = connected ]; then
            if heard="$(pc_heard_at "$ifname")"; then
                case "$heard" in
                    "$PC_IP") echo "PC        : talking to the Deck from $heard" ;;
                    *) echo "PC        : talking to the Deck from $heard (it did not take $PC_IP; the link works all the same)" ;;
                esac
            else
                echo "PC        : not heard from yet - start DeckDisplay on the PC"
            fi
        fi
    fi
    if [ -f "$UNIT" ]; then
        echo "Service   : $(systemctl is-active deckdisplay-usb.service 2>/dev/null), $(systemctl is-enabled deckdisplay-usb.service 2>/dev/null) at boot"
        # The service runs its own root-owned copy of this script, made by "install".
        if [ "$SELF" != "$ETC/usb-gadget.sh" ] && [ -r "$ETC/usb-gadget.sh" ] \
                && [ "$(md5sum < "$SELF")" != "$(md5sum < "$ETC/usb-gadget.sh")" ]; then
            echo "            it is from another version of DeckDisplay - bring it up to date: sudo $SELF install"
        fi
    else
        echo "Service   : not installed (sudo $SELF install)"
    fi
}

install_service() { # [--ncm | --rndis]
    need_root install
    local environment=""
    case "${1:-}" in
        --ncm) environment="Environment=DECKDISPLAY_USB_FUNCTION=ncm" ;;
        --rndis) environment="Environment=DECKDISPLAY_USB_FUNCTION=rndis" ;;
        "") ;;
        *) die "unknown option: $1" ;;
    esac
    [ -x "$SELF_DIR/deckdisplay-dhcp" ] || die "missing executable deckdisplay-dhcp next to $SELF"
    mkdir -p "$ETC" "$(dirname "$UNIT")" || die "cannot create service directories"
    # Root-owned copies: the service must not run a file that an ordinary user can change.
    if [ "$SELF_DIR" != "$ETC" ]; then
        install -m 0755 "$SELF_DIR/deckdisplay-dhcp" "$ETC/deckdisplay-dhcp" || die "cannot install deckdisplay-dhcp"
        install -m 0755 "$SELF" "$ETC/usb-gadget.sh" || die "cannot install the USB supervisor"
    fi
    cat > "$UNIT" <<UNITFILE
[Unit]
Description=DeckDisplay USB link (the Deck as a USB network adapter for the PC)
After=network.target

[Service]
Type=simple
$environment
ExecStart=/etc/deckdisplay/usb-gadget.sh run
ExecStopPost=/etc/deckdisplay/usb-gadget.sh stop
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITFILE
    if [ -n "$ROOT" ]; then
        rm -f -- "$ETC/dhcp-mini.py"
        return 0
    fi
    systemctl daemon-reload
    systemctl enable deckdisplay-usb.service >/dev/null 2>&1
    systemctl restart deckdisplay-usb.service || die "the service did not start: journalctl -u deckdisplay-usb.service"
    rm -f -- "$ETC/dhcp-mini.py"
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
    install) install_service "${2:-}" ;;
    uninstall) uninstall_service ;;
    status) status ;;
    start) start; status ;;
    stop) need_root stop; stop; say "stopped" ;;
    run) run ;;
    *)
        sed -n '2,18p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 64
        ;;
esac
