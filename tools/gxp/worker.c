/*
 * Pure-bionic ARM64 Google GXP (Aurora DSP) worker for Pixel Tensor SoCs.
 *
 * Loads Android's read-only /vendor/lib64/libgxp.so at runtime via bionic
 * linker64 + dlopen/dlsym (zero Android init, zero Binder, zero proprietary
 * redistribution) and exercises the pure-C GxpCapi_* interface against /dev/gxp.
 *
 * Environment overrides:
 *   HEADLESS_GXP_LIB  Explicit libgxp.so path (default: /vendor/lib64/libgxp.so).
 *
 * Usage:
 *   headless-gxp-worker info
 *   headless-gxp-worker probe [power_state] [hold_ms]
 *
 * License: AGPL-3.0-only
 */

#include "../_bionic_common.h"

#define DEFAULT_GXP_LIB "/vendor/lib64/libgxp.so"
#define MAX_HOLD_MS 5000L

static void sleep_ms(long ms) {
    if (ms <= 0) return;
    struct bionic_timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (ms % 1000) * 1000000L;
    nanosleep(&ts, NULL);
}

static int read_sysfs_str(const char *path, char *buf, size_t cap) {
    if (!path || !buf || cap < 2) return -1;
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    long n = read(fd, buf, cap - 1);
    close(fd);
    if (n <= 0) {
        buf[0] = '\0';
        return -1;
    }
    buf[n] = '\0';
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r' || buf[n - 1] == ' ' || buf[n - 1] == '\t')) {
        buf[--n] = '\0';
    }
    return (int)n;
}

static const char *device_family_name(uint32_t family) {
    switch (family) {
        case 0: return "unknown";
        case 1: return "amalthea";
        case 2: return "callisto";
        case 3: return "ganymede";
        default: return "other";
    }
}

/* GxpCapi pure-C dynamic bindings */
struct gxp_api {
    void *dl_handle;
    const char *lib_path;
    void (*GetVersion)(uint32_t *major, uint32_t *minor);
    uint32_t (*GetHostBufferAlignment)(void);
    int (*CreateRuntime)(void **out_rt);
    int (*ReleaseRuntime)(void *rt);
    int (*CreateDeviceCapabilities)(void **out_caps);
    int (*QueryDeviceCapabilities)(void *rt, void *caps);
    int (*ReleaseDeviceCapabilities)(void *caps);
    uint32_t (*Caps_GetDeviceFamily)(void *caps);
    uint32_t (*Caps_GetMaxCoreCount)(void *caps);
    uint32_t (*Caps_GetMaxVirtualDeviceCount)(void *caps);
    uint32_t (*Caps_GetMaxConcurrentVirtualDeviceCount)(void *caps);
    uint32_t (*Caps_GetBufferCoherencySupport)(void *caps);
    uint32_t (*Caps_GetVirtualizationSupport)(void *caps);
    uint32_t (*Caps_GetFenceSupport)(void *caps);
    void (*Caps_GetKernelVersion)(void *caps, uint32_t *major, uint32_t *minor);
    int (*CreateDeviceSpec)(void **out_spec);
    int (*QueryDeviceSpec)(void *rt, void *spec);
    int (*ReleaseDeviceSpec)(void *spec);
    uint32_t (*Spec_GetCoreCount)(void *spec);
    uint32_t (*Spec_GetThreadsPerCore)(void *spec);
    uint32_t (*Spec_GetTcmMemoryKBPerCore)(void *spec);
    uint32_t (*Spec_GetPrivateMemoryKBPerCore)(void *spec);
    uint32_t (*Spec_GetSharedMemoryKBPerCore)(void *spec);
    uint32_t (*Spec_GetCacheableSharedMemoryKBAllCores)(void *spec);
    uint32_t (*Spec_GetStackSize)(void *spec);
    uint32_t (*Spec_GetStackLocation)(void *spec);
    uint32_t (*Spec_GetMaxMemoryAllocationBlocks)(void *spec);
    uint32_t (*Spec_GetDeviceFamily)(void *spec);
    uint32_t (*Spec_GetMaxVirtualDeviceCount)(void *spec);
    uint32_t (*Spec_GetMaxConcurrentVirtualDeviceCount)(void *spec);
    uint32_t (*Spec_GetBufferCoherencySupport)(void *spec);
    uint32_t (*Spec_GetVirtualizationSupport)(void *spec);
    void (*Spec_SetShared)(void *spec, uint32_t shared);
    int (*SetSharedVirtualDeviceSpec)(void *rt, void *spec);
    int (*CreateDevice)(void *rt, void *spec, void **out_dev);
    int (*CreateSharedVirtualDevice)(void *rt, void **out_dev);
    int (*ReleaseDevice)(void *dev);
    uint32_t (*Device_Valid)(void *dev);
    uint32_t (*Device_IsTachyonDevice)(void *dev);
    uint32_t (*Device_IsErrorRecoverySupported)(void *dev);
    int (*CreateWakelockDescriptor)(void **out_wl);
    int (*ReleaseWakelockDescriptor)(void *wl);
    void (*Wakelock_SetDevicePowerState)(void *wl, uint32_t state);
    uint32_t (*Wakelock_GetDevicePowerState)(void *wl);
    uint32_t (*Wakelock_GetMemoryPowerState)(void *wl);
    int (*AcquireWakelock)(void *dev, void *wl);
    int (*ReleaseWakelock)(void *dev, void *wl);
};

