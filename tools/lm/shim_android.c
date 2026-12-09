/*
 * Linux DMA-BUF backed AHardwareBuffer shim (libandroid.so / libnativewindow.so)
 * for headless-phone LiteRT-LM on Google Tensor NPU.
 *
 * Implements the public Android NDK AHardwareBuffer C API directly on top of
 * Linux /dev/dma_heap/system + mmap + DMA_BUF_IOCTL_SYNC cache maintenance,
 * with zero Android gralloc / SurfaceFlinger / Binder dependencies.
 *
 * License: AGPL-3.0-only
 */

#include <stddef.h>
#include <stdint.h>

extern void *malloc(size_t size);
extern void free(void *ptr);
extern void *memset(void *dst, int c, size_t n);
extern int open(const char *path, int flags, ...);
extern int close(int fd);
extern int ioctl(int fd, unsigned long request, ...);
extern void *mmap(void *addr, size_t length, int prot, int flags, int fd, long offset);
extern int munmap(void *addr, size_t length);
extern int poll(void *fds, unsigned long nfds, int timeout);
extern int *__errno(void);
extern int pthread_mutex_init(void *mutex, const void *attr);
extern int pthread_mutex_destroy(void *mutex);
extern int pthread_mutex_lock(void *mutex);
extern int pthread_mutex_unlock(void *mutex);
extern char *getenv(const char *name);
extern int fprintf(void *stream, const char *fmt, ...);
extern void *stderr;

#define O_RDWR          2
#define O_CLOEXEC       02000000
#define PROT_READ       1
#define PROT_WRITE      2
#define MAP_SHARED      1
#define MAP_FAILED      ((void *)-1)
#define POLLIN          0x0001
#define POLLERR         0x0008
#define POLLNVAL        0x0020
#define EINTR           4
#define EIO             5
#define EAGAIN          11
#define ENOMEM          12
#define ENODEV          19
#define EINVAL          22
#define ETIMEDOUT       110

/* Superset of Bionic arm64 pthread_mutex_t (40 bytes) */
typedef struct {
    uint64_t opaque[8];
} ahwb_mutex_t;

/* Linux <linux/dma-heap.h> */
struct dma_heap_allocation_data {
    uint64_t len;
    uint32_t fd;
    uint32_t fd_flags;
    uint64_t heap_flags;
};
#define DMA_HEAP_IOCTL_ALLOC 0xc0184800UL

/* Linux <linux/dma-buf.h> */
struct dma_buf_sync {
    uint64_t flags;
};
#define DMA_BUF_IOCTL_SYNC  0x40086200UL
#define DMA_BUF_SYNC_READ   (1ULL << 0)
#define DMA_BUF_SYNC_WRITE  (2ULL << 0)
#define DMA_BUF_SYNC_RW     (DMA_BUF_SYNC_READ | DMA_BUF_SYNC_WRITE)
#define DMA_BUF_SYNC_START  (0ULL << 2)
#define DMA_BUF_SYNC_END    (1ULL << 2)

/* Android NDK <android/hardware_buffer.h> */
typedef struct AHardwareBuffer_Desc {
    uint32_t width;
    uint32_t height;
    uint32_t layers;
    uint32_t format;
    uint64_t usage;
    uint32_t stride;
    uint32_t rfu0;
    uint64_t rfu1;
} AHardwareBuffer_Desc;

typedef struct ARect {
    int32_t left;
    int32_t top;
    int32_t right;
    int32_t bottom;
} ARect;

/* Android <cutils/native_handle.h> */
typedef struct native_handle {
    int version;
    int numFds;
    int numInts;
    int data[1];
} native_handle_t;

typedef struct AHardwareBuffer {
    AHardwareBuffer_Desc desc;
    size_t alloc_size;
    void *mapped;
    ahwb_mutex_t mu;
    int32_t lock_count;
    uint64_t active_sync_flags;
    int32_t refcount;
    int dmabuf_fd;
    native_handle_t handle;
} AHardwareBuffer;

typedef char assert_ahwb_desc_size[(sizeof(AHardwareBuffer_Desc) == 40) ? 1 : -1];

static int g_heap_fd = -1;

static int get_dma_heap_fd(void) {
    int fd = __atomic_load_n(&g_heap_fd, __ATOMIC_ACQUIRE);
    if (fd >= 0) return fd;

    const char *env_heap = getenv("HEADLESS_LM_DMA_HEAP");
    const char *candidates[4];
    int n = 0;
    if (env_heap && env_heap[0]) candidates[n++] = env_heap;
    candidates[n++] = "/dev/dma_heap/system";
    candidates[n++] = "/dev/dma_heap/system-uncached";
    candidates[n++] = "/dev/dma_heap/linux,cma";

    for (int i = 0; i < n; i++) {
        fd = open(candidates[i], O_RDWR | O_CLOEXEC);
        if (fd >= 0) {
            int expected = -1;
            if (!__atomic_compare_exchange_n(&g_heap_fd, &expected, fd, 0,
                                             __ATOMIC_RELEASE, __ATOMIC_ACQUIRE)) {
                close(fd);
                return expected;
            }
            return fd;
        }
    }
    return -1;
}

