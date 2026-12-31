/*
 * Shared Tensor Edge TPU character-device discovery helper for tools/tpu/.
 *
 * License: AGPL-3.0-only
 */

#ifndef HEADLESS_TPU_DEVPATH_H
#define HEADLESS_TPU_DEVPATH_H

#include "../_bionic_common.h"

static inline const char *edgetpu_dev_path(void) {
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

#endif /* HEADLESS_TPU_DEVPATH_H */
