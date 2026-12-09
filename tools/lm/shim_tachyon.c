/*
 * Binder-free in-process Tachyon Compute Service shim for Tensor G5 Edge TPU.
 *
 * On Android, libedgetpu_litert.so talks to com.google.edgetpu.tachyon-service
 * over Binder + FMQ, and that daemon calls into /vendor/lib64/libtachyon_core.so.
 * Because libtachyon_core.so itself has zero Binder dependencies (only libc,
 * libm, libdl, liblog) and talks directly to /dev/edgetpu-soc and /dev/dma_heap,
 * this shim bridges the TachyonComputeService / TachyonComputeSession C ABI
 * directly into libtachyon_core.so in-process using Linux eventfds and
 * mutex-guarded zero-wrap message queues.
 *
 * Linked together with tools/tpu/shim_client.c into libedgetpu_client.google.so
 * so libedgetpu_litert.so resolves both GetEdgeTpuFd and all Tachyon symbols
 * cleanly without touching Android Binder or servicemanager.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

/* ---- External Bionic libc / libdl / AStatus declarations ---- */

extern void *malloc(size_t size);
extern void free(void *ptr);
extern void *memset(void *dst, int c, size_t n);
extern void *memcpy(void *dst, const void *src, size_t n);
extern char *getenv(const char *name);
extern int fprintf(void *stream, const char *fmt, ...);
extern int fflush(void *stream);
extern void *stderr;

extern int close(int fd);
extern int fcntl(int fd, int cmd, ...);
extern long write(int fd, const void *buf, size_t count);
extern int eventfd(unsigned int initval, int flags);
extern int poll(void *fds, unsigned long nfds, int timeout);
extern int getpid(void);
extern int usleep(unsigned int usec);

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern const char *dlerror(void);

/* Oversized opaque storage for Bionic ARM64 pthread primitives (40B / 48B). */
typedef struct { uint64_t opaque[8]; } bionic_mutex_t;
typedef struct { uint64_t opaque[8]; } bionic_cond_t;

extern int pthread_mutex_init(bionic_mutex_t *m, const void *attr);
extern int pthread_mutex_destroy(bionic_mutex_t *m);
extern int pthread_mutex_lock(bionic_mutex_t *m);
extern int pthread_mutex_unlock(bionic_mutex_t *m);
extern int pthread_cond_init(bionic_cond_t *c, const void *attr);
extern int pthread_cond_destroy(bionic_cond_t *c);
extern int pthread_cond_broadcast(bionic_cond_t *c);

typedef struct AStatus AStatus;
extern AStatus *AStatus_newOk(void);
extern AStatus *AStatus_fromServiceSpecificErrorWithMessage(int32_t error, const char *message);
extern void AStatus_delete(AStatus *status);

#define RTLD_NOW 2
#define RTLD_LOCAL 0
#define EFD_CLOEXEC 02000000
#define F_DUPFD_CLOEXEC 1030
#define POLLIN 0x0001
#define TACHYON_MAX_MSG_BYTES 65536
#define TACHYON_MAX_FDS_PER_CALL 1024

static int dup_cloexec(int fd) {
    if (fd < 0) return -1;
    return fcntl(fd, F_DUPFD_CLOEXEC, 3);
}

/* Standard absl/Tachyon status codes */
#define TACHYON_OK 0
#define TACHYON_INVALID_ARGUMENT 3
#define TACHYON_RESOURCE_EXHAUSTED 8
#define TACHYON_FAILED_PRECONDITION 9
#define TACHYON_INTERNAL 13

static int tachyon_verbose(void) {
    const char *v = getenv("HEADLESS_LM_VERBOSE");
    if (v && v[0] == '1') return 1;
    v = getenv("HEADLESS_TPU_VERBOSE");
    return (v && v[0] == '1') ? 1 : 0;
}

#define TLOG(fmt, ...) do { \
    if (tachyon_verbose()) { \
        fprintf(stderr, "[tachyon-shim] " fmt "\n", ##__VA_ARGS__); \
        fflush(stderr); \
    } \
} while (0)

/* ---- libtachyon_core.so C ABI (200-byte ClientSessionConfig) ---- */

typedef struct TachyonCoreFdWithHandle {
    int32_t fd;
    int32_t pad;
    int64_t handle;
} TachyonCoreFdWithHandle;

typedef struct TachyonCoreServiceConfig {
    int32_t major_version;
    int32_t minor_version;
    uint16_t (*get_target_sdk_version_cb)(void *ctx, int32_t uid, int32_t *out_sdk);
    uint16_t (*set_qos_cb)(void *ctx, uint32_t a, uint32_t b);
} TachyonCoreServiceConfig;

typedef uint16_t (*CoreReadFmqCmdFn)(void *ctx, int64_t handle, void *buf, size_t *size_inout);
typedef uint16_t (*CoreWriteFmqRespFn)(void *ctx, int64_t handle, const void *buf, size_t size);
typedef uint16_t (*CoreSendGetFdsRespFn)(void *ctx, int64_t handle,
                                         const TachyonCoreFdWithHandle *fds,
                                         size_t count, int64_t seq_num);
typedef uint16_t (*CoreOnSessionStoppedFn)(void *ctx, int64_t handle);
typedef uint16_t (*CoreRequestFdsFn)(void *ctx, int64_t src_handle, int64_t dst_handle,
                                     const int64_t *handles, size_t count);
typedef uint16_t (*CoreSendFdsFn)(void *ctx, int64_t src_handle, int64_t dst_handle,
                                  const TachyonCoreFdWithHandle *fds, size_t count);
typedef uint16_t (*CoreBeginReadCmdFn)(void *ctx, int64_t handle, size_t *out_msg_size,
                                       void **r1, size_t *s1, void **r2, size_t *s2);
typedef uint16_t (*CoreCommitReadCmdFn)(void *ctx, int64_t handle);
typedef uint16_t (*CoreBeginWriteRespFn)(void *ctx, int64_t handle, size_t size_bytes,
                                         void **r1, size_t *s1, void **r2, size_t *s2);
