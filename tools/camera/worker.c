/*
 * Freestanding Bionic camera capture worker for Google Pixel 6 / 6 Pro (GS101).
 *
 * Drives the phone's internal camera ISP (/dev/lwis-*) directly through the
 * phone's own read-only Google Camera HAL (/apex/com.google.pixel.camera.hal)
 * on bare-metal Debian arm64 Linux — with zero Android init, zero Zygote,
 * zero servicemanager, and zero proprietary binary redistribution.
 *
 * Emits packed NV12 video frames (width * height * 3 / 2 bytes per frame)
 * to stdout (fd 1, duplicated privately before redirecting fd 1 -> stderr so
 * vendor HAL diagnostics never corrupt the video stream).
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

#define RTLD_NOW 2
#define HAL_PIXEL_FORMAT_YCBCR_420_888 0x23
/* GRALLOC_USAGE_SW_READ_OFTEN (0x3) | GRALLOC_USAGE_HW_CAMERA_WRITE (0x20000) */
#define CAM_BUFFER_USAGE (0x00000003ULL | 0x00020000ULL)

#define PROP_VALUE_MAX 92
#define NUM_BUFFERS 6
#define MAX_IN_FLIGHT 4

#define CLOCK_MONOTONIC 1
#define F_SETFD 2
#define F_GETFL 3
#define F_SETFL 4
#define FD_CLOEXEC 1
#define O_NONBLOCK 04000

#define SIGINT 2
#define SIGPIPE 13
#define SIGTERM 15
#define POLLIN 0x0001
#define POLLOUT 0x0004
#define POLLERR 0x0008
#define POLLHUP 0x0010
#define POLLNVAL 0x0020
#define EINTR 4
#define EAGAIN 11

/* Bionic libc / libdl imports resolved at runtime by Android's linker64 */
extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern const char *dlerror(void);
extern int fprintf(void *stream, const char *fmt, ...);
extern int dprintf(int fd, const char *fmt, ...);
extern int fflush(void *stream);
extern void *stderr;
extern int strcmp(const char *a, const char *b);
extern size_t strlen(const char *s);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);
extern void *malloc(size_t sz);
extern void free(void *p);
extern char *getenv(const char *name);
extern int dup(int oldfd);
extern int dup2(int oldfd, int newfd);
extern int fcntl(int fd, int cmd, ...);
extern int pipe(int pipefd[2]);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern int close(int fd);
extern int usleep(unsigned usec);
extern int *__errno(void);
extern int sigaction(int signum, const void *act, void *oldact);
extern void _exit(int status);

struct timespec_ll {
    int64_t tv_sec;
    int64_t tv_nsec;
};
extern int clock_gettime(int clk_id, struct timespec_ll *tp);

struct pollfd_ll {
    int fd;
    short events;
    short revents;
};
extern int poll(struct pollfd_ll *fds, unsigned long nfds, int timeout);

/* Bionic __libc_init startup glue */
typedef struct {
    void (**pre)(void);
    void (**ini)(void);
    void (**fin)(void);
} structors_t;
static void (*g_null_structors[2])(void) = { (void (*)(void))-1, 0 };
const structors_t __bionic_structors = {
    g_null_structors, g_null_structors, g_null_structors
};
extern void __libc_init(
    void *raw_args,
    void (*onexit)(void),
    int (*slingshot)(int, char **, char **),
    const structors_t *structors);

/* Bionic LP64 (arm64) struct sigaction layout: sa_flags is at offset 0. */
typedef struct {
    int sa_flags;
    int _pad;
    void (*sa_handler)(int);
    uint64_t sa_mask;
    void *sa_restorer;
} bionic_sigaction_t;

/* ------------------------------------------------------------------------- */
/* System property shim (strictly bounded to Bionic's PROP_VALUE_MAX = 92)   */
/* ------------------------------------------------------------------------- */

static const char *env_or_default(const char *env_key, const char *fallback) {
    const char *v = getenv(env_key);
    return (v && v[0] != '\0') ? v : fallback;
}

static const char *lookup_prop(const char *name) {
    if (!name) {
        return NULL;
    }
    if (strcmp(name, "ro.board.platform") == 0 ||
        strcmp(name, "ro.boot.hardware.platform") == 0) {
        return env_or_default("HEADLESS_CAMERA_PLATFORM", "gs101");
    }
    if (strcmp(name, "ro.hardware") == 0 ||
        strcmp(name, "ro.boot.hardware") == 0 ||
        strcmp(name, "ro.product.device") == 0 ||
        strcmp(name, "ro.product.vendor.device") == 0 ||
        strcmp(name, "ro.product.board") == 0 ||
        strcmp(name, "ro.product.name") == 0 ||
        strcmp(name, "ro.product.vendor.name") == 0) {
        return env_or_default("HEADLESS_CAMERA_DEVICE", "raven");
    }
    if (strcmp(name, "ro.product.model") == 0 ||
        strcmp(name, "ro.product.vendor.model") == 0) {
        return env_or_default("HEADLESS_CAMERA_MODEL", "Pixel 6 Pro");
    }
    if (strcmp(name, "ro.boot.hw.soc.rev") == 0) {
        return env_or_default("HEADLESS_CAMERA_SOC_REV", "3");
    }
    if (strcmp(name, "ro.boot.revision") == 0 || strcmp(name, "ro.revision") == 0) {
        return env_or_default("HEADLESS_CAMERA_REVISION", "MP1.0");
    }
    if (strcmp(name, "ro.boot.hardware.sku") == 0) {
        return env_or_default("HEADLESS_CAMERA_SKU", "G8V0U");
    }
    if (strcmp(name, "ro.build.version.sdk") == 0 ||
        strcmp(name, "ro.vendor.build.version.sdk") == 0) {
        return env_or_default("HEADLESS_CAMERA_SDK", "37");
    }
    if (strcmp(name, "ro.product.first_api_level") == 0) {
        return env_or_default("HEADLESS_CAMERA_FIRST_API", "31");
    }
    if (strcmp(name, "ro.board.api_level") == 0) {
        return env_or_default("HEADLESS_CAMERA_BOARD_API", "202604");
    }
    if (strcmp(name, "ro.hardware.egl") == 0) {
        return env_or_default("HEADLESS_CAMERA_EGL", "mali");
    }
    if (strcmp(name, "ro.hardware.vulkan") == 0) {
        return env_or_default("HEADLESS_CAMERA_VULKAN", "mali");
    }
    /* userdebug enables Lyric's vendor.camera.debug.bypass_* flags below. */
    if (strcmp(name, "ro.build.type") == 0 ||
        strcmp(name, "ro.vendor.build.type") == 0) {
        return "userdebug";
    }
    /* Disable unused portrait/face ML nodes so the Edge TPU stays 100% free. */
    if (strcmp(name, "vendor.camera.debug.bypass_segmentation") == 0 ||
        strcmp(name, "vendor.camera.debug.bypass_rectiface") == 0 ||
        strcmp(name, "vendor.camera.debug.bypass_face_ssd_processor") == 0 ||
        strcmp(name, "vendor.camera.debug.bypass_portrait_blur") == 0 ||
        strcmp(name, "vendor.camera.debug.bypass_steadiface") == 0) {
        return "1";
    }
    if (strcmp(name, "vendor.camera.debug.enable_face_detection") == 0 ||
        strcmp(name, "vendor.camera.debug.enable_segmentation_consumer_connection") == 0 ||
        strcmp(name, "vendor.camera.debug.enable_tnr_segmentation_algo") == 0 ||
        strcmp(name, "persist.vendor.camera.segmenter.enable_dsp") == 0 ||
        strcmp(name, "persist.vendor.camera.segmenter.run_wakeup_inference") == 0 ||
        strcmp(name, "persist.vendor.camera.ghawb.segmentation_awb") == 0) {
        return "0";
    }
    return NULL;
}

