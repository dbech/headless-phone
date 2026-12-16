/*
 * Pure-bionic ARM64 AoC Context Hub USF sensor worker for Pixel Tensor
 * (GS101 Pixel 6 / 6 Pro and Tensor G5 `lga` Pixel 10 Pro Fold `rango`).
 *
 * Drives Google's Always-On Compute (AoC) USF sensor hub directly via the
 * device's read-only /vendor/lib64/sensors.usf.so over /dev/acd-com.google.usf
 * (bound to aoc_channel_dev) with zero Android init, zero servicemanager, and
 * zero proprietary binary redistribution.
 *
 * Verified identical ABI on both GS101 and Tensor G5 (`lga`) `sensors.usf.so`:
 *   - `sensorsHalGetSubHal_2_1(&ver)` -> `UsfSensorHalV2_X *subhal`
 *   - `*(void **)((char *)subhal + 16)` -> `usf::SensorHal *mSensorHal`
 *   - `*(void **)((char *)sensor_hal + 560)` -> `usf::ISensorHalEventCallback *`
 *   - `ISensorHalEventCallback::vtable[2]` -> `PostEvents(vector<Event> const&, bool)`
 *   - `SensorInfo` = 112 bytes, `Event` = 80 bytes (`0x50`)
 *
 * Stdout cleanliness: duplicates original fd 1 to g_out_fd and redirects fd 1
 * -> fd 2 before loading vendor libraries, so stdout emits strictly pure JSON /
 * NDJSON even if vendor libraries log to stdout.
 *
 * Usage:
 *   headless-sensors-worker list
 *   headless-sensors-worker read <handle_csv> <period_ns> <max_samples> <timeout_ms> [include_meta] [per_sensor_samples]
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

extern void __libc_init(void *raw_args, void (*onexit)(void),
                        int (*slingshot)(int, char **, char **), void *structors);
extern void *dlopen(const char *filename, int flag);
extern void *dlsym(void *handle, const char *symbol);
extern const char *dlerror(void);
extern int dup(int oldfd);
extern int dup2(int oldfd, int newfd);
extern int dprintf(int fd, const char *fmt, ...);
extern int fprintf(void *stream, const char *fmt, ...);
extern int fflush(void *stream);
extern int strcmp(const char *s1, const char *s2);
extern long strtol(const char *nptr, char **endptr, int base);
extern int usleep(unsigned int usec);
extern int clock_gettime(int clk_id, void *tp);
extern void _exit(int status);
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

struct timespec_b {
    long tv_sec;
    long tv_nsec;
};

static int64_t now_ms(void) {
    struct timespec_b ts;
    clock_gettime(1 /* CLOCK_MONOTONIC */, &ts);
    return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
}

/* AOSP hidl_string (16 bytes) */
struct hidl_string {
    const char *mBuffer;
    uint32_t mSize;
    uint8_t mOwnsBuffer;
    uint8_t _pad[3];
};

/* AOSP hardware/interfaces/sensors/2.1/types.hal SensorInfo (112 bytes) */
struct hidl_sensor_info {
    int32_t sensorHandle;
    uint32_t _pad0;
    struct hidl_string name;
    struct hidl_string vendor;
    int32_t version;
    int32_t type;
    struct hidl_string typeAsString;
    float maxRange;
    float resolution;
    float power;
    int32_t minDelay;
    uint32_t fifoReservedEventCount;
    uint32_t fifoMaxEventCount;
    struct hidl_string requiredPerm;
    int32_t maxDelay;
    uint32_t flags;
};

/* AOSP hardware/interfaces/sensors/2.1/types.hal Event (80 bytes = 0x50) */
struct hidl_event {
    int64_t timestamp;
    int32_t sensorHandle;
    int32_t sensorType;
    union {
        float data[16];
        uint64_t u64[8];
    };
};

struct cpp_event_vec {
    const struct hidl_event *begin;
    const struct hidl_event *end;
    const struct hidl_event *cap;
};

#define SENSOR_TYPE_ADDITIONAL_INFO 33
#define SENSOR_FLAG_REPORTING_MODE_MASK 0x0Eu
#define MAX_HANDLES 64