typedef uint16_t (*CoreCommitWriteRespFn)(void *ctx, int64_t handle);
typedef uint16_t (*CoreMiscFn)(void *ctx, int64_t a, int64_t b, int64_t c);

typedef struct TachyonCoreClientSessionConfig {
    uint8_t is_privileged;                       /* +0 */
    uint8_t pad0[3];                             /* +1..3 */
    int32_t uid;                                 /* +4 */
    int32_t pid;                                 /* +8 */
    int32_t fd_client_death_event;               /* +12 */
    int32_t fd_fmq_command_ready_event;          /* +16 */
    int32_t fd_fmq_command_retrieved_event;      /* +20 */
    CoreReadFmqCmdFn read_fmq_command_func;      /* +24 */
    size_t max_command_message_size_in_bytes;    /* +32 */
    int32_t fd_fmq_response_writable_event;      /* +40 */
    int32_t fd_fmq_response_available_event;     /* +44 */
    CoreWriteFmqRespFn write_fmq_response_func;  /* +48 */
    size_t max_response_message_size_in_bytes;   /* +56 */
    CoreSendGetFdsRespFn send_get_fds_resp_func; /* +64 */
    CoreOnSessionStoppedFn on_session_stopped;   /* +72 */
    void *context;                               /* +80 */
    int32_t android_major_version;               /* +88 */
    int32_t android_minor_version;               /* +92 */
    int32_t core_major_version;                  /* +96 */
    int32_t core_minor_version;                  /* +100 */
    int32_t client_major_version;                /* +104 */
    int32_t client_minor_version;                /* +108 */
    CoreRequestFdsFn request_fds_func;           /* +112 */
    CoreSendFdsFn send_fds_func;                 /* +120 */
    CoreBeginReadCmdFn begin_read_cmd_func;      /* +128 */
    CoreCommitReadCmdFn commit_read_cmd_func;    /* +136 */
    CoreBeginWriteRespFn begin_write_resp_func;  /* +144 */
    CoreCommitWriteRespFn commit_write_resp_func;/* +152 */
    size_t command_queue_slots_count;            /* +160 */
    size_t response_queue_slots_count;           /* +168 */
    CoreMiscFn misc_cb1;                         /* +176 */
    CoreMiscFn misc_cb2;                         /* +184 */
    CoreMiscFn set_qos_cb;                       /* +192 */
} TachyonCoreClientSessionConfig;

/* Compile-time layout assertions (exact 200 bytes) */
typedef char assert_core_cfg_size[(sizeof(TachyonCoreClientSessionConfig) == 200) ? 1 : -1];
typedef char assert_core_cfg_ctx[(offsetof(TachyonCoreClientSessionConfig, context) == 80) ? 1 : -1];
typedef char assert_core_cfg_begin_cmd[(offsetof(TachyonCoreClientSessionConfig, begin_read_cmd_func) == 128) ? 1 : -1];
typedef char assert_core_cfg_slots[(offsetof(TachyonCoreClientSessionConfig, command_queue_slots_count) == 160) ? 1 : -1];

typedef uint16_t (*FnCoreRegisterServiceConfig)(const TachyonCoreServiceConfig *cfg);
typedef uint16_t (*FnCoreCreateClientSession)(const TachyonCoreClientSessionConfig *cfg,
                                              size_t cfg_size,
                                              int64_t *session_handle_inout);
typedef void (*FnCoreStart)(int64_t session_handle);
typedef uint16_t (*FnCoreSendClientAssignedFds)(int64_t session_handle,
                                                const TachyonCoreFdWithHandle *fds,
                                                size_t count);
typedef uint16_t (*FnCoreRequestFds)(int64_t src, int64_t dst, const int64_t *handles, size_t count);
typedef uint16_t (*FnCoreSendFds)(int64_t src, int64_t dst, const TachyonCoreFdWithHandle *fds, size_t count);
typedef uint16_t (*FnCoreShutdown)(void);
typedef void (*FnCoreSetVlogLevel)(int level);

typedef struct CoreApi {
    int loaded;
    void *dl_handle;
    FnCoreRegisterServiceConfig register_service_config;
    FnCoreCreateClientSession create_client_session;
    FnCoreStart start;
    FnCoreSendClientAssignedFds send_client_assigned_fds;
    FnCoreRequestFds request_fds;
    FnCoreSendFds send_fds;
    FnCoreShutdown shutdown;
    FnCoreSetVlogLevel set_vlog_level;
} CoreApi;

static CoreApi g_core;
/* Atomic init state: 0=uninit, 1=loading, 2=ready, -1=failed */
static int g_core_state = 0;
static int64_t g_next_mem_handle = 1;
static int64_t g_next_session_id = 1;

static uint16_t svc_noop_sdk_cb(void *ctx, int32_t uid, int32_t *out_sdk) {
    (void)ctx;
    (void)uid;
    if (out_sdk) *out_sdk = 35;
    return TACHYON_OK;
}

static uint16_t svc_noop_qos_cb(void *ctx, uint32_t a, uint32_t b) {
    (void)ctx;
    (void)a;
    (void)b;
    return TACHYON_OK;
}

