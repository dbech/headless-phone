/*
 * Pure-bionic ARM64 OpenCL compute worker for Pixel GPUs:
 *   - Pixel 6 / 6 Pro (GS101): ARM Mali-G78 MP20 (/dev/mali0, libOpenCL.so + libGLES_mali.so)
 *   - Pixel 10 Pro Fold (rango / Tensor G5): PowerVR DXT (/dev/dri/renderD*,
 *     libOpenCL.so / libPVROCL.so / libOpenCL-pixel.so)
 *
 * Drives the phone's GPU directly on vanilla Debian arm64 Linux via Android's
 * read-only /vendor/lib64 OpenCL library and read-only bionic runtime extracted
 * from `super` — zero Android init, zero Binder, zero proprietary binary
 * redistribution.
 *
 * Environment overrides:
 *   HEADLESS_GPU_OPENCL_LIB  Explicit OpenCL library path to try first
 *                            (default fallback order: /vendor/lib64/libOpenCL.so,
 *                            /vendor/lib64/libPVROCL.so, /vendor/lib64/libOpenCL-pixel.so).
 *
 * Usage:
 *   headless-gpu-worker info
 *   headless-gpu-worker bench [elements] [iters]
 *   headless-gpu-worker run <kernel.cl> <kernel_name> <global_size> <in_f32_path|-> <out_f32_path>
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

extern void __libc_init(void *raw_args, void (*onexit)(void),
                        int (*slingshot)(int, char **, char **), void *structors);
extern void *dlopen(const char *filename, int flag);
extern void *dlsym(void *handle, const char *symbol);
extern int dlclose(void *handle);
extern const char *dlerror(void);
extern int open(const char *pathname, int flags, ...);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern long lseek(int fd, long offset, int whence);
extern int close(int fd);
extern int printf(const char *fmt, ...);
extern int fprintf(void *stream, const char *fmt, ...);
extern int fflush(void *stream);
extern void *malloc(size_t size);
extern void free(void *ptr);
extern void *memset(void *s, int c, size_t n);
extern int strcmp(const char *s1, const char *s2);
extern unsigned long strlen(const char *s);
extern long strtol(const char *nptr, char **endptr, int base);
extern char *getenv(const char *name);
extern int *__errno(void);
extern int clock_gettime(int clk_id, void *tp);
extern void *stdout;
extern void *stderr;

/* Bounded limits preventing size_t multiplication wrap and signed int kernel overflow */
#define MAX_GPU_ELEMENTS 67108864UL /* 64M floats = 256 MiB per buffer */
#define MAX_BENCH_ITERS  10000L

struct timespec_b {
    long tv_sec;
    long tv_nsec;
};

