/*
 * Pure-bionic LiteRT-LM runner for headless-phone (Google Tensor NPU / CPU).
 *
 * Loads Google's open-source (Apache-2.0) LiteRT-LM C API (`liblitert-lm.so`)
 * together with `libLiteRtDispatch_GoogleTensor.so` and the phone's own
 * read-only `/vendor/lib64/libedgetpu_litert.so` inside `/run/headless-bionic`
 * via an unshared mount namespace with Binder-free shims — zero Android init,
 * zero Binder/servicemanager, and zero proprietary blobs in git.
 *
 * Subcommands:
 *   inspect  <model.litertlm> [--lib PATH]
 *   generate <model.litertlm> [--prompt TEXT | --prompt-file PATH]
 *            [--message-json JSON | --message-file PATH]
 *            [--system-json JSON] [--backend npu|cpu|gpu]
 *            [--dispatch-dir DIR] [--cache-dir DIR]
 *            [--max-tokens N] [--max-output-tokens N]
 *            [--temperature F] [--top-k N] [--top-p F] [--seed N]
 *            [--threads N] [--raw] [--stream] [--benchmark] [--lib PATH]
 *   serve    <model.litertlm> [engine & session options]
 *            Persistent NDJSON line worker: emits {"event":"ready",...}, then
 *            reads one message JSON per line on stdin (or "RESET" to reset the
 *            conversation), streaming {"event":"chunk",...} and
 *            {"event":"done",...} on the protected protocol stdout fd.
 *
 * License: AGPL-3.0-only
 */

#include <limits.h>
#include <stddef.h>
#include <stdint.h>

#define RTLD_NOW          2
#define RTLD_GLOBAL       0x100
#define O_RDONLY          0
#define SEEK_SET          0
#define SEEK_END          2
#define F_OK              0
#define CLOCK_MONOTONIC   1
#define EINTR             4
#define F_DUPFD_CLOEXEC   1030
#define EFD_CLOEXEC       02000000
#define POLLIN            0x0001
#define SYS_exit_group    94
#define SYS_memfd_create  279
#define PROP_VALUE_MAX    92

struct timespec {
    long tv_sec;
    long tv_nsec;
};

/* LiteRT-LM C API opaque types & enums (ABI-matched to v1.1.0 / v0.20.1) */
typedef int LiteRtLmStatusCode;
typedef struct LiteRtLmEngine LiteRtLmEngine;
typedef struct LiteRtLmSession LiteRtLmSession;
typedef struct LiteRtLmResponses LiteRtLmResponses;
typedef struct LiteRtLmEngineSettings LiteRtLmEngineSettings;
typedef struct LiteRtLmBenchmarkInfo LiteRtLmBenchmarkInfo;
typedef struct LiteRtLmInputData LiteRtLmInputData;
typedef struct LiteRtLmSessionConfig LiteRtLmSessionConfig;
typedef struct LiteRtLmSamplerParams LiteRtLmSamplerParams;
typedef struct LiteRtLmStreamChunk LiteRtLmStreamChunk;
typedef struct LiteRtLmConversation LiteRtLmConversation;
typedef struct LiteRtLmConversationConfig LiteRtLmConversationConfig;
typedef struct LiteRtLmConversationOptionalArgs LiteRtLmConversationOptionalArgs;
typedef struct LiteRtLmJsonResponse LiteRtLmJsonResponse;
typedef struct LiteRtLmLoadedFile LiteRtLmLoadedFile;

typedef void (*LiteRtLmStreamCallback)(void *callback_data,
                                       const LiteRtLmStreamChunk *chunk);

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
extern double strtod(const char *nptr, char **endptr);
extern int open(const char *path, int flags, ...);
extern int close(int fd);
extern int dup2(int oldfd, int newfd);
extern int fcntl(int fd, int cmd, ...);
extern long lseek(int fd, long offset, int whence);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern int ftruncate(int fd, long length);
extern int eventfd(unsigned int initval, int flags);
extern int poll(void *fds, unsigned long nfds, int timeout);
extern long syscall(long number, ...);
extern int *__errno(void);
extern void *malloc(size_t sz);
extern void *realloc(void *p, size_t sz);
extern void free(void *p);
extern char *getenv(const char *name);
extern int clock_gettime(int clk_id, struct timespec *tp);
extern void *stderr;

/* -------------------------------------------------------------------------
 * Minimal Android property & ashmem shims exported to vendor/LiteRT libs
 * ------------------------------------------------------------------------- */

static const char *lookup_prop(const char *name) {
    if (!name) return NULL;
    if (strcmp(name, "ro.board.platform") == 0) {
        const char *env = getenv("HEADLESS_LM_PLATFORM");
        if (!env || !env[0]) env = getenv("HEADLESS_TPU_PLATFORM");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "laguna";
    }
    if (strcmp(name, "ro.hardware") == 0 ||
        strcmp(name, "ro.product.board") == 0 ||
        strcmp(name, "ro.product.device") == 0 ||
        strcmp(name, "ro.product.vendor.device") == 0) {
        const char *env = getenv("HEADLESS_LM_DEVICE");
        if (!env || !env[0]) env = getenv("HEADLESS_TPU_DEVICE");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "rango";
    }
    if (strcmp(name, "ro.soc.model") == 0 ||
        strcmp(name, "ro.chipname") == 0 ||
        strcmp(name, "ro.hardware.chipname") == 0) {
        const char *env = getenv("HEADLESS_LM_SOC_MODEL");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "Tensor G5";
    }
    if (strcmp(name, "ro.boot.hw.soc.rev") == 0) {
        const char *env = getenv("HEADLESS_LM_SOC_REV");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "2";
    }
    if (strcmp(name, "ro.build.version.sdk") == 0) {
        const char *env = getenv("HEADLESS_LM_SDK_INT");
        if (env && env[0] && strlen(env) < PROP_VALUE_MAX) return env;
        return "36";
    }
    if (strcmp(name, "ro.build.type") == 0) {
        return "user";
    }
    if (strcmp(name, "ro.arch") == 0) {
        return "arm64";
    }
    return NULL;
}

int __system_property_get(const char *name, char *value) {
    const char *v = lookup_prop(name);
    if (v && value) {
        size_t len = strlen(v);
        if (len >= PROP_VALUE_MAX) len = PROP_VALUE_MAX - 1;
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

int ASharedMemory_create(const char *name, size_t size) {
    int fd = (int)syscall(SYS_memfd_create, name ? name : "litert_lm", 0U);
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
 * Bionic CRT entry point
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
 * Utilities
 * ------------------------------------------------------------------------- */

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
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
        fprintf(stderr, "[headless-lm-worker] failed to duplicate protocol stdout fd\n");
        return -1;
    }
    if (dup2(2, 1) < 0) {
        fprintf(stderr, "[headless-lm-worker] failed to redirect stdout to stderr\n");
        close(pfd);
        return -1;
    }
    return pfd;
}

static int write_json_escaped(int fd, const char *s) {
    if (write_exact(fd, "\"", 1) != 0) return -1;
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
            if (*p == '"' || *p == '\\') {
                char esc[2] = { '\\', (char)*p };
                if (write_exact(fd, esc, 2) != 0) return -1;
            } else if (*p == '\n') {
                if (write_exact(fd, "\\n", 2) != 0) return -1;
            } else if (*p == '\r') {
                if (write_exact(fd, "\\r", 2) != 0) return -1;
            } else if (*p == '\t') {
                if (write_exact(fd, "\\t", 2) != 0) return -1;
            } else if (*p < 0x20) {
                if (dprintf(fd, "\\u%04x", (unsigned)*p) < 0) return -1;
            } else {
                if (write_exact(fd, p, 1) != 0) return -1;
            }
        }
    }
    return write_exact(fd, "\"", 1);
}

static char *read_text_file(const char *path) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    long sz = lseek(fd, 0, SEEK_END);
    if (sz < 0) {
        close(fd);
        return NULL;
    }
    lseek(fd, 0, SEEK_SET);
    char *buf = (char *)malloc((size_t)sz + 1);
    if (!buf) {
        close(fd);
        return NULL;
    }
    size_t got = 0;
    while (got < (size_t)sz) {
        long n = read(fd, buf + got, (size_t)sz - got);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            free(buf);
            close(fd);
            return NULL;
        }
        if (n == 0) break;
        got += (size_t)n;
    }
    close(fd);
    buf[got] = '\0';
    return buf;
}