static int ensure_core_loaded(char *err_buf, size_t err_cap) {
    for (;;) {
        int st = __atomic_load_n(&g_core_state, __ATOMIC_ACQUIRE);
        if (st == 2) return 0;
        if (st == -1) {
            if (err_buf && err_cap >= 36) memcpy(err_buf, "Failed to load libtachyon_core.so", 34);
            return -1;
        }
        if (st == 1) {
            usleep(1000);
            continue;
        }
        int expected = 0;
        if (__atomic_compare_exchange_n(&g_core_state, &expected, 1, 0,
                                        __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
            break;
        }
    }

    void *h = dlopen("libtachyon_core.so", RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        h = dlopen("/vendor/lib64/libtachyon_core.so", RTLD_NOW | RTLD_LOCAL);
    }
    if (!h) {
        const char *e = dlerror();
        TLOG("dlopen(libtachyon_core.so) failed: %s", e ? e : "(null)");
        if (err_buf && err_cap >= 36) {
            const char *msg = "Failed to dlopen libtachyon_core.so";
            memcpy(err_buf, msg, 36);
        }
        __atomic_store_n(&g_core_state, -1, __ATOMIC_RELEASE);
        return -1;
    }

    g_core.dl_handle = h;
    g_core.register_service_config = (FnCoreRegisterServiceConfig)dlsym(h, "TachyonCore_RegisterServiceConfig");
    g_core.create_client_session = (FnCoreCreateClientSession)dlsym(h, "TachyonCore_CreateClientSession");
    g_core.start = (FnCoreStart)dlsym(h, "TachyonCore_Start");
    g_core.send_client_assigned_fds = (FnCoreSendClientAssignedFds)dlsym(h, "TachyonCore_SendClientAssignedFds");
    g_core.request_fds = (FnCoreRequestFds)dlsym(h, "TachyonCore_RequestFdsForGivenHandles");
    g_core.send_fds = (FnCoreSendFds)dlsym(h, "TachyonCore_SendFdsForRequestedHandles");
    g_core.shutdown = (FnCoreShutdown)dlsym(h, "TachyonCore_Shutdown");
    g_core.set_vlog_level = (FnCoreSetVlogLevel)dlsym(h, "TachyonCore_SetVlogLevel");

    if (!g_core.create_client_session || !g_core.start || !g_core.send_client_assigned_fds) {
        TLOG("Missing core symbols in libtachyon_core.so");
        if (err_buf && err_cap >= 28) {
            const char *msg = "Missing TachyonCore symbols";
            memcpy(err_buf, msg, 28);
        }
        __atomic_store_n(&g_core_state, -1, __ATOMIC_RELEASE);
        return -1;
    }

    if (g_core.set_vlog_level && tachyon_verbose()) {
        g_core.set_vlog_level(2);
    }

    if (g_core.register_service_config) {
        TachyonCoreServiceConfig scfg;
        memset(&scfg, 0, sizeof(scfg));
        scfg.major_version = 1;
        scfg.minor_version = 12;
        scfg.get_target_sdk_version_cb = svc_noop_sdk_cb;
        scfg.set_qos_cb = svc_noop_qos_cb;
        uint16_t rc = g_core.register_service_config(&scfg);
        TLOG("TachyonCore_RegisterServiceConfig -> %u", (unsigned)rc);
    }

    g_core.loaded = 1;
    __atomic_store_n(&g_core_state, 2, __ATOMIC_RELEASE);
    return 0;
}

/* ---- Thread-safe in-process message queue ---- */

#define MSG_QUEUE_MAX_ITEMS 1024

typedef struct MsgEntry {
    void *data;
    size_t size;
} MsgEntry;

typedef struct MsgQueue {
    bionic_mutex_t mu;
    MsgEntry items[MSG_QUEUE_MAX_ITEMS];
    size_t head;
    size_t tail;
    size_t count;
    size_t capacity;
    size_t max_msg_size;
    /* Staged write in progress (beginWrite -> commitWrite) */
    void *pending_write_buf;
    size_t pending_write_size;
    /* Staged read in progress (beginRead -> commitRead) */
    int pending_read_active;
} MsgQueue;

static void mq_init(MsgQueue *q, size_t cap, size_t max_msg_size) {
    memset(q, 0, sizeof(*q));
    pthread_mutex_init(&q->mu, NULL);
    if (cap == 0 || cap > MSG_QUEUE_MAX_ITEMS) cap = MSG_QUEUE_MAX_ITEMS;
    q->capacity = cap;
    q->max_msg_size = max_msg_size ? max_msg_size : TACHYON_MAX_MSG_BYTES;
}

static void mq_destroy(MsgQueue *q) {
    pthread_mutex_lock(&q->mu);
    while (q->count > 0) {
        free(q->items[q->head].data);
        q->items[q->head].data = NULL;
        q->head = (q->head + 1) % MSG_QUEUE_MAX_ITEMS;
        q->count--;
    }
    if (q->pending_write_buf) {
        free(q->pending_write_buf);
        q->pending_write_buf = NULL;
    }
    pthread_mutex_unlock(&q->mu);
    pthread_mutex_destroy(&q->mu);
}

static uint16_t mq_begin_write(MsgQueue *q, size_t size_bytes,
                               void **r1, size_t *s1, void **r2, size_t *s2) {
    if (!r1 || !s1 || !r2 || !s2 || size_bytes == 0 || size_bytes > q->max_msg_size) {
        return TACHYON_INVALID_ARGUMENT;
    }
    pthread_mutex_lock(&q->mu);
    if (q->pending_write_buf != NULL) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_FAILED_PRECONDITION;
    }
    if (q->count >= q->capacity) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_RESOURCE_EXHAUSTED;
    }
    void *buf = malloc(size_bytes);
    if (!buf) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_RESOURCE_EXHAUSTED;
    }
    q->pending_write_buf = buf;
    q->pending_write_size = size_bytes;
    *r1 = buf;
    *s1 = size_bytes;
    *r2 = NULL;
    *s2 = 0;
    pthread_mutex_unlock(&q->mu);
    return TACHYON_OK;
}

static uint16_t mq_commit_write(MsgQueue *q) {
    pthread_mutex_lock(&q->mu);
    if (!q->pending_write_buf) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_FAILED_PRECONDITION;
    }
    q->items[q->tail].data = q->pending_write_buf;
    q->items[q->tail].size = q->pending_write_size;
    q->tail = (q->tail + 1) % MSG_QUEUE_MAX_ITEMS;
    q->count++;
    q->pending_write_buf = NULL;
    q->pending_write_size = 0;
    pthread_mutex_unlock(&q->mu);
    return TACHYON_OK;
}

