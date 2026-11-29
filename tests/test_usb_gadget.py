"""Dry-run tests of deck/usb-gadget.sh against a fake /sys, /etc and /run.

The script takes every kernel path from DECKDISPLAY_SYSROOT, and `ip`, `dnsmasq`, `pgrep`
and `python3` are replaced by small stand-ins that record how they were called. This
checks the script's decisions (what it writes where, and when) on any Linux machine;
tests/usb_link_e2e.sh then runs it for real against the kernel's virtual USB controller.
"""
import os
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shell script")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(ROOT, "deck", "usb-gadget.sh")


class FakeSystem:
    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        for d in ("sys/kernel/config/usb_gadget", "sys/class/udc", "sys/class/usb_role", "sys/bus/platform/devices",
                  "sys/kernel/debug/usb", "etc", "run"):
            (self.root / d).mkdir(parents=True)
        (self.root / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")
        self.bin.mkdir()
        self.client_flag = tmp_path / "client-running"
        self.address_flag = tmp_path / "address-set"
        self._stub("ip", 'echo "ip $*" >> "%s"\n'
                         'case "$*" in\n'
                         '  *"addr show"*) [ -e "%s" ] && echo "    inet 10.77.77.2/30 scope global usb0" ;;\n'
                         '  *"addr replace"*) touch "%s" ;;\n'
                         'esac\nexit 0\n' % (self.log, self.address_flag, self.address_flag))
        self._stub("pgrep", '[ -e "%s" ]\n' % self.client_flag)
        self._stub("dnsmasq", 'echo "dnsmasq $*" >> "%s"\nexit 1\n' % self.log)        # "not usable": forces the built-in server
        self._stub("python3", 'echo "python3 $*" >> "%s"\nexec sleep 60\n' % self.log)  # stands in for dhcp-mini.py
        self.gadget = self.root / "sys/kernel/config/usb_gadget/deckdisplay"

    def _stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run(self, *args, env=None):
        full = dict(os.environ, DECKDISPLAY_SYSROOT=str(self.root), PATH="%s:/usr/bin:/bin" % self.bin, **(env or {}))
        return subprocess.run([SCRIPT, *args], env=full, capture_output=True, text=True, timeout=60)

    def add_udc(self, state="not attached", name="dwc3.1.auto"):
        d = self.root / "sys/class/udc" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "state").write_text(state + "\n")

    def state(self):
        text = (self.root / "run/deckdisplay/state").read_text()
        return dict(line.split("=", 1) for line in text.split())["state"]

    def calls(self):
        return self.log.read_text() if self.log.exists() else ""

    def cleanup(self):
        for pidfile in ("dhcp.pid", "dnsmasq.pid"):
            path = self.root / "run/deckdisplay" / pidfile
            if path.exists():
                subprocess.run(["kill", path.read_text().strip()], capture_output=True)


@pytest.fixture
def system(tmp_path):
    fake = FakeSystem(tmp_path)
    yield fake
    fake.cleanup()


def read(path):
    return path.read_text().strip()


def test_gadget_is_described_the_way_windows_expects(system):
    system.add_udc()
    done = system.run("start")
    assert done.returncode == 0, done.stderr
    g = system.gadget
    assert read(g / "idVendor") == "0x1d6b" and read(g / "idProduct") == "0x0104"
    assert (read(g / "bDeviceClass"), read(g / "bDeviceSubClass"), read(g / "bDeviceProtocol")) == ("0xEF", "0x02", "0x01")
    assert read(g / "strings/0x409/product") == "Steam Deck USB link"
    # Microsoft OS descriptors: Windows then binds its own network driver without asking
    assert read(g / "os_desc/use") == "1" and read(g / "os_desc/qw_sign") == "MSFT100" and read(g / "os_desc/b_vendor_code") == "0xcd"
    assert (g / "functions/ncm.usb0").is_dir(), "NCM is the preferred network function"
    assert os.path.islink(g / "configs/c.1/ncm.usb0") and os.path.islink(g / "os_desc/c.1")
    host, dev = read(g / "functions/ncm.usb0/host_addr"), read(g / "functions/ncm.usb0/dev_addr")
    assert host.startswith("02:") and dev.startswith("02:") and host != dev and len(host) == 17
    # stable across runs: derived from the machine id
    assert host == "02:%s:01" % ":".join(a + b for a, b in zip(*[iter(read(g / "strings/0x409/serialnumber")[:8])] * 2))
    assert read(g / "UDC") == "dwc3.1.auto", "the gadget must be attached to the controller"
    assert system.state() == "ready"


def test_network_and_dhcp_come_up_once_the_interface_exists(system):
    system.add_udc()
    system.run("start")
    assert "ip " not in system.calls(), "no interface yet: nothing to configure"
    (system.gadget / "functions/ncm.usb0/ifname").write_text("usb0\n")   # the kernel names it at bind time
    done = system.run("start")
    assert done.returncode == 0, done.stderr
    calls = system.calls()
    assert "ip link set usb0 up" in calls and "ip addr replace 10.77.77.2/30 dev usb0" in calls
    # dnsmasq was unusable, so the built-in server takes over: Deck address, PC address, netmask
    assert "dhcp-mini.py usb0 10.77.77.2 10.77.77.1 255.255.255.252" in calls
    assert "--dhcp-option=3" in calls and "--dhcp-option=6" in calls, "dnsmasq must be told not to offer a router or DNS"

    before = system.calls().count("dhcp-mini.py")
    system.run("start")                                # a later pass finds everything in place
    assert system.calls().count("dhcp-mini.py") == before, "the DHCP server must not be started twice"
    assert system.calls().count("addr replace") == 1, "the address must not be re-applied when it is already there"
    status = system.run("status").stdout
    assert "ready - plug the cable" in status and "usb0" in status


