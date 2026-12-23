/*
 * Pure-bionic Google Tensor Edge TPU (GS101 Abrolhos / Tensor G5 Buenos)
 * compiler & inference worker for headless-phone.
 *
 * Uses the phone's own read-only /vendor/lib64/libedgetpu_tflite_compiler.so
 * and /vendor/lib64/libedgetpu_util.so (DarwiNN API v2) directly over
 * /dev/edgetpu-soc, /dev/buenos, or /dev/abrolhos via bionic linker64 inside
 * an unshared mount namespace with Binder-free shims.
 *
 * Modes:
 *   compile <model.tflite> <out.dgc> [--cache-dir DIR] [--token TOK] [--chip-type N]
 *   infer   <model.tflite|model.dgc> [--input FILE] [--output-prefix PFX]
 *           [--power-state N] [--iters N] [--warmup N] [--cache-dir DIR]
 *           [--token TOK] [--chip-type N]
 *   serve   <model.tflite|model.dgc> [--power-state N] [--cache-dir DIR]
 *           [--token TOK] [--chip-type N]
 *
 * In `infer` and `serve` modes, stdout is duplicated to a private close-on-exec
 * protocol fd and fd 1 is redirected to stderr so vendor library logs can never
 * corrupt structured JSON or framed binary output:
 *   1. Emits one newline-terminated JSON header with input/output tensor specs.
 *   2. Loops reading exact sum(input_sizes) bytes from stdin, running TPU
 *      inference, and writing exact sum(output_sizes) bytes to protocol fd.
 *
 * License: AGPL-3.0-only
 */

#include <limits.h>
#include <stddef.h>
#include <stdint.h>

#define RTLD_NOW          2
#define O_RDONLY          0
#define O_WRONLY          1
#define O_CREAT           0100
#define O_TRUNC           01000
#define SEEK_SET          0
#define SEEK_END          2
#define F_OK              0
#define CLOCK_MONOTONIC   1
#define EINTR             4
#define EAGAIN            11
#define O_NONBLOCK        04000
#define F_GETFL           3
#define F_SETFL           4
#define F_DUPFD_CLOEXEC   1030
#define SYS_memfd_create  279
#define PROP_VALUE_MAX    92 /* Bionic <sys/system_properties.h> value buffer size incl. NUL */
#define MAX_TENSORS       16
#define DEFAULT_CHIP_TYPE_ABROLHOS 5  /* Abrolhos / Google Tensor G1 (GS101) */
#define DEFAULT_CHIP_TYPE_BUENOS   24 /* Buenos / Google Tensor G5 (Laguna lga) */
#define DEFAULT_CHIP_TYPE          DEFAULT_CHIP_TYPE_ABROLHOS
#define DEFAULT_PSTATE             6  /* High DVFS state (~3.7 ms GS101 / ~2.5 ms Buenos) */
#define POLLIN                     0x0001
#define POLLOUT                    0x0004
#define POLLERR                    0x0008
#define POLLHUP                    0x0010
#define POLLNVAL                   0x0020
#define SERVE_WAKELOCK_IDLE_MS     2000
#define SERVE_WRITE_TIMEOUT_MS     10000
#define SERVE_PIPE_CHUNK           4096

struct timespec {
    long tv_sec;
    long tv_nsec;
};

struct pollfd {
    int fd;
    short events;
    short revents;
};

typedef struct {
    int code;
    const char *msg;
} status_t;

extern void *dlopen(const char *filename, int flag);
extern void *dlsym(void *handle, const char *symbol);
extern const char *dlerror(void);
extern int fprintf(void *stream, const char *fmt, ...);
extern int dprintf(int fd, const char *fmt, ...);
extern int fflush(void *stream);
extern int strcmp(const char *a, const char *b);
extern size_t strlen(const char *s);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);
extern int atoi(const char *s);
extern int open(const char *path, int flags, ...);
extern int access(const char *path, int mode);
extern int close(int fd);
extern int dup2(int oldfd, int newfd);
extern int fcntl(int fd, int cmd, ...);
extern long lseek(int fd, long offset, int whence);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern int ftruncate(int fd, long length);
extern long syscall(long number, ...);
extern int *__errno(void);
extern void *malloc(size_t sz);
extern void free(void *p);
extern char *getenv(const char *name);
extern int clock_gettime(int clk_id, struct timespec *tp);
extern int poll(struct pollfd *fds, unsigned long nfds, int timeout);
extern void *stderr;

/* -------------------------------------------------------------------------
 * Minimal Android property & ashmem shims exported to vendor libraries
 * ------------------------------------------------------------------------- */

static const char *lookup_prop(const char *name) {
    if (!name) return NULL;
    if (strcmp(name, "ro.board.platform") == 0) {
        const char *env = getenv("HEADLESS_TPU_PLATFORM");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "gs101";
    }
    if (strcmp(name, "ro.hardware") == 0 ||
        strcmp(name, "ro.product.device") == 0 ||
        strcmp(name, "ro.product.vendor.device") == 0) {
        const char *env = getenv("HEADLESS_TPU_DEVICE");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "raven";
    }
    return NULL;
}

static const char *edgetpu_dev_path(void) {
    const char *env = getenv("HEADLESS_TPU_DEVNODE");
    if (env && env[0]) {
        return env;
    }
    static const char *const candidates[] = {
        "/dev/edgetpu-soc",
        "/dev/buenos",
        "/dev/abrolhos",
    };
    for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i++) {
        if (access(candidates[i], F_OK) == 0) {
            return candidates[i];
        }
    }
    return "/dev/abrolhos";
}

static int default_chip_type(void) {
    const char *env = getenv("HEADLESS_TPU_CHIP_TYPE");
    if (env && env[0]) {
        int val = 0;
        int ok = 1;
        for (const char *p = env; *p; p++) {
            if (*p < '0' || *p > '9') {
                ok = 0;
                break;
            }
            int digit = *p - '0';
            if (val > (INT_MAX - digit) / 10) {
                ok = 0;
                break;
            }
            val = val * 10 + digit;
        }
        if (ok) {
            return val;
        }
    }
    if (access("/dev/abrolhos", F_OK) == 0) {
        return DEFAULT_CHIP_TYPE_ABROLHOS;
    }
    if (access("/dev/edgetpu-soc", F_OK) == 0 || access("/dev/buenos", F_OK) == 0) {
        return DEFAULT_CHIP_TYPE_BUENOS;
    }
    return DEFAULT_CHIP_TYPE;
}

int __system_property_get(const char *name, char *value) {
    const char *v = lookup_prop(name);
    if (v && value) {
        size_t len = strlen(v);
        if (len >= PROP_VALUE_MAX) {
            len = PROP_VALUE_MAX - 1;
        }
        memcpy(value, v, len);
        value[len] = '\0';
        return (int)len;
    }
    if (value) value[0] = '\0';
    return 0;
}

const void *__system_property_find(const char *name) {
    return (const void *)lookup_prop(name);
}