static uint16_t mq_begin_read(MsgQueue *q, size_t *out_msg_size,
                              void **r1, size_t *s1, void **r2, size_t *s2) {
    if (!out_msg_size || !r1 || !s1 || !r2 || !s2) {
        return TACHYON_INVALID_ARGUMENT;
    }
    pthread_mutex_lock(&q->mu);
    if (q->pending_read_active) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_FAILED_PRECONDITION;
    }
    if (q->count == 0) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_RESOURCE_EXHAUSTED;
    }
    q->pending_read_active = 1;
    *out_msg_size = q->items[q->head].size;
    *r1 = q->items[q->head].data;
    *s1 = q->items[q->head].size;
    *r2 = NULL;
    *s2 = 0;
    pthread_mutex_unlock(&q->mu);
    return TACHYON_OK;
}

static uint16_t mq_commit_read(MsgQueue *q) {
    pthread_mutex_lock(&q->mu);
    if (!q->pending_read_active || q->count == 0) {
        pthread_mutex_unlock(&q->mu);
        return TACHYON_FAILED_PRECONDITION;
    }
    free(q->items[q->head].data);
    q->items[q->head].data = NULL;
    q->items[q->head].size = 0;
    q->head = (q->head + 1) % MSG_QUEUE_MAX_ITEMS;
    q->count--;
    q->pending_read_active = 0;
    pthread_mutex_unlock(&q->mu);
    return TACHYON_OK;
}

static uint16_t mq_write_copy(MsgQueue *q, const void *buf, size_t size) {
    void *r1 = NULL, *r2 = NULL;
    size_t s1 = 0, s2 = 0;
    uint16_t rc = mq_begin_write(q, size, &r1, &s1, &r2, &s2);
    if (rc != TACHYON_OK) return rc;
    memcpy(r1, buf, size);
    return mq_commit_write(q);
}

static uint16_t mq_read_copy(MsgQueue *q, void *buf, size_t *size_inout) {
    if (!buf || !size_inout) return TACHYON_INVALID_ARGUMENT;
    size_t msg_sz = 0, s1 = 0, s2 = 0;
    void *r1 = NULL, *r2 = NULL;
    uint16_t rc = mq_begin_read(q, &msg_sz, &r1, &s1, &r2, &s2);
    if (rc != TACHYON_OK) return rc;
    if (msg_sz > *size_inout) {
        pthread_mutex_lock(&q->mu);
        q->pending_read_active = 0;
        pthread_mutex_unlock(&q->mu);
        return TACHYON_RESOURCE_EXHAUSTED;
    }
    memcpy(buf, r1, msg_sz);
    *size_inout = msg_sz;
    return mq_commit_read(q);
}

/* ---- Tachyon Client HAL Types ---- */

typedef AStatus TachyonStatus;

typedef void (*TachyonGetFdsCallback)(void *user_data, int *fds, int64_t *handles,
                                      int count, int64_t seq_num);

typedef struct TachyonMessage {
    void *data;
    size_t size;
} TachyonMessage;

typedef struct TachyonComputeSessionConfig {
    uint8_t privileged;
    int32_t session_type;
    int32_t client_major;
    int32_t client_minor;
    size_t cmd_slots;
    size_t resp_slots;
    TachyonGetFdsCallback get_fds_cb;
    void *get_fds_ud;
} TachyonComputeSessionConfig;

typedef struct TachyonComputeService {
    int alive;
} TachyonComputeService;

typedef struct TachyonComputeSession {
    int64_t handle;
    int32_t core_major;
    int32_t core_minor;

    /* Local copies of the 5 eventfds (core gets dup'd fds; client gets dup'd fds) */
    int fd_death;
    int fd_cmd_ready;
    int fd_cmd_retrieved;
    int fd_resp_writable;
    int fd_resp_available;
    int fd_stopped;

    MsgQueue cmd_q;
    MsgQueue resp_q;

    bionic_mutex_t cb_mu;
    TachyonGetFdsCallback get_fds_cb;
    void *get_fds_ud;

    int stopped;
} TachyonComputeSession;

/* ---- Core -> Shim callbacks ---- */

static uint16_t core_cb_read_cmd(void *ctx, int64_t handle, void *buf, size_t *size_inout) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_read_copy(&s->cmd_q, buf, size_inout);
}

static uint16_t core_cb_write_resp(void *ctx, int64_t handle, const void *buf, size_t size) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_write_copy(&s->resp_q, buf, size);
}

static uint16_t core_cb_begin_read_cmd(void *ctx, int64_t handle, size_t *out_msg_size,
                                       void **r1, size_t *s1, void **r2, size_t *s2) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_begin_read(&s->cmd_q, out_msg_size, r1, s1, r2, s2);
}

static uint16_t core_cb_commit_read_cmd(void *ctx, int64_t handle) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_commit_read(&s->cmd_q);
}

static uint16_t core_cb_begin_write_resp(void *ctx, int64_t handle, size_t size_bytes,
                                         void **r1, size_t *s1, void **r2, size_t *s2) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_begin_write(&s->resp_q, size_bytes, r1, s1, r2, s2);
}

static uint16_t core_cb_commit_write_resp(void *ctx, int64_t handle) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return mq_commit_write(&s->resp_q);
}

static uint16_t core_cb_send_get_fds_resp(void *ctx, int64_t handle,
                                          const TachyonCoreFdWithHandle *fds,
                                          size_t count, int64_t seq_num) {
    (void)handle;
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    if (!s) return TACHYON_INVALID_ARGUMENT;

    pthread_mutex_lock(&s->cb_mu);
    TachyonGetFdsCallback cb = s->get_fds_cb;
    void *ud = s->get_fds_ud;
    pthread_mutex_unlock(&s->cb_mu);

    TLOG("core_cb_send_get_fds_resp count=%zu seq=%lld cb=%p",
         count, (long long)seq_num, (void *)cb);

    if (!cb) return TACHYON_FAILED_PRECONDITION;

    int *fd_arr = NULL;
    int64_t *hdl_arr = NULL;
    if (count > 0) {
        fd_arr = (int *)malloc(count * sizeof(int));
        hdl_arr = (int64_t *)malloc(count * sizeof(int64_t));
        if (!fd_arr || !hdl_arr) {
            free(fd_arr);
            free(hdl_arr);
            return TACHYON_RESOURCE_EXHAUSTED;
        }
        for (size_t i = 0; i < count; i++) {
            /* Dup each fd (CLOEXEC) so client owns its independent descriptor */
            if (fds[i].fd >= 0) {
                fd_arr[i] = dup_cloexec(fds[i].fd);
                if (fd_arr[i] < 0) {
                    for (size_t j = 0; j < i; j++) {
                        if (fd_arr[j] >= 0) close(fd_arr[j]);
                    }
                    free(fd_arr);
                    free(hdl_arr);
                    return TACHYON_RESOURCE_EXHAUSTED;
                }
            } else {
                fd_arr[i] = -1;
            }
            hdl_arr[i] = fds[i].handle;
            TLOG("  get_fds[%zu]: core_fd=%d -> dup_fd=%d handle=%lld",
                 i, fds[i].fd, fd_arr[i], (long long)hdl_arr[i]);
        }
    }

    cb(ud, fd_arr, hdl_arr, (int)count, seq_num);

    free(fd_arr);
    free(hdl_arr);
    return TACHYON_OK;
}

