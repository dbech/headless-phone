/*
 * Shared freestanding arm64 Bionic declarations, POSIX/Linux UAPI constants,
 * CRT startup macro, and utility helpers for tools/ native workers and shims.
 *
 * Compiles with -ffreestanding -nostdlib -fno-builtin (zero Android NDK or
 * glibc headers required). All inline helpers are static inline so unused
 * helpers emit zero warnings under -Wall -Wextra.
 *
 * License: AGPL-3.0-only
 */

#ifndef HEADLESS_BIONIC_COMMON_H
#define HEADLESS_BIONIC_COMMON_H

#include <limits.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>

/* ---- Arm64 Linux / Bionic POSIX constants ---- */

#define RTLD_LOCAL       0
#define RTLD_NOW         2

#define O_RDONLY         0
#define O_WRONLY         1
#define O_RDWR           2
#define O_CREAT          0100
#define O_TRUNC          01000
#define O_NONBLOCK       04000
#define O_CLOEXEC        02000000

#define SEEK_SET         0
#define SEEK_CUR         1
#define SEEK_END         2

#define F_OK             0
#define F_SETFD          2
#define F_GETFL          3
#define F_SETFL          4
#define F_DUPFD_CLOEXEC  1030
#define FD_CLOEXEC       1

#define CLOCK_MONOTONIC  1

#define EINTR            4
#define EIO              5
#define EAGAIN           11
#define ENOMEM           12
#define EBUSY            16
#define ENODEV           19
#define EINVAL           22
#define EPIPE            32
#define ETIMEDOUT        110

#define SIGINT           2
#define SIGPIPE          13
#define SIGTERM          15
#define BIONIC_SIG_IGN   ((void (*)(int))1)

#define POLLIN           0x0001
#define POLLOUT          0x0004
#define POLLERR          0x0008
#define POLLHUP          0x0010
#define POLLNVAL         0x0020

#define PROT_READ        1
#define PROT_WRITE       2
#define MAP_SHARED       1
#define MAP_FAILED       ((void *)-1)

#define EFD_CLOEXEC      02000000

#define SYS_exit_group   94
#define SYS_memfd_create 279

#define PROP_VALUE_MAX   92 /* Bionic <sys/system_properties.h> value buffer incl. NUL */

/* Linux <linux/dma-buf.h> UAPI */
struct dma_buf_sync {
    uint64_t flags;
};
#define DMA_BUF_IOCTL_SYNC  0x40086200UL
#define DMA_BUF_SYNC_READ   (1ULL << 0)
#define DMA_BUF_SYNC_WRITE  (2ULL << 0)
#define DMA_BUF_SYNC_RW     (DMA_BUF_SYNC_READ | DMA_BUF_SYNC_WRITE)
#define DMA_BUF_SYNC_START  (0ULL << 2)
#define DMA_BUF_SYNC_END    (1ULL << 2)

/* ---- Arm64 LP64 Bionic ABI structs ---- */

/* Oversized opaque storage for Bionic arm64 pthread_mutex_t (40 bytes). */
typedef struct {
    uint64_t opaque[8];
} bionic_mutex_t;

struct bionic_timespec {
    int64_t tv_sec;
    int64_t tv_nsec;
};

struct bionic_pollfd {
    int fd;
    short events;
    short revents;
};

/* Bionic LP64 (arm64) struct sigaction layout: sa_flags is at offset 0. */
typedef struct {
    int sa_flags;
    int _pad;
    void (*sa_handler)(int);
    uint64_t sa_mask;
    void (*sa_restorer)(void);
} bionic_sigaction_t;

typedef struct {
    void (**preinit)(void);
    void (**init)(void);
    void (**fini)(void);
} bionic_structors_t;

/* ---- External Bionic libc / libdl declarations ---- */

extern void __libc_init(void *raw_args, void (*onexit)(void),
                        int (*slingshot)(int, char **, char **),
                        const void *structors);

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern int dlclose(void *handle);
extern const char *dlerror(void);

extern int open(const char *path, int flags, ...);
extern int access(const char *path, int mode);
extern int close(int fd);
extern int dup(int oldfd);
extern int dup2(int oldfd, int newfd);
extern int fcntl(int fd, int cmd, ...);
extern int pipe(int pipefd[2]);
extern long lseek(int fd, long offset, int whence);
extern long read(int fd, void *buf, size_t count);
extern long write(int fd, const void *buf, size_t count);
extern int ftruncate(int fd, long length);
extern int ioctl(int fd, unsigned long request, ...);
extern void *mmap(void *addr, size_t length, int prot, int flags, int fd, long offset);
extern int munmap(void *addr, size_t length);
extern int eventfd(unsigned int initval, int flags);
extern int poll(void *fds, unsigned long nfds, int timeout);
extern long syscall(long number, ...);

