/* SPDX-License-Identifier: LGPL-2.1-or-later
 * WCR's standalone FFmpeg adapter. A read-only file handle is received on stdin;
 * custom seekable I/O sends raw f32le on stdout. No filename is accepted.
 */
#define _WIN32_WINNT 0x0602
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/channel_layout.h>
#include <libavutil/mem.h>
#include <libswresample/swresample.h>

#define READ_CHUNK (64 * 1024)
#define OUTPUT_RATE 48000
#define OUTPUT_FRAME_BYTES (2 * sizeof(float))
#define IO_BUFFER (32 * 1024)
#define FORMATS "aac,ac3,aiff,ape,asf,caf,flac,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,ogg,wav,wv"

enum { INVALID_AUDIO = 1, IO_FAILED = 3 };

typedef struct {
    HANDLE file, event;
    int64_t length, position;
    int failed;
} Input;

typedef struct {
    SwrContext *swr;
    AVChannelLayout layout;
    enum AVSampleFormat format;
    int rate, wrote_samples;
} Output;

static int read_file(void *opaque, uint8_t *buffer, int size)
{
    Input *in = opaque;
    int64_t remaining = in->length - in->position;
    if (!remaining) return AVERROR_EOF;
    if (size > READ_CHUNK) size = READ_CHUNK;
    if (size > remaining) size = (int)remaining;
    uint64_t position = (uint64_t)in->position;
    OVERLAPPED request = {0};
    request.Offset = (DWORD)position;
    request.OffsetHigh = (DWORD)(position >> 32);
    /* The duplicated file may already be bound to the parent's .NET completion port.
     * A tagged event prevents the kernel from posting this child-local OVERLAPPED there. */
    request.hEvent = (HANDLE)((uintptr_t)in->event | 1);
    DWORD got = 0;
    if ((!ReadFile(in->file, buffer, (DWORD)size, &got, &request) &&
         (GetLastError() != ERROR_IO_PENDING || !GetOverlappedResult(in->file, &request, &got, TRUE))) || !got) {
        in->failed = 1;
        return AVERROR(EIO);
    }
    in->position += got;
    return (int)got;
}

static int64_t seek_file(void *opaque, int64_t offset, int whence)
{
    Input *in = opaque;
    int64_t base;
    switch (whence & ~AVSEEK_FORCE) {
        case AVSEEK_SIZE: return in->length;
        case SEEK_SET: base = 0; break;
        case SEEK_CUR: base = in->position; break;
        case SEEK_END: base = in->length; break;
        default: return AVERROR(EINVAL);
    }
    if (offset < -base || offset > in->length - base) return AVERROR(EINVAL);
    return in->position = base + offset;
}

static int deny_open(AVFormatContext *ctx, AVIOContext **out, const char *url,
                     int flags, AVDictionary **options)
{
    (void)ctx; (void)out; (void)url; (void)flags; (void)options;
    return AVERROR(EACCES);
}

static int write_output(Output *out, const AVFrame *frame)
{
    if (frame) {
        if (frame->sample_rate < 1000 || frame->sample_rate > 384000 ||
            frame->ch_layout.nb_channels < 1 || frame->ch_layout.nb_channels > 8 ||
            frame->nb_samples < 0 || frame->nb_samples > 262144 || frame->format < 0 ||
            (frame->flags & AV_FRAME_FLAG_CORRUPT) || frame->decode_error_flags)
            return INVALID_AUDIO;
        if (!out->swr) {
            AVChannelLayout stereo = AV_CHANNEL_LAYOUT_STEREO;
            if (av_channel_layout_copy(&out->layout, &frame->ch_layout) < 0) return INVALID_AUDIO;
            out->rate = frame->sample_rate;
            out->format = frame->format;
            if (swr_alloc_set_opts2(&out->swr, &stereo, AV_SAMPLE_FMT_FLT, OUTPUT_RATE,
                                   &out->layout, out->format, out->rate, 0, NULL) < 0 ||
                swr_init(out->swr) < 0) return INVALID_AUDIO;
        } else if (out->rate != frame->sample_rate || out->format != frame->format ||
                   av_channel_layout_compare(&out->layout, &frame->ch_layout)) return INVALID_AUDIO;
    } else if (!out->swr) return INVALID_AUDIO;

    /* Bound each PCM block independently of the clip length and source frame size. */
    float chunk[4096 * 2];
    const uint8_t **input = frame ? (const uint8_t **)frame->extended_data : NULL;
    int count = frame ? frame->nb_samples : 0;
    for (;;) {
        uint8_t *data = (uint8_t *)chunk;
        int produced = swr_convert(out->swr, &data, 4096, input, count);
        if (produced < 0) return INVALID_AUDIO;
        size_t size = (size_t)produced * OUTPUT_FRAME_BYTES;
        if (fwrite(data, 1, size, stdout) != size) return IO_FAILED;
        if (size) out->wrote_samples = 1;
        if (produced < 4096) return 0;
        /* Non-NULL with zero count drains buffered samples without triggering EOF flush. */
        count = 0;
    }
}