static uint16_t core_cb_on_session_stopped(void *ctx, int64_t handle) {
    TachyonComputeSession *s = (TachyonComputeSession *)ctx;
    TLOG("core_cb_on_session_stopped handle=%lld", (long long)handle);
    if (s) {
        pthread_mutex_lock(&s->cb_mu);
        int fd = s->fd_stopped;
        if (fd >= 0) {
            uint64_t one = 1;
            (void)write(fd, &one, sizeof(one));
        }
        __atomic_store_n(&s->stopped, 1, __ATOMIC_RELEASE);
        pthread_mutex_unlock(&s->cb_mu);
    }
    return TACHYON_OK;
}

static uint16_t core_cb_request_fds(void *ctx, int64_t src_handle, int64_t dst_handle,
                                    const int64_t *handles, size_t count) {
    (void)ctx;
    if (g_core.request_fds) {
        return g_core.request_fds(src_handle, dst_handle, handles, count);
    }
    return TACHYON_OK;
}

static uint16_t core_cb_send_fds(void *ctx, int64_t src_handle, int64_t dst_handle,
                                 const TachyonCoreFdWithHandle *fds, size_t count) {
    (void)ctx;
    if (g_core.send_fds) {
        return g_core.send_fds(src_handle, dst_handle, fds, count);
    }
    return TACHYON_OK;
}

static uint16_t core_cb_misc_ok(void *ctx, int64_t a, int64_t b, int64_t c) {
    (void)ctx;
    (void)a;
    (void)b;
    (void)c;
    return TACHYON_OK;
}

/* ---- Exported Tachyon Client C API ---- */

int TachyonFunctions_getMajorVersion(void) {
    return 1;
}

int TachyonFunctions_getMinorVersion(void) {
    return 12;
}

int64_t TachyonFunctions_getNextCrossSessionMemoryHandle(void) {
    return __atomic_fetch_add(&g_next_mem_handle, 1, __ATOMIC_RELAXED);
}

const char *TachyonStatusCode_toString(int code) {
    static const char *const kNames[17] = {
        "OK",
        "CANCELLED",
        "UNKNOWN",
        "INVALID_ARGUMENT",
        "DEADLINE_EXCEEDED",
        "NOT_FOUND",
        "ALREADY_EXISTS",
        "PERMISSION_DENIED",
        "RESOURCE_EXHAUSTED",
        "FAILED_PRECONDITION",
        "ABORTED",
        "OUT_OF_RANGE",
        "UNIMPLEMENTED",
        "INTERNAL",
        "UNAVAILABLE",
        "DATA_LOSS",
        "UNAUTHENTICATED",
    };
    if (code >= 0 && code <= 16) return kNames[code];
    return "UNKNOWN";
}

const AStatus *TachyonStatus_getAStatus(const TachyonStatus *status) {
    return (const AStatus *)status;
}

void TachyonStatus_destroy(TachyonStatus *status) {
    AStatus_delete((AStatus *)status);
}

TachyonComputeSessionConfig *TachyonComputeSessionConfig_create(void) {
    TachyonComputeSessionConfig *cfg =
        (TachyonComputeSessionConfig *)malloc(sizeof(TachyonComputeSessionConfig));
    if (!cfg) return NULL;
    memset(cfg, 0, sizeof(*cfg));
    cfg->privileged = 1;
    cfg->client_major = 1;
    cfg->client_minor = 12;
    cfg->cmd_slots = 256;
    cfg->resp_slots = 256;
    return cfg;
}

void TachyonComputeSessionConfig_destroy(TachyonComputeSessionConfig *cfg) {
    free(cfg);
}

void TachyonComputeSessionConfig_setPrivileged(TachyonComputeSessionConfig *cfg, int privileged) {
    if (cfg) cfg->privileged = (uint8_t)(privileged ? 1 : 0);
}

void TachyonComputeSessionConfig_setSessionType(TachyonComputeSessionConfig *cfg, int session_type) {
    if (cfg) cfg->session_type = session_type;
}

void TachyonComputeSessionConfig_setClientVersion(TachyonComputeSessionConfig *cfg,
                                                  int major, int minor) {
    if (cfg) {
        cfg->client_major = major;
        cfg->client_minor = minor;
    }
}

void TachyonComputeSessionConfig_setCommandQueueSlotsCount(TachyonComputeSessionConfig *cfg,
                                                           size_t slots) {
    if (cfg) cfg->cmd_slots = slots;
}

void TachyonComputeSessionConfig_setResponseQueueSlotsCount(TachyonComputeSessionConfig *cfg,
                                                            size_t slots) {
    if (cfg) cfg->resp_slots = slots;
}

void TachyonComputeSessionConfig_setGetFdsResponseCallback(TachyonComputeSessionConfig *cfg,
                                                           TachyonGetFdsCallback cb,
                                                           void *user_data) {
    if (cfg) {
        cfg->get_fds_cb = cb;
        cfg->get_fds_ud = user_data;
    }
}

