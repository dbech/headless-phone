/*
 * Minimal liblog.so shim shared by headless-phone LiteRT-LM and Edge TPU runtimes.
 *
 * Routes Android liblog messages to stderr only when HEADLESS_LM_VERBOSE=1
 * (or HEADLESS_TPU_VERBOSE=1 or FATAL priority >= 7), keeping structured
 * JSON/text output clean on vanilla Debian arm64.
 *
 * Compile with -DHEADLESS_LOG_PREFIX='"tpu"' for the Edge TPU runtime
 * (defaults to "lm").
 *
 * License: AGPL-3.0-only
 */

#include "../_bionic_common.h"

#ifndef HEADLESS_LOG_PREFIX
#define HEADLESS_LOG_PREFIX "lm"
#endif

static int should_log(int prio) {
    if (prio >= 7) {
        return 1;
    }
    const char *v = getenv("HEADLESS_LM_VERBOSE");
    if (v && v[0] == '1') {
        return 1;
    }
    v = getenv("HEADLESS_TPU_VERBOSE");
    return (v && v[0] == '1') ? 1 : 0;
}

int __android_log_write(int prio, const char *tag, const char *text) {
    if (should_log(prio)) {
        fprintf(stderr, "[" HEADLESS_LOG_PREFIX "-log %d/%s] %s\n",
                prio, tag ? tag : "", text ? text : "");
    }
    return 1;
}

int __android_log_buf_write(int buf_id, int prio, const char *tag, const char *text) {
    (void)buf_id;
    return __android_log_write(prio, tag, text);
}

int __android_log_vprint(int prio, const char *tag, const char *fmt, va_list ap) {
    if (should_log(prio)) {
        fprintf(stderr, "[" HEADLESS_LOG_PREFIX "-log %d/%s] ", prio, tag ? tag : "");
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
    fprintf(stderr, "[" HEADLESS_LOG_PREFIX "-assert %s] %s",
            tag ? tag : "", cond ? cond : "(null)");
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

void __android_log_set_default_tag(const char *tag) {
    (void)tag;
}

struct __android_log_message {
    size_t struct_size;
    int buffer_id;
    int priority;
    const char *tag;
    const char *file;
    unsigned int line;
    const char *message;
};

void __android_log_write_log_message(struct __android_log_message *msg) {
    if (msg) {
        __android_log_write(msg->priority, msg->tag, msg->message);
    }
}