int __system_property_get(const char *name, char *val) {
    const char *v = lookup_prop(name);
    if (!val) {
        return 0;
    }
    if (!v) {
        val[0] = '\0';
        return 0;
    }
    size_t n = strlen(v);
    if (n >= PROP_VALUE_MAX) {
        n = PROP_VALUE_MAX - 1;
    }
    memcpy(val, v, n);
    val[n] = '\0';
    return (int)n;
}

const void *__system_property_find(const char *name) {
    return lookup_prop(name);
}

void __system_property_read_callback(
    const void *pi,
    void (*cb)(void *, const char *, const char *, unsigned),
    void *cookie) {
    if (pi && cb) {
        cb(cookie, "prop", (const char *)pi, 1);
    }
}

/* ------------------------------------------------------------------------- */
/* In-process Gralloc5 IAllocator + no-op IPower/IPowerExt Binder shims      */
/* ------------------------------------------------------------------------- */

static void call_x8_1arg(void *fn, void *arg0, void **out_slot) {
    register void *r0 __asm__("x0") = arg0;
    register void *r8 __asm__("x8") = out_slot;
    register void *r9 __asm__("x9") = fn;
    __asm__ volatile(
        "blr %2"
        : "+r"(r0)
        : "r"(r8), "r"(r9)
        : "x1", "x2", "x3", "x4", "x5", "x6", "x7",
          "x10", "x11", "x12", "x13", "x14", "x15", "x16", "x17",
          "x30", "memory");
}

static void *g_alloc_binder = NULL;
static void *g_power_binder = NULL;
static void (*g_inc_strong)(void *) = NULL;
static int32_t (*g_parcel_w_i32)(void *, int32_t) = NULL;
static int32_t (*g_parcel_w_bool)(void *, uint8_t) = NULL;

static void *get_inproc_gralloc_binder(void) {
    if (!g_alloc_binder) {
        void *ha = dlopen("/vendor/lib64/hw/android.hardware.graphics.allocator-aidl-impl.so", RTLD_NOW);
        void *hb = dlopen("libbinder_ndk.so", RTLD_NOW);
        void *hifc = dlopen("android.hardware.graphics.allocator-V2-ndk.so", RTLD_NOW);
        if (!ha || !hb || !hifc) {
            return NULL;
        }
        void (*ctor)(void *) = (void (*)(void *))dlsym(ha, "_ZN5pixel9allocator16GrallocAllocatorC1Ev");
        void *create_binder = dlsym(
            hifc,
            "_ZN4aidl7android8hardware8graphics9allocator11BnAllocator12createBinderEv");
        if (!g_inc_strong) {
            g_inc_strong = (void (*)(void *))dlsym(hb, "AIBinder_incStrong");
        }
        if (!ctor || !create_binder) {
            return NULL;
        }
        void *obj = malloc(256);
        if (!obj) {
            return NULL;
        }
        memset(obj, 0, 256);
        ctor(obj);
        call_x8_1arg(create_binder, obj, &g_alloc_binder);
    }
    if (g_alloc_binder && g_inc_strong) {
        g_inc_strong(g_alloc_binder);
    }
    return g_alloc_binder;
}

static void *dummy_on_create(void *args) { return args; }
static void dummy_on_destroy(void *ud) { (void)ud; }
static int32_t dummy_power_transact(void *binder, uint32_t code, const void *in, void *out) {
    (void)binder;
    (void)in;
    if (g_parcel_w_i32) {
        g_parcel_w_i32(out, 0); /* EX_NONE */
    }
    if ((code == 2 || code == 4) && g_parcel_w_bool) {
        g_parcel_w_bool(out, 0); /* isModeSupported / isBoostSupported -> false */
    }
    return 0; /* STATUS_OK */
}