void __system_property_read_callback(
    const void *pi,
    void (*cb)(void *cookie, const char *name, const char *value, unsigned serial),
    void *cookie
) {
    if (pi && cb) {
        cb(cookie, "prop", (const char *)pi, 1);
    }
}

/* Android ashmem replacement backed by native Linux memfd_create(2). */
int ASharedMemory_create(const char *name, size_t size) {
    int fd = (int)syscall(SYS_memfd_create, name ? name : "edgetpu", 0U);
    if (fd >= 0 && size > 0) {
        if (ftruncate(fd, (long)size) != 0) {
            close(fd);
            return -1;
        }
    }
    return fd;
}

int ASharedMemory_setProt(int fd, int prot) {
    (void)fd;
    (void)prot;
    return 0;
}

size_t ASharedMemory_getSize(int fd) {
    long cur = lseek(fd, 0, SEEK_END);
    if (cur < 0) return 0;
    lseek(fd, 0, SEEK_SET);
    return (size_t)cur;
}

/* -------------------------------------------------------------------------
 * Bionic CRT entry point (allows linking with -nostdlib against bionic)
 * ------------------------------------------------------------------------- */

typedef struct {
    void (**preinit)(void);
    void (**init)(void);
    void (**fini)(void);
} structors_array_t;

static void (*null_arr[2])(void) = { (void (*)(void))-1, (void (*)(void))0 };
const structors_array_t __bionic_structors = { null_arr, null_arr, null_arr };

extern void __libc_init(
    void *raw_args,
    void (*onexit)(void),
    int (*slingshot)(int, char **, char **),
    const structors_array_t *structors
);

/* -------------------------------------------------------------------------
 * Utility helpers
 * ------------------------------------------------------------------------- */

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

/* Returns: 1 = read exact count, 0 = clean EOF before any byte, -1 = error/short EOF */
static int read_exact(int fd, void *buf, size_t count) {
    unsigned char *p = (unsigned char *)buf;
    size_t got = 0;
    while (got < count) {
        long n = read(fd, p + got, count - got);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) return (got == 0) ? 0 : -1;
        got += (size_t)n;
    }
    return 1;
}

static int write_exact(int fd, const void *buf, size_t count) {
    const unsigned char *p = (const unsigned char *)buf;
    size_t sent = 0;
    while (sent < count) {
        long n = write(fd, p + sent, count - sent);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) return -1;
        sent += (size_t)n;
    }
    return 0;
}

static int open_proto_fd(void) {
    int pfd = fcntl(1, F_DUPFD_CLOEXEC, 3);
    if (pfd < 0) {
        fprintf(stderr, "[headless-tpu-worker] failed to duplicate protocol stdout fd\n");
        return -1;
    }
    if (dup2(2, 1) < 0) {
        fprintf(stderr, "[headless-tpu-worker] failed to redirect stdout to stderr\n");
        close(pfd);
        return -1;
    }
    return pfd;
}

static unsigned char *read_file_all(const char *path, size_t *out_len) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    long sz = lseek(fd, 0, SEEK_END);
    if (sz <= 0) {
        close(fd);
        return NULL;
    }
    lseek(fd, 0, SEEK_SET);
    unsigned char *buf = (unsigned char *)malloc((size_t)sz);
    if (!buf) {
        close(fd);
        return NULL;
    }
    if (read_exact(fd, buf, (size_t)sz) != 1) {
        free(buf);
        close(fd);
        return NULL;
    }
    close(fd);
    *out_len = (size_t)sz;
    return buf;
}

static int is_dgc_binary(const unsigned char *buf, size_t len) {
    return (len >= 8 && buf[4] == 'D' && buf[5] == 'G' && buf[6] == 'C' && buf[7] == '0');
}

static size_t pb_write_varint(unsigned char *dst, size_t cap, size_t pos, uint64_t val) {
    do {
        if (pos >= cap) return 0;
        unsigned char byte = (unsigned char)(val & 0x7fU);
        val >>= 7;
        if (val != 0) byte |= 0x80U;
        dst[pos++] = byte;
    } while (val != 0);
    return pos;
}

static size_t pb_write_string(unsigned char *dst, size_t cap, size_t pos,
                              unsigned char tag, const char *s) {
    size_t slen = strlen(s);
    if (pos >= cap) return 0;
    dst[pos++] = tag;
    pos = pb_write_varint(dst, cap, pos, (uint64_t)slen);
    if (pos == 0 || pos + slen > cap) return 0;
    memcpy(dst + pos, s, slen);
    return pos + slen;
}

static int write_json_escaped(int fd, const char *s) {
    if (write_exact(fd, "\"", 1) != 0) return -1;
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
            if (*p == '"' || *p == '\\') {
                char esc[2] = { '\\', (char)*p };
                if (write_exact(fd, esc, 2) != 0) return -1;
            } else if (*p < 0x20) {
                if (dprintf(fd, "\\u%04x", (unsigned)*p) < 0) return -1;
            } else {
                if (write_exact(fd, p, 1) != 0) return -1;
            }
        }
    }
    return write_exact(fd, "\"", 1);
}

/* -------------------------------------------------------------------------
 * Compiler invocation (TFLite FlatBuffer -> Abrolhos DGC0 binary)
 * ------------------------------------------------------------------------- */