#define LOAD_SYM_REQ(api, field, sym) do { \
    *(void **)(&(api)->field) = dlsym((api)->dl_handle, (sym)); \
    if (!(api)->field) { \
        fprintf(stderr, "headless-gxp-worker: missing symbol %s in %s\n", (sym), (api)->lib_path); \
        return -1; \
    } \
} while (0)

#define LOAD_SYM_OPT(api, field, sym) do { \
    *(void **)(&(api)->field) = dlsym((api)->dl_handle, (sym)); \
} while (0)

static int load_gxp(struct gxp_api *api) {
    const char *env_lib = getenv("HEADLESS_GXP_LIB");
    const char *path = (env_lib && env_lib[0] != '\0') ? env_lib : DEFAULT_GXP_LIB;
    void *h = dlopen(path, RTLD_NOW);
    if (!h) {
        const char *err = dlerror();
        fprintf(stderr, "headless-gxp-worker: dlopen(%s) failed: %s\n", path, err ? err : "unknown error");
        return -1;
    }
    api->dl_handle = h;
    api->lib_path = path;

    LOAD_SYM_REQ(api, CreateRuntime, "GxpCapi_CreateRuntime");
    LOAD_SYM_REQ(api, ReleaseRuntime, "GxpCapi_ReleaseRuntime");
    LOAD_SYM_REQ(api, CreateDeviceCapabilities, "GxpCapi_CreateDeviceCapabilities");
    LOAD_SYM_REQ(api, QueryDeviceCapabilities, "GxpCapi_QueryDeviceCapabilities");
    LOAD_SYM_REQ(api, ReleaseDeviceCapabilities, "GxpCapi_ReleaseDeviceCapabilities");
    LOAD_SYM_REQ(api, Caps_GetDeviceFamily, "GxpCapi_DeviceCapabilities_GetDeviceFamily");
    LOAD_SYM_REQ(api, Caps_GetMaxCoreCount, "GxpCapi_DeviceCapabilities_GetMaxCoreCount");
    LOAD_SYM_REQ(api, Caps_GetMaxVirtualDeviceCount, "GxpCapi_DeviceCapabilities_GetMaxVirtualDeviceCount");
    LOAD_SYM_REQ(api, Caps_GetMaxConcurrentVirtualDeviceCount, "GxpCapi_DeviceCapabilities_GetMaxConcurrentVirtualDeviceCount");
    LOAD_SYM_REQ(api, Caps_GetBufferCoherencySupport, "GxpCapi_DeviceCapabilities_GetBufferCoherencySupport");
    LOAD_SYM_REQ(api, Caps_GetVirtualizationSupport, "GxpCapi_DeviceCapabilities_GetVirtualizationSupport");
    LOAD_SYM_REQ(api, Caps_GetFenceSupport, "GxpCapi_DeviceCapabilities_GetFenceSupport");
    LOAD_SYM_REQ(api, Caps_GetKernelVersion, "GxpCapi_DeviceCapabilities_GetKernelVersion");

    LOAD_SYM_REQ(api, CreateDeviceSpec, "GxpCapi_CreateDeviceSpec");
    LOAD_SYM_REQ(api, QueryDeviceSpec, "GxpCapi_QueryDeviceSpec");
    LOAD_SYM_REQ(api, ReleaseDeviceSpec, "GxpCapi_ReleaseDeviceSpec");
    LOAD_SYM_REQ(api, Spec_GetCoreCount, "GxpCapi_DeviceSpec_GetCoreCount");
    LOAD_SYM_REQ(api, Spec_GetThreadsPerCore, "GxpCapi_DeviceSpec_GetThreadsPerCore");
    LOAD_SYM_REQ(api, Spec_GetTcmMemoryKBPerCore, "GxpCapi_DeviceSpec_GetTcmMemoryKBPerCore");
    LOAD_SYM_REQ(api, Spec_GetPrivateMemoryKBPerCore, "GxpCapi_DeviceSpec_GetPrivateMemoryKBPerCore");
    LOAD_SYM_REQ(api, Spec_GetSharedMemoryKBPerCore, "GxpCapi_DeviceSpec_GetSharedMemoryKBPerCore");
    LOAD_SYM_REQ(api, Spec_GetCacheableSharedMemoryKBAllCores, "GxpCapi_DeviceSpec_GetCacheableSharedMemoryKBAllCores");
    LOAD_SYM_REQ(api, Spec_GetStackSize, "GxpCapi_DeviceSpec_GetStackSize");
    LOAD_SYM_REQ(api, Spec_GetStackLocation, "GxpCapi_DeviceSpec_GetStackLocation");
    LOAD_SYM_REQ(api, Spec_GetMaxMemoryAllocationBlocks, "GxpCapi_DeviceSpec_GetMaxMemoryAllocationBlocks");
    LOAD_SYM_REQ(api, Spec_GetDeviceFamily, "GxpCapi_DeviceSpec_GetDeviceFamily");
    LOAD_SYM_REQ(api, Spec_GetMaxVirtualDeviceCount, "GxpCapi_DeviceSpec_GetMaxVirtualDeviceCount");
    LOAD_SYM_REQ(api, Spec_GetMaxConcurrentVirtualDeviceCount, "GxpCapi_DeviceSpec_GetMaxConcurrentVirtualDeviceCount");
    LOAD_SYM_REQ(api, Spec_GetBufferCoherencySupport, "GxpCapi_DeviceSpec_GetBufferCoherencySupport");
    LOAD_SYM_REQ(api, Spec_GetVirtualizationSupport, "GxpCapi_DeviceSpec_GetVirtualizationSupport");

    LOAD_SYM_OPT(api, GetVersion, "GxpCapi_GetVersion");
    LOAD_SYM_OPT(api, GetHostBufferAlignment, "GxpCapi_GetHostBufferAlignment");
    LOAD_SYM_OPT(api, Spec_SetShared, "GxpCapi_DeviceSpec_SetShared");
    LOAD_SYM_OPT(api, SetSharedVirtualDeviceSpec, "GxpCapi_SetSharedVirtualDeviceSpec");
    LOAD_SYM_OPT(api, CreateDevice, "GxpCapi_CreateDevice");
    LOAD_SYM_OPT(api, CreateSharedVirtualDevice, "GxpCapi_CreateSharedVirtualDevice");
    LOAD_SYM_OPT(api, ReleaseDevice, "GxpCapi_ReleaseDevice");
    LOAD_SYM_OPT(api, Device_Valid, "GxpCapi_Device_Valid");
    LOAD_SYM_OPT(api, Device_IsTachyonDevice, "GxpCapi_Device_IsTachyonDevice");
    LOAD_SYM_OPT(api, Device_IsErrorRecoverySupported, "GxpCapi_Device_IsErrorRecoverySupported");
    LOAD_SYM_OPT(api, CreateWakelockDescriptor, "GxpCapi_CreateWakelockDescriptor");
    LOAD_SYM_OPT(api, ReleaseWakelockDescriptor, "GxpCapi_ReleaseWakelockDescriptor");
    LOAD_SYM_OPT(api, Wakelock_SetDevicePowerState, "GxpCapi_Wakelock_SetDevicePowerState");
    LOAD_SYM_OPT(api, Wakelock_GetDevicePowerState, "GxpCapi_Wakelock_GetDevicePowerState");
    LOAD_SYM_OPT(api, Wakelock_GetMemoryPowerState, "GxpCapi_Wakelock_GetMemoryPowerState");
    LOAD_SYM_OPT(api, AcquireWakelock, "GxpCapi_AcquireWakelock");
    LOAD_SYM_OPT(api, ReleaseWakelock, "GxpCapi_ReleaseWakelock");
    return 0;
}

