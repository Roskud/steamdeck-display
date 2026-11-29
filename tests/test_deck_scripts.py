"""Tests for the helper scripts that ship in the Steam Deck package."""
import importlib.util
import os
import socket
import struct
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DECK = os.path.join(ROOT, "deck")


def _load_dhcp():
    spec = importlib.util.spec_from_file_location("dhcp_mini", os.path.join(DECK, "dhcp-mini.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _request(kind, xid=0x12345678, mac=b"\x02\x11\x22\x33\x44\x55", options=b"", ciaddr=b"\0\0\0\0", flags=0x8000):
    header = struct.pack("!BBBBIHH", 1, 1, 6, 0, xid, 0, flags) + ciaddr + b"\0" * 12 + mac + b"\0" * 10 + b"\0" * 192
    return header + b"\x63\x82\x53\x63" + bytes([53, 1, kind]) + options + b"\xff"


def _options(reply):
    return _load_dhcp().parse_options(reply[240:])


SERVER, CLIENT, MASK = "10.77.77.2", "10.77.77.1", "255.255.255.252"


def test_dhcp_offers_and_acknowledges_the_single_address():
    dhcp = _load_dhcp()
    offer = dhcp.build_reply(_request(dhcp.DISCOVER), SERVER, CLIENT, MASK)
    assert offer[0] == 2 and offer[4:8] == struct.pack("!I", 0x12345678)       # a reply to our transaction
    assert offer[16:20] == socket.inet_aton(CLIENT)                             # "your address"
    assert offer[28:34] == b"\x02\x11\x22\x33\x44\x55" and offer[236:240] == dhcp.MAGIC
    assert struct.unpack("!H", offer[10:12])[0] == 0x8000                        # broadcast flag kept
    options = _options(offer)
    assert options[53] == bytes([dhcp.OFFER]) and options[54] == socket.inet_aton(SERVER)
    assert options[1] == socket.inet_aton(MASK) and struct.unpack("!I", options[51])[0] == dhcp.LEASE_SECONDS
    assert 3 not in options and 6 not in options, "no router and no DNS: the PC must keep its own internet route"
    assert len(offer) >= 300

    wanted = bytes([50, 4]) + socket.inet_aton(CLIENT) + bytes([54, 4]) + socket.inet_aton(SERVER)
    ack = dhcp.build_reply(_request(dhcp.REQUEST, options=wanted), SERVER, CLIENT, MASK)
    assert _options(ack)[53] == bytes([dhcp.ACK]) and ack[16:20] == socket.inet_aton(CLIENT)


def test_dhcp_refuses_other_addresses_and_ignores_noise():
    dhcp = _load_dhcp()
    other = bytes([50, 4]) + socket.inet_aton("192.168.1.77")
    nak = dhcp.build_reply(_request(dhcp.REQUEST, options=other), SERVER, CLIENT, MASK)
    assert _options(nak)[53] == bytes([dhcp.NAK]) and nak[16:20] == b"\0\0\0\0"
    foreign_server = bytes([54, 4]) + socket.inet_aton("192.168.1.1")
    assert dhcp.build_reply(_request(dhcp.REQUEST, options=foreign_server), SERVER, CLIENT, MASK) is None
    assert dhcp.build_reply(_request(dhcp.RELEASE), SERVER, CLIENT, MASK) is None
    assert dhcp.build_reply(b"\x01" * 100, SERVER, CLIENT, MASK) is None
    assert dhcp.build_reply(b"\x02" + _request(dhcp.DISCOVER)[1:], SERVER, CLIENT, MASK) is None  # not a request
    renew = dhcp.build_reply(_request(dhcp.REQUEST, ciaddr=socket.inet_aton(CLIENT)), SERVER, CLIENT, MASK)
    assert _options(renew)[53] == bytes([dhcp.ACK])


@pytest.mark.skipif(sys.platform == "win32", reason="shell scripts")
@pytest.mark.parametrize("script", ["deckdisplay.sh", "install.sh", "uninstall.sh", "usb-gadget.sh", "package.sh"])
def test_shell_scripts_parse(script):
    path = os.path.join(DECK, script)
    assert os.access(path, os.X_OK), "%s must be executable" % script
    assert subprocess.run(["bash", "-n", path], capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="shell scripts")
def test_usb_gadget_script_explains_itself_and_reports_status():
    script = os.path.join(DECK, "usb-gadget.sh")
    usage = subprocess.run([script], capture_output=True, text=True)
    assert usage.returncode == 64 and "install" in usage.stdout and "DRD" in usage.stdout
    status = subprocess.run([script, "status"], capture_output=True, text=True)
    assert status.returncode == 0 and "USB link" in status.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux")
def test_installer_installs_into_the_home_directory_and_uninstalls(tmp_path):
    """Runs the real installer against a fake home directory with a stand-in client binary."""
    package = tmp_path / "DeckDisplay-SteamDeck"
    package.mkdir()
    for name in ("deckdisplay.sh", "install.sh", "uninstall.sh", "usb-gadget.sh", "dhcp-mini.py"):
        target = package / name
        target.write_bytes(open(os.path.join(DECK, name), "rb").read())
        target.chmod(0o755)
    client = package / "deckdisplay-client"
    client.write_text("#!/bin/sh\necho 9.9.9\n")
    client.chmod(0o755)
    (package / "icon.png").write_bytes(b"png")
    (package / "VERSION").write_text("9.9.9\n")
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "XDG_DATA_HOME": str(home / ".local/share")}
    if os.geteuid() == 0:
        pytest.skip("the installer refuses to run as root")
    # start_new_session: no controlling terminal, as when run from a desktop icon - the
    # installer must then neither hang on its USB question nor fail.
    done = subprocess.run(["bash", str(package / "install.sh")], env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "usb-gadget.sh install" in done.stdout, "the way to enable the USB cable link must be shown"
    prefix = home / ".local/share/deckdisplay"
    assert (prefix / "deckdisplay-client").exists() and os.access(prefix / "deckdisplay.sh", os.X_OK)
    entry = (home / ".local/share/applications/deckdisplay.desktop").read_text()
    assert 'Exec="%s/deckdisplay.sh"' % prefix in entry and "Name=DeckDisplay" in entry
    assert (home / "Desktop/DeckDisplay.desktop").exists()
    assert "9.9.9 is installed" in done.stdout

    gone = subprocess.run(["bash", str(prefix / "uninstall.sh")], env=env, capture_output=True, text=True)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert not prefix.exists() and not (home / "Desktop/DeckDisplay.desktop").exists()
