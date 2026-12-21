/* OpenH264 decoder. The network thread owns the decoder and passes owned I420
 * frames to the renderer. The decoder's own planes expire on the next call. */
#include "video.h"
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <wels/codec_api.h>

int video_init(Video *v, int pref) {
    (void)pref;
    memset(v, 0, sizeof(*v));
    return 0;
}

void video_free(Video *v) {
    ISVCDecoder *dec = v->decoder;
    if (dec) {
        (*dec)->Uninitialize(dec);
        WelsDestroyDecoder(dec);
    }
    free(v->extradata);
    memset(v, 0, sizeof(*v));
}

void video_frame_free(VideoFrame **frame) {
    free(*frame);
    *frame = NULL;
}

int video_configure(Video *v, int w, int h, const uint8_t *extra, int len) {
    video_free(v);
    if (w <= 0 || h <= 0 || w > 8192 || h > 8192 || (w | h) & 1 || len < 0 || len > 1048576)
        return -1;
    ISVCDecoder *dec = NULL;
    if (WelsCreateDecoder(&dec) != 0 || !dec) return -1;
    SDecodingParam settings = {0};
    settings.sVideoProperty.size = sizeof(settings.sVideoProperty);
    settings.sVideoProperty.eVideoBsType = VIDEO_BITSTREAM_AVC;
    settings.eEcActiveIdc = ERROR_CON_DISABLE;
    if ((*dec)->Initialize(dec, &settings) != 0) {
        WelsDestroyDecoder(dec);
        return -1;
    }
    v->decoder = dec;
    v->width = w;
    v->height = h;
    if (len) {
        v->extradata = malloc((size_t)len);
        if (!v->extradata) { video_free(v); return -1; }
        memcpy(v->extradata, extra, (size_t)len);
        v->extradata_len = len;
    }
    return 0;
}

int video_decode(Video *v, const uint8_t *data, int size, bool key, bool want, VideoFrame **out) {
    ISVCDecoder *dec = v->decoder;
    *out = NULL;
    if (!dec || size <= 0 || size > INT_MAX - v->extradata_len) return -1;
    uint8_t *joined = NULL;
    if (key && v->extradata_len) {
        joined = malloc((size_t)size + v->extradata_len);
        if (!joined) return -1;
        memcpy(joined, v->extradata, v->extradata_len);
        memcpy(joined + v->extradata_len, data, size);
        data = joined;
        size += v->extradata_len;
    }
    unsigned char *planes[3] = {0};
    SBufferInfo info = {0};
    DECODING_STATE state = (*dec)->DecodeFrameNoDelay(dec, data, size, planes, &info);
    free(joined);
    if (state != dsErrorFree) return -1;
    /* Each protocol message is one complete access unit with no B-frames.
     * OpenH264 can hold the first picture of a high-profile stream for
     * reordering even with DecodeFrameNoDelay. Present it on this tick. */
    if (!info.iBufferStatus) {
        int eos = 1;
        (*dec)->SetOption(dec, DECODER_OPTION_END_OF_STREAM, &eos);
        state = (*dec)->FlushFrame(dec, planes, &info);
        eos = 0;
        (*dec)->SetOption(dec, DECODER_OPTION_END_OF_STREAM, &eos);
        if (state != dsErrorFree) return -1;
    }
    v->packets_in++;
    if (info.iBufferStatus != 1) return 0;
    v->frames_out++;
    if (!want) return 0;
    int w = v->width, h = v->height;
    if (info.UsrData.sSystemBuffer.iWidth != w || info.UsrData.sSystemBuffer.iHeight != h)
        return -1;
    size_t area = (size_t)w * h;
    VideoFrame *frame = malloc(sizeof(*frame) + area + area / 2);
    if (!frame) return -1;
    frame->width = w;
    frame->height = h;
    uint8_t *p = frame->pixels;
    for (int i = 0; i < 3; i++) {
        int stride = info.UsrData.sSystemBuffer.iStride[i != 0];
        int width = i ? w/2 : w, height = i ? h/2 : h;
        if (!planes[i] || stride < width) { free(frame); return -1; }
        frame->data[i] = p;
        frame->linesize[i] = width;
        for (int j = 0; j < height; j++, p += width)
            memcpy(p, planes[i] + (size_t)j * stride, width);
    }
    *out = frame;
    return 1;
}

const char *video_decoder_name(const Video *v) {
    (void)v;
    return "CPU";
}
