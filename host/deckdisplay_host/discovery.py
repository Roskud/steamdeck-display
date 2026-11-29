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
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Tuple

from . import protocol as P

log = logging.getLogger("deckdisplay.discovery")

DEVICE_TTL = 6.0  # seconds without an answer before a device is forgotten
# Where a Deck plugged in by USB cable answers (deck/usb-gadget.sh): the address it hands the
# PC a neighbour for, and the self-assigned one that works when the PC got nothing from DHCP.
USB_LINK_ADDRESS = "10.77.77.2"
USB_LINK_FALLBACK = "169.254.77.2"
LINK_MODES = ("auto", "usb", "network")  # which link to stream over: the cable if there, only the cable, only the network


def is_usb_address(address: str) -> bool:
    return address in (USB_LINK_ADDRESS, USB_LINK_FALLBACK)


def link_rank(address: str) -> int:
    """Which of a client's addresses to use when it answers on several: lower wins.

    A Deck that is on Wi-Fi and also plugged in by cable answers on both; the cable is
    the link to use."""
    return 0 if is_usb_address(address) else 1


def link_allowed(address: str, mode: str) -> bool:
    """May a stream use this address under the chosen link mode?"""
    if mode == "usb":
        return is_usb_address(address)
    if mode == "network":
        return not is_usb_address(address)
    return True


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
    addresses: Tuple[str, ...] = ()  # every address this client currently answers on, the cable's first

    @property
    def title(self) -> str:
        title = self.name or self.address
        if self.model and self.model not in title:
            title = "%s (%s)" % (title, self.model)
        return title

    @property
    def label(self) -> str:
        return "%s - %s%s" % (self.title, self.address, ", USB" if is_usb_address(self.address) else "")

    @property
    def on_cable(self) -> bool:
        return any(is_usb_address(a) for a in self.addresses or (self.address,))

    @property
    def on_network(self) -> bool:
        return any(not is_usb_address(a) for a in self.addresses or (self.address,))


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

    devices: Dict[Tuple[str, str], Device] = {}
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
                    # one client may answer on several of its addresses: all of them are kept
                    devices[(device.instance or device.address, device.address)] = device
    finally:
        for s in sockets:
            s.close()
    return list(devices.values())


class Scanner:
    """Background thread that keeps a list of the clients currently reachable."""

    def __init__(self, on_change: Optional[Callable[[List[Device]], None]] = None) -> None:
        self._on_change = on_change
        self._seen: Dict[str, Dict[str, Device]] = {}  # client (its instance id) -> address -> newest answer
        self._network: Dict[str, str] = {}              # client -> the network address in use for it
        self.link_mode = "auto"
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

    def devices(self, mode: Optional[str] = None) -> List[Device]:
        """One entry per client, at the address to stream to under the link mode; clients that
        cannot be reached that way (no cable in "usb" mode, only the cable in "network" mode)
        are left out."""
        with self._lock:
            picked = [self._pick(key, mode or self.link_mode) for key in self._seen]
        return sorted((d for d in picked if d is not None), key=lambda d: (d.name, d.address))

    def known(self) -> List[Device]:
        """One entry per client whatever the link mode - what there is to show."""
        with self._lock:
            picked = [self._pick(key, "auto") for key in self._seen]
        return sorted((d for d in picked if d is not None), key=lambda d: (d.name, d.address))

    def _pick(self, key: str, mode: str) -> Optional[Device]:
        answers = self._seen.get(key) or {}
        cable = sorted((a for a in answers if is_usb_address(a)), key=lambda a: a != USB_LINK_ADDRESS)
        network = [a for a in answers if not is_usb_address(a)]
        if network:
            # Stay with the network address in use: no hopping between Wi-Fi and a dock's Ethernet.
            current = self._network.get(key)
            if current not in network:
                current = self._network[key] = network[0]
            network = [current] + [a for a in network if a != current]
        if mode != "network" and cable:
            address = cable[0]
        elif mode != "usb" and network:
            address = network[0]
        else:
            return None
        return replace(answers[address], addresses=tuple(cable + network))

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

    def _view(self) -> list:
        """What listeners care about: who is there, on which addresses, in which state."""
        view = []
        for key in sorted(self._seen):
            device = self._pick(key, "auto")
            if device is not None:
                view.append((key, device.addresses, device.state, device.name))
        return view

    def _merge(self, found: List[Device]) -> None:
        now = time.monotonic()
        with self._lock:
            before = self._view()
            for device in found:
                self._seen.setdefault(device.instance or device.address, {})[device.address] = device
            for key in list(self._seen):
                answers = self._seen[key]
                for address in [a for a, d in answers.items() if now - d.last_seen > DEVICE_TTL]:
                    del answers[address]       # e.g. the cable was unplugged: that address went quiet
                if not answers:
                    del self._seen[key]
                    self._network.pop(key, None)
            after = self._view()
        if before != after and self._on_change:
            self._on_change(self.known())


if __name__ == "__main__":  # manual check: python -m deckdisplay_host.discovery
    for found_device in probe_once(wait=1.0):
        print(found_device)
    sys.exit(0)