static int g_out_fd = 1;
static int g_stop = 0;
static int g_emitted = 0;
static int g_max_samples = 0;
static int g_per_sensor_target = 0;
static int g_include_meta = 0;
static int g_write_lock = 0;

/* Per-handle target tracking (used when g_per_sensor_target > 0) so fast IMUs
 * cannot starve slower-warmup sensors (e.g. barometer) before timeout. */
static int g_num_tracked = 0;
static int g_activate_done = 0;
static int g_track_handles[MAX_HANDLES];
static int g_track_targets[MAX_HANDLES];
static int g_track_counts[MAX_HANDLES];
static int g_track_active[MAX_HANDLES];

static void on_signal(int sig) {
    (void)sig;
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
}

static void write_json_str(int fd, const char *s) {
    dprintf(fd, "\"");
    for (const unsigned char *p = (const unsigned char *)s; p && *p; p++) {
        if (*p == '"' || *p == '\\') {
            dprintf(fd, "\\%c", *p);
        } else if (*p >= 0x20 && *p < 0x7f) {
            dprintf(fd, "%c", *p);
        }
    }
    dprintf(fd, "\"");
}

static int all_active_targets_met(void) {
    if (!__atomic_load_n(&g_activate_done, __ATOMIC_ACQUIRE)) {
        return 0;
    }
    int active_any = 0;
    for (int i = 0; i < g_num_tracked; i++) {
        if (!__atomic_load_n(&g_track_active[i], __ATOMIC_ACQUIRE)) {
            continue;
        }
        active_any = 1;
        if (__atomic_load_n(&g_track_counts[i], __ATOMIC_ACQUIRE) < g_track_targets[i]) {
            return 0;
        }
    }
    return active_any;
}

static void post_events_cb(void *self, const struct cpp_event_vec *vec, int wakeup) {
    (void)self;
    if (__atomic_load_n(&g_stop, __ATOMIC_ACQUIRE) || !vec || !vec->begin || vec->end <= vec->begin) {
        return;
    }
    for (const struct hidl_event *e = vec->begin; e < vec->end; e++) {
        if (__atomic_load_n(&g_stop, __ATOMIC_ACQUIRE)) break;
        if (!g_include_meta && e->sensorType == SENSOR_TYPE_ADDITIONAL_INFO) {
            continue;
        }
        int cur = __sync_add_and_fetch(&g_emitted, 1);
        if (g_per_sensor_target <= 0 && g_max_samples > 0 && cur > g_max_samples) {
            __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
            break;
        }
        if (g_per_sensor_target > 0) {
            for (int i = 0; i < g_num_tracked; i++) {
                if (g_track_handles[i] == e->sensorHandle) {
                    __sync_add_and_fetch(&g_track_counts[i], 1);
                    break;
                }
            }
        }
        while (__sync_lock_test_and_set(&g_write_lock, 1)) {
            /* spin briefly for serialized JSON line output */
        }
        int written = dprintf(
            g_out_fd,
            "{\"timestamp_ns\":%lld,\"handle\":%d,\"type\":%d,\"wakeup\":%d,"
            "\"values\":[%.6f,%.6f,%.6f,%.6f,%.6f,%.6f]}\n",
            (long long)e->timestamp, e->sensorHandle, e->sensorType, wakeup ? 1 : 0,
            e->data[0], e->data[1], e->data[2], e->data[3], e->data[4], e->data[5]
        );
        __sync_lock_release(&g_write_lock);
        if (written < 0) {
            /* Downstream pipe closed: route through normal stop path so HAL deactivates cleanly. */
            __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
            break;
        }
        if (g_per_sensor_target > 0) {
            if (all_active_targets_met()) {
                __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
                break;
            }
        } else if (g_max_samples > 0 && cur >= g_max_samples) {
            __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
            break;
        }
    }
}

static void noop_cb(void) {}
static void *g_cb_vtable[4] = {
    (void *)noop_cb,
    (void *)noop_cb,
    (void *)post_events_cb,
    (void *)noop_cb
};
static struct { void **vtable; } g_cb_obj = { g_cb_vtable };