TachyonStatus *TachyonComputeService_create(void *death_recipient,
                                            TachyonComputeService **out_service) {
    (void)death_recipient;
    if (!out_service) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "out_service is null");
    }
    char err_buf[128];
    memset(err_buf, 0, sizeof(err_buf));
    if (ensure_core_loaded(err_buf, sizeof(err_buf)) != 0) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INTERNAL, err_buf);
    }

    TachyonComputeService *svc = (TachyonComputeService *)malloc(sizeof(TachyonComputeService));
    if (!svc) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                           "OOM creating TachyonComputeService");
    }
    svc->alive = 1;
    *out_service = svc;
    TLOG("TachyonComputeService_create -> %p", (void *)svc);
    return AStatus_newOk();
}

void TachyonComputeService_destroy(TachyonComputeService *svc) {
    free(svc);
}

int TachyonComputeService_isAlive(const TachyonComputeService *svc) {
    return (svc && svc->alive) ? 1 : 0;
}

TachyonStatus *TachyonComputeService_createSession(TachyonComputeService *svc,
                                                   const TachyonComputeSessionConfig *cfg,
                                                   TachyonComputeSession **out_session) {
    if (!svc || !cfg || !out_session) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid argument to createSession");
    }
    TachyonComputeSession *s = (TachyonComputeSession *)malloc(sizeof(TachyonComputeSession));
    if (!s) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                           "OOM creating TachyonComputeSession");
    }
    memset(s, 0, sizeof(*s));
    s->handle = __atomic_fetch_add(&g_next_session_id, 1, __ATOMIC_RELAXED);
    s->core_major = 1;
    s->core_minor = 12;
    s->fd_death = eventfd(0, EFD_CLOEXEC);
    s->fd_cmd_ready = eventfd(0, EFD_CLOEXEC);
    s->fd_cmd_retrieved = eventfd(0, EFD_CLOEXEC);
    s->fd_resp_writable = eventfd(0, EFD_CLOEXEC);
    s->fd_resp_available = eventfd(0, EFD_CLOEXEC);
    s->fd_stopped = eventfd(0, EFD_CLOEXEC);
    if (s->fd_death < 0 || s->fd_cmd_ready < 0 || s->fd_cmd_retrieved < 0 ||
        s->fd_resp_writable < 0 || s->fd_resp_available < 0 || s->fd_stopped < 0) {
        if (s->fd_death >= 0) close(s->fd_death);
        if (s->fd_cmd_ready >= 0) close(s->fd_cmd_ready);
        if (s->fd_cmd_retrieved >= 0) close(s->fd_cmd_retrieved);
        if (s->fd_resp_writable >= 0) close(s->fd_resp_writable);
        if (s->fd_resp_available >= 0) close(s->fd_resp_available);
        if (s->fd_stopped >= 0) close(s->fd_stopped);
        free(s);
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INTERNAL,
                                                           "eventfd() failed");
    }

    size_t cmd_slots = cfg->cmd_slots ? cfg->cmd_slots : 256;
    size_t resp_slots = cfg->resp_slots ? cfg->resp_slots : 256;
    if (cmd_slots > MSG_QUEUE_MAX_ITEMS) cmd_slots = MSG_QUEUE_MAX_ITEMS;
    if (resp_slots > MSG_QUEUE_MAX_ITEMS) resp_slots = MSG_QUEUE_MAX_ITEMS;
    mq_init(&s->cmd_q, cmd_slots, TACHYON_MAX_MSG_BYTES);
    mq_init(&s->resp_q, resp_slots, TACHYON_MAX_MSG_BYTES);
    pthread_mutex_init(&s->cb_mu, NULL);
    s->get_fds_cb = cfg->get_fds_cb;
    s->get_fds_ud = cfg->get_fds_ud;

    TachyonCoreClientSessionConfig ccfg;
    memset(&ccfg, 0, sizeof(ccfg));
    ccfg.is_privileged = 1;
    ccfg.uid = 0; /* Root / system client: skips Android app target-SDK gate */
    ccfg.pid = getpid();
    /* Pass CLOEXEC dup'd eventfds to libtachyon_core.so; core takes ownership on success. */
    ccfg.fd_client_death_event = dup_cloexec(s->fd_death);
    ccfg.fd_fmq_command_ready_event = dup_cloexec(s->fd_cmd_ready);
    ccfg.fd_fmq_command_retrieved_event = dup_cloexec(s->fd_cmd_retrieved);
    ccfg.read_fmq_command_func = core_cb_read_cmd;
    ccfg.max_command_message_size_in_bytes = TACHYON_MAX_MSG_BYTES;
    ccfg.fd_fmq_response_writable_event = dup_cloexec(s->fd_resp_writable);
    ccfg.fd_fmq_response_available_event = dup_cloexec(s->fd_resp_available);
    if (ccfg.fd_client_death_event < 0 || ccfg.fd_fmq_command_ready_event < 0 ||
        ccfg.fd_fmq_command_retrieved_event < 0 || ccfg.fd_fmq_response_writable_event < 0 ||
        ccfg.fd_fmq_response_available_event < 0) {
        if (ccfg.fd_client_death_event >= 0) close(ccfg.fd_client_death_event);
        if (ccfg.fd_fmq_command_ready_event >= 0) close(ccfg.fd_fmq_command_ready_event);
        if (ccfg.fd_fmq_command_retrieved_event >= 0) close(ccfg.fd_fmq_command_retrieved_event);
        if (ccfg.fd_fmq_response_writable_event >= 0) close(ccfg.fd_fmq_response_writable_event);
        if (ccfg.fd_fmq_response_available_event >= 0) close(ccfg.fd_fmq_response_available_event);
        mq_destroy(&s->cmd_q);
        mq_destroy(&s->resp_q);
        pthread_mutex_destroy(&s->cb_mu);
        close(s->fd_death);
        close(s->fd_cmd_ready);
        close(s->fd_cmd_retrieved);
        close(s->fd_resp_writable);
        close(s->fd_resp_available);
        close(s->fd_stopped);
        free(s);
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                           "dup_cloexec(eventfd) failed");
    }
    ccfg.write_fmq_response_func = core_cb_write_resp;
    ccfg.max_response_message_size_in_bytes = TACHYON_MAX_MSG_BYTES;
    ccfg.send_get_fds_resp_func = core_cb_send_get_fds_resp;
    ccfg.on_session_stopped = core_cb_on_session_stopped;
    ccfg.context = s;
    ccfg.android_major_version = 1;
    ccfg.android_minor_version = 12;
    ccfg.core_major_version = 0;
    ccfg.core_minor_version = 0;
    ccfg.client_major_version = cfg->client_major ? cfg->client_major : 1;
    ccfg.client_minor_version = cfg->client_minor ? cfg->client_minor : 12;
    ccfg.request_fds_func = core_cb_request_fds;
    ccfg.send_fds_func = core_cb_send_fds;
    ccfg.begin_read_cmd_func = core_cb_begin_read_cmd;
    ccfg.commit_read_cmd_func = core_cb_commit_read_cmd;
    ccfg.begin_write_resp_func = core_cb_begin_write_resp;
    ccfg.commit_write_resp_func = core_cb_commit_write_resp;
    ccfg.command_queue_slots_count = cmd_slots;
    ccfg.response_queue_slots_count = resp_slots;
    ccfg.misc_cb1 = core_cb_misc_ok;
    ccfg.misc_cb2 = core_cb_misc_ok;
    ccfg.set_qos_cb = core_cb_misc_ok;

    int64_t handle_io = s->handle;
    TLOG("Calling TachyonCore_CreateClientSession handle=%lld client=%d.%d slots=%zu/%zu",
         (long long)handle_io, ccfg.client_major_version, ccfg.client_minor_version,
         cmd_slots, resp_slots);
    uint16_t rc = g_core.create_client_session(&ccfg, sizeof(ccfg), &handle_io);
    TLOG("TachyonCore_CreateClientSession -> rc=%u handle=%lld core=%d.%d",
         (unsigned)rc, (long long)handle_io, ccfg.core_major_version, ccfg.core_minor_version);
    if (rc != TACHYON_OK) {
        if (ccfg.fd_client_death_event >= 0) close(ccfg.fd_client_death_event);
        if (ccfg.fd_fmq_command_ready_event >= 0) close(ccfg.fd_fmq_command_ready_event);
        if (ccfg.fd_fmq_command_retrieved_event >= 0) close(ccfg.fd_fmq_command_retrieved_event);
        if (ccfg.fd_fmq_response_writable_event >= 0) close(ccfg.fd_fmq_response_writable_event);
        if (ccfg.fd_fmq_response_available_event >= 0) close(ccfg.fd_fmq_response_available_event);
        mq_destroy(&s->cmd_q);
        mq_destroy(&s->resp_q);
        pthread_mutex_destroy(&s->cb_mu);
        close(s->fd_death);
        close(s->fd_cmd_ready);
        close(s->fd_cmd_retrieved);
        close(s->fd_resp_writable);
        close(s->fd_resp_available);
        close(s->fd_stopped);
        free(s);
        return AStatus_fromServiceSpecificErrorWithMessage((int32_t)rc,
                                                           "TachyonCore_CreateClientSession failed");
    }

    s->handle = handle_io;
    if (ccfg.core_major_version > 0) {
        s->core_major = ccfg.core_major_version;
        s->core_minor = ccfg.core_minor_version;
    }

    g_core.start(s->handle);
    TLOG("TachyonCore_Start(%lld) dispatched", (long long)s->handle);

    *out_session = s;
    return AStatus_newOk();
}

