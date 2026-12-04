/*
 * Freestanding Bionic shim for usf_spectral_api.so.
 *
 * The Pixel 6 / 6 Pro Google Camera HAL (liblyric_hwl.so) queries the AoC
 * spectral flicker sensor through usf_spectral_api.so during
 * CreateCameraProviderHwl(). On bare-metal Debian without Android's AoC
 * userspace daemon, the vendor implementation blocks indefinitely in an
 * inotify loop waiting for /dev/acd-usf. Returning -ENODEV lets Lyric
 * proceed cleanly without spectral flicker metadata.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

#define ENODEV 19

/* usf::UsfSpectralApi::Create(UsfSpectralApi**, UsfSpectralApiCallbackInterface*, UsfLogLevel) */
int _ZN3usf14UsfSpectralApi6CreateEPPS0_PNS_31UsfSpectralApiCallbackInterfaceENS_11UsfLogLevelE(
    void **out_api, void *callback, int log_level) {
    (void)callback;
    (void)log_level;
    if (out_api) {
        *out_api = NULL;
    }
    return -ENODEV;
}

/* usf::UsfSpectralApi::Destroy(UsfSpectralApi**) */
int _ZN3usf14UsfSpectralApi7DestroyEPPS0_(void **api_ptr) {
    if (api_ptr) {
        *api_ptr = NULL;
    }
    return 0;
}
