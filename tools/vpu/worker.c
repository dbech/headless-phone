/*
 * Pure-bionic ARM64 Chips&Media WAVE6770 VPU hardware codec worker for
 * Google Pixel 10 Pro Fold (rango / Tensor G5 lga).
 *
 * Drives /dev/vpu directly on vanilla Debian arm64 Linux via Android's
 * read-only /vendor/lib64/libgc2_vdi_vpu.so and read-only bionic runtime
 * extracted from `super` — zero Android init, zero Binder, zero Gralloc,
 * zero shims, zero proprietary binary redistribution.
 *
 * Subcommands:
 *   headless-vpu-worker info
 *   headless-vpu-worker encode --codec h264|hevc|av1 --width W --height H
 *       [--fps F] [--bitrate B] [--gop G] [--h264-profile baseline|main|high]
 *       [--rc vbr|cbr] [-i PATH|-] [-o PATH|-] [--max-frames N] [-v]
 *   headless-vpu-worker decode --codec h264|hevc|vp9|av1 -i PATH|-
 *       [-o PATH|-] [--null] [--max-frames N] [--json] [-v]
 *
 * Environment overrides:
 *   HEADLESS_VPU_LIB  Explicit libgc2_vdi_vpu.so path
 *                     (default: /vendor/lib64/libgc2_vdi_vpu.so).
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

#include "vpu_abi.h"

/* Freestanding Bionic libc / libdl declarations */
extern void __libc_init(void *raw_args, void (*onexit)(void),
                        int (*slingshot)(int, char **, char **), void *structors);
extern void *dlopen(const char *filename, int flag);
extern void *dlsym(void *handle, const char *symbol);
extern int dlclose(void *handle);
extern const char *dlerror(void);
extern int open(const char *pathname, int flags, ...);
extern int close(int fd);
extern int dup(int oldfd);
extern int dup2(int oldfd, int newfd);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern long lseek(int fd, long offset, int whence);
extern int ioctl(int fd, unsigned long req, ...);
extern void *mmap(void *addr, size_t length, int prot, int flags, int fd, long offset);
extern int munmap(void *addr, size_t length);
extern void *malloc(size_t size);
extern void *calloc(size_t nmemb, size_t size);
extern void *realloc(void *ptr, size_t size);
extern void free(void *ptr);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memmove(void *dst, const void *src, size_t n);
extern void *memset(void *s, int c, size_t n);
extern int memcmp(const void *s1, const void *s2, size_t n);
extern int strcmp(const char *s1, const char *s2);
extern int strncmp(const char *s1, const char *s2, size_t n);
extern unsigned long strlen(const char *s);
extern long strtol(const char *nptr, char **endptr, int base);
extern unsigned long strtoul(const char *nptr, char **endptr, int base);
extern double strtod(const char *nptr, char **endptr);
extern char *getenv(const char *name);
extern int fprintf(void *stream, const char *fmt, ...);
extern int snprintf(char *str, size_t size, const char *fmt, ...);
extern int dprintf(int fd, const char *fmt, ...);
extern int fflush(void *stream);
extern int clock_gettime(int clk_id, void *tp);
extern int usleep(uint32_t usec);
extern int *__errno(void);
extern const char *strerror(int errnum);
extern void *stderr;

/* Bionic LP64 (arm64) struct sigaction layout: sa_flags is at offset 0. */
struct sigaction_b {
    int sa_flags;
    int _pad;
    void (*sa_handler)(int);
    uint64_t sa_mask;
    void (*sa_restorer)(void);
};
extern int sigaction(int signum, const struct sigaction_b *act, struct sigaction_b *oldact);

/* POSIX / Linux constants (arm64) */
#define RTLD_NOW          0x0002
#define O_RDONLY          0
#define O_WRONLY          1
#define O_CREAT           0x0040
#define O_TRUNC           0x0200
#define SEEK_SET          0
#define SEEK_END          2
#define EINTR             4
#define EIO               5
#define EPIPE             32
#define SIGPIPE           13
#define SIG_IGN_B         ((void (*)(int))1)
#define PROT_READ         1
#define PROT_WRITE        2
#define MAP_SHARED        1
#define MAP_FAILED        ((void *)-1)
#define CLOCK_MONOTONIC   1

#define DEFAULT_VPU_LIB   "/vendor/lib64/libgc2_vdi_vpu.so"
#define VPU_CORE_IDX      0
#define VPU_IRQ_TIMEOUT   5000 /* ms */
#define MAX_FB_SLOTS      62
#define MAX_DISP_BUFS     24
#define ENC_SRC_SLOTS     4
#define ENC_BS_MIN_SIZE   (4 * 1024 * 1024)
#define DEC_BS_INIT_SIZE  (4 * 1024 * 1024)

struct timespec_b {
    long tv_sec;
    long tv_nsec;
};

static int g_verbose = 0;

static double now_sec(void) {
    struct timespec_b ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static void dma_sync(int fd, uint64_t flags) {
    if (fd < 0) return;
    uint64_t sync_flags = flags;
    (void)ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync_flags);
}

static int write_all(int fd, const uint8_t *buf, size_t len) {
    size_t done = 0;
    while (done < len) {
        long n = write(fd, buf + done, len - done);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) {
            *__errno() = EIO;
            return -1;
        }
        done += (size_t)n;
    }
    return 0;
}

/* Read exact count bytes; returns 1 on full read, 0 on clean EOF at byte 0, -1 on short/error */
static int read_exact(int fd, uint8_t *buf, size_t len) {
    size_t done = 0;
    while (done < len) {
        long n = read(fd, buf + done, len - done);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) {
            return (done == 0) ? 0 : -1;
        }
        done += (size_t)n;
    }
    return 1;
}

static uint8_t *read_entire_fd(int fd, size_t *out_len) {
    size_t cap = 1024 * 1024;
    size_t len = 0;
    uint8_t *buf = (uint8_t *)malloc(cap);
    if (!buf) return NULL;
    for (;;) {
        if (len + 262144 > cap) {
            size_t new_cap = cap * 2;
            uint8_t *nb = (uint8_t *)realloc(buf, new_cap);
            if (!nb) {
                free(buf);
                return NULL;
            }
            buf = nb;
            cap = new_cap;
        }
        long n = read(fd, buf + len, cap - len);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            free(buf);
            return NULL;
        }
        if (n == 0) break;
        len += (size_t)n;
    }
    *out_len = len;
    return buf;
}

/* ---- Dynamic libgc2_vdi_vpu.so loader ---- */

#define LOAD_SYM(api, field)                                                       \
    do {                                                                           \
        void *s_ = dlsym((api)->dl, #field);                                       \
        if (!s_) {                                                                 \
            fprintf(stderr, "headless-vpu-worker: missing symbol %s: %s\n",        \
                    #field, dlerror() ? dlerror() : "unknown");                    \
            return -1;                                                             \
        }                                                                          \
        __builtin_memcpy(&(api)->field, &s_, sizeof(s_));                          \
    } while (0)

static int vpu_load_api(vpu_api_t *api) {
    memset(api, 0, sizeof(*api));
    const char *path = getenv("HEADLESS_VPU_LIB");
    if (!path || path[0] == '\0') path = DEFAULT_VPU_LIB;

    api->dl = dlopen(path, RTLD_NOW);
    if (!api->dl) {
        fprintf(stderr, "headless-vpu-worker: dlopen(%s) failed: %s\n",
                path, dlerror() ? dlerror() : "unknown");
        return -1;
    }

    LOAD_SYM(api, VPU_GetProductId);
    LOAD_SYM(api, VPU_Init);
    LOAD_SYM(api, VPU_DeInit);
    LOAD_SYM(api, VPU_GetVersionInfo);
    LOAD_SYM(api, VPU_GetFrameBufSize);
    LOAD_SYM(api, VPU_GetFrameBufStride);
    LOAD_SYM(api, VPU_WaitInterruptEx);
    LOAD_SYM(api, VPU_ClearInterruptEx);
    LOAD_SYM(api, vdi_allocate_dma_memory);
    LOAD_SYM(api, vdi_free_dma_memory);

    LOAD_SYM(api, VPU_EncOpen);
    LOAD_SYM(api, VPU_EncIssueSeqInit);
    LOAD_SYM(api, VPU_EncCompleteSeqInit);
    LOAD_SYM(api, VPU_EncGetAuxBufSize);
    LOAD_SYM(api, VPU_EncRegisterAuxBuffer);
    LOAD_SYM(api, VPU_EncRegisterFrameBuffer);
    LOAD_SYM(api, VPU_EncGiveCommand);
    LOAD_SYM(api, VPU_EncStartOneFrame);
    LOAD_SYM(api, VPU_EncGetOutputInfo);
    LOAD_SYM(api, VPU_EncClose);

    LOAD_SYM(api, VPU_DecOpen);
    LOAD_SYM(api, VPU_DecSetRdPtr);
    LOAD_SYM(api, VPU_DecUpdateBitstreamBuffer);
    LOAD_SYM(api, VPU_DecIssueSeqInit);
    LOAD_SYM(api, VPU_DecCompleteSeqInit);
    LOAD_SYM(api, VPU_DecGetAuxBufSize);
    LOAD_SYM(api, VPU_DecRegisterAuxBuffer);
    LOAD_SYM(api, VPU_DecAllocateFrameBuffer);
    LOAD_SYM(api, VPU_DecRegisterFrameBufferEx);
    LOAD_SYM(api, VPU_DecRegisterDisplayBuffer);
    LOAD_SYM(api, VPU_DecGetUpdateFrameBufferInfo);
    LOAD_SYM(api, VPU_DecUpdateFrameBuffer);
    LOAD_SYM(api, VPU_DecStartOneFrame);
    LOAD_SYM(api, VPU_DecGetOutputInfo);
    LOAD_SYM(api, VPU_DecGiveCommand);
    LOAD_SYM(api, VPU_DecClose);

    return 0;
}

static int vpu_hw_init(vpu_api_t *api) {
    vpu_init_param_t ip;
    memset(&ip, 0, sizeof(ip));
    ip.f3 = 1;
    int32_t ret = api->VPU_Init(ip, VPU_CORE_IDX);
    if (ret != VPU_RETCODE_SUCCESS && ret != VPU_RETCODE_CALLED_BEFORE) {
        fprintf(stderr, "headless-vpu-worker: VPU_Init failed: %d\n", ret);
        return -1;
    }
    return 0;
}

static int vpu_alloc_dma(vpu_api_t *api, vpu_buffer_t *vb, uint64_t size,
                         int32_t inst_idx, int32_t mem_type) {
    memset(vb, 0, sizeof(*vb));
    vb->size = size;
    vdi_buf_info_t bi = { inst_idx, mem_type, 0 };
    int32_t ret = api->vdi_allocate_dma_memory(VPU_CORE_IDX, vb, &bi);
    if (ret < 0 || vb->phys_addr == 0) {
        fprintf(stderr, "headless-vpu-worker: vdi_allocate_dma_memory(size=%llu, type=0x%x) failed: %d\n",
                (unsigned long long)size, (unsigned)mem_type, ret);
        memset(vb, 0, sizeof(*vb));
        return -1;
    }
    return 0;
}

static void vpu_free_dma(vpu_api_t *api, vpu_buffer_t *vb,
                         int32_t inst_idx, int32_t mem_type) {
    if (!vb || vb->size == 0) return;
    vdi_buf_info_t bi = { inst_idx, mem_type, 0 };
    api->vdi_free_dma_memory(VPU_CORE_IDX, vb, &bi);
    memset(vb, 0, sizeof(*vb));
}

/* ---- IVF container helpers (for AV1 encode / VP9+AV1 decode) ---- */

static void put_le16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v & 0xff);
    p[1] = (uint8_t)((v >> 8) & 0xff);
}
static void put_le32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xff);
    p[1] = (uint8_t)((v >> 8) & 0xff);
    p[2] = (uint8_t)((v >> 16) & 0xff);
    p[3] = (uint8_t)((v >> 24) & 0xff);
}
static void put_le64(uint8_t *p, uint64_t v) {
    put_le32(p, (uint32_t)(v & 0xffffffffULL));
    put_le32(p + 4, (uint32_t)(v >> 32));
}
static uint16_t get_le16(const uint8_t *p) {
    return (uint16_t)p[0] | ((uint16_t)p[1] << 8);
}
static uint32_t get_le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static int write_ivf_header(int fd, const char fourcc[4], uint16_t w, uint16_t h,
                            uint32_t fps, uint32_t frame_count) {
    uint8_t hdr[32];
    memset(hdr, 0, sizeof(hdr));
    memcpy(hdr + 0, "DKIF", 4);
    put_le16(hdr + 4, 0);
    put_le16(hdr + 6, 32);
    memcpy(hdr + 8, fourcc, 4);
    put_le16(hdr + 12, w);
    put_le16(hdr + 14, h);
    put_le32(hdr + 16, fps > 0 ? fps : 30);
    put_le32(hdr + 20, 1);
    put_le32(hdr + 24, frame_count);
    put_le32(hdr + 28, 0);
    return write_all(fd, hdr, sizeof(hdr));
}

static int write_ivf_frame(int fd, const uint8_t *data, uint32_t size, uint64_t pts) {
    uint8_t fhdr[12];
    put_le32(fhdr + 0, size);
    put_le64(fhdr + 4, pts);
    if (write_all(fd, fhdr, sizeof(fhdr)) < 0) return -1;
    if (size > 0 && write_all(fd, data, size) < 0) return -1;
    return 0;
}

/* ---- Subcommand: info ---- */