static char *build_user_message_json(const char *prompt) {
    const char *prefix = "{\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"";
    const char *suffix = "\"}]}";
    size_t plen = strlen(prompt);
    /* Worst case every byte becomes \u00XX (6 bytes) */
    size_t cap = strlen(prefix) + plen * 6 + strlen(suffix) + 1;
    char *out = (char *)malloc(cap);
    if (!out) return NULL;
    size_t pos = 0;
    size_t pre_len = strlen(prefix);
    memcpy(out + pos, prefix, pre_len);
    pos += pre_len;
    for (size_t i = 0; i < plen; i++) {
        unsigned char c = (unsigned char)prompt[i];
        if (c == '"' || c == '\\') {
            out[pos++] = '\\';
            out[pos++] = (char)c;
        } else if (c == '\n') {
            out[pos++] = '\\';
            out[pos++] = 'n';
        } else if (c == '\r') {
            out[pos++] = '\\';
            out[pos++] = 'r';
        } else if (c == '\t') {
            out[pos++] = '\\';
            out[pos++] = 't';
        } else if (c < 0x20) {
            static const char hex[] = "0123456789abcdef";
            out[pos++] = '\\';
            out[pos++] = 'u';
            out[pos++] = '0';
            out[pos++] = '0';
            out[pos++] = hex[(c >> 4) & 0xf];
            out[pos++] = hex[c & 0xf];
        } else {
            out[pos++] = (char)c;
        }
    }
    size_t suf_len = strlen(suffix);
    memcpy(out + pos, suffix, suf_len);
    pos += suf_len;
    out[pos] = '\0';
    return out;
}

/* Read one newline-delimited line from fd; returns heap string (without \n) or NULL on EOF. */
static char *read_line_fd(int fd) {
    size_t cap = 4096;
    size_t len = 0;
    char *buf = (char *)malloc(cap);
    if (!buf) return NULL;
    for (;;) {
        char ch = 0;
        long n = read(fd, &ch, 1);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            free(buf);
            return NULL;
        }
        if (n == 0) {
            if (len == 0) {
                free(buf);
                return NULL;
            }
            break;
        }
        if (ch == '\n') break;
        if (ch == '\r') continue;
        if (len + 2 > cap) {
            if (cap > (16U * 1024U * 1024U)) {
                free(buf);
                return NULL;
            }
            cap *= 2;
            char *nb = (char *)realloc(buf, cap);
            if (!nb) {
                free(buf);
                return NULL;
            }
            buf = nb;
        }
        buf[len++] = ch;
    }
    buf[len] = '\0';
    return buf;
}

/* -------------------------------------------------------------------------
 * LiteRT-LM dynamic API table
 * ------------------------------------------------------------------------- */

typedef struct {
    void *lib;
    const char *(*get_last_error)(void);
    LiteRtLmStatusCode (*get_api_version)(int *, int *, int *);
    LiteRtLmStatusCode (*set_min_log_level)(int);

    /* Model inspection */
    LiteRtLmStatusCode (*loaded_file_create)(const char *, LiteRtLmLoadedFile **);
    void (*loaded_file_delete)(LiteRtLmLoadedFile *);
    LiteRtLmStatusCode (*loaded_file_model_type)(const LiteRtLmLoadedFile *, int *);
    LiteRtLmStatusCode (*loaded_file_max_context_tokens)(const LiteRtLmLoadedFile *, uint32_t *);
    LiteRtLmStatusCode (*loaded_file_is_dynamic_context)(const LiteRtLmLoadedFile *, unsigned char *);
    LiteRtLmStatusCode (*loaded_file_supports_thinking)(const LiteRtLmLoadedFile *, unsigned char *);
    LiteRtLmStatusCode (*loaded_file_supports_function_calling)(const LiteRtLmLoadedFile *, unsigned char *);
    LiteRtLmStatusCode (*loaded_file_modality_supported_backends)(const LiteRtLmLoadedFile *, int, int *, size_t, size_t *);
    LiteRtLmStatusCode (*loaded_file_modality_npu_brand)(const LiteRtLmLoadedFile *, int, int *);
    LiteRtLmStatusCode (*loaded_file_modality_soc_name)(const LiteRtLmLoadedFile *, int, const char **);
    LiteRtLmStatusCode (*loaded_file_min_runtime_version)(const LiteRtLmLoadedFile *, const char **);

    /* Engine settings & lifecycle */
    LiteRtLmStatusCode (*settings_create)(const char *, const char *, const char *, const char *, LiteRtLmEngineSettings **);
    void (*settings_delete)(LiteRtLmEngineSettings *);
    LiteRtLmStatusCode (*settings_set_max_num_tokens)(LiteRtLmEngineSettings *, int);
    LiteRtLmStatusCode (*settings_set_num_threads)(LiteRtLmEngineSettings *, int);
    LiteRtLmStatusCode (*settings_set_cache_dir)(LiteRtLmEngineSettings *, const char *);
    LiteRtLmStatusCode (*settings_set_dispatch_lib_dir)(LiteRtLmEngineSettings *, const char *);
    LiteRtLmStatusCode (*settings_enable_benchmark)(LiteRtLmEngineSettings *);
    LiteRtLmStatusCode (*engine_create)(const LiteRtLmEngineSettings *, LiteRtLmEngine **);
    void (*engine_delete)(LiteRtLmEngine *);

    /* Sampler & session */
    LiteRtLmStatusCode (*sampler_create)(int, LiteRtLmSamplerParams **);
    void (*sampler_delete)(LiteRtLmSamplerParams *);
    LiteRtLmStatusCode (*sampler_set_top_k)(LiteRtLmSamplerParams *, int32_t);
    LiteRtLmStatusCode (*sampler_set_top_p)(LiteRtLmSamplerParams *, float);
    LiteRtLmStatusCode (*sampler_set_temperature)(LiteRtLmSamplerParams *, float);
    LiteRtLmStatusCode (*sampler_set_seed)(LiteRtLmSamplerParams *, int32_t);
    LiteRtLmStatusCode (*session_config_create)(LiteRtLmSessionConfig **);
    void (*session_config_delete)(LiteRtLmSessionConfig *);
    LiteRtLmStatusCode (*session_config_set_max_output_tokens)(LiteRtLmSessionConfig *, int);
    LiteRtLmStatusCode (*session_config_set_apply_prompt_template)(LiteRtLmSessionConfig *, unsigned char);
    LiteRtLmStatusCode (*session_config_set_sampler_params)(LiteRtLmSessionConfig *, const LiteRtLmSamplerParams *);

    LiteRtLmStatusCode (*session_create)(LiteRtLmEngine *, LiteRtLmSessionConfig *, LiteRtLmSession **);
    void (*session_delete)(LiteRtLmSession *);
    LiteRtLmStatusCode (*input_data_create)(int, const void *, size_t, LiteRtLmInputData **);
    void (*input_data_delete)(LiteRtLmInputData *);
    LiteRtLmStatusCode (*session_generate_content)(LiteRtLmSession *, const LiteRtLmInputData *const *, size_t, LiteRtLmResponses **);
    void (*responses_delete)(LiteRtLmResponses *);
    LiteRtLmStatusCode (*responses_get_num_candidates)(const LiteRtLmResponses *, size_t *);
    LiteRtLmStatusCode (*responses_get_response_text_at)(const LiteRtLmResponses *, size_t, const char **);
    LiteRtLmStatusCode (*session_get_benchmark_info)(LiteRtLmSession *, LiteRtLmBenchmarkInfo **);

    /* Conversation API */
    LiteRtLmStatusCode (*conv_config_create)(LiteRtLmConversationConfig **);
    void (*conv_config_delete)(LiteRtLmConversationConfig *);
    LiteRtLmStatusCode (*conv_config_set_session_config)(LiteRtLmConversationConfig *, const LiteRtLmSessionConfig *);
    LiteRtLmStatusCode (*conv_config_set_system_message)(LiteRtLmConversationConfig *, const char *);
    LiteRtLmStatusCode (*conv_create)(LiteRtLmEngine *, LiteRtLmConversationConfig *, LiteRtLmConversation **);
    void (*conv_delete)(LiteRtLmConversation *);
    LiteRtLmStatusCode (*conv_send_message)(LiteRtLmConversation *, const char *, const char *, const LiteRtLmConversationOptionalArgs *, LiteRtLmJsonResponse **);
    void (*json_response_delete)(LiteRtLmJsonResponse *);
    LiteRtLmStatusCode (*json_response_get_string)(const LiteRtLmJsonResponse *, const char **);
    LiteRtLmStatusCode (*conv_send_message_stream)(LiteRtLmConversation *, const char *, const char *, const LiteRtLmConversationOptionalArgs *, LiteRtLmStreamCallback, void *);
    LiteRtLmStatusCode (*conv_wait_until_done)(LiteRtLmConversation *);
    LiteRtLmStatusCode (*conv_cancel_process)(LiteRtLmConversation *);
    LiteRtLmStatusCode (*conv_get_benchmark_info)(LiteRtLmConversation *, LiteRtLmBenchmarkInfo **);

    /* Stream chunk & benchmark info */
    LiteRtLmStatusCode (*chunk_get_text)(const LiteRtLmStreamChunk *, const char **);
    LiteRtLmStatusCode (*chunk_is_final)(const LiteRtLmStreamChunk *, unsigned char *);
    LiteRtLmStatusCode (*chunk_get_error)(const LiteRtLmStreamChunk *, const char **);
    void (*bench_delete)(LiteRtLmBenchmarkInfo *);
    LiteRtLmStatusCode (*bench_ttft)(const LiteRtLmBenchmarkInfo *, double *);
    LiteRtLmStatusCode (*bench_init_s)(const LiteRtLmBenchmarkInfo *, double *);
    LiteRtLmStatusCode (*bench_num_prefill)(const LiteRtLmBenchmarkInfo *, size_t *);
    LiteRtLmStatusCode (*bench_num_decode)(const LiteRtLmBenchmarkInfo *, size_t *);
    LiteRtLmStatusCode (*bench_prefill_toks)(const LiteRtLmBenchmarkInfo *, size_t, size_t *);
    LiteRtLmStatusCode (*bench_decode_toks)(const LiteRtLmBenchmarkInfo *, size_t, size_t *);
    LiteRtLmStatusCode (*bench_prefill_tps)(const LiteRtLmBenchmarkInfo *, size_t, double *);
    LiteRtLmStatusCode (*bench_decode_tps)(const LiteRtLmBenchmarkInfo *, size_t, double *);
    LiteRtLmStatusCode (*bench_max_tokens)(const LiteRtLmBenchmarkInfo *, int *);
} lm_api_t;

