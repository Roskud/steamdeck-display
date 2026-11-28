#!/bin/bash
# DeckDisplay over a plain USB cable (optional, experimental).
#
# Makes the Steam Deck show up on the PC as a USB network adapter, so the two are
# connected by the cable alone - no Wi-Fi involved. The picture then travels over
# that link exactly as it would over any other network.
#
# Needs:
#   * BIOS: "USB Dual-Role Device" set to DRD (power off, hold Volume+ and press
#     Power, then Setup Utility > Advanced > USB Configuration).
#   * A cable from a USB-A port of the PC to the Deck's USB-C port.
#   * Root (a sudo password set on the Deck: run "passwd" once in Konsole).
#
#   sudo ./usb-gadget.sh install     turn it on now and at every boot
#   sudo ./usb-gadget.sh uninstall   turn it off and remove it
#   sudo ./usb-gadget.sh start       turn it on until the next reboot
#   sudo ./usb-gadget.sh stop
#        ./usb-gadget.sh status
set -u

GADGET=/sys/kernel/config/usb_gadget/deckdisplay
ETC=/etc/deckdisplay
UNIT=/etc/systemd/system/deckdisplay-usb.service
RUN=/run/deckdisplay
DECK_IP=10.77.77.2
PC_IP=10.77.77.1
PREFIX_LEN=30
NETMASK=255.255.255.252
SELF="$(readlink -f "${BASH_SOURCE[0]}")"
SELF_DIR="$(dirname "$SELF")"

say() { echo "[deckdisplay-usb] $*"; }
die() { echo "[deckdisplay-usb] error: $*" >&2; exit 1; }

need_root() {
    [ "$(id -u)" = "0" ] || die "this needs root: sudo $SELF $*"
}

