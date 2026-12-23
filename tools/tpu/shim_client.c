/*
 * Minimal Binder-free libedgetpu_client.google.so shim for headless-phone.
 *
 * Replaces Android's AIDL/Binder EdgeTPU client library inside an unshared
 * mount namespace so Google's on-device /vendor/lib64/libedgetpu_util.so
 * (DarwiNN API v2) opens the Tensor Edge TPU char device (/dev/edgetpu-soc,
 * /dev/buenos on Tensor G5, or /dev/abrolhos on GS101) directly without
 * servicemanager.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

#define O_RDWR    02
#define O_CLOEXEC 02000000
#define F_OK      0

extern int open(const char *path, int flags, ...);
extern int access(const char *path, int mode);
extern char *getenv(const char *name);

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

int GetEdgeTpuClientVersion(int *version) {
    if (version) {
        *version = 1;
    }
    return 1;
}

int GetEdgeTpuFd(int chip_type, int *out_fd) {
    (void)chip_type;
    if (!out_fd) {
        return -22; /* -EINVAL */
    }
    int fd = open(edgetpu_dev_path(), O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        *out_fd = -1;
        return -1;
    }
    *out_fd = fd;
    return 0;
}

int GetConverterOpFilterVersion(int *version) {
    if (version) {
        *version = 1;
    }
    return 0;
}