static int cmd_info(struct gxp_api *api, int proto_fd) {
    uint32_t capi_maj = 0, capi_min = 0;
    if (api->GetVersion) {
        api->GetVersion(&capi_maj, &capi_min);
    }
    uint32_t host_align = api->GetHostBufferAlignment ? api->GetHostBufferAlignment() : 0;

    void *rt = NULL;
    void *caps = NULL;
    void *spec = NULL;
    int rc = 1;

    int err = api->CreateRuntime(&rt);
    if (err != 0 || !rt) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateRuntime failed (rc=%d)\n", err);
        goto cleanup;
    }

    err = api->CreateDeviceCapabilities(&caps);
    if (err != 0 || !caps) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateDeviceCapabilities failed (rc=%d)\n", err);
        goto cleanup;
    }
    err = api->QueryDeviceCapabilities(rt, caps);
    if (err != 0) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_QueryDeviceCapabilities failed (rc=%d)\n", err);
        goto cleanup;
    }

    uint32_t fam = api->Caps_GetDeviceFamily(caps);
    uint32_t max_cores = api->Caps_GetMaxCoreCount(caps);
    uint32_t max_vd = api->Caps_GetMaxVirtualDeviceCount(caps);
    uint32_t max_conc_vd = api->Caps_GetMaxConcurrentVirtualDeviceCount(caps);
    uint32_t coherency = api->Caps_GetBufferCoherencySupport(caps);
    uint32_t virt = api->Caps_GetVirtualizationSupport(caps);
    uint32_t fence = api->Caps_GetFenceSupport(caps);
    uint32_t kern_maj = 0, kern_min = 0;
    api->Caps_GetKernelVersion(caps, &kern_maj, &kern_min);

    err = api->CreateDeviceSpec(&spec);
    if (err != 0 || !spec) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateDeviceSpec failed (rc=%d)\n", err);
        goto cleanup;
    }
    err = api->QueryDeviceSpec(rt, spec);
    if (err != 0) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_QueryDeviceSpec failed (rc=%d)\n", err);
        goto cleanup;
    }

    uint32_t spec_cores = api->Spec_GetCoreCount(spec);
    uint32_t threads_per_core = api->Spec_GetThreadsPerCore(spec);
    uint32_t tcm_kb = api->Spec_GetTcmMemoryKBPerCore(spec);
    uint32_t priv_kb = api->Spec_GetPrivateMemoryKBPerCore(spec);
    uint32_t shared_kb = api->Spec_GetSharedMemoryKBPerCore(spec);
    uint32_t cacheable_shared_kb = api->Spec_GetCacheableSharedMemoryKBAllCores(spec);
    uint32_t stack_size = api->Spec_GetStackSize(spec);
    uint32_t stack_loc = api->Spec_GetStackLocation(spec);
    uint32_t max_mem_blocks = api->Spec_GetMaxMemoryAllocationBlocks(spec);
    uint32_t spec_fam = api->Spec_GetDeviceFamily(spec);
    uint32_t spec_max_vd = api->Spec_GetMaxVirtualDeviceCount(spec);
    uint32_t spec_max_conc_vd = api->Spec_GetMaxConcurrentVirtualDeviceCount(spec);
    uint32_t spec_coherency = api->Spec_GetBufferCoherencySupport(spec);
    uint32_t spec_virt = api->Spec_GetVirtualizationSupport(spec);

    if (dprintf(proto_fd, "{\"gxp_lib\": ") < 0 ||
        bionic_write_json_escaped(proto_fd, api->lib_path) != 0 ||
        dprintf(proto_fd,
                ", \"capi_version\": \"%u.%u\""
                ", \"kernel_version\": \"%u.%u\""
                ", \"device_family_id\": %u"
                ", \"device_family\": ",
                capi_maj, capi_min, kern_maj, kern_min, fam) < 0 ||
        bionic_write_json_escaped(proto_fd, device_family_name(fam)) != 0 ||
        dprintf(proto_fd,
                ", \"max_core_count\": %u"
                ", \"max_virtual_device_count\": %u"
                ", \"max_concurrent_virtual_device_count\": %u"
                ", \"buffer_coherency_support\": %s"
                ", \"virtualization_support\": %s"
                ", \"fence_support\": %s"
                ", \"host_buffer_alignment\": %u"
                ", \"device_spec\": {\"device_family_id\": %u"
                ", \"device_family\": ",
                max_cores, max_vd, max_conc_vd,
                coherency ? "true" : "false",
                virt ? "true" : "false",
                fence ? "true" : "false",
                host_align, spec_fam) < 0 ||
        bionic_write_json_escaped(proto_fd, device_family_name(spec_fam)) != 0 ||
        dprintf(proto_fd,
                ", \"core_count\": %u"
                ", \"threads_per_core\": %u"
                ", \"tcm_kb_per_core\": %u"
                ", \"private_memory_kb_per_core\": %u"
                ", \"shared_memory_kb_per_core\": %u"
                ", \"cacheable_shared_memory_kb_all_cores\": %u"
                ", \"stack_size_kb\": %u"
                ", \"stack_location\": %u"
                ", \"max_memory_allocation_blocks\": %u"
                ", \"max_virtual_device_count\": %u"
                ", \"max_concurrent_virtual_device_count\": %u"
                ", \"buffer_coherency_support\": %s"
                ", \"virtualization_support\": %s}}\n",
                spec_cores, threads_per_core, tcm_kb, priv_kb, shared_kb,
                cacheable_shared_kb, stack_size, stack_loc, max_mem_blocks,
                spec_max_vd, spec_max_conc_vd,
                spec_coherency ? "true" : "false",
                spec_virt ? "true" : "false") < 0) {
        goto cleanup;
    }
    rc = 0;