static double now_ms(void) {
    struct timespec_b ts;
    clock_gettime(1 /* CLOCK_MONOTONIC */, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static int parse_bounded_long(const char *s, long min_v, long max_v, long *out) {
    if (!s || s[0] == '\0') return -1;
    *__errno() = 0;
    char *end = NULL;
    long v = strtol(s, &end, 10);
    if (*__errno() != 0 || end == s || *end != '\0') return -1;
    if (v < min_v || v > max_v) return -1;
    *out = v;
    return 0;
}

/* Standard Khronos OpenCL 1.2/2.0/3.0 C ABI constants & types */
typedef int32_t cl_int;
typedef uint32_t cl_uint;
typedef uint64_t cl_ulong;
typedef void *cl_platform_id;
typedef void *cl_device_id;
typedef void *cl_context;
typedef void *cl_command_queue;
typedef void *cl_mem;
typedef void *cl_program;
typedef void *cl_kernel;

#define CL_SUCCESS                     0
#define CL_DEVICE_TYPE_GPU             (1ULL << 2)
#define CL_PLATFORM_PROFILE            0x0900
#define CL_PLATFORM_VERSION            0x0901
#define CL_PLATFORM_NAME               0x0902
#define CL_PLATFORM_VENDOR             0x0903
#define CL_DEVICE_MAX_COMPUTE_UNITS    0x1002
#define CL_DEVICE_MAX_WORK_GROUP_SIZE  0x1004
#define CL_DEVICE_MAX_CLOCK_FREQUENCY  0x100C
#define CL_DEVICE_GLOBAL_MEM_SIZE      0x101F
#define CL_DEVICE_LOCAL_MEM_SIZE       0x1023
#define CL_DEVICE_NAME                 0x102B
#define CL_DEVICE_VENDOR               0x102C
#define CL_DRIVER_VERSION              0x102D
#define CL_DEVICE_VERSION              0x102F
#define CL_DEVICE_OPENCL_C_VERSION     0x103D
#define CL_MEM_WRITE_ONLY              (1ULL << 1)
#define CL_MEM_READ_ONLY               (1ULL << 2)
#define CL_MEM_COPY_HOST_PTR           (1ULL << 5)
#define CL_PROGRAM_BUILD_LOG           0x1183

struct cl_api {
    const char *lib_path;
    cl_int (*GetPlatformIDs)(cl_uint, cl_platform_id *, cl_uint *);
    cl_int (*GetPlatformInfo)(cl_platform_id, cl_uint, size_t, void *, size_t *);
    cl_int (*GetDeviceIDs)(cl_platform_id, cl_ulong, cl_uint, cl_device_id *, cl_uint *);
    cl_int (*GetDeviceInfo)(cl_device_id, cl_uint, size_t, void *, size_t *);
    cl_context (*CreateContext)(const void *, cl_uint, const cl_device_id *, void *, void *, cl_int *);
    cl_command_queue (*CreateCommandQueue)(cl_context, cl_device_id, cl_ulong, cl_int *);
    cl_mem (*CreateBuffer)(cl_context, cl_ulong, size_t, void *, cl_int *);
    cl_program (*CreateProgramWithSource)(cl_context, cl_uint, const char **, const size_t *, cl_int *);
    cl_int (*BuildProgram)(cl_program, cl_uint, const cl_device_id *, const char *, void *, void *);
    cl_int (*GetProgramBuildInfo)(cl_program, cl_device_id, cl_uint, size_t, void *, size_t *);
    cl_kernel (*CreateKernel)(cl_program, const char *, cl_int *);
    cl_int (*SetKernelArg)(cl_kernel, cl_uint, size_t, const void *);
    cl_int (*EnqueueNDRangeKernel)(cl_command_queue, cl_kernel, cl_uint, const size_t *,
                                   const size_t *, const size_t *, cl_uint, const void *, void *);
    cl_int (*EnqueueReadBuffer)(cl_command_queue, cl_mem, cl_uint, size_t, size_t, void *,
                                cl_uint, const void *, void *);
    cl_int (*Finish)(cl_command_queue);
    cl_int (*ReleaseKernel)(cl_kernel);
    cl_int (*ReleaseProgram)(cl_program);
    cl_int (*ReleaseMemObject)(cl_mem);
    cl_int (*ReleaseCommandQueue)(cl_command_queue);
    cl_int (*ReleaseContext)(cl_context);
};

static void copy_cstr(char *dst, size_t cap, const char *src) {
    if (!dst || cap == 0) return;
    size_t i = 0;
    if (src) {
        for (; i + 1 < cap && src[i] != '\0'; i++) {
            dst[i] = src[i];
        }
    }
    dst[i] = '\0';
}

static int load_cl_symbols(void *lib, struct cl_api *cl, const char **missing_sym) {
#define LOAD_SYM(field, name) do { \
        cl->field = dlsym(lib, name); \
        if (!cl->field) { \
            if (missing_sym) *missing_sym = name; \
            return -1; \
        } \
    } while (0)
    LOAD_SYM(GetPlatformIDs, "clGetPlatformIDs");
    LOAD_SYM(GetPlatformInfo, "clGetPlatformInfo");
    LOAD_SYM(GetDeviceIDs, "clGetDeviceIDs");
    LOAD_SYM(GetDeviceInfo, "clGetDeviceInfo");
    LOAD_SYM(CreateContext, "clCreateContext");
    LOAD_SYM(CreateCommandQueue, "clCreateCommandQueue");
    LOAD_SYM(CreateBuffer, "clCreateBuffer");
    LOAD_SYM(CreateProgramWithSource, "clCreateProgramWithSource");
    LOAD_SYM(BuildProgram, "clBuildProgram");
    LOAD_SYM(GetProgramBuildInfo, "clGetProgramBuildInfo");
    LOAD_SYM(CreateKernel, "clCreateKernel");
    LOAD_SYM(SetKernelArg, "clSetKernelArg");
    LOAD_SYM(EnqueueNDRangeKernel, "clEnqueueNDRangeKernel");
    LOAD_SYM(EnqueueReadBuffer, "clEnqueueReadBuffer");
    LOAD_SYM(Finish, "clFinish");
    LOAD_SYM(ReleaseKernel, "clReleaseKernel");
    LOAD_SYM(ReleaseProgram, "clReleaseProgram");
    LOAD_SYM(ReleaseMemObject, "clReleaseMemObject");
    LOAD_SYM(ReleaseCommandQueue, "clReleaseCommandQueue");
    LOAD_SYM(ReleaseContext, "clReleaseContext");
#undef LOAD_SYM
    return 0;
}

static int load_cl(struct cl_api *cl) {
    static const char *const default_libs[] = {
        "/vendor/lib64/libOpenCL.so",
        "/vendor/lib64/libPVROCL.so",
        "/vendor/lib64/libOpenCL-pixel.so",
    };
    const char *candidates[4];
    char errs[4][256];
    size_t n_cand = 0;

    const char *env_lib = getenv("HEADLESS_GPU_OPENCL_LIB");
    if (env_lib && env_lib[0]) {
        int is_default = 0;
        for (size_t i = 0; i < sizeof(default_libs) / sizeof(default_libs[0]); i++) {
            if (strcmp(env_lib, default_libs[i]) == 0) {
                is_default = 1;
                break;
            }
        }
        candidates[n_cand++] = env_lib;
        if (is_default) {
            for (size_t i = 0; i < sizeof(default_libs) / sizeof(default_libs[0]); i++) {
                if (strcmp(env_lib, default_libs[i]) != 0) {
                    candidates[n_cand++] = default_libs[i];
                }
            }
        }
    } else {
        for (size_t i = 0; i < sizeof(default_libs) / sizeof(default_libs[0]); i++) {
            candidates[n_cand++] = default_libs[i];
        }
    }

    for (size_t i = 0; i < n_cand; i++) {
        const char *path = candidates[i];
        errs[i][0] = '\0';
        void *lib = dlopen(path, 2 /* RTLD_NOW */);
        if (!lib) {
            const char *de = dlerror();
            copy_cstr(errs[i], sizeof(errs[i]), de ? de : "dlopen failed");
            continue;
        }
        memset(cl, 0, sizeof(*cl));
        const char *missing = NULL;
        if (load_cl_symbols(lib, cl, &missing) != 0) {
            copy_cstr(errs[i], sizeof(errs[i]), missing ? missing : "missing OpenCL symbol");
            dlclose(lib);
            continue;
        }
        if (n_cand > 1) {
            cl_platform_id plat = NULL;
            cl_uint nplat = 0;
            cl_int perr = cl->GetPlatformIDs(1, &plat, &nplat);
            if (perr != CL_SUCCESS || nplat == 0) {
                copy_cstr(errs[i], sizeof(errs[i]), "no OpenCL platform exposed");
                dlclose(lib);
                continue;
            }
            cl_device_id dev = NULL;
            cl_uint ndev = 0;
            cl_int derr = cl->GetDeviceIDs(plat, CL_DEVICE_TYPE_GPU, 1, &dev, &ndev);
            if (derr != CL_SUCCESS || ndev == 0) {
                copy_cstr(errs[i], sizeof(errs[i]), "no OpenCL GPU device exposed");
                dlclose(lib);
                continue;
            }
        }
        cl->lib_path = path;
        return 0;
    }

    for (size_t i = 0; i < n_cand; i++) {
        fprintf(stderr, "headless-gpu-worker: candidate %s failed: %s\n",
                candidates[i], errs[i][0] ? errs[i] : "unknown error");
    }
    return -1;
}

static void print_json_escaped(const char *s) {
    printf("\"");
    for (const unsigned char *p = (const unsigned char *)s; p && *p; p++) {
        if (*p == '"' || *p == '\\') {
            printf("\\%c", *p);
        } else if (*p == '\n') {
            printf("\\n");
        } else if (*p == '\r') {
            printf("\\r");
        } else if (*p == '\t') {
            printf("\\t");
        } else if (*p >= 0x20 && *p < 0x7f) {
            printf("%c", *p);
        }
    }
    printf("\"");
}

static int get_gpu_device(struct cl_api *cl, cl_platform_id *plat_out, cl_device_id *dev_out) {
    cl_uint nplat = 0;
    cl_int err = cl->GetPlatformIDs(1, plat_out, &nplat);
    if (err != CL_SUCCESS || nplat == 0) {
        fprintf(stderr, "headless-gpu-worker: clGetPlatformIDs failed (%d, n=%u)\n", err, nplat);
        return -1;
    }
    cl_uint ndev = 0;
    err = cl->GetDeviceIDs(*plat_out, CL_DEVICE_TYPE_GPU, 1, dev_out, &ndev);
    if (err != CL_SUCCESS || ndev == 0) {
        fprintf(stderr, "headless-gpu-worker: clGetDeviceIDs(GPU) failed (%d, n=%u)\n", err, ndev);
        return -1;
    }
    return 0;
}

static int cmd_info(struct cl_api *cl) {
    cl_platform_id plat = NULL;
    cl_device_id dev = NULL;
    if (get_gpu_device(cl, &plat, &dev) != 0) return 1;

    char plat_name[256] = {0}, plat_ver[256] = {0}, plat_vendor[256] = {0};
    char dev_name[256] = {0}, dev_vendor[256] = {0}, dev_ver[256] = {0};
    char drv_ver[256] = {0}, clc_ver[256] = {0};
    cl_uint cus = 0, freq = 0;
    cl_ulong gmem = 0, lmem = 0;
    size_t max_wg = 0;

    cl->GetPlatformInfo(plat, CL_PLATFORM_NAME, sizeof(plat_name) - 1, plat_name, NULL);
    cl->GetPlatformInfo(plat, CL_PLATFORM_VERSION, sizeof(plat_ver) - 1, plat_ver, NULL);
    cl->GetPlatformInfo(plat, CL_PLATFORM_VENDOR, sizeof(plat_vendor) - 1, plat_vendor, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_NAME, sizeof(dev_name) - 1, dev_name, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_VENDOR, sizeof(dev_vendor) - 1, dev_vendor, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_VERSION, sizeof(dev_ver) - 1, dev_ver, NULL);
    cl->GetDeviceInfo(dev, CL_DRIVER_VERSION, sizeof(drv_ver) - 1, drv_ver, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_OPENCL_C_VERSION, sizeof(clc_ver) - 1, clc_ver, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_MAX_COMPUTE_UNITS, sizeof(cus), &cus, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_MAX_CLOCK_FREQUENCY, sizeof(freq), &freq, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_GLOBAL_MEM_SIZE, sizeof(gmem), &gmem, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_LOCAL_MEM_SIZE, sizeof(lmem), &lmem, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_MAX_WORK_GROUP_SIZE, sizeof(max_wg), &max_wg, NULL);

    printf("{\n");
    printf("  \"opencl_lib\": "); print_json_escaped(cl->lib_path ? cl->lib_path : ""); printf(",\n");
    printf("  \"platform_name\": "); print_json_escaped(plat_name); printf(",\n");
    printf("  \"platform_vendor\": "); print_json_escaped(plat_vendor); printf(",\n");
    printf("  \"platform_version\": "); print_json_escaped(plat_ver); printf(",\n");
    printf("  \"device_name\": "); print_json_escaped(dev_name); printf(",\n");
    printf("  \"device_vendor\": "); print_json_escaped(dev_vendor); printf(",\n");
    printf("  \"device_version\": "); print_json_escaped(dev_ver); printf(",\n");
    printf("  \"driver_version\": "); print_json_escaped(drv_ver); printf(",\n");
    printf("  \"opencl_c_version\": "); print_json_escaped(clc_ver); printf(",\n");
    printf("  \"compute_units\": %u,\n", cus);
    printf("  \"max_clock_mhz\": %u,\n", freq);
    printf("  \"global_mem_bytes\": %llu,\n", (unsigned long long)gmem);
    printf("  \"local_mem_bytes\": %llu,\n", (unsigned long long)lmem);
    printf("  \"max_work_group_size\": %zu\n", max_wg);
    printf("}\n");
    fflush(stdout);
    return 0;
}

static const char *BENCH_SRC =
    "__kernel void saxpy(__global const float *a, __global const float *b,\n"
    "                    __global float *c, const float alpha) {\n"
    "    size_t i = get_global_id(0);\n"
    "    c[i] = fma(alpha, a[i], b[i]);\n"
    "}\n"
    "__kernel void fma_peak(__global float4 *out, const float4 seed) {\n"
    "    size_t i = get_global_id(0);\n"
    "    float4 a = seed + (float4)((float)(i & 15) * 0.001f);\n"
    "    float4 b = (float4)(1.0001f, 0.9999f, 1.0002f, 0.9998f);\n"
    "    float4 c = (float4)(0.0001f, -0.0001f, 0.0002f, -0.0002f);\n"
    "    for (int k = 0; k < 256; k++) {\n"
    "        a = fma(a, b, c);\n"
    "        b = fma(b, c, a);\n"
    "        a = fma(a, b, c);\n"
    "        b = fma(b, c, a);\n"
    "    }\n"
    "    out[i] = a;\n"
    "}\n";

#define CHECK_CL(call, label) do { \
    cl_int _e = (call); \
    if (_e != CL_SUCCESS) { \
        fprintf(stderr, "headless-gpu-worker: %s failed (%d)\n", (label), _e); \
        rc = 1; \
        goto cleanup; \
    } \
} while (0)