static int load_lm_api(lm_api_t *api, const char *lib_path) {
    memset(api, 0, sizeof(*api));
    const char *path = (lib_path && lib_path[0]) ? lib_path : "liblitert-lm.so";
    void *h = dlopen(path, RTLD_NOW);
    if (!h) {
        fprintf(stderr, "[headless-lm-worker] dlopen(%s) failed: %s\n", path, dlerror());
        return -1;
    }
    api->lib = h;

#define SYM(field, name) api->field = dlsym(h, #name)
    SYM(get_last_error, litert_lm_get_last_error_message);
    SYM(get_api_version, litert_lm_get_api_version);
    SYM(set_min_log_level, litert_lm_set_min_log_level);

    SYM(loaded_file_create, litert_lm_loaded_file_create);
    SYM(loaded_file_delete, litert_lm_loaded_file_delete);
    SYM(loaded_file_model_type, litert_lm_loaded_file_model_type);
    SYM(loaded_file_max_context_tokens, litert_lm_loaded_file_max_context_tokens);
    SYM(loaded_file_is_dynamic_context, litert_lm_loaded_file_is_dynamic_context);
    SYM(loaded_file_supports_thinking, litert_lm_loaded_file_supports_thinking);
    SYM(loaded_file_supports_function_calling, litert_lm_loaded_file_supports_function_calling);
    SYM(loaded_file_modality_supported_backends, litert_lm_loaded_file_modality_supported_backends);
    SYM(loaded_file_modality_npu_brand, litert_lm_loaded_file_modality_npu_brand);
    SYM(loaded_file_modality_soc_name, litert_lm_loaded_file_modality_soc_name);
    SYM(loaded_file_min_runtime_version, litert_lm_loaded_file_min_runtime_version);

    SYM(settings_create, litert_lm_engine_settings_create);
    SYM(settings_delete, litert_lm_engine_settings_delete);
    SYM(settings_set_max_num_tokens, litert_lm_engine_settings_set_max_num_tokens);
    SYM(settings_set_num_threads, litert_lm_engine_settings_set_num_threads);
    SYM(settings_set_cache_dir, litert_lm_engine_settings_set_cache_dir);
    SYM(settings_set_dispatch_lib_dir, litert_lm_engine_settings_set_litert_dispatch_lib_dir);
    SYM(settings_enable_benchmark, litert_lm_engine_settings_enable_benchmark);
    SYM(engine_create, litert_lm_engine_create);
    SYM(engine_delete, litert_lm_engine_delete);

    SYM(sampler_create, litert_lm_sampler_params_create);
    SYM(sampler_delete, litert_lm_sampler_params_delete);
    SYM(sampler_set_top_k, litert_lm_sampler_params_set_top_k);
    SYM(sampler_set_top_p, litert_lm_sampler_params_set_top_p);
    SYM(sampler_set_temperature, litert_lm_sampler_params_set_temperature);
    SYM(sampler_set_seed, litert_lm_sampler_params_set_seed);
    SYM(session_config_create, litert_lm_session_config_create);
    SYM(session_config_delete, litert_lm_session_config_delete);
    SYM(session_config_set_max_output_tokens, litert_lm_session_config_set_max_output_tokens);
    SYM(session_config_set_apply_prompt_template, litert_lm_session_config_set_apply_prompt_template);
    SYM(session_config_set_sampler_params, litert_lm_session_config_set_sampler_params);

    SYM(session_create, litert_lm_engine_create_session);
    SYM(session_delete, litert_lm_session_delete);
    SYM(input_data_create, litert_lm_input_data_create);
    SYM(input_data_delete, litert_lm_input_data_delete);
    SYM(session_generate_content, litert_lm_session_generate_content);
    SYM(responses_delete, litert_lm_responses_delete);
    SYM(responses_get_num_candidates, litert_lm_responses_get_num_candidates);
    SYM(responses_get_response_text_at, litert_lm_responses_get_response_text_at);
    SYM(session_get_benchmark_info, litert_lm_session_get_benchmark_info);

    SYM(conv_config_create, litert_lm_conversation_config_create);
    SYM(conv_config_delete, litert_lm_conversation_config_delete);
    SYM(conv_config_set_session_config, litert_lm_conversation_config_set_session_config);
    SYM(conv_config_set_system_message, litert_lm_conversation_config_set_system_message);
    SYM(conv_create, litert_lm_conversation_create);
    SYM(conv_delete, litert_lm_conversation_delete);
    SYM(conv_send_message, litert_lm_conversation_send_message);
    SYM(json_response_delete, litert_lm_json_response_delete);
    SYM(json_response_get_string, litert_lm_json_response_get_string);
    SYM(conv_send_message_stream, litert_lm_conversation_send_message_stream);
    SYM(conv_wait_until_done, litert_lm_conversation_wait_until_done);
    SYM(conv_cancel_process, litert_lm_conversation_cancel_process);
    SYM(conv_get_benchmark_info, litert_lm_conversation_get_benchmark_info);

    SYM(chunk_get_text, litert_lm_stream_chunk_get_text);
    SYM(chunk_is_final, litert_lm_stream_chunk_is_final);
    SYM(chunk_get_error, litert_lm_stream_chunk_get_error);
    SYM(bench_delete, litert_lm_benchmark_info_delete);
    SYM(bench_ttft, litert_lm_benchmark_info_get_time_to_first_token);
    SYM(bench_init_s, litert_lm_benchmark_info_get_total_init_time_in_second);
    SYM(bench_num_prefill, litert_lm_benchmark_info_get_num_prefill_turns);
    SYM(bench_num_decode, litert_lm_benchmark_info_get_num_decode_turns);
    SYM(bench_prefill_toks, litert_lm_benchmark_info_get_prefill_token_count_at);
    SYM(bench_decode_toks, litert_lm_benchmark_info_get_decode_token_count_at);
    SYM(bench_prefill_tps, litert_lm_benchmark_info_get_prefill_tokens_per_sec_at);
    SYM(bench_decode_tps, litert_lm_benchmark_info_get_decode_tokens_per_sec_at);
    SYM(bench_max_tokens, litert_lm_benchmark_info_get_max_num_tokens);
#undef SYM

    if (!api->settings_create || !api->settings_delete || !api->engine_create || !api->engine_delete) {
        fprintf(stderr, "[headless-lm-worker] missing required LiteRT-LM engine symbols in %s\n", path);
        return -1;
    }

    if (api->get_api_version) {
        int maj = 0, min = 0, pat = 0;
        if (api->get_api_version(&maj, &min, &pat) != 0 || maj != 1) {
            fprintf(stderr, "[headless-lm-worker] unsupported LiteRT-LM C API version %d.%d.%d (expected 1.x)\n",
                    maj, min, pat);
            return -1;
        }
    }

    const char *verb = getenv("HEADLESS_LM_VERBOSE");
    if (api->set_min_log_level) {
        api->set_min_log_level((verb && verb[0] == '1') ? 1 : 4); /* DEBUG vs ERROR */
    }
    return 0;
}

