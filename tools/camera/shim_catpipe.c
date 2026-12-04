/*
 * Freestanding Bionic LD_PRELOAD interposer for libgoog_catpipe.so (VERS_1.0).
 *
 * Google's Camera HAL spawns CatNode SegmenterNode (type 11) for portrait
 * subject segmentation on the Edge TPU vendor service. Without Android's
 * EdgeTPU vendor binder daemon (and when reserving /dev/abrolhos for
 * user workloads like Frigate NVR), SegmenterNode aborts on a fatal
 * CHECK(static_segmenter != nullptr).
 *
 * This interposer wraps CatNodeCreate / CatNodeHALCallProcessFrame /
 * CatNodeDestroy so configured CatNode types (default: 11 = SegmenterNode)
 * gracefully no-op during frame processing while leaving ISP 3A, HDRNet,
 * and ALSC intact.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

#define RTLD_NOW 2
#define MAX_SKIP_HANDLES 64
#define MAX_SKIP_TYPES 16
#define DEFAULT_SEGMENTER_NODE_TYPE 11
#define INT_MAX_LL 2147483647

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern char *getenv(const char *name);

static void *g_catpipe = NULL;
static uint64_t (*g_real_create)(int) = NULL;
static int (*g_real_process_frame)(uint64_t, void *) = NULL;
static void (*g_real_destroy)(uint64_t) = NULL;

static uint64_t g_skip_handles[MAX_SKIP_HANDLES];
static int g_skip_types[MAX_SKIP_TYPES];
static int g_skip_type_count = 0;
static int g_skip_all = 0;
static int g_types_parsed = 0;

/* Simple atomic spinlock (GCC builtin) protecting handle table & init. */
static volatile int g_lock = 0;

static void lock_acquire(void) {
    while (__sync_lock_test_and_set(&g_lock, 1)) {
        __asm__ volatile("yield" ::: "memory");
    }
}

static void lock_release(void) {
    __sync_lock_release(&g_lock);
}

static void parse_skip_types_locked(void) {
    if (g_types_parsed) {
        return;
    }
    g_types_parsed = 1;
    const char *env = getenv("HEADLESS_CAMERA_SKIP_CAT_TYPES");
    if (!env || env[0] == '\0') {
        g_skip_types[0] = DEFAULT_SEGMENTER_NODE_TYPE;
        g_skip_type_count = 1;
        return;
    }
    if (env[0] == '-' && env[1] == '1' && env[2] == '\0') {
        g_skip_all = 1;
        return;
    }
    if (env[0] == 'n' && env[1] == 'o' && env[2] == 'n' && env[3] == 'e' && env[4] == '\0') {
        g_skip_type_count = 0;
        return;
    }
    const char *p = env;
    while (*p && g_skip_type_count < MAX_SKIP_TYPES) {
        while (*p == ',' || *p == ' ' || *p == '\t') {
            p++;
        }
        if (!*p) {
            break;
        }
        int val = 0;
        int has_digit = 0;
        int bad = 0;
        while (*p && *p != ',' && *p != ' ' && *p != '\t') {
            if (*p < '0' || *p > '9') {
                bad = 1;
            } else if (!bad) {
                int digit = *p - '0';
                if (val > (INT_MAX_LL - digit) / 10) {
                    bad = 1;
                } else {
                    val = val * 10 + digit;
                    has_digit = 1;
                }
            }
            p++;
        }
        if (has_digit && !bad) {
            g_skip_types[g_skip_type_count++] = val;
        }
        while (*p && *p != ',') {
            p++;
        }
    }
}

static void init_catpipe_locked(void) {
    parse_skip_types_locked();
    if (!g_catpipe) {
        g_catpipe = dlopen("/apex/com.google.pixel.camera.hal/lib64/libgoog_catpipe.so", RTLD_NOW);
        if (g_catpipe) {
            g_real_create = (uint64_t (*)(int))dlsym(g_catpipe, "CatNodeCreate");
            g_real_process_frame =
                (int (*)(uint64_t, void *))dlsym(g_catpipe, "CatNodeHALCallProcessFrame");
            g_real_destroy = (void (*)(uint64_t))dlsym(g_catpipe, "CatNodeDestroy");
        }
    }
}

static int should_skip_type_locked(int node_type) {
    if (g_skip_all) {
        return 1;
    }
    for (int i = 0; i < g_skip_type_count; i++) {
        if (g_skip_types[i] == node_type) {
            return 1;
        }
    }
    return 0;
}

uint64_t CatNodeCreate(int node_type) {
    uint64_t (*real_create)(int);
    int skip;
    lock_acquire();
    init_catpipe_locked();
    real_create = g_real_create;
    skip = should_skip_type_locked(node_type);
    lock_release();

    uint64_t handle = real_create ? real_create(node_type) : 0;
    if (handle != 0 && skip) {
        lock_acquire();
        for (int i = 0; i < MAX_SKIP_HANDLES; i++) {
            if (g_skip_handles[i] == 0) {
                g_skip_handles[i] = handle;
                break;
            }
        }
        lock_release();
    }
    return handle;
}

int CatNodeHALCallProcessFrame(uint64_t handle, void *frame_ctx) {
    int (*real_proc)(uint64_t, void *);
    int is_skipped = 0;
    lock_acquire();
    init_catpipe_locked();
    real_proc = g_real_process_frame;
    if (handle != 0) {
        for (int i = 0; i < MAX_SKIP_HANDLES; i++) {
            if (g_skip_handles[i] == handle) {
                is_skipped = 1;
                break;
            }
        }
    }
    lock_release();

    if (is_skipped) {
        return 0;
    }
    return real_proc ? real_proc(handle, frame_ctx) : 0;
}

void CatNodeDestroy(uint64_t handle) {
    void (*real_destroy)(uint64_t);
    lock_acquire();
    init_catpipe_locked();
    real_destroy = g_real_destroy;
    if (handle != 0) {
        for (int i = 0; i < MAX_SKIP_HANDLES; i++) {
            if (g_skip_handles[i] == handle) {
                g_skip_handles[i] = 0;
                break;
            }
        }
    }
    lock_release();

    if (real_destroy) {
        real_destroy(handle);
    }
}