def test_placeholder_interface_name_is_not_used(system):
    system.add_udc()
    system.run("start")
    (system.gadget / "functions/ncm.usb0/ifname").write_text("usb%d\n")   # what the kernel shows before binding
    system.run("start")
    assert "ip link set" not in system.calls()


def test_state_reports_what_the_port_can_do(system):
    assert "host-only" in system.run("status").stdout and "DRD" in system.run("status").stdout
    system.run("start")
    assert system.state() == "no-controller"

    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()   # BIOS set to DRD, port currently a host
    system.run("start")
    assert system.state() == "host"

    system.add_udc()
    system.run("start")
    assert system.state() == "ready"

    system.add_udc("configured")                                      # the PC has enumerated the adapter
    system.run("start")
    assert system.state() == "connected"
    assert "connected to a PC" in system.run("status").stdout


def test_rndis_can_be_chosen_for_old_windows(system):
    system.add_udc()
    done = system.run("start", env={"DECKDISPLAY_USB_FUNCTION": "rndis"})
    assert done.returncode == 0, done.stderr
    assert (system.gadget / "functions/rndis.usb0").is_dir() and not (system.gadget / "functions/ncm.usb0").exists()


def _role_switch(system, role="host"):
    switch = system.root / "sys/class/usb_role/dwc3.1.auto-role-switch"
    switch.mkdir(parents=True)
    (switch / "role").write_text(role + "\n")
    return switch / "role"


def test_role_is_only_forced_while_the_client_runs_and_nothing_is_plugged_in(system):
    role = _role_switch(system)
    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()

    system.run("start")                                 # the client is not running: hands off
    assert read(role) == "host"

    hub = system.root / "sys/bus/platform/devices/dwc3.1.auto/xhci-hcd.2.auto/usb3"
    (hub / "3-1").mkdir(parents=True)                   # a dock or USB stick is plugged in
    system.client_flag.touch()
    system.run("start")
    assert read(role) == "host", "a port that is serving a USB device must be left alone"


def test_forced_role_is_given_back_when_the_client_exits(system):
    role = _role_switch(system)
    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()
    system.client_flag.touch()

    def kernel():                                       # the controller appears once the role is "device"
        deadline = time.time() + 10
        while time.time() < deadline:
            if read(role) == "device":
                system.add_udc()
                return
            time.sleep(0.05)

    thread = threading.Thread(target=kernel)
    thread.start()
    done = system.run("start")
    thread.join()
    assert done.returncode == 0, done.stderr
    assert read(role) == "device" and read(system.gadget / "UDC") == "dwc3.1.auto"
    assert system.state() == "ready"
    assert (system.root / "run/deckdisplay/forced").read_text().split()[:1] == ["role"]

    system.client_flag.unlink()
    system.run("start")
    assert read(role) == "host", "the port must go back to what it was before"
    assert not (system.root / "run/deckdisplay/forced").exists()


def test_a_port_that_cannot_switch_is_not_poked_every_second(system):
    role = _role_switch(system)
    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()
    system.client_flag.touch()
    first = system.run("start")                         # no controller ever appears
    assert "asking the USB-C port" in first.stdout
    assert read(role) == "host", "a failed attempt must be undone"
    second = system.run("start")
    assert "asking the USB-C port" not in second.stdout, "no retry until the client has been restarted"
    system.client_flag.unlink()
    system.run("start")
    system.client_flag.touch()
    assert "asking the USB-C port" in system.run("start").stdout


def test_install_copies_root_owned_files_and_a_service(system):
    done = system.run("install")
    assert done.returncode == 0, done.stderr
    etc = system.root / "etc/deckdisplay"
    assert os.access(etc / "usb-gadget.sh", os.X_OK) and (etc / "dhcp-mini.py").exists()
    unit = (system.root / "etc/systemd/system/deckdisplay-usb.service").read_text()
    # the service runs the copy in /etc, never the one in the user's home directory
    assert "ExecStart=/etc/deckdisplay/usb-gadget.sh run" in unit and "WantedBy=multi-user.target" in unit
    assert "/home/" not in unit
    gone = system.run("uninstall")
    assert gone.returncode == 0 and not etc.exists()


def test_service_loop_keeps_the_link_up(system):
    """`run` is what the service executes: it must notice the controller appearing later."""
    proc = subprocess.Popen([SCRIPT, "run"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=dict(os.environ, DECKDISPLAY_SYSROOT=str(system.root), DECKDISPLAY_USB_INTERVAL="0.1",
                                     PATH="%s:/usr/bin:/bin" % system.bin))
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not (system.root / "run/deckdisplay/state").exists():
            time.sleep(0.05)
        assert system.state() == "no-controller"
        system.add_udc()                                 # e.g. the dock was unplugged
        deadline = time.time() + 10
        while time.time() < deadline and system.state() != "ready":
            time.sleep(0.05)
        assert system.state() == "ready" and read(system.gadget / "UDC") == "dwc3.1.auto"
    finally:
        proc.terminate()
        assert proc.wait(timeout=10) == 0, "the loop must exit cleanly when the service is stopped"
