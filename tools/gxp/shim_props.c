/*
 * Minimal pure-bionic Android system property shim for Google GXP Aurora DSP
 * (/vendor/lib64/libgxp.so).
 *
 * Forces libgxp.so to use direct /dev/gxp kernel ioctl mode (Runtime Version 1)
 * instead of blocking on Android's Tachyon Binder service (Runtime Version 2).
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

extern char *getenv(const char *name);

static int str_eq(const char *a, const char *b) {
    if (!a || !b) return 0;
    while (*a && *b) {
        if (*a != *b) return 0;
        ++a;
        ++b;
    }
    return *a == '\0' && *b == '\0';
}

static int copy_prop(char *dst, const char *src) {
    int n = 0;
    while (src[n] && n < 91) {
        dst[n] = src[n];
        ++n;
    }
    dst[n] = '\0';
    return n;
}

int __system_property_get(const char *name, char *value) {
    if (!value) return 0;
    if (str_eq(name, "vendor.gxp.force_disable_tachyon")) {
        return copy_prop(value, "1");
    }
    if (str_eq(name, "vendor.gxp.force_enable_tachyon")) {
        return copy_prop(value, "0");
    }
    if (str_eq(name, "vendor.gxp.vloglevel")) {
        const char *lvl = getenv("HEADLESS_GXP_VLOG_LEVEL");
        if (lvl && lvl[0]) {
            return copy_prop(value, lvl);
        }
    }
    value[0] = '\0';
    return 0;
}
