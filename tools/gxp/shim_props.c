/*
 * Minimal pure-bionic Android system property shim for Google GXP Aurora DSP
 * (/vendor/lib64/libgxp.so).
 *
 * Forces libgxp.so to use direct /dev/gxp kernel ioctl mode (Runtime Version 1)
 * instead of blocking on Android's Tachyon Binder service (Runtime Version 2).
 *
 * License: AGPL-3.0-only
 */

#include "../_bionic_common.h"

static const char *gxp_lookup_prop(const char *name) {
    if (!name) return NULL;
    if (strcmp(name, "vendor.gxp.force_disable_tachyon") == 0) {
        return "1";
    }
    if (strcmp(name, "vendor.gxp.force_enable_tachyon") == 0) {
        return "0";
    }
    if (strcmp(name, "vendor.gxp.vloglevel") == 0) {
        const char *lvl = getenv("HEADLESS_GXP_VLOG_LEVEL");
        if (lvl && lvl[0]) {
            return lvl;
        }
    }
    return NULL;
}

BIONIC_DEFINE_SYSTEM_PROPS(gxp_lookup_prop)
