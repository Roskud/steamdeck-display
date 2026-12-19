# DeckDisplay

**Your Steam Deck as a second monitor for a Windows PC** — over a USB‑C cable, Wi‑Fi or the local network, with touch input.

[![CI](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml/badge.svg)](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml)
 · [Русский](README.md)

| On the Steam Deck | On the PC |
|---|---|
| ![Waiting screen on the Steam Deck](docs/images/deck-waiting.png) | ![The program window on the PC](docs/images/host-window.png) |

DeckDisplay is two programs that find each other by themselves:

- **on the PC** — `DeckDisplay.exe` captures the monitor you choose, compresses the picture on the graphics card and sends it to the Deck;
- **on the Steam Deck** — a client that shows the picture full screen and sends touches, mouse and keyboard back.

## Features

- Shows any Windows monitor: an extra one, the main one or a **virtual** one — then the Deck is a real second screen you can drag windows onto.
- Hardware encoding with NVIDIA NVENC, AMD AMF or Intel QuickSync; if the graphics card cannot do it, the program switches to the CPU by itself. On the Deck, VA‑API hardware decoding with the same automatic fallback.
- The Deck's touchscreen works as a Windows touch monitor (multi-touch, scrolling, pinch zoom) and lands on the very monitor that is being shown. The Deck's mouse (trackpad) and keyboard control the PC too.
- The Deck is found automatically, connected automatically and reconnected after an interruption. The cable comes first: when the Deck is on Wi‑Fi and also plugged in with a USB‑C cable, the stream uses the cable, and a cable plugged in mid-stream is picked up by itself. You can also choose yourself — "cable only" or "Wi‑Fi only" — and which link the stream is using is always written in the window on the PC and on the Deck's screen.
- Low latency: every frame goes onto the wire the moment it is encoded and onto the screen the moment it is decoded; a latency counter can be shown on the Deck.
- The Windows installer sets up everything at once, Parsec's virtual display driver included (it comes with the installer) — nothing has to be downloaded, no internet needed. The program itself needs no administrator rights; on the Deck the `sudo` password is only needed to turn on the USB link.
- English and Russian interface.

## Quick start

### 1. Steam Deck

Switch to **Desktop Mode** (Steam button → Power → Switch to Desktop), open **Konsole** and run:

```bash
curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --usb
```