static void *get_dummy_power_binder(void) {
    if (!g_power_binder) {
        void *hb = dlopen("libbinder_ndk.so", RTLD_NOW);
        if (!hb) {
            return NULL;
        }
        void *(*cls_def)(
            const char *,
            void *(*)(void *),
            void (*)(void *),
            int32_t (*)(void *, uint32_t, const void *, void *)) =
            (void *(*)(const char *, void *(*)(void *), void (*)(void *),
                       int32_t (*)(void *, uint32_t, const void *, void *)))
            dlsym(hb, "AIBinder_Class_define");
        void *(*b_new)(void *, void *) = (void *(*)(void *, void *))dlsym(hb, "AIBinder_new");
        int (*b_set_ext)(void *, void *) = (int (*)(void *, void *))dlsym(hb, "AIBinder_setExtension");
        if (!g_inc_strong) {
            g_inc_strong = (void (*)(void *))dlsym(hb, "AIBinder_incStrong");
        }
        g_parcel_w_i32 = (int32_t (*)(void *, int32_t))dlsym(hb, "AParcel_writeInt32");
        g_parcel_w_bool = (int32_t (*)(void *, uint8_t))dlsym(hb, "AParcel_writeBool");
        if (!cls_def || !b_new) {
            return NULL;
        }
        void *c_pwr = cls_def(
            "android.hardware.power.IPower",
            dummy_on_create, dummy_on_destroy, dummy_power_transact);
        void *c_ext = cls_def(
            "google.hardware.power.extension.pixel.IPowerExt",
            dummy_on_create, dummy_on_destroy, dummy_power_transact);
        void *bp = c_pwr ? b_new(c_pwr, NULL) : NULL;
        void *be = c_ext ? b_new(c_ext, NULL) : NULL;
        if (bp && be && b_set_ext) {
            b_set_ext(bp, be);
        }
        g_power_binder = bp;
    }
    if (g_power_binder && g_inc_strong) {
        g_inc_strong(g_power_binder);
    }
    return g_power_binder;
}

static int is_gralloc_alloc(const char *iface) {
    return iface && strcmp(iface, "android.hardware.graphics.allocator.IAllocator/default") == 0;
}

static int is_power_hal(const char *iface) {
    return iface && strcmp(iface, "android.hardware.power.IPower/default") == 0;
}

void *AServiceManager_waitForService(const char *iface) {
    if (is_gralloc_alloc(iface)) return get_inproc_gralloc_binder();
    if (is_power_hal(iface)) return get_dummy_power_binder();
    return NULL;
}

void *AServiceManager_checkService(const char *iface) {
    if (is_gralloc_alloc(iface)) return get_inproc_gralloc_binder();
    if (is_power_hal(iface)) return get_dummy_power_binder();
    return NULL;
}

void *AServiceManager_getService(const char *iface) {
    if (is_gralloc_alloc(iface)) return get_inproc_gralloc_binder();
    if (is_power_hal(iface)) return get_dummy_power_binder();
    return NULL;
}

int AServiceManager_isDeclared(const char *iface) {
    return (is_gralloc_alloc(iface) || is_power_hal(iface)) ? 1 : 0;
}

void *AServiceManager_openDeclaredPassthroughHal(const char *iface, const char *inst, int flag) {
    (void)iface;
    if (inst && strcmp(inst, "pixel") == 0) {
        return dlopen("/vendor/lib64/hw/mapper.pixel.so", flag ? flag : RTLD_NOW);
    }
    return NULL;
}

/* Local binders do not support kernel linkToDeath; report success cleanly. */
int32_t AIBinder_linkToDeath(void *b, void *r, void *c) {
    (void)b; (void)r; (void)c;
    return 0;
}

int32_t AIBinder_unlinkToDeath(void *b, void *r, void *c) {
    (void)b; (void)r; (void)c;
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Minimal libc++ std::__1::function thunk (48 bytes) & Camera HAL structs   */
/* ------------------------------------------------------------------------- */

typedef struct {
    void *dtor0;
    void *dtor1;
    void *(*clone)(void *self);
    void (*clone_inplace)(void *self, void *dst);
    void (*destroy)(void *self);
    void (*destroy_dealloc)(void *self);
    int (*invoke)(void *self, void *arg0, void *arg1, void *arg2);
    const void *(*target)(void *self, void *ti);
    const void *(*target_type)(void *self);
} libcxx_func_vtable_t;

typedef struct {
    const libcxx_func_vtable_t *vptr;
    int slot_id;
    int _pad0;
    uint64_t pad[2];
    void *f_ptr; /* offset 32 = __f_ */
    uint64_t pad2;
} libcxx_func_t; /* 48 bytes */

static void *fn_clone_heap(void *self) {
    void *c = malloc(16);
    if (c) {
        memcpy(c, self, 16);
    }
    return c;
}
static void fn_clone_inplace(void *self, void *dst) { memcpy(dst, self, 16); }
static void fn_destroy_noop(void *self) { (void)self; }
static void fn_destroy_free(void *self) { free(self); }

typedef struct { void *begin; void *end; void *cap; } cpp_vec_t;
typedef struct { uint8_t bytes[24]; } cpp_string_t;

typedef struct {
    int32_t id;                  /* +0 */
    int32_t stream_type;         /* +4 */
    uint32_t width;              /* +8 */
    uint32_t height;             /* +12 */
    int32_t format;              /* +16 */
    uint32_t _pad0;              /* +20 */
    uint64_t usage;              /* +24 */
    uint32_t rotation;           /* +32 */
    int32_t data_space;          /* +36 */
    uint8_t is_physical;         /* +40 */
    uint8_t _pad1[3];            /* +41 */
    uint32_t physical_camera_id; /* +44 */
    uint32_t buffer_size;        /* +48 */
    int32_t group_id;            /* +52 */
    uint8_t used_in_max_res;     /* +56 */
    uint8_t used_in_default_res; /* +57 */
    uint8_t _pad2[2];            /* +58 */
    int32_t dynamic_profile;     /* +60 */
    int32_t use_case;            /* +64 */
    int32_t color_space;         /* +68 */
    uint8_t is_depth_stream;     /* +72 */
    uint8_t _pad3[7];            /* +73..79 */
} hal_stream_req_t;

typedef struct {
    cpp_vec_t streams;
    int32_t operation_mode;
    uint32_t _pad0;
    void *session_params;
    uint32_t stream_config_counter;
    uint8_t multi_res_input;
    uint8_t _pad1[51];
} hal_stream_cfg_t;

typedef struct {
    int version;
    int num_fds;
    int num_ints;
    int data[1];
} native_handle_ll_t;

typedef struct {
    int32_t stream_id;
    int32_t _pad0;
    uint64_t buffer_id;
    const void *buffer;
    int32_t status;
    int32_t _pad1;
    const native_handle_ll_t *acquire_fence;
    const native_handle_ll_t *release_fence;
} stream_buf_t;

typedef struct {
    uint32_t frame_number;
    uint32_t _pad0;
    void *settings;
    cpp_vec_t input_buffers;
    cpp_vec_t input_buffer_meta;
    cpp_vec_t output_buffers;
    uint8_t phys_settings[32];
    float max_load_factor;
    uint32_t _pad1;
    uint64_t extra;
} capture_req_t;

typedef struct {
    uint32_t frame_number;
    uint32_t _pad0;
    void *result_metadata;
    cpp_vec_t output_buffers;
    cpp_vec_t input_buffers;
    uint32_t partial_result;
} capture_res_t;

typedef struct { int32_t left, top, right, bottom; } rect_t;

typedef struct {
    void *y;
    void *cb;
    void *cr;
    size_t ystride;
    size_t cstride;
    size_t chroma_step;
    uint32_t reserved[8];
} android_ycbcr_t;

typedef struct {
    size_t index;
    uint32_t tag;
    uint8_t type;
    size_t count;
    union {
        const int32_t *i32;
        const void *p;
    } data;
} cam_md_entry_t;

/* ------------------------------------------------------------------------- */
/* Streaming state & synchronized buffer ring                                */
/* ------------------------------------------------------------------------- */

static int g_out_fd = 1;
static int g_free_pipe[2] = { -1, -1 };
static volatile int g_stop = 0;
static volatile int g_write_failed = 0;
static volatile int g_fence_error = 0;
static volatile int g_cb_active = 0;
static volatile uint64_t g_frames_seen = 0;
static volatile uint64_t g_frames_emitted = 0;
static volatile int g_cb_lock = 0;

static uint32_t g_width = 1280;
static uint32_t g_height = 720;
static uint32_t g_warmup = 15;
static uint64_t g_target_frames = 0; /* 0 = continuous */
static uint8_t *g_nv12_buf = NULL;
static size_t g_nv12_size = 0;

static void *g_mapper = NULL;
static int (*g_lock_ycbcr)(void *, const void *, uint32_t, const rect_t *, android_ycbcr_t *) = NULL;
static int (*g_unlock)(void *, const void *, int *) = NULL;

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static uint64_t monotonic_ns(void) {
    struct timespec_ll ts;
    ts.tv_sec = 0;
    ts.tv_nsec = 0;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int write_all_cancellable(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        if (g_stop) {
            return -1;
        }
        long w = write(fd, buf + off, len - off);
        if (w > 0) {
            off += (size_t)w;
            continue;
        }
        if (w < 0) {
            int err = *__errno();
            if (err == EINTR) {
                continue;
            }
            if (err == EAGAIN) {
                struct pollfd_ll pfd;
                pfd.fd = fd;
                pfd.events = POLLOUT;
                pfd.revents = 0;
                int pr = poll(&pfd, 1, 50);
                if (pr > 0 && (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))) {
                    return -1;
                }
                continue;
            }
        }
        return -1;
    }
    return 0;
}