static int cmd_info(int proto_fd) {
    vpu_api_t api;
    if (vpu_load_api(&api) < 0) return 1;
    if (vpu_hw_init(&api) < 0) {
        dlclose(api.dl);
        return 1;
    }

    int32_t prod_id = api.VPU_GetProductId(VPU_CORE_IDX);
    uint32_t ver = 0, rev = 0, prod = 0;
    int32_t vret = api.VPU_GetVersionInfo(VPU_CORE_IDX, &ver, &rev, &prod);
    api.VPU_DeInit(VPU_CORE_IDX);
    dlclose(api.dl);

    const char *prod_name = (prod_id == VPU_PRODUCT_ID_WAVE677) ? "WAVE677" : "WAVE6";
    dprintf(proto_fd,
            "{"
            "\"device\":\"/dev/vpu\","
            "\"driver\":\"wave6-vpu\","
            "\"product_id\":%d,"
            "\"product_name\":\"%s\","
            "\"fw_version\":%u,"
            "\"fw_revision\":%u,"
            "\"fw_revision_hex\":\"0x%x\","
            "\"version_ok\":%s,"
            "\"encoders\":[\"h264\",\"hevc\",\"av1\"],"
            "\"decoders\":[\"h264\",\"hevc\",\"vp9\",\"av1\"]"
            "}\n",
            prod_id, prod_name, ver, rev, rev,
            (vret == VPU_RETCODE_SUCCESS) ? "true" : "false");
    return 0;
}

/* ---- Subcommand: encode ---- */

typedef struct {
    const char *codec;
    int32_t     std;
    int32_t     width;
    int32_t     height;
    uint32_t    fps;
    uint32_t    bitrate;
    int32_t     gop;
    const char *h264_profile;
    int32_t     cbr;
    const char *in_path;
    const char *out_path;
    int64_t     max_frames;
    int         ivf_wrap;
} enc_opts_t;

static void copy_nv12_to_src_fb(const uint8_t *in_nv12, uint8_t *dst,
                                int32_t w, int32_t h,
                                int32_t aligned_w, int32_t aligned_h,
                                int32_t stride) {
    /* Copy Y plane with right/bottom edge replication when padded */
    for (int32_t y = 0; y < h; y++) {
        const uint8_t *src_row = in_nv12 + (size_t)y * (size_t)w;
        uint8_t *dst_row = dst + (size_t)y * (size_t)stride;
        memcpy(dst_row, src_row, (size_t)w);
        if (aligned_w > w) {
            memset(dst_row + w, src_row[w - 1], (size_t)(aligned_w - w));
        }
    }
    for (int32_t y = h; y < aligned_h; y++) {
        memcpy(dst + (size_t)y * (size_t)stride,
               dst + (size_t)(h - 1) * (size_t)stride, (size_t)aligned_w);
    }

    /* Copy interleaved UV plane */
    const uint8_t *in_uv = in_nv12 + (size_t)w * (size_t)h;
    uint8_t *dst_uv = dst + (size_t)stride * (size_t)aligned_h;
    int32_t uv_h = h / 2;
    int32_t aligned_uv_h = aligned_h / 2;
    for (int32_t y = 0; y < uv_h; y++) {
        const uint8_t *src_row = in_uv + (size_t)y * (size_t)w;
        uint8_t *dst_row = dst_uv + (size_t)y * (size_t)stride;
        memcpy(dst_row, src_row, (size_t)w);
        for (int32_t x = w; x + 1 < aligned_w; x += 2) {
            dst_row[x] = src_row[w - 2];
            dst_row[x + 1] = src_row[w - 1];
        }
    }
    for (int32_t y = uv_h; y < aligned_uv_h; y++) {
        memcpy(dst_uv + (size_t)y * (size_t)stride,
               dst_uv + (size_t)(uv_h - 1) * (size_t)stride, (size_t)aligned_w);
    }
}

static int enc_wait_irq(vpu_api_t *api, void *handle, int32_t wanted_mask, int32_t *out_reason) {
    for (int tries = 0; tries < 20; tries++) {
        int32_t r = api->VPU_WaitInterruptEx(handle, VPU_IRQ_TIMEOUT);
        if (r > 0) {
            api->VPU_ClearInterruptEx(handle, r);
            if (r & VPU_INT_BSBUF_FULL) {
                fprintf(stderr, "headless-vpu-worker: encoder bitstream buffer full\n");
                return -1;
            }
            if (r & wanted_mask) {
                if (out_reason) *out_reason = r;
                return 0;
            }
            if (g_verbose) {
                fprintf(stderr, "headless-vpu-worker: enc ignoring irq 0x%x (want 0x%x)\n",
                        r, wanted_mask);
            }
        } else {
            fprintf(stderr, "headless-vpu-worker: enc wait interrupt failed/timeout: %d\n", r);
            return -1;
        }
    }
    return -1;
}

typedef struct {
    vpu_buffer_t bufs[MAX_FB_SLOTS];
    int32_t      count;
    int32_t      mem_type;
} aux_group_t;

static int enc_alloc_register_aux(vpu_api_t *api, void *handle, int32_t inst_idx,
                                  int32_t aligned_w, int32_t aligned_h,
                                  int32_t aux_type, int32_t mem_type, int32_t count,
                                  aux_group_t *grp) {
    memset(grp, 0, sizeof(*grp));
    grp->mem_type = mem_type;
    if (count <= 0) return 0;
    if (count > MAX_FB_SLOTS) count = MAX_FB_SLOTS;

    vpu_enc_aux_size_info_t si = { aligned_w, aligned_h, aux_type, 0, 0 };
    uint64_t sz = 0;
    int32_t ret = api->VPU_EncGetAuxBufSize(handle, si, &sz);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncGetAuxBufSize(type=%d) failed: %d\n",
                aux_type, ret);
        return -1;
    }
    if (sz == 0) return 0;

    vpu_aux_buf_t arr[MAX_FB_SLOTS];
    memset(arr, 0, sizeof(arr));
    for (int32_t i = 0; i < count; i++) {
        if (vpu_alloc_dma(api, &grp->bufs[i], sz, inst_idx, mem_type) < 0) {
            grp->count = i;
            return -1;
        }
        arr[i].index = (uint32_t)i;
        arr[i].size = grp->bufs[i].size;
        arr[i].addr = grp->bufs[i].phys_addr;
    }
    grp->count = count;

    vpu_aux_buf_info_t info;
    memset(&info, 0, sizeof(info));
    info.num = (uint32_t)count;
    info.buf_array = arr;
    info.type = (uint32_t)aux_type;
    ret = api->VPU_EncRegisterAuxBuffer(handle, info);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncRegisterAuxBuffer(type=%d) failed: %d\n",
                aux_type, ret);
        return -1;
    }
    return 0;
}

static void free_aux_group(vpu_api_t *api, aux_group_t *grp, int32_t inst_idx) {
    for (int32_t i = 0; i < grp->count; i++) {
        vpu_free_dma(api, &grp->bufs[i], inst_idx, grp->mem_type);
    }
    grp->count = 0;
}

/* Extract leading parameter-set NAL units (SPS/PPS for H.264, VPS/SPS/PPS for HEVC)
 * from an Annex-B IDR frame so they can be repeated before every subsequent IDR
 * frame for late-joining RTSP / Frigate consumers. */
static size_t extract_annexb_param_sets(const uint8_t *buf, size_t len, int is_hevc) {
    size_t pos = 0;
    size_t prefix_end = 0;
    while (pos + 4 <= len) {
        size_t sc_len = 0;
        if (buf[pos] == 0 && buf[pos + 1] == 0 && buf[pos + 2] == 1) {
            sc_len = 3;
        } else if (buf[pos] == 0 && buf[pos + 1] == 0 && buf[pos + 2] == 0 && buf[pos + 3] == 1) {
            sc_len = 4;
        } else {
            break;
        }
        size_t hdr = pos + sc_len;
        if (hdr >= len) break;
        int is_ps = 0;
        if (!is_hevc) {
            uint8_t nt = buf[hdr] & 0x1f;
            is_ps = (nt == 7 || nt == 8); /* SPS, PPS */
        } else {
            uint8_t nt = (buf[hdr] >> 1) & 0x3f;
            is_ps = (nt == 32 || nt == 33 || nt == 34); /* VPS, SPS, PPS */
        }
        if (!is_ps) break;

        /* Advance to next start code */
        size_t next = len;
        for (size_t i = hdr + 1; i + 3 <= len; i++) {
            if (buf[i] == 0 && buf[i + 1] == 0 &&
                (buf[i + 2] == 1 || (i + 4 <= len && buf[i + 2] == 0 && buf[i + 3] == 1))) {
                next = i;
                break;
            }
        }
        prefix_end = next;
        pos = next;
    }
    return prefix_end;
}

static int enc_write_frame(int out_fd, const uint8_t *bs_ptr, uint32_t bs_len,
                           int32_t pic_type, int32_t std, int ivf_wrap,
                           uint64_t pts, uint8_t **cached_ps, size_t *cached_ps_len,
                           uint64_t *bytes_out) {
    if (ivf_wrap) {
        if (write_ivf_frame(out_fd, bs_ptr, bs_len, pts) < 0) return -1;
        *bytes_out += (uint64_t)bs_len + 12ULL;
        return 0;
    }
    if (std == VPU_STD_AVC || std == VPU_STD_HEVC) {
        int is_hevc = (std == VPU_STD_HEVC);
        size_t ps_len = extract_annexb_param_sets(bs_ptr, bs_len, is_hevc);
        if (ps_len > 0) {
            uint8_t *copy = (uint8_t *)malloc(ps_len);
            if (copy) {
                memcpy(copy, bs_ptr, ps_len);
                free(*cached_ps);
                *cached_ps = copy;
                *cached_ps_len = ps_len;
            }
        } else if (pic_type == 0 && *cached_ps != NULL && *cached_ps_len > 0) {
            /* Subsequent IDR/I-frame missing inline parameter sets: prepend cached SPS/PPS */
            if (write_all(out_fd, *cached_ps, *cached_ps_len) < 0) return -1;
            *bytes_out += *cached_ps_len;
        }
    }
    if (write_all(out_fd, bs_ptr, bs_len) < 0) return -1;
    *bytes_out += bs_len;
    return 0;
}