static unsigned char *compile_tflite(
    const char *model_path,
    const char *cache_dir,
    const char *token,
    int chip_type,
    size_t *out_size,
    double *out_compile_ms
) {
    void *hc = dlopen("/vendor/lib64/libedgetpu_tflite_compiler.so", RTLD_NOW);
    if (!hc) {
        fprintf(stderr, "[headless-tpu-worker] dlopen compiler failed: %s\n", dlerror());
        return NULL;
    }
    int (*compile_fn)(int, size_t, const void *, size_t, int *, size_t *, char **) =
        dlsym(hc, "CompileTfliteFlatbuffer");
    void (*free_str)(void *) = dlsym(hc, "LibEdgetpuTfliteCompilerFree");
    if (!compile_fn) {
        fprintf(stderr, "[headless-tpu-worker] missing CompileTfliteFlatbuffer symbol\n");
        return NULL;
    }

    unsigned char opts[1024];
    size_t pos = 0;
    if (token && token[0]) {
        pos = pb_write_string(opts, sizeof(opts), pos, 0x0a, token);
        if (pos == 0) {
            fprintf(stderr, "[headless-tpu-worker] compiler token too long\n");
            return NULL;
        }
    }
    if (cache_dir && cache_dir[0]) {
        pos = pb_write_string(opts, sizeof(opts), pos, 0x12, cache_dir);
        if (pos == 0) {
            fprintf(stderr, "[headless-tpu-worker] cache_dir too long\n");
            return NULL;
        }
    }
    if (pos >= sizeof(opts)) return NULL;
    opts[pos++] = 0x18; /* field 3: chip_type */
    pos = pb_write_varint(opts, sizeof(opts), pos, (uint64_t)chip_type);
    if (pos == 0) return NULL;

    int in_fd = open(model_path, O_RDONLY);
    if (in_fd < 0) {
        fprintf(stderr, "[headless-tpu-worker] failed to open model: %s\n", model_path);
        return NULL;
    }
    long in_sz = lseek(in_fd, 0, SEEK_END);
    if (in_sz <= 0) {
        fprintf(stderr, "[headless-tpu-worker] empty or unreadable model: %s\n", model_path);
        close(in_fd);
        return NULL;
    }
    lseek(in_fd, 0, SEEK_SET);

    double t0 = now_ms();
    int out_fd = -1;
    size_t compiled_bytes = 0;
    char *status_str = NULL;
    int rc = compile_fn(in_fd, (size_t)in_sz, opts, pos, &out_fd, &compiled_bytes, &status_str);
    double dt = now_ms() - t0;
    close(in_fd);
    if (out_compile_ms) *out_compile_ms = dt;

    if (rc != 0 || out_fd < 0 || compiled_bytes == 0) {
        fprintf(stderr, "[headless-tpu-worker] CompileTfliteFlatbuffer failed (rc=%d): %s\n",
                rc, status_str ? status_str : "(no message)");
        if (status_str && free_str) free_str(status_str);
        if (out_fd >= 0) close(out_fd);
        return NULL;
    }
    if (status_str && free_str) free_str(status_str);

    unsigned char *buf = (unsigned char *)malloc(compiled_bytes);
    if (!buf) {
        close(out_fd);
        return NULL;
    }
    lseek(out_fd, 0, SEEK_SET);
    if (read_exact(out_fd, buf, compiled_bytes) != 1) {
        fprintf(stderr, "[headless-tpu-worker] short read from compiled model memfd\n");
        free(buf);
        close(out_fd);
        return NULL;
    }
    close(out_fd);
    *out_size = compiled_bytes;
    return buf;
}

static unsigned char *load_or_compile_dgc(
    const char *model_path,
    const char *cache_dir,
    const char *token,
    int chip_type,
    size_t *out_size,
    double *out_compile_ms
) {
    if (out_compile_ms) *out_compile_ms = 0.0;
    size_t raw_len = 0;
    unsigned char *raw = read_file_all(model_path, &raw_len);
    if (!raw) {
        fprintf(stderr, "[headless-tpu-worker] failed to read model file: %s\n", model_path);
        return NULL;
    }
    if (is_dgc_binary(raw, raw_len)) {
        *out_size = raw_len;
        return raw;
    }
    free(raw);
    return compile_tflite(model_path, cache_dir, token, chip_type, out_size, out_compile_ms);
}

/* -------------------------------------------------------------------------
 * DarwiNN API v2 runtime handle
 * ------------------------------------------------------------------------- */

typedef struct {
    char *name;
    size_t size_bytes;
    int dtype;
    int ndims;
    int dims[8];
    void *buf;
} tensor_slot_t;

typedef struct {
    void *lib;
    void *edev;
    void *vdev;
    void *graph;
    void *wakelock;
    int wl_acquired;
    int num_inputs;
    int num_outputs;
    tensor_slot_t inputs[MAX_TENSORS];
    tensor_slot_t outputs[MAX_TENSORS];

    void (*free_vd)(void *);
    status_t (*unreg_graph)(void *, void *);
    void (*free_buf)(void *);
    status_t (*map_host)(void *, void **);
    status_t (*unmap_host)(void *);
    status_t (*unmap_dev)(void *);
    status_t (*flush_buf)(void *);
    status_t (*inval_buf)(void *);
    status_t (*create_req)(void *, void *, void **);
    status_t (*set_pstate)(void *, int);
    status_t (*add_in)(void *, int, void *);
    status_t (*add_out)(void *, int, void *);
    status_t (*submit)(void *, void *);
    status_t (*wait_req)(void *);
    status_t (*get_timing)(void *, void **);
    int64_t (*t_tpu_ns)(void *);
    void (*free_timing)(void *);
    void (*free_req)(void *);
    status_t (*create_wl)(void *, int, void **);
    void (*free_wl)(void *);
    status_t (*create_acq_wl)(void *, void *, void **);
    status_t (*create_rel_wl)(void *, void *, void **);
} tpu_ctx_t;

static void tpu_release_wakelock(tpu_ctx_t *ctx) {
    if (!ctx || !ctx->wakelock) return;
    if (ctx->wl_acquired && ctx->vdev && ctx->create_rel_wl && ctx->submit && ctx->wait_req && ctx->free_req) {
        void *rreq = NULL;
        status_t cst = ctx->create_rel_wl(ctx->vdev, ctx->wakelock, &rreq);
        if (cst.code == 0 && rreq) {
            status_t sst = ctx->submit(ctx->vdev, rreq);
            if (sst.code == 0) {
                status_t wst = ctx->wait_req(rreq);
                if (wst.code != 0) {
                    fprintf(stderr, "[headless-tpu-worker] WakeLock release wait failed (code=%d)\n", wst.code);
                }
            } else {
                fprintf(stderr, "[headless-tpu-worker] WakeLock release submit failed (code=%d)\n", sst.code);
            }
            ctx->free_req(rreq);
        } else {
            fprintf(stderr, "[headless-tpu-worker] WakeLock release request creation failed (code=%d)\n", cst.code);
        }
    }
    ctx->wl_acquired = 0;
    if (ctx->free_wl) {
        ctx->free_wl(ctx->wakelock);
    }
    ctx->wakelock = NULL;
}

/* Read exact bytes from fd, releasing an acquired Buenos WakeLock if client stalls > SERVE_WAKELOCK_IDLE_MS. */
static int read_exact_idle_wl(tpu_ctx_t *ctx, int fd, void *buf, size_t count) {
    unsigned char *p = (unsigned char *)buf;
    size_t got = 0;
    while (got < count) {
        if (ctx && ctx->wl_acquired) {
            struct pollfd pfd;
            pfd.fd = fd;
            pfd.events = POLLIN;
            pfd.revents = 0;
            int prc = poll(&pfd, 1, SERVE_WAKELOCK_IDLE_MS);
            if (prc == 0) {
                tpu_release_wakelock(ctx);
                continue;
            }
            if (prc < 0) {
                if (*__errno() == EINTR) continue;
                return -1;
            }
        }
        long n = read(fd, p + got, count - got);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) return (got == 0) ? 0 : -1;
        got += (size_t)n;
    }
    return 1;
}

/* Write exact bytes to fd with nonblocking I/O and strict monotonic deadlines, releasing Buenos
 * WakeLock at SERVE_WAKELOCK_IDLE_MS and aborting at SERVE_WRITE_TIMEOUT_MS even under EINTR/EAGAIN. */
