/*
 * Minimal no-op gxp_metrics_logger.so shim for headless-phone.
 *
 * Google's /vendor/lib64/libgxp.so dlopens gxp_metrics_logger.so on virtual
 * device creation; the stock Android implementation pulls in libbinder_ndk.so
 * and spins waiting for Android's Binder telemetry service on
 * /dev/binderfs/vndbinder. Exporting no-op CAPI stubs keeps GXP completely
 * Binder-free on headless Linux.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

static int g_dummy_logger_token = 1;

int GxpCapi_CreateMetricsLogger(void **out_logger) {
    if (out_logger) {
        *out_logger = (void *)&g_dummy_logger_token;
    }
    return 0;
}

int GxpCapi_ReleaseMetricsLogger(void *logger) {
    (void)logger;
    return 0;
}

int GxpCapi_LogPowerMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}

int GxpCapi_LogSystemErrorMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}

int GxpCapi_LogRuntimeVirtualDeviceMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}

int GxpCapi_LogRuntimeUserFunctionMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}

int GxpCapi_LogMcuCoreUsageMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}

int GxpCapi_LogMcuCoreCountersMetrics(void *logger, const void *metrics) {
    (void)logger;
    (void)metrics;
    return 0;
}
