#ifndef DECKDISPLAY_VIDEO_H
#define DECKDISPLAY_VIDEO_H
#include <stdbool.h>
#include <stdint.h>

enum { DEC_AUTO=0, DEC_SOFTWARE=2 };

typedef struct VideoFrame {
    int width, height, linesize[3];
    uint8_t *data[3];
    uint8_t pixels[];
} VideoFrame;

typedef struct Video {
    void *decoder;
    uint8_t *extradata;
    int extradata_len;
    int width, height;
    uint64_t packets_in, frames_out;
} Video;

int video_init(Video *v, int pref);
void video_free(Video *v);
void video_frame_free(VideoFrame **frame);
int video_configure(Video *v, int width, int height, const uint8_t *extra, int len);
int video_decode(Video *v, const uint8_t *data, int size, bool keyframe, bool want_output, VideoFrame **out);
const char *video_decoder_name(const Video *v);
#endif