static int cmd_bench(struct cl_api *cl, size_t n_elems, int iters) {
    cl_platform_id plat = NULL;
    cl_device_id dev = NULL;
    if (get_gpu_device(cl, &plat, &dev) != 0) return 1;

    char dev_name[256] = {0};
    cl_uint cus = 0, freq = 0;
    cl->GetDeviceInfo(dev, CL_DEVICE_NAME, sizeof(dev_name) - 1, dev_name, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_MAX_COMPUTE_UNITS, sizeof(cus), &cus, NULL);
    cl->GetDeviceInfo(dev, CL_DEVICE_MAX_CLOCK_FREQUENCY, sizeof(freq), &freq, NULL);

    int rc = 0;
    cl_int err = 0;
    cl_context ctx = NULL;
    cl_command_queue q = NULL;
    cl_program prog = NULL;
    cl_mem da = NULL, db = NULL, dc = NULL, df = NULL;
    cl_kernel k_saxpy = NULL, k_fma = NULL;
    float *ha = NULL, *hb = NULL, *hc = NULL;

    size_t bytes = n_elems * sizeof(float);
    ha = (float *)malloc(bytes);
    hb = (float *)malloc(bytes);
    hc = (float *)malloc(bytes);
    if (!ha || !hb || !hc) {
        fprintf(stderr, "headless-gpu-worker: host malloc failed\n");
        rc = 1;
        goto cleanup;
    }
    for (size_t i = 0; i < n_elems; i++) {
        ha[i] = (float)(i & 255) * 0.5f;
        hb[i] = 1.25f;
    }

    ctx = cl->CreateContext(NULL, 1, &dev, NULL, NULL, &err);
    if (err != CL_SUCCESS || !ctx) {
        fprintf(stderr, "headless-gpu-worker: clCreateContext failed (%d)\n", err);
        rc = 1;
        goto cleanup;
    }
    q = cl->CreateCommandQueue(ctx, dev, 0, &err);
    if (err != CL_SUCCESS || !q) {
        fprintf(stderr, "headless-gpu-worker: clCreateCommandQueue failed (%d)\n", err);
        rc = 1;
        goto cleanup;
    }
    prog = cl->CreateProgramWithSource(ctx, 1, &BENCH_SRC, NULL, &err);
    if (err != CL_SUCCESS || !prog) {
        fprintf(stderr, "headless-gpu-worker: clCreateProgramWithSource failed (%d)\n", err);
        rc = 1;
        goto cleanup;
    }
    err = cl->BuildProgram(prog, 1, &dev, "", NULL, NULL);
    if (err != CL_SUCCESS) {
        char log[2048] = {0};
        cl->GetProgramBuildInfo(prog, dev, CL_PROGRAM_BUILD_LOG, sizeof(log) - 1, log, NULL);
        fprintf(stderr, "headless-gpu-worker: clBuildProgram failed (%d):\n%s\n", err, log);
        rc = 1;
        goto cleanup;
    }

    da = cl->CreateBuffer(ctx, CL_MEM_READ_ONLY | CL_MEM_COPY_HOST_PTR, bytes, ha, &err);
    if (err != CL_SUCCESS || !da) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(da) failed (%d)\n", err); rc = 1; goto cleanup; }
    db = cl->CreateBuffer(ctx, CL_MEM_READ_ONLY | CL_MEM_COPY_HOST_PTR, bytes, hb, &err);
    if (err != CL_SUCCESS || !db) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(db) failed (%d)\n", err); rc = 1; goto cleanup; }
    dc = cl->CreateBuffer(ctx, CL_MEM_WRITE_ONLY, bytes, NULL, &err);
    if (err != CL_SUCCESS || !dc) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(dc) failed (%d)\n", err); rc = 1; goto cleanup; }

    k_saxpy = cl->CreateKernel(prog, "saxpy", &err);
    if (err != CL_SUCCESS || !k_saxpy) { fprintf(stderr, "headless-gpu-worker: CreateKernel(saxpy) failed (%d)\n", err); rc = 1; goto cleanup; }
    float alpha = 2.5f;
    CHECK_CL(cl->SetKernelArg(k_saxpy, 0, sizeof(cl_mem), &da), "SetKernelArg(saxpy,0)");
    CHECK_CL(cl->SetKernelArg(k_saxpy, 1, sizeof(cl_mem), &db), "SetKernelArg(saxpy,1)");
    CHECK_CL(cl->SetKernelArg(k_saxpy, 2, sizeof(cl_mem), &dc), "SetKernelArg(saxpy,2)");
    CHECK_CL(cl->SetKernelArg(k_saxpy, 3, sizeof(float), &alpha), "SetKernelArg(saxpy,3)");

    CHECK_CL(cl->EnqueueNDRangeKernel(q, k_saxpy, 1, NULL, &n_elems, NULL, 0, NULL, NULL), "EnqueueNDRangeKernel(saxpy warmup)");
    CHECK_CL(cl->Finish(q), "Finish(saxpy warmup)");

    double t0 = now_ms();
    for (int r = 0; r < iters; r++) {
        CHECK_CL(cl->EnqueueNDRangeKernel(q, k_saxpy, 1, NULL, &n_elems, NULL, 0, NULL, NULL), "EnqueueNDRangeKernel(saxpy)");
    }
    CHECK_CL(cl->Finish(q), "Finish(saxpy)");
    double saxpy_ms = now_ms() - t0;

    CHECK_CL(cl->EnqueueReadBuffer(q, dc, 1, 0, bytes, hc, 0, NULL, NULL), "EnqueueReadBuffer(saxpy)");
    int verify_errors = 0;
    for (size_t i = 0; i < n_elems; i++) {
        float want = 2.5f * ha[i] + hb[i];
        float diff = hc[i] - want;
        if (!(diff >= -1e-4f && diff <= 1e-4f)) {
            verify_errors++;
            break;
        }
    }
    double saxpy_gbps = saxpy_ms > 0.0
                            ? (((double)iters * 3.0 * (double)bytes / 1e9) / (saxpy_ms / 1000.0))
                            : 0.0;

    size_t fma_items = 262144;
    size_t fma_bytes = fma_items * 4 * sizeof(float);
    df = cl->CreateBuffer(ctx, CL_MEM_WRITE_ONLY, fma_bytes, NULL, &err);
    if (err != CL_SUCCESS || !df) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(df) failed (%d)\n", err); rc = 1; goto cleanup; }
    k_fma = cl->CreateKernel(prog, "fma_peak", &err);
    if (err != CL_SUCCESS || !k_fma) { fprintf(stderr, "headless-gpu-worker: CreateKernel(fma_peak) failed (%d)\n", err); rc = 1; goto cleanup; }
    float seed[4] = {0.1f, 0.2f, 0.3f, 0.4f};
    CHECK_CL(cl->SetKernelArg(k_fma, 0, sizeof(cl_mem), &df), "SetKernelArg(fma,0)");
    CHECK_CL(cl->SetKernelArg(k_fma, 1, sizeof(seed), seed), "SetKernelArg(fma,1)");

    CHECK_CL(cl->EnqueueNDRangeKernel(q, k_fma, 1, NULL, &fma_items, NULL, 0, NULL, NULL), "EnqueueNDRangeKernel(fma warmup)");
    CHECK_CL(cl->Finish(q), "Finish(fma warmup)");

    double f0 = now_ms();
    int fma_iters = 10;
    for (int r = 0; r < fma_iters; r++) {
        CHECK_CL(cl->EnqueueNDRangeKernel(q, k_fma, 1, NULL, &fma_items, NULL, 0, NULL, NULL), "EnqueueNDRangeKernel(fma)");
    }
    CHECK_CL(cl->Finish(q), "Finish(fma)");
    double fma_ms = now_ms() - f0;
    double total_flops = (double)fma_iters * (double)fma_items * 256.0 * 4.0 * 4.0 * 2.0;
    double gflops = fma_ms > 0.0 ? ((total_flops / 1e9) / (fma_ms / 1000.0)) : 0.0;

    printf("{\n");
    printf("  \"device_name\": "); print_json_escaped(dev_name); printf(",\n");
    printf("  \"compute_units\": %u,\n", cus);
    printf("  \"max_clock_mhz\": %u,\n", freq);
    printf("  \"saxpy_elements\": %zu,\n", n_elems);
    printf("  \"saxpy_iters\": %d,\n", iters);
    printf("  \"saxpy_total_ms\": %.3f,\n", saxpy_ms);
    printf("  \"saxpy_per_iter_ms\": %.3f,\n", iters > 0 ? (saxpy_ms / (double)iters) : 0.0);
    printf("  \"saxpy_bandwidth_gbps\": %.2f,\n", saxpy_gbps);
    printf("  \"saxpy_verify_errors\": %d,\n", verify_errors);
    printf("  \"fp32_fma_ms\": %.3f,\n", fma_ms);
    printf("  \"fp32_gflops\": %.2f\n", gflops);
    printf("}\n");
    fflush(stdout);
    rc = verify_errors == 0 ? 0 : 2;

cleanup:
    if (k_fma) cl->ReleaseKernel(k_fma);
    if (k_saxpy) cl->ReleaseKernel(k_saxpy);
    if (df) cl->ReleaseMemObject(df);
    if (dc) cl->ReleaseMemObject(dc);
    if (db) cl->ReleaseMemObject(db);
    if (da) cl->ReleaseMemObject(da);
    if (prog) cl->ReleaseProgram(prog);
    if (q) cl->ReleaseCommandQueue(q);
    if (ctx) cl->ReleaseContext(ctx);
    free(ha);
    free(hb);
    free(hc);
    return rc;
}