static int validate_api_for_run(const lm_api_t *api, int raw_session, int stream) {
    if (raw_session) {
        if (!api->session_create || !api->session_delete || !api->input_data_create ||
            !api->input_data_delete || !api->session_generate_content || !api->responses_delete ||
            !api->responses_get_num_candidates || !api->responses_get_response_text_at) {
            fprintf(stderr, "[headless-lm-worker] missing required LiteRT-LM raw session symbols\n");
            return -1;
        }
        return 0;
    }
    if (!api->conv_config_create || !api->conv_config_delete || !api->conv_create || !api->conv_delete) {
        fprintf(stderr, "[headless-lm-worker] missing required LiteRT-LM conversation symbols\n");
        return -1;
    }
    if (stream) {
        if (!api->conv_send_message_stream || !api->conv_wait_until_done ||
            !api->chunk_get_text || !api->chunk_is_final || !api->chunk_get_error) {
            fprintf(stderr, "[headless-lm-worker] --stream requested but LiteRT-LM streaming symbols are missing\n");
            return -1;
        }
    } else {
        if (!api->conv_send_message || !api->json_response_delete || !api->json_response_get_string) {
            fprintf(stderr, "[headless-lm-worker] missing required LiteRT-LM conversation send_message symbols\n");
            return -1;
        }
    }
    return 0;
}

static const char *last_err(const lm_api_t *api) {
    if (api && api->get_last_error) {
        const char *m = api->get_last_error();
        if (m && m[0]) return m;
    }
    return "(no detail)";
}

static const char *npu_brand_name(int b) {
    switch (b) {
        case 1: return "qualcomm";
        case 2: return "google_tensor";
        case 3: return "mediatek";
        case 4: return "intel";
        case 5: return "samsung";
        default: return "unknown";
    }
}

static const char *backend_type_name(int b) {
    switch (b) {
        case 1: return "cpu";
        case 2: return "gpu";
        case 3: return "npu";
        default: return "unknown";
    }
}

static const char *model_type_name(int t) {
    switch (t) {
        case 1: return "llm";
        case 2: return "embedding";
        default: return "unknown";
    }
}

static void write_benchmark_json(int fd, const lm_api_t *api, LiteRtLmBenchmarkInfo *bi) {
    if (!bi) {
        write_exact(fd, "null", 4);
        return;
    }
    double ttft = 0.0, init_s = 0.0;
    size_t np = 0, nd = 0;
    int max_tok = 0;
    if (api->bench_ttft) api->bench_ttft(bi, &ttft);
    if (api->bench_init_s) api->bench_init_s(bi, &init_s);
    if (api->bench_num_prefill) api->bench_num_prefill(bi, &np);
    if (api->bench_num_decode) api->bench_num_decode(bi, &nd);
    if (api->bench_max_tokens) api->bench_max_tokens(bi, &max_tok);

    size_t last_p_toks = 0, last_d_toks = 0;
    double last_p_tps = 0.0, last_d_tps = 0.0;
    if (np > 0) {
        if (api->bench_prefill_toks) api->bench_prefill_toks(bi, np - 1, &last_p_toks);
        if (api->bench_prefill_tps) api->bench_prefill_tps(bi, np - 1, &last_p_tps);
    }
    if (nd > 0) {
        if (api->bench_decode_toks) api->bench_decode_toks(bi, nd - 1, &last_d_toks);
        if (api->bench_decode_tps) api->bench_decode_tps(bi, nd - 1, &last_d_tps);
    }

    dprintf(
        fd,
        "{\"init_time_s\":%.4f,\"ttft_s\":%.4f,\"max_num_tokens\":%d,"
        "\"prefill_turns\":%zu,\"decode_turns\":%zu,"
        "\"prefill_tokens\":%zu,\"prefill_tokens_per_sec\":%.2f,"
        "\"decode_tokens\":%zu,\"decode_tokens_per_sec\":%.2f}",
        init_s, ttft, max_tok, np, nd, last_p_toks, last_p_tps, last_d_toks, last_d_tps
    );
}

/* -------------------------------------------------------------------------
 * Subcommand: inspect
 * ------------------------------------------------------------------------- */

static int cmd_inspect(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: headless-lm-worker inspect <model.litertlm> [--lib PATH]\n");
        return 2;
    }
    const char *model_path = argv[2];
    const char *lib_path = NULL;
    for (int i = 3; i < argc; i++) {
        if (strcmp(argv[i], "--lib") == 0 && i + 1 < argc) lib_path = argv[++i];
        else {
            fprintf(stderr, "[headless-lm-worker] unknown option: %s\n", argv[i]);
            return 2;
        }
    }

    int pfd = open_proto_fd();
    if (pfd < 0) return 1;

    lm_api_t api;
    if (load_lm_api(&api, lib_path) != 0) {
        close(pfd);
        return 1;
    }
    if (!api.loaded_file_create || !api.loaded_file_delete) {
        fprintf(stderr, "[headless-lm-worker] model_info API unavailable in liblitert-lm.so\n");
        close(pfd);
        return 1;
    }

    int maj = 0, min = 0, pat = 0;
    if (api.get_api_version) api.get_api_version(&maj, &min, &pat);

    LiteRtLmLoadedFile *lf = NULL;
    LiteRtLmStatusCode st = api.loaded_file_create(model_path, &lf);
    if (st != 0 || !lf) {
        fprintf(stderr, "[headless-lm-worker] loaded_file_create failed (%d): %s\n", st, last_err(&api));
        close(pfd);
        return 1;
    }

    int mtype = 0, npu_brand = 0;
    uint32_t max_ctx = 0;
    unsigned char dyn_ctx = 0, think = 0, fn_call = 0;
    const char *soc = NULL;
    const char *min_ver = NULL;
    int backends[8];
    size_t n_backends = 0;

    if (api.loaded_file_model_type) api.loaded_file_model_type(lf, &mtype);
    if (api.loaded_file_max_context_tokens) api.loaded_file_max_context_tokens(lf, &max_ctx);
    if (api.loaded_file_is_dynamic_context) api.loaded_file_is_dynamic_context(lf, &dyn_ctx);
    if (api.loaded_file_supports_thinking) api.loaded_file_supports_thinking(lf, &think);
    if (api.loaded_file_supports_function_calling) api.loaded_file_supports_function_calling(lf, &fn_call);
    if (api.loaded_file_modality_npu_brand) api.loaded_file_modality_npu_brand(lf, 0, &npu_brand);
    if (api.loaded_file_modality_soc_name) api.loaded_file_modality_soc_name(lf, 0, &soc);
    if (api.loaded_file_min_runtime_version) api.loaded_file_min_runtime_version(lf, &min_ver);
    if (api.loaded_file_modality_supported_backends) {
        api.loaded_file_modality_supported_backends(lf, 0, backends, 8, &n_backends);
    }

    dprintf(pfd, "{\"status\":\"ok\",\"api_version\":\"%d.%d.%d\",\"model_type\":\"%s\","
                 "\"max_context_tokens\":%u,\"is_dynamic_context\":%s,"
                 "\"supports_thinking\":%s,\"supports_function_calling\":%s,"
                 "\"npu_brand\":\"%s\",\"soc_name\":",
            maj, min, pat, model_type_name(mtype), max_ctx,
            dyn_ctx ? "true" : "false", think ? "true" : "false", fn_call ? "true" : "false",
            npu_brand_name(npu_brand));
    if (soc) write_json_escaped(pfd, soc); else write_exact(pfd, "null", 4);
    write_exact(pfd, ",\"min_runtime_version\":", 23);
    if (min_ver) write_json_escaped(pfd, min_ver); else write_exact(pfd, "null", 4);
    write_exact(pfd, ",\"supported_backends\":[", 23);
    for (size_t i = 0; i < n_backends && i < 8; i++) {
        if (i > 0) write_exact(pfd, ",", 1);
        write_json_escaped(pfd, backend_type_name(backends[i]));
    }
    write_exact(pfd, "]}\n", 3);

    api.loaded_file_delete(lf);
    close(pfd);
    return 0;
}

/* -------------------------------------------------------------------------
 * Shared engine / session builder & streaming callback
 * ------------------------------------------------------------------------- */

typedef struct {
    const lm_api_t *api;
    int proto_fd;
    int done_fd;
    int stream_chunks;
    int signaling;
    int is_done;
    int abandoned;
    int timed_out;
    int has_error;
    char *error_msg;
    char *accum;
    size_t accum_len;
    size_t accum_cap;
} stream_state_t;

static void signal_stream_done(stream_state_t *st) {
    if (!st) return;
    if (__atomic_exchange_n(&st->signaling, 1, __ATOMIC_ACQ_REL) == 0) {
        if (st->done_fd >= 0) {
            uint64_t one = 1;
            (void)write(st->done_fd, &one, sizeof(one));
        }
        __atomic_store_n(&st->is_done, 1, __ATOMIC_RELEASE);
    }
}