void TachyonComputeSession_destroy(TachyonComputeSession *s) {
    if (!s) return;
    TLOG("TachyonComputeSession_destroy handle=%lld", (long long)s->handle);
    uint64_t one = 1;
    if (s->fd_death >= 0) {
        (void)write(s->fd_death, &one, sizeof(one));
    }
    if (!__atomic_load_n(&s->stopped, __ATOMIC_ACQUIRE) && s->fd_stopped >= 0) {
        struct { int fd; short events; short revents; } pfd = { s->fd_stopped, POLLIN, 0 };
        for (int tries = 0; tries < 50 && !__atomic_load_n(&s->stopped, __ATOMIC_ACQUIRE); tries++) {
            int prc = poll(&pfd, 1, 100);
            if (prc > 0 && __atomic_load_n(&s->stopped, __ATOMIC_ACQUIRE)) break;
        }
    }
    if (!__atomic_load_n(&s->stopped, __ATOMIC_ACQUIRE)) {
        /* Never free callback context or destroy mutexes while libtachyon_core.so may still invoke callbacks. */
        fprintf(stderr, "[tachyon-shim] WARNING: session %lld did not stop within 5s; keeping context alive to avoid UAF\n",
                (long long)s->handle);
        return;
    }
    /* Wait until core_cb_on_session_stopped has fully released cb_mu after writing fd_stopped. */
    pthread_mutex_lock(&s->cb_mu);
    pthread_mutex_unlock(&s->cb_mu);
    mq_destroy(&s->cmd_q);
    mq_destroy(&s->resp_q);
    pthread_mutex_destroy(&s->cb_mu);
    if (s->fd_death >= 0) close(s->fd_death);
    if (s->fd_cmd_ready >= 0) close(s->fd_cmd_ready);
    if (s->fd_cmd_retrieved >= 0) close(s->fd_cmd_retrieved);
    if (s->fd_resp_writable >= 0) close(s->fd_resp_writable);
    if (s->fd_resp_available >= 0) close(s->fd_resp_available);
    if (s->fd_stopped >= 0) close(s->fd_stopped);
    free(s);
}

