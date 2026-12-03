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

typedef void (*metrics_fn_t)(void);

static void noop_0(void) {}
static void noop_1(void) {}
static void noop_2(void) {}
static void noop_3(void) {}
static void noop_4(void) {}
static void noop_5(void) {}
static void noop_6(void) {}
static void noop_7(void) {}

typedef struct {
    metrics_fn_t fns[8];
} darwinn_metrics_table_t;

static darwinn_metrics_table_t g_metrics_table = {
    { noop_0, noop_1, noop_2, noop_3, noop_4, noop_5, noop_6, noop_7 }
};

const void *GetDarwinnMetricsLoggerFunctions(void) {
    return (const void *)&g_metrics_table;
}
