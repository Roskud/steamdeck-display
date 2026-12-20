/* DeckDisplay client - H.264 decoder (VA-API with a software fallback). */
#include "video.h"

#include <string.h>

#include <libavutil/hwcontext.h>
#include <libavutil/pixdesc.h>

#include "common.h"

static enum AVPixelFormat pick_format(AVCodecContext *ctx, const enum AVPixelFormat *fmts) {
    Video *v = ctx->opaque;
    if (v && v->hw_device && !v->hw_failed) {
        for (const enum AVPixelFormat *p = fmts; *p != AV_PIX_FMT_NONE; p++) {
            if (*p == AV_PIX_FMT_VAAPI) {
                return *p;
            }
        }
    }
    /* First software format on offer (libavcodec lists hardware formats first). */
    for (const enum AVPixelFormat *p = fmts; *p != AV_PIX_FMT_NONE; p++) {
        const AVPixFmtDescriptor *d = av_pix_fmt_desc_get(*p);
        if (d && !(d->flags & AV_PIX_FMT_FLAG_HWACCEL)) {
            return *p;
        }
    }
    return AV_PIX_FMT_NONE;
}

static void open_hw_device(Video *v) {
    /* The DRM render node works in every session type (gamescope, X11, Wayland, headless);
     * passing NULL lets libavutil try the X11 display as a last resort. */
    static const char *const nodes[] = {"/dev/dri/renderD128", "/dev/dri/renderD129", NULL};
    for (size_t i = 0; i < sizeof(nodes) / sizeof(nodes[0]); i++) {
        if (av_hwdevice_ctx_create(&v->hw_device, AV_HWDEVICE_TYPE_VAAPI, nodes[i], NULL, 0) >= 0) {
            LOGI("VA-API device opened (%s)", nodes[i] ? nodes[i] : "default");
            return;
        }
    }
    v->hw_device = NULL;
    LOGW("VA-API is not available, decoding on the CPU");
}

int video_init(Video *v, int pref) {
    memset(v, 0, sizeof(*v));
    v->pref = pref;
    v->pkt = av_packet_alloc();
    v->frame = av_frame_alloc();
    if (!v->pkt || !v->frame) {
        return -1;
    }
    if (pref != DEC_SOFTWARE) {
        open_hw_device(v);
    }
    return 0;
}

void video_free(Video *v) {
    avcodec_free_context(&v->ctx);
    av_buffer_unref(&v->hw_device);
    av_packet_free(&v->pkt);
    av_frame_free(&v->frame);
    av_freep(&v->extradata);
}

static int open_decoder(Video *v) {
    avcodec_free_context(&v->ctx);
    const AVCodec *codec = avcodec_find_decoder(AV_CODEC_ID_H264);
    if (!codec) {
        LOGE("this FFmpeg build has no H.264 decoder");
        return -1;
    }
    AVCodecContext *ctx = avcodec_alloc_context3(codec);
    if (!ctx) {
        return -1;
    }
    ctx->opaque = v;
    ctx->flags |= AV_CODEC_FLAG_LOW_DELAY;
    ctx->flags2 |= AV_CODEC_FLAG2_FAST;
    /* Frame threading would hold back (thread_count - 1) frames; slices add no delay. */
    ctx->thread_type = FF_THREAD_SLICE;
    ctx->thread_count = 4;
    ctx->get_format = pick_format;
    if (v->width > 0 && v->height > 0) {
        ctx->width = v->width;
        ctx->height = v->height;
    }
    if (v->hw_device && !v->hw_failed) {
        ctx->hw_device_ctx = av_buffer_ref(v->hw_device);
    }
    if (v->extradata_len > 0) {
        ctx->extradata = av_mallocz((size_t)v->extradata_len + AV_INPUT_BUFFER_PADDING_SIZE);
        if (!ctx->extradata) {
            avcodec_free_context(&ctx);
            return -1;
        }
        memcpy(ctx->extradata, v->extradata, (size_t)v->extradata_len);
        ctx->extradata_size = v->extradata_len;
    }
    if (avcodec_open2(ctx, codec, NULL) < 0) {
        LOGE("could not open the H.264 decoder");
        avcodec_free_context(&ctx);
        return -1;
    }
    v->ctx = ctx;
    /* A new config is not evidence that the hardware decoded a frame. */
    v->packets_in = v->frames_out = 0;
    return 0;
}