static void return_buffer_token(uint8_t idx) {
    for (;;) {
        long w = write(g_free_pipe[1], &idx, 1);
        if (w == 1) {
            return;
        }
        if (w < 0 && *__errno() == EINTR) {
            continue;
        }
        return;
    }
}

/* Wait for a Linux sync_file fence fd to signal. Returns 0 on signal, -1 on error/timeout. */
static int wait_fd_fence(int ffd, int timeout_ms) {
    if (ffd < 0) {
        return 0;
    }
    uint64_t deadline = monotonic_ns() + (uint64_t)timeout_ms * 1000000ULL;
    for (;;) {
        uint64_t now = monotonic_ns();
        if (now >= deadline) {
            return -1;
        }
        int rem_ms = (int)((deadline - now + 999999ULL) / 1000000ULL);
        if (rem_ms > 50) {
            rem_ms = 50;
        }
        struct pollfd_ll pfd;
        pfd.fd = ffd;
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, rem_ms);
        if (pr > 0) {
            if ((pfd.revents & POLLIN) && !(pfd.revents & (POLLERR | POLLNVAL))) {
                return 0;
            }
            return -1;
        }
        if (pr < 0) {
            if (*__errno() == EINTR) {
                if (g_stop) {
                    return -1;
                }
                continue;
            }
            return -1;
        }
        if (g_stop) {
            return -1;
        }
    }
}

static int wait_release_fence(const native_handle_ll_t *fence) {
    if (!fence || fence->num_fds <= 0) {
        return 0;
    }
    for (int i = 0; i < fence->num_fds; i++) {
        if (wait_fd_fence(fence->data[i], 1000) != 0) {
            return -1;
        }
    }
    return 0;
}

