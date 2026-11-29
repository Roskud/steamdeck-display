"""The cable topology without a cable: a point-to-point link between two network namespaces.

A veth pair stands in for the USB link: one end is the "Deck" (10.77.77.2/30, running the
DHCP server from the Deck package), the other end is the "PC" in its own namespace with no
other network at all. This is exactly what the PC sees when a Steam Deck is plugged in by
cable, and checks that the PC end is given its address and that the host then finds the
client on its own and streams to it.

Needs root and iproute2; skipped otherwise. (tests/usb_link_e2e.sh does the same over the
kernel's virtual USB controller, with the real gadget script.)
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
NS, DECK_IF, PC_IF = "ddtestpc", "ddl0", "ddl1"


def _usable():
    if not sys.platform.startswith("linux") or os.geteuid() != 0 or not shutil.which("ip"):
        return False
    probe = subprocess.run(["ip", "link", "add", "ddprobe0", "type", "veth", "peer", "name", "ddprobe1"], capture_output=True)
    subprocess.run(["ip", "link", "del", "ddprobe0"], capture_output=True)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _usable(), reason="needs root, iproute2 and veth support")


def sh(*cmd, check=True, **kw):
    return subprocess.run(list(cmd), check=check, capture_output=True, text=True, **kw)


@pytest.fixture
def link():
    sh("ip", "netns", "del", NS, check=False)
    sh("ip", "link", "del", DECK_IF, check=False)
    sh("ip", "netns", "add", NS)
    sh("ip", "link", "add", DECK_IF, "type", "veth", "peer", "name", PC_IF)
    sh("ip", "link", "set", PC_IF, "netns", NS)
    sh("ip", "addr", "add", "10.77.77.2/30", "dev", DECK_IF)
    sh("ip", "link", "set", DECK_IF, "up")
    sh("ip", "netns", "exec", NS, "ip", "link", "set", "lo", "up")
    sh("ip", "netns", "exec", NS, "ip", "link", "set", PC_IF, "up")
    servers = []
    yield servers
    for proc in servers:
        proc.kill()
    sh("ip", "netns", "del", NS, check=False)
    sh("ip", "link", "del", DECK_IF, check=False)


def lease():
    done = sh("ip", "netns", "exec", NS, sys.executable, os.path.join(ROOT, "tests", "dhcp_probe.py"), PC_IF, check=False)
    assert done.returncode == 0, done.stderr
    return dict(item.split("=", 1) for item in done.stdout.split())


def test_built_in_dhcp_server_gives_the_pc_its_address(link):
    link.append(subprocess.Popen([sys.executable, os.path.join(ROOT, "deck", "dhcp-mini.py"), DECK_IF, "10.77.77.2",
                                  "10.77.77.1", "255.255.255.252"]))
    time.sleep(0.5)
    got = lease()
    assert got["address"] == "10.77.77.1" and got["netmask"] == "255.255.255.252" and got["server"] == "10.77.77.2"
    assert got["router"] == "-" and got["dns"] == "-", "offering a router or DNS would hijack the PC's internet access"
    assert int(got["lease"]) >= 3600


@pytest.mark.skipif(shutil.which("dnsmasq") is None, reason="dnsmasq is not installed")
def test_dnsmasq_with_the_scripts_options_gives_the_same_lease(link, tmp_path):
    # the same options usb-gadget.sh passes
    link.append(subprocess.Popen(["dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null", "--port=0",
                                  "--interface=" + DECK_IF, "--bind-interfaces",
                                  "--dhcp-range=10.77.77.1,10.77.77.1,255.255.255.252,12h", "--dhcp-option=3",
                                  "--dhcp-option=6", "--dhcp-authoritative",
                                  "--dhcp-leasefile=%s" % (tmp_path / "leases"), "--pid-file=%s" % (tmp_path / "pid")]))
    time.sleep(1.0)
    got = lease()
    assert (got["address"], got["netmask"], got["router"], got["dns"]) == ("10.77.77.1", "255.255.255.252", "-", "-")


@pytest.mark.skipif(not os.path.exists(CLIENT) or shutil.which("Xvfb") is None, reason="needs the built client and Xvfb")
def test_host_finds_the_client_over_the_link_and_streams(link, tmp_path):
    sh("ip", "netns", "exec", NS, "ip", "addr", "add", "10.77.77.1/30", "dev", PC_IF)
    assert sh("ip", "netns", "exec", NS, "ping", "-c", "1", "-W", "2", "10.77.77.2", check=False).returncode == 0

    xvfb = subprocess.Popen(["Xvfb", ":92", "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    link.append(xvfb)
    time.sleep(1.0)
    log = open(tmp_path / "client.log", "w")
    client = subprocess.Popen([CLIENT, "--windowed=1280x800", "--screenshot", str(tmp_path / "shot.bmp"),
                               "--screenshot-after", "45", "--test-timeout", "60"],
                              env=dict(os.environ, DISPLAY=":92"), stdout=subprocess.PIPE, stderr=log, text=True)
    link.append(client)
    time.sleep(1.2)

    # The PC namespace has nothing but this link, and the host is not told any address.
    host = sh("ip", "netns", "exec", NS, "env", "DECKDISPLAY_CONFIG_DIR=%s" % (tmp_path / "cfg"), sys.executable, "-m",
              "deckdisplay_host", "--headless", "--display", "test", "--fps", "30", "--duration", "45",
              "--exit-when-ended", cwd=os.path.join(ROOT, "host"), check=False, timeout=120)
    out, _ = client.communicate(timeout=30)
    client_log = (tmp_path / "client.log").read_text()

    result = next(json.loads(line[7:]) for line in host.stdout.splitlines() if line.startswith("RESULT "))
    assert result["streamed"] and result["ended"] == "client_quit", host.stderr[-2000:]
    assert "incoming connection from 10.77.77.1" in client_log, client_log
    rendered = int(out.split("rendered=")[1].split()[0])
    assert rendered >= 45