static int cmd_encode(int proto_fd, const enc_opts_t *opt) {
    if (opt->width < 256 || opt->width > 8192 || opt->height < 128 || opt->height > 8192 ||
        (opt->width & 1) || (opt->height & 1)) {
        fprintf(stderr, "headless-vpu-worker: invalid dimensions %dx%d (WAVE6 requires even W in [256,8192], H in [128,8192])\n",
                opt->width, opt->height);
        return 1;
    }

    int in_fd = -1, out_fd = -1;
    int close_in = 0, close_out = 0;
    if (!opt->in_path || strcmp(opt->in_path, "-") == 0) {
        in_fd = 0;
    } else {
        in_fd = open(opt->in_path, O_RDONLY);
        if (in_fd < 0) {
            fprintf(stderr, "headless-vpu-worker: cannot open input %s\n", opt->in_path);
            return 1;
        }
        close_in = 1;
    }
    if (!opt->out_path || strcmp(opt->out_path, "-") == 0) {
        out_fd = proto_fd;
    } else {
        out_fd = open(opt->out_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (out_fd < 0) {
            fprintf(stderr, "headless-vpu-worker: cannot open output %s\n", opt->out_path);
            if (close_in) close(in_fd);
            return 1;
        }
        close_out = 1;
    }

    vpu_api_t api;
    int rc = 1;
    int vpu_inited = 0;
    void *handle = NULL;
    int32_t inst_idx = -1;

    vpu_buffer_t vb_work = {0}, vb_temp = {0}, vb_ar = {0};
    vpu_buffer_t vb_bs = {0};
    vpu_buffer_t vb_src = {0};
    vpu_buffer_t vb_recon[MAX_FB_SLOTS];
    memset(vb_recon, 0, sizeof(vb_recon));
    int32_t recon_count = 0;
    aux_group_t aux_y = {0}, aux_c = {0}, aux_mv = {0}, aux_sub = {0}, aux_av1 = {0};

    uint8_t *open_param = NULL;
    uint8_t *in_frame = NULL;
    uint8_t *cached_ps = NULL;
    size_t cached_ps_len = 0;

    if (vpu_load_api(&api) < 0) goto cleanup;
    if (vpu_hw_init(&api) < 0) goto cleanup;
    vpu_inited = 1;

    if (vpu_alloc_dma(&api, &vb_work, VPU_ENC_WORK_BUF_SIZE, -1, VDI_MEM_ENC_WORK) < 0) goto cleanup;
    if (vpu_alloc_dma(&api, &vb_temp, VPU_ENC_TEMP_BUF_SIZE, -1, VDI_MEM_ENC_TEMP) < 0) goto cleanup;
    if (vpu_alloc_dma(&api, &vb_ar, VPU_ENC_AR_BUF_SIZE, -1, VDI_MEM_ENC_AR) < 0) goto cleanup;

    int32_t aligned_w = (opt->width + 7) & ~7;
    int32_t aligned_h = (opt->height + 7) & ~7;
    int32_t conf_right = aligned_w - opt->width;
    int32_t conf_bottom = aligned_h - opt->height;
    int32_t fb_aligned_h = (opt->std == VPU_STD_AVC)
                               ? ((aligned_h + 15) & ~15)
                               : ((aligned_h + 7) & ~7);

    uint64_t bs_size = (uint64_t)aligned_w * (uint64_t)aligned_h * 3ULL / 2ULL;
    if (bs_size < ENC_BS_MIN_SIZE) bs_size = ENC_BS_MIN_SIZE;
    if (vpu_alloc_dma(&api, &vb_bs, bs_size, -1, VDI_MEM_LINEAR_CPU) < 0) goto cleanup;
    if (vb_bs.virt_addr == 0) {
        fprintf(stderr, "headless-vpu-worker: bitstream DMA buffer not CPU-mapped\n");
        goto cleanup;
    }

    open_param = (uint8_t *)calloc(1, VPU_ENC_OPEN_PARAM_SIZE);
    if (!open_param) goto cleanup;

    wr_u64(open_param, EOP_BITSTREAM_BUF, vb_bs.phys_addr);
    wr_u32(open_param, EOP_BITSTREAM_SIZE, (uint32_t)vb_bs.size);
    wr_i32(open_param, EOP_BITSTREAM_FORMAT, opt->std);
    wr_i32(open_param, EOP_PIC_WIDTH, aligned_w);
    wr_i32(open_param, EOP_PIC_HEIGHT, aligned_h);

    wr_i32(open_param, EOP_INTERNAL_BIT_DEPTH, 8);
    int32_t gop = opt->gop;
    if (gop < 0) gop = 30;
    if (gop > 0x7ff) gop = 0x7ff;
    wr_i32(open_param, EOP_INTRA_PERIOD, gop);
    wr_i32(open_param, EOP_GOP_PRESET_IDX, (gop == 1) ? VPU_GOP_PRESET_ALL_I : VPU_GOP_PRESET_LOW_DELAY_P);

    wr_i32(open_param, EOP_RC_ENABLE, 1);
    wr_u32(open_param, EOP_FRAME_RATE, opt->fps > 0 ? opt->fps : 30);
    wr_u32(open_param, EOP_BIT_RATE, opt->bitrate > 0 ? opt->bitrate : 4000000);
    wr_i32(open_param, EOP_VBV_BUFFER_SIZE, 1000);
    wr_i32(open_param, EOP_HVS_QSCALE, 1);
    wr_i32(open_param, EOP_EN_CU_LEVEL_RC, 1);
    wr_i32(open_param, EOP_MIN_QP_DELTA, 2);
    wr_i32(open_param, EOP_MAX_QP_DELTA, 10);
    wr_i32(open_param, EOP_RC_WEIGHT_PARAM, 128);
    wr_i32(open_param, EOP_CBR, opt->cbr ? 1 : 0);

    wr_i32(open_param, EOP_FORCED_IDR_HEADER, 1);
    wr_i32(open_param, EOP_FLAG316, 1);
    wr_i32(open_param, EOP_CONF_WIN_RIGHT, conf_right);
    wr_i32(open_param, EOP_CONF_WIN_BOTTOM, conf_bottom);
    wr_i32(open_param, EOP_FLAG500, 0x55);
    wr_i32(open_param, EOP_FLAG1248, 1);

    if (opt->std == VPU_STD_AVC) {
        int32_t prof = VPU_AVC_PROFILE_HIGH;
        int32_t cabac = 1;
        int32_t t8x8 = 1;
        if (opt->h264_profile && strcmp(opt->h264_profile, "baseline") == 0) {
            prof = VPU_AVC_PROFILE_BASELINE;
            cabac = 0;
            t8x8 = 0;
        } else if (opt->h264_profile && strcmp(opt->h264_profile, "main") == 0) {
            prof = VPU_AVC_PROFILE_MAIN;
            cabac = 1;
            t8x8 = 0;
        }
        wr_i32(open_param, EOP_IDR_PERIOD, gop);
        wr_i32(open_param, EOP_AVC_CABAC, cabac);
        wr_i32(open_param, EOP_AVC_TRANSFORM_8X8, t8x8);
        wr_i32(open_param, EOP_AVC_HEVC_FLAG312, 1);
        wr_i32(open_param, EOP_AVC_HEVC_FLAG1292, 1);
        wr_i32(open_param, EOP_PROFILE_IDC, prof);
        wr_i32(open_param, EOP_LEVEL_IDC, 0); /* auto */
    } else if (opt->std == VPU_STD_HEVC) {
        wr_i32(open_param, EOP_DECODING_REFRESH_TYPE, 2); /* IDR */
        wr_i32(open_param, EOP_HEVC_STRONG_INTRA, 1);
        wr_i32(open_param, EOP_HEVC_AV1_FLAG272, 1);
        wr_i32(open_param, EOP_HEVC_FLAG292, 1);
        wr_i32(open_param, EOP_AVC_HEVC_FLAG312, 1);
        wr_i32(open_param, EOP_HEVC_SAO, 1);
        wr_i32(open_param, EOP_AVC_HEVC_FLAG1292, 1);
        wr_i32(open_param, EOP_PROFILE_IDC, VPU_HEVC_PROFILE_MAIN);
        wr_i32(open_param, EOP_TIER_IDC, 0);
        wr_i32(open_param, EOP_LEVEL_IDC, 0);
    } else if (opt->std == VPU_STD_AV1) {
        wr_i32(open_param, EOP_HEVC_AV1_FLAG272, 1);
        wr_i32(open_param, EOP_AV1_FLAG336, (conf_right || conf_bottom) ? 0 : 1);
        wr_i32(open_param, EOP_AV1_FLAG340, (conf_right || conf_bottom) ? 0 : 1);
        if (conf_right || conf_bottom) wr_i32(open_param, EOP_FLAG316, 0);
        wr_i32(open_param, EOP_PROFILE_IDC, VPU_AV1_PROFILE_MAIN);
        wr_i32(open_param, EOP_TIER_IDC, 0);
        wr_i32(open_param, EOP_LEVEL_IDC, 0);
        wr_i32(open_param, EOP_AV1_FLAG468, 1);
        wr_i32(open_param, EOP_AV1_NUM_ROW_TILES, 1);
        wr_i32(open_param, EOP_AV1_COLOR_FLAG1320, 1);
    }

    wr_i32(open_param, EOP_CBCR_INTERLEAVE, 1);
    wr_i32(open_param, EOP_NV21, 0);
    wr_i32(open_param, EOP_PACKED_ENDIAN1628, VPU_ENDIAN_128BIT_LE);
    wr_i32(open_param, EOP_STREAM_ENDIAN, VPU_ENDIAN_128BIT_LE);
    wr_i32(open_param, EOP_SOURCE_ENDIAN, VPU_ENDIAN_128BIT_LE);
    wr_i32(open_param, EOP_LINE_BUF_INT_EN, 0);
    wr_i32(open_param, EOP_SRC_FORMAT, VPU_FORMAT_420);
    wr_i32(open_param, EOP_OUTPUT_FORMAT, VPU_FORMAT_420);
    wr_i32(open_param, EOP_SRC_BIT_DEPTH, 8);
    wr_i32(open_param, EOP_CORE_IDX, VPU_CORE_IDX);
    wr_i32(open_param, EOP_NUM_USE_VCORE, 1);
    wr_i32(open_param, EOP_VCORE_CORE_IDC, 0);
    wr_u64(open_param, EOP_TEMP_BUF_ADDR, vb_temp.phys_addr);
    wr_u32(open_param, EOP_TEMP_BUF_SIZE, (uint32_t)vb_temp.size);
    wr_u64(open_param, EOP_WORK_BUF_ADDR, vb_work.phys_addr);
    wr_u32(open_param, EOP_WORK_BUF_SIZE, (uint32_t)vb_work.size);
    wr_u64(open_param, EOP_AR_BUF_ADDR, vb_ar.phys_addr);
    wr_i32(open_param, EOP_FLAG1908, 1);
    wr_i32(open_param, EOP_INST_MODE, 6);

    int32_t ret = api.VPU_EncOpen(&handle, open_param);
    if (ret != VPU_RETCODE_SUCCESS || !handle) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncOpen failed: %d\n", ret);
        goto cleanup;
    }
    inst_idx = vpu_handle_inst_idx(handle);
    if (g_verbose) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncOpen ok (inst=%d, codec=%s, %dx%d aligned %dx%d)\n",
                inst_idx, opt->codec, opt->width, opt->height, aligned_w, aligned_h);
    }

    ret = api.VPU_EncIssueSeqInit(handle);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncIssueSeqInit failed: %d\n", ret);
        goto cleanup;
    }
    if (enc_wait_irq(&api, handle, VPU_INT_ENC_INIT_SEQ, NULL) < 0) goto cleanup;

    uint8_t init_info[VPU_ENC_INIT_INFO_SIZE];
    memset(init_info, 0, sizeof(init_info));
    ret = api.VPU_EncCompleteSeqInit(handle, init_info);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncCompleteSeqInit failed: %d (err=0x%x)\n",
                ret, rd_u32(init_info, EII_SEQ_INIT_ERR));
        goto cleanup;
    }

    int32_t min_fb = rd_i32(init_info, EII_MIN_FB_COUNT);
    int32_t min_src = rd_i32(init_info, EII_MIN_SRC_FB_COUNT);
    int32_t req_mv = rd_i32(init_info, EII_REQ_MV_BUF_COUNT);
    if (min_fb <= 0) min_fb = 2;
    if (min_fb > MAX_FB_SLOTS) min_fb = MAX_FB_SLOTS;
    if (req_mv <= 0) req_mv = min_fb;
    if (g_verbose) {
        fprintf(stderr, "headless-vpu-worker: EncSeqInit ok: min_fb=%d min_src=%d req_mv=%d\n",
                min_fb, min_src, req_mv);
    }

    /* Allocate & register encoder auxiliary buffers */
    if (enc_alloc_register_aux(&api, handle, inst_idx, aligned_w, aligned_h,
                               VPU_AUX_FBC_Y_TBL, VDI_MEM_ENC_FBC_Y_TBL, min_fb, &aux_y) < 0)
        goto cleanup;
    if (enc_alloc_register_aux(&api, handle, inst_idx, aligned_w, aligned_h,
                               VPU_AUX_FBC_C_TBL, VDI_MEM_ENC_FBC_C_TBL, min_fb, &aux_c) < 0)
        goto cleanup;
    if (enc_alloc_register_aux(&api, handle, inst_idx, aligned_w, aligned_h,
                               VPU_AUX_MV_COL, VDI_MEM_ENC_MV_COL, req_mv, &aux_mv) < 0)
        goto cleanup;
    if (enc_alloc_register_aux(&api, handle, inst_idx, aligned_w, aligned_h,
                               VPU_AUX_SUB_SAMPLE, VDI_MEM_ENC_SUB_SAMPLE, min_fb, &aux_sub) < 0)
        goto cleanup;
    if (opt->std == VPU_STD_AV1) {
        if (enc_alloc_register_aux(&api, handle, inst_idx, aligned_w, aligned_h,
                                   VPU_AUX_AV1_CDF, VDI_MEM_ENC_AV1_CDF, 1, &aux_av1) < 0)
            goto cleanup;
    }

    /* Allocate & register compressed reconstruction framebuffers */
    int32_t fbc_stride = api.VPU_GetFrameBufStride(handle, aligned_w, aligned_h,
                                                   VPU_COMPRESSED_FRAME_MAP, VPU_FORMAT_420, 1);
    int32_t fbc_size = api.VPU_GetFrameBufSize(handle, VPU_CORE_IDX, aligned_w, fb_aligned_h,
                                               VPU_COMPRESSED_FRAME_MAP, VPU_FORMAT_420, 1, NULL);
    if (fbc_stride <= 0 || fbc_size <= 0) {
        fprintf(stderr, "headless-vpu-worker: invalid recon fb stride=%d size=%d\n",
                fbc_stride, fbc_size);
        goto cleanup;
    }

    vpu_frame_buffer_t recon_fbs[MAX_FB_SLOTS];
    memset(recon_fbs, 0, sizeof(recon_fbs));
    for (int32_t i = 0; i < min_fb; i++) {
        if (vpu_alloc_dma(&api, &vb_recon[i], (uint64_t)fbc_size, inst_idx, VDI_MEM_ENC_FBC) < 0) {
            recon_count = i;
            goto cleanup;
        }
        recon_fbs[i].buf_y = vb_recon[i].phys_addr;
        recon_fbs[i].buf_cb = (uint64_t)-1;
        recon_fbs[i].buf_cr = (uint64_t)-1;
        recon_fbs[i].stride = fbc_stride;
        recon_fbs[i].size = vb_recon[i].size;
        recon_fbs[i].update_fb_info = 1;
    }
    recon_count = min_fb;

    ret = api.VPU_EncRegisterFrameBuffer(handle, recon_fbs, min_fb,
                                         fbc_stride, fb_aligned_h, VPU_COMPRESSED_FRAME_MAP);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_EncRegisterFrameBuffer failed: %d\n", ret);
        goto cleanup;
    }

    /* Allocate linear NV12 source DMA buffer (auto CPU-mapped) */
    int32_t src_stride = api.VPU_GetFrameBufStride(handle, aligned_w, aligned_h,
                                                   VPU_LINEAR_FRAME_MAP, VPU_FORMAT_420, 1);
    if (src_stride < aligned_w) src_stride = aligned_w;
    uint64_t src_y_size = (uint64_t)src_stride * (uint64_t)aligned_h;
    uint64_t src_uv_size = (uint64_t)src_stride * (uint64_t)(aligned_h / 2);
    uint64_t src_total = src_y_size + src_uv_size;
    if (vpu_alloc_dma(&api, &vb_src, src_total, inst_idx, VDI_MEM_LINEAR_CPU) < 0) goto cleanup;
    if (vb_src.virt_addr == 0) {
        fprintf(stderr, "headless-vpu-worker: source DMA buffer not CPU-mapped\n");
        goto cleanup;
    }

    size_t raw_frame_bytes = (size_t)opt->width * (size_t)opt->height * 3 / 2;
    in_frame = (uint8_t *)malloc(raw_frame_bytes);
    if (!in_frame) goto cleanup;

    /* For AV1 IVF output, emit header up front (frame_count patched at end if seekable) */
    if (opt->ivf_wrap) {
        if (write_ivf_header(out_fd, "AV01", (uint16_t)opt->width, (uint16_t)opt->height,
                             opt->fps, 0) < 0) {
            fprintf(stderr, "headless-vpu-worker: failed writing IVF header\n");
            goto cleanup;
        }
    }

    double t0 = now_sec();
    uint64_t frames_in = 0;
    uint64_t frames_out = 0;
    uint64_t bytes_out = 0;

    for (;;) {
        if (opt->max_frames > 0 && (int64_t)frames_in >= opt->max_frames) break;
        int r = read_exact(in_fd, in_frame, raw_frame_bytes);
        if (r == 0) break; /* clean EOF */
        if (r < 0) {
            fprintf(stderr, "headless-vpu-worker: short/error read on NV12 frame %llu\n",
                    (unsigned long long)frames_in);
            goto cleanup;
        }

        dma_sync(vb_src.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE);
        copy_nv12_to_src_fb(in_frame, (uint8_t *)(uintptr_t)vb_src.virt_addr,
                            opt->width, opt->height, aligned_w, aligned_h, src_stride);
        dma_sync(vb_src.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE);

        vpu_frame_buffer_t src_fb;
        memset(&src_fb, 0, sizeof(src_fb));
        src_fb.buf_y = vb_src.phys_addr;
        src_fb.buf_cb = vb_src.phys_addr + src_y_size;
        src_fb.buf_cr = (uint64_t)-1;
        src_fb.buf_y_size = (int32_t)src_y_size;
        src_fb.buf_cb_size = (int32_t)src_uv_size;
        src_fb.buf_cr_size = 0;
        src_fb.cbcr_interleave = 1;
        src_fb.nv21 = 0;
        src_fb.endian = VPU_ENDIAN_128BIT_LE;
        src_fb.my_index = (int32_t)(frames_in & 0xf);
        src_fb.map_type = VPU_LINEAR_FRAME_MAP;
        src_fb.stride = src_stride;
        src_fb.width = aligned_w;
        src_fb.height = aligned_h;
        src_fb.size = vb_src.size;
        src_fb.luma_bit_depth = 8;
        src_fb.chroma_bit_depth = 8;
        src_fb.format = VPU_FORMAT_420;

        uint8_t enc_param[VPU_ENC_PARAM_SIZE];
        memset(enc_param, 0, sizeof(enc_param));
        wr_ptr(enc_param, EP_SOURCE_FRAME, &src_fb);
        wr_u64(enc_param, EP_PIC_STREAM_ADDR, vb_bs.phys_addr);
        wr_u32(enc_param, EP_PIC_STREAM_SIZE, (uint32_t)vb_bs.size);
        wr_i32(enc_param, EP_SRC_IDX, src_fb.my_index);
        wr_u32(enc_param, EP_SRC_END_FLAG, 0);
        wr_u32(enc_param, EP_IMPLICIT_HEADER_ENC, 1);
        wr_u64(enc_param, EP_PTS, frames_in);
        wr_i32(enc_param, EP_DRAIN_FLAG304, 7);
        if (opt->std == VPU_STD_AV1) {
            wr_i32(enc_param, EP_AV1_FLAG296, 2);
        }

        ret = api.VPU_EncStartOneFrame(handle, enc_param);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: VPU_EncStartOneFrame failed: %d\n", ret);
            goto cleanup;
        }
        frames_in++;

        if (enc_wait_irq(&api, handle, VPU_INT_PIC_DONE, NULL) < 0) goto cleanup;

        uint8_t out_info[VPU_ENC_OUT_INFO_SIZE];
        memset(out_info, 0, sizeof(out_info));
        ret = api.VPU_EncGetOutputInfo(handle, out_info);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: VPU_EncGetOutputInfo failed: %d\n", ret);
            goto cleanup;
        }

        uint32_t bs_len = rd_u32(out_info, EOI_BITSTREAM_SIZE);
        int32_t pic_type = rd_i32(out_info, EOI_PIC_TYPE);
        int32_t enc_src_idx = rd_i32(out_info, EOI_ENC_SRC_IDX);
        int32_t err_reason = rd_i32(out_info, EOI_ERROR_REASON);
        if (err_reason != 0) {
            fprintf(stderr, "headless-vpu-worker: encode errorReason=0x%x on frame %llu\n",
                    (unsigned)err_reason, (unsigned long long)(frames_in - 1));
            goto cleanup;
        }
        if (bs_len > 0) {
            if (bs_len > vb_bs.size) {
                fprintf(stderr, "headless-vpu-worker: bs_len %u exceeds buf %llu\n",
                        bs_len, (unsigned long long)vb_bs.size);
                goto cleanup;
            }
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ);
            const uint8_t *bs_ptr = (const uint8_t *)(uintptr_t)vb_bs.virt_addr;
            int wr_err = enc_write_frame(out_fd, bs_ptr, bs_len, pic_type,
                                         opt->std, opt->ivf_wrap, frames_out,
                                         &cached_ps, &cached_ps_len, &bytes_out);
            int wr_errno = (wr_err < 0) ? *__errno() : 0;
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
            if (wr_err < 0) {
                if (wr_errno == EPIPE && out_fd == proto_fd) {
                    /* Intentional downstream pipe closure (e.g. Frigate/ffmpeg exited) */
                    fprintf(stderr, "headless-vpu-worker: downstream pipe closed after %llu frames\n",
                            (unsigned long long)frames_out);
                    rc = 0;
                    goto drain_close;
                }
                fprintf(stderr, "headless-vpu-worker: output write failed after %llu frames (errno=%d: %s)\n",
                        (unsigned long long)frames_out, wr_errno, strerror(wr_errno));
                goto cleanup;
            }
            frames_out++;
        } else if (g_verbose) {
            fprintf(stderr, "headless-vpu-worker: enc delayed frame (src_idx=%d)\n", enc_src_idx);
        }
    }

    /* Drain any delayed frames with srcEndFlag = 1 */
    for (int d = 0; d < 16 && frames_out < frames_in; d++) {
        vpu_frame_buffer_t empty_fb;
        memset(&empty_fb, 0, sizeof(empty_fb));
        uint8_t enc_param[VPU_ENC_PARAM_SIZE];
        memset(enc_param, 0, sizeof(enc_param));
        wr_ptr(enc_param, EP_SOURCE_FRAME, &empty_fb);
        wr_u64(enc_param, EP_PIC_STREAM_ADDR, vb_bs.phys_addr);
        wr_u32(enc_param, EP_PIC_STREAM_SIZE, (uint32_t)vb_bs.size);
        wr_i32(enc_param, EP_SRC_IDX, -1);
        wr_u32(enc_param, EP_SRC_END_FLAG, 1);
        wr_u32(enc_param, EP_IMPLICIT_HEADER_ENC, 1);
        wr_u32(enc_param, EP_CODE_OPT_76, 1);
        wr_i32(enc_param, EP_DRAIN_FLAG304, 7);

        ret = api.VPU_EncStartOneFrame(handle, enc_param);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: drain VPU_EncStartOneFrame failed: %d\n", ret);
            goto cleanup;
        }
        if (enc_wait_irq(&api, handle, VPU_INT_PIC_DONE, NULL) < 0) {
            fprintf(stderr, "headless-vpu-worker: drain IRQ wait failed/timed out\n");
            goto cleanup;
        }

        uint8_t out_info[VPU_ENC_OUT_INFO_SIZE];
        memset(out_info, 0, sizeof(out_info));
        ret = api.VPU_EncGetOutputInfo(handle, out_info);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: drain VPU_EncGetOutputInfo failed: %d\n", ret);
            goto cleanup;
        }
        int32_t enc_src_idx = rd_i32(out_info, EOI_ENC_SRC_IDX);
        int32_t pic_type = rd_i32(out_info, EOI_PIC_TYPE);
        uint32_t bs_len = rd_u32(out_info, EOI_BITSTREAM_SIZE);
        if (bs_len > vb_bs.size) {
            fprintf(stderr, "headless-vpu-worker: drain bs_len %u exceeds buf %llu\n",
                    bs_len, (unsigned long long)vb_bs.size);
            goto cleanup;
        }
        if (bs_len > 0) {
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ);
            const uint8_t *bs_ptr = (const uint8_t *)(uintptr_t)vb_bs.virt_addr;
            int wr_err = enc_write_frame(out_fd, bs_ptr, bs_len, pic_type,
                                         opt->std, opt->ivf_wrap, frames_out,
                                         &cached_ps, &cached_ps_len, &bytes_out);
            int wr_errno = (wr_err < 0) ? *__errno() : 0;
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
            if (wr_err < 0) {
                if (wr_errno == EPIPE && out_fd == proto_fd) {
                    fprintf(stderr, "headless-vpu-worker: downstream pipe closed during drain after %llu frames\n",
                            (unsigned long long)frames_out);
                    rc = 0;
                    goto drain_close;
                }
                fprintf(stderr, "headless-vpu-worker: drain output write failed after %llu frames (errno=%d: %s)\n",
                        (unsigned long long)frames_out, wr_errno, strerror(wr_errno));
                goto cleanup;
            }
            frames_out++;
        }
        if (enc_src_idx == -2) break;
    }

    /* Patch IVF frame count on seekable outputs */
    if (opt->ivf_wrap && out_fd != proto_fd) {
        if (lseek(out_fd, 24, SEEK_SET) == 24) {
            uint8_t fc[4];
            put_le32(fc, (uint32_t)frames_out);
            if (write_all(out_fd, fc, 4) < 0) {
                int wr_errno = *__errno();
                fprintf(stderr, "headless-vpu-worker: failed to patch IVF frame count (errno=%d: %s)\n",
                        wr_errno, strerror(wr_errno));
                goto cleanup;
            }
        }
    }

    if (close_out) {
        close_out = 0;
        if (close(out_fd) < 0) {
            int cl_errno = *__errno();
            fprintf(stderr, "headless-vpu-worker: failed to finalize output file (errno=%d: %s)\n",
                    cl_errno, strerror(cl_errno));
            goto cleanup;
        }
    }

    double elapsed = now_sec() - t0;
    double avg_fps = (elapsed > 0.0) ? ((double)frames_out / elapsed) : 0.0;
    fprintf(stderr,
            "WAVE6 VPU encoded %llu frames (%dx%d %s) -> %llu bytes in %.3fs (%.1f fps)\n",
            (unsigned long long)frames_out, opt->width, opt->height, opt->codec,
            (unsigned long long)bytes_out, elapsed, avg_fps);
    rc = 0;