static int consume(AVCodecContext *codec, AVFrame *frame, const AVPacket *packet, Output *out)
{
    if (avcodec_send_packet(codec, packet) < 0) return INVALID_AUDIO;
    for (;;) {
        int ret = avcodec_receive_frame(codec, frame);
        if (ret == AVERROR_EOF || ret == AVERROR(EAGAIN)) return 0;
        if (ret < 0) return INVALID_AUDIO;
        ret = write_output(out, frame);
        av_frame_unref(frame);
        if (ret) return ret;
    }
}

static int decode(Input *in)
{
    int result = INVALID_AUDIO, read_status, index;
    const AVCodec *decoder = NULL;
    AVFormatContext *fmt = avformat_alloc_context();
    AVCodecContext *codec = NULL;
    AVIOContext *io = NULL;
    AVPacket *packet = av_packet_alloc();
    AVFrame *frame = av_frame_alloc();
    uint8_t *io_buffer = av_malloc(IO_BUFFER);
    Output out = {0};
    if (!fmt || !packet || !frame || !io_buffer) goto cleanup;
    io = avio_alloc_context(io_buffer, IO_BUFFER, 0, in, read_file, NULL, seek_file);
    if (!io) goto cleanup;
    io_buffer = NULL;
    io->seekable = AVIO_SEEKABLE_NORMAL;
    fmt->pb = io;
    fmt->io_open = deny_open;
    fmt->flags |= AVFMT_FLAG_CUSTOM_IO;
    fmt->error_recognition = AV_EF_EXPLODE;
    fmt->max_streams = 8;
    fmt->max_index_size = 2 * 1024 * 1024;
    fmt->max_picture_buffer = 2 * 1024 * 1024;
    fmt->probesize = 1024 * 1024;
    fmt->max_analyze_duration = 3 * AV_TIME_BASE;
    fmt->format_whitelist = av_strdup(FORMATS);
    if (!fmt->format_whitelist || avformat_open_input(&fmt, NULL, NULL, NULL) < 0 ||
        avformat_find_stream_info(fmt, NULL) < 0) goto cleanup;
    index = av_find_best_stream(fmt, AVMEDIA_TYPE_AUDIO, -1, -1, &decoder, 0);
    if (index < 0 || !decoder) goto cleanup;
    codec = avcodec_alloc_context3(decoder);
    if (!codec || avcodec_parameters_to_context(codec, fmt->streams[index]->codecpar) < 0) goto cleanup;
    codec->thread_count = 1;
    codec->err_recognition = AV_EF_EXPLODE;
    if (avcodec_open2(codec, decoder, NULL) < 0) goto cleanup;

    while ((read_status = av_read_frame(fmt, packet)) >= 0) {
        if (packet->stream_index == index) {
            result = (packet->flags & AV_PKT_FLAG_CORRUPT) ? INVALID_AUDIO : consume(codec, frame, packet, &out);
            if (result) goto cleanup;
        }
        av_packet_unref(packet);
    }
    if (in->failed || read_status != AVERROR_EOF || (io->error < 0 && io->error != AVERROR_EOF)) {
        result = INVALID_AUDIO;
        goto cleanup;
    }
    result = consume(codec, frame, NULL, &out);
    if (!result) result = write_output(&out, NULL);
    if (!result && !out.wrote_samples) result = INVALID_AUDIO;
    if (!result && fflush(stdout) != 0) result = IO_FAILED;

cleanup:
    av_free(io_buffer);
    av_packet_free(&packet);
    av_frame_free(&frame);
    avcodec_free_context(&codec);
    avformat_close_input(&fmt);
    if (io) av_freep(&io->buffer);
    avio_context_free(&io);
    swr_free(&out.swr);
    av_channel_layout_uninit(&out.layout);
    return result;
}

int main(int argc, char **argv)
{
    (void)argv;
    /* First lock down late DLL loads, and accept precisely the redirected stdio contract. */
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX);
    if (argc != 1 || !SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32) ||
        GetFileType(GetStdHandle(STD_INPUT_HANDLE)) != FILE_TYPE_PIPE ||
        GetFileType(GetStdHandle(STD_OUTPUT_HANDLE)) != FILE_TYPE_PIPE ||
        _setmode(_fileno(stdin), _O_BINARY) == -1 || _setmode(_fileno(stdout), _O_BINARY) == -1)
        return IO_FAILED;
    /* A fixed-size child-local handle arrives only after the desktop arms the Job. */
    uint64_t ticket;
    if (fread(&ticket, 1, sizeof(ticket), stdin) != sizeof(ticket) ||
        fgetc(stdin) != EOF || ferror(stdin)) return IO_FAILED;
    HANDLE file = (HANDLE)(uintptr_t)ticket;
    LARGE_INTEGER length;
    if (GetFileType(file) != FILE_TYPE_DISK || !GetFileSizeEx(file, &length) || length.QuadPart <= 0)
        return INVALID_AUDIO;
    HANDLE event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!event) return IO_FAILED;
    av_log_set_level(AV_LOG_QUIET);
    av_max_alloc(48 * 1024 * 1024);
    Input in = { file, event, length.QuadPart, 0, 0 };
    int result = decode(&in);
    CloseHandle(event);
    CloseHandle(file);
    return result;
}
