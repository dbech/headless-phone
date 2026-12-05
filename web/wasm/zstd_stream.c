/*
 * Streaming Zstandard decoder wrapper for headless-phone WebUSB installer.
 * Licensed under BSD-3-Clause to match upstream Meta zstd (libzstd 1.5.7).
 *
 * Enforces ZSTD_d_windowLogMax = 25 (32 MiB cap) to bound browser RAM against
 * oversized/malicious compressed streams while supporting standard zstd -T0 builds.
 */

#include <stdint.h>
#include <stddef.h>
#include "zstd.h"

#define HEADLESS_ZSTD_MAX_WINDOW_LOG 25u /* 32 MiB hard cap */

static ZSTD_DCtx *g_dctx = NULL;
static uint32_t g_last_in_consumed = 0;
static uint32_t g_last_out_produced = 0;
static uint32_t g_last_hint = 0;

int32_t zstd_init(void) {
    if (g_dctx != NULL) {
        ZSTD_freeDCtx(g_dctx);
        g_dctx = NULL;
    }
    g_dctx = ZSTD_createDCtx();
    if (g_dctx == NULL) {
        return -1;
    }
    size_t rc = ZSTD_DCtx_setParameter(g_dctx, ZSTD_d_windowLogMax, HEADLESS_ZSTD_MAX_WINDOW_LOG);
    if (ZSTD_isError(rc)) {
        ZSTD_freeDCtx(g_dctx);
        g_dctx = NULL;
        return -2;
    }
    g_last_in_consumed = 0;
    g_last_out_produced = 0;
    g_last_hint = 0;
    return 0;
}

int32_t zstd_reset(void) {
    if (g_dctx == NULL) {
        return zstd_init();
    }
    size_t rc = ZSTD_DCtx_reset(g_dctx, ZSTD_reset_session_only);
    if (ZSTD_isError(rc)) {
        return -3;
    }
    rc = ZSTD_DCtx_setParameter(g_dctx, ZSTD_d_windowLogMax, HEADLESS_ZSTD_MAX_WINDOW_LOG);
    if (ZSTD_isError(rc)) {
        return -2;
    }
    g_last_in_consumed = 0;
    g_last_out_produced = 0;
    g_last_hint = 0;
    return 0;
}

/*
 * Perform one streaming decompression step.
 * Returns:
 *   0  -> frame complete (hint == 0)
 *   1  -> more input/output needed (hint > 0)
 *  <0  -> Zstd error code (negative)
 */
int32_t zstd_decompress_step(
    const uint8_t *in_ptr,
    uint32_t in_len,
    uint8_t *out_ptr,
    uint32_t out_cap
) {
    if (g_dctx == NULL) {
        return -1;
    }
    ZSTD_inBuffer in_buf = { .src = in_ptr, .size = (size_t)in_len, .pos = 0 };
    ZSTD_outBuffer out_buf = { .dst = out_ptr, .size = (size_t)out_cap, .pos = 0 };

    size_t ret = ZSTD_decompressStream(g_dctx, &out_buf, &in_buf);
    g_last_in_consumed = (uint32_t)in_buf.pos;
    g_last_out_produced = (uint32_t)out_buf.pos;

    if (ZSTD_isError(ret)) {
        g_last_hint = 0;
        return -(int32_t)ZSTD_getErrorCode(ret) - 10;
    }

    g_last_hint = (uint32_t)ret;
    return (ret == 0) ? 0 : 1;
}

uint32_t zstd_get_last_in_consumed(void) {
    return g_last_in_consumed;
}

uint32_t zstd_get_last_out_produced(void) {
    return g_last_out_produced;
}

uint32_t zstd_get_last_hint(void) {
    return g_last_hint;
}

void zstd_free(void) {
    if (g_dctx != NULL) {
        ZSTD_freeDCtx(g_dctx);
        g_dctx = NULL;
    }
}