drain_close:
cleanup:
    if (handle) {
        for (int tries = 0; tries < 20; tries++) {
            int32_t cret = api.VPU_EncClose(handle);
            if (cret == VPU_RETCODE_SUCCESS) break;
            usleep(10000);
        }
    }
    free_aux_group(&api, &aux_av1, inst_idx);
    free_aux_group(&api, &aux_sub, inst_idx);
    free_aux_group(&api, &aux_mv, inst_idx);
    free_aux_group(&api, &aux_c, inst_idx);
    free_aux_group(&api, &aux_y, inst_idx);
    for (int32_t i = 0; i < recon_count; i++) {
        vpu_free_dma(&api, &vb_recon[i], inst_idx, VDI_MEM_ENC_FBC);
    }
    vpu_free_dma(&api, &vb_src, inst_idx, VDI_MEM_LINEAR_CPU);
    vpu_free_dma(&api, &vb_bs, -1, VDI_MEM_LINEAR_CPU);
    vpu_free_dma(&api, &vb_ar, -1, VDI_MEM_ENC_AR);
    vpu_free_dma(&api, &vb_temp, -1, VDI_MEM_ENC_TEMP);
    vpu_free_dma(&api, &vb_work, -1, VDI_MEM_ENC_WORK);
    if (vpu_inited) api.VPU_DeInit(VPU_CORE_IDX);
    if (api.dl) dlclose(api.dl);
    free(cached_ps);
    free(in_frame);
    free(open_param);
    if (close_out && out_fd >= 0) close(out_fd);
    if (close_in && in_fd >= 0) close(in_fd);
    return rc;
}

/* ---- Access-unit parsers for decode ---- */

typedef struct {
    size_t offset;
    size_t size;
} au_slice_t;

typedef struct {
    au_slice_t *items;
    size_t      count;
    size_t      cap;
} au_list_t;

static int au_list_push(au_list_t *list, size_t off, size_t sz) {
    if (sz == 0) return 0;
    if (list->count == list->cap) {
        size_t ncap = list->cap ? list->cap * 2 : 256;
        au_slice_t *ni = (au_slice_t *)realloc(list->items, ncap * sizeof(au_slice_t));
        if (!ni) return -1;
        list->items = ni;
        list->cap = ncap;
    }
    list->items[list->count].offset = off;
    list->items[list->count].size = sz;
    list->count++;
    return 0;
}

static size_t find_start_code(const uint8_t *data, size_t len, size_t pos, size_t *sc_len) {
    for (size_t i = pos; i + 3 <= len; i++) {
        if (data[i] == 0 && data[i + 1] == 0) {
            if (data[i + 2] == 1) {
                *sc_len = 3;
                return i;
            }
            if (i + 4 <= len && data[i + 2] == 0 && data[i + 3] == 1) {
                *sc_len = 4;
                return i;
            }
        }
    }
    return len;
}