static int on_capture_result(void *self, void *res_uptr_arg, void *a1, void *a2) {
    (void)self; (void)a1; (void)a2;
    if (!res_uptr_arg) {
        return 0;
    }
    capture_res_t *res = *(capture_res_t **)res_uptr_arg;
    if (!res) {
        return 0;
    }
    size_t nb = ((uint8_t *)res->output_buffers.end - (uint8_t *)res->output_buffers.begin)
                / sizeof(stream_buf_t);
    if (nb == 0) {
        return 0;
    }

    __sync_add_and_fetch(&g_cb_active, 1);

    stream_buf_t *sb = (stream_buf_t *)res->output_buffers.begin;
    uint64_t bid = sb[0].buffer_id;
    int valid_idx = (bid >= 1 && bid <= NUM_BUFFERS);
    uint8_t buf_idx = valid_idx ? (uint8_t)(bid - 1) : 0;

    if (wait_release_fence(sb[0].release_fence) != 0) {
        /* Never read or recycle a buffer whose DMA release fence failed to signal. */
        if (!g_stop) {
            fprintf(stderr, "headless-camera-worker: DMA release fence timeout/error on buffer %llu\n",
                    (unsigned long long)bid);
            fflush(stderr);
            g_fence_error = 1;
            g_stop = 1;
        }
        __sync_sub_and_fetch(&g_cb_active, 1);
        return 0;
    }

    if (sb[0].status == 0 && sb[0].buffer && !g_stop && g_mapper && g_lock_ycbcr && g_nv12_buf) {
        uint64_t seen = __sync_add_and_fetch(&g_frames_seen, 1);
        if (seen > (uint64_t)g_warmup) {
            while (__sync_lock_test_and_set(&g_cb_lock, 1)) {
                __asm__ volatile("yield" ::: "memory");
            }
            if (g_stop || (g_target_frames > 0 && g_frames_emitted >= g_target_frames)) {
                __sync_lock_release(&g_cb_lock);
                if (valid_idx && !g_stop) {
                    return_buffer_token(buf_idx);
                }
                __sync_sub_and_fetch(&g_cb_active, 1);
                return 0;
            }
            rect_t r = { 0, 0, (int32_t)g_width, (int32_t)g_height };
            android_ycbcr_t yuv;
            memset(&yuv, 0, sizeof(yuv));
            int lrc = g_lock_ycbcr(g_mapper, sb[0].buffer, 0x3, &r, &yuv);
            int copied = 0;
            int recycle_ok = 1;
            if (lrc == 0 && yuv.y && yuv.cb && yuv.cr) {
                const uint8_t *yp = (const uint8_t *)yuv.y;
                uint8_t *dst_y = g_nv12_buf;
                for (uint32_t row = 0; row < g_height; row++) {
                    memcpy(dst_y + (size_t)row * g_width, yp + (size_t)row * yuv.ystride, g_width);
                }
                uint8_t *dst_uv = g_nv12_buf + (size_t)g_width * g_height;
                const uint8_t *cbp = (const uint8_t *)yuv.cb;
                const uint8_t *crp = (const uint8_t *)yuv.cr;
                uint32_t half_h = g_height / 2;
                uint32_t half_w = g_width / 2;
                size_t cstride = yuv.cstride;
                size_t cstep = yuv.chroma_step;
                if (cstep == 2 && crp == cbp + 1) {
                    /* Already packed NV12 */
                    for (uint32_t row = 0; row < half_h; row++) {
                        memcpy(dst_uv + (size_t)row * g_width, cbp + (size_t)row * cstride, g_width);
                    }
                } else {
                    /* De-interleave NV21 / planar YUV into packed NV12 */
                    for (uint32_t row = 0; row < half_h; row++) {
                        uint8_t *drow = dst_uv + (size_t)row * g_width;
                        const uint8_t *cbrow = cbp + (size_t)row * cstride;
                        const uint8_t *crrow = crp + (size_t)row * cstride;
                        for (uint32_t col = 0; col < half_w; col++) {
                            drow[2 * col]     = cbrow[(size_t)col * cstep];
                            drow[2 * col + 1] = crrow[(size_t)col * cstep];
                        }
                    }
                }
                copied = 1;
            }
            if (lrc == 0 && g_unlock) {
                int fence = -1;
                int urc = g_unlock(g_mapper, sb[0].buffer, &fence);
                int fence_ok = (urc == 0);
                if (fence >= 0) {
                    if (wait_fd_fence(fence, 1000) != 0) {
                        fence_ok = 0;
                    }
                    close(fence);
                }
                if (!fence_ok) {
                    recycle_ok = 0;
                    if (!g_stop) {
                        fprintf(stderr, "headless-camera-worker: unlock fence error on buffer %llu\n",
                                (unsigned long long)bid);
                        fflush(stderr);
                        g_fence_error = 1;
                        g_stop = 1;
                    }
                }
            }

            /* Release Gralloc buffer only after unlock fence completed cleanly. */
            if (valid_idx && recycle_ok && !g_stop) {
                return_buffer_token(buf_idx);
            }
            valid_idx = 0;

            if (copied && recycle_ok && !g_stop) {
                if (write_all_cancellable(g_out_fd, g_nv12_buf, g_nv12_size) != 0) {
                    g_write_failed = 1;
                    g_stop = 1;
                } else {
                    uint64_t emitted = __sync_add_and_fetch(&g_frames_emitted, 1);
                    if (g_target_frames > 0 && emitted >= g_target_frames) {
                        g_stop = 1;
                    }
                }
            }
            __sync_lock_release(&g_cb_lock);
        }
    }

    if (valid_idx && !g_fence_error && !g_stop) {
        return_buffer_token(buf_idx);
    }
    __sync_sub_and_fetch(&g_cb_active, 1);
    return 0;
}

static int on_noop_cb(void *self, void *a0, void *a1, void *a2) {
    (void)self; (void)a0; (void)a1; (void)a2;
    return 0;
}

static const libcxx_func_vtable_t g_res_vt = {
    NULL, NULL, fn_clone_heap, fn_clone_inplace, fn_destroy_noop, fn_destroy_free,
    on_capture_result, NULL, NULL
};
static const libcxx_func_vtable_t g_noop_vt = {
    NULL, NULL, fn_clone_heap, fn_clone_inplace, fn_destroy_noop, fn_destroy_free,
    on_noop_cb, NULL, NULL
};

/* ------------------------------------------------------------------------- */
/* Argument parsing helpers                                                  */
/* ------------------------------------------------------------------------- */

static int parse_u32(const char *s, uint32_t *out) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    uint64_t v = 0;
    for (const char *p = s; *p; p++) {
        if (*p < '0' || *p > '9') {
            return -1;
        }
        v = v * 10 + (uint64_t)(*p - '0');
        if (v > 0xFFFFFFFFULL) {
            return -1;
        }
    }
    *out = (uint32_t)v;
    return 0;
}

static int parse_u64(const char *s, uint64_t *out) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    uint64_t v = 0;
    for (const char *p = s; *p; p++) {
        if (*p < '0' || *p > '9') {
            return -1;
        }
        if (v > (0xFFFFFFFFFFFFFFFFULL - 9ULL) / 10ULL) {
            return -1;
        }
        v = v * 10 + (uint64_t)(*p - '0');
    }
    *out = v;
    return 0;
}

/* ------------------------------------------------------------------------- */
/* Entry point                                                               */
/* ------------------------------------------------------------------------- */

