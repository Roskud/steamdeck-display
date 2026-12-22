<div align="center">

# DeckDisplay

**Turn your Steam Deck into a second screen for Windows**

[Download for Windows](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe) · [Download for Steam Deck](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz) · [Website](https://roskud.github.io/steamdeck-display/) · [Русский](README.md)

[![CI](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Roskud/steamdeck-display/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Roskud/steamdeck-display)](https://github.com/Roskud/steamdeck-display/releases/latest)
[![MIT](https://img.shields.io/badge/license-MIT-35bc98)](LICENSE)

</div>

Move a chat window, music player or map to your Deck. Extend the desktop or mirror your main display. Use the Deck touchscreen, mouse and keyboard to control your PC.

| Windows | Steam Deck |
|:---:|:---:|
| ![Connection window](docs/images/pc-en.png) | ![Waiting for a PC](docs/images/waiting-en.png) |

> These instructions cover [version 3.0.0](https://github.com/Roskud/steamdeck-display/releases/tag/v3.0.0). The download buttons point to the [latest published release](https://github.com/Roskud/steamdeck-display/releases/latest). Work on MikeTheTech VDD is experimental on `main`. Version 3.0.0 does not include that driver.

## Connect for the first time

Requires Windows 10 version 2004 or later or Windows 11 (x64), and SteamOS on Deck.

1. **On Windows**, run the [installer](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-Setup-x64.exe). In the published 3.0.4, signed MttVDD 26.12.3 is installed by default. In newer test builds, select “Install the MttVDD driver for Extend mode” explicitly; Mirror does not require the driver. Windows may ask once to approve the SignPath Foundation publisher. If Windows has previously frozen with a virtual display, start by mirroring the physical monitor.
2. **On Steam Deck**, switch to Desktop Mode. Extract the [archive](https://github.com/Roskud/steamdeck-display/releases/latest/download/DeckDisplay-SteamDeck.tar.gz), open a terminal in the `DeckDisplay-SteamDeck` folder, run `./install.sh --no-usb` for a network-only setup, and launch DeckDisplay.
3. **On the same Wi-Fi or Ethernet network**, open DeckDisplay on your PC, choose a screen mode and click **Connect**. If discovery fails, click **Enter IP address**, type the Deck's address and press Enter.
4. In **Windows Settings → System → Display**, drag the second display to match the position of your Deck. The cursor will cross at the corresponding edge.

Use a trusted network. Protocol v1 sends video and input without encryption or device authentication. Keep port 47800 off the public internet.

<a name="usb-c"></a>
<details>
<summary><b>Direct USB-C connection</b></summary>

Use a data cable. With your Deck powered off, hold Volume Up and press Power. In **Setup Utility → Advanced → USB Configuration → USB Dual-Role Device**, select **DRD** and save. If that option is missing, use the local network instead.

In Desktop Mode run `./install.sh --usb` in the extracted folder. The USB service needs your Deck user password. To set one, run `passwd`.

Connect the Deck directly to your PC. For a manual connection try `10.77.77.2`, then `169.254.77.2`. To inspect the service run

```bash
~/.local/share/deckdisplay/usb-gadget.sh status
```

</details>

## Controls

| Action | How |
|---|---|
| Open the Deck menu | Tap with three fingers or press Start + Select |
| Inspect performance | Select **Toggle stats**. RTT measures network round-trip time |
| Configure input | Open **Settings** on Windows before connecting to change touch mode or keyboard and mouse permissions |
| Stop streaming | Select **Disconnect** on either device. The virtual monitor disappears |

## Updates and removal

If DeckDisplay is already installed on Steam Deck, run the installer from the new archive manually once. Do not uninstall first; restart the client after updating. Do not use `--no-usb` if you also want to refresh an existing USB service.

On Windows click **Check for updates**. When the download passes SHA-256 verification, disconnect, choose **Install and exit**, and approve the Windows prompt. Closing the app normally does not start installation. Portable copies open the releases page.

Launch the Deck app through its shortcut to check for updates in the background. Restart the client to use the new version. Automatic updates do not refresh the USB system service. Run `./install.sh --usb` manually to set it up or refresh it. The manual installer also refreshes an existing service when run without flags; use `--no-usb` to skip that step.

Remove the PC app from Windows Installed Apps. On the Deck run `~/.local/share/deckdisplay/uninstall.sh`.

## Troubleshooting

If the virtual screen freezes, save your work before trying **Mirror**. If the Windows desktop freezes, avoid retrying the virtual display. Include the time, GPU model and display mode in your [issue](https://github.com/Roskud/steamdeck-display/issues).

Logs are at `%APPDATA%\DeckDisplay\deckdisplay.log` and `~/.local/state/deckdisplay/client.log`. Share only the error message. Remove device names, IP addresses, secrets and input history.

## Inside 3.0

Both applications use Rust. Windows Graphics Capture feeds the Microsoft Media Foundation H.264 encoder. Only the newest raw frame waits for the encoder. On the Deck, OpenH264 decodes frames and SDL2 displays them. The virtual display targets 1280×800 at 60 Hz. Encoding and decoding use the CPU. Neither application requires FFmpeg.

| Component | Source |
|---|---|
| Windows host and UI | [DeckDisplay.rs](rust/src/bin/DeckDisplay.rs) · [Windows modules](rust/src/bin/pc) |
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

On Linux install Rust and the [build dependencies](client/build-release.sh). Run `client/build-release.sh` to produce the client under `client/build/release/`.

[GitHub Actions](.github/workflows/ci.yml) tests installation, the virtual display, streaming, input and USB. Python supports packaging, compatibility tests and service scripts. The old host is a reference implementation for compatibility tests. Some tests use external FFmpeg to generate or validate video.

</details>

[MIT license](LICENSE) · [Releases](https://github.com/Roskud/steamdeck-display/releases) · [Report an issue](https://github.com/Roskud/steamdeck-display/issues)