static char *read_whole_file(const char *path, size_t *size_out) {
    int fd = open(path, 0 /* O_RDONLY */);
    if (fd < 0) {
        fprintf(stderr, "headless-gpu-worker: cannot open %s\n", path);
        return NULL;
    }
    long len = lseek(fd, 0, 2 /* SEEK_END */);
    if (len < 0 || len > 256L * 1024L * 1024L) {
        close(fd);
        fprintf(stderr, "headless-gpu-worker: invalid file size for %s\n", path);
        return NULL;
    }
    if (lseek(fd, 0, 0 /* SEEK_SET */) < 0) {
        close(fd);
        return NULL;
    }
    char *buf = (char *)malloc((size_t)len + 1);
    if (!buf) {
        close(fd);
        return NULL;
    }
    size_t got = 0;
    while (got < (size_t)len) {
        long r = read(fd, buf + got, (size_t)len - got);
        if (r <= 0) {
            close(fd);
            free(buf);
            fprintf(stderr, "headless-gpu-worker: short/failed read on %s\n", path);
            return NULL;
        }
        got += (size_t)r;
    }
    close(fd);
    buf[got] = '\0';
    *size_out = got;
    return buf;
}

static int cmd_run(struct cl_api *cl, const char *cl_path, const char *kernel_name,
                   size_t global_size, const char *in_path, const char *out_path) {
    cl_platform_id plat = NULL;
    cl_device_id dev = NULL;
    if (get_gpu_device(cl, &plat, &dev) != 0) return 1;

    int rc = 0;
    cl_int err = 0;
    size_t src_len = 0;
    char *src = read_whole_file(cl_path, &src_len);
    if (!src) return 1;

    size_t bytes = global_size * sizeof(float);
    float *in_buf = (float *)malloc(bytes);
    float *out_buf = (float *)malloc(bytes);
    cl_context ctx = NULL;
    cl_command_queue q = NULL;
    cl_program prog = NULL;
    cl_kernel kern = NULL;
    cl_mem d_in = NULL, d_out = NULL;

    if (!in_buf || !out_buf) {
        fprintf(stderr, "headless-gpu-worker: host malloc failed\n");
        rc = 1;
        goto cleanup;
    }
    if (strcmp(in_path, "-") == 0) {
        for (size_t i = 0; i < global_size; i++) in_buf[i] = (float)i;
    } else {
        size_t in_len = 0;
        char *raw = read_whole_file(in_path, &in_len);
        if (!raw || in_len < bytes) {
            fprintf(stderr, "headless-gpu-worker: input file smaller than %zu bytes\n", bytes);
            free(raw);
            rc = 1;
            goto cleanup;
        }
        for (size_t i = 0; i < bytes; i++) ((char *)in_buf)[i] = raw[i];
        free(raw);
    }

    ctx = cl->CreateContext(NULL, 1, &dev, NULL, NULL, &err);
    if (err != CL_SUCCESS || !ctx) { fprintf(stderr, "headless-gpu-worker: CreateContext failed (%d)\n", err); rc = 1; goto cleanup; }
    q = cl->CreateCommandQueue(ctx, dev, 0, &err);
    if (err != CL_SUCCESS || !q) { fprintf(stderr, "headless-gpu-worker: CreateCommandQueue failed (%d)\n", err); rc = 1; goto cleanup; }
    const char *src_ptr = src;
    prog = cl->CreateProgramWithSource(ctx, 1, &src_ptr, &src_len, &err);
    if (err != CL_SUCCESS || !prog) { fprintf(stderr, "headless-gpu-worker: CreateProgramWithSource failed (%d)\n", err); rc = 1; goto cleanup; }
    err = cl->BuildProgram(prog, 1, &dev, "", NULL, NULL);
    if (err != CL_SUCCESS) {
        char log[4096] = {0};
        cl->GetProgramBuildInfo(prog, dev, CL_PROGRAM_BUILD_LOG, sizeof(log) - 1, log, NULL);
        fprintf(stderr, "headless-gpu-worker: OpenCL build error (%d):\n%s\n", err, log);
        rc = 1;
        goto cleanup;
    }
    kern = cl->CreateKernel(prog, kernel_name, &err);
    if (err != CL_SUCCESS || !kern) {
        fprintf(stderr, "headless-gpu-worker: clCreateKernel(%s) failed (%d)\n", kernel_name, err);
        rc = 1;
        goto cleanup;
    }

    d_in = cl->CreateBuffer(ctx, CL_MEM_READ_ONLY | CL_MEM_COPY_HOST_PTR, bytes, in_buf, &err);
    if (err != CL_SUCCESS || !d_in) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(in) failed (%d)\n", err); rc = 1; goto cleanup; }
    d_out = cl->CreateBuffer(ctx, CL_MEM_WRITE_ONLY, bytes, NULL, &err);
    if (err != CL_SUCCESS || !d_out) { fprintf(stderr, "headless-gpu-worker: CreateBuffer(out) failed (%d)\n", err); rc = 1; goto cleanup; }
    CHECK_CL(cl->SetKernelArg(kern, 0, sizeof(cl_mem), &d_in), "SetKernelArg(0)");
    CHECK_CL(cl->SetKernelArg(kern, 1, sizeof(cl_mem), &d_out), "SetKernelArg(1)");

    double t0 = now_ms();
    CHECK_CL(cl->EnqueueNDRangeKernel(q, kern, 1, NULL, &global_size, NULL, 0, NULL, NULL), "EnqueueNDRangeKernel");
    CHECK_CL(cl->Finish(q), "Finish");
    double elapsed_ms = now_ms() - t0;
    CHECK_CL(cl->EnqueueReadBuffer(q, d_out, 1, 0, bytes, out_buf, 0, NULL, NULL), "EnqueueReadBuffer");

    if (strcmp(out_path, "-") != 0) {
        int fd = open(out_path, 0x241 /* O_WRONLY|O_CREAT|O_TRUNC */, 0644);
        if (fd < 0) {
            fprintf(stderr, "headless-gpu-worker: cannot open output %s\n", out_path);
            rc = 1;
            goto cleanup;
        }
        size_t sent = 0;
        while (sent < bytes) {
            long w = write(fd, ((const char *)out_buf) + sent, bytes - sent);
            if (w <= 0) {
                fprintf(stderr, "headless-gpu-worker: output write failed (%zu/%zu bytes)\n", sent, bytes);
                close(fd);
                rc = 1;
                goto cleanup;
            }
            sent += (size_t)w;
        }
        if (close(fd) != 0) {
            fprintf(stderr, "headless-gpu-worker: close(%s) failed\n", out_path);
            rc = 1;
            goto cleanup;
        }
    }

    printf("{\"status\": \"ok\", \"kernel\": ");
    print_json_escaped(kernel_name);
    printf(", \"global_size\": %zu, \"elapsed_ms\": %.3f, \"sample0\": %.6f}\n",
           global_size, elapsed_ms, global_size > 0 ? out_buf[0] : 0.0f);
    fflush(stdout);

cleanup:
    if (kern) cl->ReleaseKernel(kern);
    if (d_out) cl->ReleaseMemObject(d_out);
    if (d_in) cl->ReleaseMemObject(d_in);
    if (prog) cl->ReleaseProgram(prog);
    if (q) cl->ReleaseCommandQueue(q);
    if (ctx) cl->ReleaseContext(ctx);
    free(src);
    free(in_buf);
    free(out_buf);
    return rc;
}