int main(int argc, char **argv) {
    uint32_t camera_id = 0;
    uint32_t fps = 15;
    int list_cameras = 0;
    int verbose = 0;

    /* Preserve real stdout for binary NV12 / JSON and route HAL chatter to stderr. */
    g_out_fd = dup(1);
    if (g_out_fd < 0) {
        return 1;
    }
    fcntl(g_out_fd, F_SETFD, FD_CLOEXEC);
    dup2(2, 1);

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--list-cameras") == 0) {
            list_cameras = 1;
        } else if (strcmp(argv[i], "--verbose") == 0) {
            verbose = 1;
        } else if (strcmp(argv[i], "--camera") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &camera_id) != 0 || camera_id > 16) {
                fprintf(stderr, "headless-camera-worker: invalid --camera value\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--width") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_width) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --width value\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--height") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_height) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --height value\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--fps") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &fps) != 0 || fps < 1 || fps > 60) {
                fprintf(stderr, "headless-camera-worker: invalid --fps value (1..60)\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--frames") == 0 && i + 1 < argc) {
            if (parse_u64(argv[++i], &g_target_frames) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --frames value\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--warmup") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_warmup) != 0 || g_warmup > 240) {
                fprintf(stderr, "headless-camera-worker: invalid --warmup value (0..240)\n");
                return 2;
            }
        } else {
            fprintf(stderr, "headless-camera-worker: unknown or incomplete arg '%s'\n", argv[i]);
            return 2;
        }
    }

    if (g_width < 160 || g_width > 4096 || (g_width & 1U) != 0 ||
        g_height < 120 || g_height > 3072 || (g_height & 1U) != 0) {
        fprintf(stderr, "headless-camera-worker: dimensions must be even and within 160x120..4096x3072\n");
        return 2;
    }

    /* Install clean shutdown handlers (SIGINT, SIGTERM) and ignore SIGPIPE. */
    bionic_sigaction_t sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    sa.sa_handler = (void (*)(int))1; /* SIG_IGN */
    sigaction(SIGPIPE, &sa, NULL);

    if (verbose) {
        void *hlog = dlopen("liblog.so", RTLD_NOW);
        if (hlog) {
            void (*set_logger)(void *) = (void (*)(void *))dlsym(hlog, "__android_log_set_logger");
            void *stderr_logger = dlsym(hlog, "__android_log_stderr_logger");
            if (set_logger && stderr_logger) {
                set_logger(stderr_logger);
            }
        }
    }

    void *hui = dlopen("/apex/com.google.pixel.camera.hal/lib64/libui.so", RTLD_NOW);
    void *hg  = dlopen("/apex/com.google.pixel.camera.hal/lib64/libgooglecamerahal.so", RTLD_NOW);
    void *hl  = dlopen("/apex/com.google.pixel.camera.hal/lib64/liblyric_hwl.so", RTLD_NOW);
    if (!hui || !hg || !hl) {
        fprintf(stderr, "headless-camera-worker: dlopen failed: %s\n", dlerror());
        return 10;
    }

    void *(*create_hwl)(void) = (void *(*)(void))dlsym(hl, "CreateCameraProviderHwl");
    void *prov_create = dlsym(
        hg,
        "_ZN7android17google_camera_hal14CameraProvider6CreateENSt3__110unique_ptrINS0_17CameraProviderHwlENS2_14default_deleteIS4_EEEE");
    int (*get_cam_ids)(void *, cpp_vec_t *) = (int (*)(void *, cpp_vec_t *))dlsym(
        hg,
        "_ZNK7android17google_camera_hal14CameraProvider15GetCameraIdListEPNSt3__16vectorIjNS2_9allocatorIjEEEE");
    int (*create_dev)(void *, uint32_t, void **) = (int (*)(void *, uint32_t, void **))dlsym(
        hg,
        "_ZN7android17google_camera_hal14CameraProvider18CreateCameraDeviceEjPNSt3__110unique_ptrINS0_12CameraDeviceENS2_14default_deleteIS4_EEEE");
    int (*get_chars)(void *, void **) = (int (*)(void *, void **))dlsym(
        hg,
        "_ZN7android17google_camera_hal12CameraDevice24GetCameraCharacteristicsEPNSt3__110unique_ptrINS0_17HalCameraMetadataENS2_14default_deleteIS4_EEEE");
    int (*create_sess)(void *, void **) = (int (*)(void *, void **))dlsym(
        hg,
        "_ZN7android17google_camera_hal12CameraDevice25CreateCameraDeviceSessionEPNSt3__110unique_ptrINS0_19CameraDeviceSessionENS2_14default_deleteIS4_EEEE");
    void (*set_cb)(void *, const void *, const void *) = (void (*)(void *, const void *, const void *))dlsym(
        hg,
        "_ZN7android17google_camera_hal19CameraDeviceSession18SetSessionCallbackERKNS0_27CameraDeviceSessionCallbackERKNS0_15ThermalCallbackE");
    int (*cfg_streams)(void *, const void *, uint8_t, void *) =
        (int (*)(void *, const void *, uint8_t, void *))dlsym(
            hg,
            "_ZN7android17google_camera_hal19CameraDeviceSession16ConfigureStreamsERKNS0_19StreamConfigurationEbPNS0_22ConfigureStreamsReturnE");
    int (*default_req)(void *, int, void **) = (int (*)(void *, int, void **))dlsym(
        hg,
        "_ZN7android17google_camera_hal19CameraDeviceSession31ConstructDefaultRequestSettingsENS0_15RequestTemplateEPNSt3__110unique_ptrINS0_17HalCameraMetadataENS3_14default_deleteIS5_EEEE");
    int (*proc_req)(void *, const cpp_vec_t *, uint32_t *) =
        (int (*)(void *, const cpp_vec_t *, uint32_t *))dlsym(
            hg,
            "_ZN7android17google_camera_hal19CameraDeviceSession21ProcessCaptureRequestERKNSt3__16vectorINS0_14CaptureRequestENS2_9allocatorIS4_EEEEPj");
    int (*flush_sess)(void *) = (int (*)(void *))dlsym(
        hg, "_ZN7android17google_camera_hal19CameraDeviceSession5FlushEv");

    void (*alloc_ctor)(void *) = (void (*)(void *))dlsym(hui, "_ZN7android22GraphicBufferAllocatorC1Ev");
    int (*alloc_buf)(void *, uint32_t, uint32_t, int32_t, uint32_t, uint64_t, const void **, uint32_t *, cpp_string_t) =
        (int (*)(void *, uint32_t, uint32_t, int32_t, uint32_t, uint64_t, const void **, uint32_t *, cpp_string_t))dlsym(
            hui,
            "_ZN7android22GraphicBufferAllocator8allocateEjjijmPPK13native_handlePjNSt3__112basic_stringIcNS6_11char_traitsIcEENS6_9allocatorIcEEEE");
    void (*map_ctor)(void *) = (void (*)(void *))dlsym(hui, "_ZN7android19GraphicBufferMapperC1Ev");
    g_lock_ycbcr = (int (*)(void *, const void *, uint32_t, const rect_t *, android_ycbcr_t *))dlsym(
        hui, "_ZN7android19GraphicBufferMapper9lockYCbCrEPK13native_handlejRKNS_4RectEP13android_ycbcr");
    g_unlock = (int (*)(void *, const void *, int *))dlsym(
        hui, "_ZN7android19GraphicBufferMapper6unlockEPK13native_handlePNS_4base14unique_fd_implINS4_13DefaultCloserEEE");

    if (!create_hwl || !prov_create || !create_dev || !create_sess || !set_cb ||
        !cfg_streams || !default_req || !proc_req || !alloc_ctor || !alloc_buf ||
        !map_ctor || !g_lock_ycbcr || !g_unlock) {
        fprintf(stderr, "headless-camera-worker: missing required HAL/Gralloc symbols\n");
        return 11;
    }

    void *hwl = create_hwl();
    if (!hwl) {
        fprintf(stderr, "headless-camera-worker: CreateCameraProviderHwl failed\n");
        return 12;
    }
    void *prov = NULL;
    call_x8_1arg(prov_create, &hwl, &prov);
    if (!prov) {
        fprintf(stderr, "headless-camera-worker: CameraProvider::Create failed\n");
        return 13;
    }

    if (list_cameras) {
        void *hcm = dlopen("libcamera_metadata.so", RTLD_NOW);
        void *hgu = dlopen("/apex/com.google.pixel.camera.hal/lib64/libgooglecamerahalutils.so", RTLD_NOW);
        int (*find_md)(const void *, uint32_t, void *) =
            hcm ? (int (*)(const void *, uint32_t, void *))dlsym(hcm, "find_camera_metadata_ro_entry") : NULL;
        const void *(*get_raw)(const void *) =
            hgu ? (const void *(*)(const void *))dlsym(
                      hgu, "_ZNK7android17google_camera_hal17HalCameraMetadata20GetRawCameraMetadataEv")
                : NULL;

        cpp_vec_t id_vec = { NULL, NULL, NULL };
        if (!get_cam_ids || get_cam_ids(prov, &id_vec) != 0) {
            fprintf(stderr, "headless-camera-worker: GetCameraIdList failed\n");
            _exit(14);
        }
        uint32_t *ids = (uint32_t *)id_vec.begin;
        size_t n_ids = ((uint8_t *)id_vec.end - (uint8_t *)id_vec.begin) / sizeof(uint32_t);
        dprintf(g_out_fd, "{\"cameras\":[");
        for (size_t i = 0; i < n_ids; i++) {
            if (i > 0) dprintf(g_out_fd, ",");
            dprintf(g_out_fd, "{\"id\":%u,\"yuv_sizes\":[", ids[i]);
            void *dev = NULL;
            if (create_dev(prov, ids[i], &dev) == 0 && dev && get_chars && find_md && get_raw) {
                void *cmeta = NULL;
                if (get_chars(dev, &cmeta) == 0 && cmeta) {
                    const void *raw = get_raw(cmeta);
                    cam_md_entry_t ent;
                    memset(&ent, 0, sizeof(ent));
                    /* ANDROID_SCALER_AVAILABLE_STREAM_CONFIGURATIONS = 0xD000A */
                    if (raw && find_md(raw, 0xD000A, &ent) == 0) {
                        int first = 1;
                        for (size_t k = 0; k + 3 < ent.count; k += 4) {
                            if (ent.data.i32[k] == HAL_PIXEL_FORMAT_YCBCR_420_888 &&
                                ent.data.i32[k + 3] == 0) {
                                if (!first) dprintf(g_out_fd, ",");
                                first = 0;
                                dprintf(g_out_fd, "[%d,%d]", ent.data.i32[k + 1], ent.data.i32[k + 2]);
                            }
                        }
                    }
                }
            }
            dprintf(g_out_fd, "]}");
        }
        dprintf(g_out_fd, "]}\n");
        close(g_out_fd);
        _exit(0);
    }

    /* Use non-blocking output for streaming so SIGTERM cancels a stalled reader promptly. */
    int out_fl = fcntl(g_out_fd, F_GETFL, 0);
    if (out_fl >= 0) {
        fcntl(g_out_fd, F_SETFL, out_fl | O_NONBLOCK);
    }

    g_nv12_size = (size_t)g_width * (size_t)g_height * 3 / 2;
    g_nv12_buf = (uint8_t *)malloc(g_nv12_size);
    if (!g_nv12_buf) {
        fprintf(stderr, "headless-camera-worker: failed to allocate NV12 staging buffer\n");
        _exit(15);
    }

    if (pipe(g_free_pipe) != 0) {
        fprintf(stderr, "headless-camera-worker: pipe() failed\n");
        _exit(16);
    }

    void *dev = NULL;
    int rc = create_dev(prov, camera_id, &dev);
    if (rc != 0 || !dev) {
        fprintf(stderr, "headless-camera-worker: CreateCameraDevice(%u) failed rc=%d\n", camera_id, rc);
        _exit(17);
    }

    void *sess = NULL;
    rc = create_sess(dev, &sess);
    if (rc != 0 || !sess) {
        fprintf(stderr, "headless-camera-worker: CreateCameraDeviceSession failed rc=%d\n", rc);
        _exit(18);
    }

    libcxx_func_t cbs[7];
    libcxx_func_t th_cbs[2];
    memset(cbs, 0, sizeof(cbs));
    memset(th_cbs, 0, sizeof(th_cbs));
    for (int i = 0; i < 7; i++) {
        cbs[i].vptr = (i == 0) ? &g_res_vt : &g_noop_vt;
        cbs[i].slot_id = i;
        cbs[i].f_ptr = &cbs[i];
    }
    for (int i = 0; i < 2; i++) {
        th_cbs[i].vptr = &g_noop_vt;
        th_cbs[i].slot_id = 100 + i;
        th_cbs[i].f_ptr = &th_cbs[i];
    }
    set_cb(sess, cbs, th_cbs);

    hal_stream_req_t st;
    memset(&st, 0, sizeof(st));
    st.id = 0;
    st.stream_type = 0;
    st.width = g_width;
    st.height = g_height;
    st.format = HAL_PIXEL_FORMAT_YCBCR_420_888;
    st.usage = CAM_BUFFER_USAGE;
    st.group_id = -1;
    st.used_in_max_res = 0;
    st.used_in_default_res = 1;
    st.dynamic_profile = 1;
    st.use_case = 0;
    st.color_space = 0;

    hal_stream_cfg_t cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.streams.begin = &st;
    cfg.streams.end = &st + 1;
    cfg.streams.cap = &st + 1;
    cfg.stream_config_counter = 1;

    uint8_t cfg_ret[256];
    memset(cfg_ret, 0, sizeof(cfg_ret));
    rc = cfg_streams(sess, &cfg, 0, cfg_ret);
    if (rc != 0) {
        fprintf(stderr, "headless-camera-worker: ConfigureStreams(%ux%u) failed rc=%d\n",
                g_width, g_height, rc);
        _exit(19);
    }

    void *allocator = malloc(128);
    g_mapper = malloc(128);
    if (!allocator || !g_mapper) {
        fprintf(stderr, "headless-camera-worker: failed to allocate Gralloc wrappers\n");
        _exit(20);
    }
    memset(allocator, 0, 128);
    memset(g_mapper, 0, 128);
    alloc_ctor(allocator);
    map_ctor(g_mapper);

    const void *handles[NUM_BUFFERS];
    memset(handles, 0, sizeof(handles));
    uint32_t stride = 0;
    for (int i = 0; i < NUM_BUFFERS; i++) {
        cpp_string_t tag;
        memset(&tag, 0, sizeof(tag));
        int arc = alloc_buf(
            allocator, g_width, g_height, HAL_PIXEL_FORMAT_YCBCR_420_888,
            1, CAM_BUFFER_USAGE, &handles[i], &stride, tag);
        if (arc != 0 || !handles[i]) {
            fprintf(stderr, "headless-camera-worker: Gralloc allocate[%d] failed rc=%d\n", i, arc);
            _exit(21);
        }
    }

    /* Seed all allocated buffer indices into the synchronized free-buffer queue. */
    for (uint8_t i = 0; i < NUM_BUFFERS; i++) {
        return_buffer_token(i);
    }

    void *initial_meta = NULL;
    rc = default_req(sess, 1 /* PREVIEW */, &initial_meta);
    if (rc != 0 || !initial_meta) {
        fprintf(stderr, "headless-camera-worker: ConstructDefaultRequestSettings failed rc=%d\n", rc);
        _exit(22);
    }

    fprintf(stderr, "headless-camera-worker: streaming camera=%u %ux%u@%ufps warmup=%u frames=%llu\n",
            camera_id, g_width, g_height, fps, g_warmup, (unsigned long long)g_target_frames);
    fflush(stderr);

    const uint64_t frame_interval_ns = 1000000000ULL / (uint64_t)fps;
    uint64_t next_submit_ns = monotonic_ns();
    uint32_t frame_number = 0;

    while (!g_stop) {
        /* Wait for a free Gralloc buffer token with short poll so signals wake promptly. */
        struct pollfd_ll pfd;
        pfd.fd = g_free_pipe[0];
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, 50);
        if (pr <= 0) {
            continue;
        }
        uint8_t buf_idx = 0;
        long rr = read(g_free_pipe[0], &buf_idx, 1);
        if (rr != 1 || buf_idx >= NUM_BUFFERS) {
            continue;
        }

        /* Pace frame submissions to requested target FPS (after initial warmup). */
        if (frame_number >= g_warmup) {
            uint64_t now = monotonic_ns();
            while (!g_stop && now < next_submit_ns) {
                uint64_t rem_us = (next_submit_ns - now) / 1000ULL;
                if (rem_us > 20000ULL) {
                    rem_us = 20000ULL;
                }
                if (rem_us > 0) {
                    usleep((unsigned)rem_us);
                }
                now = monotonic_ns();
            }
            if (g_stop) {
                return_buffer_token(buf_idx);
                break;
            }
            if (now > next_submit_ns + frame_interval_ns * 4ULL) {
                next_submit_ns = now + frame_interval_ns;
            } else {
                next_submit_ns += frame_interval_ns;
            }
        } else {
            next_submit_ns = monotonic_ns() + frame_interval_ns;
        }

        frame_number++;
        stream_buf_t sb;
        memset(&sb, 0, sizeof(sb));
        sb.stream_id = 0;
        sb.buffer_id = (uint64_t)buf_idx + 1ULL;
        sb.buffer = handles[buf_idx];

        capture_req_t req;
        memset(&req, 0, sizeof(req));
        req.frame_number = frame_number;
        req.settings = (frame_number == 1) ? initial_meta : NULL;
        req.output_buffers.begin = &sb;
        req.output_buffers.end = &sb + 1;
        req.output_buffers.cap = &sb + 1;
        req.max_load_factor = 1.0f;

        cpp_vec_t rvec = { &req, &req + 1, &req + 1 };
        uint32_t num_proc = 0;
        rc = proc_req(sess, &rvec, &num_proc);
        if (rc != 0 || num_proc != 1) {
            fprintf(stderr, "headless-camera-worker: ProcessCaptureRequest(fn=%u) failed rc=%d\n",
                    frame_number, rc);
            fflush(stderr);
            return_buffer_token(buf_idx);
            break;
        }
    }

    g_stop = 1;
    if (flush_sess) {
        flush_sess(sess);
    }
    int exit_code = 0;
    if (g_fence_error) {
        exit_code = 24;
    } else if (g_target_frames > 0 && g_frames_emitted < g_target_frames) {
        exit_code = g_write_failed ? 0 : 23;
    }

    /* Wait for any active result callback to quiesce before closing descriptors. */
    int cb_quiesced = 0;
    for (int wait_it = 0; wait_it < 200; wait_it++) {
        if (__sync_fetch_and_add(&g_cb_active, 0) == 0) {
            cb_quiesced = 1;
            break;
        }
        usleep(10000);
    }
    if (!cb_quiesced) {
        fprintf(stderr, "headless-camera-worker: capture callback still active after flush timeout; exiting directly\n");
        fflush(stderr);
        _exit(exit_code);
    }
    close(g_out_fd);
    close(g_free_pipe[0]);
    close(g_free_pipe[1]);
    _exit(exit_code);
}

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