TachyonStatus *TachyonComputeSession_setupCommandQueue(TachyonComputeSession *s,
                                                       int *out_ready_fd,
                                                       int *out_retrieved_fd) {
    if (!s || !out_ready_fd || !out_retrieved_fd) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to setupCommandQueue");
    }
    int rfd = dup_cloexec(s->fd_cmd_ready);
    int gfd = (rfd >= 0) ? dup_cloexec(s->fd_cmd_retrieved) : -1;
    if (rfd < 0 || gfd < 0) {
        if (rfd >= 0) close(rfd);
        if (gfd >= 0) close(gfd);
        *out_ready_fd = -1;
        *out_retrieved_fd = -1;
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                           "dup_cloexec failed in setupCommandQueue");
    }
    *out_ready_fd = rfd;
    *out_retrieved_fd = gfd;
    TLOG("setupCommandQueue -> ready=%d retrieved=%d", *out_ready_fd, *out_retrieved_fd);
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_setupResponseQueue(TachyonComputeSession *s,
                                                        int *out_available_fd,
                                                        int *out_writable_fd) {
    if (!s || !out_available_fd || !out_writable_fd) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to setupResponseQueue");
    }
    int afd = dup_cloexec(s->fd_resp_available);
    int wfd = (afd >= 0) ? dup_cloexec(s->fd_resp_writable) : -1;
    if (afd < 0 || wfd < 0) {
        if (afd >= 0) close(afd);
        if (wfd >= 0) close(wfd);
        *out_available_fd = -1;
        *out_writable_fd = -1;
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                           "dup_cloexec failed in setupResponseQueue");
    }
    *out_available_fd = afd;
    *out_writable_fd = wfd;
    TLOG("setupResponseQueue -> avail=%d writable=%d", *out_available_fd, *out_writable_fd);
    return AStatus_newOk();
}

int TachyonComputeSession_beginCommandQueueWrite(TachyonComputeSession *s,
                                                 size_t size_bytes,
                                                 void **r1, size_t *s1,
                                                 void **r2, size_t *s2) {
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return (int)mq_begin_write(&s->cmd_q, size_bytes, r1, s1, r2, s2);
}

int TachyonComputeSession_commitCommandQueueWrite(TachyonComputeSession *s) {
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return (int)mq_commit_write(&s->cmd_q);
}

int TachyonComputeSession_beginResponseQueueRead(TachyonComputeSession *s,
                                                 size_t *out_msg_size,
                                                 void **r1, size_t *s1,
                                                 void **r2, size_t *s2) {
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return (int)mq_begin_read(&s->resp_q, out_msg_size, r1, s1, r2, s2);
}

int TachyonComputeSession_commitResponseQueueRead(TachyonComputeSession *s) {
    if (!s) return TACHYON_INVALID_ARGUMENT;
    return (int)mq_commit_read(&s->resp_q);
}

TachyonStatus *TachyonComputeSession_sendCommand(TachyonComputeSession *s,
                                                 TachyonMessage msg) {
    if (!s || !msg.data || msg.size == 0) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to sendCommand");
    }
    uint16_t rc = mq_write_copy(&s->cmd_q, msg.data, msg.size);
    if (rc != TACHYON_OK) {
        return AStatus_fromServiceSpecificErrorWithMessage((int32_t)rc, "sendCommand failed");
    }
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_receiveResponse(TachyonComputeSession *s,
                                                     TachyonMessage *msg) {
    if (!s || !msg || !msg->data) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to receiveResponse");
    }
    uint16_t rc = mq_read_copy(&s->resp_q, msg->data, &msg->size);
    if (rc != TACHYON_OK) {
        return AStatus_fromServiceSpecificErrorWithMessage((int32_t)rc, "receiveResponse failed");
    }
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_sendFileDescriptors(TachyonComputeSession *s,
                                                         const int *fds,
                                                         const int64_t *handles,
                                                         int64_t count) {
    if (!s || count < 0 || count > TACHYON_MAX_FDS_PER_CALL || (count > 0 && (!fds || !handles))) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to sendFileDescriptors");
    }
    if (count == 0) return AStatus_newOk();

    TachyonCoreFdWithHandle *arr =
        (TachyonCoreFdWithHandle *)malloc((size_t)count * sizeof(TachyonCoreFdWithHandle));
    if (!arr) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED, "OOM");
    }
    for (int64_t i = 0; i < count; i++) {
        /* Dup each fd (CLOEXEC); ownership passes to libtachyon_core.so on TachyonCore_SendClientAssignedFds. */
        if (fds[i] >= 0) {
            arr[i].fd = dup_cloexec(fds[i]);
            if (arr[i].fd < 0) {
                for (int64_t j = 0; j < i; j++) {
                    if (arr[j].fd >= 0) close(arr[j].fd);
                }
                free(arr);
                return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_RESOURCE_EXHAUSTED,
                                                                   "dup_cloexec failed in sendFileDescriptors");
            }
        } else {
            arr[i].fd = -1;
        }
        arr[i].pad = 0;
        arr[i].handle = handles[i];
    }

    uint16_t rc = g_core.send_client_assigned_fds(s->handle, arr, (size_t)count);
    TLOG("sendFileDescriptors count=%lld -> rc=%u", (long long)count, (unsigned)rc);
    free(arr);
    if (rc != TACHYON_OK) {
        return AStatus_fromServiceSpecificErrorWithMessage((int32_t)rc,
                                                           "TachyonCore_SendClientAssignedFds failed");
    }
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_setCallbackForGetFdsResponse(TachyonComputeSession *s,
                                                                  TachyonGetFdsCallback cb,
                                                                  void *user_data) {
    if (!s) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "session is null");
    }
    pthread_mutex_lock(&s->cb_mu);
    s->get_fds_cb = cb;
    s->get_fds_ud = user_data;
    pthread_mutex_unlock(&s->cb_mu);
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_getCoreVersion(TachyonComputeSession *s,
                                                    int *out_major,
                                                    int *out_minor) {
    if (!s || !out_major || !out_minor) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to getCoreVersion");
    }
    *out_major = s->core_major;
    *out_minor = s->core_minor;
    return AStatus_newOk();
}

TachyonStatus *TachyonComputeSession_getSessionHandle(TachyonComputeSession *s,
                                                      int64_t *out_handle) {
    if (!s || !out_handle) {
        return AStatus_fromServiceSpecificErrorWithMessage(TACHYON_INVALID_ARGUMENT,
                                                           "invalid arg to getSessionHandle");
    }
    *out_handle = s->handle;
    return AStatus_newOk();
}