extern void *malloc(size_t size);
extern void *calloc(size_t nmemb, size_t size);
extern void *realloc(void *ptr, size_t size);
extern void free(void *ptr);
extern void abort(void);
extern void _exit(int status);
extern int getpid(void);
extern int usleep(unsigned int usec);
extern int nanosleep(const void *req, void *rem);
extern int clock_gettime(int clk_id, void *tp);
extern int sigaction(int signum, const void *act, void *oldact);

extern int pthread_create(unsigned long *thread, const void *attr,
                          void *(*start_routine)(void *), void *arg);
extern int pthread_join(unsigned long thread, void **retval);
extern int pthread_mutex_init(void *mutex, const void *attr);
extern int pthread_mutex_destroy(void *mutex);
extern int pthread_mutex_lock(void *mutex);
extern int pthread_mutex_unlock(void *mutex);

extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);
extern int memcmp(const void *s1, const void *s2, size_t n);
extern int strcmp(const char *a, const char *b);
extern size_t strlen(const char *s);
extern int atoi(const char *s);
extern long strtol(const char *nptr, char **endptr, int base);
extern double strtod(const char *nptr, char **endptr);
extern char *getenv(const char *name);
extern int *__errno(void);
extern const char *strerror(int errnum);

extern int fprintf(void *stream, const char *fmt, ...);
extern int vfprintf(void *stream, const char *fmt, va_list ap);
extern int dprintf(int fd, const char *fmt, ...);
extern int fflush(void *stream);
extern void *stderr;

/* ---- Shared inline utility helpers ---- */

static inline int bionic_ignore_sigpipe(void) {
    bionic_sigaction_t sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = BIONIC_SIG_IGN;
    return sigaction(SIGPIPE, &sa, NULL);
}

