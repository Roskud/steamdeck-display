#!/usr/bin/env python3
"""A minimal DHCP client for the USB link test: asks for a lease on one interface.

    dhcp_probe.py <interface>      prints e.g.  "address=10.77.77.1 netmask=255.255.255.252 router=- dns=- server=10.77.77.2"

It performs the usual DISCOVER/OFFER/REQUEST/ACK exchange but leaves the interface alone;
the caller configures the address. Exits with status 1 if no server answers.
"""
import os
import socket
import struct
import sys

MAGIC = b"\x63\x82\x53\x63"


def options(data):
    found, pos = {}, 0
    while pos < len(data) and data[pos] != 255:
        if data[pos] == 0:
            pos += 1
            continue
        found[data[pos]] = data[pos + 2:pos + 2 + data[pos + 1]]
        pos += 2 + data[pos + 1]
    return found


def request(kind, xid, mac, extra=b""):
    header = struct.pack("!BBBBIHH", 1, 1, 6, 0, xid, 0, 0x8000) + b"\0" * 16 + mac + b"\0" * 10 + b"\0" * 192
    return header + MAGIC + bytes([53, 1, kind]) + extra + bytes([55, 3, 1, 3, 6, 255])


def main():
    interface = sys.argv[1]
    mac = bytes.fromhex(open("/sys/class/net/%s/address" % interface).read().strip().replace(":", ""))
    xid = struct.unpack("!I", os.urandom(4))[0]
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
    sock.bind(("", 68))
    sock.settimeout(2.0)

    def exchange(packet, want):
        for _attempt in range(8):
            sock.sendto(packet, ("255.255.255.255", 67))
            try:
                while True:
                    reply, _sender = sock.recvfrom(2048)
                    if len(reply) >= 240 and reply[0] == 2 and reply[4:8] == struct.pack("!I", xid) and reply[236:240] == MAGIC:
                        opts = options(reply[240:])
                        if opts.get(53) == bytes([want]):
                            return reply, opts
            except socket.timeout:
                continue
        return None, None

    offer, opts = exchange(request(1, xid, mac), 2)
    if offer is None:
        print("no DHCP offer on %s" % interface, file=sys.stderr)
        return 1
    address, server = offer[16:20], opts[54]
    ack, opts = exchange(request(3, xid, mac, bytes([50, 4]) + address + bytes([54, 4]) + server), 5)
    if ack is None:
        print("no DHCP acknowledgement on %s" % interface, file=sys.stderr)
        return 1

    def show(code):
        return socket.inet_ntoa(opts[code][:4]) if opts.get(code) else "-"

    print("address=%s netmask=%s router=%s dns=%s server=%s lease=%d" % (
        socket.inet_ntoa(ack[16:20]), show(1), show(3), show(6), show(54), struct.unpack("!I", opts[51])[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
