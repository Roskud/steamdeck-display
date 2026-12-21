"""Dry-run tests of deck/usb-gadget.sh against a fake /sys, /proc, /etc and /run.

The script takes every kernel path from DECKDISPLAY_SYSROOT, and `ip`, `dnsmasq`, `pgrep`,
`mkdir` and the packaged Rust DHCP helper use small stand-ins: they log how they were called,
and `mkdir` fills a new USB function directory with the entries the kernel would put
there. This checks the script's decisions (what it writes where, and when) on any Linux
machine; tests/usb_link_e2e.sh then runs it for real against a virtual USB cable.
"""
import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="shell script")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(ROOT, "deck", "usb-gadget.sh")
PC_MAC = "02:a7:a2:e8:8f:01"      # derived from the machine id below


class FakeSystem:
    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        self.bin = tmp_path / "bin"
        self.log = tmp_path / "calls.log"
        for d in ("sys/kernel/config/usb_gadget", "sys/class/udc", "sys/class/usb_role", "sys/class/net",
                  "sys/bus/platform/devices", "sys/kernel/debug/usb", "proc/sys/net/ipv6/conf", "etc", "run"):
            (self.root / d).mkdir(parents=True)
        (self.root / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")
        self.bin.mkdir()
        # Launch a staged package so the DHCP stub is next to the supervisor,
        # exactly where the installed script expects the real executable.
        package = tmp_path / "package"
        package.mkdir()
        self.script = package / "usb-gadget.sh"
        shutil.copy2(SCRIPT, self.script)
        self.dhcp = package / "deckdisplay-dhcp"
        self.dhcp.write_text('#!/bin/sh\necho "deckdisplay-dhcp $*" >> "%s"\nexec sleep 60\n' % self.log)
        self.dhcp.chmod(0o755)
        self.client_flag = tmp_path / "client-running"
        self.address_flag = tmp_path / "address-set"
        self.no_rndis_flag = tmp_path / "kernel-without-rndis"
        self.dnsmasq_flag = tmp_path / "dnsmasq-works"
        self.neighbours = tmp_path / "neighbours"          # what "ip neigh show" prints: who has spoken on the link
        self._stub("ip", 'echo "ip $*" >> "%s"\n'
                         'case "$*" in\n'
                         '  *"addr show"*) [ -e "%s" ] && echo "    inet 10.77.77.2/30 scope global usb0" ;;\n'
                         '  *"addr replace"*) touch "%s" ;;\n'
                         '  *"neigh show"*) [ -e "%s" ] && cat "%s" ;;\n'
                         'esac\nexit 0\n' % (self.log, self.address_flag, self.address_flag, self.neighbours,
                                              self.neighbours))
        self._stub("pgrep", '[ -e "%s" ]\n' % self.client_flag)
        # dnsmasq is "not usable" (which forces the built-in server) unless the flag file exists;
        # then it behaves like the real one: goes to the background and leaves its pid behind.
        self._stub("dnsmasq", 'echo "dnsmasq $*" >> "%s"\n'
                              '[ -e "%s" ] || exit 1\n'
                              'for arg in "$@"; do case "$arg" in --pid-file=*) pidfile="${arg#--pid-file=}" ;; esac; done\n'
                              'sleep 60 > /dev/null 2>&1 & echo $! > "$pidfile"\nexit 0\n' % (self.log, self.dnsmasq_flag))
        self._stub("python3", 'echo "python3 $*" >> "%s"\nexit 1\n' % self.log)  # not a release dependency
        # What the kernel does when a USB function directory is created.
        self._stub("mkdir", '/bin/mkdir "$@" || exit $?\n'
                            'for d in "$@"; do\n'
                            '  case "$d" in\n'
                            '    functions/rndis.usb0)\n'
                            '      if [ -e "%s" ]; then rmdir "$d"; exit 1; fi\n'
                            '      /bin/mkdir -p "$d/os_desc/interface.rndis"\n'
                            '      echo 02 > "$d/class"; echo 02 > "$d/subclass"; echo ff > "$d/protocol" ;;\n'
                            '    functions/ncm.usb0) /bin/mkdir -p "$d/os_desc/interface.ncm" ;;\n'
                            '    *) continue ;;\n'
                            '  esac\n'
                            '  echo "usb%%d" > "$d/ifname"\n'
                            'done\nexit 0\n' % self.no_rndis_flag)
        self.gadget = self.root / "sys/kernel/config/usb_gadget/deckdisplay"

    def _stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run(self, *args, env=None):
        full = dict(os.environ, DECKDISPLAY_SYSROOT=str(self.root), PATH="%s:/usr/bin:/bin" % self.bin, **(env or {}))
        return subprocess.run([self.script, *args], env=full, capture_output=True, text=True, timeout=60)

    def add_udc(self, state="not attached", name="dwc3.1.auto"):
        d = self.root / "sys/class/udc" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "state").write_text(state + "\n")

    def remove_udc(self, name="dwc3.1.auto"):
        d = self.root / "sys/class/udc" / name
        for entry in d.iterdir():
            entry.unlink()
        d.rmdir()

    def function(self):
        """The kind of adapter the gadget was built with."""
        return next(p.name.split(".")[0] for p in (self.gadget / "functions").iterdir())

    def add_interface(self, name="usb0", index=7):
        """The kernel creates the network interface when the gadget starts."""
        (self.gadget / "functions" / (self.function() + ".usb0") / "ifname").write_text(name + "\n")
        (self.root / "sys/class/net" / name).mkdir(exist_ok=True)
        (self.root / "sys/class/net" / name / "ifindex").write_text("%d\n" % index)
        conf = self.root / "proc/sys/net/ipv6/conf" / name
        conf.mkdir(exist_ok=True)
        if not (conf / "disable_ipv6").exists():
            (conf / "disable_ipv6").write_text("0\n")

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


