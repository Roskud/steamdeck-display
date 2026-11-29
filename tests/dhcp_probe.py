#!/usr/bin/env python3
"""A minimal DHCP client for the USB link tests: asks for a lease on one interface.

    dhcp_probe.py [--unicast] [--client-id=HEX] <interface>

prints e.g. "address=10.77.77.1 netmask=255.255.255.252 router=- dns=- server=10.77.77.2
lease=43200 delivery=broadcast from=10.77.77.2" (`from` is the address the acknowledgement
was sent from). It performs the usual DISCOVER/OFFER/REQUEST/ACK exchange
but leaves the interface alone; the caller configures the address. Exits with status 1 if
no server answers.

Like every real DHCP client it talks through a packet socket instead of an ordinary UDP
one: the interface has no address yet, and the IP stack would throw the server's answers
away (on Ubuntu the reverse-path filter does). By default it asks the server to broadcast
its answers; with --unicast it does not, which is what Windows does - the server may then
send them straight to the offered address. --client-id sends that client identifier
(option 61), as operating systems do, each in its own format.
"""
import os
import socket
import struct
import sys
import time

MAGIC = b"\x63\x82\x53\x63"
ETH_P_IP = 0x0800
PACKET_OUTGOING = 4


def options(data):
    found, pos = {}, 0
    while pos < len(data) and data[pos] != 255:
        if data[pos] == 0:
            pos += 1
            continue
        found[data[pos]] = data[pos + 2:pos + 2 + data[pos + 1]]
        pos += 2 + data[pos + 1]
    return found


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def request(kind, xid, mac, broadcast, extra=b""):
    header = struct.pack("!BBBBIHH", 1, 1, 6, 0, xid, 0, 0x8000 if broadcast else 0)
    header += b"\0" * 16 + mac + b"\0" * 10 + b"\0" * 192
    return header + MAGIC + bytes([53, 1, kind]) + extra + bytes([55, 3, 1, 3, 6, 255])


def client_id(args):
    for arg in args:
        if arg.startswith("--client-id="):
            value = bytes.fromhex(arg.split("=", 1)[1])
            return bytes([61, len(value)]) + value
    return b""


def ip_packet(payload):
    """`payload` as a UDP datagram from 0.0.0.0:68 to 255.255.255.255:67."""
    source, target = b"\0" * 4, b"\xff" * 4
    udp = struct.pack("!HHHH", 68, 67, 8 + len(payload), 0)
    pseudo = source + target + struct.pack("!BBH", 0, socket.IPPROTO_UDP, 8 + len(payload))
    udp = udp[:6] + struct.pack("!H", checksum(pseudo + udp + payload) or 0xFFFF)
    ip = struct.pack("!BBHHHBBH", 0x45, 0x10, 20 + 8 + len(payload), 0, 0, 64, socket.IPPROTO_UDP, 0) + source + target
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    return ip + udp + payload


def dhcp_payload(packet):
    """The DHCP message inside an IP packet addressed to the client port, with its target address."""
    if len(packet) < 28 or packet[0] >> 4 != 4 or packet[9] != socket.IPPROTO_UDP:
        return None, None
    header = (packet[0] & 0x0F) * 4
    if len(packet) < header + 8 or struct.unpack("!H", packet[header + 2:header + 4])[0] != 68:
        return None, None
    return packet[header + 8:], (packet[12:16], packet[16:20])


def main():
    args = sys.argv[1:]
    broadcast = "--unicast" not in args
    interface = [a for a in args if not a.startswith("--")][0]
    mac = bytes.fromhex(open("/sys/class/net/%s/address" % interface).read().strip().replace(":", ""))
    xid = struct.unpack("!I", os.urandom(4))[0]
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(ETH_P_IP))
    sock.bind((interface, ETH_P_IP))

    def exchange(message, want):
        for _attempt in range(8):
            sock.sendto(ip_packet(message), (interface, ETH_P_IP, 0, 0, b"\xff" * 6))
            deadline = time.monotonic() + 2.0
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                sock.settimeout(left)
                try:
                    packet, sender = sock.recvfrom(4096)
                except socket.timeout:
                    break
                if sender[2] == PACKET_OUTGOING:
                    continue
                reply, target = dhcp_payload(packet)
                if (reply is None or len(reply) < 240 or reply[0] != 2 or reply[4:8] != struct.pack("!I", xid)
                        or reply[28:34] != mac or reply[236:240] != MAGIC):
                    continue
                opts = options(reply[240:])
                if opts.get(53) == bytes([want]):
                    return reply, opts, target
        return None, None, None

    identity = client_id(args)
    offer, opts, _target = exchange(request(1, xid, mac, broadcast, identity), 2)
    if offer is None:
        print("no DHCP offer on %s" % interface, file=sys.stderr)
        return 1
    address, server = offer[16:20], opts[54]
    ack, opts, addresses = exchange(request(3, xid, mac, broadcast,
                                         identity + bytes([50, 4]) + address + bytes([54, 4]) + server), 5)
    if ack is None:
        print("no DHCP acknowledgement on %s" % interface, file=sys.stderr)
        return 1

    def show(code):
        return socket.inet_ntoa(opts[code][:4]) if opts.get(code) else "-"

    source, target = addresses
    print("address=%s netmask=%s router=%s dns=%s server=%s lease=%d delivery=%s from=%s" % (
        socket.inet_ntoa(ack[16:20]), show(1), show(3), show(6), show(54), struct.unpack("!I", opts[51])[0],
        "broadcast" if target == b"\xff" * 4 else "unicast", socket.inet_ntoa(source)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