int main(int argc, char **argv, char **envp) {
    (void)envp;
    if (argc < 2) {
        fprintf(stderr, "usage: headless-gpu-worker <info|bench|run> ...\n");
        return 2;
    }
    struct cl_api cl;
    memset(&cl, 0, sizeof(cl));
    if (load_cl(&cl) != 0) return 1;

    if (strcmp(argv[1], "info") == 0) {
        return cmd_info(&cl);
    }
    if (strcmp(argv[1], "bench") == 0) {
        long elems = 1048576;
        long iters = 20;
        if (argc >= 3 && parse_bounded_long(argv[2], 1, (long)MAX_GPU_ELEMENTS, &elems) != 0) {
            fprintf(stderr, "headless-gpu-worker: elements must be 1..%lu\n", (unsigned long)MAX_GPU_ELEMENTS);
            return 2;
        }
        if (argc >= 4 && parse_bounded_long(argv[3], 1, MAX_BENCH_ITERS, &iters) != 0) {
            fprintf(stderr, "headless-gpu-worker: iters must be 1..%ld\n", MAX_BENCH_ITERS);
            return 2;
        }
        return cmd_bench(&cl, (size_t)elems, (int)iters);
    }
    if (strcmp(argv[1], "run") == 0 && argc >= 7) {
        long gsize = 0;
        if (parse_bounded_long(argv[4], 1, (long)MAX_GPU_ELEMENTS, &gsize) != 0) {
            fprintf(stderr, "headless-gpu-worker: global_size must be 1..%lu\n", (unsigned long)MAX_GPU_ELEMENTS);
            return 2;
        }
        return cmd_run(&cl, argv[2], argv[3], (size_t)gsize, argv[5], argv[6]);
    }
    fprintf(stderr, "headless-gpu-worker: unknown command '%s'\n", argv[1]);
    return 2;
}

struct {
    void *preinit;
    void *init;
    void *fini;
    void *reserved;
} __bionic_structors = {0, 0, 0, 0};

__asm__(
    ".global _start\n"
    "_start:\n"
    "  mov x0, sp\n"
    "  mov x1, #0\n"
    "  adrp x2, main\n"
    "  add x2, x2, :lo12:main\n"
    "  adrp x3, __bionic_structors\n"
    "  add x3, x3, :lo12:__bionic_structors\n"
    "  b __libc_init\n"
);
