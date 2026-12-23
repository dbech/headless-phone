/*
 * Minimal no-op libmetrics_logger.so shim for headless-phone.
 *
 * Google's /vendor/lib64/libedgetpu_util.so dlopens libmetrics_logger.so
 * (which normally pulls in com.google.edgetpu_app_service-V3-ndk.so and
 * spins waiting for Android's Binder servicemanager). Exporting an 8-slot
 * table of no-op callbacks keeps DarwiNN telemetry completely Binder-free.
 *
 * License: AGPL-3.0-only
 */

#include <stdint.h>

typedef int (*metrics_fn_t)(void);

static int noop_0(void) { return 0; }
static int noop_1(void) { return 0; }
static int noop_2(void) { return 0; }
static int noop_3(void) { return 0; }
static int noop_4(void) { return 0; }
static int noop_5(void) { return 0; }
static int noop_6(void) { return 0; }
static int noop_7(void) { return 0; }
static int noop_8(void) { return 0; }
static int noop_9(void) { return 0; }
static int noop_10(void) { return 0; }
static int noop_11(void) { return 0; }
static int noop_12(void) { return 0; }
static int noop_13(void) { return 0; }
static int noop_14(void) { return 0; }
static int noop_15(void) { return 0; }

typedef struct {
    metrics_fn_t fns[16];
} darwinn_metrics_table_t;

static darwinn_metrics_table_t g_metrics_table = {
    {
        noop_0, noop_1, noop_2, noop_3, noop_4, noop_5, noop_6, noop_7,
        noop_8, noop_9, noop_10, noop_11, noop_12, noop_13, noop_14, noop_15,
    }
};

const void *GetDarwinnMetricsLoggerFunctions(void) {
    return (const void *)&g_metrics_table;
}