cleanup:
    if (spec) api->ReleaseDeviceSpec(spec);
    if (caps) api->ReleaseDeviceCapabilities(caps);
    if (rt) api->ReleaseRuntime(rt);
    return rc;
}

static int cmd_probe(struct gxp_api *api, int proto_fd, long power_state, long hold_ms) {
    if (!api->CreateDevice || !api->ReleaseDevice ||
        !api->CreateWakelockDescriptor || !api->ReleaseWakelockDescriptor ||
        !api->AcquireWakelock || !api->ReleaseWakelock) {
        fprintf(stderr, "headless-gxp-worker: missing device/wakelock CAPI symbols\n");
        return 1;
    }

    const char *sysfs_fw = getenv("HEADLESS_GXP_SYSFS_FW");
    const char *sysfs_pwr = getenv("HEADLESS_GXP_SYSFS_PWR");
    const char *sysfs_freq = getenv("HEADLESS_GXP_SYSFS_FREQ");

    void *rt = NULL;
    void *spec = NULL;
    void *dev = NULL;
    void *wl = NULL;
    int wl_held = 0;
    int rc = 1;
    double t0 = bionic_now_ms();

    char fw_active[256];
    char pwr_active[64];
    char freq_active[64];
    fw_active[0] = '\0';
    pwr_active[0] = '\0';
    freq_active[0] = '\0';

    int err = api->CreateRuntime(&rt);
    if (err != 0 || !rt) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateRuntime failed (rc=%d)\n", err);
        goto cleanup;
    }

    err = api->CreateDeviceSpec(&spec);
    if (err != 0 || !spec) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateDeviceSpec failed (rc=%d)\n", err);
        goto cleanup;
    }
    err = api->QueryDeviceSpec(rt, spec);
    if (err != 0) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_QueryDeviceSpec failed (rc=%d)\n", err);
        goto cleanup;
    }

    const char *dev_mode = "shared_virtual_device";
    if (api->SetSharedVirtualDeviceSpec && api->CreateSharedVirtualDevice) {
        if (api->Spec_SetShared) {
            api->Spec_SetShared(spec, 1);
        }
        int set_err = api->SetSharedVirtualDeviceSpec(rt, spec);
        if (set_err == 0) {
            err = api->CreateSharedVirtualDevice(rt, &dev);
        } else {
            err = set_err;
        }
    } else {
        err = -1;
    }

    if (err != 0 || !dev) {
        dev_mode = "virtual_device";
        if (api->Spec_SetShared) {
            api->Spec_SetShared(spec, 0);
        }
        err = api->CreateDevice(rt, spec, &dev);
    }
    if (err != 0 || !dev) {
        fprintf(stderr, "headless-gxp-worker: failed to create GXP virtual device (rc=%d)\n", err);
        goto cleanup;
    }

    uint32_t dev_valid = api->Device_Valid ? api->Device_Valid(dev) : 1;
    uint32_t is_tachyon = api->Device_IsTachyonDevice ? api->Device_IsTachyonDevice(dev) : 0;
    uint32_t err_recovery = api->Device_IsErrorRecoverySupported ? api->Device_IsErrorRecoverySupported(dev) : 0;

    err = api->CreateWakelockDescriptor(&wl);
    if (err != 0 || !wl) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_CreateWakelockDescriptor failed (rc=%d)\n", err);
        goto cleanup;
    }
    if (api->Wakelock_SetDevicePowerState) {
        api->Wakelock_SetDevicePowerState(wl, (uint32_t)power_state);
    }
    uint32_t req_dev_pwr = api->Wakelock_GetDevicePowerState ? api->Wakelock_GetDevicePowerState(wl) : (uint32_t)power_state;
    uint32_t req_mem_pwr = api->Wakelock_GetMemoryPowerState ? api->Wakelock_GetMemoryPowerState(wl) : 0;

    double t_wl0 = bionic_now_ms();
    err = api->AcquireWakelock(dev, wl);
    double acquire_ms = bionic_now_ms() - t_wl0;
    if (err != 0) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_AcquireWakelock failed (rc=%d)\n", err);
        goto cleanup;
    }
    wl_held = 1;

    if (hold_ms > 0) {
        sleep_ms(hold_ms);
    }

    if (sysfs_fw && sysfs_fw[0]) {
        read_sysfs_str(sysfs_fw, fw_active, sizeof(fw_active));
    }
    if (sysfs_pwr && sysfs_pwr[0]) {
        read_sysfs_str(sysfs_pwr, pwr_active, sizeof(pwr_active));
    }
    if (sysfs_freq && sysfs_freq[0]) {
        read_sysfs_str(sysfs_freq, freq_active, sizeof(freq_active));
    }

    double t_rel0 = bionic_now_ms();
    err = api->ReleaseWakelock(dev, wl);
    double release_ms = bionic_now_ms() - t_rel0;
    wl_held = 0;
    if (err != 0) {
        fprintf(stderr, "headless-gxp-worker: GxpCapi_ReleaseWakelock failed (rc=%d)\n", err);
        goto cleanup;
    }

    /* Release device and runtime before emitting JSON so kernel can suspend cleanly */
    api->ReleaseWakelockDescriptor(wl);
    wl = NULL;
    api->ReleaseDevice(dev);
    dev = NULL;
    api->ReleaseDeviceSpec(spec);
    spec = NULL;
    api->ReleaseRuntime(rt);
    rt = NULL;

    double total_ms = bionic_now_ms() - t0;

    if (dprintf(proto_fd, "{\"status\": \"ok\", \"device_mode\": ") < 0 ||
        bionic_write_json_escaped(proto_fd, dev_mode) != 0 ||
        dprintf(proto_fd,
                ", \"device_valid\": %s"
                ", \"is_tachyon_device\": %s"
                ", \"error_recovery_supported\": %s"
                ", \"requested_power_state\": %u"
                ", \"requested_memory_power_state\": %u"
                ", \"wakelock_acquired\": true"
                ", \"wakelock_released\": true"
                ", \"wakelock_acquire_ms\": %.3f"
                ", \"wakelock_release_ms\": %.3f"
                ", \"total_elapsed_ms\": %.3f"
                ", \"active_firmware_version\": ",
                dev_valid ? "true" : "false",
                is_tachyon ? "true" : "false",
                err_recovery ? "true" : "false",
                req_dev_pwr, req_mem_pwr, acquire_ms, release_ms, total_ms) < 0 ||
        (fw_active[0] ? bionic_write_json_escaped(proto_fd, fw_active)
                      : bionic_write_exact(proto_fd, "null", 4)) != 0 ||
        dprintf(proto_fd, ", \"active_runtime_status\": ") < 0 ||
        (pwr_active[0] ? bionic_write_json_escaped(proto_fd, pwr_active)
                       : bionic_write_exact(proto_fd, "null", 4)) != 0 ||
        dprintf(proto_fd, ", \"active_cur_freq_raw\": ") < 0 ||
        (freq_active[0] ? bionic_write_json_escaped(proto_fd, freq_active)
                        : bionic_write_exact(proto_fd, "null", 4)) != 0 ||
        bionic_write_exact(proto_fd, "}\n", 2) != 0) {
        goto cleanup;
    }
    rc = 0;

