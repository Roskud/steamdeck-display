<div align="center">

# DeckDisplay

**Turn your Steam Deck into a second screen for Windows**

[Download for Windows](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe) · [Download for Steam Deck](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz) · [Website](https://roskud.github.io/steamdeck-display/) · [Русский](README.md)

[![CI](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Roskud/steamdeck-display)](https://github.com/Roskud/steamdeck-display/releases/latest)
[![MIT](https://img.shields.io/badge/license-MIT-35bc98)](LICENSE)

</div>

Move a chat window, music player or map to your Deck. Extend the desktop through a dedicated virtual monitor, or mirror your main display with no driver installation. Use the Deck touchscreen, mouse and keyboard to control your PC.

| Windows | Steam Deck |
|:---:|:---:|
| ![Connection window](docs/images/pc-en.png) | ![Waiting for a PC](docs/images/waiting-en.png) |

The download buttons point to the [latest published stable release](https://github.com/Roskud/steamdeck-display/releases/latest). The official signed MttVDD 26.12.3 driver is bundled in the Windows package, but it is **not installed automatically**: Mirror needs no driver at all, and Extend only installs it when you explicitly opt in.

## Connect for the first time

Requires Windows 10 version 2004 or later or Windows 11 (x64), and SteamOS on Deck.

1. **On Windows**, run the [installer](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe). On the tasks page, tick **“Install the MttVDD driver for Extend mode”** if you want Extend — the box is unchecked by default and asked again on updates. To install the driver later, run `DeckDisplay.exe --install-virtual-display` from an elevated terminal in the program folder. Setup verifies pinned SHA-256 hashes and Authenticode signatures, never adds trusted certificates, never changes Secure Boot or Windows test mode, and uses neither VDC nor environment variables. Windows may ask once to approve the SignPath Foundation publisher.
   - **Mirror** needs no driver at all.
   - Portable option: download the [ZIP](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Windows-x64.zip) and extract the whole `DeckDisplay` folder. Keep `DeckDisplay.exe`, `deckdisplay-video.exe` and `drivers\vdd` together. For a portable copy, install the driver with the same elevated `DeckDisplay.exe --install-virtual-display` command.
2. **On Steam Deck**, switch to Desktop Mode. Extract the [archive](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz), open Konsole in the `DeckDisplay-SteamDeck` folder and run `./install.sh --no-usb` for a network-only setup. Launch DeckDisplay from the desktop shortcut or from Steam's Non-Steam games list.
3. **On the same Wi-Fi or Ethernet network**, open DeckDisplay on your Deck. On the PC choose **Mirror** or **Extend** (or press `1` / `2`) and click **Connect** (the button reads **Find Deck** until an address is known). If discovery does not find the Deck, click the **Deck IP address (optional)** field under “Direct address”, type the IP (`IP:port` and `[IPv6]` are supported) and press Enter or click outside the field — the address is saved and connection starts immediately. To have the PC connect by itself whenever the Deck appears, enable the **Auto-connect** toggle.
4. In **Windows Settings → System → Display**, drag the virtual display to match where your Deck sits. DeckDisplay remembers the virtual monitor's position and restores it on later sessions.

Use a trusted network. Protocol v1 sends video and input without encryption or device authentication. Keep port 47800 off the public internet.

<a name="usb-c"></a>
<details>
<summary><b>Direct USB-C connection</b></summary>

Use a data cable. With your Deck powered off, hold Volume Up and press Power. In **Setup Utility → Advanced → USB Configuration → USB Dual-Role Device**, select **DRD** and save. If that option is missing, use the local network instead.

In Desktop Mode run `./install.sh --usb` in the extracted folder. The USB service needs your Deck user password. To set one, run `passwd`.

Connect the Deck directly to your PC. The window marks the address as USB. For a manual connection try `10.77.77.2`, then `169.254.77.2`. To inspect the service run

```bash
~/.local/share/deckdisplay/usb-gadget.sh status
```

</details>

## Interface and controls

The Windows window uses a calm graphite theme with crisp vector typography: the system Segoe UI font on Windows, with bundled Noto Sans as a fallback. Each frame is rendered into physical pixels at 1:1 instead of stretching a low-resolution canvas, so text and icons stay sharp at 125% and 150% Windows scaling. Animations run only during short transitions and active connection phases; idle frames are not redrawn unnecessarily.

The window's close (X) button **does not quit the app or drop the stream** — it hides the window to the system notification area (tray). To exit completely, use the tray icon menu: **Quit**.

| Action | How |
|---|---|
| Choose a screen mode | **Mirror** or **Extend** cards; `1` and `2` also work on the main screen when the address field is not focused |
| Connect / stop | **Connect** / **Stop** button on the right of the status card (Enter or Space outside the address field also presses it) |
| Reconnect after the picture stalls | When the status says “Picture stopped updating” or “Connection interrupted”, click **Reconnect** — the stream restarts on the same address after the previous session has fully shut down |
| Hide to tray without disconnecting | Window close (X) button — the window hides to the notification area and streaming continues |
| Bring the window back from tray | Left-click the tray icon, or right-click it and choose **Open DeckDisplay** |
| Quit completely | Right-click the tray icon → **Quit**, or choose **Quit** in the Deck menu. Tray menu items: **Open DeckDisplay**, **Connect** / **Stop**, **Quit** |
| Open the Deck menu | Tap with three fingers or press Start + Select. Items: Resume, Toggle stats, Disconnect, Quit |
| Inspect performance | Select **Toggle stats** in the Deck menu. RTT is network round-trip time; the PC window only prints latency when it has actually been measured |
| Save diagnostics | Press `F8` in the PC window — `%APPDATA%\DeckDisplay\diagnostics.json` gets version, mode, phase, resolution, FPS, link type (Wi-Fi/USB) and RTT, with no IP addresses or input history |

### Auto-connect

The **Auto-connect** toggle lets DeckDisplay find your Deck and connect on its own to a trusted target: a USB link, a manually entered IP, or the last successful address (`last_address`). It also lets an active session automatically resume after transient capture or network failures. Turning the toggle off cancels automatic resume and stops the active connection.

### Windows Settings page

The **Settings** button in the top-right corner opens five rows (the button becomes **Back**; `Esc` also returns):

| Row | Values and meaning |
|---|---|
| **Show cursor** | Toggle: draw the Windows pointer directly into the video stream |
| **Touchscreen** | Click the row to cycle the value pill **Windows → Mouse → Off** (`Windows` — native touch input in Windows; `Mouse` — touches are delivered as mouse movement and clicks; `Off` — touches are not sent) |
| **Keyboard and mouse** | Toggle: allow keyboard and mouse input from the client |
| **Automatic updates** | In the installed build, toggles background checks for stable releases. In the portable build it shows a static “Manual” value |
| **Language** | Pill **Русский** / **English** — immediately switches the window and tray menu language |

## Updates and removal

If DeckDisplay is already installed on Steam Deck, run the installer from the new archive manually once. Do not uninstall first; restart the client after updating. Do not use `--no-usb` if you also want to refresh an existing USB service.

On Windows click the **Updates** button in the bottom-right corner. While checking it reads “Checking...”, and if you are current it reads “Up to date”. Once an update is downloaded and verified against its SHA-256 hash, an active stream shows **Update ready** on the button; press **Stop** and then click **Install and exit**, and approve the Windows prompt. Closing the window normally (X to tray) never starts installation. In a portable ZIP build the button reads **Releases** and opens the GitHub releases page — update a portable folder by extracting the new ZIP over it while DeckDisplay is closed.

Launch the Deck app through its shortcut to check for updates in the background. Restart the client to use the new version. Automatic updates do not refresh the USB system service. Run `./install.sh --usb` manually to set it up or refresh it. The manual installer also refreshes an existing service when run without flags; use `--no-usb` to skip that step.

Remove the PC app from Windows Installed Apps. Uninstall removes only the MttVDD device instance created by DeckDisplay (tracked by its saved ownership ID); if an MttVDD driver was already present before setup or installed by other tools, it is left untouched. On the Deck run `~/.local/share/deckdisplay/uninstall.sh`.

## Troubleshooting

- Click **Reconnect** in the PC window first — DeckDisplay waits for the previous session to finish and starts a fresh one on the same address. When VRAM or system RAM runs low during a game launch or a local LLM load, capture restarts automatically with backoff (250 ms up to 4 s) instead of permanently locking auto-connect.
- DeckDisplay also catches “silent” Windows Graphics Capture starvation: when Windows stops delivering frames altogether (stage `IDLE`, network and cursor still alive) while an independent desktop pixel check sees the screen changing, the capture session is restarted automatically. The pixel check never fires on a static screen, on the UAC prompt, or on the Windows lock screen.
- When the GPU is briefly busy and a frame cannot be mapped within 200 ms (such as launching a game or running a local model), capture no longer destroys and recreates its Windows Graphics Capture session: only that frame is skipped inside the same live session, and capture restarts due to busy readback only after 5 s of continuous timeouts with no successful frame in between. The frame pool now uses 3 buffers so the desktop compositor (`dwm.exe`) keeps a spare surface, reducing load on the desktop and the risk of main-monitor picture freezes while the cursor still moves.
- If a virtual display session ended unsafely, a protective guard may ask you to choose a mode (button “Select mode”). Simply click **Mirror** or **Extend** (or press `1` / `2`) — this clears the guard flag and prepares the chosen mode cleanly. `Esc` or **Stop** cancel discovery and connection.
- Pressing **Stop** or **Quit** detaches (parks) the virtual monitor from the Windows desktop, while keeping its saved position and mode settings. **Mirror** never uses a virtual monitor.
- If the whole Windows desktop freezes, do not keep retrying with the virtual display. Report the time, GPU model and screen mode in an [issue](https://github.com/Roskud/steamdeck-display/issues).
- Logs are at `%APPDATA%\DeckDisplay\deckdisplay.log` (diagnostic lines start with local PC time `YYYY-MM-DD HH:MM:SS.mmm`; driver setup log: `virtual-display.log` in the program folder) and `~/.local/state/deckdisplay/client.log` on Deck. Share only the error text. Remove device names, IP addresses, secrets and input history.

## Inside 3.0

Both applications use Rust. Windows Graphics Capture feeds a separate `deckdisplay-video.exe` process running the system Media Foundation H.264 encoder. Only the newest raw frame waits for the encoder. Running capture out of process lets driver hangs and resource exhaustion restart cleanly without taking down the window or the network session. On the Deck, OpenH264 decodes frames and SDL2 displays them. The virtual display targets 1280×800 at 60 Hz. Encoding and decoding use the CPU. Neither application requires FFmpeg.

| Component | Source |
|---|---|
| Windows host and UI | [DeckDisplay.rs](rust/src/bin/DeckDisplay.rs) · [Window UI](rust/src/bin/pc/gui.rs) · [Shared font and shape renderer](rust/src/ui.rs) |
| Capture and encoding | [host/native](host/native) |
| Steam Deck client | [deckdisplay-client.rs](rust/src/bin/deckdisplay-client.rs) |
| Wire format | [Protocol v1](docs/PROTOCOL.md) · [Rust constants](rust/src/protocol.rs) |

<details>
<summary><b>Build and test</b></summary>

On Windows install Rust MSVC, Visual Studio Build Tools with C++, the Windows SDK and CMake. In PowerShell from the repository root run

```powershell
$env:CMAKE_POLICY_VERSION_MINIMUM = "3.5"
cargo build --locked --release --manifest-path rust/Cargo.toml --bin DeckDisplay
cargo build --locked --release --manifest-path host/native/Cargo.toml
Copy-Item host/native/target/release/deckdisplay-video.exe rust/target/release/
```

Or build the full distribution (ZIP, and the installer if Inno Setup 6 is installed): `python host/build_windows.py --installer`.

On Linux install Rust and the [build dependencies](client/build-release.sh). Run `client/build-release.sh` to produce the client under `client/build/release/`.

[GitHub Actions](.github/workflows/ci.yml) tests installation, the virtual display, streaming, input, USB and repeated capture-stall recovery scenarios. Python supports packaging, compatibility tests and service scripts. The old host is a reference implementation for compatibility tests. Some tests use external FFmpeg to generate or validate video.

</details>

DeckDisplay itself is released under the [MIT license](LICENSE). The bundled fallback font Noto Sans is distributed under the SIL Open Font License 1.1 ([rust/fonts/OFL.txt](rust/fonts/OFL.txt); shipped in Windows packages as `NotoSans-OFL.txt`). The Segoe UI font is loaded from Windows itself and is not redistributed.

[Releases](https://github.com/Roskud/steamdeck-display/releases) · [Report an issue](https://github.com/Roskud/steamdeck-display/issues)