static int compute_page_aligned_bytes(const AHardwareBuffer_Desc *desc, size_t *out_bytes) {
    if (!desc || !out_bytes || desc->width == 0) return -EINVAL;
    uint64_t w = desc->width;
    uint64_t h = desc->height ? desc->height : 1;
    uint64_t l = desc->layers ? desc->layers : 1;
    uint64_t bpp = 1;
    /* Format 0x21 (33) = AHARDWAREBUFFER_FORMAT_BLOB (1 byte/unit).
     * RGBA8888 / RGBX8888 (1/2) = 4, RGB888 (3) = 3, RGB565 (4) = 2, RGBAFP16 (0x16) = 8. */
    if (desc->format == 1 || desc->format == 2) bpp = 4;
    else if (desc->format == 3) bpp = 3;
    else if (desc->format == 4) bpp = 2;
    else if (desc->format == 0x16) bpp = 8;

    const uint64_t max_bytes = (uint64_t)SIZE_MAX - 4095ULL;
    if (w > max_bytes / h) return -EINVAL;
    uint64_t total = w * h;
    if (total > max_bytes / l) return -EINVAL;
    total *= l;
    if (total > max_bytes / bpp) return -EINVAL;
    total *= bpp;
    if (total == 0) total = 4096;

    size_t page_bytes = ((size_t)total + 4095U) & ~((size_t)4095U);
    if (page_bytes == 0) return -EINVAL;
    *out_bytes = page_bytes;
    return 0;
}

static int dmabuf_sync_ioctl(int fd, uint64_t flags) {
    struct dma_buf_sync sync = { flags };
    for (;;) {
        if (ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) == 0) return 0;
        int err = *__errno();
        if (err == EINTR || err == EAGAIN) continue;
        return err > 0 ? -err : -EIO;
    }
}

int AHardwareBuffer_isSupported(const AHardwareBuffer_Desc *desc) {
    size_t page_bytes = 0;
    if (compute_page_aligned_bytes(desc, &page_bytes) != 0) return 0;
    return (get_dma_heap_fd() >= 0) ? 1 : 0;
}

int AHardwareBuffer_allocate(const AHardwareBuffer_Desc *desc,
                             AHardwareBuffer **outBuffer) {
    if (!desc || !outBuffer) return -EINVAL;
    size_t page_bytes = 0;
    int sz_rc = compute_page_aligned_bytes(desc, &page_bytes);
    if (sz_rc != 0) return sz_rc;

    int heap_fd = get_dma_heap_fd();
    if (heap_fd < 0) {
        fprintf(stderr, "[ahwb-shim] failed to open /dev/dma_heap/system\n");
        return -ENODEV;
    }

    struct dma_heap_allocation_data alloc;
    memset(&alloc, 0, sizeof(alloc));
    alloc.len = (uint64_t)page_bytes;
    alloc.fd_flags = (uint32_t)(O_RDWR | O_CLOEXEC);
    alloc.heap_flags = 0;

    if (ioctl(heap_fd, DMA_HEAP_IOCTL_ALLOC, &alloc) < 0) {
        fprintf(stderr, "[ahwb-shim] DMA_HEAP_IOCTL_ALLOC(%zu) failed\n", page_bytes);
        return -ENOMEM;
    }

    AHardwareBuffer *buf = (AHardwareBuffer *)malloc(sizeof(AHardwareBuffer));
    if (!buf) {
        close((int)alloc.fd);
        return -ENOMEM;
    }
    memset(buf, 0, sizeof(*buf));
    pthread_mutex_init(&buf->mu, NULL);
    buf->desc = *desc;
    if (buf->desc.stride == 0) buf->desc.stride = buf->desc.width;
    buf->alloc_size = page_bytes;
    buf->mapped = NULL;
    buf->lock_count = 0;
    buf->active_sync_flags = 0;
    buf->refcount = 1;
    buf->dmabuf_fd = (int)alloc.fd;
    buf->handle.version = (int)sizeof(native_handle_t) - (int)sizeof(int);
    buf->handle.numFds = 1;
    buf->handle.numInts = 0;
    buf->handle.data[0] = (int)alloc.fd;

    *outBuffer = buf;
    return 0;
}