static void on_stream_chunk(void *cb_data, const LiteRtLmStreamChunk *chunk) {
    stream_state_t *st = (stream_state_t *)cb_data;
    if (!st || !st->api || !chunk) return;
    if (__atomic_load_n(&st->abandoned, __ATOMIC_ACQUIRE) ||
        __atomic_load_n(&st->signaling, __ATOMIC_ACQUIRE)) {
        return;
    }

    const char *err = NULL;
    if (st->api->chunk_get_error && st->api->chunk_get_error(chunk, &err) == 0 && err && err[0]) {
        st->has_error = 1;
        size_t elen = strlen(err);
        char *copy = (char *)malloc(elen + 1);
        if (copy) {
            memcpy(copy, err, elen + 1);
            if (st->error_msg) free(st->error_msg);
            st->error_msg = copy;
        }
        signal_stream_done(st);
        return;
    }

    const char *txt = NULL;
    if (st->api->chunk_get_text && st->api->chunk_get_text(chunk, &txt) == 0 && txt && txt[0]) {
        size_t tlen = strlen(txt);
        if (st->stream_chunks) {
            write_exact(st->proto_fd, "{\"event\":\"chunk\",\"text\":", 24);
            write_json_escaped(st->proto_fd, txt);
            write_exact(st->proto_fd, "}\n", 2);
        } else {
            if (st->accum_len + tlen + 1 > st->accum_cap) {
                size_t ncap = st->accum_cap ? st->accum_cap * 2 : 4096;
                while (ncap < st->accum_len + tlen + 1) ncap *= 2;
                char *nb = (char *)realloc(st->accum, ncap);
                if (nb) {
                    st->accum = nb;
                    st->accum_cap = ncap;
                }
            }
            if (st->accum && st->accum_len + tlen + 1 <= st->accum_cap) {
                memcpy(st->accum + st->accum_len, txt, tlen);
                st->accum_len += tlen;
                st->accum[st->accum_len] = '\0';
            }
        }
    }

    unsigned char is_final = 0;
    if (st->api->chunk_is_final && st->api->chunk_is_final(chunk, &is_final) == 0 && is_final) {
        signal_stream_done(st);
    }
}

static double stream_timeout_ms_from_env(void) {
    const char *env = getenv("HEADLESS_LM_STREAM_TIMEOUT_MS");
    if (env && env[0]) {
        int val = atoi(env);
        if (val >= 1000 && val <= 1800000) return (double)val;
    }
    return 180000.0;
}

/* Wait with a bounded wall-clock deadline for the async stream's final callback FIRST
 * (preventing an unbounded conv_wait_until_done() hang on a stuck runtime), then settle
 * trailing session cleanup once completion is confirmed. */
static LiteRtLmStatusCode wait_stream_complete(
    const lm_api_t *api, LiteRtLmConversation *conv, stream_state_t *st
) {
    LiteRtLmStatusCode wst = 0;
    if (st->done_fd >= 0 && !__atomic_load_n(&st->is_done, __ATOMIC_ACQUIRE)) {
        double deadline_ms = now_ms() + stream_timeout_ms_from_env();
        while (!__atomic_load_n(&st->is_done, __ATOMIC_ACQUIRE)) {
            double rem = deadline_ms - now_ms();
            if (rem <= 0.0) {
                wst = 4 /* DEADLINE_EXCEEDED */;
                st->timed_out = 1;
                break;
            }
            int wait_ms = (rem > 1000.0) ? 1000 : (int)rem;
            if (wait_ms < 1) wait_ms = 1;
            struct { int fd; short events; short revents; } pfd = { st->done_fd, POLLIN, 0 };
            int prc = poll(&pfd, 1, wait_ms);
            if (prc < 0) {
                if (*__errno() == EINTR) continue;
                wst = 13 /* INTERNAL */;
                st->timed_out = 1;
                break;
            }
            if (prc == 0) continue;
            uint64_t val = 0;
            (void)read(st->done_fd, &val, sizeof(val));
        }
    }
    if (st->timed_out || !__atomic_load_n(&st->is_done, __ATOMIC_ACQUIRE)) {
        /* Mark timed_out unconditionally so callers retire the worker without blocking
         * in upstream conv_delete/SessionAdvanced teardown or reusing a cancelled conversation. */
        st->timed_out = 1;
        if (api->conv_cancel_process) {
            (void)api->conv_cancel_process(conv);
        }
        /* Bounded post-cancel grace wait on done_fd; never block unboundedly in conv_wait_until_done(). */
        if (st->done_fd >= 0) {
            double cancel_deadline = now_ms() + 2000.0;
            while (!__atomic_load_n(&st->is_done, __ATOMIC_ACQUIRE)) {
                double rem = cancel_deadline - now_ms();
                if (rem <= 0.0) break;
                int wait_ms = (rem > 250.0) ? 250 : (int)rem;
                if (wait_ms < 1) wait_ms = 1;
                struct { int fd; short events; short revents; } pfd = { st->done_fd, POLLIN, 0 };
                int prc = poll(&pfd, 1, wait_ms);
                if (prc < 0) {
                    if (*__errno() == EINTR) continue;
                    break;
                }
                if (prc > 0) {
                    uint64_t val = 0;
                    (void)read(st->done_fd, &val, sizeof(val));
                }
            }
        }
        __atomic_store_n(&st->abandoned, 1, __ATOMIC_RELEASE);
        if (wst == 0) wst = 13 /* INTERNAL */;
        /* Never read or mutate callback-owned has_error/error_msg here when is_done is not yet confirmed. */
        return wst;
    }
    /* Terminal callback already fired; drain any trailing post-callback session cleanup. */
    wst = api->conv_wait_until_done(conv);
    return wst;
}

typedef struct {
    const char *model_path;
    const char *backend;
    const char *dispatch_dir;
    const char *cache_dir;
    const char *lib_path;
    const char *prompt;
    const char *prompt_file;
    const char *message_json;
    const char *message_file;
    const char *system_json;
    int max_tokens;
    int max_output_tokens;
    int threads;
    int top_k;
    int seed;
    int has_temp;
    int has_top_k;
    int has_top_p;
    int has_seed;
    float temperature;
    float top_p;
    int raw_session;
    int stream;
    int benchmark;
} run_opts_t;

static int parse_run_opts(int argc, char **argv, run_opts_t *o) {
    memset(o, 0, sizeof(*o));
    o->model_path = argv[2];
    o->backend = "npu";
    o->max_tokens = 0;
    o->max_output_tokens = 0;
    o->benchmark = 1;

    for (int i = 3; i < argc; i++) {
        if (strcmp(argv[i], "--backend") == 0 && i + 1 < argc) o->backend = argv[++i];
        else if (strcmp(argv[i], "--dispatch-dir") == 0 && i + 1 < argc) o->dispatch_dir = argv[++i];
        else if (strcmp(argv[i], "--cache-dir") == 0 && i + 1 < argc) o->cache_dir = argv[++i];
        else if (strcmp(argv[i], "--lib") == 0 && i + 1 < argc) o->lib_path = argv[++i];
        else if (strcmp(argv[i], "--prompt") == 0 && i + 1 < argc) o->prompt = argv[++i];
        else if (strcmp(argv[i], "--prompt-file") == 0 && i + 1 < argc) o->prompt_file = argv[++i];
        else if (strcmp(argv[i], "--message-json") == 0 && i + 1 < argc) o->message_json = argv[++i];
        else if (strcmp(argv[i], "--message-file") == 0 && i + 1 < argc) o->message_file = argv[++i];
        else if (strcmp(argv[i], "--system-json") == 0 && i + 1 < argc) o->system_json = argv[++i];
        else if (strcmp(argv[i], "--max-tokens") == 0 && i + 1 < argc) o->max_tokens = atoi(argv[++i]);
        else if (strcmp(argv[i], "--max-output-tokens") == 0 && i + 1 < argc) o->max_output_tokens = atoi(argv[++i]);
        else if (strcmp(argv[i], "--threads") == 0 && i + 1 < argc) o->threads = atoi(argv[++i]);
        else if (strcmp(argv[i], "--temperature") == 0 && i + 1 < argc) {
            o->temperature = (float)strtod(argv[++i], NULL);
            o->has_temp = 1;
        } else if (strcmp(argv[i], "--top-k") == 0 && i + 1 < argc) {
            o->top_k = atoi(argv[++i]);
            o->has_top_k = 1;
        } else if (strcmp(argv[i], "--top-p") == 0 && i + 1 < argc) {
            o->top_p = (float)strtod(argv[++i], NULL);
            o->has_top_p = 1;
        } else if (strcmp(argv[i], "--seed") == 0 && i + 1 < argc) {
            o->seed = atoi(argv[++i]);
            o->has_seed = 1;
        } else if (strcmp(argv[i], "--raw") == 0) o->raw_session = 1;
        else if (strcmp(argv[i], "--stream") == 0) o->stream = 1;
        else if (strcmp(argv[i], "--benchmark") == 0) o->benchmark = 1;
        else if (strcmp(argv[i], "--no-benchmark") == 0) o->benchmark = 0;
        else {
            fprintf(stderr, "[headless-lm-worker] unknown option: %s\n", argv[i]);
            return -1;
        }
    }
    return 0;
}

