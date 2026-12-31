/*
 * Minimal no-op libmetrics_logger.so shim for headless-phone.
 *
 * Google's /vendor/lib64/libedgetpu_util.so dlopens libmetrics_logger.so
 * (which normally pulls in com.google.edgetpu_app_service-V3-ndk.so and
 * spins waiting for Android's Binder servicemanager). Exporting a 16-slot
 * table of no-op callbacks keeps DarwiNN telemetry completely Binder-free.
 *
 * License: AGPL-3.0-only
 */

typedef int (*metrics_fn_t)(void);

static int noop(void) { return 0; }

typedef struct {
    metrics_fn_t fns[16];
} darwinn_metrics_table_t;

static darwinn_metrics_table_t g_metrics_table = {
    {
        noop, noop, noop, noop, noop, noop, noop, noop,
        noop, noop, noop, noop, noop, noop, noop, noop,
    }
};

const void *GetDarwinnMetricsLoggerFunctions(void) {
    return (const void *)&g_metrics_table;
}
