/*
 * Standalone Linux shims for Pixel 6 / 6 Pro Broadcom BCM47765 GNSS daemons
 * (/vendor/bin/hw/lhd and /vendor/bin/hw/gpsd).
 *
 * Stubs out Android-only cellular RIL A-GPS (libsitril-gps), Android Sensor
 * Manager bridge (libsensorndkbridge), Android ServiceManager wait loops, and
 * PowerManager wakelocks so lhd + gpsd boot the BCM47765 dual-frequency L1+L5
 * GNSS ASIC directly on vanilla Debian arm64 Linux.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>

/* Android binder/wakelock stubs (prevent infinite servicemanager loops) */
void *AServiceManager_waitForService(const char *instance) { (void)instance; return NULL; }
void *AServiceManager_checkService(const char *instance) { (void)instance; return NULL; }
void *AServiceManager_getService(const char *instance) { (void)instance; return NULL; }
int AServiceManager_isDeclared(const char *instance) { (void)instance; return 0; }
int acquire_wake_lock(int lock, const char *id) { (void)lock; (void)id; return 0; }
int release_wake_lock(const char *id) { (void)id; return 0; }

/* Cellular RIL A-GPS stubs (libsitril-gps) */
int GpsOpen(void *cb) { (void)cb; return 0; }
int GpsClose(void) { return 0; }
int RegisterCallback(void *cb) { (void)cb; return 0; }
int RequestAGPS(int a, int b) { (void)a; (void)b; return 0; }
int GpsControlPlaneEnable(int en) { (void)en; return 0; }
int GpsGetLppReqServingCellInfo(void) { return 0; }
int GpsGetLppSuplEcidInfo(void) { return 0; }
int GpsGetRrlpSuplEcidInfo(void) { return 0; }
int GpsMoLocationReq(void *a) { (void)a; return 0; }
int GpsRetrieveLocInfo(void *a) { (void)a; return 0; }
int GpsSetFreqAiding(int a) { (void)a; return 0; }
int SetGpsLockMode(int a) { (void)a; return 0; }
int SetGpsSuplNiReady(void) { return 0; }
int GnssLppProfileSet(int a) { (void)a; return 0; }

/* Android SensorManager NDK bridge stubs (libsensorndkbridge) */
void *ASensorManager_getInstance(void) { return NULL; }
void *ASensorManager_getInstanceForPackage(const char *pkg) { (void)pkg; return NULL; }
