# Windows GDI capture validation

FFmpeg's Windows `gdigrab` requests `CAPTUREBLT` for every frame, which can flash the physical pointer. DeckDisplay's CPU GDI worker uses `SRCCOPY` instead and draws the pointer into the captured image, not onto the desktop. On AMD virtual displays the automatic path still uses CPU capture and x264. The encoder's existing stall watchdog can stop both the capture worker and FFmpeg independently of a blocked graphics call.

## Verify with a real Steam Deck

1. On the same Windows PC and Deck, compare the installed build and the candidate in Extend mode for the same display and network link. With the pointer stationary, then moving, check the physical monitor and Deck separately. Leave **Show the mouse pointer** enabled first; toggling it should affect the stream only.
2. Drag a normal window along the bottom edge; open the taskbar, Start menu and a translucent popup. Verify that expected content remains visible on the Deck. Some layered windows behave differently without `CAPTUREBLT`. If flashes remain, note which screen shows them and whether there was a mode or connection change.
3. Disconnect and reconnect several times. Check that the pointer is stable with the stream stopped, that the virtual screen clears on disconnect, that controls still work, and that idle and motion frame rates are both comparable. Repeat on Wi-Fi and USB.

The packaged smoke test forces GDI+x264 and decodes video from a loopback client. That test cannot certify the physical cursor, monitor artifacts, or actual Deck rendering.