cleanup:
    if (wl_held && dev && wl) api->ReleaseWakelock(dev, wl);
    if (wl) api->ReleaseWakelockDescriptor(wl);
    if (dev) api->ReleaseDevice(dev);
    if (spec) api->ReleaseDeviceSpec(spec);
    if (rt) api->ReleaseRuntime(rt);
    return rc;
}

int main(int argc, char **argv, char **envp) {
    (void)envp;
    (void)bionic_ignore_sigpipe();
    int proto_fd = bionic_open_proto_fd("headless-gxp-worker");
    if (proto_fd < 0) {
        return 1;
    }
    if (argc < 2) {
        fprintf(stderr, "usage: headless-gxp-worker <info|probe [power_state] [hold_ms]>\n");
        close(proto_fd);
        return 2;
    }
    struct gxp_api api;
    memset(&api, 0, sizeof(api));
    if (load_gxp(&api) != 0) {
        close(proto_fd);
        return 1;
    }

    int rc = 2;
    if (strcmp(argv[1], "info") == 0) {
        rc = cmd_info(&api, proto_fd);
    } else if (strcmp(argv[1], "probe") == 0) {
        long power_state = 1; /* READY */
        long hold_ms = 50;
        if (argc >= 3 && bionic_parse_bounded_long(argv[2], 0, 32, &power_state) != 0) {
            fprintf(stderr, "headless-gxp-worker: power_state must be 0..32\n");
            rc = 2;
        } else if (argc >= 4 && bionic_parse_bounded_long(argv[3], 0, MAX_HOLD_MS, &hold_ms) != 0) {
            fprintf(stderr, "headless-gxp-worker: hold_ms must be 0..%ld\n", MAX_HOLD_MS);
            rc = 2;
        } else {
            rc = cmd_probe(&api, proto_fd, power_state, hold_ms);
        }
    } else {
        fprintf(stderr, "headless-gxp-worker: unknown command '%s'\n", argv[1]);
        rc = 2;
    }

    if (api.dl_handle) {
        dlclose(api.dl_handle);
    }
    close(proto_fd);
    return rc;
}

BIONIC_DEFINE_CRT_START();
