/*
 * Freestanding Bionic camera capture worker for Google Pixel (GS101 & Tensor G5).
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
#define F_DUPFD_CLOEXEC 1030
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
extern int pthread_create(unsigned long *thread, const void *attr, void *(*start_routine)(void *), void *arg);
extern int pthread_join(unsigned long thread, void **retval);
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

typedef struct {
    const char *lead;
    const char *follower;
} multicam_roles_t;

static const multicam_roles_t g_multicam_role_pairs[] = {
    { "Wide", "Tele" },
    { "Tele", "Wide" },
    { "Wide", "Ultrawide" },
    { "Ultrawide", "Wide" },
    { "Tele", "Ultrawide" },
    { "Ultrawide", "Tele" },
};
static const multicam_roles_t *g_multicam_roles = NULL;

static const multicam_roles_t *find_multicam_role_pair(
    const char *lead,
    const char *follower) {
    if (!lead || !follower) {
        return NULL;
    }
    for (size_t i = 0; i < sizeof(g_multicam_role_pairs) / sizeof(g_multicam_role_pairs[0]); i++) {
        if (strcmp(g_multicam_role_pairs[i].lead, lead) == 0 &&
            strcmp(g_multicam_role_pairs[i].follower, follower) == 0) {
            return &g_multicam_role_pairs[i];
        }
    }
    return NULL;
}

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
    if (strcmp(name, "ro.soc.model") == 0) {
        const char *v = getenv("HEADLESS_CAMERA_SOC_MODEL");
        return (v && v[0] != '\0') ? v : NULL;
    }
    if (strcmp(name, "ro.soc.manufacturer") == 0) {
        const char *v = getenv("HEADLESS_CAMERA_SOC_MANUFACTURER");
        return (v && v[0] != '\0') ? v : NULL;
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
        strcmp(name, "vendor.camera.debug.enable_tachyon_facessd") == 0 ||
        strcmp(name, "persist.vendor.camera.segmenter.enable_dsp") == 0 ||
        strcmp(name, "persist.vendor.camera.segmenter.run_wakeup_inference") == 0 ||
        strcmp(name, "persist.vendor.camera.ghawb.segmentation_awb") == 0) {
        return "0";
    }
    /* Use direct /dev/gxp ioctl backend on Tensor G5 instead of Tachyon IPC binder daemon. */
    if (strcmp(name, "vendor.gxp.force_disable_tachyon") == 0) {
        return "true";
    }
    const multicam_roles_t *roles = __atomic_load_n(&g_multicam_roles, __ATOMIC_ACQUIRE);
    if (roles) {
        if (strcmp(name, "vendor.camera.debug.multicam.lead_cam") == 0) {
            return roles->lead;
        }
        if (strcmp(name, "vendor.camera.debug.multicam.follower_cam") == 0) {
            return roles->follower;
        }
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
/* Shared C++ ABI container types & native_handle_t                          */
/* ------------------------------------------------------------------------- */

typedef struct { void *begin; void *end; void *cap; } cpp_vec_t;
typedef struct { uint8_t bytes[24]; } cpp_string_t;

typedef struct {
    int version;
    int num_fds;
    int num_ints;
    int data[1];
} native_handle_ll_t;

/* ------------------------------------------------------------------------- */
/* In-process Gralloc5 IAllocator + no-op IPower/IPowerExt Binder shims      */
/* ------------------------------------------------------------------------- */

static void call_x8_1arg(void *fn, void *arg0, void **out_slot) {
    register void *r0 __asm__("x0") = arg0;
    register void *r8 __asm__("x8") = out_slot;
    register void *r9 __asm__("x9") = fn;
    __asm__ volatile(
        "blr %2"
        : "+r"(r0), "+r"(r8), "+r"(r9)
        :
        : "x1", "x2", "x3", "x4", "x5", "x6", "x7",
          "x10", "x11", "x12", "x13", "x14", "x15", "x16", "x17",
          "x30", "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7",
          "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15",
          "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23",
          "v24", "v25", "v26", "v27", "v28", "v29", "v30", "v31",
          "cc", "memory");
}

static void call_x8_2arg(void *fn, size_t arg0, size_t arg1, void **out_slot) {
    register size_t r0 __asm__("x0") = arg0;
    register size_t r1 __asm__("x1") = arg1;
    register void *r8 __asm__("x8") = out_slot;
    register void *r9 __asm__("x9") = fn;
    __asm__ volatile(
        "blr %3"
        : "+r"(r0), "+r"(r1), "+r"(r8), "+r"(r9)
        :
        : "x2", "x3", "x4", "x5", "x6", "x7",
          "x10", "x11", "x12", "x13", "x14", "x15", "x16", "x17",
          "x30", "v0", "v1", "v2", "v3", "v4", "v5", "v6", "v7",
          "v8", "v9", "v10", "v11", "v12", "v13", "v14", "v15",
          "v16", "v17", "v18", "v19", "v20", "v21", "v22", "v23",
          "v24", "v25", "v26", "v27", "v28", "v29", "v30", "v31",
          "cc", "memory");
}

/* Tensor G5 (rango) AIMapper / mapper.pixel.so in-process BnAllocator ABI structs */
typedef struct {
    cpp_string_t name;            /* +0x00 (24 bytes) */
    int64_t value;                /* +0x18 (8 bytes) */
} aidl_ext_opt_t;

typedef struct {
    char name[128];               /* +0x00 */
    int32_t width;                /* +0x80 */
    int32_t height;               /* +0x84 */
    int32_t layer_count;          /* +0x88 */
    int32_t format;               /* +0x8C */
    int64_t usage;                /* +0x90 */
    int64_t reserved_size;        /* +0x98 */
    cpp_vec_t additional_options; /* +0xA0 */
} aidl_buf_desc_info_t;

typedef struct {
    char name[128];               /* +0x00 */
    uint32_t _pad0;               /* +0x80 */
    uint32_t width;               /* +0x84 */
    uint32_t height;              /* +0x88 */
    uint32_t layer_count;         /* +0x8C */
    uint32_t format;              /* +0x90 */
    uint32_t _pad1;               /* +0x94 */
    int64_t compression;          /* +0x98 */
    uint64_t usage;               /* +0xA0 */
    uint64_t reserved_size;       /* +0xA8 */
} pixel_gralloc_desc_t;

typedef struct {
    cpp_vec_t fds;                /* +0x00: std::vector<ndk::ScopedFileDescriptor> */
    cpp_vec_t ints;               /* +0x18: std::vector<int32_t> */
} aidl_native_handle_t;

typedef struct {
    int32_t stride;               /* +0x00 */
    uint32_t _pad0;               /* +0x04 */
    cpp_vec_t buffers;            /* +0x08: std::vector<aidl_native_handle_t> */
} aidl_alloc_result_t;

_Static_assert(sizeof(aidl_ext_opt_t) == 32, "aidl_ext_opt_t ABI size mismatch");
_Static_assert(sizeof(aidl_buf_desc_info_t) == 0xB8, "aidl_buf_desc_info_t ABI size mismatch");
_Static_assert(offsetof(aidl_buf_desc_info_t, width) == 0x80, "aidl_buf_desc_info_t.width offset mismatch");
_Static_assert(offsetof(aidl_buf_desc_info_t, usage) == 0x90, "aidl_buf_desc_info_t.usage offset mismatch");
_Static_assert(offsetof(aidl_buf_desc_info_t, additional_options) == 0xA0, "aidl_buf_desc_info_t.additional_options offset mismatch");
_Static_assert(sizeof(pixel_gralloc_desc_t) == 0xB0, "pixel_gralloc_desc_t ABI size mismatch");
_Static_assert(offsetof(pixel_gralloc_desc_t, width) == 0x84, "pixel_gralloc_desc_t.width offset mismatch");
_Static_assert(offsetof(pixel_gralloc_desc_t, format) == 0x90, "pixel_gralloc_desc_t.format offset mismatch");
_Static_assert(offsetof(pixel_gralloc_desc_t, compression) == 0x98, "pixel_gralloc_desc_t.compression offset mismatch");
_Static_assert(offsetof(pixel_gralloc_desc_t, usage) == 0xA0, "pixel_gralloc_desc_t.usage offset mismatch");
_Static_assert(offsetof(pixel_gralloc_desc_t, reserved_size) == 0xA8, "pixel_gralloc_desc_t.reserved_size offset mismatch");
_Static_assert(sizeof(aidl_native_handle_t) == 0x30, "aidl_native_handle_t ABI size mismatch");
_Static_assert(sizeof(aidl_alloc_result_t) == 0x20, "aidl_alloc_result_t ABI size mismatch");

static void *g_alloc_binder = NULL;
static void *g_power_binder = NULL;
static void (*g_inc_strong)(void *) = NULL;
static int32_t (*g_parcel_w_i32)(void *, int32_t) = NULL;
static int32_t (*g_parcel_w_bool)(void *, uint8_t) = NULL;

static void *(*g_astatus_new_ok)(void) = NULL;
static void *(*g_astatus_service_err)(int32_t) = NULL;
static void *(*g_cpp_new)(size_t) = NULL;
static void (*g_cpp_delete)(void *) = NULL;
static const void *(*g_pixel_get_config)(void) = NULL;
static const void *(*g_pixel_get_logger)(void) = NULL;
static uint64_t (*g_pixel_allocate)(
    const void *, const pixel_gralloc_desc_t *, void **, uint8_t, const void *) = NULL;
static uint32_t (*g_pixel_get_stride)(const void *) = NULL;
static void *g_pixel_alloc_vtable[13];

static void *cpp_alloc_bytes(size_t sz) {
    return g_cpp_new ? g_cpp_new(sz) : malloc(sz);
}

static void cpp_free_bytes(void *p) {
    if (!p) {
        return;
    }
    if (g_cpp_delete) {
        g_cpp_delete(p);
    } else {
        free(p);
    }
}

static const char *cpp_string_data(const cpp_string_t *s, size_t *out_len) {
    if ((s->bytes[0] & 1U) == 0U) {
        if (out_len) {
            *out_len = (size_t)(s->bytes[0] >> 1);
        }
        return (const char *)(s->bytes + 1);
    }
    size_t len = 0;
    const char *ptr = NULL;
    memcpy(&len, s->bytes + 8, sizeof(len));
    memcpy(&ptr, s->bytes + 16, sizeof(ptr));
    if (out_len) {
        *out_len = len;
    }
    return ptr ? ptr : "";
}

static int bytes_eq_lit(const char *buf, size_t len, const char *lit) {
    size_t n = strlen(lit);
    if (len != n) {
        return 0;
    }
    for (size_t i = 0; i < n; i++) {
        if (buf[i] != lit[i]) {
            return 0;
        }
    }
    return 1;
}

static void free_pixel_gralloc_handle(void *h) {
    if (!h) {
        return;
    }
    native_handle_ll_t *nh = (native_handle_ll_t *)h;
    if (nh->num_fds > 0 && nh->num_fds <= 64) {
        for (int k = 0; k < nh->num_fds; k++) {
            if (nh->data[k] >= 0) {
                close(nh->data[k]);
            }
        }
    }
    cpp_free_bytes(h);
}

static void clear_aidl_native_handle(aidl_native_handle_t *nh) {
    if (!nh) {
        return;
    }
    if (nh->fds.begin) {
        int32_t *f = (int32_t *)nh->fds.begin;
        int32_t *fend = (int32_t *)nh->fds.end;
        for (; f < fend; f++) {
            if (*f >= 0) {
                close(*f);
            }
        }
        cpp_free_bytes(nh->fds.begin);
    }
    if (nh->ints.begin) {
        cpp_free_bytes(nh->ints.begin);
    }
    memset(nh, 0, sizeof(*nh));
}

static void clear_aidl_alloc_result(aidl_alloc_result_t *out) {
    if (!out) {
        return;
    }
    out->stride = 0;
    if (out->buffers.begin) {
        aidl_native_handle_t *b = (aidl_native_handle_t *)out->buffers.begin;
        aidl_native_handle_t *bend = (aidl_native_handle_t *)out->buffers.end;
        for (; b < bend; b++) {
            clear_aidl_native_handle(b);
        }
        cpp_free_bytes(out->buffers.begin);
    }
    memset(&out->buffers, 0, sizeof(out->buffers));
}

static void pixel_desc_from_info(const aidl_buf_desc_info_t *info, pixel_gralloc_desc_t *desc) {
    memset(desc, 0, sizeof(*desc));
    if (!info) {
        return;
    }
    size_t nlen = 0;
    while (nlen < 127 && info->name[nlen] != '\0') {
        nlen++;
    }
    if (nlen > 0) {
        memcpy(desc->name, info->name, nlen);
    }
    desc->name[nlen] = '\0';
    desc->width = (uint32_t)info->width;
    desc->height = (uint32_t)info->height;
    desc->layer_count = (uint32_t)info->layer_count;
    desc->format = (uint32_t)info->format;
    desc->usage = (uint64_t)info->usage;
    desc->reserved_size = (uint64_t)info->reserved_size;
    if (info->additional_options.begin &&
        info->additional_options.end > info->additional_options.begin) {
        const aidl_ext_opt_t *opt = (const aidl_ext_opt_t *)info->additional_options.begin;
        const aidl_ext_opt_t *end = (const aidl_ext_opt_t *)info->additional_options.end;
        for (; opt < end; opt++) {
            size_t olen = 0;
            const char *oname = cpp_string_data(&opt->name, &olen);
            if (bytes_eq_lit(oname, olen, "pixel.gralloc.compression")) {
                desc->compression = opt->value;
            }
        }
    }
}

static void pixel_alloc_common(
    const pixel_gralloc_desc_t *desc,
    int32_t count,
    aidl_alloc_result_t *out,
    void **out_status) {
    clear_aidl_alloc_result(out);
    if (!g_astatus_new_ok || !g_astatus_service_err) {
        if (out_status) {
            *out_status = NULL;
        }
        return;
    }
    if (!out || !desc || count < 0 || count > 1024) {
        *out_status = g_astatus_service_err(2 /* BAD_VALUE */);
        return;
    }
    if (count == 0) {
        *out_status = g_astatus_new_ok();
        return;
    }
    if (!g_pixel_get_config || !g_pixel_get_logger || !g_pixel_allocate || !g_pixel_get_stride) {
        *out_status = g_astatus_service_err(1 /* NO_RESOURCES */);
        return;
    }
    const void *cfg = g_pixel_get_config();
    const void *logger = g_pixel_get_logger();
    if (!cfg || !logger) {
        *out_status = g_astatus_service_err(1 /* NO_RESOURCES */);
        return;
    }

    void **handles = (void **)malloc((size_t)count * sizeof(void *));
    if (!handles) {
        *out_status = g_astatus_service_err(1 /* NO_RESOURCES */);
        return;
    }
    memset(handles, 0, (size_t)count * sizeof(void *));

    for (int32_t i = 0; i < count; i++) {
        void *h = NULL;
        uint64_t rc = g_pixel_allocate(cfg, desc, &h, 0 /* dry_run=false */, logger);
        if (((rc >> 32) & 1ULL) != 0ULL || !h) {
            for (int32_t k = 0; k < i; k++) {
                free_pixel_gralloc_handle(handles[k]);
            }
            free(handles);
            int32_t err = (int32_t)(rc & 0xFFFFFFFFULL);
            *out_status = g_astatus_service_err(err != 0 ? err : 1);
            return;
        }
        handles[i] = h;
    }

    void *dry_h = NULL;
    uint64_t drc = g_pixel_allocate(cfg, desc, &dry_h, 1 /* dry_run=true */, logger);
    if (((drc >> 32) & 1ULL) != 0ULL || !dry_h || ((const uint8_t *)dry_h)[20] != 1U) {
        if (dry_h) {
            free_pixel_gralloc_handle(dry_h);
        }
        for (int32_t i = 0; i < count; i++) {
            free_pixel_gralloc_handle(handles[i]);
        }
        free(handles);
        int32_t err = (int32_t)(drc & 0xFFFFFFFFULL);
        *out_status = g_astatus_service_err(err != 0 ? err : 1);
        return;
    }
    uint32_t stride = g_pixel_get_stride((const uint8_t *)dry_h + 24);
    free_pixel_gralloc_handle(dry_h);

    aidl_native_handle_t *bufs =
        (aidl_native_handle_t *)cpp_alloc_bytes((size_t)count * sizeof(aidl_native_handle_t));
    if (!bufs) {
        for (int32_t i = 0; i < count; i++) {
            free_pixel_gralloc_handle(handles[i]);
        }
        free(handles);
        *out_status = g_astatus_service_err(1 /* NO_RESOURCES */);
        return;
    }
    memset(bufs, 0, (size_t)count * sizeof(aidl_native_handle_t));

    int copy_ok = 1;
    for (int32_t i = 0; i < count; i++) {
        const native_handle_ll_t *nh = (const native_handle_ll_t *)handles[i];
        int nf = nh->num_fds;
        int ni = nh->num_ints;
        if (nf < 0 || ni < 0 || nf > 64 || ni > 16384) {
            copy_ok = 0;
            break;
        }
        if (nf > 0) {
            int32_t *fds = (int32_t *)cpp_alloc_bytes((size_t)nf * sizeof(int32_t));
            if (!fds) {
                copy_ok = 0;
                break;
            }
            for (int k = 0; k < nf; k++) {
                fds[k] = -1;
            }
            bufs[i].fds.begin = fds;
            bufs[i].fds.end = fds + nf;
            bufs[i].fds.cap = fds + nf;
            for (int k = 0; k < nf; k++) {
                int dupfd = fcntl(nh->data[k], F_DUPFD_CLOEXEC, 0);
                if (dupfd < 0) {
                    copy_ok = 0;
                    break;
                }
                fds[k] = dupfd;
            }
            if (!copy_ok) {
                break;
            }
        }
        if (ni > 0) {
            int32_t *ints = (int32_t *)cpp_alloc_bytes((size_t)ni * sizeof(int32_t));
            if (!ints) {
                copy_ok = 0;
                break;
            }
            memcpy(ints, &nh->data[nf], (size_t)ni * sizeof(int32_t));
            bufs[i].ints.begin = ints;
            bufs[i].ints.end = ints + ni;
            bufs[i].ints.cap = ints + ni;
        }
    }

    for (int32_t i = 0; i < count; i++) {
        free_pixel_gralloc_handle(handles[i]);
    }
    free(handles);

    if (!copy_ok) {
        for (int32_t i = 0; i < count; i++) {
            clear_aidl_native_handle(&bufs[i]);
        }
        cpp_free_bytes(bufs);
        *out_status = g_astatus_service_err(1 /* NO_RESOURCES */);
        return;
    }

    out->stride = (int32_t)stride;
    out->buffers.begin = bufs;
    out->buffers.end = bufs + count;
    out->buffers.cap = bufs + count;
    *out_status = g_astatus_new_ok();
}

__attribute__((used))
static void pixel_alloc_allocate_impl(
    void *self,
    const cpp_vec_t *raw_desc,
    int32_t count,
    aidl_alloc_result_t *out,
    void **out_status) {
    (void)self;
    if (!raw_desc || !raw_desc->begin ||
        (size_t)((const uint8_t *)raw_desc->end - (const uint8_t *)raw_desc->begin) !=
            sizeof(pixel_gralloc_desc_t)) {
        clear_aidl_alloc_result(out);
        *out_status = g_astatus_service_err ? g_astatus_service_err(0 /* BAD_DESCRIPTOR */) : NULL;
        return;
    }
    pixel_gralloc_desc_t desc;
    memcpy(&desc, raw_desc->begin, sizeof(desc));
    pixel_alloc_common(&desc, count, out, out_status);
}

__attribute__((used))
static void pixel_alloc_allocate2_impl(
    void *self,
    const aidl_buf_desc_info_t *info,
    int32_t count,
    aidl_alloc_result_t *out,
    void **out_status) {
    (void)self;
    if (!info) {
        clear_aidl_alloc_result(out);
        *out_status = g_astatus_service_err ? g_astatus_service_err(0 /* BAD_DESCRIPTOR */) : NULL;
        return;
    }
    pixel_gralloc_desc_t desc;
    pixel_desc_from_info(info, &desc);
    pixel_alloc_common(&desc, count, out, out_status);
}

__attribute__((used))
static void pixel_alloc_is_supported_impl(
    void *self,
    const aidl_buf_desc_info_t *info,
    uint8_t *out_supported,
    void **out_status) {
    (void)self;
    uint8_t supported = 0;
    if (info && g_pixel_get_config && g_pixel_get_logger && g_pixel_allocate) {
        const void *cfg = g_pixel_get_config();
        const void *logger = g_pixel_get_logger();
        if (cfg && logger) {
            pixel_gralloc_desc_t desc;
            pixel_desc_from_info(info, &desc);
            void *dry_h = NULL;
            uint64_t rc = g_pixel_allocate(cfg, &desc, &dry_h, 1 /* dry_run=true */, logger);
            if (((rc >> 32) & 1ULL) == 0ULL) {
                supported = 1;
            }
            if (dry_h) {
                free_pixel_gralloc_handle(dry_h);
            }
        }
    }
    if (out_supported) {
        *out_supported = supported;
    }
    *out_status = g_astatus_new_ok ? g_astatus_new_ok() : NULL;
}

__attribute__((used))
static void pixel_alloc_get_mapper_suffix_impl(
    void *self,
    cpp_string_t *out_str,
    void **out_status) {
    (void)self;
    if (out_str) {
        if ((out_str->bytes[0] & 1U) == 0U) {
            out_str->bytes[0] = (uint8_t)(5U << 1);
            memcpy(out_str->bytes + 1, "pixel", 6);
        } else {
            size_t cap = 0;
            char *ptr = NULL;
            memcpy(&cap, out_str->bytes, sizeof(cap));
            cap &= ~1ULL;
            memcpy(&ptr, out_str->bytes + 16, sizeof(ptr));
            if (ptr && cap >= 6) {
                size_t len = 5;
                memcpy(out_str->bytes + 8, &len, sizeof(len));
                memcpy(ptr, "pixel", 6);
            }
        }
    }
    *out_status = g_astatus_new_ok ? g_astatus_new_ok() : NULL;
}

__attribute__((visibility("hidden"))) extern void pixel_alloc_allocate_thunk(void);
__attribute__((visibility("hidden"))) extern void pixel_alloc_allocate2_thunk(void);
__attribute__((visibility("hidden"))) extern void pixel_alloc_is_supported_thunk(void);
__attribute__((visibility("hidden"))) extern void pixel_alloc_get_mapper_suffix_thunk(void);

/* AAPCS64 indirect-result (x8) trampolines for ndk::ScopedAStatus virtual returns */
__asm__(
    ".text\n"
    ".p2align 2\n"
    ".globl pixel_alloc_allocate_thunk\n"
    ".hidden pixel_alloc_allocate_thunk\n"
    ".type pixel_alloc_allocate_thunk, %function\n"
    "pixel_alloc_allocate_thunk:\n"
    "  hint #34\n"
    "  mov x4, x8\n"
    "  b pixel_alloc_allocate_impl\n"
    ".p2align 2\n"
    ".globl pixel_alloc_allocate2_thunk\n"
    ".hidden pixel_alloc_allocate2_thunk\n"
    ".type pixel_alloc_allocate2_thunk, %function\n"
    "pixel_alloc_allocate2_thunk:\n"
    "  hint #34\n"
    "  mov x4, x8\n"
    "  b pixel_alloc_allocate2_impl\n"
    ".p2align 2\n"
    ".globl pixel_alloc_is_supported_thunk\n"
    ".hidden pixel_alloc_is_supported_thunk\n"
    ".type pixel_alloc_is_supported_thunk, %function\n"
    "pixel_alloc_is_supported_thunk:\n"
    "  hint #34\n"
    "  mov x3, x8\n"
    "  b pixel_alloc_is_supported_impl\n"
    ".p2align 2\n"
    ".globl pixel_alloc_get_mapper_suffix_thunk\n"
    ".hidden pixel_alloc_get_mapper_suffix_thunk\n"
    ".type pixel_alloc_get_mapper_suffix_thunk, %function\n"
    "pixel_alloc_get_mapper_suffix_thunk:\n"
    "  hint #34\n"
    "  mov x2, x8\n"
    "  b pixel_alloc_get_mapper_suffix_impl\n"
);

static void *create_pixel_mapper_gralloc_binder(void *hb, void *hifc, void *create_binder) {
    void *hm = dlopen("/vendor/lib64/hw/mapper.pixel.so", RTLD_NOW);
    if (!hm) {
        return NULL;
    }
    void (*bn_ctor)(void *) = (void (*)(void *))dlsym(
        hifc, "_ZN4aidl7android8hardware8graphics9allocator11BnAllocatorC2Ev");
    g_astatus_new_ok = (void *(*)(void))dlsym(hb, "AStatus_newOk");
    g_astatus_service_err = (void *(*)(int32_t))dlsym(hb, "AStatus_fromServiceSpecificError");
    g_pixel_get_config = (const void *(*)(void))dlsym(
        hm, "_ZN5pixel7gralloc6device10get_configEv");
    g_pixel_get_logger = (const void *(*)(void))dlsym(
        hm, "_ZN5pixel7gralloc6mapper6loggerEv");
    if (!g_pixel_get_logger) {
        g_pixel_get_logger = (const void *(*)(void))dlsym(
            hm, "_ZN5pixel7gralloc6logger4Noop3getEv");
    }
    g_pixel_allocate = (uint64_t (*)(
        const void *, const pixel_gralloc_desc_t *, void **, uint8_t, const void *))dlsym(
        hm,
        "_ZN5pixel7gralloc9allocator8allocateERKNS0_6device6ConfigERKNS0_10DescriptorEPNSt3__110unique_ptrINS0_6HandleENS9_14default_deleteISB_EEEEbRKNS0_6LoggerE");
    g_pixel_get_stride = (uint32_t (*)(const void *))dlsym(
        hm, "_ZN5pixel7gralloc8metadata20get_stride_in_pixelsERKNS0_8MetadataE");

    void *hcpp = dlopen("libc++.so", RTLD_NOW);
    if (hcpp) {
        g_cpp_new = (void *(*)(size_t))dlsym(hcpp, "_Znwm");
        g_cpp_delete = (void (*)(void *))dlsym(hcpp, "_ZdlPv");
    }

    if (!bn_ctor || !g_astatus_new_ok || !g_astatus_service_err ||
        !g_pixel_get_config || !g_pixel_get_logger || !g_pixel_allocate || !g_pixel_get_stride) {
        return NULL;
    }

    void *obj = malloc(256);
    if (!obj) {
        return NULL;
    }
    memset(obj, 0, 256);
    bn_ctor(obj);
    void **bn_vptr = *(void ***)obj;
    if (!bn_vptr) {
        free(obj);
        return NULL;
    }
    memcpy(g_pixel_alloc_vtable, bn_vptr, sizeof(g_pixel_alloc_vtable));
    g_pixel_alloc_vtable[6] = (void *)pixel_alloc_allocate_thunk;
    g_pixel_alloc_vtable[7] = (void *)pixel_alloc_allocate2_thunk;
    g_pixel_alloc_vtable[8] = (void *)pixel_alloc_is_supported_thunk;
    g_pixel_alloc_vtable[9] = (void *)pixel_alloc_get_mapper_suffix_thunk;
    *(void ***)obj = g_pixel_alloc_vtable;

    void *binder = NULL;
    call_x8_1arg(create_binder, obj, &binder);
    return binder;
}

static void *get_inproc_gralloc_binder(void) {
    if (!g_alloc_binder) {
        void *hb = dlopen("libbinder_ndk.so", RTLD_NOW);
        void *hifc = dlopen("android.hardware.graphics.allocator-V2-ndk.so", RTLD_NOW);
        if (!hb || !hifc) {
            return NULL;
        }
        if (!g_inc_strong) {
            g_inc_strong = (void (*)(void *))dlsym(hb, "AIBinder_incStrong");
        }
        void *create_binder = dlsym(
            hifc,
            "_ZN4aidl7android8hardware8graphics9allocator11BnAllocator12createBinderEv");
        if (!create_binder) {
            return NULL;
        }
        /* Path 1: GS101 (raven/oriole) vendor AIDL allocator implementation library */
        void *ha = dlopen("/vendor/lib64/hw/android.hardware.graphics.allocator-aidl-impl.so", RTLD_NOW);
        if (ha) {
            void (*ctor)(void *) = (void (*)(void *))dlsym(ha, "_ZN5pixel9allocator16GrallocAllocatorC1Ev");
            if (ctor) {
                void *obj = malloc(256);
                if (!obj) {
                    return NULL;
                }
                memset(obj, 0, 256);
                ctor(obj);
                call_x8_1arg(create_binder, obj, &g_alloc_binder);
            }
        }
        /* Path 2: Tensor G5 (rango) AIMapper mapper.pixel.so in-process BnAllocator */
        if (!g_alloc_binder) {
            g_alloc_binder = create_pixel_mapper_gralloc_binder(hb, hifc, create_binder);
        }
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

int32_t AServiceManager_addService(void *service, const char *instance) {
    (void)service;
    (void)instance;
    return 0; /* STATUS_OK */
}

int32_t AServiceManager_addServiceWithFlags(void *service, const char *instance, uint32_t flags) {
    (void)service;
    (void)instance;
    (void)flags;
    return 0; /* STATUS_OK */
}

int32_t AServiceManager_registerForServiceNotifications(
    const char *instance,
    void *on_registration,
    void *cookie) {
    (void)instance;
    (void)on_registration;
    (void)cookie;
    return 0; /* STATUS_OK */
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
    int32_t stream_id;
    int32_t _pad0;
    uint64_t buffer_id;
    const void *buffer;
    int32_t status;
    int32_t _pad1;
    const native_handle_ll_t *acquire_fence;
    const native_handle_ll_t *release_fence;
} stream_buf_t;

/* Verified Android Bionic libc++ std::__1::unordered_map<uint32_t, std::unique_ptr<HalCameraMetadata>>
 * layout (40 bytes) inside google_camera_hal::CaptureRequest (0x88 bytes total). */
typedef struct libcxx_hash_node libcxx_hash_node_t;
typedef struct {
    libcxx_hash_node_t *next;
} libcxx_hash_node_base_t;

struct libcxx_hash_node {
    libcxx_hash_node_base_t base; /* +0x00: __next_ */
    size_t hash;                  /* +0x08: __hash_ == (size_t)key for std::hash<uint32_t> */
    uint32_t key;                 /* +0x10: physical_camera_id */
    uint32_t _pad;                /* +0x14 */
    void *value;                  /* +0x18: HalCameraMetadata* */
};

typedef struct {
    void **bucket_ptr;            /* +0x00: __bucket_list_.__ptr_ */
    size_t bucket_count;          /* +0x08: __bucket_list_.__size_ */
    libcxx_hash_node_base_t p1;   /* +0x10: __p1_.__value_.__next_ (before_begin) */
    size_t size;                  /* +0x18: __p2_.__value_ */
    float max_load_factor;        /* +0x20: __p3_.__value_ */
    uint32_t _pad;                /* +0x24 */
} libcxx_u32_ptr_map_t;

typedef struct {
    uint32_t frame_number;              /* +0x00 */
    uint32_t _pad0;                     /* +0x04 */
    void *settings;                     /* +0x08 */
    cpp_vec_t input_buffers;            /* +0x10 */
    cpp_vec_t input_buffer_meta;        /* +0x28 */
    cpp_vec_t output_buffers;           /* +0x40 */
    libcxx_u32_ptr_map_t phys_settings; /* +0x58 (40 bytes) */
    uint32_t input_width;               /* +0x80 */
    uint32_t input_height;              /* +0x84 */
} capture_req_t;

_Static_assert(sizeof(capture_req_t) == 0x88, "capture_req_t ABI size mismatch");
_Static_assert(offsetof(capture_req_t, phys_settings) == 0x58, "phys_settings ABI offset mismatch");
_Static_assert(offsetof(capture_req_t, input_width) == 0x80, "input_width ABI offset mismatch");

static void phys_map_init(libcxx_u32_ptr_map_t *m, void **buckets, size_t nbuckets) {
    memset(m, 0, sizeof(*m));
    memset(buckets, 0, nbuckets * sizeof(void *));
    m->bucket_ptr = buckets;
    m->bucket_count = nbuckets;
    m->max_load_factor = 1.0f;
}

static void phys_map_put(libcxx_u32_ptr_map_t *m, libcxx_hash_node_t *node, uint32_t key, void *val) {
    size_t mask = m->bucket_count - 1;
    size_t h = (size_t)key;
    size_t b = h & mask;
    node->hash = h;
    node->key = key;
    node->_pad = 0;
    node->value = val;
    if (m->bucket_ptr[b] == NULL) {
        libcxx_hash_node_t *old_head = m->p1.next;
        node->base.next = old_head;
        m->p1.next = node;
        m->bucket_ptr[b] = &m->p1;
        if (old_head != NULL) {
            size_t old_b = old_head->hash & mask;
            m->bucket_ptr[old_b] = &node->base;
        }
    } else {
        libcxx_hash_node_base_t *pred = (libcxx_hash_node_base_t *)m->bucket_ptr[b];
        node->base.next = pred->next;
        pred->next = node;
    }
    m->size++;
}

static void populate_capture_req_focus_meta(
    capture_req_t *req,
    uint32_t frame_number,
    int use_phys_focus,
    int meta_dirty,
    void *initial_meta,
    int n_phys_entries,
    const uint32_t *phys_ids,
    void *const *phys_metas,
    void **phys_buckets,
    size_t n_buckets,
    libcxx_hash_node_t *phys_nodes) {
    req->frame_number = frame_number;
    if (use_phys_focus) {
        /* Lyric HAL requires BOTH logical req.settings and physical_camera_settings
         * on every frame when physical focus overrides are active; omitting either
         * causes Lyric to revert the manual lens or cross-lock the auto lens. */
        req->settings = initial_meta;
        phys_map_init(&req->phys_settings, phys_buckets, n_buckets);
        for (int j = 0; j < n_phys_entries; j++) {
            phys_map_put(&req->phys_settings, &phys_nodes[j], phys_ids[j], phys_metas[j]);
        }
    } else {
        req->settings = (frame_number == 1 || meta_dirty) ? initial_meta : NULL;
        req->phys_settings.max_load_factor = 1.0f;
    }
}

typedef struct {
    uint32_t physical_camera_id;
    uint32_t _pad0;
    void *metadata;
} phys_cam_meta_t;

typedef struct {
    uint32_t frame_number;
    uint32_t _pad0;
    void *result_metadata;
    cpp_vec_t output_buffers;
    cpp_vec_t input_buffers;
    uint32_t partial_result;
    uint32_t _pad1;
    cpp_vec_t physical_metadata;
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

/* Verified Pixel 6 / 6 Pro (GS101) Camera2 metadata tag IDs */
#define TAG_CONTROL_AE_EXPOSURE_COMPENSATION   0x00010001U /* int32[1] */
#define TAG_CONTROL_AE_MODE                    0x00010003U /* uint8[1]: 0=OFF, 1=ON */
#define TAG_CONTROL_AE_TARGET_FPS_RANGE        0x00010005U /* int32[2] */
#define TAG_CONTROL_AF_MODE                    0x00010007U /* uint8[1]: 0=OFF, 3=CONT_VIDEO, 4=CONT_PIC */
#define TAG_CONTROL_AE_COMPENSATION_RANGE            0x00010015U /* int32[2] */
#define TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST_RANGE 0x00010027U /* int32[2] */
#define TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST       0x00010028U /* int32[1]: 100=1.0x */
#define TAG_LENS_FOCUS_DISTANCE                0x00080003U /* float[1] diopters (0.0 = infinity) */
#define TAG_LENS_INFO_AVAILABLE_FOCAL_LENGTHS  0x00090002U /* float[1] mm */
#define TAG_LENS_INFO_MIN_FOCUS_DISTANCE       0x00090005U /* float[1] max diopters */
#define TAG_NOISE_REDUCTION_MODE               0x000A0000U /* uint8[1]: 1=FAST, 2=HIGH_QUALITY */
#define TAG_SCALER_ROTATE_AND_CROP             0x000D0011U /* uint8[1]: 0=NONE..3=270, 4=AUTO */
#define TAG_SENSOR_EXPOSURE_TIME               0x000E0000U /* int64[1] ns */
#define TAG_SENSOR_FRAME_DURATION              0x000E0001U /* int64[1] ns */
#define TAG_SENSOR_SENSITIVITY                 0x000E0002U /* int32[1] ISO */
#define TAG_SENSOR_MAX_ANALOG_SENSITIVITY      0x000E000DU /* int32[1] ISO */
#define TAG_SENSOR_INFO_SENSITIVITY_RANGE      0x000F0001U /* int32[2] */
#define TAG_SENSOR_INFO_EXPOSURE_TIME_RANGE    0x000F0003U /* int64[2] */

#define NIGHT_MODE_OFF  0
#define NIGHT_MODE_AUTO 1
#define NIGHT_MODE_ON   2

#define FOCUS_MODE_AUTO   0
#define FOCUS_MODE_MANUAL 1

typedef struct {
    uint32_t logical_id;
    uint8_t  is_physical;
    uint32_t physical_id;
    int      mode;     /* FOCUS_MODE_AUTO or FOCUS_MODE_MANUAL */
    float    distance; /* valid when mode == FOCUS_MODE_MANUAL */
} focus_entry_t;

#define LUMA_LIMITED_BLACK 16.0

#define CONV_MODE_NONE          0
#define CONV_MODE_DAY_BRIGHT    1
#define CONV_MODE_NIGHT_TARGET  2
#define CONV_MODE_NIGHT_SAT_MAX 3
#define CONV_MODE_NIGHT_SAT_MIN 4
#define PACK_CONV_STATE(ep, mode) ((((uint64_t)(ep)) << 8) | ((uint64_t)(mode) & 0xFFULL))

#define TELEMETRY_RING_SLOTS 16

typedef struct {
    uint32_t fn;
    uint32_t mean_y;
    uint32_t bright_pct;
} meter_slot_t;

typedef struct {
    uint32_t fn;
    uint32_t mask; /* bit0=exp, bit1=iso, bit2=boost, bit3=ae_mode */
    int64_t exp_ns;
    int32_t iso;
    int32_t boost;
    int32_t ae_mode;
} res_meta_slot_t;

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
    /* Per-stream luma metering ring indexed by capture frame_number */
    volatile int meter_lock;
    meter_slot_t meter_ring[TELEMETRY_RING_SLOTS];
    /* Per-physical-stream exposure telemetry ring (protected by parent session res_lock) */
    res_meta_slot_t phys_res_ring[TELEMETRY_RING_SLOTS];
    int seen_phys_meta;
    /* Per-stream focus control & lens characteristics */
    int      focus_mode;
    int      focus_explicit;
    float    focus_distance;
    int      hw_focus_caps_known;
    int      hw_has_adjustable_focus;
    float    hw_max_diopters;
    float    hw_focal_length_mm;
    void    *phys_focus_meta;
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
    /* Hardware exposure & focus limits queried from camera characteristics */
    int32_t hw_min_iso;
    int32_t hw_max_iso;
    int32_t hw_max_analog_iso;
    int64_t hw_min_exp_ns;
    int64_t hw_max_exp_ns;
    int32_t hw_ev_min;
    int32_t hw_ev_max;
    int32_t hw_max_boost;
    int hw_has_boost_range;
    int hw_has_adjustable_focus;
    float hw_max_diopters;
    int32_t def_fps_range[2];
    /* Synchronized per-frame capture result telemetry ring (callback -> submit thread) */
    volatile int res_lock;
    res_meta_slot_t res_ring[TELEMETRY_RING_SLOTS];
    /* Auto night-vision exposure controller state (submit thread only) */
    int night_active;
    int dark_streak;
    int underexp_streak;
    int bright_streak;
    int day_bright_streak;
    volatile uint64_t night_converged_state; /* (epoch << 8) | CONV_MODE_* */
    int64_t prev_hal_exp_ns;
    int32_t prev_hal_iso;
    int32_t prev_hal_boost;
    volatile uint32_t settings_epoch_fn;
    uint32_t last_eval_frame_num;
    uint32_t frames_since_adjust;
    double night_entry_hal_e;
    double night_entry_stream_e[MAX_STREAMS];
    double night_exposure_e;
    int64_t cur_exp_ns;
    int32_t cur_iso;
    int32_t cur_boost;
    int meta_dirty;
    int use_phys_focus;
    int session_manual_focus;
    float session_focus_distance;
    unsigned long submit_tid;
    int submit_thread_started;
} session_ctx_t;

static int g_stdout_fd = 1;
static stream_ctx_t g_streams[MAX_STREAMS];
static int g_num_streams = 0;
static session_ctx_t g_sessions[MAX_SESSIONS];
static int g_num_sessions = 0;

static volatile int g_stop = 0;
static volatile int g_write_failed = 0;
static volatile int g_fence_error = 0;
static volatile int g_submit_failed = 0;
static volatile int g_cb_active = 0;

static int (*g_proc_req)(void *, const cpp_vec_t *, uint32_t *) = NULL;
static uint64_t g_base_interval_ns = 66666666ULL;

static uint32_t g_width = 1280;
static uint32_t g_height = 720;
static uint32_t g_warmup = 15;
static uint64_t g_target_frames = 0; /* 0 = continuous */
static size_t g_nv12_size = 0;

static int g_night_mode = NIGHT_MODE_OFF;
static int g_wait_night_converge = 0;
static uint32_t g_max_exposure_ms = 200;
static uint32_t g_max_iso = 4800;
static uint32_t g_night_target_luma = 75;
static int32_t g_ev_comp = 0;
static int g_focus_has_global = 0;
static int g_focus_global_mode = FOCUS_MODE_AUTO;
static float g_focus_global_distance = 0.0f;
static focus_entry_t g_focus_entries[MAX_STREAMS];
static int g_num_focus_entries = 0;
static int g_focus_any_manual = 0;

static void *g_mapper = NULL;
static int (*g_lock_ycbcr)(void *, const void *, uint32_t, const rect_t *, android_ycbcr_t *) = NULL;
static int (*g_unlock)(void *, const void *, int *) = NULL;

static size_t (*g_md_count)(const void *) = NULL;
static int (*g_md_ro_entry)(const void *, size_t, cam_md_entry_t *) = NULL;
static int (*g_md_find_ro)(const void *, uint32_t, cam_md_entry_t *) = NULL;
static const char *(*g_md_tag_name)(uint32_t) = NULL;
static const void *(*g_hal_md_raw)(const void *) = NULL;
static void *g_hal_md_create = NULL;
static int (*g_hal_md_set_u8)(void *, uint32_t, const uint8_t *, uint32_t) = NULL;
static int (*g_hal_md_set_i32)(void *, uint32_t, const int32_t *, uint32_t) = NULL;
static int (*g_hal_md_set_i64)(void *, uint32_t, const int64_t *, uint32_t) = NULL;
static int (*g_hal_md_set_f)(void *, uint32_t, const float *, uint32_t) = NULL;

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

/* Returns 0 on complete write, 1 if cancelled by g_stop, or -1 on actual write/pipe error. */
static int write_all_cancellable(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        if (g_stop) {
            return 1;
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

static int session_targets_met(const session_ctx_t *sctx) {
    if (g_target_frames == 0) {
        return 0;
    }
    for (int j = 0; j < sctx->n_streams; j++) {
        if (__sync_fetch_and_add(&g_streams[sctx->stream_indices[j]].frames_emitted, 0) < g_target_frames) {
            return 0;
        }
    }
    return 1;
}

static int take_buffer_token(const session_ctx_t *sctx, stream_ctx_t *sc, uint8_t *out_idx) {
    while (!g_stop && !session_targets_met(sctx)) {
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

static uint64_t session_frame_interval_ns(const session_ctx_t *sctx, uint64_t base_interval_ns) {
    uint64_t iv = base_interval_ns;
    if (sctx->night_active && sctx->cur_exp_ns > 0) {
        uint64_t night_iv = (uint64_t)sctx->cur_exp_ns + 8000000ULL;
        if (night_iv > iv) {
            iv = night_iv;
        }
    }
    return iv;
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
    int timeout_ms = (g_night_mode != NIGHT_MODE_OFF) ? 1500 : 1000;
    for (int i = 0; i < fence->num_fds; i++) {
        if (wait_fd_fence(fence->data[i], timeout_ms) != 0) {
            return -1;
        }
    }
    return 0;
}

static int md_find_tag(const void *raw, uint32_t tag, cam_md_entry_t *out) {
    if (!raw || !out) {
        return -1;
    }
    memset(out, 0, sizeof(*out));
    if (g_md_find_ro) {
        return g_md_find_ro(raw, tag, out);
    }
    if (!g_md_count || !g_md_ro_entry) {
        return -1;
    }
    size_t n = g_md_count(raw);
    for (size_t i = 0; i < n; i++) {
        cam_md_entry_t e;
        memset(&e, 0, sizeof(e));
        if (g_md_ro_entry(raw, i, &e) == 0 && e.tag == tag) {
            *out = e;
            return 0;
        }
    }
    return -1;
}

static void parse_result_meta_fields(
    const void *result_metadata,
    uint32_t *out_mask,
    int64_t *out_exp_ns,
    int32_t *out_iso,
    int32_t *out_boost,
    int32_t *out_ae_mode) {
    *out_mask = 0;
    *out_exp_ns = 0;
    *out_iso = 0;
    *out_boost = 100;
    *out_ae_mode = -1;
    if (!result_metadata || !g_hal_md_raw) {
        return;
    }
    const void *raw = g_hal_md_raw(result_metadata);
    if (!raw) {
        return;
    }
    cam_md_entry_t e;
    if (md_find_tag(raw, TAG_SENSOR_EXPOSURE_TIME, &e) == 0 && e.count >= 1 && e.data.p) {
        *out_exp_ns = ((const int64_t *)e.data.p)[0];
        *out_mask |= 0x01U;
    }
    if (md_find_tag(raw, TAG_SENSOR_SENSITIVITY, &e) == 0 && e.count >= 1 && e.data.i32) {
        *out_iso = e.data.i32[0];
        *out_mask |= 0x02U;
    }
    if (md_find_tag(raw, TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST, &e) == 0 && e.count >= 1 && e.data.i32) {
        *out_boost = e.data.i32[0];
        *out_mask |= 0x04U;
    }
    if (md_find_tag(raw, TAG_CONTROL_AE_MODE, &e) == 0 && e.count >= 1 && e.data.u8) {
        *out_ae_mode = (int32_t)e.data.u8[0];
        *out_mask |= 0x08U;
    }
}

static void merge_res_meta_slot(
    res_meta_slot_t *slot,
    uint32_t frame_num,
    uint32_t mask,
    int64_t exp_ns,
    int32_t iso,
    int32_t boost,
    int32_t ae_mode) {
    if (slot->fn > frame_num) {
        return;
    }
    if (slot->fn != frame_num) {
        slot->fn = frame_num;
        slot->mask = 0;
        slot->exp_ns = 0;
        slot->iso = 0;
        slot->boost = 100;
        slot->ae_mode = -1;
    }
    if (mask & 0x01U) slot->exp_ns = exp_ns;
    if (mask & 0x02U) slot->iso = iso;
    if (mask & 0x04U) slot->boost = boost;
    if (mask & 0x08U) slot->ae_mode = ae_mode;
    slot->mask |= mask;
}

static void record_session_result_meta(session_ctx_t *sctx, uint32_t frame_num, const capture_res_t *res) {
    if (!sctx || frame_num == 0 || !res || !g_hal_md_raw) {
        return;
    }
    uint32_t lmask = 0;
    int64_t lexp = 0;
    int32_t liso = 0, lboost = 100, lae = -1;
    if (res->result_metadata) {
        parse_result_meta_fields(res->result_metadata, &lmask, &lexp, &liso, &lboost, &lae);
    }

    size_t np = 0;
    const phys_cam_meta_t *pms = NULL;
    if (res->physical_metadata.begin && res->physical_metadata.end > res->physical_metadata.begin) {
        np = ((uint8_t *)res->physical_metadata.end - (uint8_t *)res->physical_metadata.begin)
             / sizeof(phys_cam_meta_t);
        pms = (const phys_cam_meta_t *)res->physical_metadata.begin;
    }
    if (lmask == 0 && np == 0) {
        return;
    }

    uint32_t pmasks[MAX_STREAMS];
    int64_t pexps[MAX_STREAMS];
    int32_t pisos[MAX_STREAMS];
    int32_t pboosts[MAX_STREAMS];
    int32_t paes[MAX_STREAMS];
    int p_matched[MAX_STREAMS];
    memset(pmasks, 0, sizeof(pmasks));
    memset(p_matched, 0, sizeof(p_matched));
    for (size_t pi = 0; pi < np; pi++) {
        if (!pms[pi].metadata) {
            continue;
        }
        for (int j = 0; j < sctx->n_streams; j++) {
            stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
            if (sc->is_physical && sc->physical_id == pms[pi].physical_camera_id) {
                parse_result_meta_fields(
                    pms[pi].metadata, &pmasks[j], &pexps[j], &pisos[j], &pboosts[j], &paes[j]);
                if (pmasks[j] != 0) {
                    p_matched[j] = 1;
                }
            }
        }
    }

    while (__sync_lock_test_and_set(&sctx->res_lock, 1)) {
        __asm__ volatile("yield" ::: "memory");
    }
    if (lmask != 0) {
        merge_res_meta_slot(
            &sctx->res_ring[frame_num % TELEMETRY_RING_SLOTS],
            frame_num, lmask, lexp, liso, lboost, lae);
    }
    for (int j = 0; j < sctx->n_streams; j++) {
        if (p_matched[j]) {
            stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
            merge_res_meta_slot(
                &sc->phys_res_ring[frame_num % TELEMETRY_RING_SLOTS],
                frame_num, pmasks[j], pexps[j], pisos[j], pboosts[j], paes[j]);
            if ((pmasks[j] & 0x03U) == 0x03U) {
                sc->seen_phys_meta = 1;
            }
        }
    }
    __sync_lock_release(&sctx->res_lock);
}

static void meter_y_plane(
    stream_ctx_t *sc,
    uint32_t frame_num,
    const uint8_t *yp,
    size_t ystride,
    uint32_t *out_mean_y,
    uint32_t *out_bright_pct) {
    if (out_mean_y) *out_mean_y = 0;
    if (out_bright_pct) *out_bright_pct = 0;
    if (!sc || frame_num == 0 || !yp || g_width == 0 || g_height == 0) {
        return;
    }
    uint64_t sum = 0;
    uint64_t bright = 0;
    uint64_t count = 0;
    uint32_t step = 16;
    for (uint32_t row = 8; row < g_height; row += step) {
        const uint8_t *rptr = yp + (size_t)row * ystride;
        for (uint32_t col = 8; col < g_width; col += step) {
            uint8_t y = rptr[col];
            sum += y;
            if (y >= 235) {
                bright++;
            }
            count++;
        }
    }
    if (count == 0) {
        return;
    }
    uint32_t mean_y = (uint32_t)(sum / count);
    uint32_t bright_pct = (uint32_t)((bright * 100ULL) / count);
    if (out_mean_y) *out_mean_y = mean_y;
    if (out_bright_pct) *out_bright_pct = bright_pct;
    while (__sync_lock_test_and_set(&sc->meter_lock, 1)) {
        __asm__ volatile("yield" ::: "memory");
    }
    meter_slot_t *ms = &sc->meter_ring[frame_num % TELEMETRY_RING_SLOTS];
    if (frame_num >= ms->fn) {
        ms->fn = frame_num;
        ms->mean_y = mean_y;
        ms->bright_pct = bright_pct;
    }
    __sync_lock_release(&sc->meter_lock);
}

/* Compute daytime dark-entry threshold and nighttime target deadband accounting for
 * limited-range NV12 black level (Y=16) so low targets (e.g. 20) never treat black frames as converged. */
static void compute_luma_thresholds(
    double target,
    double *out_dark_thresh,
    double *out_night_lo,
    double *out_night_hi) {
    double dark_margin = target * 0.25;
    if (dark_margin < 6.0) dark_margin = 6.0;
    if (dark_margin > 18.0) dark_margin = 18.0;
    double dark_thresh = target - dark_margin;

    double night_lo = target - 6.0;
    double night_hi = target + 8.0;

    if (target > LUMA_LIMITED_BLACK) {
        double above_black = target - LUMA_LIMITED_BLACK;
        double max_lo_margin = above_black * 0.5;
        if (target - night_lo > max_lo_margin) {
            night_lo = target - max_lo_margin;
        }
        double min_dark_floor = LUMA_LIMITED_BLACK + (above_black * 0.25);
        if (dark_thresh < min_dark_floor) {
            dark_thresh = min_dark_floor;
        }
        if (dark_thresh > night_lo) {
            dark_thresh = night_lo;
        }
    }

    if (out_dark_thresh) *out_dark_thresh = dark_thresh;
    if (out_night_lo) *out_night_lo = night_lo;
    if (out_night_hi) *out_night_hi = night_hi;
}

static int candidate_frame_matches_convergence(
    session_ctx_t *sctx,
    uint32_t frame_num,
    uint32_t mean_y,
    uint32_t bright_pct) {
    if (!sctx) {
        return 1;
    }
    uint64_t conv_st = __sync_fetch_and_add(&sctx->night_converged_state, 0ULL);
    uint32_t conv_ep = (uint32_t)(conv_st >> 8);
    int mode = (int)(conv_st & 0xFFULL);
    uint32_t cur_ep = __sync_fetch_and_add(&sctx->settings_epoch_fn, 0U);
    if (conv_ep == 0U || conv_ep != cur_ep || frame_num < conv_ep || mode == CONV_MODE_NONE) {
        return 0;
    }
    double dark_thresh = 0.0, night_lo = 0.0, night_hi = 0.0;
    compute_luma_thresholds((double)g_night_target_luma, &dark_thresh, &night_lo, &night_hi);
    double luma = (double)mean_y;
    int ok = 0;
    if (mode == CONV_MODE_DAY_BRIGHT) {
        int cand_dark = (luma < dark_thresh && bright_pct < 15U);
        ok = !cand_dark;
    } else if (mode == CONV_MODE_NIGHT_TARGET) {
        ok = (mean_y < 210U) && (bright_pct < 15U) &&
             !(luma < night_lo && bright_pct < 12U) &&
             !(luma > night_hi);
    } else if (mode == CONV_MODE_NIGHT_SAT_MAX) {
        ok = (mean_y < 210U) && (bright_pct < 15U) && !(luma > night_hi);
    } else if (mode == CONV_MODE_NIGHT_SAT_MIN) {
        ok = !(luma < night_lo && bright_pct < 12U);
    }
    if (!ok) {
        /* This candidate frame invalidates the prior convergence state; let the controller react. */
        __sync_lock_test_and_set(&sctx->night_converged_state, 0ULL);
    }
    return ok;
}

static int find_stream_for_callback(int sess_idx, int32_t hal_stream_id) {
    for (int i = 0; i < g_num_streams; i++) {
        if (g_streams[i].session_idx == sess_idx && g_streams[i].hal_stream_id == hal_stream_id) {
            return i;
        }
    }
    return -1;
}

static void handle_capture_result_obj(int sess_idx, capture_res_t *res) {
    if (!res || g_stop) {
        return;
    }

    __sync_add_and_fetch(&g_cb_active, 1);

    if (g_night_mode != NIGHT_MODE_OFF &&
        sess_idx >= 0 && sess_idx < g_num_sessions) {
        record_session_result_meta(&g_sessions[sess_idx], res->frame_number, res);
    }

    size_t nb = ((uint8_t *)res->output_buffers.end - (uint8_t *)res->output_buffers.begin)
                / sizeof(stream_buf_t);
    if (nb == 0) {
        __sync_sub_and_fetch(&g_cb_active, 1);
        return;
    }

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
            int want_emit = (seen > (uint64_t)g_warmup);
            int need_meter = (g_night_mode != NIGHT_MODE_OFF);
            if (want_emit || need_meter) {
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
                int emit_this = want_emit;
                if (lrc == 0 && yuv.y && yuv.cb && yuv.cr) {
                    const uint8_t *yp = (const uint8_t *)yuv.y;
                    uint32_t cand_mean_y = 0;
                    uint32_t cand_bright_pct = 0;
                    if (need_meter) {
                        meter_y_plane(sc, res->frame_number, yp, yuv.ystride, &cand_mean_y, &cand_bright_pct);
                        if (emit_this && g_wait_night_converge && seen <= (uint64_t)g_warmup + 100ULL) {
                            session_ctx_t *sc_sess = (sc->session_idx >= 0 && sc->session_idx < g_num_sessions)
                                ? &g_sessions[sc->session_idx] : NULL;
                            if (!candidate_frame_matches_convergence(
                                    sc_sess, res->frame_number, cand_mean_y, cand_bright_pct)) {
                                emit_this = 0;
                            }
                        }
                    }
                    if (emit_this) {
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

                if (emit_this && copied && recycle_ok && !g_stop) {
                    int wrc = write_all_cancellable(sc->out_fd, sc->nv12_buf, g_nv12_size);
                    if (wrc < 0) {
                        g_write_failed = 1;
                        g_stop = 1;
                    } else if (wrc == 0) {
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
}

static int on_capture_result(void *self, void *res_uptr_arg, void *a1, void *a2) {
    (void)a1; (void)a2;
    if (!self || !res_uptr_arg || g_stop) {
        return 0;
    }
    int sess_idx = ((libcxx_func_t *)self)->slot_id;
    capture_res_t *res = *(capture_res_t **)res_uptr_arg;
    handle_capture_result_obj(sess_idx, res);
    return 0;
}

static int on_batch_capture_result(void *self, void *res_vec_arg, void *a1, void *a2) {
    (void)a1; (void)a2;
    if (!self || !res_vec_arg || g_stop) {
        return 0;
    }
    int sess_idx = ((libcxx_func_t *)self)->slot_id;
    const cpp_vec_t *vec = (const cpp_vec_t *)res_vec_arg;
    if (!vec->begin || vec->end <= vec->begin) {
        return 0;
    }
    capture_res_t *const *it = (capture_res_t *const *)vec->begin;
    capture_res_t *const *end = (capture_res_t *const *)vec->end;
    for (; it < end && !g_stop; it++) {
        handle_capture_result_obj(sess_idx, *it);
    }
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
static const libcxx_func_vtable_t g_batch_res_vt = {
    NULL, NULL, fn_clone_heap, fn_clone_inplace, fn_destroy_noop, fn_destroy_free,
    on_batch_capture_result, NULL, NULL
};
static const libcxx_func_vtable_t g_noop_vt = {
    NULL, NULL, fn_clone_heap, fn_clone_inplace, fn_destroy_noop, fn_destroy_free,
    on_noop_cb, NULL, NULL
};

/* Android 17+ CameraProvider::Create(EntryPoints const&) callback thunk */
static void *g_pending_hwl = NULL;

__attribute__((used))
static void ep_create_hwl_impl(void *self, void **out_uptr) {
    (void)self;
    if (out_uptr) {
        *out_uptr = g_pending_hwl;
        g_pending_hwl = NULL;
    }
}

__attribute__((visibility("hidden"))) extern void ep_create_hwl_thunk(void);
__asm__(
    ".text\n"
    ".p2align 2\n"
    ".globl ep_create_hwl_thunk\n"
    ".hidden ep_create_hwl_thunk\n"
    ".type ep_create_hwl_thunk, %function\n"
    "ep_create_hwl_thunk:\n"
    "  hint #34\n"
    "  mov x1, x8\n"
    "  b ep_create_hwl_impl\n"
);

static const libcxx_func_vtable_t g_ep_hwl_vt = {
    NULL, NULL, fn_clone_heap, fn_clone_inplace, fn_destroy_noop, fn_destroy_free,
    (int (*)(void *, void *, void *, void *))ep_create_hwl_thunk, NULL, NULL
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

static int parse_i32(const char *s, int32_t *out) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    int neg = 0;
    if (*s == '-') {
        neg = 1;
        s++;
    } else if (*s == '+') {
        s++;
    }
    if (*s == '\0') {
        return -1;
    }
    uint64_t v = 0;
    for (const char *p = s; *p; p++) {
        if (*p < '0' || *p > '9') {
            return -1;
        }
        v = v * 10 + (uint64_t)(*p - '0');
        if (v > 0x80000000ULL) {
            return -1;
        }
    }
    if (neg) {
        if (v > 0x80000000ULL) {
            return -1;
        }
        *out = (v == 0x80000000ULL) ? (-2147483647 - 1) : -(int32_t)v;
    } else {
        if (v > 0x7FFFFFFFULL) {
            return -1;
        }
        *out = (int32_t)v;
    }
    return 0;
}

/* Parse a non-negative decimal focus distance enforcing exact decimal bounds
 * (0 or [1e-6, 15.0]) before truncation or float conversion. */
static int parse_focus_diopter_range(const char *s, const char *end, float *out) {
    if (!s || s >= end) {
        return -1;
    }
    uint64_t int_part = 0;
    uint64_t frac_u6 = 0;
    int frac_digits = 0;
    int saw_tail_nonzero = 0;
    double extra_frac = 0.0;
    double extra_div = 1e6;
    int saw_digit = 0;
    int saw_dot = 0;
    for (const char *p = s; p < end; p++) {
        if (*p == '.') {
            if (saw_dot) return -1;
            saw_dot = 1;
            continue;
        }
        if (*p < '0' || *p > '9') {
            return -1;
        }
        saw_digit = 1;
        uint64_t d = (uint64_t)(*p - '0');
        if (!saw_dot) {
            int_part = int_part * 10ULL + d;
            if (int_part > 15ULL) {
                return -1;
            }
        } else if (frac_digits < 6) {
            frac_u6 = frac_u6 * 10ULL + d;
            frac_digits++;
        } else {
            if (d != 0) {
                saw_tail_nonzero = 1;
            }
            if (extra_div < 1e12) {
                extra_div *= 10.0;
                extra_frac += (double)d / extra_div;
            }
        }
    }
    if (!saw_digit) {
        return -1;
    }
    while (frac_digits < 6) {
        frac_u6 *= 10ULL;
        frac_digits++;
    }
    uint64_t total_u6 = int_part * 1000000ULL + frac_u6;
    if (total_u6 == 0ULL) {
        if (saw_tail_nonzero) {
            /* Strictly between 0 and 1e-6. */
            return -1;
        }
        *out = 0.0f;
        return 0;
    }
    if (total_u6 > 15000000ULL || (total_u6 == 15000000ULL && saw_tail_nonzero)) {
        return -1;
    }
    float val = (float)(((double)total_u6 / 1000000.0) + extra_frac);
    if (val > 15.0f) {
        val = 15.0f;
    }
    *out = val;
    return 0;
}

static int range_eq_ci(const char *s, const char *end, const char *lit) {
    size_t len = (size_t)(end - s);
    if (len != strlen(lit)) {
        return 0;
    }
    for (size_t i = 0; i < len; i++) {
        char a = s[i];
        char b = lit[i];
        if (a >= 'A' && a <= 'Z') a = (char)(a + ('a' - 'A'));
        if (b >= 'A' && b <= 'Z') b = (char)(b + ('a' - 'A'));
        if (a != b) {
            return 0;
        }
    }
    return 1;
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

/* Parse --focus-distance value: scalar `D` / `auto`, or comma-separated `SPEC=D|auto`. */
static int parse_focus_distance_arg(const char *arg) {
    if (!arg || arg[0] == '\0') {
        return -1;
    }
    size_t len = strlen(arg);
    const char *end = arg + len;
    int has_eq_or_comma = 0;
    for (const char *p = arg; p < end; p++) {
        if (*p == '=' || *p == ',') {
            has_eq_or_comma = 1;
            break;
        }
    }
    if (!has_eq_or_comma) {
        if (range_eq_ci(arg, end, "auto")) {
            g_focus_has_global = 1;
            g_focus_global_mode = FOCUS_MODE_AUTO;
            g_focus_global_distance = 0.0f;
            g_num_focus_entries = 0;
            return 0;
        }
        float fd = 0.0f;
        if (parse_focus_diopter_range(arg, end, &fd) != 0) {
            return -1;
        }
        g_focus_has_global = 1;
        g_focus_global_mode = FOCUS_MODE_MANUAL;
        g_focus_global_distance = fd;
        g_num_focus_entries = 0;
        return 0;
    }

    focus_entry_t parsed[MAX_STREAMS];
    int count = 0;
    const char *tok = arg;
    for (;;) {
        const char *comma = tok;
        while (comma < end && *comma != ',') {
            comma++;
        }
        if (tok >= comma) {
            return -1;
        }
        const char *eq = NULL;
        for (const char *p = tok; p < comma; p++) {
            if (*p == '=') {
                if (eq != NULL) {
                    return -1;
                }
                eq = p;
            }
        }
        if (!eq || eq == tok || eq + 1 >= comma) {
            return -1;
        }
        if (count >= MAX_STREAMS) {
            return -1;
        }
        focus_entry_t ent;
        memset(&ent, 0, sizeof(ent));
        if (parse_cam_spec(tok, eq, &ent.logical_id, &ent.is_physical, &ent.physical_id) != 0) {
            return -1;
        }
        for (int k = 0; k < count; k++) {
            if (parsed[k].logical_id == ent.logical_id &&
                parsed[k].is_physical == ent.is_physical &&
                parsed[k].physical_id == ent.physical_id) {
                return -1;
            }
        }
        const char *vstart = eq + 1;
        if (range_eq_ci(vstart, comma, "auto")) {
            ent.mode = FOCUS_MODE_AUTO;
            ent.distance = 0.0f;
        } else {
            float fd = 0.0f;
            if (parse_focus_diopter_range(vstart, comma, &fd) != 0) {
                return -1;
            }
            ent.mode = FOCUS_MODE_MANUAL;
            ent.distance = fd;
        }
        parsed[count++] = ent;
        if (comma == end) {
            break;
        }
        tok = comma + 1;
        if (tok >= end) {
            return -1;
        }
    }

    g_focus_has_global = 0;
    g_num_focus_entries = count;
    for (int k = 0; k < count; k++) {
        g_focus_entries[k] = parsed[k];
    }
    return 0;
}

/* Map physical rear focal length to Lyric's vendor.camera.debug.multicam.* camera name. */
static const char *lyric_rear_cam_name_from_focal(float focal_mm) {
    if (focal_mm <= 0.0f) {
        return NULL;
    }
    if (focal_mm < 4.0f) {
        return "Ultrawide";
    }
    if (focal_mm < 11.0f) {
        return "Wide";
    }
    return "Tele";
}

/* Resolve required Lyric multicam lead/follower roles for a dual-physical-stream
 * session mixing Auto AF (auto_*) with manual focus (man_*).
 * Returns:
 *   0  if valid (*out_roles is non-NULL when Lyric overrides are required, or NULL
 *      when the auto lens is confirmed fixed-focus and has no VCM to cross-lock),
 *  -1  if the auto lens's focus capability could not be determined,
 *  -2  if distinct Lyric lead/follower names could not be resolved for both lenses. */
static int resolve_mixed_multicam_roles(
    int auto_is_physical,
    int man_is_physical,
    int auto_caps_known,
    int auto_has_adjustable_focus,
    float auto_focal_mm,
    float man_focal_mm,
    const multicam_roles_t **out_roles) {
    *out_roles = NULL;
    if (!auto_is_physical || !man_is_physical) {
        return 0;
    }
    if (!auto_caps_known) {
        return -1;
    }
    if (!auto_has_adjustable_focus) {
        return 0;
    }
    const char *auto_name = lyric_rear_cam_name_from_focal(auto_focal_mm);
    const char *man_name = lyric_rear_cam_name_from_focal(man_focal_mm);
    const multicam_roles_t *pair = find_multicam_role_pair(auto_name, man_name);
    if (!pair) {
        return -2;
    }
    *out_roles = pair;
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
    float min_focus_dist = 0.0f;
    int has_min_focus = 0;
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
            if (e.tag == TAG_LENS_INFO_MIN_FOCUS_DISTANCE && e.count >= 1 && e.data.f) {
                min_focus_dist = e.data.f[0];
                has_min_focus = 1;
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
    if (has_min_focus) {
        dprintf(out_fd, ",\"min_focus_distance\":%.9g", (double)min_focus_dist);
    } else {
        dprintf(out_fd, ",\"min_focus_distance\":null");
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
/* Automatic low-light slow-shutter exposure controller                      */
/* ------------------------------------------------------------------------- */

static void merge_session_hw_limits(session_ctx_t *sctx, const void *raw, int include_focus) {
    if (!sctx || !raw) {
        return;
    }
    cam_md_entry_t e;
    if (md_find_tag(raw, TAG_SENSOR_INFO_SENSITIVITY_RANGE, &e) == 0 && e.count >= 2 && e.data.i32) {
        if (e.data.i32[0] > sctx->hw_min_iso) sctx->hw_min_iso = e.data.i32[0];
        if (e.data.i32[1] > 0 && e.data.i32[1] < sctx->hw_max_iso) sctx->hw_max_iso = e.data.i32[1];
    }
    if (md_find_tag(raw, TAG_SENSOR_MAX_ANALOG_SENSITIVITY, &e) == 0 && e.count >= 1 && e.data.i32) {
        if (e.data.i32[0] > 0 && e.data.i32[0] < sctx->hw_max_analog_iso) {
            sctx->hw_max_analog_iso = e.data.i32[0];
        }
    }
    if (md_find_tag(raw, TAG_SENSOR_INFO_EXPOSURE_TIME_RANGE, &e) == 0 && e.count >= 2 && e.data.p) {
        const int64_t *r = (const int64_t *)e.data.p;
        if (r[0] > sctx->hw_min_exp_ns) sctx->hw_min_exp_ns = r[0];
        if (r[1] > 0 && r[1] < sctx->hw_max_exp_ns) sctx->hw_max_exp_ns = r[1];
    }
    if (md_find_tag(raw, TAG_CONTROL_AE_COMPENSATION_RANGE, &e) == 0 && e.count >= 2 && e.data.i32) {
        if (e.data.i32[0] > sctx->hw_ev_min) sctx->hw_ev_min = e.data.i32[0];
        if (e.data.i32[1] < sctx->hw_ev_max) sctx->hw_ev_max = e.data.i32[1];
    }
    if (md_find_tag(raw, TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST_RANGE, &e) == 0 && e.count >= 2 && e.data.i32) {
        int32_t hi = e.data.i32[1];
        if (hi < 100) hi = 100;
        if (!sctx->hw_has_boost_range) {
            sctx->hw_max_boost = hi;
            sctx->hw_has_boost_range = 1;
        } else if (hi < sctx->hw_max_boost) {
            sctx->hw_max_boost = hi;
        }
    }
    if (include_focus && md_find_tag(raw, TAG_LENS_INFO_MIN_FOCUS_DISTANCE, &e) == 0 && e.count >= 1 && e.data.f) {
        /* 0.0 denotes a fixed-focus lens; track adjustable lenses separately so pairing
         * fixed-focus ultrawide with adjustable telephoto does not clamp telephoto to 0. */
        if (e.data.f[0] > 0.0f) {
            if (!sctx->hw_has_adjustable_focus || e.data.f[0] < sctx->hw_max_diopters) {
                sctx->hw_max_diopters = e.data.f[0];
            }
            sctx->hw_has_adjustable_focus = 1;
        }
    }
}

typedef struct {
    double hw_min_exp_ms;
    double min_exp_ms;
    double max_exp_ms;
    int32_t min_iso;
    int32_t base_iso;
    int32_t max_iso;
    int32_t max_boost;
    double e_min;
    double e_max;
} eff_night_limits_t;

static void compute_effective_night_limits(const session_ctx_t *sctx, eff_night_limits_t *out) {
    int32_t min_iso = sctx->hw_min_iso;
    if (min_iso < 1) min_iso = 1;

    int32_t max_iso = (int32_t)g_max_iso;
    if (max_iso > sctx->hw_max_iso) max_iso = sctx->hw_max_iso;
    if (max_iso < min_iso) max_iso = min_iso;

    int32_t base_iso = sctx->hw_max_analog_iso;
    if (base_iso > max_iso) base_iso = max_iso;
    if (base_iso < min_iso) base_iso = min_iso;

    double hw_min_ms = (double)sctx->hw_min_exp_ns / 1000000.0;
    if (hw_min_ms < 0.01) hw_min_ms = 0.01;
    double hw_max_ms = (double)sctx->hw_max_exp_ns / 1000000.0;
    double min_exp_ms = (hw_min_ms > 10.0) ? hw_min_ms : 10.0;
    double max_exp_ms = (double)g_max_exposure_ms;
    if (hw_max_ms > 0.0 && max_exp_ms > hw_max_ms) {
        max_exp_ms = hw_max_ms;
    }
    if (max_exp_ms < min_exp_ms) {
        max_exp_ms = min_exp_ms;
    }
    if (hw_min_ms > min_exp_ms) {
        hw_min_ms = min_exp_ms;
    }

    int32_t max_boost = sctx->hw_max_boost;
    if (max_boost > 250) max_boost = 250;
    if (max_boost < 100) max_boost = 100;

    out->hw_min_exp_ms = hw_min_ms;
    out->min_exp_ms = min_exp_ms;
    out->max_exp_ms = max_exp_ms;
    out->min_iso = min_iso;
    out->base_iso = base_iso;
    out->max_iso = max_iso;
    out->max_boost = max_boost;
    out->e_min = hw_min_ms * (double)min_iso;
    out->e_max = max_exp_ms * (double)max_iso * ((double)max_boost / 100.0);
}

static void split_night_exposure(
    const session_ctx_t *sctx,
    double target_e,
    int64_t *out_exp_ns,
    int32_t *out_iso,
    int32_t *out_boost) {
    eff_night_limits_t lim;
    compute_effective_night_limits(sctx, &lim);

    if (target_e < lim.e_min) target_e = lim.e_min;
    if (target_e > lim.e_max) target_e = lim.e_max;

    double exp_ms;
    double iso_f;
    double boost_f = 100.0;

    /* Exposure-first split: below 10ms*base_iso drop ISO then shutter cleanly down to hardware min;
     * above that grow real shutter photons -> sensor ISO -> mild post-RAW boost (<=lim.max_boost). */
    double stage0a_cap = lim.min_exp_ms * (double)lim.min_iso;
    double stage0b_cap = lim.min_exp_ms * (double)lim.base_iso;
    double stage1_cap = lim.max_exp_ms * (double)lim.base_iso;
    double stage2_cap = lim.max_exp_ms * (double)lim.max_iso;
    if (target_e <= stage0a_cap) {
        iso_f = (double)lim.min_iso;
        exp_ms = target_e / iso_f;
        if (exp_ms < lim.hw_min_exp_ms) exp_ms = lim.hw_min_exp_ms;
    } else if (target_e <= stage0b_cap) {
        exp_ms = lim.min_exp_ms;
        iso_f = target_e / exp_ms;
    } else if (target_e <= stage1_cap) {
        exp_ms = target_e / (double)lim.base_iso;
        if (exp_ms < lim.min_exp_ms) exp_ms = lim.min_exp_ms;
        iso_f = (double)lim.base_iso;
    } else if (target_e <= stage2_cap) {
        exp_ms = lim.max_exp_ms;
        iso_f = target_e / lim.max_exp_ms;
    } else {
        exp_ms = lim.max_exp_ms;
        iso_f = (double)lim.max_iso;
        boost_f = (target_e / stage2_cap) * 100.0;
        if (boost_f < 100.0) boost_f = 100.0;
        if (boost_f > (double)lim.max_boost) boost_f = (double)lim.max_boost;
    }

    int64_t exp_ns = (int64_t)(exp_ms * 1000000.0);
    if (exp_ns < sctx->hw_min_exp_ns) exp_ns = sctx->hw_min_exp_ns;
    if (exp_ns > sctx->hw_max_exp_ns) exp_ns = sctx->hw_max_exp_ns;

    int32_t iso = (int32_t)(iso_f + 0.5);
    if (iso < lim.min_iso) iso = lim.min_iso;
    if (iso > lim.max_iso) iso = lim.max_iso;

    int32_t boost = (int32_t)(boost_f + 0.5);
    if (boost < 100) boost = 100;
    if (boost > lim.max_boost) boost = lim.max_boost;

    *out_exp_ns = exp_ns;
    *out_iso = iso;
    *out_boost = boost;
}

static int apply_session_meta_controls(
    session_ctx_t *sctx,
    int want_night_active,
    int64_t want_exp_ns,
    int32_t want_iso,
    int32_t want_boost) {
    if (!sctx || !sctx->initial_meta || !g_hal_md_set_u8 || !g_hal_md_set_i32 || !g_hal_md_set_i64) {
        return -1;
    }
    if (g_night_mode != NIGHT_MODE_OFF) {
        uint8_t nr_hq = 2; /* ANDROID_NOISE_REDUCTION_MODE_HIGH_QUALITY */
        if (g_hal_md_set_u8(sctx->initial_meta, TAG_NOISE_REDUCTION_MODE, &nr_hq, 1) != 0) {
            fprintf(stderr, "headless-camera-worker: warning: cam=%u failed to set NOISE_REDUCTION_MODE=HQ\n",
                    sctx->logical_id);
        }
    }
    if (sctx->session_manual_focus) {
        if (!g_hal_md_set_f) {
            return -1;
        }
        uint8_t af_off = 0; /* ANDROID_CONTROL_AF_MODE_OFF */
        float fd = sctx->session_focus_distance;
        if (fd < 0.0f) fd = 0.0f;
        /* Set focus distance before disabling AF so a failed write never leaves AF off at the wrong distance. */
        if (g_hal_md_set_f(sctx->initial_meta, TAG_LENS_FOCUS_DISTANCE, &fd, 1) != 0 ||
            g_hal_md_set_u8(sctx->initial_meta, TAG_CONTROL_AF_MODE, &af_off, 1) != 0) {
            fprintf(stderr, "headless-camera-worker: cam=%u failed to set manual focus metadata\n",
                    sctx->logical_id);
            fflush(stderr);
            return -1;
        }
    }
    if (want_night_active) {
        uint8_t ae_off = 0;
        int64_t fd_ns = want_exp_ns + 5000000LL;
        if (g_hal_md_set_i64(sctx->initial_meta, TAG_SENSOR_EXPOSURE_TIME, &want_exp_ns, 1) != 0 ||
            g_hal_md_set_i64(sctx->initial_meta, TAG_SENSOR_FRAME_DURATION, &fd_ns, 1) != 0 ||
            g_hal_md_set_i32(sctx->initial_meta, TAG_SENSOR_SENSITIVITY, &want_iso, 1) != 0 ||
            (sctx->hw_has_boost_range &&
             g_hal_md_set_i32(sctx->initial_meta, TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST, &want_boost, 1) != 0) ||
            g_hal_md_set_u8(sctx->initial_meta, TAG_CONTROL_AE_MODE, &ae_off, 1) != 0) {
            fprintf(stderr, "headless-camera-worker: cam=%u failed to set manual slow-shutter AE metadata\n",
                    sctx->logical_id);
            fflush(stderr);
            return -1;
        }
    } else {
        uint8_t ae_on = 1;
        int32_t ev = g_ev_comp;
        if (ev < sctx->hw_ev_min) ev = sctx->hw_ev_min;
        if (ev > sctx->hw_ev_max) ev = sctx->hw_ev_max;
        int32_t boost_1x = 100;
        if (g_hal_md_set_i32(sctx->initial_meta, TAG_CONTROL_AE_EXPOSURE_COMPENSATION, &ev, 1) != 0 ||
            (sctx->hw_has_boost_range &&
             g_hal_md_set_i32(sctx->initial_meta, TAG_CONTROL_POST_RAW_SENSITIVITY_BOOST, &boost_1x, 1) != 0) ||
            (sctx->def_fps_range[0] > 0 && sctx->def_fps_range[1] >= sctx->def_fps_range[0] &&
             g_hal_md_set_i32(sctx->initial_meta, TAG_CONTROL_AE_TARGET_FPS_RANGE, sctx->def_fps_range, 2) != 0) ||
            g_hal_md_set_u8(sctx->initial_meta, TAG_CONTROL_AE_MODE, &ae_on, 1) != 0) {
            fprintf(stderr, "headless-camera-worker: cam=%u failed to set HAL AE metadata\n",
                    sctx->logical_id);
            fflush(stderr);
            return -1;
        }
    }
    sctx->night_active = want_night_active;
    sctx->cur_exp_ns = want_exp_ns;
    sctx->cur_iso = want_iso;
    sctx->cur_boost = want_boost;
    __sync_lock_test_and_set(&sctx->night_converged_state, 0ULL);
    __sync_lock_test_and_set(&sctx->settings_epoch_fn, sctx->frame_number + 1U);
    sctx->meta_dirty = 1;
    return 0;
}

static void update_session_night_controller(session_ctx_t *sctx) {
    if (g_night_mode == NIGHT_MODE_OFF || !sctx || sctx->n_streams <= 0) {
        return;
    }

    uint32_t hi_fn = sctx->frame_number;
    uint32_t lo_fn = sctx->settings_epoch_fn;
    if (sctx->last_eval_frame_num >= lo_fn) {
        lo_fn = sctx->last_eval_frame_num + 1U;
    }
    if (lo_fn == 0U) {
        lo_fn = 1U;
    }
    if (hi_fn < lo_fn) {
        return;
    }
    if (hi_fn - lo_fn >= (uint32_t)TELEMETRY_RING_SLOTS) {
        lo_fn = hi_fn - (uint32_t)TELEMETRY_RING_SLOTS + 1U;
    }

    /* Snapshot logical + physical result telemetry rings atomically under res_lock. */
    res_meta_slot_t res_snap[TELEMETRY_RING_SLOTS];
    res_meta_slot_t phys_snap[MAX_STREAMS][TELEMETRY_RING_SLOTS];
    int seen_phys[MAX_STREAMS];
    while (__sync_lock_test_and_set(&sctx->res_lock, 1)) {
        __asm__ volatile("yield" ::: "memory");
    }
    memcpy(res_snap, sctx->res_ring, sizeof(res_snap));
    for (int j = 0; j < sctx->n_streams; j++) {
        stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
        memcpy(phys_snap[j], sc->phys_res_ring, sizeof(phys_snap[j]));
        seen_phys[j] = sc->seen_phys_meta;
    }
    __sync_lock_release(&sctx->res_lock);

    meter_slot_t meter_snap[MAX_STREAMS][TELEMETRY_RING_SLOTS];
    for (int j = 0; j < sctx->n_streams; j++) {
        stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
        while (__sync_lock_test_and_set(&sc->meter_lock, 1)) {
            __asm__ volatile("yield" ::: "memory");
        }
        memcpy(meter_snap[j], sc->meter_ring, sizeof(meter_snap[j]));
        __sync_lock_release(&sc->meter_lock);
    }

    /* Find the newest capture frame_number present in telemetry AND every stream in this session. */
    int want_ae = sctx->night_active ? 0 : 1;
    uint32_t eval_fn = 0;
    for (uint32_t fn = hi_fn; fn >= lo_fn; fn--) {
        const res_meta_slot_t *rs = &res_snap[fn % TELEMETRY_RING_SLOTS];
        if (rs->fn != fn || (rs->mask & 0x0BU) != 0x0BU || rs->ae_mode != want_ae) {
            if (fn == lo_fn) break;
            continue;
        }
        int all_streams_match = 1;
        for (int j = 0; j < sctx->n_streams; j++) {
            stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
            if (meter_snap[j][fn % TELEMETRY_RING_SLOTS].fn != fn) {
                all_streams_match = 0;
                break;
            }
            if (sc->is_physical) {
                const res_meta_slot_t *ps = &phys_snap[j][fn % TELEMETRY_RING_SLOTS];
                int has_phys_exp = (ps->fn == fn && (ps->mask & 0x03U) == 0x03U);
                if (!has_phys_exp && (seen_phys[j] || fn + 2U > hi_fn)) {
                    all_streams_match = 0;
                    break;
                }
            }
        }
        if (all_streams_match) {
            eval_fn = fn;
            break;
        }
        if (fn == lo_fn) break;
    }
    if (eval_fn == 0) {
        return;
    }

    eff_night_limits_t lim;
    compute_effective_night_limits(sctx, &lim);

    const res_meta_slot_t *matched_res = &res_snap[eval_fn % TELEMETRY_RING_SLOTS];
    int32_t log_boost = (matched_res->mask & 0x04U) ? matched_res->boost : 100;
    if (log_boost < 100) log_boost = 100;

    uint32_t luma[MAX_STREAMS];
    int64_t s_exp[MAX_STREAMS];
    int32_t s_iso[MAX_STREAMS];
    int32_t s_boost[MAX_STREAMS];
    double s_e[MAX_STREAMS];
    uint32_t max_luma = 0;
    uint32_t max_bright = 0;
    int bright_idx = 0;
    int dark_idx = 0;

    double fallback_cur_e = (sctx->cur_exp_ns > 0 && sctx->cur_iso > 0)
        ? (((double)sctx->cur_exp_ns / 1000000.0) * (double)sctx->cur_iso *
           ((double)(sctx->cur_boost >= 100 ? sctx->cur_boost : 100) / 100.0))
        : (66.7 * (double)lim.base_iso);

    for (int j = 0; j < sctx->n_streams; j++) {
        stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
        const meter_slot_t *ms = &meter_snap[j][eval_fn % TELEMETRY_RING_SLOTS];
        luma[j] = ms->mean_y;
        if (ms->mean_y > max_luma) max_luma = ms->mean_y;
        if (ms->bright_pct > max_bright) max_bright = ms->bright_pct;

        const res_meta_slot_t *ps = &phys_snap[j][eval_fn % TELEMETRY_RING_SLOTS];
        int use_phys = (sc->is_physical && ps->fn == eval_fn && (ps->mask & 0x03U) == 0x03U);
        s_exp[j] = use_phys ? ps->exp_ns : matched_res->exp_ns;
        s_iso[j] = use_phys ? ps->iso : matched_res->iso;
        s_boost[j] = (use_phys && (ps->mask & 0x04U)) ? ps->boost : log_boost;
        if (s_boost[j] < 100) s_boost[j] = 100;
        if (s_iso[j] < sctx->hw_min_iso) s_iso[j] = lim.base_iso;
        s_e[j] = (s_exp[j] > 0 && s_iso[j] > 0)
            ? (((double)s_exp[j] / 1000000.0) * (double)s_iso[j] * ((double)s_boost[j] / 100.0))
            : fallback_cur_e;
        if (s_e[j] < 1.0) s_e[j] = 1.0;
    }
    if (sctx->n_streams == 2) {
        if (luma[1] > luma[0]) {
            bright_idx = 1;
            dark_idx = 0;
        } else {
            bright_idx = 0;
            dark_idx = 1;
        }
    }

    sctx->last_eval_frame_num = eval_fn;

    /* Highlight-safe multi-stream blend: 75% brighter stream, 25% darker stream. */
    double eff_luma = (sctx->n_streams == 1)
        ? (double)luma[0]
        : (0.75 * (double)luma[bright_idx] + 0.25 * (double)luma[dark_idx]);
    double blended_e = (sctx->n_streams == 1)
        ? s_e[0]
        : (0.75 * s_e[bright_idx] + 0.25 * s_e[dark_idx]);
    double target = (double)g_night_target_luma;
    double dark_thresh = 0.0, night_lo = 0.0, night_hi = 0.0;
    compute_luma_thresholds(target, &dark_thresh, &night_lo, &night_hi);

    int64_t rexp = s_exp[bright_idx];
    int32_t riso = s_iso[bright_idx];
    int32_t rbst = s_boost[bright_idx];

    if (!sctx->night_active) {
        /* NIGHT_MODE_AUTO in DAY_HAL_AE: watch for Google AE pegging at dark floor. */
        if (g_night_mode != NIGHT_MODE_AUTO) {
            return;
        }

        int64_t hal_floor_ns = (sctx->def_fps_range[0] > 0)
            ? (900000000LL / (int64_t)sctx->def_fps_range[0])
            : 60000000LL;
        if (hal_floor_ns > 60000000LL) hal_floor_ns = 60000000LL;
        if (hal_floor_ns < 28000000LL) hal_floor_ns = 28000000LL;

        int hal_pegged = (rexp >= 60000000LL) ||
                         (rexp >= hal_floor_ns && riso >= lim.base_iso) ||
                         (rexp >= 30000000LL && riso >= lim.base_iso && rbst >= lim.max_boost);

        int dark_scene = (eff_luma < dark_thresh && max_bright < 15U);

        if (!dark_scene) {
            sctx->day_bright_streak++;
            if (sctx->day_bright_streak >= 6) {
                uint32_t ep = __sync_fetch_and_add(&sctx->settings_epoch_fn, 0U);
                __sync_lock_test_and_set(&sctx->night_converged_state, PACK_CONV_STATE(ep ? ep : 1U, CONV_MODE_DAY_BRIGHT));
            }
        } else {
            sctx->day_bright_streak = 0;
            __sync_lock_test_and_set(&sctx->night_converged_state, 0ULL);
        }

        if (hal_pegged && dark_scene) {
            sctx->dark_streak++;
        } else if (sctx->dark_streak > 0) {
            sctx->dark_streak--;
        }

        /* Sustained-underexposure fallback when HAL AE stalls below its nominal floor/boost limits. */
        int hal_stalled = (sctx->prev_hal_exp_ns > 0) &&
                          (rexp <= sctx->prev_hal_exp_ns + sctx->prev_hal_exp_ns / 20LL) &&
                          (riso <= sctx->prev_hal_iso + sctx->prev_hal_iso / 20) &&
                          (rbst <= sctx->prev_hal_boost + 10);
        if (dark_scene && hal_stalled) {
            sctx->underexp_streak++;
        } else if (!dark_scene) {
            sctx->underexp_streak = 0;
        } else if (sctx->underexp_streak > 0) {
            sctx->underexp_streak--;
        }
        sctx->prev_hal_exp_ns = rexp;
        sctx->prev_hal_iso = riso;
        sctx->prev_hal_boost = rbst;

        if (sctx->dark_streak >= 8 || sctx->underexp_streak >= 24) {
            double cur_e = (rexp >= 60000000LL && blended_e < 66.7 * (double)lim.base_iso)
                ? (66.7 * (double)lim.base_iso)
                : (blended_e * 1.25);
            if (cur_e < lim.e_min) cur_e = lim.e_min;
            if (cur_e > lim.e_max) cur_e = lim.e_max;
            int64_t next_exp = 0;
            int32_t next_iso = 0;
            int32_t next_boost = 100;
            split_night_exposure(sctx, cur_e, &next_exp, &next_iso, &next_boost);
            if (apply_session_meta_controls(sctx, 1, next_exp, next_iso, next_boost) == 0) {
                sctx->dark_streak = 0;
                sctx->underexp_streak = 0;
                sctx->bright_streak = 0;
                sctx->day_bright_streak = 0;
                sctx->prev_hal_exp_ns = 0;
                sctx->prev_hal_iso = 0;
                sctx->prev_hal_boost = 0;
                sctx->frames_since_adjust = 0;
                sctx->night_entry_hal_e = blended_e;
                for (int j = 0; j < sctx->n_streams; j++) {
                    sctx->night_entry_stream_e[j] = s_e[j];
                }
                sctx->night_exposure_e = cur_e;
                fprintf(stderr,
                        "headless-camera-worker: [night cam=%u] entering slow-shutter AE (luma=%.1f -> exp=%.1fms iso=%d boost=%d%%)\n",
                        sctx->logical_id, eff_luma, (double)sctx->cur_exp_ns / 1000000.0,
                        sctx->cur_iso, sctx->cur_boost);
                fflush(stderr);
            }
        }
        return;
    }

    /* NIGHT_SLOW_AE active: allow 2-3 frames pipeline latency between updates unless sudden flash. */
    sctx->frames_since_adjust++;
    int emergency_bright = (max_luma >= 210U);
    if (!emergency_bright && sctx->frames_since_adjust < 3U) {
        return;
    }
    sctx->frames_since_adjust = 0;

    double ratio = 1.0;
    if (emergency_bright) {
        ratio = 0.55;
    } else if (max_bright >= 15U) {
        ratio = 0.85;
    } else if (eff_luma < night_lo && max_bright < 12U) {
        double raw_r = target / (eff_luma > 3.0 ? eff_luma : 3.0);
        ratio = 1.0 + 0.5 * (raw_r - 1.0);
        if (ratio < 1.03) ratio = 1.03;
        if (ratio > 1.30) ratio = 1.30;
    } else if (eff_luma > night_hi) {
        double raw_r = target / (eff_luma > 3.0 ? eff_luma : 3.0);
        ratio = 1.0 + 0.5 * (raw_r - 1.0);
        if (ratio < 0.75) ratio = 0.75;
        if (ratio > 0.97) ratio = 0.97;
    }

    double new_e = sctx->night_exposure_e;
    if (ratio != 1.0) {
        new_e = sctx->night_exposure_e * ratio;
        if (new_e < lim.e_min) new_e = lim.e_min;
        if (new_e > lim.e_max) new_e = lim.e_max;
    }

    int64_t next_exp = 0;
    int32_t next_iso = 0;
    int32_t next_boost = 100;
    split_night_exposure(sctx, new_e, &next_exp, &next_iso, &next_boost);

    /* Daylight handoff in NIGHT_MODE_AUTO only when scene brightness has risen enough for HAL AE
     * to reach target without re-stalling at its entry exposure, or when sustained over-target
     * metering occurs at the minimum night exposure floor, and exposure fits under 15 fps floor. */
    if (g_night_mode == NIGHT_MODE_AUTO) {
        double pred_luma[MAX_STREAMS];
        for (int j = 0; j < sctx->n_streams; j++) {
            double ref_e = (sctx->night_entry_stream_e[j] > 0.0)
                ? sctx->night_entry_stream_e[j]
                : sctx->night_entry_hal_e;
            pred_luma[j] = (ref_e > 0.0) ? ((double)luma[j] * (ref_e / s_e[j])) : (double)luma[j];
        }
        double pred_hal_luma = (sctx->n_streams == 1)
            ? pred_luma[0]
            : (0.75 * pred_luma[bright_idx] + 0.25 * pred_luma[dark_idx]);

        int at_min_overexposed = (new_e <= lim.e_min * 1.02) &&
                                 (ratio < 1.0 || emergency_bright || max_bright >= 15U || eff_luma > night_hi);
        int scene_brightened_for_hal = 1;
        if (sctx->night_entry_hal_e > 0.0) {
            scene_brightened_for_hal =
                at_min_overexposed ||
                ((pred_hal_luma >= target) &&
                 (new_e <= sctx->night_entry_hal_e * 0.90 || eff_luma >= (target + 25.0) || emergency_bright));
        }
        int scene_lit = (eff_luma >= night_lo) || emergency_bright || (max_bright >= 15U);
        if (next_exp <= 55000000LL && next_iso <= lim.base_iso && next_boost <= 100 &&
            ratio <= 1.0 && scene_lit && scene_brightened_for_hal) {
            sctx->bright_streak += emergency_bright ? 4 : 1;
        } else if (sctx->bright_streak > 0) {
            sctx->bright_streak--;
        }
        if (sctx->bright_streak >= 8) {
            if (apply_session_meta_controls(sctx, 0, 0, 0, 100) == 0) {
                sctx->bright_streak = 0;
                sctx->dark_streak = 0;
                sctx->underexp_streak = 0;
                sctx->day_bright_streak = 0;
                sctx->prev_hal_exp_ns = 0;
                sctx->prev_hal_iso = 0;
                sctx->prev_hal_boost = 0;
                sctx->night_entry_hal_e = 0.0;
                for (int j = 0; j < MAX_STREAMS; j++) {
                    sctx->night_entry_stream_e[j] = 0.0;
                }
                fprintf(stderr,
                        "headless-camera-worker: [night cam=%u] returning to HAL auto-exposure (luma=%.1f)\n",
                        sctx->logical_id, eff_luma);
                fflush(stderr);
                return;
            }
        }
    }

    if (next_exp != sctx->cur_exp_ns || next_iso != sctx->cur_iso || next_boost != sctx->cur_boost) {
        if (apply_session_meta_controls(sctx, 1, next_exp, next_iso, next_boost) == 0) {
            sctx->night_exposure_e = new_e;
        }
    } else {
        sctx->night_exposure_e = new_e;
        if (sctx->bright_streak > 0) {
            __sync_lock_test_and_set(&sctx->night_converged_state, 0ULL);
        } else {
            int conv_mode = CONV_MODE_NIGHT_TARGET;
            if (ratio > 1.0) {
                conv_mode = CONV_MODE_NIGHT_SAT_MAX;
            } else if (ratio < 1.0) {
                conv_mode = CONV_MODE_NIGHT_SAT_MIN;
            }
            uint32_t ep = __sync_fetch_and_add(&sctx->settings_epoch_fn, 0U);
            __sync_lock_test_and_set(&sctx->night_converged_state, PACK_CONV_STATE(ep ? ep : 1U, conv_mode));
        }
    }
}

/* Dedicated per-session submission loop so synchronous ProcessCaptureRequest calls
 * on one logical camera session can never stall another independent logical session. */
static void session_submit_loop(session_ctx_t *sctx) {
    uint64_t next_submit_ns = monotonic_ns();
    uint64_t submit_count = 0;

    while (!g_stop && !session_targets_met(sctx)) {
        uint64_t frame_interval_ns = session_frame_interval_ns(sctx, g_base_interval_ns);
        if (submit_count >= (uint64_t)g_warmup) {
            uint64_t now = monotonic_ns();
            while (!g_stop && !session_targets_met(sctx) && now < next_submit_ns) {
                uint64_t rem_us = (next_submit_ns - now) / 1000ULL;
                if (rem_us > 20000ULL) {
                    rem_us = 20000ULL;
                }
                usleep((unsigned)rem_us);
                now = monotonic_ns();
            }
            if (g_stop || session_targets_met(sctx)) {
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

        update_session_night_controller(sctx);

        uint8_t buf_idxs[MAX_STREAMS];
        int acquired = 0;
        for (int j = 0; j < sctx->n_streams; j++) {
            stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
            if (take_buffer_token(sctx, sc, &buf_idxs[j]) != 0) {
                for (int r = 0; r < acquired; r++) {
                    return_buffer_token(&g_streams[sctx->stream_indices[r]], buf_idxs[r]);
                }
                acquired = -1;
                break;
            }
            acquired++;
        }
        if (acquired < 0 || g_stop || session_targets_met(sctx)) {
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
        void *phys_buckets[8];
        libcxx_hash_node_t phys_nodes[MAX_STREAMS];
        uint32_t phys_ids[MAX_STREAMS];
        void *phys_metas[MAX_STREAMS];
        int n_phys_entries = 0;
        if (sctx->use_phys_focus) {
            for (int j = 0; j < sctx->n_streams; j++) {
                stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                if (sc->is_physical && sc->phys_focus_meta) {
                    phys_ids[n_phys_entries] = sc->physical_id;
                    phys_metas[n_phys_entries] = sc->phys_focus_meta;
                    n_phys_entries++;
                }
            }
        }
        memset(&req, 0, sizeof(req));
        populate_capture_req_focus_meta(
            &req,
            sctx->frame_number,
            sctx->use_phys_focus,
            sctx->meta_dirty,
            sctx->initial_meta,
            n_phys_entries,
            phys_ids,
            phys_metas,
            phys_buckets,
            8,
            phys_nodes);
        sctx->meta_dirty = 0;
        req.output_buffers.begin = sbs;
        req.output_buffers.end = sbs + sctx->n_streams;
        req.output_buffers.cap = sbs + sctx->n_streams;

        cpp_vec_t rvec = { &req, &req + 1, &req + 1 };
        uint32_t num_proc = 0;
        int rc = g_proc_req(sctx->sess, &rvec, &num_proc);
        if (rc != 0 || num_proc != 1) {
            fprintf(stderr, "headless-camera-worker: ProcessCaptureRequest(cam=%u, fn=%u) failed rc=%d\n",
                    sctx->logical_id, sctx->frame_number, rc);
            fflush(stderr);
            for (int j = 0; j < sctx->n_streams; j++) {
                return_buffer_token(&g_streams[sctx->stream_indices[j]], buf_idxs[j]);
            }
            g_submit_failed = 1;
            g_stop = 1;
            break;
        }
        submit_count++;
    }
}

static void *session_submit_thread(void *arg) {
    session_submit_loop((session_ctx_t *)arg);
    return NULL;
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
        } else if (strcmp(argv[i], "--wait-night-converge") == 0) {
            g_wait_night_converge = 1;
        } else if (strcmp(argv[i], "--night-mode") == 0 && i + 1 < argc) {
            const char *nm = argv[++i];
            if (strcmp(nm, "off") == 0) {
                g_night_mode = NIGHT_MODE_OFF;
            } else if (strcmp(nm, "auto") == 0) {
                g_night_mode = NIGHT_MODE_AUTO;
            } else if (strcmp(nm, "on") == 0) {
                g_night_mode = NIGHT_MODE_ON;
            } else {
                fprintf(stderr, "headless-camera-worker: invalid --night-mode '%s' (expected off|auto|on)\n", nm);
                return 2;
            }
        } else if (strcmp(argv[i], "--max-exposure-ms") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_max_exposure_ms) != 0 || g_max_exposure_ms < 33 || g_max_exposure_ms > 500) {
                fprintf(stderr, "headless-camera-worker: invalid --max-exposure-ms (33..500)\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--max-iso") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_max_iso) != 0 || g_max_iso < 400 || g_max_iso > 10000) {
                fprintf(stderr, "headless-camera-worker: invalid --max-iso (400..10000)\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--night-target-luma") == 0 && i + 1 < argc) {
            if (parse_u32(argv[++i], &g_night_target_luma) != 0 || g_night_target_luma < 20 || g_night_target_luma > 180) {
                fprintf(stderr, "headless-camera-worker: invalid --night-target-luma (20..180)\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--ev-comp") == 0 && i + 1 < argc) {
            if (parse_i32(argv[++i], &g_ev_comp) != 0 || g_ev_comp < -24 || g_ev_comp > 24) {
                fprintf(stderr, "headless-camera-worker: invalid --ev-comp (-24..24)\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--focus-distance") == 0 && i + 1 < argc) {
            const char *farg = argv[++i];
            if (parse_focus_distance_arg(farg) != 0) {
                fprintf(stderr, "headless-camera-worker: invalid --focus-distance '%s' (expected 0, 0.000001..15.0, auto, or SPEC=D|auto,...)\n", farg);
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
        /* Bind parsed --focus-distance settings onto active streams before opening HAL/ISP. */
        g_focus_any_manual = 0;
        for (int i = 0; i < g_num_streams; i++) {
            g_streams[i].focus_mode = g_focus_has_global ? g_focus_global_mode : FOCUS_MODE_AUTO;
            g_streams[i].focus_distance = g_focus_has_global ? g_focus_global_distance : 0.0f;
            g_streams[i].focus_explicit = 0;
        }
        if (!g_focus_has_global && g_num_focus_entries > 0) {
            for (int k = 0; k < g_num_focus_entries; k++) {
                int matched = -1;
                for (int i = 0; i < g_num_streams; i++) {
                    if (g_streams[i].logical_id == g_focus_entries[k].logical_id &&
                        g_streams[i].is_physical == g_focus_entries[k].is_physical &&
                        g_streams[i].physical_id == g_focus_entries[k].physical_id) {
                        matched = i;
                        break;
                    }
                }
                if (matched < 0) {
                    if (g_focus_entries[k].is_physical) {
                        fprintf(stderr, "headless-camera-worker: --focus-distance target %u.%u does not match any active stream\n",
                                g_focus_entries[k].logical_id, g_focus_entries[k].physical_id);
                    } else {
                        fprintf(stderr, "headless-camera-worker: --focus-distance target %u does not match any active stream\n",
                                g_focus_entries[k].logical_id);
                    }
                    return 2;
                }
                g_streams[matched].focus_mode = g_focus_entries[k].mode;
                g_streams[matched].focus_distance = g_focus_entries[k].distance;
                g_streams[matched].focus_explicit = 1;
            }
        }
        for (int i = 0; i < g_num_streams; i++) {
            if (g_streams[i].focus_mode == FOCUS_MODE_MANUAL) {
                g_focus_any_manual = 1;
            }
        }
    }

    /* Install clean shutdown handlers (SIGINT, SIGTERM) for streaming and ignore SIGPIPE.
     * In --list-cameras mode, keep default SIGINT/SIGTERM so cancellation exits immediately. */
    bionic_sigaction_t sa;
    memset(&sa, 0, sizeof(sa));
    if (!list_cameras) {
        sa.sa_handler = on_signal;
        sigaction(SIGINT, &sa, NULL);
        sigaction(SIGTERM, &sa, NULL);
    }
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
    void *prov_create_ep = NULL;
    if (!prov_create) {
        prov_create_ep = dlsym(
            hg,
            "_ZN7android17google_camera_hal14CameraProvider6CreateERKNS0_11EntryPointsE");
    }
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

    if (!create_hwl || (!prov_create && !prov_create_ep) || !create_dev || !create_sess || !set_cb ||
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
    if (prov_create) {
        call_x8_1arg(prov_create, &hwl, &prov);
    } else {
        libcxx_func_t eps[3];
        memset(eps, 0, sizeof(eps));
        eps[0].vptr = &g_ep_hwl_vt;
        eps[0].f_ptr = &eps[0];
        g_pending_hwl = hwl;
        call_x8_1arg(prov_create_ep, eps, &prov);
    }
    if (!prov) {
        fprintf(stderr, "headless-camera-worker: CameraProvider::Create failed\n");
        return 13;
    }

    void *hcm = dlopen("libcamera_metadata.so", RTLD_NOW);
    void *hgu = dlopen("/apex/com.google.pixel.camera.hal/lib64/libgooglecamerahalutils.so", RTLD_NOW);
    g_md_count = hcm ? (size_t (*)(const void *))dlsym(hcm, "get_camera_metadata_entry_count") : NULL;
    g_md_ro_entry = hcm ? (int (*)(const void *, size_t, cam_md_entry_t *))dlsym(hcm, "get_camera_metadata_ro_entry") : NULL;
    g_md_find_ro = hcm ? (int (*)(const void *, uint32_t, cam_md_entry_t *))dlsym(hcm, "find_camera_metadata_ro_entry") : NULL;
    g_md_tag_name = hcm ? (const char *(*)(uint32_t))dlsym(hcm, "get_camera_metadata_tag_name") : NULL;
    g_hal_md_raw = hgu ? (const void *(*)(const void *))dlsym(
                             hgu, "_ZNK7android17google_camera_hal17HalCameraMetadata20GetRawCameraMetadataEv")
                       : NULL;
    g_hal_md_create = hgu ? dlsym(
                                hgu, "_ZN7android17google_camera_hal17HalCameraMetadata6CreateEmm")
                          : NULL;
    g_hal_md_set_u8 = hgu ? (int (*)(void *, uint32_t, const uint8_t *, uint32_t))dlsym(
                                hgu, "_ZN7android17google_camera_hal17HalCameraMetadata3SetEjPKhj")
                          : NULL;
    g_hal_md_set_i32 = hgu ? (int (*)(void *, uint32_t, const int32_t *, uint32_t))dlsym(
                                 hgu, "_ZN7android17google_camera_hal17HalCameraMetadata3SetEjPKij")
                           : NULL;
    g_hal_md_set_i64 = hgu ? (int (*)(void *, uint32_t, const int64_t *, uint32_t))dlsym(
                                 hgu, "_ZN7android17google_camera_hal17HalCameraMetadata3SetEjPKlj")
                           : NULL;
    g_hal_md_set_f = hgu ? (int (*)(void *, uint32_t, const float *, uint32_t))dlsym(
                               hgu, "_ZN7android17google_camera_hal17HalCameraMetadata3SetEjPKfj")
                         : NULL;

    if ((g_night_mode != NIGHT_MODE_OFF || g_ev_comp != 0 || g_focus_any_manual) &&
        (!g_hal_md_raw || !g_hal_md_set_u8 || !g_hal_md_set_i32 || !g_hal_md_set_i64 || !g_hal_md_set_f)) {
        fprintf(stderr, "headless-camera-worker: missing HalCameraMetadata::Set symbols required for exposure/focus control\n");
        return 11;
    }

    if (list_cameras) {
        size_t (*cnt_md)(const void *) = g_md_count;
        int (*get_md)(const void *, size_t, cam_md_entry_t *) = g_md_ro_entry;
        const char *(*name_md)(uint32_t) = g_md_tag_name;
        const void *(*get_raw)(const void *) = g_hal_md_raw;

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

    /* Open devices, query lens capabilities, configure sessions, and prepare per-stream focus. */
    for (int s = 0; s < g_num_sessions; s++) {
        session_ctx_t *sctx = &g_sessions[s];
        int rc = create_dev(prov, sctx->logical_id, &sctx->dev);
        if (rc != 0 || !sctx->dev) {
            fprintf(stderr, "headless-camera-worker: CreateCameraDevice(%u) failed rc=%d\n",
                    sctx->logical_id, rc);
            _exit(17);
        }

        /* Initialize conservative hardware exposure/focus bounds and refine from camera characteristics
         * BEFORE ConfigureStreams so focus limits are validated fail-fast and Lyric multicam
         * lead/follower selection is known prior to stream graph creation. */
        sctx->hw_min_iso = 50;
        sctx->hw_max_iso = 10000;
        sctx->hw_max_analog_iso = 700;
        sctx->hw_min_exp_ns = 100000LL;
        sctx->hw_max_exp_ns = 500000000LL;
        sctx->hw_ev_min = -24;
        sctx->hw_ev_max = 24;
        sctx->hw_max_boost = 100;
        sctx->hw_has_boost_range = 0;
        sctx->hw_has_adjustable_focus = 0;
        sctx->hw_max_diopters = 0.0f;
        sctx->def_fps_range[0] = 15;
        sctx->def_fps_range[1] = 30;
        sctx->settings_epoch_fn = 1U;
        sctx->use_phys_focus = 0;
        sctx->session_manual_focus = 0;
        sctx->session_focus_distance = 0.0f;

        if (g_hal_md_raw) {
            int has_logical_stream = 0;
            for (int j = 0; j < sctx->n_streams; j++) {
                if (!g_streams[sctx->stream_indices[j]].is_physical) {
                    has_logical_stream = 1;
                }
            }
            if (get_chars) {
                void *cmeta = NULL;
                if (get_chars(sctx->dev, &cmeta) == 0 && cmeta) {
                    const void *craw = g_hal_md_raw(cmeta);
                    merge_session_hw_limits(sctx, craw, has_logical_stream || !get_pchars);
                    cam_md_entry_t me;
                    int caps_known = 0;
                    int has_adj = 0;
                    float mfd = 0.0f;
                    if (craw && md_find_tag(craw, TAG_LENS_INFO_MIN_FOCUS_DISTANCE, &me) == 0 &&
                        me.count >= 1 && me.data.f) {
                        caps_known = 1;
                        if (me.data.f[0] > 0.0f) {
                            has_adj = 1;
                            mfd = me.data.f[0];
                        }
                    }
                    for (int j = 0; j < sctx->n_streams; j++) {
                        stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                        if (!sc->is_physical) {
                            sc->hw_focus_caps_known = caps_known;
                            sc->hw_has_adjustable_focus = has_adj;
                            sc->hw_max_diopters = mfd;
                        }
                    }
                }
            }
            if (get_pchars) {
                for (int j = 0; j < sctx->n_streams; j++) {
                    stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                    if (sc->is_physical) {
                        void *pmeta = NULL;
                        if (get_pchars(sctx->dev, sc->physical_id, &pmeta) == 0 && pmeta) {
                            const void *praw = g_hal_md_raw(pmeta);
                            merge_session_hw_limits(sctx, praw, 1);
                            cam_md_entry_t pe;
                            if (praw && md_find_tag(praw, TAG_LENS_INFO_MIN_FOCUS_DISTANCE, &pe) == 0 &&
                                pe.count >= 1 && pe.data.f) {
                                sc->hw_focus_caps_known = 1;
                                if (pe.data.f[0] > 0.0f) {
                                    sc->hw_has_adjustable_focus = 1;
                                    sc->hw_max_diopters = pe.data.f[0];
                                }
                            }
                            if (praw && md_find_tag(praw, TAG_LENS_INFO_AVAILABLE_FOCAL_LENGTHS, &pe) == 0 &&
                                pe.count >= 1 && pe.data.f) {
                                sc->hw_focal_length_mm = pe.data.f[0];
                            }
                        }
                    }
                }
            }
        }

        /* Validate requested focus distance(s) against hardware lens min_focus_distance. */
        if (g_focus_has_global) {
            if (g_focus_global_mode == FOCUS_MODE_MANUAL && g_focus_global_distance > 0.0f) {
                if (!sctx->hw_has_adjustable_focus) {
                    fprintf(stderr,
                            "headless-camera-worker: cam=%u has only fixed-focus lens(es); cannot honor --focus-distance %.6f\n",
                            sctx->logical_id, (double)g_focus_global_distance);
                    _exit(2);
                }
                if (g_focus_global_distance > sctx->hw_max_diopters) {
                    fprintf(stderr,
                            "headless-camera-worker: --focus-distance %.6f exceeds cam=%u maximum %.6f diopters\n",
                            (double)g_focus_global_distance, sctx->logical_id, (double)sctx->hw_max_diopters);
                    _exit(2);
                }
            }
        } else {
            for (int j = 0; j < sctx->n_streams; j++) {
                stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                if (sc->focus_mode == FOCUS_MODE_MANUAL && sc->focus_distance > 0.0f) {
                    if (!sc->hw_focus_caps_known) {
                        if (sc->is_physical) {
                            fprintf(stderr,
                                    "headless-camera-worker: cannot determine focus capability for camera %u.%u; cannot honor --focus-distance %.6f\n",
                                    sc->logical_id, sc->physical_id, (double)sc->focus_distance);
                        } else {
                            fprintf(stderr,
                                    "headless-camera-worker: cannot determine focus capability for camera %u; cannot honor --focus-distance %.6f\n",
                                    sc->logical_id, (double)sc->focus_distance);
                        }
                        _exit(11);
                    }
                    if (!sc->hw_has_adjustable_focus) {
                        if (sc->is_physical) {
                            fprintf(stderr,
                                    "headless-camera-worker: camera %u.%u is fixed-focus; cannot honor --focus-distance %.6f\n",
                                    sc->logical_id, sc->physical_id, (double)sc->focus_distance);
                        } else {
                            fprintf(stderr,
                                    "headless-camera-worker: camera %u is fixed-focus; cannot honor --focus-distance %.6f\n",
                                    sc->logical_id, (double)sc->focus_distance);
                        }
                        _exit(2);
                    }
                    if (sc->focus_distance > sc->hw_max_diopters) {
                        if (sc->is_physical) {
                            fprintf(stderr,
                                    "headless-camera-worker: --focus-distance %.6f exceeds camera %u.%u maximum %.6f diopters\n",
                                    (double)sc->focus_distance, sc->logical_id, sc->physical_id,
                                    (double)sc->hw_max_diopters);
                        } else {
                            fprintf(stderr,
                                    "headless-camera-worker: --focus-distance %.6f exceeds camera %u maximum %.6f diopters\n",
                                    (double)sc->focus_distance, sc->logical_id, (double)sc->hw_max_diopters);
                        }
                        _exit(2);
                    }
                }
            }
        }

        /* Determine whether this session uses uniform logical manual focus or per-physical-camera
         * physical_camera_settings overrides. */
        if (sctx->n_streams == 1) {
            stream_ctx_t *sc0 = &g_streams[sctx->stream_indices[0]];
            if (sc0->focus_mode == FOCUS_MODE_MANUAL) {
                sctx->session_manual_focus = 1;
                sctx->session_focus_distance = sc0->focus_distance;
            }
        } else if (sctx->n_streams == 2) {
            stream_ctx_t *sc0 = &g_streams[sctx->stream_indices[0]];
            stream_ctx_t *sc1 = &g_streams[sctx->stream_indices[1]];
            int m0 = (sc0->focus_mode == FOCUS_MODE_MANUAL);
            int m1 = (sc1->focus_mode == FOCUS_MODE_MANUAL);
            if (g_focus_has_global && g_focus_global_mode == FOCUS_MODE_MANUAL) {
                sctx->session_manual_focus = 1;
                sctx->session_focus_distance = g_focus_global_distance;
            } else if (m0 && m1 && sc0->focus_distance == sc1->focus_distance) {
                sctx->session_manual_focus = 1;
                sctx->session_focus_distance = sc0->focus_distance;
            } else if (m0 || m1) {
                if (!g_hal_md_create) {
                    fprintf(stderr, "headless-camera-worker: missing HalCameraMetadata::Create symbol required for per-stream focus\n");
                    _exit(11);
                }
                /* When mixing Auto AF on one adjustable physical lens with manual focus on the
                 * other, lock Lyric's multicam lead camera to the Auto AF lens and follower to
                 * the manual lens so Auto AF never stalls copying the manual lens's diopter. */
                if (m0 != m1) {
                    stream_ctx_t *sc_auto = m0 ? sc1 : sc0;
                    stream_ctx_t *sc_man = m0 ? sc0 : sc1;
                    const multicam_roles_t *roles = NULL;
                    int rrc = resolve_mixed_multicam_roles(
                        sc_auto->is_physical,
                        sc_man->is_physical,
                        sc_auto->hw_focus_caps_known,
                        sc_auto->hw_has_adjustable_focus,
                        sc_auto->hw_focal_length_mm,
                        sc_man->hw_focal_length_mm,
                        &roles);
                    if (rrc == -1) {
                        fprintf(stderr,
                                "headless-camera-worker: cannot determine focus capability for auto stream %u.%u required for mixed per-stream focus\n",
                                sc_auto->logical_id, sc_auto->physical_id);
                        _exit(11);
                    }
                    if (rrc == -2) {
                        fprintf(stderr,
                                "headless-camera-worker: cannot resolve distinct Lyric lead/follower camera names for mixed per-stream focus (%u.%u focal=%.2fmm, %u.%u focal=%.2fmm)\n",
                                sc_auto->logical_id, sc_auto->physical_id, (double)sc_auto->hw_focal_length_mm,
                                sc_man->logical_id, sc_man->physical_id, (double)sc_man->hw_focal_length_mm);
                        _exit(2);
                    }
                    if (roles) {
                        __atomic_store_n(&g_multicam_roles, roles, __ATOMIC_RELEASE);
                    }
                }
                sctx->use_phys_focus = 1;
            }
        }

        rc = create_sess(sctx->dev, &sctx->sess);
        if (rc != 0 || !sctx->sess) {
            fprintf(stderr, "headless-camera-worker: CreateCameraDeviceSession(%u) failed rc=%d\n",
                    sctx->logical_id, rc);
            _exit(18);
        }

        for (int k = 0; k < 7; k++) {
            sctx->cbs[k].vptr = (k == 0) ? &g_res_vt : (k == 1 ? &g_batch_res_vt : &g_noop_vt);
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

        if (g_hal_md_raw) {
            cam_md_entry_t fe;
            const void *def_raw = g_hal_md_raw(sctx->initial_meta);
            if (def_raw && md_find_tag(def_raw, TAG_CONTROL_AE_TARGET_FPS_RANGE, &fe) == 0 &&
                fe.count >= 2 && fe.data.i32) {
                sctx->def_fps_range[0] = fe.data.i32[0];
                sctx->def_fps_range[1] = fe.data.i32[1];
            }
            /* Foldables (e.g. Pixel 10 Pro Fold) populate ANDROID_SCALER_ROTATE_AND_CROP=AUTO (4)
             * in default PREVIEW templates; Android CameraService normally resolves AUTO before
             * submitting to the HAL, and Lyric aborts if it receives raw AUTO (4). */
            if (def_raw && g_hal_md_set_u8 &&
                md_find_tag(def_raw, TAG_SCALER_ROTATE_AND_CROP, &fe) == 0 &&
                fe.count >= 1 && fe.data.u8 && fe.data.u8[0] > 3U) {
                uint8_t rot_none = 0; /* ANDROID_SCALER_ROTATE_AND_CROP_NONE */
                g_hal_md_set_u8(sctx->initial_meta, TAG_SCALER_ROTATE_AND_CROP, &rot_none, 1);
            }
        }

        if (sctx->use_phys_focus) {
            uint8_t af_off = 0; /* ANDROID_CONTROL_AF_MODE_OFF */
            for (int j = 0; j < sctx->n_streams; j++) {
                stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                if (sc->is_physical && sc->focus_mode == FOCUS_MODE_MANUAL) {
                    void *pm = NULL;
                    call_x8_2arg(g_hal_md_create, 16, 128, &pm);
                    if (!pm) {
                        fprintf(stderr, "headless-camera-worker: HalCameraMetadata::Create failed for camera %u.%u\n",
                                sc->logical_id, sc->physical_id);
                        _exit(22);
                    }
                    float fd = sc->focus_distance;
                    if (fd < 0.0f) fd = 0.0f;
                    if (g_hal_md_set_f(pm, TAG_LENS_FOCUS_DISTANCE, &fd, 1) != 0 ||
                        g_hal_md_set_u8(pm, TAG_CONTROL_AF_MODE, &af_off, 1) != 0) {
                        fprintf(stderr, "headless-camera-worker: failed to set per-stream focus metadata on camera %u.%u\n",
                                sc->logical_id, sc->physical_id);
                        _exit(22);
                    }
                    sc->phys_focus_meta = pm;
                }
            }
            fprintf(stderr, "headless-camera-worker: per-stream focus active on cam=%u", sctx->logical_id);
            const multicam_roles_t *active_roles = __atomic_load_n(&g_multicam_roles, __ATOMIC_ACQUIRE);
            if (active_roles) {
                fprintf(stderr, " (lead=%s follower=%s)", active_roles->lead, active_roles->follower);
            }
            for (int j = 0; j < sctx->n_streams; j++) {
                stream_ctx_t *sc = &g_streams[sctx->stream_indices[j]];
                if (sc->focus_mode == FOCUS_MODE_MANUAL) {
                    fprintf(stderr, " %u.%u=%.6gD", sc->logical_id, sc->physical_id, (double)sc->focus_distance);
                } else {
                    fprintf(stderr, " %u.%u=auto", sc->logical_id, sc->physical_id);
                }
            }
            fprintf(stderr, "\n");
            fflush(stderr);
        }

        if (g_night_mode == NIGHT_MODE_ON) {
            eff_night_limits_t lim;
            compute_effective_night_limits(sctx, &lim);
            double init_e = 150.0 * (double)lim.base_iso * 2.0;
            if (init_e < lim.e_min) init_e = lim.e_min;
            if (init_e > lim.e_max) init_e = lim.e_max;
            int64_t init_exp = 0;
            int32_t init_iso = 0;
            int32_t init_boost = 100;
            split_night_exposure(sctx, init_e, &init_exp, &init_iso, &init_boost);
            if (apply_session_meta_controls(sctx, 1, init_exp, init_iso, init_boost) != 0) {
                fprintf(stderr, "headless-camera-worker: failed to apply initial slow-shutter AE metadata on cam=%u\n",
                        sctx->logical_id);
                _exit(22);
            }
            sctx->night_exposure_e = init_e;
        } else if (g_night_mode == NIGHT_MODE_AUTO || g_ev_comp != 0 || sctx->session_manual_focus) {
            if (apply_session_meta_controls(sctx, 0, 0, 0, 100) != 0) {
                fprintf(stderr, "headless-camera-worker: failed to apply initial exposure/focus metadata on cam=%u\n",
                        sctx->logical_id);
                _exit(22);
            }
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

    g_proc_req = proc_req;
    g_base_interval_ns = 1000000000ULL / (uint64_t)fps;

    int thread_spawn_failed = 0;
    for (int s = 1; s < g_num_sessions; s++) {
        int trc = pthread_create(&g_sessions[s].submit_tid, NULL, session_submit_thread, &g_sessions[s]);
        if (trc != 0) {
            fprintf(stderr, "headless-camera-worker: pthread_create(cam=%u) failed rc=%d\n",
                    g_sessions[s].logical_id, trc);
            fflush(stderr);
            thread_spawn_failed = 1;
            g_submit_failed = 1;
            g_stop = 1;
            break;
        }
        g_sessions[s].submit_thread_started = 1;
    }

    if (!thread_spawn_failed && g_num_sessions > 0) {
        session_submit_loop(&g_sessions[0]);
    }

    for (int s = 1; s < g_num_sessions; s++) {
        if (g_sessions[s].submit_thread_started) {
            pthread_join(g_sessions[s].submit_tid, NULL);
        }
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
    } else if (g_submit_failed) {
        exit_code = 23;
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
    return exit_code;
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