static int parse_annexb_aus(const uint8_t *data, size_t len, int is_hevc, au_list_t *out) {
    size_t sc_len = 0;
    size_t pos = find_start_code(data, len, 0, &sc_len);
    if (pos >= len) return -1;

    size_t au_start = pos;
    int au_has_vcl = 0;

    while (pos < len) {
        size_t nal_hdr = pos + sc_len;
        size_t next_sc_len = 0;
        size_t next_pos = find_start_code(data, len, nal_hdr, &next_sc_len);
        size_t nal_size = next_pos - nal_hdr;

        int is_vcl = 0;
        int is_new_pic = 0;
        int is_delim = 0;

        if (!is_hevc && nal_size >= 2) {
            uint8_t ntype = data[nal_hdr] & 0x1f;
            if (ntype >= 1 && ntype <= 5) {
                is_vcl = 1;
                /* first_mb_in_slice == 0 has leading bit 1 in Exp-Golomb */
                is_new_pic = (data[nal_hdr + 1] & 0x80) != 0;
            } else if (ntype == 7 || ntype == 8 || ntype == 9 || ntype == 6 || ntype == 14 || ntype == 15) {
                is_delim = 1;
            }
        } else if (is_hevc && nal_size >= 3) {
            uint8_t ntype = (data[nal_hdr] >> 1) & 0x3f;
            if (ntype <= 31) {
                is_vcl = 1;
                /* first_slice_segment_in_pic_flag is bit 7 of byte 2 */
                is_new_pic = (data[nal_hdr + 2] & 0x80) != 0;
            } else if (ntype == 32 || ntype == 33 || ntype == 34 || ntype == 35 || ntype == 39) {
                is_delim = 1;
            }
        }

        if (au_has_vcl && (is_delim || (is_vcl && is_new_pic))) {
            if (au_list_push(out, au_start, pos - au_start) < 0) return -1;
            au_start = pos;
            au_has_vcl = 0;
        }
        if (is_vcl) au_has_vcl = 1;

        pos = next_pos;
        sc_len = next_sc_len;
    }

    if (au_start < len) {
        if (au_list_push(out, au_start, len - au_start) < 0) return -1;
    }
    return 0;
}

static int parse_ivf_aus(const uint8_t *data, size_t len, au_list_t *out) {
    if (len < 32 || memcmp(data, "DKIF", 4) != 0) return -1;
    uint16_t hdr_len = get_le16(data + 6);
    if (hdr_len < 32 || hdr_len > len) return -1;
    size_t pos = hdr_len;
    while (pos + 12 <= len) {
        uint32_t fsz = get_le32(data + pos);
        pos += 12;
        if (pos + fsz > len) break;
        if (fsz > 0) {
            if (au_list_push(out, pos, fsz) < 0) return -1;
        }
        pos += fsz;
    }
    return (out->count > 0) ? 0 : -1;
}

/* ---- Subcommand: decode ---- */

typedef struct {
    const char *codec;
    int32_t     std;
    const char *in_path;
    const char *out_path;
    int         null_out;
    int64_t     max_frames;
    int         emit_json;
} dec_opts_t;

typedef struct {
    vpu_api_t   *api;
    void        *handle;
    int32_t      inst_idx;
    int32_t      std;

    vpu_buffer_t fbc_buf[MAX_FB_SLOTS];
    vpu_buffer_t fbc_ytbl[MAX_FB_SLOTS];
    vpu_buffer_t fbc_ctbl[MAX_FB_SLOTS];
    vpu_buffer_t mv_buf[MAX_FB_SLOTS];
    vpu_buffer_t codec_aux;   /* AV1 CDF or VP9 prob */
    vpu_buffer_t pre_ent_aux; /* AV1/VP9 pre-entropy aux (type 5) */

    vpu_buffer_t       disp_vb[MAX_DISP_BUFS];
    vpu_frame_buffer_t disp_fb[MAX_DISP_BUFS];
    int32_t            disp_count;
    int32_t            disp_stride;
    int32_t            coded_w;
    int32_t            coded_h;
    int32_t            vis_w;
    int32_t            vis_h;
    vpu_rect_t         crop;
    int32_t            seq_no;
    int32_t            chroma_idc;
    int32_t            luma_bd;
    int32_t            chroma_bd;

    int       out_fd;
    int       null_out;
    int64_t   max_frames;
    uint64_t  decoded_frames;
    uint64_t  output_bytes;
    int       last_disp_cnt;
    int       last_output_flag;
} dec_ctx_t;

static int dec_alloc_mv_slot(dec_ctx_t *ctx, int32_t idx, int32_t w, int32_t h) {
    if (idx < 0 || idx >= MAX_FB_SLOTS) return -1;
    vpu_free_dma(ctx->api, &ctx->mv_buf[idx], ctx->inst_idx, VDI_MEM_DEC_MV_COL);

    vpu_size_pair_t sp = { w, h };
    uint64_t sz = 0;
    int32_t ret = ctx->api->VPU_DecGetAuxBufSize(ctx->handle, sp, VPU_AUX_MV_COL, &sz);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecGetAuxBufSize(MV_COL) failed: %d\n", ret);
        return -1;
    }
    if (sz == 0) return 0;
    if (vpu_alloc_dma(ctx->api, &ctx->mv_buf[idx], sz, ctx->inst_idx, VDI_MEM_DEC_MV_COL) < 0)
        return -1;

    vpu_aux_buf_t entry = { (uint32_t)idx, 0, ctx->mv_buf[idx].size, ctx->mv_buf[idx].phys_addr };
    vpu_aux_buf_info_t info = { 1, 0, &entry, VPU_AUX_MV_COL, 0 };
    ret = ctx->api->VPU_DecRegisterAuxBuffer(ctx->handle, info);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecRegisterAuxBuffer(MV_COL) failed: %d\n", ret);
        return -1;
    }
    return 0;
}

static int dec_alloc_fbc_slot(dec_ctx_t *ctx, int32_t idx, int32_t w, int32_t h,
                              vpu_frame_buffer_t *out_fb) {
    if (idx < 0 || idx >= MAX_FB_SLOTS) return -1;
    int32_t format = (ctx->luma_bd > 8 || ctx->chroma_bd > 8)
                         ? VPU_FORMAT_420_P10_16BIT_LSB
                         : VPU_FORMAT_420;
    int32_t aligned_h = (h + 7) & ~7;
    int32_t stride = ctx->api->VPU_GetFrameBufStride(ctx->handle, w, h,
                                                     VPU_COMPRESSED_FRAME_MAP, format, 1);
    int32_t fb_sz = ctx->api->VPU_GetFrameBufSize(ctx->handle, VPU_CORE_IDX, w, aligned_h,
                                                  VPU_COMPRESSED_FRAME_MAP, format, 1, NULL);
    if (stride <= 0 || fb_sz <= 0) return -1;

    vpu_size_pair_t sp = { w, h };
    uint64_t y_sz = 0, c_sz = 0;
    if (ctx->api->VPU_DecGetAuxBufSize(ctx->handle, sp, VPU_AUX_FBC_Y_TBL, &y_sz) != VPU_RETCODE_SUCCESS)
        return -1;
    if (ctx->api->VPU_DecGetAuxBufSize(ctx->handle, sp, VPU_AUX_FBC_C_TBL, &c_sz) != VPU_RETCODE_SUCCESS)
        return -1;

    if (ctx->fbc_buf[idx].size < (uint64_t)fb_sz ||
        ctx->fbc_ytbl[idx].size < y_sz ||
        ctx->fbc_ctbl[idx].size < c_sz) {
        vpu_free_dma(ctx->api, &ctx->fbc_buf[idx], ctx->inst_idx, VDI_MEM_DEC_FBC);
        vpu_free_dma(ctx->api, &ctx->fbc_ytbl[idx], ctx->inst_idx, VDI_MEM_DEC_FBC_Y_TBL);
        vpu_free_dma(ctx->api, &ctx->fbc_ctbl[idx], ctx->inst_idx, VDI_MEM_DEC_FBC_C_TBL);

        if (vpu_alloc_dma(ctx->api, &ctx->fbc_buf[idx], (uint64_t)fb_sz, ctx->inst_idx, VDI_MEM_DEC_FBC) < 0)
            return -1;
        if (y_sz > 0) {
            if (vpu_alloc_dma(ctx->api, &ctx->fbc_ytbl[idx], y_sz, ctx->inst_idx, VDI_MEM_DEC_FBC_Y_TBL) < 0)
                return -1;
            vpu_aux_buf_t ey = { (uint32_t)idx, 0, ctx->fbc_ytbl[idx].size, ctx->fbc_ytbl[idx].phys_addr };
            vpu_aux_buf_info_t iy = { 1, 0, &ey, VPU_AUX_FBC_Y_TBL, 0 };
            if (ctx->api->VPU_DecRegisterAuxBuffer(ctx->handle, iy) != VPU_RETCODE_SUCCESS)
                return -1;
        }
        if (c_sz > 0) {
            if (vpu_alloc_dma(ctx->api, &ctx->fbc_ctbl[idx], c_sz, ctx->inst_idx, VDI_MEM_DEC_FBC_C_TBL) < 0)
                return -1;
            vpu_aux_buf_t ec = { (uint32_t)idx, 0, ctx->fbc_ctbl[idx].size, ctx->fbc_ctbl[idx].phys_addr };
            vpu_aux_buf_info_t ic = { 1, 0, &ec, VPU_AUX_FBC_C_TBL, 0 };
            if (ctx->api->VPU_DecRegisterAuxBuffer(ctx->handle, ic) != VPU_RETCODE_SUCCESS)
                return -1;
        }
    }

    memset(out_fb, 0, sizeof(*out_fb));
    out_fb->buf_y = ctx->fbc_buf[idx].phys_addr;
    out_fb->buf_cb = (uint64_t)-1;
    out_fb->buf_cr = (uint64_t)-1;
    out_fb->width = w;
    out_fb->height = h;
    out_fb->size = ctx->fbc_buf[idx].size;
    out_fb->update_fb_info = 1;

    vpu_fb_alloc_info_t ai;
    memset(&ai, 0, sizeof(ai));
    ai.map_type = VPU_COMPRESSED_FRAME_MAP;
    ai.num = 1;
    ai.type = 0;
    ai.format = format;
    ai.stride = stride;
    ai.height = aligned_h;
    ai.size = fb_sz;
    ai.luma_bit_depth = ctx->luma_bd > 0 ? ctx->luma_bd : 8;
    ai.chroma_bit_depth = ctx->chroma_bd > 0 ? ctx->chroma_bd : 8;
    ai.endian = VPU_ENDIAN_128BIT_LE;
    ai.cbcr_interleave = 1;
    ai.nv21 = 0;

    int32_t ret = ctx->api->VPU_DecAllocateFrameBuffer(ctx->handle, &ai, out_fb);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecAllocateFrameBuffer(idx=%d) failed: %d\n",
                idx, ret);
        return -1;
    }
    out_fb->my_index = idx;
    return 0;
}

static int dec_handle_update_fb(dec_ctx_t *ctx) {
    uint8_t *upd = (uint8_t *)calloc(1, VPU_DEC_UPD_FB_INFO_SIZE);
    if (!upd) return -1;
    int32_t ret = ctx->api->VPU_DecGetUpdateFrameBufferInfo(ctx->handle, upd);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecGetUpdateFrameBufferInfo failed: %d\n", ret);
        free(upd);
        return -1;
    }

    uint32_t flags = rd_u32(upd, DUFB_FLAGS);
    const uint8_t *ii = upd + DUFB_INIT_INFO;
    int32_t w = rd_i32(ii, DII_PIC_WIDTH);
    int32_t h = rd_i32(ii, DII_PIC_HEIGHT);
    if (w <= 0) w = ctx->coded_w;
    if (h <= 0) h = ctx->coded_h;
    int32_t fbc_idx = rd_i32(upd, DUFB_FBC_IDX);
    int32_t mv_idx = rd_i32(upd, DUFB_MV_IDX);

    vpu_frame_buffer_t fbc_fb;
    vpu_frame_buffer_t *fbc_ptr = NULL;
    int32_t mv_arg = -1;

    if (flags & 1u) {
        if (dec_alloc_fbc_slot(ctx, fbc_idx, w, h, &fbc_fb) < 0) {
            free(upd);
            return -1;
        }
        fbc_ptr = &fbc_fb;
    }
    if (flags & 2u) {
        if (dec_alloc_mv_slot(ctx, mv_idx, w, h) < 0) {
            free(upd);
            return -1;
        }
        mv_arg = mv_idx;
    }

    if (fbc_ptr != NULL || mv_arg >= 0) {
        ret = ctx->api->VPU_DecUpdateFrameBuffer(ctx->handle, fbc_ptr, NULL, mv_arg, w, h);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: VPU_DecUpdateFrameBuffer failed: %d (fbc=%d mv=%d)\n",
                    ret, fbc_idx, mv_idx);
            free(upd);
            return -1;
        }
    }
    free(upd);
    return 0;
}

static int dec_find_disp_slot(const dec_ctx_t *ctx, uint64_t buf_y) {
    if (buf_y == 0) return -1;
    for (int32_t i = 0; i < ctx->disp_count; i++) {
        if (ctx->disp_fb[i].buf_y == buf_y ||
            (uint32_t)ctx->disp_fb[i].buf_y == (uint32_t)buf_y) {
            return i;
        }
    }
    return -1;
}

