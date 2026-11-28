/* DeckDisplay client - H.264 decoder (VA-API with a software fallback). */
#ifndef DECKDISPLAY_VIDEO_H
#define DECKDISPLAY_VIDEO_H

#include <stdbool.h>
#include <stdint.h>

#include <libavcodec/avcodec.h>

enum { DEC_AUTO = 0, DEC_VAAPI = 1, DEC_SOFTWARE = 2 };

typedef struct Video {
    AVCodecContext *ctx;
    AVBufferRef *hw_device; /* NULL: software decoding only */
    AVPacket *pkt;
    AVFrame *frame;
    int pref;
    bool hw_in_use;  /* the most recent frame came out of the hardware decoder */
    bool hw_failed;  /* hardware decoding was tried and given up on */
    uint8_t *extradata;
    int extradata_len;
    int width, height;
    int errors; /* consecutive decode errors */
    uint64_t packets_in, frames_out; /* their difference is what the decoder is holding back */
} Video;

int video_init(Video *v, int pref);
void video_free(Video *v);

/* (Re)creates the decoder for a new stream. extradata is Annex B SPS/PPS and may be empty. */
int video_configure(Video *v, int width, int height, const uint8_t *extradata, int extradata_len);

/* Decodes one access unit.
 * Returns 1 and sets *out (caller frees) when a displayable frame was produced,
 * 0 when the frame was decoded but not returned (want_output false, or decoder delay),
 * and a negative value on error - the caller should then ask the host for a keyframe. */
int video_decode(Video *v, const uint8_t *data, int size, bool keyframe, bool want_output, AVFrame **out);

const char *video_decoder_name(const Video *v);

#endif