static int write_exact_idle_wl(tpu_ctx_t *ctx, int fd, const void *buf, size_t count) {
    const unsigned char *p = (const unsigned char *)buf;
    size_t sent = 0;
    int orig_flags = fcntl(fd, F_GETFL);
    if (orig_flags < 0) {
        tpu_release_wakelock(ctx);
        fprintf(stderr, "[headless-tpu-worker] fcntl(F_GETFL) failed on protocol fd\n");
        return -1;
    }
    int set_nonblock = 0;
    if (!(orig_flags & O_NONBLOCK)) {
        if (fcntl(fd, F_SETFL, orig_flags | O_NONBLOCK) != 0) {
            tpu_release_wakelock(ctx);
            fprintf(stderr, "[headless-tpu-worker] fcntl(F_SETFL, O_NONBLOCK) failed on protocol fd\n");
            return -1;
        }
        set_nonblock = 1;
    }
    int rc = 0;
    double stall_start_ms = now_ms();
    while (sent < count) {
        double elapsed = now_ms() - stall_start_ms;
        if (ctx && ctx->wl_acquired && elapsed >= (double)SERVE_WAKELOCK_IDLE_MS) {
            tpu_release_wakelock(ctx);
        }
        double rem_total = (double)SERVE_WRITE_TIMEOUT_MS - elapsed;
        if (rem_total <= 0.0) {
            tpu_release_wakelock(ctx);
            fprintf(stderr, "[headless-tpu-worker] client stalled draining stdout for >%dms\n",
                    SERVE_WRITE_TIMEOUT_MS);
            rc = -1;
            break;
        }
        double wait_d = rem_total;
        if (ctx && ctx->wl_acquired) {
            double rem_wl = (double)SERVE_WAKELOCK_IDLE_MS - elapsed;
            if (rem_wl < wait_d) wait_d = rem_wl;
        }
        int wait_ms = (wait_d < 1.0) ? 1 : (int)wait_d;
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;
        int prc = poll(&pfd, 1, wait_ms);
        if (prc < 0) {
            if (*__errno() == EINTR) continue;
            tpu_release_wakelock(ctx);
            rc = -1;
            break;
        }
        if (prc == 0) {
            continue;
        }
        if (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) {
            tpu_release_wakelock(ctx);
            rc = -1;
            break;
        }
        size_t chunk = count - sent;
        if (chunk > SERVE_PIPE_CHUNK) chunk = SERVE_PIPE_CHUNK;
        long n = write(fd, p + sent, chunk);
        if (n < 0) {
            int err = *__errno();
            if (err == EINTR || err == EAGAIN) continue;
            tpu_release_wakelock(ctx);
            rc = -1;
            break;
        }
        if (n == 0) {
            tpu_release_wakelock(ctx);
            rc = -1;
            break;
        }
        sent += (size_t)n;
        stall_start_ms = now_ms();
    }
    if (set_nonblock) {
        (void)fcntl(fd, F_SETFL, orig_flags);
    }
    return rc;
}

static void tpu_acquire_wakelock(tpu_ctx_t *ctx, int power_state) {
    if (!ctx || ctx->wl_acquired || power_state <= 0) return;
    if (!ctx->vdev || !ctx->create_wl || !ctx->free_wl || !ctx->create_acq_wl ||
        !ctx->create_rel_wl || !ctx->submit || !ctx->wait_req || !ctx->free_req) {
        return;
    }
    if (ctx->wakelock) {
        ctx->free_wl(ctx->wakelock);
        ctx->wakelock = NULL;
    }
    status_t wst = ctx->create_wl(ctx->vdev, power_state, &ctx->wakelock);
    if (wst.code != 0 || !ctx->wakelock) {
        ctx->wakelock = NULL;
        return;
    }
    void *areq = NULL;
    status_t ast = ctx->create_acq_wl(ctx->vdev, ctx->wakelock, &areq);
    if (ast.code == 0 && areq) {
        if (ctx->submit(ctx->vdev, areq).code == 0 && ctx->wait_req(areq).code == 0) {
            ctx->wl_acquired = 1;
        }
        ctx->free_req(areq);
    }
    if (!ctx->wl_acquired) {
        ctx->free_wl(ctx->wakelock);
        ctx->wakelock = NULL;
    }
}

static void tpu_close(tpu_ctx_t *ctx) {
    if (!ctx) return;
    tpu_release_wakelock(ctx);
    for (int i = 0; i < ctx->num_inputs; i++) {
        if (ctx->inputs[i].buf) {
            if (ctx->unmap_dev) ctx->unmap_dev(ctx->inputs[i].buf);
            if (ctx->free_buf) ctx->free_buf(ctx->inputs[i].buf);
        }
        if (ctx->inputs[i].name) free(ctx->inputs[i].name);
    }
    for (int i = 0; i < ctx->num_outputs; i++) {
        if (ctx->outputs[i].buf) {
            if (ctx->unmap_dev) ctx->unmap_dev(ctx->outputs[i].buf);
            if (ctx->free_buf) ctx->free_buf(ctx->outputs[i].buf);
        }
        if (ctx->outputs[i].name) free(ctx->outputs[i].name);
    }
    if (ctx->vdev && ctx->graph && ctx->unreg_graph) {
        ctx->unreg_graph(ctx->vdev, ctx->graph);
    }
    if (ctx->edev && ctx->free_vd) {
        ctx->free_vd(ctx->edev);
    }
    memset(ctx, 0, sizeof(*ctx));
}

static char *dup_cstr(const char *s) {
    if (!s) s = "";
    size_t n = strlen(s) + 1;
    char *p = (char *)malloc(n);
    if (p) memcpy(p, s, n);
    return p;
}