static int rect_valid_in_bounds(const vpu_rect_t *r, int32_t coded_w, int32_t coded_h) {
    if (!r || coded_w < 2 || coded_h < 2) return 0;
    if (r->left < 0 || r->top < 0) return 0;
    if (r->right <= r->left || r->bottom <= r->top) return 0;
    if (r->right > coded_w || r->bottom > coded_h) return 0;
    /* NV12 4:2:0 requires even crop origin and even >= 2x2 dimensions. */
    if ((r->left & 1) != 0 || (r->top & 1) != 0) return 0;
    int32_t w = r->right - r->left;
    int32_t h = r->bottom - r->top;
    if (w < 2 || h < 2 || (w & 1) != 0 || (h & 1) != 0) return 0;
    return 1;
}

static int dec_emit_nv12_frame(dec_ctx_t *ctx, int slot, const vpu_rect_t *rc) {
    if (ctx->coded_w < 2 || ctx->coded_h < 2 ||
        (ctx->coded_w & 1) != 0 || (ctx->coded_h & 1) != 0 ||
        ctx->disp_stride < ctx->coded_w) {
        fprintf(stderr, "headless-vpu-worker: invalid decoded NV12 dimensions/stride (%dx%d stride=%d)\n",
                ctx->coded_w, ctx->coded_h, ctx->disp_stride);
        return -1;
    }
    int32_t left = 0, top = 0, right = ctx->coded_w, bottom = ctx->coded_h;
    if (rect_valid_in_bounds(rc, ctx->coded_w, ctx->coded_h)) {
        left = rc->left;
        top = rc->top;
        right = rc->right;
        bottom = rc->bottom;
    } else if (rect_valid_in_bounds(&ctx->crop, ctx->coded_w, ctx->coded_h)) {
        left = ctx->crop.left;
        top = ctx->crop.top;
        right = ctx->crop.right;
        bottom = ctx->crop.bottom;
    }
    int32_t w = right - left;
    int32_t h = bottom - top;
    ctx->vis_w = w;
    ctx->vis_h = h;

    uint64_t frame_bytes = (uint64_t)w * (uint64_t)h * 3ULL / 2ULL;
    if (!ctx->null_out && ctx->out_fd >= 0) {
        if (slot < 0 || slot >= ctx->disp_count) {
            fprintf(stderr, "headless-vpu-worker: invalid display slot %d (count=%d)\n", slot, ctx->disp_count);
            return -1;
        }
        vpu_buffer_t *vb = &ctx->disp_vb[slot];
        const uint8_t *base = (const uint8_t *)(uintptr_t)vb->virt_addr;
        int32_t stride = ctx->disp_stride;
        if (!base || vb->size == 0) {
            fprintf(stderr, "headless-vpu-worker: unmapped display buffer slot %d\n", slot);
            return -1;
        }
        uint64_t disp_aligned_h = ((uint64_t)ctx->coded_h + 7ULL) & ~7ULL;
        uint64_t stride_u64 = (uint64_t)stride;
        uint64_t y_end = (uint64_t)(top + h - 1) * stride_u64 + (uint64_t)left + (uint64_t)w;
        uint64_t uv_off = stride_u64 * disp_aligned_h;
        uint64_t uv_top = (uint64_t)top / 2ULL;
        uint64_t uv_left = (uint64_t)(left & ~1);
        int32_t uv_h = h / 2;
        uint64_t uv_end = uv_off;
        if (uv_h > 0) {
            uv_end = uv_off + (uv_top + (uint64_t)uv_h - 1ULL) * stride_u64 + uv_left + (uint64_t)w;
        }
        if (y_end > vb->size || uv_off > vb->size || uv_end > vb->size) {
            fprintf(stderr,
                    "headless-vpu-worker: display buffer bounds exceeded (y_end=%llu uv_end=%llu buf_size=%llu)\n",
                    (unsigned long long)y_end, (unsigned long long)uv_end, (unsigned long long)vb->size);
            return -1;
        }

        dma_sync(vb->fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ);

        /* Write Y rows */
        for (int32_t y = 0; y < h; y++) {
            const uint8_t *row = base + (size_t)(top + y) * (size_t)stride + (size_t)left;
            if (write_all(ctx->out_fd, row, (size_t)w) < 0) {
                dma_sync(vb->fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
                return -1;
            }
        }
        /* Write interleaved UV rows */
        const uint8_t *uv_base = base + (size_t)uv_off;
        for (int32_t y = 0; y < uv_h; y++) {
            const uint8_t *row = uv_base + (size_t)(uv_top + (uint64_t)y) * (size_t)stride + (size_t)uv_left;
            if (write_all(ctx->out_fd, row, (size_t)w) < 0) {
                dma_sync(vb->fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
                return -1;
            }
        }
        dma_sync(vb->fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_READ);
    }
    ctx->output_bytes += frame_bytes;
    ctx->decoded_frames++;
    return 0;
}

static int dec_handle_done(dec_ctx_t *ctx) {
    uint8_t *out = (uint8_t *)calloc(1, VPU_DEC_OUT_INFO_SIZE);
    if (!out) return -1;
    int32_t ret = ctx->api->VPU_DecGetOutputInfo(ctx->handle, out);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecGetOutputInfo failed: %d\n", ret);
        free(out);
        return -1;
    }

    int32_t out_flag = rd_i32(out, DOI_OUTPUT_FLAG);
    int32_t last_frame = rd_i32(out, DOI_LAST_FRAME);
    int32_t rel_cnt = rd_i32(out, DOI_RELEASE_COUNT);
    int32_t disp_cnt = rd_i32(out, DOI_DISP_COUNT);
    vpu_rect_t rc;
    memcpy(&rc, out + DOI_RC_DISPLAY, sizeof(rc));

    if (rel_cnt > 31) rel_cnt = 31;
    if (disp_cnt > 31) disp_cnt = 31;

    ctx->last_disp_cnt = disp_cnt;
    ctx->last_output_flag = out_flag;

    if (g_verbose) {
        fprintf(stderr, "headless-vpu-worker: DecDone disp=%d rel=%d outFlag=%d last=%d crop=(%d,%d,%d,%d)\n",
                disp_cnt, rel_cnt, out_flag, last_frame, rc.left, rc.top, rc.right, rc.bottom);
    }

    /* Emit displayed frames FIRST before recycling any released buffers.
     * Note: WAVE6770 retains ownership of display buffers until they appear in
     * releaseFrames (for H.264/HEVC often in the same DecDone; for AV1/VP9
     * potentially a few frames later). Only re-register in releaseFrames. */
    for (int32_t i = 0; i < disp_cnt; i++) {
        vpu_frame_buffer_t dfb;
        memcpy(&dfb, out + DOI_DISP_FRAMES + (size_t)i * sizeof(vpu_frame_buffer_t), sizeof(dfb));
        int slot = dec_find_disp_slot(ctx, dfb.buf_y);
        if (slot >= 0) {
            if (ctx->max_frames <= 0 || (int64_t)ctx->decoded_frames < ctx->max_frames) {
                if (dec_emit_nv12_frame(ctx, slot, &rc) < 0) {
                    free(out);
                    return -1;
                }
            }
        }
    }

    /* Re-register released display buffers back to WAVE6 */
    uint32_t rereg_mask = 0;
    for (int32_t i = 0; i < rel_cnt; i++) {
        vpu_frame_buffer_t rfb;
        memcpy(&rfb, out + DOI_RELEASE_FRAMES + (size_t)i * sizeof(vpu_frame_buffer_t), sizeof(rfb));
        int slot = dec_find_disp_slot(ctx, rfb.buf_y);
        if (slot >= 0 && !(rereg_mask & (1u << (unsigned)slot))) {
            rereg_mask |= (1u << (unsigned)slot);
            int32_t rret = ctx->api->VPU_DecRegisterDisplayBuffer(ctx->handle, ctx->disp_fb[slot]);
            if (rret != VPU_RETCODE_SUCCESS && rret != VPU_RETCODE_INSUFFICIENT_FRAME_BUFFERS && g_verbose) {
                fprintf(stderr, "headless-vpu-worker: re-register rel slot %d ret=%d\n", slot, rret);
            }
        }
    }

    free(out);
    return 0;
}

static int dec_wait_pic_done(dec_ctx_t *ctx) {
    for (int tries = 0; tries < 64; tries++) {
        int32_t r = ctx->api->VPU_WaitInterruptEx(ctx->handle, VPU_IRQ_TIMEOUT);
        if (r <= 0) {
            fprintf(stderr, "headless-vpu-worker: dec wait interrupt timeout/error: %d\n", r);
            return -1;
        }
        ctx->api->VPU_ClearInterruptEx(ctx->handle, r);
        if (r & VPU_INT_DEC_UPDATE_FB) {
            if (dec_handle_update_fb(ctx) < 0) return -1;
        }
        if (r & VPU_INT_PIC_DONE) {
            return dec_handle_done(ctx);
        }
    }
    fprintf(stderr, "headless-vpu-worker: too many dec interrupts without PIC_DONE\n");
    return -1;
}

static int cmd_decode(int proto_fd, const dec_opts_t *opt) {
    int in_fd = -1;
    int close_in = 0;
    if (!opt->in_path || strcmp(opt->in_path, "-") == 0) {
        in_fd = 0;
    } else {
        in_fd = open(opt->in_path, O_RDONLY);
        if (in_fd < 0) {
            fprintf(stderr, "headless-vpu-worker: cannot open input %s\n", opt->in_path);
            return 1;
        }
        close_in = 1;
    }

    int out_fd = -1;
    int close_out = 0;
    if (!opt->null_out) {
        if (!opt->out_path || strcmp(opt->out_path, "-") == 0) {
            out_fd = proto_fd;
        } else {
            out_fd = open(opt->out_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
            if (out_fd < 0) {
                fprintf(stderr, "headless-vpu-worker: cannot open output %s\n", opt->out_path);
                if (close_in) close(in_fd);
                return 1;
            }
            close_out = 1;
        }
    }

    size_t in_len = 0;
    uint8_t *in_data = read_entire_fd(in_fd, &in_len);
    if (close_in) close(in_fd);
    if (!in_data || in_len == 0) {
        fprintf(stderr, "headless-vpu-worker: empty or unreadable input bitstream\n");
        free(in_data);
        if (close_out && out_fd >= 0) close(out_fd);
        return 1;
    }

    au_list_t aus = {0};
    int parse_ok = -1;
    if (opt->std == VPU_STD_AVC) {
        parse_ok = parse_annexb_aus(in_data, in_len, 0, &aus);
    } else if (opt->std == VPU_STD_HEVC) {
        parse_ok = parse_annexb_aus(in_data, in_len, 1, &aus);
    } else {
        parse_ok = parse_ivf_aus(in_data, in_len, &aus);
    }
    if (parse_ok < 0 || aus.count == 0) {
        fprintf(stderr, "headless-vpu-worker: failed to parse %s access units (%zu bytes)\n",
                opt->codec, in_len);
        free(aus.items);
        free(in_data);
        if (close_out && out_fd >= 0) close(out_fd);
        return 1;
    }

    /* Size bitstream DMA buffer to fit largest access unit */
    size_t max_au = DEC_BS_INIT_SIZE;
    for (size_t i = 0; i < aus.count; i++) {
        if (aus.items[i].size + 4096 > max_au) max_au = aus.items[i].size + 4096;
    }

    vpu_api_t api;
    dec_ctx_t ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.api = &api;
    ctx.inst_idx = -1;
    ctx.std = opt->std;
    ctx.out_fd = out_fd;
    ctx.null_out = opt->null_out;
    ctx.max_frames = opt->max_frames;

    int rc = 1;
    int vpu_inited = 0;
    vpu_buffer_t vb_work = {0}, vb_temp = {0}, vb_bs = {0};

    if (vpu_load_api(&api) < 0) goto cleanup;
    if (vpu_hw_init(&api) < 0) goto cleanup;
    vpu_inited = 1;

    if (vpu_alloc_dma(&api, &vb_work, VPU_DEC_WORK_BUF_SIZE, -1, VDI_MEM_DEC_WORK) < 0) goto cleanup;
    if (vpu_alloc_dma(&api, &vb_temp, VPU_DEC_TEMP_BUF_SIZE, -1, VDI_MEM_DEC_TEMP) < 0) goto cleanup;
    if (vpu_alloc_dma(&api, &vb_bs, (uint64_t)max_au, -1, VDI_MEM_LINEAR_CPU) < 0) goto cleanup;
    if (vb_bs.virt_addr == 0) {
        fprintf(stderr, "headless-vpu-worker: decode bitstream DMA buffer not CPU-mapped\n");
        goto cleanup;
    }

    uint8_t open_param[VPU_DEC_OPEN_PARAM_SIZE];
    memset(open_param, 0, sizeof(open_param));
    wr_i32(open_param, DOP_BITSTREAM_FORMAT, opt->std);
    wr_i32(open_param, DOP_CBCR_INTERLEAVE, 1);
    wr_i32(open_param, DOP_WTL_ENABLE, 1);
    wr_i32(open_param, DOP_STREAM_ENDIAN, VPU_ENDIAN_128BIT_LE);
    wr_i32(open_param, DOP_BITSTREAM_MODE, VPU_BS_MODE_PIC_END);
    wr_i32(open_param, DOP_CORE_IDX, VPU_CORE_IDX);
    wr_u32(open_param, DOP_AXCACHE_128, 0x3ff);
    wr_u32(open_param, DOP_AXCACHE_140, 0x01000000);
    wr_u32(open_param, DOP_FLAG232, 11);
    wr_u32(open_param, DOP_FLAG240, 0x311);
    wr_i32(open_param, DOP_NUM_USE_VCORE, 1);
    if (opt->std == VPU_STD_AV1) wr_i32(open_param, DOP_AV1_FORMAT, 1);
    wr_i32(open_param, DOP_IS_SECURE, 0);
    wr_i32(open_param, DOP_PRIORITY, 0);
    wr_u64(open_param, DOP_TEMP_BUF_ADDR, vb_temp.phys_addr);
    wr_u32(open_param, DOP_TEMP_BUF_SIZE, (uint32_t)vb_temp.size);
    wr_u64(open_param, DOP_WORK_BUF_ADDR, vb_work.phys_addr);
    wr_u32(open_param, DOP_WORK_BUF_SIZE, (uint32_t)vb_work.size);
    wr_i32(open_param, DOP_NON_REF_FBC, 1);
    wr_i32(open_param, DOP_INST_MODE, 6);

    int32_t ret = api.VPU_DecOpen(&ctx.handle, open_param);
    if (ret != VPU_RETCODE_SUCCESS || !ctx.handle) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecOpen failed: %d\n", ret);
        goto cleanup;
    }
    ctx.inst_idx = vpu_handle_inst_idx(ctx.handle);

    double t0 = now_sec();

    /* Feed AU 0 for sequence header initialization */
    size_t au0_sz = aus.items[0].size;
    dma_sync(vb_bs.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE);
    memcpy((void *)(uintptr_t)vb_bs.virt_addr, in_data + aus.items[0].offset, au0_sz);
    dma_sync(vb_bs.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE);

    ret = api.VPU_DecSetRdPtr(ctx.handle, vb_bs.phys_addr, 1);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecSetRdPtr(init) failed: %d\n", ret);
        goto cleanup;
    }
    ret = api.VPU_DecUpdateBitstreamBuffer(ctx.handle, (uint64_t)au0_sz);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecUpdateBitstreamBuffer(init) failed: %d\n", ret);
        goto cleanup;
    }
    ret = api.VPU_DecIssueSeqInit(ctx.handle);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecIssueSeqInit failed: %d\n", ret);
        goto cleanup;
    }

    int32_t irq = api.VPU_WaitInterruptEx(ctx.handle, VPU_IRQ_TIMEOUT);
    if (irq <= 0 || !(irq & VPU_INT_DEC_INIT_SEQ)) {
        fprintf(stderr, "headless-vpu-worker: SeqInit IRQ failed/timeout: 0x%x\n", (unsigned)irq);
        goto cleanup;
    }
    api.VPU_ClearInterruptEx(ctx.handle, irq);

    uint8_t init_info[VPU_DEC_INIT_INFO_SIZE];
    memset(init_info, 0, sizeof(init_info));
    ret = api.VPU_DecCompleteSeqInit(ctx.handle, init_info);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecCompleteSeqInit failed: %d (err=0x%x)\n",
                ret, rd_u32(init_info, DII_SEQ_INIT_ERR));
        goto cleanup;
    }

    ctx.coded_w = rd_i32(init_info, DII_PIC_WIDTH);
    ctx.coded_h = rd_i32(init_info, DII_PIC_HEIGHT);
    if (ctx.coded_w < 2 || ctx.coded_h < 2 ||
        (ctx.coded_w & 1) != 0 || (ctx.coded_h & 1) != 0 ||
        ctx.coded_w > 16384 || ctx.coded_h > 16384) {
        fprintf(stderr, "headless-vpu-worker: invalid DecSeqInit coded NV12 dimensions %dx%d\n",
                ctx.coded_w, ctx.coded_h);
        goto cleanup;
    }
    memcpy(&ctx.crop, init_info + DII_CROP_RECT, sizeof(ctx.crop));
    int32_t min_fb = rd_i32(init_info, DII_MIN_FB_COUNT);
    int32_t req_mv = rd_i32(init_info, DII_REQ_MV_BUF_COUNT);
    int32_t fb_delay = rd_i32(init_info, DII_FRAME_BUF_DELAY);
    ctx.chroma_idc = rd_i32(init_info, DII_CHROMA_IDC);
    ctx.luma_bd = rd_i32(init_info, DII_LUMA_BIT_DEPTH);
    ctx.chroma_bd = rd_i32(init_info, DII_CHROMA_BIT_DEPTH);
    ctx.seq_no = rd_i32(init_info, DII_SEQ_NO);

    if (rect_valid_in_bounds(&ctx.crop, ctx.coded_w, ctx.coded_h)) {
        ctx.vis_w = ctx.crop.right - ctx.crop.left;
        ctx.vis_h = ctx.crop.bottom - ctx.crop.top;
    } else {
        ctx.crop.left = 0;
        ctx.crop.top = 0;
        ctx.crop.right = ctx.coded_w;
        ctx.crop.bottom = ctx.coded_h;
        ctx.vis_w = ctx.coded_w;
        ctx.vis_h = ctx.coded_h;
    }
    if (g_verbose) {
        fprintf(stderr, "headless-vpu-worker: DecSeqInit ok %dx%d (vis %dx%d) min_fb=%d req_mv=%d delay=%d bd=%d/%d\n",
                ctx.coded_w, ctx.coded_h, ctx.vis_w, ctx.vis_h,
                min_fb, req_mv, fb_delay, ctx.luma_bd, ctx.chroma_bd);
    }

    /* Allocate initial aux buffers: all required MV_COL slots + AV1/VP9 aux */
    int32_t init_mv = (req_mv > 0) ? req_mv : 1;
    if (init_mv > MAX_FB_SLOTS) init_mv = MAX_FB_SLOTS;
    for (int32_t m = 0; m < init_mv; m++) {
        if (dec_alloc_mv_slot(&ctx, m, ctx.coded_w, ctx.coded_h) < 0) goto cleanup;
    }

    if (opt->std == VPU_STD_AV1 || opt->std == VPU_STD_VP9) {
        int32_t aux_type = (opt->std == VPU_STD_AV1) ? VPU_AUX_AV1_CDF : VPU_AUX_VP9_PROB;
        int32_t mem_type = (opt->std == VPU_STD_AV1) ? VDI_MEM_DEC_AV1_CDF : VDI_MEM_DEC_VP9_PROB;
        vpu_size_pair_t sp = (opt->std == VPU_STD_VP9)
                                 ? (vpu_size_pair_t){ 8192, 8192 }
                                 : (vpu_size_pair_t){ ctx.coded_w, ctx.coded_h };
        uint64_t asz = 0;
        if (api.VPU_DecGetAuxBufSize(ctx.handle, sp, aux_type, &asz) == VPU_RETCODE_SUCCESS && asz > 0) {
            if (vpu_alloc_dma(&api, &ctx.codec_aux, asz, ctx.inst_idx, mem_type) < 0) goto cleanup;
            vpu_aux_buf_t e = { 0, 0, ctx.codec_aux.size, ctx.codec_aux.phys_addr };
            vpu_aux_buf_info_t ai = { 1, 0, &e, (uint32_t)aux_type, 0 };
            if (api.VPU_DecRegisterAuxBuffer(ctx.handle, ai) != VPU_RETCODE_SUCCESS) {
                fprintf(stderr, "headless-vpu-worker: VPU_DecRegisterAuxBuffer(type=%d) failed\n", aux_type);
                goto cleanup;
            }
        }
        vpu_size_pair_t pe_sp = { ctx.coded_w, ctx.coded_h };
        uint64_t pe_sz = 0;
        if (api.VPU_DecGetAuxBufSize(ctx.handle, pe_sp, VPU_AUX_PRE_ENT, &pe_sz) == VPU_RETCODE_SUCCESS && pe_sz > 0) {
            if (vpu_alloc_dma(&api, &ctx.pre_ent_aux, pe_sz, ctx.inst_idx, mem_type) < 0) goto cleanup;
            vpu_aux_buf_t pe = { 0, 0, ctx.pre_ent_aux.size, ctx.pre_ent_aux.phys_addr };
            vpu_aux_buf_info_t pei = { 1, 0, &pe, VPU_AUX_PRE_ENT, 0 };
            if (api.VPU_DecRegisterAuxBuffer(ctx.handle, pei) != VPU_RETCODE_SUCCESS) {
                fprintf(stderr, "headless-vpu-worker: VPU_DecRegisterAuxBuffer(PRE_ENT) failed\n");
                goto cleanup;
            }
        }
    }

    /* Allocate & register initial compressed FBC buffer slot 0 */
    vpu_frame_buffer_t fbc0;
    if (dec_alloc_fbc_slot(&ctx, 0, ctx.coded_w, ctx.coded_h, &fbc0) < 0) goto cleanup;
    ret = api.VPU_DecRegisterFrameBufferEx(ctx.handle, &fbc0, 1, 0,
                                           fbc0.width, fbc0.height, VPU_COMPRESSED_FRAME_MAP);
    if (ret != VPU_RETCODE_SUCCESS) {
        fprintf(stderr, "headless-vpu-worker: VPU_DecRegisterFrameBufferEx failed: %d\n", ret);
        goto cleanup;
    }

    /* Allocate & register pool of linear NV12 display buffers */
    int32_t num_disp = min_fb + 4;
    if (num_disp < 8) num_disp = 8;
    if (num_disp > MAX_DISP_BUFS) num_disp = MAX_DISP_BUFS;

    int32_t disp_aligned_h = (ctx.coded_h + 7) & ~7;
    int32_t disp_stride = api.VPU_GetFrameBufStride(ctx.handle, ctx.coded_w, ctx.coded_h,
                                                    VPU_LINEAR_FRAME_MAP, VPU_FORMAT_420, 1);
    if (disp_stride < ctx.coded_w) disp_stride = (ctx.coded_w + 15) & ~15;
    ctx.disp_stride = disp_stride;
    uint64_t dy_sz = (uint64_t)disp_stride * (uint64_t)disp_aligned_h;
    uint64_t dc_sz = (uint64_t)disp_stride * (uint64_t)(disp_aligned_h / 2);
    uint64_t disp_sz = dy_sz + dc_sz;

    for (int32_t i = 0; i < num_disp; i++) {
        if (vpu_alloc_dma(&api, &ctx.disp_vb[i], disp_sz, ctx.inst_idx, VDI_MEM_LINEAR_CPU) < 0) {
            ctx.disp_count = i;
            goto cleanup;
        }
        vpu_frame_buffer_t *fb = &ctx.disp_fb[i];
        memset(fb, 0, sizeof(*fb));
        fb->buf_y = ctx.disp_vb[i].phys_addr;
        fb->buf_cb = ctx.disp_vb[i].phys_addr + dy_sz;
        fb->buf_cr = (uint64_t)-1;
        fb->buf_y_size = (int32_t)dy_sz;
        fb->buf_cb_size = (int32_t)dc_sz;
        fb->buf_cr_size = 0;
        fb->cbcr_interleave = 1;
        fb->nv21 = 0;
        fb->endian = VPU_ENDIAN_128BIT_LE;
        fb->my_index = 0;
        fb->map_type = VPU_LINEAR_FRAME_MAP;
        fb->stride = disp_stride;
        fb->width = ctx.coded_w;
        fb->height = ctx.coded_h;
        fb->luma_bit_depth = ctx.luma_bd > 0 ? ctx.luma_bd : 8;
        fb->chroma_bit_depth = ctx.chroma_bd > 0 ? ctx.chroma_bd : 8;
        fb->format = VPU_FORMAT_420;
        fb->seq_no = ctx.seq_no;
        fb->update_fb_info = 1;
        fb->chroma_idc = ctx.chroma_idc;

        ret = api.VPU_DecRegisterDisplayBuffer(ctx.handle, *fb);
        if (ret != VPU_RETCODE_SUCCESS && ret != VPU_RETCODE_INSUFFICIENT_FRAME_BUFFERS) {
            fprintf(stderr, "headless-vpu-worker: VPU_DecRegisterDisplayBuffer(%d) failed: %d\n", i, ret);
            ctx.disp_count = i + 1;
            goto cleanup;
        }
        ctx.disp_count = i + 1;
    }

    /* Decode every access unit (AU 0 is already loaded in vb_bs from SeqInit) */
    for (size_t i = 0; i < aus.count; i++) {
        if (ctx.max_frames > 0 && (int64_t)ctx.decoded_frames >= ctx.max_frames) break;

        if (i > 0) {
            size_t sz = aus.items[i].size;
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_START | DMA_BUF_SYNC_WRITE);
            memcpy((void *)(uintptr_t)vb_bs.virt_addr, in_data + aus.items[i].offset, sz);
            dma_sync(vb_bs.fd, DMA_BUF_SYNC_END | DMA_BUF_SYNC_WRITE);

            ret = api.VPU_DecSetRdPtr(ctx.handle, vb_bs.phys_addr, 1);
            if (ret != VPU_RETCODE_SUCCESS) {
                fprintf(stderr, "headless-vpu-worker: VPU_DecSetRdPtr(%zu) failed: %d\n", i, ret);
                goto cleanup;
            }
            ret = api.VPU_DecUpdateBitstreamBuffer(ctx.handle, (uint64_t)sz);
            if (ret != VPU_RETCODE_SUCCESS) {
                fprintf(stderr, "headless-vpu-worker: VPU_DecUpdateBitstreamBuffer(%zu) failed: %d\n", i, ret);
                goto cleanup;
            }
        }

        uint8_t dec_param[VPU_DEC_PARAM_SIZE];
        memset(dec_param, 0, sizeof(dec_param));
        wr_u64(dec_param, DP_PTS, (uint64_t)i);
        wr_i32(dec_param, DP_EOS_FLAG, 0);

        ret = api.VPU_DecStartOneFrame(ctx.handle, dec_param);
        if (ret != VPU_RETCODE_SUCCESS) {
            fprintf(stderr, "headless-vpu-worker: VPU_DecStartOneFrame(%zu) failed: %d\n", i, ret);
            goto cleanup;
        }
        if (dec_wait_pic_done(&ctx) < 0) goto cleanup;
    }

    /* Signal EOS and drain remaining reordered frames */
    if (ctx.max_frames <= 0 || (int64_t)ctx.decoded_frames < ctx.max_frames) {
        (void)api.VPU_DecUpdateBitstreamBuffer(ctx.handle, 0);
        int32_t drain_limit = (min_fb > 0 ? min_fb : 4) + 4;
        if (drain_limit > 32) drain_limit = 32;
        for (int32_t d = 0; d < drain_limit; d++) {
            if (ctx.max_frames > 0 && (int64_t)ctx.decoded_frames >= ctx.max_frames) break;
            uint8_t dec_param[VPU_DEC_PARAM_SIZE];
            memset(dec_param, 0, sizeof(dec_param));
            wr_u64(dec_param, DP_PTS, (uint64_t)(aus.count + (size_t)d));
            wr_i32(dec_param, DP_EOS_FLAG, 0);
            ret = api.VPU_DecStartOneFrame(ctx.handle, dec_param);
            if (ret != VPU_RETCODE_SUCCESS) break;
            if (dec_wait_pic_done(&ctx) < 0) break;
            if (ctx.last_disp_cnt == 0 && ctx.last_output_flag == 0) break;
        }
    }

    double elapsed = now_sec() - t0;
    double avg_fps = (elapsed > 0.0) ? ((double)ctx.decoded_frames / elapsed) : 0.0;

    if (opt->emit_json) {
        int json_fd = (opt->null_out || out_fd != proto_fd) ? proto_fd : 2;
        dprintf(json_fd,
                "{"
                "\"device\":\"/dev/vpu\","
                "\"driver\":\"wave6-vpu\","
                "\"card\":\"Chips&Media WAVE677 VPU\","
                "\"capture_format\":\"NV12\","
                "\"codec\":\"%s\","
                "\"coded_width\":%d,"
                "\"coded_height\":%d,"
                "\"width\":%d,"
                "\"height\":%d,"
                "\"stride\":%d,"
                "\"input_access_units\":%zu,"
                "\"decoded_frames\":%llu,"
                "\"output_bytes\":%llu,"
                "\"elapsed_s\":%.4f,"
                "\"avg_fps\":%.2f"
                "}\n",
                opt->codec, ctx.coded_w, ctx.coded_h, ctx.vis_w, ctx.vis_h,
                ctx.disp_stride, aus.count,
                (unsigned long long)ctx.decoded_frames,
                (unsigned long long)ctx.output_bytes,
                elapsed, avg_fps);
    } else {
        fprintf(stderr,
                "WAVE6 VPU decoded %llu frames (%dx%d %s -> NV12) in %.3fs (%.1f fps)\n",
                (unsigned long long)ctx.decoded_frames, ctx.vis_w, ctx.vis_h,
                opt->codec, elapsed, avg_fps);
    }
    rc = 0;

