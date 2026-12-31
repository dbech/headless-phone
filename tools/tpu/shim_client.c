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

#include "tpu_devpath.h"

int GetEdgeTpuClientVersion(int *version) {
    if (version) {
        *version = 1;
    }
    return 1;
}

int GetEdgeTpuFd(int chip_type, int *out_fd) {
    (void)chip_type;
    if (!out_fd) {
        return -EINVAL;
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
