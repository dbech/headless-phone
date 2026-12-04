/*
 * Freestanding Bionic camera capture worker for Google Pixel 6 / 6 Pro (GS101).
 *
 * Drives the phone's internal camera ISP (/dev/lwis-*) directly through the
 * phone's own read-only Google Camera HAL (/apex/com.google.pixel.camera.hal)
 * on bare-metal Debian arm64 Linux — with zero Android init, zero Zygote,
 * zero servicemanager, and zero proprietary binary redistribution.
 *
 * Supports:
 *   - Single camera streaming to stdout (fd 1): `--camera <spec>`
 *   - Multi-camera concurrent streaming to inherited pipe fds inside one
 *     CameraProvider process: `--stream <spec>:<fd>` (up to 2 concurrent
 *     streams: either two physical rear lenses such as `0.3` + `0.4` in one
 *     session, or two logical cameras such as `0` + `1` across two sessions).
 *   - Logical and physical lens inventory: `--list-cameras`
 *
 * Emits packed NV12 video frames (width * height * 3 / 2 bytes per frame).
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
#define MAX_STREAMS 2
#define MAX_SESSIONS 2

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
        const uint8_t *u8;
        const int32_t *i32;
        const float *f;
        const void *p;
    } data;
} cam_md_entry_t;

/* ------------------------------------------------------------------------- */
/* Multi-stream state & synchronized buffer rings                            */
/* ------------------------------------------------------------------------- */

typedef struct {
    uint32_t logical_id;
    uint8_t  is_physical;
    uint32_t physical_id;
    int      out_fd;
    int      free_pipe[2];
    int      session_idx;
    int32_t  hal_stream_id;
    const void *handles[NUM_BUFFERS];
    uint8_t *nv12_buf;
    volatile uint64_t frames_seen;
    volatile uint64_t frames_emitted;
    volatile int cb_lock;
} stream_ctx_t;

typedef struct {
    uint32_t logical_id;
    void *dev;
    void *sess;
    void *initial_meta;
    int stream_indices[MAX_STREAMS];
    int n_streams;
    uint32_t frame_number;
    libcxx_func_t cbs[7];
    libcxx_func_t th_cbs[2];
} session_ctx_t;

static int g_stdout_fd = 1;
static stream_ctx_t g_streams[MAX_STREAMS];
static int g_num_streams = 0;
static session_ctx_t g_sessions[MAX_SESSIONS];
static int g_num_sessions = 0;

static volatile int g_stop = 0;
static volatile int g_write_failed = 0;
static volatile int g_fence_error = 0;
static volatile int g_cb_active = 0;

static uint32_t g_width = 1280;
static uint32_t g_height = 720;
static uint32_t g_warmup = 15;
static uint64_t g_target_frames = 0; /* 0 = continuous */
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

