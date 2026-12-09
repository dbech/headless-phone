/*
 * Minimal Binder-free libbinder_ndk.so AStatus shim for headless-phone.
 *
 * libedgetpu_litert.so dynamically opens libbinder_ndk.so solely to inspect
 * AStatus objects returned by TachyonStatus_getAStatus(). This shim provides
 * those AStatus accessors in pure C without any Android Binder IPC daemon.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

extern void *malloc(size_t size);
extern void free(void *ptr);
extern void *memset(void *dst, int c, size_t n);
extern void *memcpy(void *dst, const void *src, size_t n);
extern size_t strlen(const char *s);

#define EX_NONE 0
#define EX_SERVICE_SPECIFIC (-8)

typedef struct AStatus {
    int32_t exception_code;
    int32_t service_specific_error;
    char message[256];
} AStatus;

static void copy_msg(char *dst, size_t cap, const char *src) {
    if (!src || cap == 0) {
        if (cap > 0) dst[0] = '\0';
        return;
    }
    size_t n = strlen(src);
    if (n >= cap) n = cap - 1;
    memcpy(dst, src, n);
    dst[n] = '\0';
}

AStatus *AStatus_newOk(void) {
    AStatus *st = (AStatus *)malloc(sizeof(AStatus));
    if (!st) return NULL;
    memset(st, 0, sizeof(*st));
    st->exception_code = EX_NONE;
    return st;
}

AStatus *AStatus_fromExceptionCodeWithMessage(int32_t exception, const char *message) {
    AStatus *st = AStatus_newOk();
    if (!st) return NULL;
    st->exception_code = exception;
    copy_msg(st->message, sizeof(st->message), message);
    return st;
}

AStatus *AStatus_fromServiceSpecificErrorWithMessage(int32_t error, const char *message) {
    AStatus *st = AStatus_newOk();
    if (!st) return NULL;
    st->exception_code = EX_SERVICE_SPECIFIC;
    st->service_specific_error = error;
    copy_msg(st->message, sizeof(st->message), message);
    return st;
}

int AStatus_isOk(const AStatus *status) {
    if (!status) return 0;
    return status->exception_code == EX_NONE ? 1 : 0;
}

int32_t AStatus_getExceptionCode(const AStatus *status) {
    return status ? status->exception_code : -1;
}

int32_t AStatus_getServiceSpecificError(const AStatus *status) {
    return status ? status->service_specific_error : 0;
}

const char *AStatus_getMessage(const AStatus *status) {
    return status ? status->message : "";
}

const char *AStatus_getDescription(const AStatus *status) {
    const char *src = (status && status->message[0]) ? status->message : (AStatus_isOk(status) ? "OK" : "ERROR");
    size_t n = strlen(src);
    char *copy = (char *)malloc(n + 1);
    if (!copy) return NULL;
    memcpy(copy, src, n + 1);
    return copy;
}

void AStatus_deleteDescription(const char *description) {
    free((void *)description);
}

void AStatus_delete(AStatus *status) {
    free(status);
}
