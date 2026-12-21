# DeckDisplay wire protocol, version 1

Two programs talk to each other:

- the **host** — `DeckDisplay.exe` on the PC, which captures and encodes the screen;
- the **client** — `deckdisplay-client` on the Steam Deck, which decodes and shows it.

The client listens, the host connects. That way nothing has to be opened in the Windows
firewall, and the same code works over any IP link: the USB cable (where the Deck is
`10.77.77.2` and the PC `10.77.77.1`), Wi‑Fi or Ethernet.

The definitions live in [`rust/src/protocol.rs`](../rust/src/protocol.rs) and
[`host/deckdisplay_host/protocol.py`](../host/deckdisplay_host/protocol.py); a unit test keeps
the two in step. All integers are little-endian.

## Discovery (UDP port 47800)

The host sends the ASCII datagram `DECKDISPLAY?1` to the broadcast address of each of its
network interfaces, and as a unicast to every address it already knows — the address typed
by the user, the last one that worked, and always `10.77.77.2` and `169.254.77.2`, where a
Deck connected by cable lives (the second is its self-assigned address, reachable even when
the PC got no address from the Deck's DHCP server). A client answers the sender with
`DECKDISPLAY!1` followed by a newline and `key=value` lines. A Deck that is on Wi‑Fi and on
the cable answers on both addresses; the host keeps all of them and uses the one its
"connection" setting asks for — the cable when there is one, only the cable, or only the
network:

| Key | Meaning |
|---|---|
| `name` | host name of the Deck |
| `port` | TCP port to connect to |
| `version` | client version |
| `instance` | random id of this client process (tells two Decks with the same name apart) |
| `model` | e.g. `Steam Deck OLED` |
| `state` | `idle` or `busy` (already showing another PC's screen) |
| `width`, `height`, `refresh` | the screen, in pixels and Hz |

## The stream (TCP port 47800)

Every message has an 8-byte header followed by the payload:

| Offset | Type | Field |
|---|---|---|
| 0 | u32 | payload length (at most 8 MiB) |
| 4 | u8 | message type |
| 5 | u8 | flags |
| 6 | u16 | reserved, 0 |

| Type | Name | Direction | Payload |
|---|---|---|---|
| 1 | HELLO | both | `key=value` lines |
| 2 | VIDEO_CONFIG | host → client | stream parameters and decoder configuration |
| 3 | VIDEO_FRAME | host → client | one encoded picture; flag bit 0 marks a keyframe |
| 4 | PING | host → client | clock sample |
| 5 | PONG | client → host | the answer to it |
| 6 | STATUS | host → client | `state=` and `text=` lines, shown on the waiting screen |
| 7 | BYE | both | a reason word |
| 8 | INPUT | client → host | N input events of 12 bytes |
| 9 | STATS | client → host | `key=value` lines |
| 10 | REQUEST_IDR | client → host | empty: "send a keyframe" |

Unknown message types are ignored, so either side can be extended without breaking the other.

### Greeting

1. The host connects and sends HELLO: `proto=1`, `role=host`, `version`, `name`.
2. The client answers with HELLO: `proto=1`, `role=client`, `name`, `version`, `instance`,
   `model`, `width`, `height`, `refresh`, `decoder` (`vaapi` or `software`) and `link` — the
   link this connection arrived over, as only the client can know it: `usb` (the cable),
   `wifi`, `ethernet` or `local`. Both programs show it; a client that does not send it is
   classified by its address.
3. If the `proto` numbers differ, the side that notices sends BYE `protocol` and closes.

A client that is already serving a host answers a second connection with BYE `busy` — unless
the first host has been silent for 2.5 seconds, in which case the new one takes over (this
is what lets a restarted host reconnect at once).

### Video

**VIDEO_CONFIG** (sent before the first frame and again whenever the encoder is restarted):

| Offset | Type | Field |
|---|---|---|
| 0 | u8 | codec: 1 = H.264 |
| 1 | u8 | reserved |
| 2 | u16 | width |
| 4 | u16 | height |
| 6 | u16 | frames per second |
| 8 | u32 | bitrate, kbit/s |
| 12 | u16 | length of the decoder configuration |
| 14 | u16 | length of the encoder name |
| 16 | … | decoder configuration (SPS and PPS, Annex B), then the encoder name (UTF‑8) |

**VIDEO_FRAME**:

| Offset | Type | Field |
|---|---|---|
| 0 | u32 | frame index |
| 4 | u32 | presentation time, ms |
| 8 | u64 | host clock when the frame left the encoder, µs |
| 16 | … | one access unit, Annex B |

The stream has no B-frames and each frame is sent the moment it is encoded. The client
decodes every frame (they depend on each other) but shows only the newest one it has: if
more frames are already waiting in the socket, the older ones are decoded without being
displayed. After a decoding error it sends REQUEST_IDR. The host accepts a request as
soon as it has sent the first frame and restarts the encoder with a keyframe. The host
limits accepted requests to one per 1.5 seconds. The client retries an unanswered
request after 1.5, 3, 6 and then 12 seconds, stopping on successful decode or stream
reconfiguration. A new failure before successful decode retains the backoff.

### Clock and latency

Once a second the host sends **PING**: `u32 seq`, `u32 rtt_us` (the round trip it measured
last), `u64 host_time_us`, `i64 clock_offset_us` (client clock minus host clock, as the host
currently estimates it). The client answers with **PONG**: `u32 seq`, `u32 reserved`,
`u64 host_time_us` (echoed), `u64 client_time_us`. From the offset and the time stamp in
each VIDEO_FRAME the client estimates time from the host send timestamp to texture
upload. It uses the offset from the shortest of the last ten round trips, while the
displayed RTT is the most recent round trip.

### Input

**INPUT** carries one or more events of 12 bytes: `u8 kind`, `u8 id`, `u16 state`, `i32 x`,
`i32 y`. Absolute coordinates run from 0 to 65535 across the video picture (not across the
Deck's screen: black bars are excluded), so the host can map them to the display it streams.

| Kind | Name | Fields |
|---|---|---|
| 1 | TOUCH_DOWN | `id` finger 0..9, `x`, `y` absolute |
| 2 | TOUCH_MOVE | same |
| 3 | TOUCH_UP | same |
| 4 | TOUCH_CANCEL | all fingers lifted without acting |
| 5 | MOUSE_ABS | `x`, `y` absolute |
| 6 | MOUSE_REL | `x`, `y` movement in host pixels |
| 7 | MOUSE_BUTTON | `id` 1 left, 2 middle, 3 right, 4 and 5 extra; `state` 1 down, 0 up |
| 8 | MOUSE_WHEEL | `x` horizontal, `y` vertical, in 1/120 of a notch |
| 9 | KEY | `x` USB HID usage (keyboard page); `state` 1 down, 0 up |

When the connection ends the host releases every key, button and finger that is still down.

### Status, statistics, goodbye

**STATUS** tells the client what the host is doing while there is no picture: `state` is
`starting` or `error`, `text` is a sentence for the waiting screen in the host's language.

**STATS** is sent by the client once a second: `fps`, `mbit`, `latency_ms` (−1 until the
clocks are matched), `decode_ms`, `dropped`, `decoder`, `queue` (frames the decoder holds
back; anything but 0 means added delay).

**BYE** carries one word:

| Word | Sent by | Meaning |
|---|---|---|
| `quit` | client | the client is exiting; the host goes back to looking for a Deck |
| `user` | client | "Disconnect" was chosen on the Deck; the host leaves this Deck alone until Start is pressed on the PC |
| `busy` | client | it is showing another PC's screen |
| `protocol` | either | the versions do not match |
| `stopped` | host | streaming was stopped on the PC; the client returns to its waiting screen |

### Timeouts

| Who | Waits for | For |
|---|---|---|
| host | TCP connection | 4 s |
| both | the other side's HELLO | 5 s |
| client | any data from the host | 6 s, then it returns to the waiting screen |
| host | any data from the client | 8 s |