first_udc() {
    local entry
    for entry in /sys/class/udc/*; do
        [ -e "$entry" ] && { basename "$entry"; return 0; }
    done
    return 1
}

interface_name() {
    local f
    for f in "$GADGET"/functions/*/ifname; do
        [ -r "$f" ] && { cat "$f"; return 0; }
    done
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

stop() {
    stop_dhcp
    [ -d "$GADGET" ] || return 0
    cd "$GADGET" || return 0
    echo "" > UDC 2>/dev/null
    sleep 0.3
    rm -f os_desc/c.1 2>/dev/null
    find configs/c.1 -maxdepth 1 -type l -delete 2>/dev/null
    rmdir configs/c.1/strings/0x409 configs/c.1 2>/dev/null
    rmdir functions/* 2>/dev/null
    rmdir strings/0x409 2>/dev/null
    cd /
    rmdir "$GADGET" 2>/dev/null
    return 0
}

start() {
    need_root start
    stop

    modprobe libcomposite 2>/dev/null
    if ! mountpoint -q /sys/kernel/config; then
        mount -t configfs none /sys/kernel/config || die "this kernel has no configfs"
    fi
    [ -d /sys/kernel/config/usb_gadget ] || die "this kernel has no USB gadget support (libcomposite)"

    # Ask the USB-C controller for the device role wherever the kernel offers a switch.
    local role
    for role in /sys/class/usb_role/*/role; do
        [ -w "$role" ] && echo device > "$role" 2>/dev/null
    done

    local udc
    if ! udc="$(first_udc)"; then
        cat >&2 <<'HELP'
[deckdisplay-usb] error: the USB-C port cannot act as a USB device right now.

Switch it on in the Steam Deck's BIOS:
  1. Power the Deck off completely.
  2. Hold "Volume +" and press the Power button, then release both.
  3. Setup Utility > Advanced > USB Configuration > USB Dual-Role Device: choose DRD.
  4. Exit Saving Changes, then run this command again.
HELP
        exit 2
    fi

    mkdir -p "$GADGET" || die "cannot create the gadget"
    cd "$GADGET" || die "cannot enter $GADGET"
    echo 0x1d6b > idVendor          # Linux Foundation
    echo 0x0104 > idProduct         # multifunction composite gadget
    echo 0x0200 > bcdDevice
    echo 0xEF > bDeviceClass        # interface association: what Windows expects
    echo 0x02 > bDeviceSubClass
    echo 0x01 > bDeviceProtocol

    local id
    id="$(md5sum /etc/machine-id 2>/dev/null | cut -c1-12)"
    [ -n "$id" ] || id=0123456789ab
    mkdir -p strings/0x409
    echo "$id" > strings/0x409/serialnumber
    echo "DeckDisplay" > strings/0x409/manufacturer
    echo "Steam Deck USB link" > strings/0x409/product
    mkdir -p configs/c.1/strings/0x409
    echo "USB network" > configs/c.1/strings/0x409/configuration
    echo 250 > configs/c.1/MaxPower

    # NCM is the modern, fast choice and has a built-in driver in Windows 10 (2004+)
    # and 11; RNDIS is the fallback for kernels without it.
    local func compatible subcompatible=""
    if mkdir functions/ncm.usb0 2>/dev/null; then
        func=ncm.usb0; compatible=WINNCM
    elif mkdir functions/rndis.usb0 2>/dev/null; then
        func=rndis.usb0; compatible=RNDIS; subcompatible=5162001
    else
        stop
        die "this kernel offers neither the NCM nor the RNDIS USB network function"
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

    if ! echo "$udc" > UDC; then
        stop
        die "could not attach to the USB controller $udc"
    fi

    local ifname
    ifname="$(interface_name)" || ifname=usb0
    if command -v nmcli >/dev/null 2>&1; then
        nmcli device set "$ifname" managed no >/dev/null 2>&1   # keep NetworkManager off this link
    fi
    ip link set "$ifname" up || die "cannot bring up $ifname"
    ip addr replace "$DECK_IP/$PREFIX_LEN" dev "$ifname" || die "cannot set the address of $ifname"

    # Hand the PC its address. No router and no DNS are offered, so the PC keeps using
    # its normal internet connection.
    mkdir -p "$RUN"
    if command -v dnsmasq >/dev/null 2>&1 && dnsmasq --conf-file=/dev/null --port=0 --interface="$ifname" \
            --bind-interfaces --dhcp-range="$PC_IP,$PC_IP,$NETMASK,12h" --dhcp-option=3 --dhcp-option=6 \
            --dhcp-authoritative --dhcp-leasefile="$RUN/dnsmasq.leases" --pid-file="$RUN/dnsmasq.pid" 2>/dev/null; then
        say "DHCP: dnsmasq"
    elif command -v python3 >/dev/null 2>&1 && [ -r "$SELF_DIR/dhcp-mini.py" ]; then
        python3 "$SELF_DIR/dhcp-mini.py" "$ifname" "$DECK_IP" "$PC_IP" "$NETMASK" >/dev/null 2>&1 &
        echo $! > "$RUN/dhcp.pid"
        say "DHCP: built-in"
    else
        say "no DHCP server available: set the PC's adapter to $PC_IP, mask $NETMASK by hand"
    fi
    say "ready: plug the cable in. This Deck is $DECK_IP on $ifname, the PC gets $PC_IP."
}

status() {
    local udc ifname
    if udc="$(first_udc)"; then
        echo "USB controller : $udc ($(cat "/sys/class/udc/$udc/state" 2>/dev/null || echo unknown))"
    else
        echo "USB controller : none - the port is in host-only mode (enable DRD in the BIOS)"
    fi
    if [ -d "$GADGET" ] && [ -n "$(cat "$GADGET/UDC" 2>/dev/null)" ]; then
        ifname="$(interface_name)" || ifname="?"
        echo "USB link       : on ($ifname)"
        ip -4 -brief addr show dev "$ifname" 2>/dev/null | sed 's/^/                 /'
    else
        echo "USB link       : off"
    fi
    if [ -f "$UNIT" ]; then
        echo "At boot        : $(systemctl is-enabled deckdisplay-usb.service 2>/dev/null || echo unknown)"
    else
        echo "At boot        : not installed"
    fi
}

install_service() {
    need_root install
    mkdir -p "$ETC"
    # Root-owned copies: the service must not run a file that an ordinary user can change.
    install -m 0755 -o root -g root "$SELF" "$ETC/usb-gadget.sh"
    if [ -r "$SELF_DIR/dhcp-mini.py" ]; then
        install -m 0644 -o root -g root "$SELF_DIR/dhcp-mini.py" "$ETC/dhcp-mini.py"
    fi
    cat > "$UNIT" <<UNITFILE
[Unit]
Description=DeckDisplay USB network link
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$ETC/usb-gadget.sh start
ExecStop=$ETC/usb-gadget.sh stop

[Install]
WantedBy=multi-user.target
UNITFILE
    systemctl daemon-reload
    systemctl enable deckdisplay-usb.service >/dev/null 2>&1
    if systemctl restart deckdisplay-usb.service; then
        say "installed; the USB link will also come up at every boot"
    else
        say "installed, but it could not be started now:"
        systemctl --no-pager --lines=15 status deckdisplay-usb.service
        exit 1
    fi
}

uninstall_service() {
    need_root uninstall
    systemctl disable --now deckdisplay-usb.service >/dev/null 2>&1
    stop
    rm -f "$UNIT"
    rm -rf "$ETC" "$RUN"
    systemctl daemon-reload
    say "removed"
}

case "${1:-}" in
    start) start ;;
    stop) need_root stop; stop; say "stopped" ;;
    status) status ;;
    install) install_service ;;
    uninstall) uninstall_service ;;
    *)
        sed -n '2,21p' "$SELF" | sed 's/^# \{0,1\}//'
        exit 64
        ;;
esac
