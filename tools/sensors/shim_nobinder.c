/*
 * Minimal bionic preload shim preventing infinite Android ServiceManager wait
 * loops and Android PowerManager wakelock binder calls on vanilla Linux.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

void *AServiceManager_waitForService(const char *instance) {
    (void)instance;
    return NULL;
}

void *AServiceManager_checkService(const char *instance) {
    (void)instance;
    return NULL;
}

void *AServiceManager_getService(const char *instance) {
    (void)instance;
    return NULL;
}

int AServiceManager_isDeclared(const char *instance) {
    (void)instance;
    return 0;
}

int acquire_wake_lock(int lock, const char *id) {
    (void)lock;
    (void)id;
    return 0;
}

int release_wake_lock(const char *id) {
    (void)id;
    return 0;
}