static LiteRtLmEngine *create_configured_engine(const lm_api_t *api, const run_opts_t *o, double *out_init_ms) {
    LiteRtLmEngineSettings *settings = NULL;
    LiteRtLmStatusCode st = api->settings_create(o->model_path, o->backend, NULL, NULL, &settings);
    if (st != 0 || !settings) {
        fprintf(stderr, "[headless-lm-worker] engine_settings_create(backend=%s) failed (%d): %s\n",
                o->backend, st, last_err(api));
        return NULL;
    }
    if (o->dispatch_dir && o->dispatch_dir[0] && api->settings_set_dispatch_lib_dir) {
        st = api->settings_set_dispatch_lib_dir(settings, o->dispatch_dir);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_litert_dispatch_lib_dir(%s) failed (%d): %s\n",
                    o->dispatch_dir, st, last_err(api));
            api->settings_delete(settings);
            return NULL;
        }
    }
    if (o->cache_dir && o->cache_dir[0] && api->settings_set_cache_dir) {
        st = api->settings_set_cache_dir(settings, o->cache_dir);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_cache_dir(%s) failed (%d): %s\n",
                    o->cache_dir, st, last_err(api));
            api->settings_delete(settings);
            return NULL;
        }
    }
    if (o->max_tokens > 0 && api->settings_set_max_num_tokens) {
        st = api->settings_set_max_num_tokens(settings, o->max_tokens);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_max_num_tokens(%d) failed (%d): %s\n",
                    o->max_tokens, st, last_err(api));
            api->settings_delete(settings);
            return NULL;
        }
    }
    if (o->threads > 0 && api->settings_set_num_threads) {
        st = api->settings_set_num_threads(settings, o->threads);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_num_threads(%d) failed (%d): %s\n",
                    o->threads, st, last_err(api));
            api->settings_delete(settings);
            return NULL;
        }
    }
    if (o->benchmark && api->settings_enable_benchmark) {
        st = api->settings_enable_benchmark(settings);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] enable_benchmark failed (%d): %s\n",
                    st, last_err(api));
            api->settings_delete(settings);
            return NULL;
        }
    }

    double t0 = now_ms();
    LiteRtLmEngine *engine = NULL;
    st = api->engine_create(settings, &engine);
    double dt = now_ms() - t0;
    api->settings_delete(settings);
    if (out_init_ms) *out_init_ms = dt;
    if (st != 0 || !engine) {
        fprintf(stderr, "[headless-lm-worker] engine_create(backend=%s) failed (%d): %s\n",
                o->backend, st, last_err(api));
        return NULL;
    }
    return engine;
}

static int create_session_config(const lm_api_t *api, const run_opts_t *o, LiteRtLmSessionConfig **out_sc) {
    *out_sc = NULL;
    if (!api->session_config_create || !api->session_config_delete) return 0;
    LiteRtLmSessionConfig *sc = NULL;
    LiteRtLmStatusCode st = api->session_config_create(&sc);
    if (st != 0 || !sc) {
        fprintf(stderr, "[headless-lm-worker] session_config_create failed (%d): %s\n", st, last_err(api));
        return -1;
    }
    if (o->max_output_tokens > 0 && api->session_config_set_max_output_tokens) {
        st = api->session_config_set_max_output_tokens(sc, o->max_output_tokens);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_max_output_tokens(%d) failed (%d): %s\n",
                    o->max_output_tokens, st, last_err(api));
            api->session_config_delete(sc);
            return -1;
        }
    }
    if (o->raw_session && api->session_config_set_apply_prompt_template) {
        st = api->session_config_set_apply_prompt_template(sc, 0);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_apply_prompt_template(0) failed (%d): %s\n",
                    st, last_err(api));
            api->session_config_delete(sc);
            return -1;
        }
    }
    if (o->has_temp || o->has_top_k || o->has_top_p || o->has_seed) {
        if (!api->sampler_create || !api->sampler_delete || !api->session_config_set_sampler_params) {
            fprintf(stderr, "[headless-lm-worker] sampler override requested but sampler symbols are missing\n");
            api->session_config_delete(sc);
            return -1;
        }
        int is_greedy = (o->has_temp && o->temperature <= 0.0f);
        int stype = is_greedy ? 3 /* GREEDY */ : (o->has_top_p ? 2 /* TOP_P */ : 1 /* TOP_K */);
        LiteRtLmSamplerParams *sp = NULL;
        st = api->sampler_create(stype, &sp);
        if (st != 0 || !sp) {
            fprintf(stderr, "[headless-lm-worker] sampler_create(type=%d) failed (%d): %s\n",
                    stype, st, last_err(api));
            api->session_config_delete(sc);
            return -1;
        }
        /* Preserve valid LiteRT-LM sampler defaults for partial overrides so top_k/top_p/temp never stay 0. */
        if (!is_greedy) {
            int eff_top_k = o->has_top_k ? o->top_k : 40;
            float eff_temp = o->has_temp ? o->temperature : 1.0f;
            if (api->sampler_set_top_k && (st = api->sampler_set_top_k(sp, eff_top_k)) != 0) {
                fprintf(stderr, "[headless-lm-worker] sampler_set_top_k(%d) failed (%d): %s\n",
                        eff_top_k, st, last_err(api));
                api->sampler_delete(sp);
                api->session_config_delete(sc);
                return -1;
            }
            if (stype == 2 /* TOP_P */) {
                float eff_top_p = o->has_top_p ? o->top_p : 0.95f;
                if (api->sampler_set_top_p && (st = api->sampler_set_top_p(sp, eff_top_p)) != 0) {
                    fprintf(stderr, "[headless-lm-worker] sampler_set_top_p failed (%d): %s\n", st, last_err(api));
                    api->sampler_delete(sp);
                    api->session_config_delete(sc);
                    return -1;
                }
            }
            if (api->sampler_set_temperature && (st = api->sampler_set_temperature(sp, eff_temp)) != 0) {
                fprintf(stderr, "[headless-lm-worker] sampler_set_temperature failed (%d): %s\n", st, last_err(api));
                api->sampler_delete(sp);
                api->session_config_delete(sc);
                return -1;
            }
        }
        if (o->has_seed && api->sampler_set_seed && (st = api->sampler_set_seed(sp, o->seed)) != 0) {
            fprintf(stderr, "[headless-lm-worker] sampler_set_seed(%d) failed (%d): %s\n",
                    o->seed, st, last_err(api));
            api->sampler_delete(sp);
            api->session_config_delete(sc);
            return -1;
        }
        st = api->session_config_set_sampler_params(sc, sp);
        api->sampler_delete(sp);
        if (st != 0) {
            fprintf(stderr, "[headless-lm-worker] set_sampler_params failed (%d): %s\n", st, last_err(api));
            api->session_config_delete(sc);
            return -1;
        }
    }
    *out_sc = sc;
    return 0;
}

static LiteRtLmConversation *create_configured_conversation(
    const lm_api_t *api, LiteRtLmEngine *engine, const run_opts_t *o
) {
    if (!api->conv_config_create || !api->conv_create) return NULL;
    LiteRtLmConversationConfig *cc = NULL;
    if (api->conv_config_create(&cc) != 0 || !cc) return NULL;

    LiteRtLmSessionConfig *sc = NULL;
    if (create_session_config(api, o, &sc) != 0) {
        api->conv_config_delete(cc);
        return NULL;
    }
    if (sc) {
        if (api->conv_config_set_session_config) {
            LiteRtLmStatusCode sst = api->conv_config_set_session_config(cc, sc);
            if (sst != 0) {
                fprintf(stderr, "[headless-lm-worker] conv_config_set_session_config failed (%d): %s\n",
                        sst, last_err(api));
                api->session_config_delete(sc);
                api->conv_config_delete(cc);
                return NULL;
            }
        }
        api->session_config_delete(sc);
    }
    if (o->system_json && o->system_json[0] && api->conv_config_set_system_message) {
        LiteRtLmStatusCode sst = api->conv_config_set_system_message(cc, o->system_json);
        if (sst != 0) {
            fprintf(stderr, "[headless-lm-worker] set_system_message failed (%d): %s\n", sst, last_err(api));
            api->conv_config_delete(cc);
            return NULL;
        }
    }

    LiteRtLmConversation *conv = NULL;
    LiteRtLmStatusCode st = api->conv_create(engine, cc, &conv);
    api->conv_config_delete(cc);
    if (st != 0 || !conv) {
        fprintf(stderr, "[headless-lm-worker] conversation_create failed (%d): %s\n", st, last_err(api));
        return NULL;
    }
    return conv;
}

