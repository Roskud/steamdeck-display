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


def test_dhcp_reports_who_took_the_address():
    """One line per granted lease, which `usb-gadget.sh status` shows to the user."""
    dhcp = _load_dhcp()
    wanted = bytes([50, 4]) + socket.inet_aton(CLIENT) + bytes([54, 4]) + socket.inet_aton(SERVER)
    named = _request(dhcp.REQUEST, options=wanted + bytes([12, 12]) + b"DESKTOP-GAME")
    ack = dhcp.build_reply(named, SERVER, CLIENT, MASK)
    assert dhcp.lease_line(named, ack, CLIENT) == "lease %s 02:11:22:33:44:55 DESKTOP-GAME" % CLIENT
    nameless = _request(dhcp.REQUEST, options=wanted)
    assert dhcp.lease_line(nameless, dhcp.build_reply(nameless, SERVER, CLIENT, MASK), CLIENT).endswith(" *")
    discover = _request(dhcp.DISCOVER)
    assert dhcp.lease_line(discover, dhcp.build_reply(discover, SERVER, CLIENT, MASK), CLIENT) == "", "an offer is no lease yet"
    odd = _request(dhcp.REQUEST, options=wanted + bytes([12, 9]) + b"bad name\n")
    assert dhcp.lease_line(odd, dhcp.build_reply(odd, SERVER, CLIENT, MASK), CLIENT).split()[-1] == "badname"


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
@pytest.mark.parametrize("usb_mode", [None, "ncm", "rndis"])
def test_installer_installs_into_the_home_directory_and_uninstalls(tmp_path, usb_mode):
    """Runs the real installer against a fake home directory with a stand-in client binary."""
    package = tmp_path / "DeckDisplay-SteamDeck"
    package.mkdir()
    for name in ("deckdisplay.sh", "install.sh", "uninstall.sh", "usb-gadget.sh"):
        target = package / name
        target.write_bytes(open(os.path.join(DECK, name), "rb").read())
        target.chmod(0o755)
    client = package / "deckdisplay-client"
    client.write_text("#!/bin/sh\necho 9.9.9\n")
    client.chmod(0o755)
    (package / "icon.png").write_bytes(b"png")
    for helper in ("deckdisplay-maintenance", "deckdisplay-dhcp"):
        (package / helper).write_text("#!/bin/sh\necho 9.9.9\n")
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

    # An update over an installation that has the USB link: its service runs a root-owned
    # copy of the script, so the installer brings that up to date too, without being asked
    # to and without changing the kind of adapter that was chosen.
    sysroot = tmp_path / "sysroot"
    unit = sysroot / "etc/systemd/system/deckdisplay-usb.service"
    unit.parent.mkdir(parents=True)
    configured_mode = "Environment=DECKDISPLAY_USB_FUNCTION=%s\n" % usb_mode if usb_mode else ""
    unit.write_text("[Service]\n" + configured_mode + "ExecStart=/etc/deckdisplay/usb-gadget.sh run\n")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "sudo").write_text('#!/bin/sh\necho "$@" >> "%s"\nexec "$@"\n' % (tmp_path / "sudo.log"))
    (tools / "sudo").chmod(0o755)
    env.update(PATH="%s:/usr/bin:/bin" % tools, DECKDISPLAY_SYSROOT=str(sysroot))
    again = subprocess.run(["bash", str(package / "install.sh")], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert again.returncode == 0, again.stdout + again.stderr
    selected_option = ["--" + usb_mode] if usb_mode else []
    assert (tmp_path / "sudo.log").read_text().split() == [str(prefix / "usb-gadget.sh"), "install", *selected_option]
    assert [line for line in unit.read_text().splitlines() if line.startswith("Environment=DECKDISPLAY_USB_FUNCTION=")] == (
        [configured_mode.rstrip()] if usb_mode else []
    )
    assert os.access(sysroot / "etc/deckdisplay/usb-gadget.sh", os.X_OK)

    refused = subprocess.run(["bash", str(package / "install.sh"), "--no-usb"], env=env, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert refused.returncode == 0 and len((tmp_path / "sudo.log").read_text().splitlines()) == 1, "--no-usb must be respected"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux")
def test_uninstalling_from_anywhere_and_in_russian(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("the scripts refuse to run as root")
    package = tmp_path / "DeckDisplay-SteamDeck"
    package.mkdir()
    for name in ("deckdisplay.sh", "install.sh", "uninstall.sh", "usb-gadget.sh"):
        target = package / name
        target.write_bytes(open(os.path.join(DECK, name), "rb").read())
        target.chmod(0o755)
    client = package / "deckdisplay-client"
    client.write_text("#!/bin/sh\necho 9.9.9\n")
    client.chmod(0o755)
    (package / "icon.png").write_bytes(b"png")
    for helper in ("deckdisplay-maintenance", "deckdisplay-dhcp"):
        (package / helper).write_text("#!/bin/sh\necho 9.9.9\n")
    (package / "VERSION").write_text("9.9.9\n")
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    state = home / ".local/state/deckdisplay"
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "XDG_DATA_HOME": str(home / ".local/share"),
           "DECKDISPLAY_SYSROOT": str(tmp_path / "sysroot")}
    run = dict(env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, start_new_session=True, timeout=60)
    assert subprocess.run(["bash", str(package / "install.sh"), "--no-usb"], **run).returncode == 0
    prefix = home / ".local/share/deckdisplay"
    state.mkdir(parents=True)
    (state / "client.log").write_text("log")

    # the one-liner: install.sh --uninstall hands over to the installed uninstall.sh
    gone = subprocess.run(["bash", str(package / "install.sh"), "--uninstall"], **dict(run, env=dict(env, LANG="ru_RU.UTF-8")))
    assert gone.returncode == 0, gone.stdout + gone.stderr
    assert "DeckDisplay удалён" in gone.stdout and "библиотеки" in gone.stdout
    assert not prefix.exists() and not state.exists()
    assert not (home / ".local/share/applications/deckdisplay.desktop").exists()
    assert not (home / "Desktop/DeckDisplay.desktop").exists()
    again = subprocess.run(["bash", str(package / "install.sh"), "--uninstall"], **run)
    assert again.returncode == 0 and "not installed" in again.stdout

    # uninstall.sh never deletes a folder that is not a DeckDisplay installation
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    (stranger / "uninstall.sh").write_bytes(open(os.path.join(DECK, "uninstall.sh"), "rb").read())
    (stranger / "precious.txt").write_text("keep me")
    refused = subprocess.run(["bash", str(stranger / "uninstall.sh")], **run)
    assert refused.returncode != 0 and (stranger / "precious.txt").exists()



@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux")
@pytest.mark.parametrize("broken", [
    "not-runnable", "wrong-version", "missing-updater", "rename-fails", "interrupted", "launcher-collision",
])
def test_failed_upgrade_leaves_working_deck_installation_untouched(tmp_path, broken):
    if os.geteuid() == 0:
        pytest.skip("the installer refuses to run as root")
    package = tmp_path / "package"
    package.mkdir()
    for name in ("deckdisplay.sh", "install.sh", "uninstall.sh", "usb-gadget.sh"):
        (package / name).write_bytes(open(os.path.join(DECK, name), "rb").read())
    (package / "deckdisplay-client").write_text(
        "#!/bin/sh\nexit 1\n" if broken == "not-runnable" else "#!/bin/sh\necho 9.9.9\n")
    (package / "icon.png").write_bytes(b"new icon")
    (package / "deckdisplay-dhcp").write_text("#!/bin/sh\necho 9.9.9\n")
    if broken != "missing-updater":
        (package / "deckdisplay-maintenance").write_text("#!/bin/sh\necho 9.9.9\n")
    (package / "VERSION").write_text("9.9.8\n" if broken == "wrong-version" else "9.9.9\n")

    home = tmp_path / "home"
    prefix = home / ".local/share/deckdisplay"
    prefix.mkdir(parents=True)
    old = {"deckdisplay-client": b"old client", "deckdisplay.sh": b"old launcher",
           "icon.png": b"old icon", "update.py": b"old updater", "VERSION": b"9.9.7\n"}
    for name, body in old.items():
        (prefix / name).write_bytes(body)

    tools = tmp_path / "tools"
    tools.mkdir()
    killed = tmp_path / "pkill.log"
    (tools / "pkill").write_text('#!/bin/sh\ntouch "$DECKDISPLAY_TEST_PKILL"\n')
    (tools / "pkill").chmod(0o755)
    if broken in ("rename-fails", "interrupted"):
        move = tools / "mv"
        move.write_text("""#!/bin/sh
n=$(cat "$DECKDISPLAY_TEST_MOVES" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$DECKDISPLAY_TEST_MOVES"
if [ "$DECKDISPLAY_TEST_FAILURE" = interrupted ] && [ "$n" -eq 1 ]; then
    /bin/mv "$@" || exit
    kill -TERM "$PPID"
    exit 0
fi
if [ "$DECKDISPLAY_TEST_FAILURE" = rename-fails ] && [ "$n" -eq 3 ]; then
    exit 1
fi
exec /bin/mv "$@"
""")
        move.chmod(0o755)
    if broken == "launcher-collision":
        launcher = home / ".local/share/applications/deckdisplay.desktop"
        launcher.mkdir(parents=True)
        (launcher / "keep.txt").write_text("not part of DeckDisplay")
    env = {"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % tools,
           "XDG_DATA_HOME": str(home / ".local/share"), "DECKDISPLAY_TEST_PKILL": str(killed),
           "DECKDISPLAY_SYSROOT": str(tmp_path / "sysroot"), "LANG": "C",
           "DECKDISPLAY_TEST_MOVES": str(tmp_path / "moves.log"), "DECKDISPLAY_TEST_FAILURE": broken}
    done = subprocess.run(["bash", str(package / "install.sh"), "--no-usb"], env=env, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, start_new_session=True, timeout=30)
    assert done.returncode != 0, done.stdout + done.stderr
    assert {path.name: path.read_bytes() for path in prefix.iterdir()} == old
    assert not killed.exists(), "an update must not interrupt a running client"
    assert not list(prefix.glob(".deckdisplay-install.*")), "the staging folder must be cleaned up"
    if broken == "launcher-collision":
        assert (launcher / "keep.txt").read_text() == "not part of DeckDisplay"
    if broken == "interrupted":
        assert done.returncode == 143
        move.unlink()
        retry = subprocess.run(["bash", str(package / "install.sh"), "--no-usb"], env=env, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, start_new_session=True, timeout=30)
        assert retry.returncode == 0, retry.stdout + retry.stderr
        assert (prefix / "VERSION").read_text() == "9.9.9\n"
        assert not (prefix / "update.py").exists()
        assert os.access(prefix / "deckdisplay-maintenance", os.X_OK)
        assert os.access(prefix / "deckdisplay-dhcp", os.X_OK)
        assert not list(prefix.glob(".deckdisplay-install.*"))
