#!/usr/bin/env python3
"""A tiny DHCP server that hands out exactly one address.

Used by usb-gadget.sh for the Deck <-> PC USB link when dnsmasq is not installed: the PC
at the other end of the cable asks for an address and always gets the same one. No router
and no DNS server are offered, so the PC keeps its normal internet connection.

    dhcp-mini.py <interface> <server ip> <client ip> <netmask>
"""
import socket
import struct
import sys
from typing import Dict, Optional

MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = 1, 2, 3, 4, 5, 6, 7, 8
LEASE_SECONDS = 12 * 3600


def parse_options(data: bytes) -> Dict[int, bytes]:
    options: Dict[int, bytes] = {}
    pos = 0
    while pos < len(data):
        code = data[pos]
        if code == 255:
            break
        if code == 0:
            pos += 1
            continue
        if pos + 1 >= len(data):
            break
        length = data[pos + 1]
        options[code] = data[pos + 2:pos + 2 + length]
        pos += 2 + length
    return options


def build_reply(request: bytes, server_ip: str, client_ip: str, netmask: str) -> Optional[bytes]:
    """The answer to one DHCP request, or None if the packet needs no answer."""
    if len(request) < 240 or request[0] != 1 or request[236:240] != MAGIC:
        return None
    options = parse_options(request[240:])
    kind = options.get(53, b"\x00")[0] if options.get(53) else 0
    server, client = socket.inet_aton(server_ip), socket.inet_aton(client_ip)
    ciaddr = request[12:16]

    if 54 in options and options[54] != server:
        return None  # the client is talking to a different DHCP server
    if kind == DISCOVER:
        reply_kind = OFFER
    elif kind == REQUEST:
        wanted = options.get(50, ciaddr)
        reply_kind = ACK if wanted in (client, b"\x00\x00\x00\x00") else NAK
    elif kind == INFORM:
        reply_kind = ACK
    else:
        return None

    yiaddr = client if reply_kind in (OFFER, ACK) and kind != INFORM else b"\x00" * 4
    header = struct.pack("!BBBBIHH", 2, request[1], request[2], 0, struct.unpack("!I", request[4:8])[0], 0,
                         struct.unpack("!H", request[10:12])[0])
    header += (ciaddr if kind == INFORM else b"\x00" * 4) + yiaddr + server + b"\x00" * 4
    header += request[28:44] + b"\x00" * 192 + MAGIC

    reply_options = bytes([53, 1, reply_kind, 54, 4]) + server
    if reply_kind != NAK:
        reply_options += bytes([1, 4]) + socket.inet_aton(netmask)
        if kind != INFORM:
            reply_options += bytes([51, 4]) + struct.pack("!I", LEASE_SECONDS)
            reply_options += bytes([58, 4]) + struct.pack("!I", LEASE_SECONDS // 2)
            reply_options += bytes([59, 4]) + struct.pack("!I", LEASE_SECONDS * 7 // 8)
    packet = header + reply_options + b"\xff"
    return packet + b"\x00" * max(0, 300 - len(packet))


def lease_line(request: bytes, reply: bytes, client_ip: str) -> str:
    """"lease <address> <hardware address> <host name>" when the reply grants the address, else ""."""
    asked, answered = parse_options(request[240:]), parse_options(reply[240:])
    if asked.get(53, b"\x00")[:1] != bytes([REQUEST]) or answered.get(53, b"\x00")[:1] != bytes([ACK]):
        return ""
    mac = ":".join("%02x" % byte for byte in request[28:34])
    name = "".join(ch for ch in asked.get(12, b"").decode("ascii", "replace") if ch.isalnum() or ch in "-_.")
    return "lease %s %s %s" % (client_ip, mac, name or "*")


def send_from(sock: socket.socket, interface: str, server_ip: str, reply: bytes) -> None:
    """Broadcasts `reply` on the link, from the server's own address.

    Left to itself the kernel sends a broadcast from the first address of the interface,
    which need not be this one when the interface has several.
    """
    target = ("255.255.255.255", 68)
    try:
        pktinfo = struct.pack("I4s4s", socket.if_nametoindex(interface), socket.inet_aton(server_ip), b"\0" * 4)
        sock.sendmsg([reply], [(socket.IPPROTO_IP, getattr(socket, "IP_PKTINFO", 8), pktinfo)], 0, target)
    except OSError:
        sock.sendto(reply, target)


def serve(interface: str, server_ip: str, client_ip: str, netmask: str) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
    sock.bind(("", 67))
    print("serving %s on %s" % (client_ip, interface), flush=True)
    while True:
        request, _sender = sock.recvfrom(2048)
        reply = build_reply(request, server_ip, client_ip, netmask)
        if reply is not None:
            # The client has no address yet, so the answer is broadcast on the link.
            send_from(sock, interface, server_ip, reply)
            granted = lease_line(request, reply, client_ip)
            if granted:
                print(granted, flush=True)   # read by "usb-gadget.sh status"


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    serve(*sys.argv[1:5])
