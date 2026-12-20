/* Emulate a decoder that must drain a delayed frame before it can accept
 * this packet. Never feed random data to the real H.264 decoder here. */
#include "../client/src/video.h"
#include <assert.h>
#include <string.h>

static int sends, receives;
static int scenario;

int __wrap_avcodec_send_packet(AVCodecContext *ctx, const AVPacket *pkt) {
    assert(ctx && pkt->size == 3 && memcmp(pkt->data, "abc", 3) == 0);
    assert(pkt->flags & AV_PKT_FLAG_KEY);
    sends++;
    return (sends == 1 || scenario == 2) ? AVERROR(EAGAIN) : 0;
}

int __wrap_avcodec_receive_frame(AVCodecContext *ctx, AVFrame *frame) {
    assert(ctx);
    receives++;
    if (receives == 2 || receives == 4) return AVERROR(EAGAIN);
    if (scenario == 1 && receives == 3) return AVERROR_INVALIDDATA;
    frame->format = AV_PIX_FMT_YUV420P;
    frame->width = frame->height = 16;
    frame->pts = receives;
    return av_frame_get_buffer(frame, 32);
}

int main(void) {
    Video v;
    assert(video_init(&v, DEC_SOFTWARE) == 0);
    for (scenario = 0; scenario < 3; scenario++) {
        assert(video_configure(&v, 16, 16, NULL, 0) == 0);
        v.packets_in = 1;
        sends = receives = 0;
        AVFrame *out = NULL;
        int ret = video_decode(&v, (const uint8_t *)"abc", 3, true, true, &out);
        assert(sends == 2);
        if (!scenario) {
            assert(ret == 1 && out && out->pts == 3);
            assert(v.packets_in == 2 && v.frames_out == 2);
        } else {
            assert(ret < 0 && !out);
        }
        av_frame_free(&out);
    }
    video_free(&v);
    return 0;
}
