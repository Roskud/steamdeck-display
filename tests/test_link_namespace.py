"""The cable topology without a cable: a point-to-point link between two network namespaces.

A veth pair stands in for the USB link. One end is the "Deck": deck/usb-gadget.sh gives it
its address and starts the DHCP server exactly as it does for the real USB interface - only
the kernel's USB gadget tree is a stand-in directory here. The other end is the "PC" in its
own namespace, with no other network at all, the adapter's hardware address, and the
reverse-path filter that Ubuntu turns on. This checks that the PC end is given its address
however it asks, and that the host then finds the client on its own and streams to it.

Needs root and iproute2; skipped otherwise. (tests/usb_link_e2e.sh does the same over a
virtual USB cable, with the kernel's real USB gadget.)
"""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CLIENT = os.environ.get("DECKDISPLAY_CLIENT") or os.path.join(ROOT, "client", "build", "deckdisplay-client")
SCRIPT = os.path.join(ROOT, "deck", "usb-gadget.sh")
DHCP = os.environ.get("DECKDISPLAY_DHCP_BIN") or os.path.join(ROOT, "client", "build", "release", "deckdisplay-dhcp")
NS, DECK_IF, PC_IF = "ddtestpc", "ddl0", "ddl1"


def _usable():
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or not shutil.which("ip"):
        return False
    probe = subprocess.run(["ip", "link", "add", "ddprobe0", "type", "veth", "peer", "name", "ddprobe1"], capture_output=True)
    subprocess.run(["ip", "link", "del", "ddprobe0"], capture_output=True)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _usable(), reason="needs root, iproute2 and veth support")
SERVERS = pytest.mark.parametrize("server", [
    "builtin",
    pytest.param("dnsmasq", marks=pytest.mark.skipif(shutil.which("dnsmasq") is None, reason="dnsmasq is not installed"))])


def sh(*cmd, check=True, **kw):
    return subprocess.run(list(cmd), check=check, capture_output=True, text=True, **kw)


