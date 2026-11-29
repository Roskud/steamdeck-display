"""Finds DeckDisplay clients on the local networks.

The host broadcasts a small UDP probe on every network interface and the client answers
the sender directly. Probing from the PC (instead of listening for announcements) works
with the default Windows firewall, which lets replies to our own broadcasts through.
"""
from __future__ import annotations

import ipaddress
import logging
import select
import socket
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from . import protocol as P

log = logging.getLogger("deckdisplay.discovery")

DEVICE_TTL = 6.0  # seconds without an answer before a device is forgotten
USB_LINK_ADDRESS = "10.77.77.2"  # where a Deck plugged in by USB cable answers (deck/usb-gadget.sh)


def link_rank(address: str) -> int:
    """Which of a client's addresses to use when it answers on several: lower wins.

    A Deck that is on Wi-Fi and also plugged in by cable answers on both; the cable is
    the link to use."""
    return 0 if address == USB_LINK_ADDRESS else 1


@dataclass
class Device:
    address: str
    port: int
    name: str = ""
    model: str = ""
    version: str = ""
    instance: str = ""
    state: str = "idle"
    width: int = 0
    height: int = 0
    refresh: int = 0
    last_seen: float = 0.0

    @property
    def label(self) -> str:
        title = self.name or self.address
        if self.model and self.model not in title:
            title = "%s (%s)" % (title, self.model)
        return "%s - %s%s" % (title, self.address, ", USB" if link_rank(self.address) == 0 else "")


def local_ipv4() -> List[Tuple[str, Optional[str]]]:
    """[(address, broadcast address or None)] of the active IPv4 interfaces."""
    found: Dict[str, Optional[str]] = {}
    try:
        import psutil
        stats = psutil.net_if_stats()
        for name, addrs in psutil.net_if_addrs().items():
            if name in stats and not stats[name].isup:
                continue
            for a in addrs:
                if a.family != socket.AF_INET or not a.address or a.address.startswith("127."):
                    continue
                broadcast = a.broadcast
                if not broadcast and a.netmask:
                    try:
                        net = ipaddress.ip_network("%s/%s" % (a.address, a.netmask), strict=False)
                        broadcast = str(net.broadcast_address)
                    except ValueError:
                        broadcast = None
                found[a.address] = broadcast
    except Exception:  # noqa: BLE001 - psutil is optional; fall back to the resolver
        pass
    if not found:
        try:
            for addr in socket.gethostbyname_ex(socket.gethostname())[2]:
                if not addr.startswith("127."):
                    found[addr] = None
        except OSError:
            pass
    return sorted(found.items())


def parse_address(text: str, default_port: int = P.DEFAULT_PORT) -> Optional[Tuple[str, int]]:
    """"192.168.1.20" or "192.168.1.20:47800" -> (host, port); None if empty or malformed."""
    text = (text or "").strip()
    if not text:
        return None
    host, sep, port = text.rpartition(":")
    if sep and port.isdigit() and host:
        return host, int(port)
    return text, default_port


def _parse_reply(data: bytes, sender: Tuple[str, int]) -> Optional[Device]:
    fields = P.parse_discovery_reply(data)
    if fields is None:
        return None

    def number(key: str, default: int = 0) -> int:
        try:
            return int(fields.get(key, default))
        except ValueError:
            return default

    return Device(address=sender[0], port=number("port", P.DEFAULT_PORT), name=fields.get("name", ""),
                  model=fields.get("model", ""), version=fields.get("version", ""),
                  instance=fields.get("instance", ""), state=fields.get("state", "idle"),
                  width=number("width"), height=number("height"), refresh=number("refresh"),
                  last_seen=time.monotonic())


def probe_once(extra_targets: List[Tuple[str, int]] = (), port: int = P.DEFAULT_PORT, wait: float = 0.6) -> List[Device]:
    """Sends one round of probes and collects the answers that arrive within `wait` seconds."""
    payload = P.DISCOVERY_PROBE + b"\nname=" + socket.gethostname().encode("utf-8", "replace") + b"\n"
    sockets: List[socket.socket] = []
    targets_by_socket: List[Tuple[socket.socket, List[Tuple[str, int]]]] = []

    def make_socket(bind_address: str) -> Optional[socket.socket]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((bind_address, 0))
            s.setblocking(False)
            sockets.append(s)
            return s
        except OSError:
            return None

    # One socket per interface: a broadcast from an unbound socket only leaves through the
    # default interface on Windows, which would miss e.g. the USB network link.
    for address, broadcast in local_ipv4():
        s = make_socket(address)
        if s is not None:
            targets = [("255.255.255.255", port)]
            if broadcast and broadcast != "255.255.255.255":
                targets.append((broadcast, port))
            targets_by_socket.append((s, targets))
    generic = make_socket("")
    if generic is not None:
        unicast = [t for t in extra_targets if t]
        if not targets_by_socket:
            unicast.append(("255.255.255.255", port))
        targets_by_socket.append((generic, unicast))

    for s, targets in targets_by_socket:
        for target in targets:
            try:
                s.sendto(payload, target)
            except OSError:
                pass  # interface going away, host unreachable, ... - simply not found this round

    devices: Dict[str, Device] = {}
    deadline = time.monotonic() + wait
    try:
        while sockets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                readable, _, _ = select.select(sockets, [], [], remaining)
            except (OSError, ValueError):
                break
            for s in readable:
                try:
                    data, sender = s.recvfrom(2048)
                except OSError:
                    continue
                device = _parse_reply(data, sender)
                if device is not None:
                    key = device.instance or device.address
                    # one client, several addresses: the best link, else the quickest answer
                    if key not in devices or link_rank(device.address) < link_rank(devices[key].address):
                        devices[key] = device
    finally:
        for s in sockets:
            s.close()
    return list(devices.values())


class Scanner:
    """Background thread that keeps a list of the clients currently reachable."""

    def __init__(self, on_change: Optional[Callable[[List[Device]], None]] = None) -> None:
        self._on_change = on_change
        self._devices: Dict[str, Device] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._kick = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.extra_targets: List[Tuple[str, int]] = []
        self.interval = 1.5
        self.paused = False

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="discovery", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None

    def scan_now(self) -> None:
        self._kick.set()

    def devices(self) -> List[Device]:
        with self._lock:
            return sorted(self._devices.values(), key=lambda d: (d.name, d.address))

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self.paused:
                try:
                    found = probe_once(list(self.extra_targets))
                except Exception:  # noqa: BLE001 - never let the scanner die
                    log.exception("discovery probe failed")
                    found = []
                self._merge(found)
            self._kick.wait(self.interval)
            self._kick.clear()

    def _merge(self, found: List[Device]) -> None:
        now = time.monotonic()
        with self._lock:
            before = {k: (d.address, d.state, d.name) for k, d in self._devices.items()}
            for device in found:
                key = device.instance or device.address
                known = self._devices.get(key)
                # A client answering on another of its addresses does not displace the one in
                # use - unless the new link is better, or the known address has gone quiet.
                if (known is not None and known.address != device.address and now - known.last_seen < DEVICE_TTL
                        and link_rank(known.address) <= link_rank(device.address)):
                    continue
                self._devices[key] = device
            for key in [k for k, d in self._devices.items() if now - d.last_seen > DEVICE_TTL]:
                del self._devices[key]
            after = {k: (d.address, d.state, d.name) for k, d in self._devices.items()}
        if before != after and self._on_change:
            self._on_change(self.devices())


if __name__ == "__main__":  # manual check: python -m deckdisplay_host.discovery
    for found_device in probe_once(wait=1.0):
        print(found_device)
    sys.exit(0)