def running(pid):
    """Is the process alive (a killed process nobody waits for stays listed as a zombie)?"""
    try:
        with open("/proc/%s/status" % pid) as status:
            return not any(line.startswith("State:") and "Z" in line.split()[1] for line in status)
    except OSError:
        return False


def test_the_adapter_is_rndis_described_the_way_windows_expects(system):
    system.add_udc()
    done = system.run("start")
    assert done.returncode == 0, done.stderr
    g = system.gadget
    assert read(g / "idVendor") == "0x1d6b" and read(g / "idProduct") == "0x0104"
    assert (read(g / "bDeviceClass"), read(g / "bDeviceSubClass"), read(g / "bDeviceProtocol")) == ("0xEF", "0x02", "0x01")
    assert read(g / "strings/0x409/product") == "Steam Deck USB link"
    rndis = g / "functions/rndis.usb0"
    assert rndis.is_dir() and not (g / "functions/ncm.usb0").exists(), "RNDIS is the default kind of adapter"
    # Two ways for Windows to bind its own driver without asking: the class of the function...
    assert (read(rndis / "class"), read(rndis / "subclass"), read(rndis / "protocol")) == ("e0", "01", "03")
    # ...and the Microsoft OS descriptors
    assert read(g / "os_desc/use") == "1" and read(g / "os_desc/qw_sign") == "MSFT100" and read(g / "os_desc/b_vendor_code") == "0xcd"
    assert read(rndis / "os_desc/interface.rndis/compatible_id") == "RNDIS"
    assert read(rndis / "os_desc/interface.rndis/sub_compatible_id") == "5162001"
    assert os.path.islink(g / "configs/c.1/rndis.usb0") and os.path.islink(g / "os_desc/c.1")
    host, dev = read(rndis / "host_addr"), read(rndis / "dev_addr")
    assert host == PC_MAC and dev == PC_MAC[:-2] + "02"
    # stable across runs: derived from the machine id
    assert host == "02:%s:01" % ":".join(a + b for a, b in zip(*[iter(read(g / "strings/0x409/serialnumber")[:8])] * 2))
    assert read(g / "UDC") == "dwc3.1.auto", "the gadget must be attached to the controller"
    assert system.state() == "ready"


