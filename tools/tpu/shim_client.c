/*
 * Minimal Binder-free libedgetpu_client.google.so shim for headless-phone.
 *
 * Replaces Android's AIDL/Binder EdgeTPU client library inside an unshared
 * mount namespace so Google's on-device /vendor/lib64/libedgetpu_util.so
 * (DarwiNN API v2) opens /dev/abrolhos directly without servicemanager.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

#define O_RDWR    02
#define O_CLOEXEC 02000000

extern int open(const char *path, int flags, ...);

static const char *edgetpu_dev_path(void) {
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
