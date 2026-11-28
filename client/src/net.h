/* DeckDisplay client - network thread: discovery, the host connection and decoding. */
#ifndef DECKDISPLAY_NET_H
#define DECKDISPLAY_NET_H

#include <stddef.h>
#include <stdint.h>

#include "common.h"
#include "video.h"

typedef struct Net Net;

/* Opens the sockets and starts the thread. Returns NULL (after logging) on failure. */
Net *net_start(App *app, Video *video, bool discovery);
void net_stop(Net *net);

/* All of these may be called from the main thread. */
void net_send_input(Net *net, const uint8_t *events, size_t len); /* len: N * DD_INPUT_EVENT_SIZE */
void net_send_text(Net *net, int type, const char *text);
void net_disconnect(Net *net, const char *reason);

#endif