static int parse_handle_csv(const char *csv, int *handles, int max_n) {
    int count = 0;
    const char *p = csv;
    while (p && *p && count < max_n) {
        char *end = NULL;
        long v = strtol(p, &end, 10);
        if (end == p) break;
        handles[count++] = (int)v;
        if (*end == ',') {
            p = end + 1;
        } else {
            break;
        }
    }
    return count;
}

static int target_for_handle(const struct hidl_sensor_info *list, int n, int handle, int per_sensor) {
    if (per_sensor <= 1) {
        return 1;
    }
    for (int i = 0; i < n; i++) {
        if (list[i].sensorHandle == handle) {
            uint32_t reporting_mode = list[i].flags & SENSOR_FLAG_REPORTING_MODE_MASK;
            if (reporting_mode != 0 || list[i].minDelay <= 0) {
                /* On-change / one-shot / special sensors emit a single initial reading while idle. */
                return 1;
            }
            return per_sensor;
        }
    }
    return per_sensor;
}

int main(int argc, char **argv, char **envp) {
    (void)envp;
    g_out_fd = dup(1);
    if (g_out_fd < 0) g_out_fd = 1;
    else dup2(2, 1); /* keep stdout strictly pure JSON */

    if (argc < 2) {
        fprintf(stderr, "usage: headless-sensors-worker <list|read> ...\n");
        _exit(2);
    }

    struct sigaction_b sa;
    sa.sa_flags = 0;
    sa._pad = 0;
    sa.sa_handler = on_signal;
    sa.sa_mask = 0;
    sa.sa_restorer = NULL;
    struct sigaction_b sa_pipe;
    sa_pipe.sa_flags = 0;
    sa_pipe._pad = 0;
    sa_pipe.sa_handler = (void (*)(int))1; /* SIG_IGN */
    sa_pipe.sa_mask = 0;
    sa_pipe.sa_restorer = NULL;
    if (sigaction(2 /* SIGINT */, &sa, NULL) != 0 ||
        sigaction(15 /* SIGTERM */, &sa, NULL) != 0 ||
        sigaction(13 /* SIGPIPE */, &sa_pipe, NULL) != 0) {
        fprintf(stderr, "headless-sensors-worker: sigaction registration failed\n");
        _exit(1);
    }

    void *lib = dlopen("/vendor/lib64/sensors.usf.so", 2 /* RTLD_NOW */);
    if (!lib) {
        fprintf(stderr, "headless-sensors-worker: dlopen(/vendor/lib64/sensors.usf.so) failed: %s\n", dlerror());
        _exit(1);
    }

    void *(*get_subhal)(uint32_t *) = dlsym(lib, "sensorsHalGetSubHal_2_1");
    int (*get_list)(void *, const struct hidl_sensor_info **) =
        dlsym(lib, "_ZN3usf9SensorHal14GetSensorsListEPPKN7android8hardware7sensors4V2_110SensorInfoE");
    int (*hal_batch)(void *, int, int64_t, int64_t) =
        dlsym(lib, "_ZN3usf9SensorHal5BatchEill");
    int (*hal_activate)(void *, int, int) =
        dlsym(lib, "_ZN3usf9SensorHal8ActivateEii");

    if (!get_subhal || !get_list || !hal_batch || !hal_activate) {
        fprintf(stderr, "headless-sensors-worker: missing required symbols in sensors.usf.so\n");
        _exit(1);
    }

    uint32_t ver = 0;
    void *subhal = get_subhal(&ver);
    if (!subhal) {
        fprintf(stderr, "headless-sensors-worker: sensorsHalGetSubHal_2_1 returned NULL\n");
        _exit(1);
    }
    void *sensor_hal = *(void **)((char *)subhal + 16);
    if (!sensor_hal) {
        fprintf(stderr, "headless-sensors-worker: UsfSensorHalV2_X::mSensorHal is NULL\n");
        _exit(1);
    }

    /* Wire direct ISensorHalEventCallback slot at mSensorHal + 560 (GS101 & Tensor G5) */
    *(void **)((char *)sensor_hal + 560) = &g_cb_obj;

    const struct hidl_sensor_info *list = NULL;
    int n = get_list(sensor_hal, &list);
    if (n <= 0 || !list) {
        fprintf(stderr, "headless-sensors-worker: GetSensorsList returned %d sensors\n", n);
        _exit(1);
    }

    if (strcmp(argv[1], "list") == 0) {
        dprintf(g_out_fd, "[\n");
        for (int i = 0; i < n; i++) {
            dprintf(g_out_fd, "  {\"handle\":%d,\"type\":%d,\"name\":",
                    list[i].sensorHandle, list[i].type);
            write_json_str(g_out_fd, list[i].name.mBuffer ? list[i].name.mBuffer : "");
            dprintf(g_out_fd, ",\"vendor\":");
            write_json_str(g_out_fd, list[i].vendor.mBuffer ? list[i].vendor.mBuffer : "");
            dprintf(g_out_fd, ",\"type_string\":");
            write_json_str(g_out_fd, list[i].typeAsString.mBuffer ? list[i].typeAsString.mBuffer : "");
            dprintf(
                g_out_fd,
                ",\"max_range\":%.4f,\"resolution\":%.6f,\"power_ma\":%.4f,\"min_delay_us\":%d,\"max_delay_us\":%d}%s\n",
                list[i].maxRange, list[i].resolution, list[i].power,
                list[i].minDelay, list[i].maxDelay, (i + 1 < n) ? "," : ""
            );
        }
        dprintf(g_out_fd, "]\n");
        _exit(0);
    }

    if (strcmp(argv[1], "read") == 0 && argc >= 6) {
        int handles[MAX_HANDLES];
        int nh = parse_handle_csv(argv[2], handles, MAX_HANDLES);
        int64_t period_ns = (int64_t)strtol(argv[3], NULL, 10);
        g_max_samples = (int)strtol(argv[4], NULL, 10);
        int64_t timeout_ms = (int64_t)strtol(argv[5], NULL, 10);
        if (argc >= 7 && strcmp(argv[6], "1") == 0) {
            g_include_meta = 1;
        }
        if (argc >= 8) {
            long ps = strtol(argv[7], NULL, 10);
            if (ps > 0) {
                g_per_sensor_target = (int)ps;
            }
        }
        if (nh <= 0) {
            fprintf(stderr, "headless-sensors-worker: no valid sensor handles specified\n");
            _exit(2);
        }

        if (g_per_sensor_target > 0) {
            g_num_tracked = nh;
            for (int i = 0; i < nh; i++) {
                g_track_handles[i] = handles[i];
                g_track_targets[i] = target_for_handle(list, n, handles[i], g_per_sensor_target);
                g_track_counts[i] = 0;
                g_track_active[i] = 0;
            }
        }

        int enabled[MAX_HANDLES];
        int n_enabled = 0;
        for (int i = 0; i < nh; i++) {
            hal_batch(sensor_hal, handles[i], period_ns, 0);
            if (hal_activate(sensor_hal, handles[i], 1) == 0) {
                enabled[n_enabled++] = handles[i];
                if (g_per_sensor_target > 0) {
                    __atomic_store_n(&g_track_active[i], 1, __ATOMIC_RELEASE);
                }
            } else {
                fprintf(stderr, "headless-sensors-worker: WARN activate handle %d failed\n", handles[i]);
            }
        }
        if (n_enabled == 0) {
            fprintf(stderr, "headless-sensors-worker: failed to activate any requested sensors\n");
            _exit(1);
        }
        if (g_per_sensor_target > 0) {
            __atomic_store_n(&g_activate_done, 1, __ATOMIC_RELEASE);
            if (all_active_targets_met()) {
                __atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
            }
        }

        int64_t deadline = (timeout_ms > 0) ? (now_ms() + timeout_ms) : 0;
        while (!__atomic_load_n(&g_stop, __ATOMIC_ACQUIRE)) {
            if (deadline > 0 && now_ms() >= deadline) {
                break;
            }
            usleep(20000);
        }

        for (int i = 0; i < n_enabled; i++) {
            hal_activate(sensor_hal, enabled[i], 0);
        }
        usleep(20000);
        _exit(0);
    }

    fprintf(stderr, "headless-sensors-worker: unknown command '%s'\n", argv[1]);
    _exit(2);
    return 0;
}

struct {
    void *preinit;
    void *init;
    void *fini;
    void *reserved;
} __bionic_structors = {0, 0, 0, 0};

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