static int all_targets_met(void) {
    if (g_target_frames == 0) {
        return 0;
    }
    for (int i = 0; i < g_num_streams; i++) {
        if (__sync_fetch_and_add(&g_streams[i].frames_emitted, 0) < g_target_frames) {
            return 0;
        }
    }
    return 1;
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

static void return_buffer_token(stream_ctx_t *sc, uint8_t idx) {
    for (;;) {
        long w = write(sc->free_pipe[1], &idx, 1);
        if (w == 1) {
            return;
        }
        if (w < 0 && *__errno() == EINTR) {
            continue;
        }
        return;
    }
}

static int take_buffer_token(stream_ctx_t *sc, uint8_t *out_idx) {
    while (!g_stop) {
        struct pollfd_ll pfd;
        pfd.fd = sc->free_pipe[0];
        pfd.events = POLLIN;
        pfd.revents = 0;
        int pr = poll(&pfd, 1, 50);
        if (pr > 0 && (pfd.revents & POLLIN)) {
            long r = read(sc->free_pipe[0], out_idx, 1);
            if (r == 1) {
                return 0;
            }
        }
    }
    return -1;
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

static int find_stream_for_callback(int sess_idx, int32_t hal_stream_id) {
    for (int i = 0; i < g_num_streams; i++) {
        if (g_streams[i].session_idx == sess_idx && g_streams[i].hal_stream_id == hal_stream_id) {
            return i;
        }
    }
    return -1;
}

static int on_capture_result(void *self, void *res_uptr_arg, void *a1, void *a2) {
    (void)a1; (void)a2;
    if (!self || !res_uptr_arg) {
        return 0;
    }
    int sess_idx = ((libcxx_func_t *)self)->slot_id;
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

    stream_buf_t *sbs = (stream_buf_t *)res->output_buffers.begin;
    for (size_t bi = 0; bi < nb; bi++) {
        int sidx = find_stream_for_callback(sess_idx, sbs[bi].stream_id);
        if (sidx < 0) {
            continue;
        }
        stream_ctx_t *sc = &g_streams[sidx];
        uint64_t bid = sbs[bi].buffer_id;
        uint64_t base_id = (uint64_t)sidx * (uint64_t)NUM_BUFFERS + 1ULL;
        int valid_idx = (bid >= base_id && bid < base_id + (uint64_t)NUM_BUFFERS);
        uint8_t buf_idx = valid_idx ? (uint8_t)(bid - base_id) : 0;

        if (wait_release_fence(sbs[bi].release_fence) != 0) {
            /* Never read or recycle a buffer whose DMA release fence failed to signal. */
            if (!g_stop) {
                fprintf(stderr, "headless-camera-worker: DMA release fence timeout/error on stream %d buffer %llu\n",
                        sidx, (unsigned long long)bid);
                fflush(stderr);
                g_fence_error = 1;
                g_stop = 1;
            }
            continue;
        }

        if (sbs[bi].status == 0 && sbs[bi].buffer && !g_stop && g_mapper && g_lock_ycbcr && sc->nv12_buf) {
            uint64_t seen = __sync_add_and_fetch(&sc->frames_seen, 1);
            if (seen > (uint64_t)g_warmup) {
                while (__sync_lock_test_and_set(&sc->cb_lock, 1)) {
                    __asm__ volatile("yield" ::: "memory");
                }
                if (g_stop || (g_target_frames > 0 && sc->frames_emitted >= g_target_frames)) {
                    __sync_lock_release(&sc->cb_lock);
                    if (valid_idx && !g_stop) {
                        return_buffer_token(sc, buf_idx);
                    }
                    continue;
                }
                rect_t r = { 0, 0, (int32_t)g_width, (int32_t)g_height };
                android_ycbcr_t yuv;
                memset(&yuv, 0, sizeof(yuv));
                int lrc = g_lock_ycbcr(g_mapper, sbs[bi].buffer, 0x3, &r, &yuv);
                int copied = 0;
                int recycle_ok = 1;
                if (lrc == 0 && yuv.y && yuv.cb && yuv.cr) {
                    const uint8_t *yp = (const uint8_t *)yuv.y;
                    uint8_t *dst_y = sc->nv12_buf;
                    for (uint32_t row = 0; row < g_height; row++) {
                        memcpy(dst_y + (size_t)row * g_width, yp + (size_t)row * yuv.ystride, g_width);
                    }
                    uint8_t *dst_uv = sc->nv12_buf + (size_t)g_width * g_height;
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
                    int urc = g_unlock(g_mapper, sbs[bi].buffer, &fence);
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
                            fprintf(stderr, "headless-camera-worker: unlock fence error on stream %d buffer %llu\n",
                                    sidx, (unsigned long long)bid);
                            fflush(stderr);
                            g_fence_error = 1;
                            g_stop = 1;
                        }
                    }
                }

                /* Release Gralloc buffer only after unlock fence completed cleanly. */
                if (valid_idx && recycle_ok && !g_stop) {
                    return_buffer_token(sc, buf_idx);
                }
                valid_idx = 0;

                if (copied && recycle_ok && !g_stop) {
                    if (write_all_cancellable(sc->out_fd, sc->nv12_buf, g_nv12_size) != 0) {
                        g_write_failed = 1;
                        g_stop = 1;
                    } else {
                        __sync_add_and_fetch(&sc->frames_emitted, 1);
                        if (all_targets_met()) {
                            g_stop = 1;
                        }
                    }
                }
                __sync_lock_release(&sc->cb_lock);
            }
        }

        if (valid_idx && !g_fence_error && !g_stop) {
            return_buffer_token(sc, buf_idx);
        }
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
/* Argument parsing & metadata JSON helpers                                  */
/* ------------------------------------------------------------------------- */

static int parse_u32_range(const char *s, const char *end, uint32_t *out) {
    if (!s || s >= end) {
        return -1;
    }
    uint64_t v = 0;
    for (const char *p = s; p < end; p++) {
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

static int parse_u32(const char *s, uint32_t *out) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    return parse_u32_range(s, s + strlen(s), out);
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

/* Parse `<logical>` or `<logical>.<physical>` camera spec. */
static int parse_cam_spec(
    const char *s,
    const char *end,
    uint32_t *out_logical,
    uint8_t *out_is_phys,
    uint32_t *out_phys) {
    if (!s || s >= end) {
        return -1;
    }
    const char *dot = NULL;
    for (const char *p = s; p < end; p++) {
        if (*p == '.') {
            if (dot != NULL) {
                return -1;
            }
            dot = p;
        }
    }
    if (!dot) {
        if (parse_u32_range(s, end, out_logical) != 0) {
            return -1;
        }
        *out_is_phys = 0;
        *out_phys = 0;
        return 0;
    }
    if (parse_u32_range(s, dot, out_logical) != 0 ||
        parse_u32_range(dot + 1, end, out_phys) != 0) {
        return -1;
    }
    *out_is_phys = 1;
    return 0;
}

/* Parse `<spec>:<fd>` for --stream. */
static int parse_stream_arg(
    const char *s,
    uint32_t *out_logical,
    uint8_t *out_is_phys,
    uint32_t *out_phys,
    int *out_fd) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    const char *colon = NULL;
    for (const char *p = s; *p; p++) {
        if (*p == ':') {
            if (colon != NULL) {
                return -1;
            }
            colon = p;
        }
    }
    if (!colon) {
        return -1;
    }
    if (parse_cam_spec(s, colon, out_logical, out_is_phys, out_phys) != 0) {
        return -1;
    }
    uint32_t fd_u32 = 0;
    if (parse_u32(colon + 1, &fd_u32) != 0 || fd_u32 < 3 || fd_u32 > 1048576U) {
        return -1;
    }
    *out_fd = (int)fd_u32;
    return 0;
}

static const char *facing_str(uint8_t f) {
    if (f == 0) return "front";
    if (f == 1) return "back";
    if (f == 2) return "external";
    return "unknown";
}

static void emit_camera_meta_fields(
    int out_fd,
    const void *raw,
    size_t (*cnt_md)(const void *),
    int (*get_md)(const void *, size_t, cam_md_entry_t *),
    const char *(*name_md)(uint32_t),
    uint32_t *out_phys_ids,
    int *out_n_phys,
    int max_phys) {
    const char *facing = "unknown";
    float focal = 0.0f;
    int has_focal = 0;
    int32_t arr_w = 0, arr_h = 0;
    int has_arr = 0;
    int has_yuv = 0;
    cam_md_entry_t yuv_ent;
    memset(&yuv_ent, 0, sizeof(yuv_ent));

    if (out_n_phys) {
        *out_n_phys = 0;
    }

    if (raw && cnt_md && get_md && name_md) {
        size_t ne = cnt_md(raw);
        for (size_t i = 0; i < ne; i++) {
            cam_md_entry_t e;
            memset(&e, 0, sizeof(e));
            if (get_md(raw, i, &e) != 0) {
                continue;
            }
            const char *tn = name_md(e.tag);
            if (!tn) {
                continue;
            }
            if (strcmp(tn, "facing") == 0 && e.count >= 1) {
                facing = facing_str(e.data.u8[0]);
            } else if (strcmp(tn, "availableFocalLengths") == 0 && e.count >= 1) {
                focal = e.data.f[0];
                has_focal = 1;
            } else if (strcmp(tn, "activeArraySize") == 0 && e.count >= 4) {
                arr_w = e.data.i32[2] - e.data.i32[0];
                arr_h = e.data.i32[3] - e.data.i32[1];
                has_arr = 1;
            } else if (strcmp(tn, "availableStreamConfigurations") == 0) {
                yuv_ent = e;
                has_yuv = 1;
            } else if (strcmp(tn, "physicalIds") == 0 && out_phys_ids && out_n_phys) {
                size_t pos = 0;
                while (pos < e.count && *out_n_phys < max_phys) {
                    const char *ps = (const char *)(e.data.u8 + pos);
                    uint32_t pid_val = 0;
                    if (*ps && parse_u32(ps, &pid_val) == 0) {
                        out_phys_ids[(*out_n_phys)++] = pid_val;
                    }
                    pos += strlen(ps) + 1;
                }
            }
        }
    }

    dprintf(out_fd, "\"facing\":\"%s\"", facing);
    if (has_focal) {
        dprintf(out_fd, ",\"focal_length_mm\":%.2f", (double)focal);
    } else {
        dprintf(out_fd, ",\"focal_length_mm\":null");
    }
    if (has_arr) {
        dprintf(out_fd, ",\"active_array\":[%d,%d]", arr_w, arr_h);
    } else {
        dprintf(out_fd, ",\"active_array\":null");
    }
    dprintf(out_fd, ",\"yuv_sizes\":[");
    if (has_yuv) {
        int first = 1;
        for (size_t k = 0; k + 3 < yuv_ent.count; k += 4) {
            if (yuv_ent.data.i32[k] == HAL_PIXEL_FORMAT_YCBCR_420_888 &&
                yuv_ent.data.i32[k + 3] == 0) {
                if (!first) dprintf(out_fd, ",");
                first = 0;
                dprintf(out_fd, "[%d,%d]", yuv_ent.data.i32[k + 1], yuv_ent.data.i32[k + 2]);
            }
        }
    }
    dprintf(out_fd, "]");
}

/* ------------------------------------------------------------------------- */
/* Entry point                                                               */
/* ------------------------------------------------------------------------- */

int main(int argc, char **argv) {
    uint32_t single_logical = 0;
    uint8_t single_is_phys = 0;
    uint32_t single_phys = 0;
    int has_camera_arg = 0;
    int has_stream_arg = 0;
    uint32_t fps = 15;
    int list_cameras = 0;
    int verbose = 0;

    memset(g_streams, 0, sizeof(g_streams));
    memset(g_sessions, 0, sizeof(g_sessions));
    for (int i = 0; i < MAX_STREAMS; i++) {
        g_streams[i].out_fd = -1;
        g_streams[i].free_pipe[0] = -1;
        g_streams[i].free_pipe[1] = -1;
        g_streams[i].session_idx = -1;
    }

    /* Preserve real stdout for binary NV12 / JSON and route HAL chatter to stderr. */
    g_stdout_fd = dup(1);
    if (g_stdout_fd < 0) {
        return 1;
    }
    fcntl(g_stdout_fd, F_SETFD, FD_CLOEXEC);
    dup2(2, 1);

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--list-cameras") == 0) {
            list_cameras = 1;
        } else if (strcmp(argv[i], "--verbose") == 0) {
            verbose = 1;
        } else if (strcmp(argv[i], "--camera") == 0 && i + 1 < argc) {
            const char *arg = argv[++i];
            if (parse_cam_spec(arg, arg + strlen(arg), &single_logical, &single_is_phys, &single_phys) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --camera spec '%s' (expected N or N.P)\n", arg);
                return 2;
            }
            has_camera_arg = 1;
        } else if (strcmp(argv[i], "--stream") == 0 && i + 1 < argc) {
            const char *arg = argv[++i];
            if (g_num_streams >= MAX_STREAMS) {
                fprintf(stderr, "headless-camera-worker: at most %d concurrent streams supported on GS101 ISP\n", MAX_STREAMS);
                return 2;
            }
            stream_ctx_t *sc = &g_streams[g_num_streams];
            if (parse_stream_arg(arg, &sc->logical_id, &sc->is_physical, &sc->physical_id, &sc->out_fd) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --stream spec '%s' (expected N:FD or N.P:FD with FD>=3)\n", arg);
                return 2;
            }
            g_num_streams++;
            has_stream_arg = 1;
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

    if (has_camera_arg && has_stream_arg) {
        fprintf(stderr, "headless-camera-worker: cannot combine --camera with --stream\n");
        return 2;
    }

    if (!list_cameras && !has_stream_arg) {
        g_streams[0].logical_id = single_logical;
        g_streams[0].is_physical = single_is_phys;
        g_streams[0].physical_id = single_phys;
        g_streams[0].out_fd = g_stdout_fd;
        g_num_streams = 1;
    }

    if (!list_cameras) {
        if (g_width < 160 || g_width > 4096 || (g_width & 1U) != 0 ||
            g_height < 120 || g_height > 3072 || (g_height & 1U) != 0) {
            fprintf(stderr, "headless-camera-worker: dimensions must be even and within 160x120..4096x3072\n");
            return 2;
        }
        /* Validate stream fds and concurrent topology constraints before touching HAL/ISP. */
        for (int i = 0; i < g_num_streams; i++) {
            if (has_stream_arg && g_streams[i].out_fd == g_stdout_fd) {
                fprintf(stderr, "headless-camera-worker: output fd %d is not an inherited stream fd\n", g_streams[i].out_fd);
                return 2;
            }
            if (fcntl(g_streams[i].out_fd, F_GETFL, 0) < 0) {
                fprintf(stderr, "headless-camera-worker: output fd %d is not open\n", g_streams[i].out_fd);
                return 2;
            }
            for (int j = i + 1; j < g_num_streams; j++) {
                if (g_streams[i].out_fd == g_streams[j].out_fd) {
                    fprintf(stderr, "headless-camera-worker: duplicate output fd %d\n", g_streams[i].out_fd);
                    return 2;
                }
                if (g_streams[i].logical_id == g_streams[j].logical_id &&
                    g_streams[i].is_physical == g_streams[j].is_physical &&
                    g_streams[i].physical_id == g_streams[j].physical_id) {
                    fprintf(stderr, "headless-camera-worker: duplicate camera spec in --stream\n");
                    return 2;
                }
                if (g_streams[i].logical_id == g_streams[j].logical_id) {
                    if (!g_streams[i].is_physical || !g_streams[j].is_physical) {
                        fprintf(stderr, "headless-camera-worker: streaming two lenses from logical camera %u requires physical IDs (e.g. %u.3 and %u.4)\n",
                                g_streams[i].logical_id, g_streams[i].logical_id, g_streams[i].logical_id);
                        return 2;
                    }
                } else if (g_streams[i].is_physical || g_streams[j].is_physical) {
                    fprintf(stderr, "headless-camera-worker: concurrent streams across different logical cameras (%u and %u) require logical IDs without physical sub-IDs\n",
                            g_streams[i].logical_id, g_streams[j].logical_id);
                    return 2;
                }
            }
        }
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
    int (*get_pchars)(void *, uint32_t, void **) = (int (*)(void *, uint32_t, void **))dlsym(
        hg,
        "_ZN7android17google_camera_hal12CameraDevice32GetPhysicalCameraCharacteristicsEjPNSt3__110unique_ptrINS0_17HalCameraMetadataENS2_14default_deleteIS4_EEEE");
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
        size_t (*cnt_md)(const void *) =
            hcm ? (size_t (*)(const void *))dlsym(hcm, "get_camera_metadata_entry_count") : NULL;
        int (*get_md)(const void *, size_t, cam_md_entry_t *) =
            hcm ? (int (*)(const void *, size_t, cam_md_entry_t *))dlsym(hcm, "get_camera_metadata_ro_entry") : NULL;
        const char *(*name_md)(uint32_t) =
            hcm ? (const char *(*)(uint32_t))dlsym(hcm, "get_camera_metadata_tag_name") : NULL;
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
        dprintf(g_stdout_fd, "{\"cameras\":[");
        for (size_t i = 0; i < n_ids; i++) {
            if (i > 0) dprintf(g_stdout_fd, ",");
            dprintf(g_stdout_fd, "{\"id\":%u,\"spec\":\"%u\",", ids[i], ids[i]);
            void *dev = NULL;
            uint32_t phys_ids[8];
            int n_phys = 0;
            const void *raw = NULL;
            if (create_dev(prov, ids[i], &dev) == 0 && dev && get_chars && get_raw) {
                void *cmeta = NULL;
                if (get_chars(dev, &cmeta) == 0 && cmeta) {
                    raw = get_raw(cmeta);
                }
            }
            emit_camera_meta_fields(g_stdout_fd, raw, cnt_md, get_md, name_md, phys_ids, &n_phys, 8);
            dprintf(g_stdout_fd, ",\"physical_cameras\":[");
            if (dev && get_pchars && get_raw && n_phys > 0) {
                int emitted_phys = 0;
                for (int p = 0; p < n_phys; p++) {
                    void *pmeta = NULL;
                    if (get_pchars(dev, phys_ids[p], &pmeta) != 0 || !pmeta) {
                        continue;
                    }
                    const void *praw = get_raw(pmeta);
                    if (!praw) {
                        continue;
                    }
                    if (emitted_phys > 0) dprintf(g_stdout_fd, ",");
                    emitted_phys++;
                    dprintf(g_stdout_fd, "{\"id\":%u,\"spec\":\"%u.%u\",", phys_ids[p], ids[i], phys_ids[p]);
                    emit_camera_meta_fields(g_stdout_fd, praw, cnt_md, get_md, name_md, NULL, NULL, 0);
                    dprintf(g_stdout_fd, "}");
                }
            }
            dprintf(g_stdout_fd, "]}");
        }
        dprintf(g_stdout_fd, "]}\n");
        close(g_stdout_fd);
        _exit(0);
    }

    /* Configure output descriptors as non-blocking and allocate per-stream NV12 + token rings. */
    g_nv12_size = (size_t)g_width * (size_t)g_height * 3 / 2;
    for (int i = 0; i < g_num_streams; i++) {
        stream_ctx_t *sc = &g_streams[i];
        int out_fl = fcntl(sc->out_fd, F_GETFL, 0);
        if (out_fl >= 0) {
            fcntl(sc->out_fd, F_SETFL, out_fl | O_NONBLOCK);
        }
        sc->nv12_buf = (uint8_t *)malloc(g_nv12_size);
        if (!sc->nv12_buf) {
            fprintf(stderr, "headless-camera-worker: failed to allocate NV12 staging buffer\n");
            _exit(15);
        }
        if (pipe(sc->free_pipe) != 0) {
            fprintf(stderr, "headless-camera-worker: pipe() failed\n");
            _exit(16);
        }
    }

    /* Group streams by logical camera ID into 1 or 2 CameraDeviceSessions. */
    for (int i = 0; i < g_num_streams; i++) {
        int found = -1;
        for (int s = 0; s < g_num_sessions; s++) {
            if (g_sessions[s].logical_id == g_streams[i].logical_id) {
                found = s;
                break;
            }
        }
        if (found < 0) {
            found = g_num_sessions++;
            g_sessions[found].logical_id = g_streams[i].logical_id;
            g_sessions[found].n_streams = 0;
        }
        session_ctx_t *sess_ctx = &g_sessions[found];
        g_streams[i].session_idx = found;
        g_streams[i].hal_stream_id = sess_ctx->n_streams;
        sess_ctx->stream_indices[sess_ctx->n_streams++] = i;
    }

    /* Open devices, create sessions, bind callbacks, and configure streams. */
    for (int s = 0; s < g_num_sessions; s++) {
        session_ctx_t *sctx = &g_sessions[s];
        int rc = create_dev(prov, sctx->logical_id, &sctx->dev);
        if (rc != 0 || !sctx->dev) {
            fprintf(stderr, "headless-camera-worker: CreateCameraDevice(%u) failed rc=%d\n",
                    sctx->logical_id, rc);
            _exit(17);
        }
        rc = create_sess(sctx->dev, &sctx->sess);
        if (rc != 0 || !sctx->sess) {
            fprintf(stderr, "headless-camera-worker: CreateCameraDeviceSession(%u) failed rc=%d\n",
                    sctx->logical_id, rc);
            _exit(18);
        }

        for (int k = 0; k < 7; k++) {
            sctx->cbs[k].vptr = (k == 0) ? &g_res_vt : &g_noop_vt;
            sctx->cbs[k].slot_id = s;
            sctx->cbs[k].f_ptr = &sctx->cbs[k];
        }
        for (int k = 0; k < 2; k++) {
            sctx->th_cbs[k].vptr = &g_noop_vt;
            sctx->th_cbs[k].slot_id = 100 + s * 10 + k;
            sctx->th_cbs[k].f_ptr = &sctx->th_cbs[k];
        }
        set_cb(sctx->sess, sctx->cbs, sctx->th_cbs);

        hal_stream_req_t st_reqs[MAX_STREAMS];
        memset(st_reqs, 0, sizeof(st_reqs));
        for (int j = 0; j < sctx->n_streams; j++) {
            stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
            st_reqs[j].id = sc->hal_stream_id;
            st_reqs[j].stream_type = 0;
            st_reqs[j].width = g_width;
            st_reqs[j].height = g_height;
            st_reqs[j].format = HAL_PIXEL_FORMAT_YCBCR_420_888;
            st_reqs[j].usage = CAM_BUFFER_USAGE;
            st_reqs[j].is_physical = sc->is_physical;
            st_reqs[j].physical_camera_id = sc->physical_id;
            st_reqs[j].group_id = -1;
            st_reqs[j].used_in_max_res = 0;
            st_reqs[j].used_in_default_res = 1;
            st_reqs[j].dynamic_profile = 1;
            st_reqs[j].use_case = 0;
            st_reqs[j].color_space = 0;
        }

        hal_stream_cfg_t cfg;
        memset(&cfg, 0, sizeof(cfg));
        cfg.streams.begin = st_reqs;
        cfg.streams.end = st_reqs + sctx->n_streams;
        cfg.streams.cap = st_reqs + sctx->n_streams;
        cfg.stream_config_counter = 1;

        uint8_t cfg_ret[512];
        memset(cfg_ret, 0, sizeof(cfg_ret));
        rc = cfg_streams(sctx->sess, &cfg, 0, cfg_ret);
        if (rc != 0) {
            fprintf(stderr, "headless-camera-worker: ConfigureStreams(cam=%u, n=%d, %ux%u) failed rc=%d\n",
                    sctx->logical_id, sctx->n_streams, g_width, g_height, rc);
            _exit(19);
        }

        rc = default_req(sctx->sess, 1 /* PREVIEW */, &sctx->initial_meta);
        if (rc != 0 || !sctx->initial_meta) {
            fprintf(stderr, "headless-camera-worker: ConstructDefaultRequestSettings(cam=%u) failed rc=%d\n",
                    sctx->logical_id, rc);
            _exit(22);
        }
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

    uint32_t stride = 0;
    for (int i = 0; i < g_num_streams; i++) {
        stream_ctx_t *sc = &g_streams[i];
        for (int b = 0; b < NUM_BUFFERS; b++) {
            cpp_string_t tag;
            memset(&tag, 0, sizeof(tag));
            int arc = alloc_buf(
                allocator, g_width, g_height, HAL_PIXEL_FORMAT_YCBCR_420_888,
                1, CAM_BUFFER_USAGE, &sc->handles[b], &stride, tag);
            if (arc != 0 || !sc->handles[b]) {
                fprintf(stderr, "headless-camera-worker: Gralloc allocate(%d,%d) failed rc=%d\n", i, b, arc);
                _exit(21);
            }
            if (b < MAX_IN_FLIGHT) {
                return_buffer_token(sc, (uint8_t)b);
            }
        }
    }

    fprintf(stderr, "headless-camera-worker: streaming %d stream(s) across %d session(s) %ux%u@%ufps warmup=%u frames=%llu:",
            g_num_streams, g_num_sessions, g_width, g_height, fps, g_warmup, (unsigned long long)g_target_frames);
    for (int i = 0; i < g_num_streams; i++) {
        if (g_streams[i].is_physical) {
            fprintf(stderr, " %u.%u->fd%d", g_streams[i].logical_id, g_streams[i].physical_id, g_streams[i].out_fd);
        } else {
            fprintf(stderr, " %u->fd%d", g_streams[i].logical_id, g_streams[i].out_fd);
        }
    }
    fprintf(stderr, "\n");
    fflush(stderr);

    const uint64_t frame_interval_ns = 1000000000ULL / (uint64_t)fps;
    uint64_t next_submit_ns = monotonic_ns();
    uint64_t tick_count = 0;

    while (!g_stop) {
        if (tick_count >= g_warmup) {
            uint64_t now = monotonic_ns();
            while (!g_stop && now < next_submit_ns) {
                uint64_t rem_us = (next_submit_ns - now) / 1000ULL;
                if (rem_us > 20000ULL) {
                    rem_us = 20000ULL;
                }
                usleep((unsigned)rem_us);
                now = monotonic_ns();
            }
            if (g_stop) {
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

        int submit_failed = 0;
        for (int s = 0; s < g_num_sessions && !g_stop; s++) {
            session_ctx_t *sctx = &g_sessions[s];
            uint8_t buf_idxs[MAX_STREAMS];
            int acquired = 0;
            for (int j = 0; j < sctx->n_streams; j++) {
                stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                if (take_buffer_token(sc, &buf_idxs[j]) != 0) {
                    for (int r = 0; r < acquired; r++) {
                        return_buffer_token(&g_streams[sctx->stream_indices[r]], buf_idxs[r]);
                    }
                    acquired = -1;
                    break;
                }
                acquired++;
            }
            if (acquired < 0 || g_stop) {
                if (acquired > 0) {
                    for (int r = 0; r < acquired; r++) {
                        return_buffer_token(&g_streams[sctx->stream_indices[r]], buf_idxs[r]);
                    }
                }
                break;
            }

            sctx->frame_number++;
            stream_buf_t sbs[MAX_STREAMS];
            memset(sbs, 0, sizeof(sbs));
            for (int j = 0; j < sctx->n_streams; j++) {
                int sidx = sctx->stream_indices[j];
                stream_ctx_t *sc = &g_streams[sidx];
                sbs[j].stream_id = sc->hal_stream_id;
                sbs[j].buffer_id = (uint64_t)sidx * (uint64_t)NUM_BUFFERS + (uint64_t)buf_idxs[j] + 1ULL;
                sbs[j].buffer = sc->handles[buf_idxs[j]];
            }

            capture_req_t req;
            memset(&req, 0, sizeof(req));
            req.frame_number = sctx->frame_number;
            req.settings = (sctx->frame_number == 1) ? sctx->initial_meta : NULL;
            req.output_buffers.begin = sbs;
            req.output_buffers.end = sbs + sctx->n_streams;
            req.output_buffers.cap = sbs + sctx->n_streams;
            req.max_load_factor = 1.0f;

            cpp_vec_t rvec = { &req, &req + 1, &req + 1 };
            uint32_t num_proc = 0;
            int rc = proc_req(sctx->sess, &rvec, &num_proc);
            if (rc != 0 || num_proc != 1) {
                fprintf(stderr, "headless-camera-worker: ProcessCaptureRequest(cam=%u, fn=%u) failed rc=%d\n",
                        sctx->logical_id, sctx->frame_number, rc);
                fflush(stderr);
                for (int j = 0; j < sctx->n_streams; j++) {
                    return_buffer_token(&g_streams[sctx->stream_indices[j]], buf_idxs[j]);
                }
                submit_failed = 1;
                break;
            }
        }
        if (submit_failed) {
            break;
        }
        tick_count++;
    }

    g_stop = 1;
    if (flush_sess) {
        for (int s = 0; s < g_num_sessions; s++) {
            if (g_sessions[s].sess) {
                flush_sess(g_sessions[s].sess);
            }
        }
    }

    int exit_code = 0;
    if (g_fence_error) {
        exit_code = 24;
    } else if (g_target_frames > 0 && !all_targets_met()) {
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
    for (int i = 0; i < g_num_streams; i++) {
        if (g_streams[i].out_fd >= 0) {
            close(g_streams[i].out_fd);
        }
        if (g_streams[i].free_pipe[0] >= 0) {
            close(g_streams[i].free_pipe[0]);
        }
        if (g_streams[i].free_pipe[1] >= 0) {
            close(g_streams[i].free_pipe[1]);
        }
    }
    if (has_stream_arg && g_stdout_fd >= 0) {
        close(g_stdout_fd);
    }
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