cleanup:
    if (ctx.handle) {
        for (int tries = 0; tries < 20; tries++) {
            int32_t cret = api.VPU_DecClose(ctx.handle);
            if (cret == VPU_RETCODE_SUCCESS) break;
            usleep(10000);
        }
    }
    for (int32_t i = 0; i < ctx.disp_count; i++) {
        vpu_free_dma(&api, &ctx.disp_vb[i], ctx.inst_idx, VDI_MEM_LINEAR_CPU);
    }
    for (int32_t i = 0; i < MAX_FB_SLOTS; i++) {
        vpu_free_dma(&api, &ctx.fbc_buf[i], ctx.inst_idx, VDI_MEM_DEC_FBC);
        vpu_free_dma(&api, &ctx.fbc_ytbl[i], ctx.inst_idx, VDI_MEM_DEC_FBC_Y_TBL);
        vpu_free_dma(&api, &ctx.fbc_ctbl[i], ctx.inst_idx, VDI_MEM_DEC_FBC_C_TBL);
        vpu_free_dma(&api, &ctx.mv_buf[i], ctx.inst_idx, VDI_MEM_DEC_MV_COL);
    }
    if (ctx.pre_ent_aux.size > 0) {
        int32_t mt = (opt->std == VPU_STD_AV1) ? VDI_MEM_DEC_AV1_CDF : VDI_MEM_DEC_VP9_PROB;
        vpu_free_dma(&api, &ctx.pre_ent_aux, ctx.inst_idx, mt);
    }
    if (ctx.codec_aux.size > 0) {
        int32_t mt = (opt->std == VPU_STD_AV1) ? VDI_MEM_DEC_AV1_CDF : VDI_MEM_DEC_VP9_PROB;
        vpu_free_dma(&api, &ctx.codec_aux, ctx.inst_idx, mt);
    }
    vpu_free_dma(&api, &vb_bs, -1, VDI_MEM_LINEAR_CPU);
    vpu_free_dma(&api, &vb_temp, -1, VDI_MEM_DEC_TEMP);
    vpu_free_dma(&api, &vb_work, -1, VDI_MEM_DEC_WORK);
    if (vpu_inited) api.VPU_DeInit(VPU_CORE_IDX);
    if (api.dl) dlclose(api.dl);
    free(aus.items);
    free(in_data);
    if (close_out && out_fd >= 0) close(out_fd);
    return rc;
}