The installer puts the program into your home folder (SteamOS updates leave it alone), creates a desktop icon and adds **DeckDisplay** to your Steam library under Non‑Steam. `--usb` turns on the cable connection (what to prepare is described [below](#connecting-with-a-usbc-cable)); without it DeckDisplay works over Wi‑Fi and Ethernet.

<details>
<summary>Without the command: install from the archive</summary>

1. Download `DeckDisplay-SteamDeck.tar.gz` from the [releases page](https://github.com/Roskud/steamdeck-display/releases/latest).
2. Unpack it (in Dolphin: right-click → Extract).
3. Open the `DeckDisplay-SteamDeck` folder, right-click an empty spot → "Open Terminal Here" and run `./install.sh` (it asks whether to turn on the cable connection).

</details>

If the shortcut did not appear in Steam: Steam → Games → Add a Non‑Steam Game to My Library → tick **DeckDisplay**.

### 2. Windows 10/11 PC

1. Download **`DeckDisplay-Setup-x64.exe`** from the [releases page](https://github.com/Roskud/steamdeck-display/releases/latest) and run it.
2. Leave "Install the virtual display" ticked — the Deck then is a separate second screen, and there is nothing else to download. The installer sets up the program, FFmpeg and Parsec's virtual display driver.
3. Start DeckDisplay from the Start menu or the desktop.

When you start the installer Windows may show the blue SmartScreen window ("Windows protected your PC") — the program is not signed with a paid certificate. Click "More info" → "Run anyway".

<details>
<summary>Without installing: the archive</summary>

Download `DeckDisplay-Windows-x64.zip`, unpack it anywhere and run `DeckDisplay.exe`. The virtual display is then installed with the "Install the virtual display" button in the program itself (Windows asks for permission).

</details>

**Updating.** Install 2.4.0 manually once on each device. The installed apps check stable GitHub releases in the background and verify the SHA-256 digest. Quit from the Windows tray to install and approve the Windows prompt. Disable this in Settings. Portable ZIP copies stay manual. On Steam Deck, updates take effect on the next launch. Create `~/.local/share/deckdisplay/no-auto-update` to opt out. Only running the installer with `--usb` updates the USB service.

### 3. Connect

1. Start DeckDisplay on the Steam Deck (from Gaming Mode or the desktop) — the waiting screen appears.
2. Connect the Deck to the PC with a USB‑C cable (or simply leave both on the same Wi‑Fi network).
3. The program on the PC finds the Deck and starts streaming.

The Deck's waiting screen shows the state of the cable (the "USB cable" card: "Ready — plug the cable into the PC") and the Deck's addresses (the "Network" card). If the Deck is not found automatically, type one of those addresses into the window on the PC and click "Connect".

**How the two are connected** is shown in three places: in the window on the PC at the top ("Streaming to steamdeck · USB cable") and in the line "Connection: USB cable (10.77.77.2)", and on the Deck in a note that appears for a few seconds together with the picture, and in its statistics. **To choose the way**, use the "Connection" switch in the window on the PC:

| Mode | What it does |
|---|---|
| Automatic | The USB cable when it is plugged in, otherwise Wi‑Fi or Ethernet. Plug the cable in mid-stream and the stream moves onto it |
| USB cable | The cable only. No cable, no stream — handy for making sure Wi‑Fi is not being used |
| Wi‑Fi / network | The network only, even while the cable is plugged in (for instance when the cable is there just for charging) |

## Connecting with a USB‑C cable

Over the cable the Deck presents itself to the PC as a USB network adapter: the picture travels through the wire only, with no Wi‑Fi or router involved and with the lowest latency. Normally the Deck's USB‑C port can only *host* devices, so three things have to be done once.

**1. Allow the port to act as a device (BIOS).**
Power the Deck off. Hold Volume + and press the power button, release both. *Setup Utility* → *Advanced* → *USB Configuration* → **USB Dual‑Role Device** → choose **DRD** → *Exit Saving Changes*. Docks, USB sticks and charging are not affected.

**2. Set a user password** (needed for `sudo`) if there is none yet: run `passwd` in Konsole.

**3. Turn on the USB link.** If you installed DeckDisplay with `--usb`, this is done already. Otherwise run:

```bash
sudo ~/.local/share/deckdisplay/usb-gadget.sh install
```

The service starts at every boot and attaches whenever the port is free. Now connect a USB port of the PC to the USB‑C port of the Deck:

- Windows shows a new network adapter — *Remote NDIS Compatible Device* (every Windows has a driver for it; phones in USB tethering mode connect the same way). It is given the address `10.77.77.1` automatically, the Deck is `10.77.77.2`; the PC's internet access is left alone. Should Windows for some reason not take that address and give the adapter one of its own, like `169.254.x.x`, the link works all the same: for that case the Deck has a second address, `169.254.77.2`;
- DeckDisplay on the PC checks both addresses all the time and connects by itself. In the device list such a Deck is marked "USB cable" (or "USB cable + network" when it is also visible over Wi‑Fi). In "Automatic" mode a stream that was already running over Wi‑Fi moves onto the cable a few seconds after the cable is plugged in; pull the cable and it goes back to Wi‑Fi.

| Question | Answer |
|---|---|
| Which cable? | Any USB‑C cable that carries data (not "charge only"). The surest is **USB‑A (PC) → USB‑C (Deck)**: with two USB‑C ports the devices may agree on the opposite roles, and the Deck starts hosting the PC. If nothing shows up over C‑to‑C, take an A‑to‑C cable or another port |
| How do I check the state? | The "USB cable" card on the Deck's waiting screen, or `~/.local/share/deckdisplay/usb-gadget.sh status`: it tells the state of the port, whether the address hand-out is running, who took the address and which address the PC talks to the Deck from |
| The adapter shows up with an exclamation mark or under "Other devices" | Device Manager → the device → Update driver → Browse my computer → Let me pick → Network adapters → Microsoft → *Remote NDIS Compatible Device* |
| Can I have NCM instead of RNDIS? | Yes: `sudo ~/.local/share/deckdisplay/usb-gadget.sh install --ncm`. It is the newer protocol, known to Windows 11 and to Windows 10 from version 2004; the adapter is then called *UsbNcm Host Device*. The same command without the option brings RNDIS back |
| The Deck loses charge | A PC port supplies little current, so the Deck slowly discharges under load. Lower the brightness or start with more charge |
| How do I turn it off? | `sudo ~/.local/share/deckdisplay/usb-gadget.sh uninstall` (setting the BIOS back to XHCI is optional) |

The USB link is checked by automated tests on a "virtual cable": the real Linux USB gadget, built by this very script, is plugged into the USB host of the same machine — the answers to the questions Windows asks to pick its driver, the address hand-out, discovery, streaming, and recovery after the port has been a host for a while. There is no Steam Deck to develop on, so **what happens on a real device is known from users' reports only**: it is confirmed that the USB‑C port switches to device mode and that the PC recognises it (state `configured`). Whether the picture then travels through the cable too is now visible in the program itself — in the "Connection" line. If the cable does not work for you, please attach the output of the `status` command to a [bug report](https://github.com/Roskud/steamdeck-display/issues); over Wi‑Fi and Ethernet the program needs no setup at all.

### Other ways to connect

| Way | What you need | Notes |
|---|---|---|
| Wi‑Fi | PC and Deck on the same network | Nothing to set up. 5 GHz and a nearby router are best; on a weak signal the program lowers the bitrate by itself |
| Ethernet | A dock or a USB‑C adapter with a network port | As steady as the USB cable, and no BIOS change |

## A second monitor, not a copy

Windows only extends the desktop onto a monitor it believes is connected. The options:

1. **A virtual display (recommended).** Since 2.2 DeckDisplay uses the free **Parsec VDD** virtual display driver — the one the Parsec game streaming app installs. It adds a monitor that does not physically exist. DeckDisplay talks to it as documented by [nomi-san/parsec-vdd](https://github.com/nomi-san/parsec-vdd).
   - The installer sets it up for you (the "Install the virtual display" choice): Parsec's official driver installer comes with DeckDisplay, unmodified, and runs only once Windows has confirmed Parsec's signature. In the copy from the archive, click **"Install the virtual display"** in the program — Windows asks for permission once.
   - The monitor **exists only while a Deck is connected**: extending the desktop, in the Deck's native **1280×800** at 60 Hz. 20 seconds after the Deck disconnects (or at once on Stop) it goes away; a short drop moves no windows. If DeckDisplay quits or hangs, the driver removes the monitor by itself within a second — Windows is never left with a screen nobody can see. A switch in the settings turns it off.
   - Where it sits relative to the main screen is set in the Windows display settings while the Deck is connected: drag the monitor's rectangle, Windows remembers it.
   - To remove it: "Virtual display…" → "Remove the virtual display", or uninstall DeckDisplay under Windows "Apps". A Parsec driver you installed yourself (with Parsec, say) is used as it is and left alone.
   - Versions up to 2.1.3 installed another driver (Virtual Display Driver). The 2.2 installer takes it away and puts Parsec VDD in.
2. **An HDMI/DisplayPort dummy plug** ("monitor emulator") — goes into a free video output, no drivers needed.
3. **Just a copy of the main screen** — nothing to set up, pick the main monitor.

## Controls on the Steam Deck

| Action | How |
|---|---|
| Open the menu (statistics, disconnect, quit) | **Start + Select** together, a **three-finger** tap on the screen, or `Ctrl+Alt+Shift+M` |
| Quit | menu → "Quit DeckDisplay", Steam button → "Exit game", or `Ctrl+Alt+Shift+Q` |
| Show/hide statistics | the menu or `Ctrl+Alt+Shift+S` |

Useful Steam settings for the DeckDisplay shortcut in Gaming Mode:

- **Touchscreen.** By default Gaming Mode turns a touch into a mouse click — enough to press and drag. For real multi-touch (two-finger scrolling, pinch) turn on "Touchscreen Native Support" for DeckDisplay in the controller settings; where the option sits depends on the Steam version. In Desktop Mode multi-touch works straight away.
- **Trackpad as a mouse.** In the controller settings pick the "Keyboard (WASD) and Mouse" or "Web Browser" template: the right trackpad moves the Windows pointer and the triggers are the mouse buttons.
- **Keeping the screen on.** Steam → Settings → Display: lengthen the time before dimming and sleeping on mains power — a Deck used as a monitor is not touched for long stretches.

Client log: `~/.local/state/deckdisplay/client.log`.

## Settings on the PC

| Setting | What it does |
|---|---|
| Connection (on the main tab) | "Automatic" — the USB cable when plugged in, otherwise the network; "USB cable" — the cable only; "Wi‑Fi / network" — the network only |
| Frames per second | "Auto", 30 or 60. "Auto" = the Deck's refresh rate, but no more than the Windows monitor's and no more than 60 (since 2.1.3 never above 60 fps: extra load on the graphics driver) |
| Bitrate | 20 Mbit/s suits Wi‑Fi; over a wire 40–80 gives a perfectly crisp picture |
| Picture size | "Fit the Deck's screen" scales large monitors down to 1280×800; "As is" sends them unchanged |
| Video encoder | "Automatic" picks the graphics card the monitor is connected to and falls back to the CPU |
| Capture method | Auto uses only GDI + x264 for virtual displays on AMD systems. The usual default order is Desktop Duplication → Windows Graphics Capture → GDI. Selecting both GDI and x264 explicitly also keeps retries on that combination. |
| Touch screen | "Windows touch" (multi-touch), "Acts as mouse" or "Off" |
| Do not let the PC sleep | While a stream runs, Windows neither goes to sleep nor turns the screens off: a screen that is shown on the Deck is in use even when nobody touches the PC's own mouse and keyboard |

The **"Run diagnostics"** button in the settings checks FFmpeg, the monitors, capture and encoding and writes a report to the log.

Command line (the program has no console, so output goes to the file given with `--log-file`):

```powershell
DeckDisplay.exe --selftest --log-file report.txt        # diagnostics
DeckDisplay.exe --list-displays --log-file displays.txt # list the monitors
DeckDisplay.exe --discover --log-file found.txt         # look for a Steam Deck on the network
DeckDisplay.exe --headless --connect 192.168.1.50       # stream without a window
DeckDisplay.exe --headless --link usb                   # without a window, over the USB cable only
DeckDisplay.exe --install-virtual-display               # set up the virtual display (as administrator)
DeckDisplay.exe --minimized                             # start minimised to the notification area
```

## If something does not work

<details>
<summary><b>The USB‑C cable is plugged in but the Deck is not found</b></summary>

- Look at the "USB cable" line on the Deck's waiting screen:
  - "not set up yet" — run `sudo ~/.local/share/deckdisplay/usb-gadget.sh install`;
  - "switch … to DRD in the BIOS first" — DRD mode is not enabled, see [connecting with a cable](#connecting-with-a-usbc-cable);
  - "the USB‑C port is busy as a host" — the Deck believes a device is plugged into it. Use a USB‑A → USB‑C cable or another port of the PC;
  - "ready" — the Deck is waiting but the PC does not see it: the cable has no data lines or the PC's port is disabled;
  - "connected to the PC" — the link is there. Run `~/.local/share/deckdisplay/usb-gadget.sh status` on the Deck: the "PC" line should say that the PC is talking to the Deck. If it says "not heard from yet", start DeckDisplay on the PC and choose "Connection: USB cable"; as a last resort type `10.77.77.2` into DeckDisplay by hand;
  - "the system did not start the USB link" — the SteamOS kernel refused to enable device mode; please send the output of `sudo dmesg | tail -n 30`.
- In Windows: Device Manager → Network adapters — *Remote NDIS Compatible Device* should appear (*UsbNcm Host Device* in `--ncm` mode). An adapter address like `169.254.x.x` means Windows got no address from the Deck; DeckDisplay finds the Deck in that case too, but if it does not, look at the "DHCP" line of `status` on the Deck and plug the cable in again.
- Details on the Deck: `~/.local/share/deckdisplay/usb-gadget.sh status` and `journalctl -u deckdisplay-usb.service`.
</details>

<details>
<summary><b>The PC does not find the Steam Deck on the network</b></summary>

- Make sure DeckDisplay is running on the Deck and the waiting screen with its address is visible.
- The PC and the Deck must be on the same network. Guest Wi‑Fi networks and "client isolation" on the router stop devices from seeing each other; a VPN on the PC can get in the way too.
- Type the Deck's address into the program window and click "Connect".
- A check from the command line: `DeckDisplay.exe --discover --log-file found.txt`.
</details>

<details>
<summary><b>Connected, but no picture</b></summary>

- Open the "Log" tab: it shows which capture and encoding methods were tried and why they were rejected. Click "Run diagnostics".
- The lock screen and the UAC prompt cannot be captured — the picture comes back when they close.
- Try the "Processor (x264)" encoder and the "GDI" capture method in the settings — the most compatible combination.
- Update the graphics driver: the hardware encoders in the bundled FFmpeg need recent drivers.
</details>

<details>
<summary><b>The picture lags or stutters</b></summary>

- Turn on the statistics on the Deck (menu → "Statistics: on"). "network" is the round-trip time, "Latency" is from encoding to display. A "decoder buffer" entry should never appear; if it does, please report it.
- On Wi‑Fi: move to 5 GHz, lower the bitrate to 8–12 Mbit/s or connect the Deck by Ethernet.
- If the PC's log says the encoder is "x264", the CPU is doing the work. Pick the matching hardware encoder or update the graphics driver.
- Set 30 frames per second instead of 60.
</details>

<details>
<summary><b>The PC freezes or becomes very slow</b></summary>

- The program keeps a log on disk: `%APPDATA%\DeckDisplay\deckdisplay.log` (the "Open the log folder" button in the settings). Every half a minute while streaming it records how much memory the program and its encoder hold, how much graphics memory and system memory is in use, how busy the processor is, and the moments Windows goes to sleep or turns the screens off. The file is written to the disk at once, so it survives a freeze: after the restart, attach it (and `deckdisplay.log.1` if there is one) to a [bug report](https://github.com/Roskud/steamdeck-display/issues) — the last lines usually show what was going on.
- Find out which part is involved, one step at a time, until it freezes:
  1. DeckDisplay closed (notification-area icon → "Quit"), the Deck's cable unplugged. If it still freezes, it is the virtual display driver, or not the program at all. Remove the virtual display ("Virtual display…" → "Remove the virtual display") and check again.
  2. Streaming over Wi‑Fi with the cable unplugged. A freeze points to screen capture or encoding.
  3. A freeze only with the cable points to the USB network adapter.
- Since 2.2.1 the Parsec driver comes with the installer: a Parsec server that cannot be reached from your network does not matter. Since 2.2 the virtual display is Parsec's driver and exists only while streaming; if the program hangs, the driver removes the screen by itself. Since 2.1.2 the virtual display runs at 60 Hz only and without a hardware cursor, and frames for the AMD encoder go through the processor: that path gave errors on Radeon PCs that later froze whole. If the virtual display was set up by a version older than 2.1.2, run the new installer with "Install the virtual display" ticked and restart the PC, so the driver reads its new settings.
- In the settings choose the "Processor (x264)" encoder and the "GDI" capture method: the graphics card then takes no part in capturing and encoding. If the freezes stop, update the graphics driver.
- In the Windows Event Viewer → Windows Logs → System, look at the entries *before* the freeze: sources `Display`, `nvlddmkm`, `amdkmdag`, `WHEA-Logger`, `Kernel-Power`.
- An encoder that has taken far more memory than it needs is restarted by the program itself — the log then says so.
</details>

<details>
<summary><b>Touches land in the wrong place or do nothing</b></summary>

- Touches are tied to the monitor being streamed; check that the right one is selected in the program.
- Windows does not let simulated input into windows started as administrator (Task Manager, installers). To control those too, run DeckDisplay as administrator.
- In Gaming Mode a touch is a mouse click by default; see "Controls on the Steam Deck".
</details>

<details>
<summary><b>The client does not start on the Deck</b></summary>

- Look at `~/.local/state/deckdisplay/client.log`.
- Start it from Konsole: `~/.local/share/deckdisplay/deckdisplay.sh --verbose` — errors show up at once.
- "Port 47800 is in use" — DeckDisplay is already running.
- If hardware decoding does not work, start it with `--decoder software`.
</details>

When you ask for help, attach the log from the PC ("Log" tab → "Copy", or better the file `%APPDATA%\DeckDisplay\deckdisplay.log`) and `client.log` from the Deck.

## Uninstalling

**Steam Deck** (Desktop Mode → Konsole), either of:

```bash
~/.local/share/deckdisplay/uninstall.sh
```

```bash
curl -fsSL https://github.com/Roskud/steamdeck-display/releases/latest/download/install.sh | bash -s -- --uninstall
```

This removes the program, its menu and desktop icons, its log and — if it was set up — the USB link service (that asks for the `sudo` password). Remove the shortcut in the Steam library in Steam itself: select DeckDisplay → Manage (gear) → Remove non-Steam game from your library. Steam keeps that list, and changing it behind Steam's back is not safe.

**Windows PC:** Settings → Apps → DeckDisplay → Uninstall. This removes the program, its shortcuts and the virtual display driver if DeckDisplay installed it. Settings and the log stay in `%APPDATA%\DeckDisplay` — delete that folder by hand if you like.

## What has been verified, and what has not

Checked automatically on every change ([GitHub Actions](https://github.com/Roskud/steamdeck-display/actions)):

- **Linux:** the real client and the real host program work as a pair — capturing a real screen, encoding, transport, decoding, drawing; the colours in a screenshot of the client are compared; touches, mouse and keys make it back. The same again with the release binary of the client.
- **The USB link:** the Deck's service builds the real USB gadget in the Linux kernel, and a "virtual cable" (USB/IP) plugs it into the USB host of the same machine. Checked: the kernel accepts the gadget in both modes (RNDIS and NCM) and the host sees a USB network adapter; the device returns exactly the descriptors by which Windows picks its own driver without asking; the address is handed out the way Windows asks for it, and to any system on the same PC; the host program finds the client through that adapter on its own and streams; after the port stopped being a device and became one again, the link recovers by itself; the `status` command, run by an ordinary user, correctly tells whether the address hand-out is running, who took the address and which address the PC talks from. Separately, the service's logic is checked against a model of the system files, and the network part on a point-to-point link, including the case of a PC that got no address and gave itself one.
- **Windows (real Windows on GitHub's servers):** monitor enumeration, capture of the real screen, streaming, mouse accuracy to the pixel, keyboard, multi-touch; the built `DeckDisplay.exe` passes its self-test, streams and opens its window.
- **The Windows installer:** the previous release goes in first, with its old driver, then the new one over it — without a question: the old driver is taken away, the bundled Parsec driver is checked for its signature and installed, and there is no extra monitor without a Deck; when a client connects, the program plugs the virtual monitor in at 1280×800, 60 Hz, extending the desktop, and streams it, and when the program is killed outright the monitor goes away by itself; installing again breaks nothing; uninstalling removes the program, the driver and everything that was added. The copy from the archive installs and removes the driver by itself, the same way its "Install the virtual display" button does (only the Windows permission prompt itself does not exist on the servers).
- **Choosing the connection:** the "automatic", "cable only" and "network only" modes, and moving a running stream when the mode changes or the cable is plugged in; both programs correctly tell which link they are connected over.
- **Running for a while:** the installed program in its normal mode (window, tray icon, device search) streams the virtual display for several minutes while the picture on it keeps changing. By its own log the memory of the program, of the encoder and of the virtual display driver's host process, and the numbers of handles, threads and window objects do not grow meanwhile, and Windows is asked to stay awake. An encoder that has taken too much memory is replaced mid-stream without dropping the connection.

The same USB link test was also run by hand in a virtual machine on five generations of the Linux kernel — 6.8, 6.11 (what SteamOS 3.7 runs), 6.14, 6.17 and 7.0: what the kernel does when the port changes role differs noticeably between them, and the service is written for all of them.

The same was measured by hand on Linux: over seven minutes of streaming at 60 frames a second and 20 Mbit/s the memory of the program, the encoder and the client stays where it is.

What automated tests cannot check — the servers have no graphics card and no Steam Deck:

- the NVENC / AMF / QuickSync hardware encoders and Desktop Duplication capture (on the servers the automatic fallback to GDI + x264 kicks in). So running for a while is verified on that simplest path only: a PC that freezes while the graphics card captures and encodes is something the tests cannot see — for that the program keeps its log, see "The PC freezes or becomes very slow";
- VA‑API hardware decoding on a Steam Deck, and running in Gaming Mode (gamescope);
- the USB link on a real Steam Deck and with a real Windows at the other end of the cable: in the tests Linux plays the PC. A user reports that on a real Deck the port switches to device mode and the PC recognises it; there is no confirmation yet that the picture travels through the cable too.

For these parts there is a fallback to a path that is known to work, and the reason always ends up in the log. If any of them fails on your hardware, please [report it](https://github.com/Roskud/steamdeck-display/issues) with the logs attached.

## How it works

```
PC (Windows)                                              Steam Deck
┌───────────────────────────────┐   TCP 47800   ┌──────────────────────────────┐
│ DeckDisplay.exe               │ ────────────► │ deckdisplay-client           │
│  ffmpeg: capture + H.264      │   video       │  FFmpeg: decoder (VA‑API)    │
│  network, discovery           │ ◄──────────── │  SDL2: screen, touch, input  │
│  input: touch/mouse/keys      │   input       │                              │
└───────────────────────────────┘               └──────────────────────────────┘
        discovery: a UDP 47800 broadcast from the PC, answered by the Deck
```

- The PC opens the connection, so the Windows firewall needs no changes.
- The protocol is described in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Building from source

**Client (Linux / SteamOS):**

```bash
sudo apt install build-essential pkg-config libsdl2-dev libavcodec-dev libavutil-dev   # Debian/Ubuntu
make -C client
./client/build/deckdisplay-client --windowed
```

The release binary with SDL2 and FFmpeg linked statically is built by `client/build-release.sh`.

**Host (Windows):**

```powershell
python -m pip install -r host\requirements.txt
python host\run_host.pyw
python -m pip install pyinstaller; python host\build_windows.py   # build DeckDisplay.exe and, with Inno Setup 6, the installer
```

**Tests:** `python -m pip install -r tests/requirements.txt && python -m pytest tests`.

## Licence

[MIT](LICENSE). The builds include third-party components (FFmpeg, SDL2, nefcon, the Parsec VDD driver installer and others) — see `THIRD-PARTY-NOTICES.txt` in the archives.