static inline uint64_t bionic_monotonic_ns(void) {
    struct bionic_timespec ts = { 0, 0 };
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline double bionic_now_ms(void) {
    struct bionic_timespec ts = { 0, 0 };
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

static inline int64_t bionic_now_ms_i64(void) {
    struct bionic_timespec ts = { 0, 0 };
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000LL + (ts.tv_nsec / 1000000LL);
}

static inline double bionic_now_sec(void) {
    struct bionic_timespec ts = { 0, 0 };
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static inline int bionic_parse_bounded_long(const char *s, long min_v, long max_v, long *out) {
    if (!s || s[0] == '\0') return -1;
    *__errno() = 0;
    char *end = NULL;
    long v = strtol(s, &end, 10);
    if (*__errno() != 0 || end == s || *end != '\0') return -1;
    if (v < min_v || v > max_v) return -1;
    *out = v;
    return 0;
}

/* Returns: 1 = read exact count, 0 = clean EOF at byte 0, -1 = short EOF or error */
static inline int bionic_read_exact(int fd, void *buf, size_t count) {
    unsigned char *p = (unsigned char *)buf;
    size_t got = 0;
    while (got < count) {
        long n = read(fd, p + got, count - got);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) return (got == 0) ? 0 : -1;
        got += (size_t)n;
    }
    return 1;
}

static inline int bionic_write_exact(int fd, const void *buf, size_t count) {
    const unsigned char *p = (const unsigned char *)buf;
    size_t sent = 0;
    while (sent < count) {
        long n = write(fd, p + sent, count - sent);
        if (n < 0) {
            if (*__errno() == EINTR) continue;
            return -1;
        }
        if (n == 0) {
            *__errno() = EIO;
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

/* Read an entire seekable file into a NUL-terminated heap buffer.
 * If max_bytes > 0, rejects files larger than max_bytes. */
static inline char *bionic_read_whole_file(const char *path, size_t max_bytes, size_t *size_out) {
    int fd = open(path, O_RDONLY);
    if (fd < 0) return NULL;
    long sz = lseek(fd, 0, SEEK_END);
    if (sz < 0 || (max_bytes > 0 && (size_t)sz > max_bytes)) {
        close(fd);
        return NULL;
    }
    if (lseek(fd, 0, SEEK_SET) < 0) {
        close(fd);
        return NULL;
    }
    char *buf = (char *)malloc((size_t)sz + 1);
    if (!buf) {
        close(fd);
        return NULL;
    }
    if (sz > 0 && bionic_read_exact(fd, buf, (size_t)sz) != 1) {
        free(buf);
        close(fd);
        return NULL;
    }
    close(fd);
    buf[sz] = '\0';
    if (size_out) *size_out = (size_t)sz;
    return buf;
}

/* Isolate fd 1 -> stderr so vendor library logs cannot corrupt structured stdout. */
static inline int bionic_open_proto_fd(const char *tag) {
    int pfd = fcntl(1, F_DUPFD_CLOEXEC, 3);
    if (pfd < 0) {
        fprintf(stderr, "%s: failed to duplicate protocol stdout fd\n", tag);
        return -1;
    }
    if (dup2(2, 1) < 0) {
        fprintf(stderr, "%s: failed to redirect stdout to stderr\n", tag);
        close(pfd);
        return -1;
    }
    return pfd;
}

/* Escape one byte according to RFC 8259 JSON string rules (preserving UTF-8 >= 0x80). */
static inline size_t bionic_escape_json_byte(unsigned char c, char out[6]) {
    if (c == '"' || c == '\\') {
        out[0] = '\\';
        out[1] = (char)c;
        return 2;
    }
    if (c == '\n') { out[0] = '\\'; out[1] = 'n'; return 2; }
    if (c == '\r') { out[0] = '\\'; out[1] = 'r'; return 2; }
    if (c == '\t') { out[0] = '\\'; out[1] = 't'; return 2; }
    if (c < 0x20) {
        static const char hex[] = "0123456789abcdef";
        out[0] = '\\';
        out[1] = 'u';
        out[2] = '0';
        out[3] = '0';
        out[4] = hex[(c >> 4) & 0xf];
        out[5] = hex[c & 0xf];
        return 6;
    }
    out[0] = (char)c;
    return 1;
}

static inline int bionic_write_json_escaped(int fd, const char *s) {
    if (bionic_write_exact(fd, "\"", 1) != 0) return -1;
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
            char esc[6];
            size_t n = bionic_escape_json_byte(*p, esc);
            if (bionic_write_exact(fd, esc, n) != 0) return -1;
        }
    }
    return bionic_write_exact(fd, "\"", 1);
}

static inline int dmabuf_sync_ioctl(int fd, uint64_t flags) {
    if (fd < 0) return -EINVAL;
    struct dma_buf_sync sync = { flags };
    for (;;) {
        if (ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) == 0) return 0;
        int err = *__errno();
        if (err == EINTR || err == EAGAIN) continue;
        return err > 0 ? -err : -EIO;
    }
}

/* ---- Exported Bionic runtime macros ---- */

/* Freestanding arm64 Bionic CRT entry point invoking Android's __libc_init. */
#define BIONIC_DEFINE_CRT_START()                                                     \
    static void (*bionic_null_arr_[2])(void) = { (void (*)(void))-1, (void (*)(void))0 }; \
    const bionic_structors_t __bionic_structors __attribute__((used)) = {             \
        bionic_null_arr_, bionic_null_arr_, bionic_null_arr_                          \
    };                                                                                \
    __asm__(                                                                          \
        ".global _start\n"                                                            \
        "_start:\n"                                                                   \
        "  mov x0, sp\n"                                                              \
        "  mov x1, #0\n"                                                              \
        "  adrp x2, main\n"                                                           \
        "  add x2, x2, :lo12:main\n"                                                  \
        "  adrp x3, __bionic_structors\n"                                             \
        "  add x3, x3, :lo12:__bionic_structors\n"                                    \
        "  b __libc_init\n"                                                           \
    )

/* Android __system_property_* shims backed by a per-tool lookup_fn(const char *). */
#define BIONIC_DEFINE_SYSTEM_PROPS(lookup_fn)                                         \
    int __system_property_get(const char *name, char *value) {                        \
        const char *v = lookup_fn(name);                                              \
        if (!value) return 0;                                                         \
        if (!v) {                                                                     \
            value[0] = '\0';                                                          \
            return 0;                                                                 \
        }                                                                             \
        size_t len = strlen(v);                                                       \
        if (len >= PROP_VALUE_MAX) len = PROP_VALUE_MAX - 1;                          \
        memcpy(value, v, len);                                                        \
        value[len] = '\0';                                                            \
        return (int)len;                                                              \
    }                                                                                 \
    const void *__system_property_find(const char *name) {                            \
        return (const void *)lookup_fn(name);                                         \
    }                                                                                 \
    void __system_property_read_callback(                                             \
        const void *pi,                                                               \
        void (*cb)(void *cookie, const char *name, const char *value, unsigned serial), \
        void *cookie                                                                  \
    ) {                                                                               \
        if (pi && cb) cb(cookie, "prop", (const char *)pi, 1);                        \
    }

/* Android ashmem shim backed by Linux memfd_create(2); preserves file offset in getSize. */
#define BIONIC_DEFINE_ASHMEM(default_name)                                            \
    int ASharedMemory_create(const char *name, size_t size) {                         \
        int fd = (int)syscall(SYS_memfd_create, name ? name : (default_name), 0U);    \
        if (fd >= 0 && size > 0) {                                                    \
            if (ftruncate(fd, (long)size) != 0) {                                     \
                close(fd);                                                            \
                return -1;                                                            \
            }                                                                         \
        }                                                                             \
        return fd;                                                                    \
    }                                                                                 \
    int ASharedMemory_setProt(int fd, int prot) {                                     \
        (void)fd;                                                                     \
        (void)prot;                                                                   \
        return 0;                                                                     \
    }                                                                                 \
    size_t ASharedMemory_getSize(int fd) {                                            \
        long saved = lseek(fd, 0, SEEK_CUR);                                          \
        long sz = lseek(fd, 0, SEEK_END);                                             \
        if (saved >= 0) (void)lseek(fd, saved, SEEK_SET);                             \
        return (sz < 0) ? 0 : (size_t)sz;                                             \
    }

#endif /* HEADLESS_BIONIC_COMMON_H */