/* ---- CLI argument parsing ---- */

static int parse_codec_std(const char *name, int is_enc, int32_t *out_std) {
    if (!name) return -1;
    if (strcmp(name, "h264") == 0 || strcmp(name, "avc") == 0) {
        *out_std = VPU_STD_AVC;
        return 0;
    }
    if (strcmp(name, "hevc") == 0 || strcmp(name, "h265") == 0) {
        *out_std = VPU_STD_HEVC;
        return 0;
    }
    if (strcmp(name, "av1") == 0) {
        *out_std = VPU_STD_AV1;
        return 0;
    }
    if (!is_enc && strcmp(name, "vp9") == 0) {
        *out_std = VPU_STD_VP9;
        return 0;
    }
    return -1;
}

static uint32_t parse_bitrate_u32(const char *s) {
    if (!s || s[0] == '\0') return 4000000;
    char *end = NULL;
    double val = strtod(s, &end);
    if (end == s || val <= 0.0) return 4000000;
    if (*end == 'k' || *end == 'K') val *= 1000.0;
    else if (*end == 'm' || *end == 'M') val *= 1000000.0;
    if (val < 64000.0) val = 64000.0;
    if (val > 200000000.0) val = 200000000.0;
    return (uint32_t)val;
}

static void usage(void) {
    fprintf(stderr,
            "Usage:\n"
            "  headless-vpu-worker info\n"
            "  headless-vpu-worker encode --codec h264|hevc|av1 --width W --height H\n"
            "      [--fps F] [--bitrate B] [--gop G] [--h264-profile baseline|main|high]\n"
            "      [--rc vbr|cbr] [--raw-av1] [-i PATH|-] [-o PATH|-] [--max-frames N] [-v]\n"
            "  headless-vpu-worker decode --codec h264|hevc|vp9|av1 -i PATH|-\n"
            "      [-o PATH|-] [--null] [--max-frames N] [--json] [-v]\n");
}

int main(int argc, char **argv) {
    /* Ignore SIGPIPE so downstream pipe closure surfaces as EPIPE and runs VPU_EncClose() cleanly. */
    struct sigaction_b sa_pipe;
    memset(&sa_pipe, 0, sizeof(sa_pipe));
    sa_pipe.sa_handler = SIG_IGN_B;
    (void)sigaction(SIGPIPE, &sa_pipe, NULL);

    /* Reserve fd 1 exclusively for structured JSON / binary stream output;
     * redirect any vendor library stdout messages to stderr. */
    int proto_fd = dup(1);
    if (proto_fd < 0) return 1;
    (void)dup2(2, 1);

    if (argc < 2) {
        usage();
        close(proto_fd);
        return 2;
    }

    const char *sub = argv[1];
    if (strcmp(sub, "info") == 0) {
        int r = cmd_info(proto_fd);
        close(proto_fd);
        return r;
    }

    if (strcmp(sub, "encode") == 0) {
        enc_opts_t opt;
        memset(&opt, 0, sizeof(opt));
        opt.codec = "h264";
        opt.std = VPU_STD_AVC;
        opt.width = 1920;
        opt.height = 1080;
        opt.fps = 30;
        opt.bitrate = 4000000;
        opt.gop = 30;
        opt.h264_profile = "high";
        opt.cbr = 0;
        opt.in_path = "-";
        opt.out_path = "-";
        opt.max_frames = 0;
        int raw_av1 = 0;

        for (int i = 2; i < argc; i++) {
            if (strcmp(argv[i], "--codec") == 0 && i + 1 < argc) {
                opt.codec = argv[++i];
            } else if (strcmp(argv[i], "--width") == 0 && i + 1 < argc) {
                opt.width = (int32_t)strtol(argv[++i], NULL, 10);
            } else if (strcmp(argv[i], "--height") == 0 && i + 1 < argc) {
                opt.height = (int32_t)strtol(argv[++i], NULL, 10);
            } else if (strcmp(argv[i], "--fps") == 0 && i + 1 < argc) {
                double f = strtod(argv[++i], NULL);
                opt.fps = (f >= 1.0) ? (uint32_t)(f + 0.5) : 30;
            } else if (strcmp(argv[i], "--bitrate") == 0 && i + 1 < argc) {
                opt.bitrate = parse_bitrate_u32(argv[++i]);
            } else if (strcmp(argv[i], "--gop") == 0 && i + 1 < argc) {
                opt.gop = (int32_t)strtol(argv[++i], NULL, 10);
            } else if (strcmp(argv[i], "--h264-profile") == 0 && i + 1 < argc) {
                opt.h264_profile = argv[++i];
            } else if (strcmp(argv[i], "--rc") == 0 && i + 1 < argc) {
                const char *rc = argv[++i];
                opt.cbr = (strcmp(rc, "cbr") == 0) ? 1 : 0;
            } else if (strcmp(argv[i], "--raw-av1") == 0) {
                raw_av1 = 1;
            } else if ((strcmp(argv[i], "-i") == 0 || strcmp(argv[i], "--input") == 0) && i + 1 < argc) {
                opt.in_path = argv[++i];
            } else if ((strcmp(argv[i], "-o") == 0 || strcmp(argv[i], "--output") == 0) && i + 1 < argc) {
                opt.out_path = argv[++i];
            } else if (strcmp(argv[i], "--max-frames") == 0 && i + 1 < argc) {
                opt.max_frames = strtol(argv[++i], NULL, 10);
            } else if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--verbose") == 0) {
                g_verbose = 1;
            } else {
                fprintf(stderr, "headless-vpu-worker: unknown encode arg: %s\n", argv[i]);
                close(proto_fd);
                return 2;
            }
        }

        if (parse_codec_std(opt.codec, 1, &opt.std) < 0) {
            fprintf(stderr, "headless-vpu-worker: unsupported encode codec: %s\n", opt.codec);
            close(proto_fd);
            return 2;
        }
        opt.ivf_wrap = (opt.std == VPU_STD_AV1 && !raw_av1);
        int r = cmd_encode(proto_fd, &opt);
        close(proto_fd);
        return r;
    }

    if (strcmp(sub, "decode") == 0) {
        dec_opts_t opt;
        memset(&opt, 0, sizeof(opt));
        opt.codec = "h264";
        opt.std = VPU_STD_AVC;
        opt.in_path = "-";
        opt.out_path = NULL;
        opt.null_out = 0;
        opt.max_frames = 0;
        opt.emit_json = 0;

        for (int i = 2; i < argc; i++) {
            if (strcmp(argv[i], "--codec") == 0 && i + 1 < argc) {
                opt.codec = argv[++i];
            } else if ((strcmp(argv[i], "-i") == 0 || strcmp(argv[i], "--input") == 0) && i + 1 < argc) {
                opt.in_path = argv[++i];
            } else if ((strcmp(argv[i], "-o") == 0 || strcmp(argv[i], "--output") == 0) && i + 1 < argc) {
                opt.out_path = argv[++i];
            } else if (strcmp(argv[i], "--null") == 0) {
                opt.null_out = 1;
            } else if (strcmp(argv[i], "--max-frames") == 0 && i + 1 < argc) {
                opt.max_frames = strtol(argv[++i], NULL, 10);
            } else if (strcmp(argv[i], "--json") == 0) {
                opt.emit_json = 1;
            } else if (strcmp(argv[i], "-v") == 0 || strcmp(argv[i], "--verbose") == 0) {
                g_verbose = 1;
            } else {
                fprintf(stderr, "headless-vpu-worker: unknown decode arg: %s\n", argv[i]);
                close(proto_fd);
                return 2;
            }
        }

        if (parse_codec_std(opt.codec, 0, &opt.std) < 0) {
            fprintf(stderr, "headless-vpu-worker: unsupported decode codec: %s\n", opt.codec);
            close(proto_fd);
            return 2;
        }
        int r = cmd_decode(proto_fd, &opt);
        close(proto_fd);
        return r;
    }

    usage();
    close(proto_fd);
    return 2;
}

/* Freestanding Bionic ARM64 entry point */
static struct {
    void *preinit;
    void *init;
    void *fini;
    void *reserved;
} __bionic_structors __attribute__((used)) = { 0, 0, 0, 0 };

__asm__(
    ".global _start\n"
    "_start:\n"
    "  mov x0, sp\n"
    "  mov x1, #0\n"
    "  adrp x2, main\n"
    "  add x2, x2, :lo12:main\n"
    "  adrp x3, __bionic_structors\n"
    "  add x3, x3, :lo12:__bionic_structors\n"
    "  b __libc_init\n"
);
