/*
 * Minimal liblog.so shim for headless-phone Edge TPU runtime.
 *
 * Routes Android liblog messages to stderr only when HEADLESS_TPU_VERBOSE=1
 * (or on FATAL priority >= 7), avoiding logd socket noise on vanilla Debian.
 * Preserves Android NDK variadic formatting and fatal abort semantics on
 * __android_log_assert().
 *
 * License: AGPL-3.0-only
 */

#include <stdarg.h>
#include <stddef.h>

extern int fprintf(void *stream, const char *fmt, ...);
extern int vfprintf(void *stream, const char *fmt, va_list ap);
extern int fflush(void *stream);
extern char *getenv(const char *name);
extern void abort(void);
extern void *stderr;

static int should_log(int prio) {
    if (prio >= 7) {
        return 1;
    }
    const char *v = getenv("HEADLESS_TPU_VERBOSE");
    return (v && v[0] == '1') ? 1 : 0;
}

int __android_log_write(int prio, const char *tag, const char *text) {
    if (should_log(prio)) {
        fprintf(stderr, "[tpu-log %d/%s] %s\n", prio, tag ? tag : "", text ? text : "");
    }
    return 1;
}

int __android_log_buf_write(int buf_id, int prio, const char *tag, const char *text) {
    (void)buf_id;
    return __android_log_write(prio, tag, text);
}

int __android_log_vprint(int prio, const char *tag, const char *fmt, va_list ap) {
    if (should_log(prio)) {
        fprintf(stderr, "[tpu-log %d/%s] ", prio, tag ? tag : "");
        if (fmt) {
            vfprintf(stderr, fmt, ap);
        }
        fprintf(stderr, "\n");
    }
    return 1;
}

int __android_log_print(int prio, const char *tag, const char *fmt, ...) {
    if (!should_log(prio)) {
        return 1;
    }
    va_list ap;
    va_start(ap, fmt);
    int rc = __android_log_vprint(prio, tag, fmt, ap);
    va_end(ap);
    return rc;
}

void __android_log_assert(const char *cond, const char *tag, const char *fmt, ...) {
    fprintf(stderr, "[tpu-assert %s] %s", tag ? tag : "", cond ? cond : "(null)");
    if (fmt) {
        fprintf(stderr, ": ");
        va_list ap;
        va_start(ap, fmt);
        vfprintf(stderr, fmt, ap);
        va_end(ap);
    }
    fprintf(stderr, "\n");
    fflush(stderr);
    abort();
}

int __android_log_is_loggable(int prio, const char *tag, int default_prio) {
    (void)tag;
    (void)default_prio;
    return should_log(prio);
}