static int tpu_open(tpu_ctx_t *ctx, const unsigned char *dgc, size_t dgc_len) {
    memset(ctx, 0, sizeof(*ctx));
    void *h = dlopen("/vendor/lib64/libedgetpu_util.so", RTLD_NOW);
    if (!h) {
        fprintf(stderr, "[headless-tpu-worker] dlopen libedgetpu_util.so failed: %s\n", dlerror());
        return -1;
    }
    ctx->lib = h;

    status_t (*create_vd)(int, unsigned char, int, int, const char **, int, void **) =
        dlsym(h, "DarwinnDelegate_CreateVirtualDevice");
    void *(*unwrap_vd)(void *) = dlsym(h, "DarwinnDelegate_EdgeTpuDevice_GetVirtualDevice");
    void *(*get_bf)(void *) = dlsym(h, "DarwinnApi2_VirtualDevice_GetBufferFactory");
    status_t (*get_sopts)(void *, void ***, int *) = dlsym(h, "DarwinnApi2_BufferFactory_GetSupportedOptions");
    void (*free_sopts)(void **) = dlsym(h, "DarwinnApi2_BufferFactory_FreeSupportedOptions");
    status_t (*reg_graph)(void *, const void *, size_t, const void *, size_t, int, int, void **) =
        dlsym(h, "DarwinnApi2_VirtualDevice_RegisterGraph");
    int (*num_in)(void *) = dlsym(h, "DarwinnApi2_Graph_NumInputTensors");
    int (*num_out)(void *) = dlsym(h, "DarwinnApi2_Graph_NumOutputTensors");
    status_t (*get_in)(void *, int, void **) = dlsym(h, "DarwinnApi2_Graph_GetInputTensor");
    status_t (*get_out)(void *, int, void **) = dlsym(h, "DarwinnApi2_Graph_GetOutputTensor");
    char *(*t_name)(void *) = dlsym(h, "DarwinnApi2_TensorInfo_Name");
    void (*t_free_name)(char *) = dlsym(h, "DarwinnApi2_TensorInfo_FreeName");
    size_t (*t_size)(void *) = dlsym(h, "DarwinnApi2_TensorInfo_SizeBytes");
    int (*t_dtype)(void *) = dlsym(h, "DarwinnApi2_TensorInfo_GetTensorDataType");
    int *(*t_shape)(void *, int *) = dlsym(h, "DarwinnApi2_TensorInfo_GetTensorShape");
    void (*t_free_shape)(int *) = dlsym(h, "DarwinnApi2_TensorInfo_FreeTensorShape");
    status_t (*alloc_buf3)(void *, const void *, const void *, void **) =
        dlsym(h, "DarwinnApi2_BufferFactory_AllocateBuffer3");
    status_t (*map_dev)(void *) = dlsym(h, "DarwinnApi2_Buffer_MapToDevice");

    ctx->free_vd = dlsym(h, "DarwinnDelegate_VirtualDevice_Free");
    ctx->unreg_graph = dlsym(h, "DarwinnApi2_VirtualDevice_UnregisterGraph");
    ctx->free_buf = dlsym(h, "DarwinnApi2_Buffer_Free");
    ctx->map_host = dlsym(h, "DarwinnApi2_Buffer_MapToHost");
    ctx->unmap_host = dlsym(h, "DarwinnApi2_Buffer_UnmapFromHost");
    ctx->unmap_dev = dlsym(h, "DarwinnApi2_Buffer_UnmapFromDevice");
    ctx->flush_buf = dlsym(h, "DarwinnApi2_Buffer_FlushCache");
    ctx->inval_buf = dlsym(h, "DarwinnApi2_Buffer_InvalidateCache");
    ctx->create_req = dlsym(h, "DarwinnApi2_VirtualDevice_CreateInferenceRequest");
    ctx->set_pstate = dlsym(h, "DarwinnApi2_InferenceRequest_SetPowerState");
    ctx->add_in = dlsym(h, "DarwinnApi2_InferenceRequest_AddInput");
    ctx->add_out = dlsym(h, "DarwinnApi2_InferenceRequest_AddOutput");
    ctx->submit = dlsym(h, "DarwinnApi2_VirtualDevice_Submit");
    ctx->wait_req = dlsym(h, "DarwinnApi2_Request_Wait");
    ctx->get_timing = dlsym(h, "DarwinnApi2_Request_GetTiming");
    ctx->t_tpu_ns = dlsym(h, "DarwinnApi2_Request_TimingInfo_GetTpuWorkNsec");
    ctx->free_timing = dlsym(h, "DarwinnApi2_Request_TimingInfo_Free");
    ctx->free_req = dlsym(h, "DarwinnApi2_Request_Free");
    ctx->create_wl = dlsym(h, "DarwinnApi2_VirtualDevice_CreateWakeLock");
    ctx->free_wl = dlsym(h, "DarwinnApi2_WakeLock_Free");
    ctx->create_acq_wl = dlsym(h, "DarwinnApi2_VirtualDevice_CreateAcquireWakeLockRequest");
    ctx->create_rel_wl = dlsym(h, "DarwinnApi2_VirtualDevice_CreateReleaseWakeLockRequest");

    if (!create_vd || !unwrap_vd || !get_bf || !get_sopts || !reg_graph ||
        !num_in || !num_out || !get_in || !get_out || !t_size || !alloc_buf3 || !map_dev ||
        !ctx->map_host || !ctx->unmap_host || !ctx->create_req || !ctx->add_in ||
        !ctx->add_out || !ctx->submit || !ctx->wait_req || !ctx->free_req) {
        fprintf(stderr, "[headless-tpu-worker] missing required DarwinnApi2 symbols\n");
        return -1;
    }

    int chip_family = 1;
    unsigned char has_plat = 1;
    int plat_type = 0;
    int num_chips = 1;
    const char *paths_fallback[1] = { edgetpu_dev_path() };
    const char **paths_in = paths_fallback;
    int num_paths = 1;
    status_t (*get_def_spec)(int *, unsigned char *, int *, int *, const char ***, int *) =
        dlsym(h, "DarwinnDelegate_GetDefaultDeviceSpec");
    if (get_def_spec) {
        int df_cf = chip_family;
        unsigned char df_hp = has_plat;
        int df_pt = plat_type;
        int df_nc = num_chips;
        const char **df_paths = NULL;
        int df_np = 0;
        if (get_def_spec(&df_cf, &df_hp, &df_pt, &df_nc, &df_paths, &df_np).code == 0) {
            chip_family = df_cf;
            has_plat = df_hp;
            plat_type = df_pt;
            num_chips = df_nc;
            if (df_paths && df_np > 0 && !getenv("HEADLESS_TPU_DEVNODE")) {
                paths_in = df_paths;
                num_paths = df_np;
            }
        }
    }

    status_t st = create_vd(chip_family, has_plat, plat_type, num_chips, paths_in, num_paths, &ctx->edev);
    if (st.code != 0 || !ctx->edev) {
        fprintf(stderr, "[headless-tpu-worker] CreateVirtualDevice failed (%d): %s\n",
                st.code, st.msg ? st.msg : "");
        return -1;
    }
    ctx->vdev = unwrap_vd(ctx->edev);
    if (!ctx->vdev) {
        fprintf(stderr, "[headless-tpu-worker] GetVirtualDevice returned NULL\n");
        tpu_close(ctx);
        return -1;
    }

    st = reg_graph(ctx->vdev, dgc, dgc_len, NULL, 0, 1, 0, &ctx->graph);
    if (st.code != 0 || !ctx->graph) {
        fprintf(stderr, "[headless-tpu-worker] RegisterGraph failed (%d): %s\n",
                st.code, st.msg ? st.msg : "");
        tpu_close(ctx);
        return -1;
    }

    int ni = num_in(ctx->graph);
    int no = num_out(ctx->graph);
    if (ni <= 0 || no <= 0 || ni > MAX_TENSORS || no > MAX_TENSORS) {
        fprintf(stderr, "[headless-tpu-worker] unsupported tensor counts: in=%d out=%d\n", ni, no);
        tpu_close(ctx);
        return -1;
    }
    ctx->num_inputs = ni;
    ctx->num_outputs = no;

    void *bf = get_bf(ctx->vdev);
    void **mopts = NULL;
    int nmopts = 0;
    st = get_sopts(bf, &mopts, &nmopts);
    if (st.code != 0 || nmopts <= 0 || !mopts) {
        fprintf(stderr, "[headless-tpu-worker] GetSupportedOptions failed (%d)\n", st.code);
        tpu_close(ctx);
        return -1;
    }

    for (int i = 0; i < ni; i++) {
        void *ti = NULL;
        st = get_in(ctx->graph, i, &ti);
        if (st.code != 0 || !ti) {
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        char *nm = t_name ? t_name(ti) : NULL;
        ctx->inputs[i].name = dup_cstr(nm);
        if (nm && t_free_name) t_free_name(nm);
        ctx->inputs[i].size_bytes = t_size(ti);
        if (ctx->inputs[i].size_bytes == 0) {
            fprintf(stderr, "[headless-tpu-worker] input tensor %d has zero byte size\n", i);
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        ctx->inputs[i].dtype = t_dtype ? t_dtype(ti) : -1;
        int nd = 0;
        int *sh = t_shape ? t_shape(ti, &nd) : NULL;
        if (sh && nd > 0) {
            ctx->inputs[i].ndims = nd > 8 ? 8 : nd;
            for (int k = 0; k < ctx->inputs[i].ndims; k++) ctx->inputs[i].dims[k] = sh[k];
        } else {
            ctx->inputs[i].ndims = 0;
        }
        if (sh && t_free_shape) t_free_shape(sh);

        st = alloc_buf3(bf, ti, mopts[0], &ctx->inputs[i].buf);
        if (st.code != 0 || !ctx->inputs[i].buf) {
            fprintf(stderr, "[headless-tpu-worker] AllocateBuffer3(in[%d]) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        st = map_dev(ctx->inputs[i].buf);
        if (st.code != 0) {
            fprintf(stderr, "[headless-tpu-worker] MapToDevice(in[%d]) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
    }

    for (int i = 0; i < no; i++) {
        void *to = NULL;
        st = get_out(ctx->graph, i, &to);
        if (st.code != 0 || !to) {
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        char *nm = t_name ? t_name(to) : NULL;
        ctx->outputs[i].name = dup_cstr(nm);
        if (nm && t_free_name) t_free_name(nm);
        ctx->outputs[i].size_bytes = t_size(to);
        if (ctx->outputs[i].size_bytes == 0) {
            fprintf(stderr, "[headless-tpu-worker] output tensor %d has zero byte size\n", i);
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        ctx->outputs[i].dtype = t_dtype ? t_dtype(to) : -1;
        int nd = 0;
        int *sh = t_shape ? t_shape(to, &nd) : NULL;
        if (sh && nd > 0) {
            ctx->outputs[i].ndims = nd > 8 ? 8 : nd;
            for (int k = 0; k < ctx->outputs[i].ndims; k++) ctx->outputs[i].dims[k] = sh[k];
        } else {
            ctx->outputs[i].ndims = 0;
        }
        if (sh && t_free_shape) t_free_shape(sh);

        st = alloc_buf3(bf, to, mopts[0], &ctx->outputs[i].buf);
        if (st.code != 0 || !ctx->outputs[i].buf) {
            fprintf(stderr, "[headless-tpu-worker] AllocateBuffer3(out[%d]) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
        st = map_dev(ctx->outputs[i].buf);
        if (st.code != 0) {
            fprintf(stderr, "[headless-tpu-worker] MapToDevice(out[%d]) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            if (free_sopts) free_sopts(mopts);
            tpu_close(ctx);
            return -1;
        }
    }

    if (free_sopts) free_sopts(mopts);
    return 0;
}

static int tpu_run_once(tpu_ctx_t *ctx, int power_state, int64_t *out_tpu_ns) {
    void *req = NULL;
    status_t st = ctx->create_req(ctx->vdev, ctx->graph, &req);
    if (st.code != 0 || !req) {
        fprintf(stderr, "[headless-tpu-worker] CreateInferenceRequest failed (%d): %s\n",
                st.code, st.msg ? st.msg : "");
        return -1;
    }
    if (power_state > 0 && ctx->set_pstate) {
        st = ctx->set_pstate(req, power_state);
        if (st.code != 0) {
            fprintf(stderr, "[headless-tpu-worker] SetPowerState(%d) failed (%d): %s\n",
                    power_state, st.code, st.msg ? st.msg : "");
            ctx->free_req(req);
            return -1;
        }
    }
    for (int i = 0; i < ctx->num_inputs; i++) {
        st = ctx->add_in(req, i, ctx->inputs[i].buf);
        if (st.code != 0) {
            fprintf(stderr, "[headless-tpu-worker] AddInput(%d) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            ctx->free_req(req);
            return -1;
        }
    }
    for (int i = 0; i < ctx->num_outputs; i++) {
        st = ctx->add_out(req, i, ctx->outputs[i].buf);
        if (st.code != 0) {
            fprintf(stderr, "[headless-tpu-worker] AddOutput(%d) failed (%d): %s\n",
                    i, st.code, st.msg ? st.msg : "");
            ctx->free_req(req);
            return -1;
        }
    }
    st = ctx->submit(ctx->vdev, req);
    if (st.code != 0) {
        fprintf(stderr, "[headless-tpu-worker] Submit failed (%d): %s\n",
                st.code, st.msg ? st.msg : "");
        ctx->free_req(req);
        return -1;
    }
    st = ctx->wait_req(req);
    if (st.code != 0) {
        fprintf(stderr, "[headless-tpu-worker] Request_Wait failed (%d): %s\n",
                st.code, st.msg ? st.msg : "");
        ctx->free_req(req);
        return -1;
    }
    if (out_tpu_ns && ctx->get_timing && ctx->t_tpu_ns) {
        void *timing = NULL;
        if (ctx->get_timing(req, &timing).code == 0 && timing) {
            *out_tpu_ns = ctx->t_tpu_ns(timing);
            if (ctx->free_timing) ctx->free_timing(timing);
        }
    }
    ctx->free_req(req);
    return 0;
}

static int write_tensors_json(int fd, const tensor_slot_t *slots, int count) {
    if (write_exact(fd, "[", 1) != 0) return -1;
    for (int i = 0; i < count; i++) {
        if (i > 0 && write_exact(fd, ",", 1) != 0) return -1;
        if (write_exact(fd, "{\"name\":", 8) != 0) return -1;
        if (write_json_escaped(fd, slots[i].name) != 0) return -1;
        if (dprintf(fd, ",\"bytes\":%zu,\"dtype\":%d,\"shape\":[", slots[i].size_bytes, slots[i].dtype) < 0) {
            return -1;
        }
        for (int k = 0; k < slots[i].ndims; k++) {
            if (dprintf(fd, "%s%d", k ? "," : "", slots[i].dims[k]) < 0) return -1;
        }
        if (write_exact(fd, "]}", 2) != 0) return -1;
    }
    return write_exact(fd, "]", 1);
}

/* -------------------------------------------------------------------------
 * Subcommands
 * ------------------------------------------------------------------------- */

static int cmd_compile(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "Usage: headless-tpu-worker compile <model.tflite> <out.dgc> [--cache-dir DIR] [--token TOK] [--chip-type N]\n");
        return 2;
    }
    const char *in_path = argv[2];
    const char *out_path = argv[3];
    const char *cache_dir = "/tmp/headless-tpu-cache";
    const char *token = "headless_model";
    int chip_type = default_chip_type();

    for (int i = 4; i < argc; i++) {
        if (strcmp(argv[i], "--cache-dir") == 0 && i + 1 < argc) cache_dir = argv[++i];
        else if (strcmp(argv[i], "--token") == 0 && i + 1 < argc) token = argv[++i];
        else if (strcmp(argv[i], "--chip-type") == 0 && i + 1 < argc) chip_type = atoi(argv[++i]);
        else {
            fprintf(stderr, "[headless-tpu-worker] unknown option: %s\n", argv[i]);
            return 2;
        }
    }

    int proto_fd = open_proto_fd();
    if (proto_fd < 0) return 1;

    size_t dgc_len = 0;
    double compile_ms = 0.0;
    unsigned char *dgc = compile_tflite(in_path, cache_dir, token, chip_type, &dgc_len, &compile_ms);
    if (!dgc) {
        close(proto_fd);
        return 1;
    }

    int wfd = open(out_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (wfd < 0 || write_exact(wfd, dgc, dgc_len) != 0) {
        fprintf(stderr, "[headless-tpu-worker] failed to write %s\n", out_path);
        if (wfd >= 0) close(wfd);
        free(dgc);
        close(proto_fd);
        return 1;
    }
    close(wfd);
    free(dgc);

    int rc = (dprintf(proto_fd, "{\"status\":\"ok\",\"out_bytes\":%zu,\"compile_ms\":%.2f,\"chip_type\":%d}\n",
                      dgc_len, compile_ms, chip_type) < 0) ? 1 : 0;
    close(proto_fd);
    return rc;
}

static int cmd_infer(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: headless-tpu-worker infer <model.tflite|model.dgc> [--input FILE] [--output-prefix PFX] [--power-state N] [--iters N] [--warmup N] [--cache-dir DIR] [--token TOK] [--chip-type N]\n");
        return 2;
    }
    const char *model_path = argv[2];
    const char *input_path = NULL;
    const char *out_prefix = NULL;
    const char *cache_dir = "/tmp/headless-tpu-cache";
    const char *token = "headless_model";
    int power_state = DEFAULT_PSTATE;
    int iters = 1;
    int warmup = 0;
    int chip_type = default_chip_type();

    for (int i = 3; i < argc; i++) {
        if (strcmp(argv[i], "--input") == 0 && i + 1 < argc) input_path = argv[++i];
        else if (strcmp(argv[i], "--output-prefix") == 0 && i + 1 < argc) out_prefix = argv[++i];
        else if (strcmp(argv[i], "--power-state") == 0 && i + 1 < argc) power_state = atoi(argv[++i]);
        else if (strcmp(argv[i], "--iters") == 0 && i + 1 < argc) iters = atoi(argv[++i]);
        else if (strcmp(argv[i], "--warmup") == 0 && i + 1 < argc) warmup = atoi(argv[++i]);
        else if (strcmp(argv[i], "--cache-dir") == 0 && i + 1 < argc) cache_dir = argv[++i];
        else if (strcmp(argv[i], "--token") == 0 && i + 1 < argc) token = argv[++i];
        else if (strcmp(argv[i], "--chip-type") == 0 && i + 1 < argc) chip_type = atoi(argv[++i]);
        else {
            fprintf(stderr, "[headless-tpu-worker] unknown option: %s\n", argv[i]);
            return 2;
        }
    }
    if (iters < 1) iters = 1;
    if (warmup < 0) warmup = 0;

    int proto_fd = open_proto_fd();
    if (proto_fd < 0) return 1;

    size_t dgc_len = 0;
    double compile_ms = 0.0;
    unsigned char *dgc = load_or_compile_dgc(model_path, cache_dir, token, chip_type, &dgc_len, &compile_ms);
    if (!dgc) {
        close(proto_fd);
        return 1;
    }

    tpu_ctx_t ctx;
    if (tpu_open(&ctx, dgc, dgc_len) != 0) {
        free(dgc);
        close(proto_fd);
        return 1;
    }
    free(dgc);

    int exit_code = 1;

    for (int i = 0; i < ctx.num_inputs; i++) {
        void *p = NULL;
        status_t st = ctx.map_host(ctx.inputs[i].buf, &p);
        if (st.code != 0 || !p) {
            fprintf(stderr, "[headless-tpu-worker] MapToHost(in[%d]) failed (%d)\n", i, st.code);
            goto cleanup;
        }
        memset(p, 0, ctx.inputs[i].size_bytes);
        if (i == 0 && input_path) {
            int ifd = open(input_path, O_RDONLY);
            if (ifd < 0) {
                fprintf(stderr, "[headless-tpu-worker] failed to open input: %s\n", input_path);
                ctx.unmap_host(ctx.inputs[i].buf);
                goto cleanup;
            }
            int rrc = read_exact(ifd, p, ctx.inputs[i].size_bytes);
            close(ifd);
            if (rrc != 1) {
                fprintf(stderr, "[headless-tpu-worker] input %s shorter than expected %zu bytes\n",
                        input_path, ctx.inputs[i].size_bytes);
                ctx.unmap_host(ctx.inputs[i].buf);
                goto cleanup;
            }
        }
        ctx.unmap_host(ctx.inputs[i].buf);
        if (ctx.flush_buf) ctx.flush_buf(ctx.inputs[i].buf);
    }

    tpu_acquire_wakelock(&ctx, power_state);

    for (int w = 0; w < warmup; w++) {
        if (tpu_run_once(&ctx, power_state, NULL) != 0) goto cleanup;
    }

    int64_t total_tpu_ns = 0;
    double t_start = now_ms();
    for (int it = 0; it < iters; it++) {
        int64_t tns = 0;
        if (tpu_run_once(&ctx, power_state, &tns) != 0) goto cleanup;
        total_tpu_ns += tns;
    }
    double t_wall = now_ms() - t_start;

    if (out_prefix) {
        size_t plen = strlen(out_prefix);
        char path[512];
        if (plen + 16 >= sizeof(path)) {
            fprintf(stderr, "[headless-tpu-worker] --output-prefix path too long (%zu bytes)\n", plen);
            goto cleanup;
        }
        for (int i = 0; i < ctx.num_outputs; i++) {
            if (ctx.inval_buf) ctx.inval_buf(ctx.outputs[i].buf);
            void *p = NULL;
            if (ctx.map_host(ctx.outputs[i].buf, &p).code != 0 || !p) {
                fprintf(stderr, "[headless-tpu-worker] MapToHost(out[%d]) failed\n", i);
                goto cleanup;
            }
            memcpy(path, out_prefix, plen);
            size_t k = plen;
            path[k++] = '_';
            if (i >= 10) path[k++] = (char)('0' + (i / 10));
            path[k++] = (char)('0' + (i % 10));
            path[k++] = '.'; path[k++] = 'b'; path[k++] = 'i'; path[k++] = 'n'; path[k] = '\0';
            int wfd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
            if (wfd < 0 || write_exact(wfd, p, ctx.outputs[i].size_bytes) != 0) {
                fprintf(stderr, "[headless-tpu-worker] failed to write %s\n", path);
                if (wfd >= 0) close(wfd);
                ctx.unmap_host(ctx.outputs[i].buf);
                goto cleanup;
            }
            close(wfd);
            ctx.unmap_host(ctx.outputs[i].buf);
        }
    }

    double wall_per_inf = t_wall / (double)iters;
    double fps = (t_wall > 0.0) ? ((double)iters * 1000.0 / t_wall) : 0.0;
    double tpu_ms = (double)total_tpu_ns / (double)iters / 1e6;

    if (dprintf(proto_fd,
                "{\"status\":\"ok\",\"power_state\":%d,\"iters\":%d,\"warmup\":%d,"
                "\"dgc_bytes\":%zu,\"compile_ms\":%.2f,\"wall_ms_per_inf\":%.3f,"
                "\"fps\":%.2f,\"tpu_work_ms\":%.3f,\"inputs\":",
                power_state, iters, warmup, dgc_len, compile_ms, wall_per_inf, fps, tpu_ms) < 0 ||
        write_tensors_json(proto_fd, ctx.inputs, ctx.num_inputs) != 0 ||
        write_exact(proto_fd, ",\"outputs\":", 11) != 0 ||
        write_tensors_json(proto_fd, ctx.outputs, ctx.num_outputs) != 0 ||
        write_exact(proto_fd, "}\n", 2) != 0) {
        fprintf(stderr, "[headless-tpu-worker] failed writing infer JSON result\n");
        goto cleanup;
    }

    exit_code = 0;

cleanup:
    tpu_close(&ctx);
    close(proto_fd);
    return exit_code;
}

static int cmd_serve(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: headless-tpu-worker serve <model.tflite|model.dgc> [--power-state N] [--cache-dir DIR] [--token TOK] [--chip-type N]\n");
        return 2;
    }
    const char *model_path = argv[2];
    const char *cache_dir = "/tmp/headless-tpu-cache";
    const char *token = "headless_model";
    int power_state = DEFAULT_PSTATE;
    int chip_type = default_chip_type();

    for (int i = 3; i < argc; i++) {
        if (strcmp(argv[i], "--power-state") == 0 && i + 1 < argc) power_state = atoi(argv[++i]);
        else if (strcmp(argv[i], "--cache-dir") == 0 && i + 1 < argc) cache_dir = argv[++i];
        else if (strcmp(argv[i], "--token") == 0 && i + 1 < argc) token = argv[++i];
        else if (strcmp(argv[i], "--chip-type") == 0 && i + 1 < argc) chip_type = atoi(argv[++i]);
        else {
            fprintf(stderr, "[headless-tpu-worker] unknown option: %s\n", argv[i]);
            return 2;
        }
    }

    int proto_fd = open_proto_fd();
    if (proto_fd < 0) return 1;

    size_t dgc_len = 0;
    double compile_ms = 0.0;
    unsigned char *dgc = load_or_compile_dgc(model_path, cache_dir, token, chip_type, &dgc_len, &compile_ms);
    if (!dgc) {
        close(proto_fd);
        return 1;
    }

    tpu_ctx_t ctx;
    if (tpu_open(&ctx, dgc, dgc_len) != 0) {
        free(dgc);
        close(proto_fd);
        return 1;
    }
    free(dgc);

    int exit_code = 1;

    /* Emit single-line JSON readiness header before entering binary frame loop. */
    if (dprintf(proto_fd, "{\"status\":\"ready\",\"power_state\":%d,\"dgc_bytes\":%zu,\"compile_ms\":%.2f,\"inputs\":",
                power_state, dgc_len, compile_ms) < 0 ||
        write_tensors_json(proto_fd, ctx.inputs, ctx.num_inputs) != 0 ||
        write_exact(proto_fd, ",\"outputs\":", 11) != 0 ||
        write_tensors_json(proto_fd, ctx.outputs, ctx.num_outputs) != 0 ||
        write_exact(proto_fd, "}\n", 2) != 0) {
        fprintf(stderr, "[headless-tpu-worker] failed writing serve readiness header\n");
        goto cleanup;
    }

    exit_code = 0;
    for (;;) {
        int eof = 0;
        for (int i = 0; i < ctx.num_inputs; i++) {
            void *p = NULL;
            if (ctx.map_host(ctx.inputs[i].buf, &p).code != 0 || !p) {
                fprintf(stderr, "[headless-tpu-worker] MapToHost(in[%d]) failed\n", i);
                exit_code = 1;
                eof = 1;
                break;
            }
            int rrc = read_exact_idle_wl(&ctx, 0, p, ctx.inputs[i].size_bytes);
            ctx.unmap_host(ctx.inputs[i].buf);
            if (rrc == 0 && i == 0) {
                eof = 1;
                break;
            }
            if (rrc != 1) {
                fprintf(stderr, "[headless-tpu-worker] truncated frame on stdin (in[%d])\n", i);
                exit_code = 1;
                eof = 1;
                break;
            }
            if (ctx.flush_buf) ctx.flush_buf(ctx.inputs[i].buf);
        }
        if (eof) break;

        if (!ctx.wl_acquired) {
            tpu_acquire_wakelock(&ctx, power_state);
        }
        if (tpu_run_once(&ctx, power_state, NULL) != 0) {
            exit_code = 1;
            break;
        }

        for (int i = 0; i < ctx.num_outputs; i++) {
            if (ctx.inval_buf) ctx.inval_buf(ctx.outputs[i].buf);
            void *p = NULL;
            if (ctx.map_host(ctx.outputs[i].buf, &p).code != 0 || !p) {
                fprintf(stderr, "[headless-tpu-worker] MapToHost(out[%d]) failed\n", i);
                exit_code = 1;
                eof = 1;
                break;
            }
            int wrc = write_exact_idle_wl(&ctx, proto_fd, p, ctx.outputs[i].size_bytes);
            ctx.unmap_host(ctx.outputs[i].buf);
            if (wrc != 0) {
                fprintf(stderr, "[headless-tpu-worker] failed writing output tensor %d to protocol fd\n", i);
                exit_code = 1;
                eof = 1;
                break;
            }
        }
        if (eof) break;
    }

cleanup:
    tpu_close(&ctx);
    close(proto_fd);
    return exit_code;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: headless-tpu-worker <compile|infer|serve> ...\n");
        return 2;
    }
    if (strcmp(argv[1], "compile") == 0) return cmd_compile(argc, argv);
    if (strcmp(argv[1], "infer") == 0) return cmd_infer(argc, argv);
    if (strcmp(argv[1], "serve") == 0) return cmd_serve(argc, argv);
    fprintf(stderr, "[headless-tpu-worker] unknown command: %s\n", argv[1]);
    return 2;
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