void AHardwareBuffer_acquire(AHardwareBuffer *buffer) {
    if (!buffer) return;
    __atomic_fetch_add(&buffer->refcount, 1, __ATOMIC_RELAXED);
}

void AHardwareBuffer_release(AHardwareBuffer *buffer) {
    if (!buffer) return;
    if (__atomic_sub_fetch(&buffer->refcount, 1, __ATOMIC_ACQ_REL) == 0) {
        if (buffer->mapped && buffer->mapped != MAP_FAILED) {
            munmap(buffer->mapped, buffer->alloc_size);
        }
        if (buffer->dmabuf_fd >= 0) {
            close(buffer->dmabuf_fd);
        }
        pthread_mutex_destroy(&buffer->mu);
        free(buffer);
    }
}

void AHardwareBuffer_describe(const AHardwareBuffer *buffer,
                              AHardwareBuffer_Desc *outDesc) {
    if (!buffer || !outDesc) return;
    *outDesc = buffer->desc;
}

const native_handle_t *AHardwareBuffer_getNativeHandle(const AHardwareBuffer *buffer) {
    if (!buffer) return NULL;
    return &buffer->handle;
}

int AHardwareBuffer_lock(AHardwareBuffer *buffer, uint64_t usage,
                         int32_t fence, const ARect *rect,
                         void **outVirtualAddress) {
    (void)rect;
    int fence_rc = 0;
    if (fence >= 0) {
        struct { int fd; short events; short revents; } pfd = { fence, POLLIN, 0 };
        int prc = 0;
        do {
            prc = poll(&pfd, 1, 10000);
        } while (prc < 0 && *__errno() == EINTR);
        int poll_err = *__errno();
        close(fence);
        if (prc == 0) {
            fence_rc = -ETIMEDOUT;
        } else if (prc < 0) {
            fence_rc = poll_err > 0 ? -poll_err : -EIO;
        } else if ((pfd.revents & (POLLERR | POLLNVAL)) || !(pfd.revents & POLLIN)) {
            fence_rc = -EINVAL;
        }
    }
    if (!buffer || !outVirtualAddress) return -EINVAL;
    if (fence_rc != 0) return fence_rc;

    /* Android NDK AHARDWAREBUFFER_USAGE_CPU_READ_MASK (0xF) / WRITE_MASK (0xF0) */
    uint64_t dir = 0;
    if (usage & 0x0FULL) dir |= DMA_BUF_SYNC_READ;
    if (usage & 0xF0ULL) dir |= DMA_BUF_SYNC_WRITE;
    if (dir == 0) dir = DMA_BUF_SYNC_RW;

    pthread_mutex_lock(&buffer->mu);
    if (!buffer->mapped) {
        void *p = mmap(NULL, buffer->alloc_size, PROT_READ | PROT_WRITE,
                       MAP_SHARED, buffer->dmabuf_fd, 0);
        if (p == MAP_FAILED) {
            pthread_mutex_unlock(&buffer->mu);
            return -ENOMEM;
        }
        buffer->mapped = p;
    }

    if (buffer->lock_count == 0) {
        int sync_rc = dmabuf_sync_ioctl(buffer->dmabuf_fd, DMA_BUF_SYNC_START | dir);
        if (sync_rc != 0) {
            pthread_mutex_unlock(&buffer->mu);
            return sync_rc;
        }
        buffer->active_sync_flags = dir;
    } else if ((dir & ~buffer->active_sync_flags) != 0) {
        /* Refuse widening CPU sync direction mid-lock (would unbalance DMA_BUF_SYNC START/END). */
        pthread_mutex_unlock(&buffer->mu);
        return -16 /* -EBUSY */;
    }

    buffer->lock_count++;
    *outVirtualAddress = buffer->mapped;
    pthread_mutex_unlock(&buffer->mu);
    return 0;
}

int AHardwareBuffer_unlock(AHardwareBuffer *buffer, int32_t *fence) {
    if (fence) *fence = -1;
    if (!buffer) return -EINVAL;

    pthread_mutex_lock(&buffer->mu);
    if (buffer->lock_count == 0) {
        pthread_mutex_unlock(&buffer->mu);
        return -EINVAL;
    }
    buffer->lock_count--;
    int sync_rc = 0;
    if (buffer->lock_count == 0) {
        uint64_t dir = buffer->active_sync_flags ? buffer->active_sync_flags : DMA_BUF_SYNC_RW;
        sync_rc = dmabuf_sync_ioctl(buffer->dmabuf_fd, DMA_BUF_SYNC_END | dir);
        buffer->active_sync_flags = 0;
    }
    pthread_mutex_unlock(&buffer->mu);
    return sync_rc;
}