def test_ncm_can_be_chosen_and_has_its_own_identity(system):
    system.add_udc()
    done = system.run("start", env={"DECKDISPLAY_USB_FUNCTION": "ncm"})
    assert done.returncode == 0, done.stderr
    g = system.gadget
    ncm = g / "functions/ncm.usb0"
    assert ncm.is_dir() and not (g / "functions/rndis.usb0").exists()
    assert read(g / "idProduct") == "0x0103", "Windows must not take the NCM adapter for the RNDIS one"
    assert read(ncm / "os_desc/interface.ncm/compatible_id") == "WINNCM"
    assert not (ncm / "os_desc/interface.ncm/sub_compatible_id").exists()

    # asking for the other kind later replaces the gadget instead of keeping the old one
    done = system.run("start", env={"DECKDISPLAY_USB_FUNCTION": "rndis"})
    assert done.returncode == 0, done.stderr
    assert (g / "functions/rndis.usb0").is_dir() and not ncm.exists() and read(g / "idProduct") == "0x0104"


def test_a_kernel_without_rndis_gets_ncm(system):
    system.no_rndis_flag.touch()
    system.add_udc()
    assert system.run("start").returncode == 0
    assert system.function() == "ncm" and system.state() == "ready"
    refused = system.run("stop") and system.run("start", env={"DECKDISPLAY_USB_FUNCTION": "rndis"})
    assert refused.returncode != 0 and "does not offer" in refused.stderr


def test_network_and_dhcp_come_up_once_the_interface_exists(system):
    system.add_udc()
    system.run("start")
    assert "ip " not in system.calls(), "no interface yet: nothing to configure"
    system.add_interface()                              # the kernel names it when the gadget starts
    done = system.run("start")
    assert done.returncode == 0, done.stderr
    calls = system.calls()
    assert "ip link set usb0 up" in calls and "ip addr replace 10.77.77.2/30 dev usb0" in calls
    # a self-assigned address too: a PC that got nothing from DHCP still reaches the Deck there.
    # It comes second and with the same scope: the first address is the one broadcasts are sent from.
    assert "ip addr replace 169.254.77.2/16 dev usb0\n" in calls and "scope link" not in calls
    assert calls.index("addr replace 10.77.77.2/30") < calls.index("addr replace 169.254.77.2/16")
    assert read(system.root / "proc/sys/net/ipv6/conf/usb0/disable_ipv6") == "1", "the link is IPv4 only"
    # dnsmasq was unusable, so the built-in server takes over: Deck address, PC address, netmask
    assert "deckdisplay-dhcp usb0 10.77.77.2 10.77.77.1 255.255.255.252" in calls
    assert "python3 " not in calls
    assert "--dhcp-option=3" in calls and "--dhcp-option=6" in calls, "dnsmasq must be told not to offer a router or DNS"
    assert "--dhcp-host=%s,10.77.77.1" % PC_MAC in calls, "the address must be reserved for the adapter itself"

    before = system.calls().count("deckdisplay-dhcp")
    system.run("start")                                # a later pass finds everything in place
    assert system.calls().count("deckdisplay-dhcp") == before, "the DHCP server must not be started twice"
    assert system.calls().count("addr replace") == 2, "the addresses must not be re-applied when they are already there"
    status = system.run("status").stdout
    assert "ready - plug the cable" in status and "usb0" in status


def test_dhcp_follows_the_interface_when_the_kernel_makes_a_new_one(system):
    system.dnsmasq_flag.touch()
    system.add_udc()
    system.run("start")
    system.add_interface(index=7)
    system.run("start")
    run = system.root / "run/deckdisplay"
    first = read(run / "dnsmasq.pid")
    assert system.calls().count("dnsmasq ") == 1 and "deckdisplay-dhcp" not in system.calls(), "dnsmasq is preferred"

    system.run("start")
    assert system.calls().count("dnsmasq ") == 1, "same interface: the server is left alone"

    system.add_interface(index=9)                       # same name, but a new interface
    system.address_flag.unlink()                        # ...which has no address yet
    system.run("start")
    assert system.calls().count("dnsmasq ") == 2, "a server bound to the old interface hears nothing"
    assert read(run / "dnsmasq.pid") != first
    assert not running(first), "the old server must be stopped"
    assert system.calls().count("addr replace") == 4