/* -------------------------------------------------------------------------
 * Subcommand: generate
 * ------------------------------------------------------------------------- */

static int cmd_generate(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: headless-lm-worker generate <model.litertlm> --prompt TEXT [options]\n");
        return 2;
    }
    run_opts_t o;
    if (parse_run_opts(argc, argv, &o) != 0) return 2;

    char *loaded_prompt = NULL;
    char *loaded_msg = NULL;
    char *built_msg = NULL;
    if (o.prompt_file) {
        loaded_prompt = read_text_file(o.prompt_file);
        if (!loaded_prompt) {
            fprintf(stderr, "[headless-lm-worker] failed to read --prompt-file: %s\n", o.prompt_file);
            return 1;
        }
        o.prompt = loaded_prompt;
    }
    if (o.message_file) {
        loaded_msg = read_text_file(o.message_file);
        if (!loaded_msg) {
            fprintf(stderr, "[headless-lm-worker] failed to read --message-file: %s\n", o.message_file);
            if (loaded_prompt) free(loaded_prompt);
            return 1;
        }
        o.message_json = loaded_msg;
    }
    if (!o.prompt && !o.message_json) {
        fprintf(stderr, "[headless-lm-worker] --prompt or --message-json is required\n");
        return 2;
    }

    int pfd = open_proto_fd();
    if (pfd < 0) {
        if (loaded_prompt) free(loaded_prompt);
        if (loaded_msg) free(loaded_msg);
        return 1;
    }

    lm_api_t api;
    if (load_lm_api(&api, o.lib_path) != 0 || validate_api_for_run(&api, o.raw_session, o.stream) != 0) {
        close(pfd);
        if (loaded_prompt) free(loaded_prompt);
        if (loaded_msg) free(loaded_msg);
        return 1;
    }

    double init_ms = 0.0;
    LiteRtLmEngine *engine = create_configured_engine(&api, &o, &init_ms);
    if (!engine) {
        close(pfd);
        if (loaded_prompt) free(loaded_prompt);
        if (loaded_msg) free(loaded_msg);
        return 1;
    }

    int exit_code = 1;
    if (o.raw_session) {
        const char *text_in = o.prompt ? o.prompt : o.message_json;
        LiteRtLmSessionConfig *sc = NULL;
        if (create_session_config(&api, &o, &sc) != 0) goto cleanup;
        LiteRtLmSession *sess = NULL;
        LiteRtLmStatusCode st = api.session_create(engine, sc, &sess);
        if (sc) api.session_config_delete(sc);
        if (st != 0 || !sess) {
            fprintf(stderr, "[headless-lm-worker] engine_create_session failed (%d): %s\n", st, last_err(&api));
            goto cleanup;
        }
        LiteRtLmInputData *inp = NULL;
        st = api.input_data_create(0 /* TEXT */, text_in, strlen(text_in), &inp);
        if (st != 0 || !inp) {
            fprintf(stderr, "[headless-lm-worker] input_data_create failed (%d): %s\n", st, last_err(&api));
            api.session_delete(sess);
            goto cleanup;
        }
        const LiteRtLmInputData *inputs[1] = { inp };
        LiteRtLmResponses *resp = NULL;
        double t0 = now_ms();
        st = api.session_generate_content(sess, inputs, 1, &resp);
        double gen_ms = now_ms() - t0;
        api.input_data_delete(inp);
        if (st != 0 || !resp) {
            fprintf(stderr, "[headless-lm-worker] session_generate_content failed (%d): %s\n", st, last_err(&api));
            api.session_delete(sess);
            goto cleanup;
        }
        const char *out_text = "";
        size_t nc = 0;
        if (api.responses_get_num_candidates(resp, &nc) == 0 && nc > 0) {
            api.responses_get_response_text_at(resp, 0, &out_text);
        }
        LiteRtLmBenchmarkInfo *bi = NULL;
        if (o.benchmark && api.session_get_benchmark_info) {
            api.session_get_benchmark_info(sess, &bi);
        }
        dprintf(pfd, "{\"status\":\"ok\",\"mode\":\"raw\",\"backend\":");
        write_json_escaped(pfd, o.backend);
        dprintf(pfd, ",\"init_ms\":%.2f,\"generate_ms\":%.2f,\"text\":", init_ms, gen_ms);
        write_json_escaped(pfd, out_text ? out_text : "");
        write_exact(pfd, ",\"benchmark\":", 13);
        write_benchmark_json(pfd, &api, bi);
        write_exact(pfd, "}\n", 2);
        if (bi && api.bench_delete) api.bench_delete(bi);
        api.responses_delete(resp);
        api.session_delete(sess);
        exit_code = 0;
    } else {
        const char *msg_json = o.message_json;
        if (!msg_json) {
            built_msg = build_user_message_json(o.prompt);
            if (!built_msg) {
                fprintf(stderr, "[headless-lm-worker] OOM building message JSON\n");
                goto cleanup;
            }
            msg_json = built_msg;
        }
        LiteRtLmConversation *conv = create_configured_conversation(&api, engine, &o);
        if (!conv) goto cleanup;

        if (o.stream) {
            stream_state_t sst;
            memset(&sst, 0, sizeof(sst));
            sst.api = &api;
            sst.proto_fd = pfd;
            sst.done_fd = eventfd(0, EFD_CLOEXEC);
            sst.stream_chunks = 1;
            if (sst.done_fd < 0) {
                fprintf(stderr, "[headless-lm-worker] eventfd() failed\n");
                api.conv_delete(conv);
                goto cleanup;
            }

            double t0 = now_ms();
            LiteRtLmStatusCode st = api.conv_send_message_stream(conv, msg_json, NULL, NULL, on_stream_chunk, &sst);
            if (st != 0) {
                fprintf(stderr, "[headless-lm-worker] conversation_send_message_stream failed (%d): %s\n", st, last_err(&api));
                close(sst.done_fd);
                api.conv_delete(conv);
                goto cleanup;
            }
            LiteRtLmStatusCode wst = wait_stream_complete(&api, conv, &sst);
            double gen_ms = now_ms() - t0;
            int finished_cb = __atomic_load_n(&sst.is_done, __ATOMIC_ACQUIRE);

            if (sst.timed_out || !finished_cb) {
                const char *emsg = (finished_cb && sst.has_error && sst.error_msg)
                                       ? sst.error_msg
                                       : ((wst == 4) ? "stream timed out waiting for final callback"
                                                     : "stream ended without final callback");
                fprintf(stderr, "[headless-lm-worker] stream timed out (%d): %s; retiring worker without blocking teardown\n",
                        wst, emsg);
                fflush(stderr);
                close(pfd);
                syscall(SYS_exit_group, 1);
            }
            close(sst.done_fd);
            if (sst.has_error) {
                fprintf(stderr, "[headless-lm-worker] stream error: %s\n", sst.error_msg ? sst.error_msg : "(unknown)");
                if (sst.error_msg) free(sst.error_msg);
                api.conv_delete(conv);
                goto cleanup;
            }
            if (wst != 0) {
                fprintf(stderr, "[headless-lm-worker] conversation stream did not complete cleanly (%d): %s\n", wst, last_err(&api));
                api.conv_delete(conv);
                goto cleanup;
            }
            LiteRtLmBenchmarkInfo *bi = NULL;
            if (o.benchmark && api.conv_get_benchmark_info) {
                api.conv_get_benchmark_info(conv, &bi);
            }
            dprintf(pfd, "{\"event\":\"done\",\"status\":\"ok\",\"mode\":\"conversation\",\"backend\":");
            write_json_escaped(pfd, o.backend);
            dprintf(pfd, ",\"init_ms\":%.2f,\"generate_ms\":%.2f,\"benchmark\":", init_ms, gen_ms);
            write_benchmark_json(pfd, &api, bi);
            write_exact(pfd, "}\n", 2);
            if (bi && api.bench_delete) api.bench_delete(bi);
            api.conv_delete(conv);
            exit_code = 0;
        } else {
            LiteRtLmJsonResponse *jresp = NULL;
            double t0 = now_ms();
            LiteRtLmStatusCode st = api.conv_send_message(conv, msg_json, NULL, NULL, &jresp);
            double gen_ms = now_ms() - t0;
            if (st != 0 || !jresp) {
                fprintf(stderr, "[headless-lm-worker] conversation_send_message failed (%d): %s\n", st, last_err(&api));
                api.conv_delete(conv);
                goto cleanup;
            }
            const char *resp_json = "{}";
            api.json_response_get_string(jresp, &resp_json);
            LiteRtLmBenchmarkInfo *bi = NULL;
            if (o.benchmark && api.conv_get_benchmark_info) {
                api.conv_get_benchmark_info(conv, &bi);
            }
            dprintf(pfd, "{\"status\":\"ok\",\"mode\":\"conversation\",\"backend\":");
            write_json_escaped(pfd, o.backend);
            dprintf(pfd, ",\"init_ms\":%.2f,\"generate_ms\":%.2f,\"response_json\":", init_ms, gen_ms);
            write_json_escaped(pfd, resp_json ? resp_json : "{}");
            write_exact(pfd, ",\"benchmark\":", 13);
            write_benchmark_json(pfd, &api, bi);
            write_exact(pfd, "}\n", 2);
            if (bi && api.bench_delete) api.bench_delete(bi);
            api.json_response_delete(jresp);
            api.conv_delete(conv);
            exit_code = 0;
        }
    }