int video_configure(Video *v, int width, int height, const uint8_t *extradata, int extradata_len) {
    av_freep(&v->extradata);
    v->extradata_len = 0;
    if (extradata_len > 0) {
        v->extradata = av_malloc((size_t)extradata_len);
        if (!v->extradata) {
            return -1;
        }
        memcpy(v->extradata, extradata, (size_t)extradata_len);
        v->extradata_len = extradata_len;
    }
    v->width = width;
    v->height = height;
    v->hw_in_use = false;
    return open_decoder(v);
}

/* Gives up on the hardware decoder and continues in software. */
static void fall_back_to_software(Video *v) {
    if (v->hw_failed || !v->hw_device) {
        return;
    }
    LOGW("hardware decoding failed, switching to the software decoder");
    v->hw_failed = true;
    v->hw_in_use = false;
    open_decoder(v);
}

int video_decode(Video *v, const uint8_t *data, int size, bool keyframe, bool want_output, AVFrame **out) {
    *out = NULL;
    if (!v->ctx || size <= 0) {
        return -1;
    }
    av_packet_unref(v->pkt);
    if (av_new_packet(v->pkt, size) < 0) {
        return -1;
    }
    memcpy(v->pkt->data, data, (size_t)size);
    if (keyframe) {
        v->pkt->flags |= AV_PKT_FLAG_KEY;
    }

    int ret = avcodec_send_packet(v->ctx, v->pkt);
    if (ret == AVERROR(EAGAIN)) {
        /* This packet was not consumed. Drain older pictures without a GPU
         * readback, then submit the exact same reference once more. */
        while ((ret = avcodec_receive_frame(v->ctx, v->frame)) >= 0) {
            v->frames_out++;
            av_frame_unref(v->frame);
        }
        if (ret == AVERROR(EAGAIN)) {
            ret = avcodec_send_packet(v->ctx, v->pkt);
        }
    }
    av_packet_unref(v->pkt);
    if (ret < 0) {
        if (++v->errors >= 3) {
            fall_back_to_software(v);
        }
        return -1;
    }

    v->packets_in++;
    int result = 0;
    while ((ret = avcodec_receive_frame(v->ctx, v->frame)) >= 0) {
        bool hw = v->frame->format == AV_PIX_FMT_VAAPI;
        v->hw_in_use = hw;
        v->errors = 0;
        v->frames_out++;
        if (want_output) {
            AVFrame *o = av_frame_alloc();
            int err = o ? 0 : -1;
            if (!err && hw) {
                /* Copy the decoded surface out of GPU memory (NV12). */
                err = av_hwframe_transfer_data(o, v->frame, 0);
                if (!err) {
                    av_frame_copy_props(o, v->frame);
                }
            } else if (!err) {
                av_frame_move_ref(o, v->frame);
            }
            if (err) {
                av_frame_free(&o);
                av_frame_unref(v->frame);
                if (hw) {
                    fall_back_to_software(v);
                }
                return -1;
            }
            av_frame_free(out);
            *out = o;
            result = 1;
        }
        av_frame_unref(v->frame);
    }
    if (ret != AVERROR(EAGAIN)) {
        av_frame_free(out);
        if (++v->errors >= 3) {
            fall_back_to_software(v);
        }
        return -1;
    }
    return result;
}

const char *video_decoder_name(const Video *v) {
    return v->hw_in_use ? "VA-API" : "CPU";
}