def test_status_tells_an_ordinary_user_the_truth(system):
    """`status` is run without sudo; it must still see a DHCP server that belongs to root."""
    system.add_udc("configured")
    system.run("start")
    system.add_interface()
    system.run("start")
    run = system.root / "run/deckdisplay"
    status = system.run("status").stdout
    assert "DHCP      : running (built-in), gives the PC 10.77.77.1" in status
    assert "not heard from yet" in status, "nobody has spoken on the link so far"

    # Process 1 always exists and (unless the tests run as root) may not be signalled by this user.
    subprocess.run(["kill", read(run / "dhcp.pid")])
    (run / "dhcp.pid").write_text("1\n")
    (run / "dhcp.log").write_text("serving 10.77.77.1 on usb0\nlease 10.77.77.1 02:a7:a2:e8:8f:01 DESKTOP-GAME\n")
    system.neighbours.write_text("10.77.77.1 lladdr 02:a7:a2:e8:8f:01 REACHABLE\n")
    status = system.run("status").stdout
    assert "DHCP      : running (built-in)" in status and "taken by DESKTOP-GAME (02:a7:a2:e8:8f:01)" in status
    assert "PC        : talking to the Deck from 10.77.77.1" in status

    # dnsmasq keeps its own list of leases; a PC without a name is still reported
    (run / "dhcp.log").unlink()
    (run / "dhcp.server").write_text("dnsmasq\n")
    (run / "dnsmasq.leases").write_text("1764500000 02:a7:a2:e8:8f:01 10.77.77.1 * 01:02:a7:a2:e8:8f:01\n")
    status = system.run("status").stdout
    assert "DHCP      : running (dnsmasq)" in status and "taken by a PC (02:a7:a2:e8:8f:01)" in status

    # the PC gave itself an address: say so, and that the link works anyway
    system.neighbours.write_text("10.77.77.1  FAILED\n169.254.20.7 lladdr 02:a7:a2:e8:8f:01 STALE\n")
    status = system.run("status").stdout
    assert "talking to the Deck from 169.254.20.7" in status and "did not take 10.77.77.1" in status

    # a service left over from an older version does not say which server it started
    (run / "dhcp.server").unlink()
    assert "DHCP      : running, gives the PC 10.77.77.1" in system.run("status").stdout

    (run / "dhcp.pid").unlink()
    status = system.run("status").stdout
    assert "DHCP      : NOT running" in status


def test_status_notices_a_service_left_behind_by_an_older_version(system):
    """The service runs its own copy of the script; updating the program must not leave it behind unnoticed."""
    assert system.run("install").returncode == 0
    assert "another version" not in system.run("status").stdout
    with open(system.root / "etc/deckdisplay/usb-gadget.sh", "a") as old:
        old.write("# an older version\n")
    status = system.run("status").stdout
    assert "another version" in status and "usb-gadget.sh install" in status


def test_placeholder_interface_name_is_not_used(system):
    system.add_udc()
    system.run("start")
    assert read(system.gadget / "functions/rndis.usb0/ifname") == "usb%d"   # what the kernel shows before starting
    system.run("start")
    assert "ip link set" not in system.calls()


def test_state_reports_what_the_port_can_do(system):
    assert "host-only" in system.run("status").stdout and "DRD" in system.run("status").stdout
    system.run("start")
    assert system.state() == "no-controller"

    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()   # BIOS set to DRD, port currently a host
    system.run("start")
    assert system.state() == "host"
    assert not system.gadget.exists(), "there is nothing to build a gadget on yet"

    system.add_udc()
    system.run("start")
    assert system.state() == "ready"

    system.add_udc("configured")                                      # the PC has enumerated the adapter
    system.run("start")
    assert system.state() == "connected"
    assert "connected to a PC" in system.run("status").stdout