cleanup:
    api.engine_delete(engine);
    close(pfd);
    if (loaded_prompt) free(loaded_prompt);
    if (loaded_msg) free(loaded_msg);
    if (built_msg) free(built_msg);
    return exit_code;
}

/* -------------------------------------------------------------------------
 * Subcommand: serve (persistent warm multi-turn NDJSON conversation worker)
 * ------------------------------------------------------------------------- */

static int cmd_serve(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "Usage: headless-lm-worker serve <model.litertlm> [options]\n");
        return 2;
    }
    run_opts_t o;
    if (parse_run_opts(argc, argv, &o) != 0) return 2;

    int pfd = open_proto_fd();
    if (pfd < 0) return 1;

    lm_api_t api;
    if (load_lm_api(&api, o.lib_path) != 0 || validate_api_for_run(&api, 0, o.stream) != 0) {
        close(pfd);
        return 1;
    }

    int maj = 0, min = 0, pat = 0;
    if (api.get_api_version) api.get_api_version(&maj, &min, &pat);

    double init_ms = 0.0;
    LiteRtLmEngine *engine = create_configured_engine(&api, &o, &init_ms);
    if (!engine) {
        close(pfd);
        return 1;
    }
    LiteRtLmConversation *conv = create_configured_conversation(&api, engine, &o);
    if (!conv) {
        api.engine_delete(engine);
        close(pfd);
        return 1;
    }

    dprintf(pfd, "{\"event\":\"ready\",\"backend\":");
    write_json_escaped(pfd, o.backend);
    dprintf(pfd, ",\"api_version\":\"%d.%d.%d\",\"init_ms\":%.2f}\n", maj, min, pat, init_ms);

    int exit_code = 0;
    for (;;) {
        char *line = read_line_fd(0);
        if (!line) break;
        if (!line[0]) {
            free(line);
            continue;
        }
        if (strcmp(line, "RESET") == 0) {
            free(line);
            api.conv_delete(conv);
            conv = create_configured_conversation(&api, engine, &o);
            if (!conv) {
                dprintf(pfd, "{\"event\":\"error\",\"message\":\"failed to recreate conversation\"}\n");
                exit_code = 1;
                break;
            }
            dprintf(pfd, "{\"event\":\"reset\",\"status\":\"ok\"}\n");
            continue;
        }

        const char *msg_json = line;
        char *built = NULL;
        if (line[0] != '{') {
            built = build_user_message_json(line);
            if (!built) {
                free(line);
                dprintf(pfd, "{\"event\":\"error\",\"message\":\"out of memory\"}\n");
                exit_code = 1;
                break;
            }
            msg_json = built;
        }

        if (o.stream) {
            stream_state_t sst;
            memset(&sst, 0, sizeof(sst));
            sst.api = &api;
            sst.proto_fd = pfd;
            sst.done_fd = eventfd(0, EFD_CLOEXEC);
            sst.stream_chunks = 1;
            if (sst.done_fd < 0) {
                dprintf(pfd, "{\"event\":\"error\",\"message\":\"eventfd() failed\"}\n");
                exit_code = 1;
                if (built) free(built);
                free(line);
                break;
            }

            double t0 = now_ms();
            LiteRtLmStatusCode st = api.conv_send_message_stream(conv, msg_json, NULL, NULL, on_stream_chunk, &sst);
            if (st != 0) {
                close(sst.done_fd);
                dprintf(pfd, "{\"event\":\"error\",\"code\":%d,\"message\":", st);
                write_json_escaped(pfd, last_err(&api));
                write_exact(pfd, "}\n", 2);
            } else {
                LiteRtLmStatusCode wst = wait_stream_complete(&api, conv, &sst);
                double gen_ms = now_ms() - t0;
                int finished_cb = __atomic_load_n(&sst.is_done, __ATOMIC_ACQUIRE);
                if (sst.timed_out || !finished_cb) {
                    /* Never access or free callback-owned error_msg or close done_fd when !finished_cb:
                     * a late callback may still run concurrently before exit_group terminates all threads. */
                    const char *emsg = (finished_cb && sst.has_error && sst.error_msg)
                                           ? sst.error_msg
                                           : ((wst == 4) ? "stream timed out waiting for final callback"
                                                         : "stream ended without final callback");
                    dprintf(pfd, "{\"event\":\"error\",\"code\":%d,\"message\":", wst != 0 ? wst : 13);
                    write_json_escaped(pfd, emsg);
                    write_exact(pfd, "}\n", 2);
                    fflush(stderr);
                    close(pfd);
                    syscall(SYS_exit_group, 1);
                }
                close(sst.done_fd);
                if (sst.has_error || wst != 0) {
                    const char *emsg = sst.error_msg ? sst.error_msg
                                                     : (wst != 0 ? last_err(&api) : "incomplete stream");
                    dprintf(pfd, "{\"event\":\"error\",\"code\":%d,\"message\":", wst != 0 ? wst : 13);
                    write_json_escaped(pfd, emsg);
                    write_exact(pfd, "}\n", 2);
                    if (sst.error_msg) free(sst.error_msg);
                } else {
                    LiteRtLmBenchmarkInfo *bi = NULL;
                    if (o.benchmark && api.conv_get_benchmark_info) api.conv_get_benchmark_info(conv, &bi);
                    dprintf(pfd, "{\"event\":\"done\",\"status\":\"ok\",\"generate_ms\":%.2f,\"benchmark\":", gen_ms);
                    write_benchmark_json(pfd, &api, bi);
                    write_exact(pfd, "}\n", 2);
                    if (bi && api.bench_delete) api.bench_delete(bi);
                }
            }
        } else {
            LiteRtLmJsonResponse *jresp = NULL;
            double t0 = now_ms();
            LiteRtLmStatusCode st = api.conv_send_message(conv, msg_json, NULL, NULL, &jresp);
            double gen_ms = now_ms() - t0;
            if (st != 0 || !jresp) {
                dprintf(pfd, "{\"event\":\"error\",\"code\":%d,\"message\":", st);
                write_json_escaped(pfd, last_err(&api));
                write_exact(pfd, "}\n", 2);
            } else {
                const char *resp_json = "{}";
                api.json_response_get_string(jresp, &resp_json);
                LiteRtLmBenchmarkInfo *bi = NULL;
                if (o.benchmark && api.conv_get_benchmark_info) api.conv_get_benchmark_info(conv, &bi);
                dprintf(pfd, "{\"event\":\"done\",\"status\":\"ok\",\"generate_ms\":%.2f,\"response_json\":", gen_ms);
                write_json_escaped(pfd, resp_json ? resp_json : "{}");
                write_exact(pfd, ",\"benchmark\":", 13);
                write_benchmark_json(pfd, &api, bi);
                write_exact(pfd, "}\n", 2);
                if (bi && api.bench_delete) api.bench_delete(bi);
                api.json_response_delete(jresp);
            }
        }

        if (built) free(built);
        free(line);
    }

    api.conv_delete(conv);
    api.engine_delete(engine);
    close(pfd);
    return exit_code;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: headless-lm-worker <inspect|generate|serve> ...\n");
        return 2;
    }
    if (strcmp(argv[1], "inspect") == 0) return cmd_inspect(argc, argv);
    if (strcmp(argv[1], "generate") == 0) return cmd_generate(argc, argv);
    if (strcmp(argv[1], "serve") == 0) return cmd_serve(argc, argv);
    fprintf(stderr, "[headless-lm-worker] unknown command: %s\n", argv[1]);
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