class Link:
    """The veth pair, the PC's namespace and the Deck side as usb-gadget.sh sets it up."""

    def __init__(self, tmp_path):
        assert os.access(DHCP, os.X_OK), "build the Rust DHCP helper before running the root veth suite"
        package = tmp_path / "package"
        package.mkdir()
        self.script = package / "usb-gadget.sh"
        shutil.copy2(SCRIPT, self.script)
        shutil.copy2(DHCP, package / "deckdisplay-dhcp")
        self.root = tmp_path / "root"
        for d in ("sys/kernel/config/usb_gadget", "sys/class/udc/virtual.0", "proc/sys/net/ipv6", "etc", "run"):
            (self.root / d).mkdir(parents=True)
        (self.root / "sys/class/udc/virtual.0/state").write_text("configured\n")
        (self.root / "etc/machine-id").write_text("00112233445566778899aabbccddeeff\n")
        # the network side is the real thing
        os.symlink("/sys/class/net", self.root / "sys/class/net")
        os.symlink("/proc/sys/net/ipv6/conf", self.root / "proc/sys/net/ipv6/conf")
        self.gadget = self.root / "sys/kernel/config/usb_gadget/deckdisplay"
        self.processes = []

    def cable(self):
        """(Re)creates the two ends; the PC end gets the adapter's hardware address once it is known."""
        sh("ip", "netns", "del", NS, check=False)
        sh("ip", "link", "del", DECK_IF, check=False)
        sh("ip", "netns", "add", NS)
        sh("ip", "link", "add", DECK_IF, "type", "veth", "peer", "name", PC_IF)
        sh("ip", "link", "set", PC_IF, "netns", NS)
        sh("ip", "netns", "exec", NS, "ip", "link", "set", "lo", "up")
        host_addr = self.gadget / "functions/rndis.usb0/host_addr"
        if host_addr.exists():
            sh("ip", "netns", "exec", NS, "ip", "link", "set", PC_IF, "address", host_addr.read_text().strip())
        sh("ip", "netns", "exec", NS, "ip", "link", "set", PC_IF, "up")
        # Ubuntu's default, and stricter than no filtering: answers from an address the PC has
        # no route to yet are dropped by its IP stack, as they would be on a real machine.
        for name in ("all", "default", PC_IF):
            sh("ip", "netns", "exec", NS, "sysctl", "-qw", "net.ipv4.conf.%s.rp_filter=2" % name, check=False)

    def deck(self, server):
        """One pass of the Deck's service: the same code that runs on a Steam Deck."""
        env = dict(os.environ, DECKDISPLAY_SYSROOT=str(self.root), DECKDISPLAY_DHCP=server)
        done = subprocess.run([self.script, "start"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        assert done.returncode == 0, done.stderr

    def up(self, server):
        self.cable()
        self.deck(server)                               # builds the gadget; there is no interface yet
        (self.gadget / "functions/rndis.usb0/ifname").write_text(DECK_IF + "\n")   # the kernel would say "usb0"
        self.cable()                                    # now with the adapter's hardware address
        self.deck(server)                               # address and DHCP
        time.sleep(0.7)
        assert "inet 10.77.77.2/30" in sh("ip", "-4", "addr", "show", "dev", DECK_IF).stdout

    def lease(self, *flags):
        done = sh("ip", "netns", "exec", NS, sys.executable, os.path.join(ROOT, "tests", "dhcp_probe.py"), *flags, PC_IF,
                  check=False)
        assert done.returncode == 0, done.stderr
        return dict(item.split("=", 1) for item in done.stdout.split())

    def close(self):
        for proc in self.processes:
            proc.kill()
        subprocess.run([self.script, "stop"], env=dict(os.environ, DECKDISPLAY_SYSROOT=str(self.root)), capture_output=True)
        sh("ip", "netns", "del", NS, check=False)
        sh("ip", "link", "del", DECK_IF, check=False)


@pytest.fixture
def link(tmp_path):
    link = Link(tmp_path)
    yield link
    link.close()


@SERVERS
@pytest.mark.parametrize("mode", ["broadcast", "unicast"])
def test_the_pc_is_given_its_address(link, server, mode):
    """`unicast` is how Windows asks, `broadcast` how most other clients do."""
    link.up(server)
    got = link.lease("--" + mode)
    assert got["address"] == "10.77.77.1" and got["netmask"] == "255.255.255.252" and got["server"] == "10.77.77.2"
    assert got["router"] == "-" and got["dns"] == "-", "offering a router or DNS would hijack the PC's internet access"
    assert int(got["lease"]) >= 3600
    assert got["from"] == "10.77.77.2", "the answer must come from the server's address, not from the spare one"


def test_the_main_address_stays_the_first_on_the_interface(link):
    """Broadcasts leave from the first address of an interface - also those of a DHCP server that does not choose."""
    link.up("builtin")
    listed = [line.split()[1] for line in sh("ip", "-4", "-o", "addr", "show", "dev", DECK_IF).stdout.splitlines()
              for line in [line[line.index("inet"):]]]
    assert listed == ["10.77.77.2/30", "169.254.77.2/16"]


def test_the_built_in_dhcp_server_answers_from_its_own_address_whatever_the_order(link):
    link.up("builtin")
    sh("ip", "addr", "del", "10.77.77.2/30", "dev", DECK_IF)        # now the spare address is the first one
    sh("ip", "addr", "add", "10.77.77.2/30", "dev", DECK_IF)
    assert sh("ip", "-4", "-o", "addr", "show", "dev", DECK_IF).stdout.index("169.254.77.2") \
        < sh("ip", "-4", "-o", "addr", "show", "dev", DECK_IF).stdout.index("10.77.77.2")
    got = link.lease()
    assert got["address"] == "10.77.77.1" and got["from"] == "10.77.77.2"


@SERVERS
def test_every_system_on_the_pc_gets_the_one_address_at_once(link, server):
    """The same adapter, seen by Windows, by Linux and by a system that sends no identifier."""
    link.up(server)
    mac = (link.gadget / "functions/rndis.usb0/host_addr").read_text().strip().replace(":", "")
    for client_id in ("01" + mac, "ff00112233000100012b0f1e2d" + mac, None):
        started = time.time()
        got = link.lease(*(["--client-id=" + client_id] if client_id else []))
        assert got["address"] == "10.77.77.1", "refused for %s" % (client_id or "no identifier")
        assert time.time() - started < 5, "the address must be handed out without waiting for an old lease to run out"


@SERVERS
def test_dhcp_keeps_working_when_the_interface_is_made_anew(link, server):
    """Newer kernels create the Deck's USB interface afresh when the port becomes a device again."""
    link.up(server)
    assert link.lease()["address"] == "10.77.77.1"
    link.cable()                                        # same names, new interfaces
    link.deck(server)                                   # the next pass of the service
    time.sleep(0.7)
    assert link.lease()["address"] == "10.77.77.1"


@pytest.mark.skipif(not os.path.exists(CLIENT) or shutil.which("Xvfb") is None, reason="needs the built client and Xvfb")
@pytest.mark.parametrize("pc_address", ["from DHCP", "self-assigned"])
def test_host_finds_the_client_over_the_link_and_streams(link, tmp_path, pc_address):
    if pc_address == "from DHCP":
        link.up("auto")
        assert link.lease("--unicast")["address"] == "10.77.77.1"
        pc, deck = "10.77.77.1", "10.77.77.2"
        sh("ip", "netns", "exec", NS, "ip", "addr", "add", pc + "/30", "dev", PC_IF)
    else:
        # A PC that got no answer from a DHCP server gives itself an address in 169.254.x.x
        # (this is what Windows does). The Deck is reachable all the same, at its spare address.
        link.up("none")
        pc, deck = "169.254.20.7", "169.254.77.2"
        sh("ip", "netns", "exec", NS, "ip", "addr", "add", pc + "/16", "dev", PC_IF)
    assert sh("ip", "netns", "exec", NS, "ping", "-c", "1", "-W", "2", deck, check=False).returncode == 0

    xvfb = subprocess.Popen(["Xvfb", ":92", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    link.processes.append(xvfb)
    time.sleep(1.0)
    log = open(tmp_path / "client.log", "w")
    client = subprocess.Popen([CLIENT, "--windowed=1280x800", "--screenshot", str(tmp_path / "shot.bmp"),
                               "--screenshot-after", "45", "--test-timeout", "60"],
                              env=dict(os.environ, DISPLAY=":92"), stdout=subprocess.PIPE, stderr=log, text=True)
    link.processes.append(client)
    time.sleep(1.2)

    # The PC namespace has nothing but this link, and the host is not told any address.
    host = sh("ip", "netns", "exec", NS, "env", "DECKDISPLAY_CONFIG_DIR=%s" % (tmp_path / "cfg"), sys.executable, "-m",
              "deckdisplay_host", "--headless", "--display", "test", "--fps", "30", "--duration", "45",
              "--exit-when-ended", cwd=os.path.join(ROOT, "host"), check=False, timeout=120)
    out, _ = client.communicate(timeout=30)
    client_log = (tmp_path / "client.log").read_text()

    result = next(json.loads(line[7:]) for line in host.stdout.splitlines() if line.startswith("RESULT "))
    assert result["streamed"] and result["ended"] == "client_quit", host.stderr[-2000:]
    assert "incoming connection from %s" % pc in client_log, client_log
    assert result["link"] == "usb" and result["address"] == deck, "the client did not report the cable link"
    assert 'over usb' in client_log
    rendered = int(out.split("rendered=")[1].split()[0])
    assert rendered >= 45