def test_the_gadget_is_built_anew_each_time_the_port_becomes_a_device_again(system):
    (system.root / "sys/bus/platform/devices/dwc3.1.auto").mkdir()
    system.add_udc()
    system.run("start")
    system.add_interface()
    system.run("start")
    marker = system.gadget / "built-first"
    marker.touch()
    assert "deckdisplay-dhcp" in system.calls()
    pid = read(system.root / "run/deckdisplay/dhcp.pid")
    assert running(pid)

    system.remove_udc()                                  # a dock is plugged in: the port is a USB host now
    system.run("start")
    assert system.state() == "host"
    assert not system.gadget.exists(), "nothing of the old gadget may linger"
    assert not running(pid), "its DHCP server goes with it"

    system.add_udc()                                     # the dock is gone again
    system.run("start")
    assert system.state() == "ready" and read(system.gadget / "UDC") == "dwc3.1.auto"
    assert not marker.exists(), "a fresh gadget, not the old one"


def test_a_gadget_the_kernel_does_not_start_is_never_started_twice(system):
    system.add_udc()
    (system.root / "sys/class/udc/dwc3.1.auto/function").write_text("")   # the kernel: no gadget is running here
    done = system.run("start")
    assert "did not start the gadget" in done.stdout
    assert not system.gadget.exists(), "a gadget the kernel refused must be thrown away, not kept for a retry"
    assert system.state() == "failed"
    assert "dmesg" in system.run("status").stdout

    # the service loop does not hammer the kernel with attempts
    proc = subprocess.Popen([system.script, "run"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            env=dict(os.environ, DECKDISPLAY_SYSROOT=str(system.root), DECKDISPLAY_USB_INTERVAL="0.02",
                                     PATH="%s:/usr/bin:/bin" % system.bin))
    time.sleep(1.5)
    proc.terminate()
    out = proc.communicate(timeout=10)[0]
    assert 1 <= out.count("did not start the gadget") <= 4, out

    # once the kernel accepts it, the state is good again
    (system.root / "sys/class/udc/dwc3.1.auto/function").write_text("deckdisplay\n")
    system.run("start")
    assert system.state() == "ready" and system.gadget.exists()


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


def test_missing_dhcp_helper_leaves_an_existing_service_intact(system):
    etc = system.root / "etc/deckdisplay"
    etc.mkdir()
    existing = etc / "usb-gadget.sh"
    existing.write_text("existing supervisor")
    system.dhcp.unlink()
    done = system.run("install")
    assert done.returncode != 0 and "deckdisplay-dhcp" in done.stderr
    assert existing.read_text() == "existing supervisor"


def test_install_copies_root_owned_files_and_a_service(system):
    etc = system.root / "etc/deckdisplay"
    etc.mkdir()
    legacy = etc / "dhcp-mini.py"
    legacy.touch()
    done = system.run("install")
    assert done.returncode == 0, done.stderr
    assert os.access(etc / "usb-gadget.sh", os.X_OK)
    assert os.access(etc / "deckdisplay-dhcp", os.X_OK)
    assert (etc / "deckdisplay-dhcp").read_bytes() == system.dhcp.read_bytes()
    assert not legacy.exists()
    unit_file = system.root / "etc/systemd/system/deckdisplay-usb.service"
    unit = unit_file.read_text()
    # the service runs the copy in /etc, never the one in the user's home directory
    assert "ExecStart=/etc/deckdisplay/usb-gadget.sh run" in unit and "WantedBy=multi-user.target" in unit
    assert "/home/" not in unit
    assert "DECKDISPLAY_USB_FUNCTION" not in unit, "by default the script decides (RNDIS)"
    gone = system.run("uninstall")
    assert gone.returncode == 0 and not etc.exists() and not unit_file.exists()

    for option in ("ncm", "rndis"):
        assert system.run("install", "--" + option).returncode == 0
        assert "Environment=DECKDISPLAY_USB_FUNCTION=%s\n" % option in unit_file.read_text(), "the choice must survive reboots"
    wrong = system.run("install", "--bogus")
    assert wrong.returncode != 0 and "unknown option" in wrong.stderr


def test_service_loop_keeps_the_link_up(system):
    """`run` is what the service executes: it must notice the controller appearing later."""
    proc = subprocess.Popen([system.script, "run"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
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
