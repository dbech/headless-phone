/*
 * OPFS-backed ext4 NoCloud seed injector & rootfs capability prober for headless-phone.
 *
 * Linked against e2fsprogs 1.47.2 (libext2fs + lib/et) and compiled to standalone
 * wasm32-wasi reactor WebAssembly. Licensed under GPL-2.0-or-later (compatible with
 * e2fsprogs LGPL-2.0 / GPL-2.0 and relinkable via web/wasm/build-wasm.sh).
 *
 * Key design invariants:
 *   1. Checked 64-bit byte-addressed io_manager (handles libext2fs's superblock open at
 *      byte offset 1024 with count = -1024 as well as 4 KiB block I/O).
 *   2. Rejects dirty / recovery-required / error-marked filesystems before mutating anything.
 *   3. Proper inode & block reclamation on file replacement AND removes stale network-config
 *      when omitted.
 *   4. Performs full read-only re-open + byte-for-byte content + mode/uid/gid verification.
 */

#include "config.h"

#include <errno.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "ext2fs/ext2_fs.h"
#include "ext2fs/ext2fs.h"
#include "ext2fs/ext2_io.h"
#include "ext2fs/ext2_err.h"

/* Host JS imports (implemented synchronously via OPFS SparseBlockStore in the Web Worker). */
__attribute__((import_module("env"), import_name("js_bytes_read")))
extern int32_t js_bytes_read(uint32_t off_lo, uint32_t off_hi, uint32_t len, uint8_t *dst);

__attribute__((import_module("env"), import_name("js_bytes_write")))
extern int32_t js_bytes_write(uint32_t off_lo, uint32_t off_hi, uint32_t len, const uint8_t *src);

__attribute__((import_module("env"), import_name("js_get_image_size")))
extern void js_get_image_size(uint32_t *out_lo, uint32_t *out_hi);

__attribute__((import_module("env"), import_name("js_flush")))
extern int32_t js_flush(void);

/* Sandbox stub: libext2fs should never read host environment variables in WASM. */
char *ext2fs_safe_getenv(const char *arg) {
    (void)arg;
    return NULL;
}

/* Structured diagnostic error buffer exposed to JS. */
static char g_last_err[512];
static uint32_t g_last_err_len = 0;

static void set_err(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(g_last_err, sizeof(g_last_err), fmt, ap);
    va_end(ap);
    if (n < 0) {
        g_last_err[0] = '\0';
        g_last_err_len = 0;
    } else if ((size_t)n >= sizeof(g_last_err)) {
        g_last_err_len = (uint32_t)(sizeof(g_last_err) - 1);
    } else {
        g_last_err_len = (uint32_t)n;
    }
}

static void clear_err(void) {
    g_last_err[0] = '\0';
    g_last_err_len = 0;
}

const char *headless_last_error_ptr(void) {
    return g_last_err;
}

uint32_t headless_last_error_len(void) {
    return g_last_err_len;
}

/* -------------------------------------------------------------------------
 * Checked 64-bit byte-addressed OPFS io_manager for libext2fs
 * ------------------------------------------------------------------------- */

struct opfs_private_data {
    uint64_t image_size;
    int flags;
};

static errcode_t opfs_open(const char *name, int flags, io_channel *channel);
static errcode_t opfs_close(io_channel channel);
static errcode_t opfs_set_blksize(io_channel channel, int blksize);
static errcode_t opfs_read_blk(io_channel channel, unsigned long block, int count, void *buf);
static errcode_t opfs_write_blk(io_channel channel, unsigned long block, int count, const void *buf);
static errcode_t opfs_flush(io_channel channel);
static errcode_t opfs_write_byte(io_channel channel, unsigned long offset, int count, const void *buf);
static errcode_t opfs_set_option(io_channel channel, const char *option, const char *arg);
static errcode_t opfs_read_blk64(io_channel channel, unsigned long long block, int count, void *buf);
static errcode_t opfs_write_blk64(io_channel channel, unsigned long long block, int count, const void *buf);
static errcode_t opfs_discard(io_channel channel, unsigned long long block, unsigned long long count);
static errcode_t opfs_cache_readahead(io_channel channel, unsigned long long block, unsigned long long count);
static errcode_t opfs_zeroout(io_channel channel, unsigned long long block, unsigned long long count);

static struct struct_io_manager struct_opfs_manager = {
    .magic = EXT2_ET_MAGIC_IO_MANAGER,
    .name = "OPFS Byte-Addressed Sparse I/O Manager",
    .open = opfs_open,
    .close = opfs_close,
    .set_blksize = opfs_set_blksize,
    .read_blk = opfs_read_blk,
    .write_blk = opfs_write_blk,
    .flush = opfs_flush,
    .write_byte = opfs_write_byte,
    .set_option = opfs_set_option,
    .get_stats = NULL,
    .read_blk64 = opfs_read_blk64,
    .write_blk64 = opfs_write_blk64,
    .discard = opfs_discard,
    .cache_readahead = opfs_cache_readahead,
    .zeroout = opfs_zeroout,
};

static io_manager opfs_io_manager = &struct_opfs_manager;

static errcode_t compute_range(
    io_channel channel,
    uint64_t block,
    int count,
    uint64_t *out_offset,
    uint64_t *out_len
) {
    struct opfs_private_data *priv = (struct opfs_private_data *)channel->private_data;
    if (!priv || channel->block_size <= 0) {
        return EXT2_ET_INVALID_ARGUMENT;
    }
    uint64_t blk_sz = (uint64_t)channel->block_size;
    if (block > UINT64_MAX / blk_sz) {
        return EOVERFLOW;
    }
    uint64_t offset = block * blk_sz;
    uint64_t len = 0;
    if (count < 0) {
        /* libext2fs convention: negative count means exact byte count (e.g. -1024 for superblock). */
        len = (uint64_t)(-(int64_t)count);
    } else {
        uint64_t ucnt = (uint64_t)count;
        if (ucnt > UINT64_MAX / blk_sz) {
            return EOVERFLOW;
        }
        len = ucnt * blk_sz;
    }
    if (offset > priv->image_size || len > priv->image_size - offset) {
        return EXT2_ET_SHORT_READ;
    }
    *out_offset = offset;
    *out_len = len;
    return 0;
}

static errcode_t opfs_open(const char *name, int flags, io_channel *channel) {
    io_channel io = NULL;
    struct opfs_private_data *priv = NULL;
    errcode_t retval;

    if (!name) return EXT2_ET_BAD_DEVICE_NAME;

    retval = ext2fs_get_mem(sizeof(struct struct_io_channel), &io);
    if (retval) return retval;
    memset(io, 0, sizeof(struct struct_io_channel));

    io->magic = EXT2_ET_MAGIC_IO_CHANNEL;
    io->manager = opfs_io_manager;
    io->block_size = 1024;
    io->read_error = 0;
    io->write_error = 0;
    io->refcount = 1;

    retval = ext2fs_get_mem(strlen(name) + 1, &io->name);
    if (retval) {
        ext2fs_free_mem(&io);
        return retval;
    }
    strcpy(io->name, name);

    retval = ext2fs_get_mem(sizeof(struct opfs_private_data), &priv);
    if (retval) {
        ext2fs_free_mem(&io->name);
        ext2fs_free_mem(&io);
        return retval;
    }
    uint32_t sz_lo = 0, sz_hi = 0;
    js_get_image_size(&sz_lo, &sz_hi);
    priv->image_size = ((uint64_t)sz_hi << 32) | (uint64_t)sz_lo;
    priv->flags = flags;
    io->private_data = priv;

    *channel = io;
    return 0;
}

static errcode_t opfs_close(io_channel channel) {
    if (!channel) return 0;
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    if (--channel->refcount > 0) return 0;
    (void)js_flush();
    if (channel->name) ext2fs_free_mem(&channel->name);
    if (channel->private_data) ext2fs_free_mem(&channel->private_data);
    ext2fs_free_mem(&channel);
    return 0;
}

static errcode_t opfs_set_blksize(io_channel channel, int blksize) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    if (blksize < 512 || blksize > 65536 || (blksize & (blksize - 1)) != 0) {
        return EXT2_ET_INVALID_ARGUMENT;
    }
    channel->block_size = blksize;
    return 0;
}

static errcode_t opfs_read_blk64(io_channel channel, unsigned long long block, int count, void *buf) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    uint64_t offset = 0, len = 0;
    errcode_t rc = compute_range(channel, (uint64_t)block, count, &offset, &len);
    if (rc) return rc;

    uint8_t *dst = (uint8_t *)buf;
    const uint32_t max_chunk = 4u * 1024u * 1024u;
    while (len > 0) {
        uint32_t step = (len > max_chunk) ? max_chunk : (uint32_t)len;
        if (js_bytes_read((uint32_t)offset, (uint32_t)(offset >> 32), step, dst) != 0) {
            return EXT2_ET_SHORT_READ;
        }
        offset += step;
        dst += step;
        len -= step;
    }
    return 0;
}

static errcode_t opfs_write_blk64(io_channel channel, unsigned long long block, int count, const void *buf) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    struct opfs_private_data *priv = (struct opfs_private_data *)channel->private_data;
    if (!priv || !(priv->flags & IO_FLAG_RW)) {
        return EROFS;
    }
    uint64_t offset = 0, len = 0;
    errcode_t rc = compute_range(channel, (uint64_t)block, count, &offset, &len);
    if (rc) return (rc == EXT2_ET_SHORT_READ) ? EXT2_ET_SHORT_WRITE : rc;

    const uint8_t *src = (const uint8_t *)buf;
    const uint32_t max_chunk = 4u * 1024u * 1024u;
    while (len > 0) {
        uint32_t step = (len > max_chunk) ? max_chunk : (uint32_t)len;
        if (js_bytes_write((uint32_t)offset, (uint32_t)(offset >> 32), step, src) != 0) {
            return EXT2_ET_SHORT_WRITE;
        }
        offset += step;
        src += step;
        len -= step;
    }
    return 0;
}

static errcode_t opfs_read_blk(io_channel channel, unsigned long block, int count, void *buf) {
    return opfs_read_blk64(channel, (unsigned long long)block, count, buf);
}

static errcode_t opfs_write_blk(io_channel channel, unsigned long block, int count, const void *buf) {
    return opfs_write_blk64(channel, (unsigned long long)block, count, buf);
}

static errcode_t opfs_write_byte(io_channel channel, unsigned long offset, int count, const void *buf) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    struct opfs_private_data *priv = (struct opfs_private_data *)channel->private_data;
    if (!priv || !(priv->flags & IO_FLAG_RW)) return EROFS;
    if (count < 0) return EXT2_ET_INVALID_ARGUMENT;
    uint64_t off64 = (uint64_t)offset;
    uint64_t len64 = (uint64_t)count;
    if (off64 > priv->image_size || len64 > priv->image_size - off64) {
        return EXT2_ET_SHORT_WRITE;
    }
    if (len64 == 0) return 0;
    if (js_bytes_write((uint32_t)off64, (uint32_t)(off64 >> 32), (uint32_t)len64, (const uint8_t *)buf) != 0) {
        return EXT2_ET_SHORT_WRITE;
    }
    return 0;
}

static errcode_t opfs_flush(io_channel channel) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    return (js_flush() == 0) ? 0 : EIO;
}

static errcode_t opfs_set_option(io_channel channel, const char *option, const char *arg) {
    (void)channel;
    (void)option;
    (void)arg;
    return 0;
}

static errcode_t opfs_discard(io_channel channel, unsigned long long block, unsigned long long count) {
    (void)channel;
    (void)block;
    (void)count;
    return 0;
}

static errcode_t opfs_cache_readahead(io_channel channel, unsigned long long block, unsigned long long count) {
    (void)channel;
    (void)block;
    (void)count;
    return 0;
}

static errcode_t opfs_zeroout(io_channel channel, unsigned long long block, unsigned long long count) {
    EXT2_CHECK_MAGIC(channel, EXT2_ET_MAGIC_IO_CHANNEL);
    static const uint8_t zeros[4096] = {0};
    uint64_t blk_sz = (uint64_t)channel->block_size;
    if (blk_sz > sizeof(zeros)) return EXT2_ET_INVALID_ARGUMENT;
    for (unsigned long long i = 0; i < count; i++) {
        errcode_t rc = opfs_write_blk64(channel, block + i, 1, zeros);
        if (rc) return rc;
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * Filesystem helpers: health gate, directory setup, full inode reclaim, write, verify
 * ------------------------------------------------------------------------- */

static errcode_t validate_fs_clean(ext2_filsys fs) {
    if (ext2fs_has_feature_journal_needs_recovery(fs->super)) {
        set_err("Refusing to edit ext4 filesystem with dirty journal (INCOMPAT_RECOVER set)");
        return EXT2_ET_UNSUPP_FEATURE;
    }
    if ((fs->super->s_state & EXT2_ERROR_FS) != 0) {
        set_err("Refusing to edit ext4 filesystem marked with errors (EXT2_ERROR_FS)");
        return EXT2_ET_CORRUPT_SUPERBLOCK;
    }
    if ((fs->super->s_state & EXT2_VALID_FS) == 0) {
        set_err("Refusing to edit ext4 filesystem that was not cleanly unmounted (EXT2_VALID_FS unset)");
        return EXT2_ET_CORRUPT_SUPERBLOCK;
    }
    return 0;
}

static int release_blocks_proc(
    ext2_filsys fs,
    blk64_t *blocknr,
    e2_blkcnt_t blockcnt,
    blk64_t ref_block,
    int ref_offset,
    void *priv
) {
    (void)blockcnt;
    (void)ref_block;
    (void)ref_offset;
    blk64_t block = *blocknr;
    blk64_t *last_cluster = (blk64_t *)priv;
    blk64_t cluster = EXT2FS_B2C(fs, block);
    if (cluster == *last_cluster) {
        return 0;
    }
    *last_cluster = cluster;
    ext2fs_block_alloc_stats2(fs, block, -1);
    return 0;
}

static errcode_t reclaim_inode(ext2_filsys fs, ext2_ino_t ino) {
    struct ext2_inode inode;
    errcode_t rc = ext2fs_read_inode(fs, ino, &inode);
    if (rc) return rc;

    /* Release external extended attribute block if attached (matching debugfs/e2fsck accounting). */
    blk64_t facl = ext2fs_file_acl_block(fs, &inode);
    if (facl != 0) {
        __u32 refcount = 0;
        rc = ext2fs_adjust_ea_refcount2(fs, facl, NULL, -1, &refcount);
        if (rc) return rc;
        if (refcount == 0) {
            ext2fs_block_alloc_stats2(fs, facl, -1);
        }
        ext2fs_file_acl_block_set(fs, &inode, 0);
    }

    ext2fs_set_dtime(fs, &inode);
    inode.i_links_count = 0;
    rc = ext2fs_write_inode(fs, ino, &inode);
    if (rc) return rc;

    if (ext2fs_inode_has_valid_blocks2(fs, &inode)) {
        blk64_t last_cluster = 0;
        rc = ext2fs_block_iterate3(fs, ino, BLOCK_FLAG_READ_ONLY, NULL, release_blocks_proc, &last_cluster);
        if (rc) return rc;
    }

    ext2fs_inode_alloc_stats2(fs, ino, -1, LINUX_S_ISDIR(inode.i_mode));
    return 0;
}

static errcode_t unlink_and_reclaim(ext2_filsys fs, ext2_ino_t dir_ino, const char *name) {
    ext2_ino_t ino = 0;
    errcode_t rc = ext2fs_lookup(fs, dir_ino, name, (int)strlen(name), NULL, &ino);
    if (rc == EXT2_ET_FILE_NOT_FOUND) {
        return 0;
    }
    if (rc) {
        set_err("ext2fs_lookup(%s) failed: %ld", name, (long)rc);
        return rc;
    }

    struct ext2_inode inode;
    rc = ext2fs_read_inode(fs, ino, &inode);
    if (rc) {
        set_err("ext2fs_read_inode(%u) failed: %ld", (unsigned)ino, (long)rc);
        return rc;
    }
    if (LINUX_S_ISDIR(inode.i_mode)) {
        set_err("Refusing to replace directory '%s' with a regular seed file", name);
        return EISDIR;
    }

    rc = ext2fs_unlink(fs, dir_ino, name, ino, 0);
    if (rc) {
        set_err("ext2fs_unlink(%s) failed: %ld", name, (long)rc);
        return rc;
    }

    if (inode.i_links_count > 1) {
        inode.i_links_count--;
        rc = ext2fs_write_inode(fs, ino, &inode);
        if (rc) {
            set_err("ext2fs_write_inode(%u) decrement failed: %ld", (unsigned)ino, (long)rc);
            return rc;
        }
    } else {
        rc = reclaim_inode(fs, ino);
        if (rc) {
            set_err("reclaim_inode(%u) failed: %ld", (unsigned)ino, (long)rc);
            return rc;
        }
    }
    return 0;
}

static errcode_t ensure_dir(
    ext2_filsys fs,
    ext2_ino_t parent_ino,
    const char *name,
    uint16_t set_mode_perm, /* 0 means keep existing mode if dir already exists */
    ext2_ino_t *out_ino
) {
    ext2_ino_t ino = 0;
    errcode_t rc = ext2fs_lookup(fs, parent_ino, name, (int)strlen(name), NULL, &ino);
    if (rc == EXT2_ET_FILE_NOT_FOUND) {
        rc = ext2fs_mkdir(fs, parent_ino, 0, name);
        if (rc == EXT2_ET_DIR_NO_SPACE) {
            rc = ext2fs_expand_dir(fs, parent_ino);
            if (!rc) rc = ext2fs_mkdir(fs, parent_ino, 0, name);
        }
        if (rc) {
            set_err("ext2fs_mkdir(%s) failed: %ld", name, (long)rc);
            return rc;
        }
        rc = ext2fs_lookup(fs, parent_ino, name, (int)strlen(name), NULL, &ino);
        if (rc) {
            set_err("ext2fs_lookup after mkdir(%s) failed: %ld", name, (long)rc);
            return rc;
        }
    } else if (rc) {
        set_err("ext2fs_lookup(%s) failed: %ld", name, (long)rc);
        return rc;
    }

    rc = ext2fs_check_directory(fs, ino);
    if (rc) {
        set_err("Path component '%s' exists but is not a directory", name);
        return rc;
    }

    if (set_mode_perm != 0) {
        struct ext2_inode inode;
        rc = ext2fs_read_inode(fs, ino, &inode);
        if (rc) {
            set_err("ext2fs_read_inode(%s) failed: %ld", name, (long)rc);
            return rc;
        }
        inode.i_mode = (uint16_t)(LINUX_S_IFDIR | (set_mode_perm & 07777u));
        inode.i_uid = 0;
        inode.i_gid = 0;
        ext2fs_set_i_uid_high(inode, 0);
        ext2fs_set_i_gid_high(inode, 0);
        rc = ext2fs_write_inode(fs, ino, &inode);
        if (rc) {
            set_err("ext2fs_write_inode(%s) mode/owner update failed: %ld", name, (long)rc);
            return rc;
        }
    }

    *out_ino = ino;
    return 0;
}

static errcode_t write_seed_file(
    ext2_filsys fs,
    ext2_ino_t dir_ino,
    const char *name,
    const uint8_t *data,
    uint32_t len,
    uint16_t mode_perm
) {
    errcode_t rc = unlink_and_reclaim(fs, dir_ino, name);
    if (rc) return rc;

    ext2_ino_t new_ino = 0;
    rc = ext2fs_new_inode(fs, dir_ino, (mode_t)(LINUX_S_IFREG | mode_perm), 0, &new_ino);
    if (rc) {
        set_err("ext2fs_new_inode(%s) failed: %ld", name, (long)rc);
        return rc;
    }

    rc = ext2fs_link(fs, dir_ino, name, new_ino, EXT2_FT_REG_FILE);
    if (rc == EXT2_ET_DIR_NO_SPACE) {
        rc = ext2fs_expand_dir(fs, dir_ino);
        if (!rc) rc = ext2fs_link(fs, dir_ino, name, new_ino, EXT2_FT_REG_FILE);
    }
    if (rc) {
        set_err("ext2fs_link(%s) failed: %ld", name, (long)rc);
        return rc;
    }

    ext2fs_inode_alloc_stats2(fs, new_ino, +1, 0);

    struct ext2_inode inode;
    memset(&inode, 0, sizeof(inode));
    inode.i_mode = (uint16_t)(LINUX_S_IFREG | (mode_perm & 07777u));
    inode.i_uid = 0;
    inode.i_gid = 0;
    ext2fs_set_i_uid_high(inode, 0);
    ext2fs_set_i_gid_high(inode, 0);
    inode.i_links_count = 1;
    time_t now = fs->now ? fs->now : 1764800000;
    ext2fs_inode_xtime_set(&inode, i_atime, now);
    ext2fs_inode_xtime_set(&inode, i_ctime, now);
    ext2fs_inode_xtime_set(&inode, i_mtime, now);

    rc = ext2fs_inode_size_set(fs, &inode, (ext2_off64_t)len);
    if (rc) {
        set_err("ext2fs_inode_size_set(%s) failed: %ld", name, (long)rc);
        goto fail_cleanup;
    }

    if (ext2fs_has_feature_inline_data(fs->super)) {
        inode.i_flags |= EXT4_INLINE_DATA_FL;
    } else if (ext2fs_has_feature_extents(fs->super)) {
        ext2_extent_handle_t handle = NULL;
        inode.i_flags &= ~EXT4_EXTENTS_FL;
        rc = ext2fs_extent_open2(fs, new_ino, &inode, &handle);
        if (rc) {
            set_err("ext2fs_extent_open2(%s) failed: %ld", name, (long)rc);
            goto fail_cleanup;
        }
        ext2fs_extent_free(handle);
    }

    rc = ext2fs_write_new_inode(fs, new_ino, &inode);
    if (rc) {
        set_err("ext2fs_write_new_inode(%s) failed: %ld", name, (long)rc);
        goto fail_cleanup;
    }

    if (inode.i_flags & EXT4_INLINE_DATA_FL) {
        rc = ext2fs_inline_data_init(fs, new_ino);
        if (rc) {
            set_err("ext2fs_inline_data_init(%s) failed: %ld", name, (long)rc);
            goto fail_cleanup;
        }
    }

    if (len > 0) {
        ext2_file_t e2_file = NULL;
        rc = ext2fs_file_open(fs, new_ino, EXT2_FILE_WRITE, &e2_file);
        if (rc) {
            set_err("ext2fs_file_open(%s, W) failed: %ld", name, (long)rc);
            goto fail_cleanup;
        }
        uint32_t offset = 0;
        while (offset < len) {
            unsigned int written = 0;
            unsigned int chunk = len - offset;
            rc = ext2fs_file_write(e2_file, data + offset, chunk, &written);
            if (rc || written == 0) {
                ext2fs_file_close(e2_file);
                set_err("ext2fs_file_write(%s) failed (rc=%ld, wrote=%u/%u)", name, (long)rc, offset, len);
                rc = rc ? rc : EXT2_ET_BLOCK_ALLOC_FAIL;
                goto fail_cleanup;
            }
            offset += written;
        }
        rc = ext2fs_file_close(e2_file);
        if (rc) {
            set_err("ext2fs_file_close(%s, W) failed: %ld", name, (long)rc);
            goto fail_cleanup;
        }
    }

    /* Re-assert exact size, mode, and root:root ownership after data writes. */
    rc = ext2fs_read_inode(fs, new_ino, &inode);
    if (rc) {
        set_err("ext2fs_read_inode(%s) post-write failed: %ld", name, (long)rc);
        return rc;
    }
    inode.i_mode = (uint16_t)(LINUX_S_IFREG | (mode_perm & 07777u));
    inode.i_uid = 0;
    inode.i_gid = 0;
    ext2fs_set_i_uid_high(inode, 0);
    ext2fs_set_i_gid_high(inode, 0);
    rc = ext2fs_inode_size_set(fs, &inode, (ext2_off64_t)len);
    if (!rc) rc = ext2fs_write_inode(fs, new_ino, &inode);
    if (rc) {
        set_err("ext2fs_write_inode(%s) finalize failed: %ld", name, (long)rc);
        return rc;
    }
    return 0;

fail_cleanup:
    (void)ext2fs_unlink(fs, dir_ino, name, new_ino, 0);
    (void)reclaim_inode(fs, new_ino);
    return rc;
}

static errcode_t verify_seed_file(
    ext2_filsys fs,
    ext2_ino_t dir_ino,
    const char *name,
    const uint8_t *expected_data,
    uint32_t expected_len,
    uint16_t expected_mode_perm
) {
    ext2_ino_t ino = 0;
    errcode_t rc = ext2fs_lookup(fs, dir_ino, name, (int)strlen(name), NULL, &ino);
    if (rc) {
        set_err("Read-back verify failed: '%s' missing (rc=%ld)", name, (long)rc);
        return rc;
    }

    struct ext2_inode inode;
    rc = ext2fs_read_inode(fs, ino, &inode);
    if (rc) {
        set_err("Read-back verify failed: cannot stat '%s' (rc=%ld)", name, (long)rc);
        return rc;
    }

    uint16_t want_mode = (uint16_t)(LINUX_S_IFREG | (expected_mode_perm & 07777u));
    if (inode.i_mode != want_mode) {
        set_err("Read-back mode mismatch for '%s': got 0%o, want 0%o", name, (unsigned)inode.i_mode, (unsigned)want_mode);
        return EXT2_ET_INVALID_ARGUMENT;
    }
    if (inode_uid(inode) != 0 || inode_gid(inode) != 0) {
        set_err("Read-back ownership mismatch for '%s': uid=%u gid=%u", name, (unsigned)inode_uid(inode), (unsigned)inode_gid(inode));
        return EXT2_ET_INVALID_ARGUMENT;
    }
    if (EXT2_I_SIZE(&inode) != (uint64_t)expected_len) {
        set_err(
            "Read-back size mismatch for '%s': got %llu, want %u",
            name,
            (unsigned long long)EXT2_I_SIZE(&inode),
            expected_len
        );
        return EXT2_ET_SHORT_READ;
    }

    if (expected_len > 0) {
        uint8_t *buf = (uint8_t *)malloc(expected_len);
        if (!buf) {
            set_err("Out of WASM heap allocating %u-byte read-back buffer", expected_len);
            return ENOMEM;
        }
        ext2_file_t e2_file = NULL;
        rc = ext2fs_file_open(fs, ino, 0, &e2_file);
        if (rc) {
            free(buf);
            set_err("Read-back open failed for '%s': %ld", name, (long)rc);
            return rc;
        }
        uint32_t total_read = 0;
        while (total_read < expected_len) {
            unsigned int got = 0;
            rc = ext2fs_file_read(e2_file, buf + total_read, expected_len - total_read, &got);
            if (rc || got == 0) {
                ext2fs_file_close(e2_file);
                free(buf);
                set_err("Read-back read failed for '%s' (rc=%ld, got=%u/%u)", name, (long)rc, total_read, expected_len);
                return rc ? rc : EXT2_ET_SHORT_READ;
            }
            total_read += got;
        }
        ext2fs_file_close(e2_file);
        if (memcmp(buf, expected_data, expected_len) != 0) {
            free(buf);
            set_err("Read-back byte-for-byte comparison mismatch for '%s'", name);
            return EXT2_ET_CORRUPT_SUPERBLOCK;
        }
        free(buf);
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * Public WASM Exports
 * ------------------------------------------------------------------------- */

/*
 * Open the staged ext4 image read-only and verify its declared filesystem geometry
 * fits inside the staged backing image (rejecting truncated images before probing).
 */
static int open_ro_and_validate_geometry(ext2_filsys *out_fs) {
    uint32_t sz_lo = 0, sz_hi = 0;
    js_get_image_size(&sz_lo, &sz_hi);
    uint64_t image_size = ((uint64_t)sz_hi << 32) | (uint64_t)sz_lo;
    if (image_size < 2048u) {
        set_err(
            "Rootfs image is not a valid ext4 filesystem (image size %llu bytes is smaller than the ext4 superblock)",
            (unsigned long long)image_size
        );
        return -1;
    }

    ext2_filsys fs = NULL;
    errcode_t rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &fs);
    if (rc) {
        if (rc == EXT2_ET_SHORT_READ) {
            set_err(
                "Rootfs image ext4 filesystem geometry is truncated or inconsistent with image size (%llu bytes)",
                (unsigned long long)image_size
            );
        } else {
            set_err("Failed to open ext4 image: %ld", (long)rc);
        }
        return -1;
    }

    uint64_t total_blocks = (uint64_t)ext2fs_blocks_count(fs->super);
    uint64_t blk_sz = (uint64_t)fs->blocksize;
    if (total_blocks == 0 || blk_sz == 0 || total_blocks > UINT64_MAX / blk_sz ||
        total_blocks * blk_sz > image_size) {
        uint64_t fs_bytes = (blk_sz > 0 && total_blocks <= UINT64_MAX / blk_sz) ? total_blocks * blk_sz : 0;
        set_err(
            "Rootfs image ext4 filesystem geometry (%llu bytes, %llu x %u B blocks) is truncated or inconsistent with image size (%llu bytes)",
            (unsigned long long)fs_bytes,
            (unsigned long long)total_blocks,
            (unsigned)fs->blocksize,
            (unsigned long long)image_size
        );
        ext2fs_close_free(&fs);
        return -1;
    }

    *out_fs = fs;
    return 0;
}

/*
 * Walk an absolute path without following symlinks at any component.
 * Return codes:
 *    0 = ok (regular file found; writes *out_ino and *out_inode)
 *    1 = absent (genuine EXT2_ET_FILE_NOT_FOUND along valid directories)
 *   -1 = invalid (trailing slash, intermediate component not a dir, or leaf not a regular file)
 *   -3 = unreadable (corrupt directory/inode or I/O error)
 */
static int lookup_regular_file_nofollow(
    ext2_filsys fs,
    const char *path,
    ext2_ino_t *out_ino,
    struct ext2_inode *out_inode
) {
    if (!path || path[0] == '\0') return -3;

    char *dir_buf = NULL;
    if (ext2fs_get_mem(fs->blocksize, &dir_buf) != 0) {
        set_err("Out of WASM heap allocating directory lookup buffer");
        return -3;
    }

    ext2_ino_t cur_ino = EXT2_ROOT_INO;
    const char *p = path;
    int saw_component = 0;

    while (*p != '\0') {
        while (*p == '/') p++;
        if (*p == '\0') {
            /* Trailing slash denotes a directory, never a regular file (ENOTDIR). */
            ext2fs_free_mem(&dir_buf);
            return -1;
        }
        const char *seg = p;
        while (*p != '\0' && *p != '/') p++;
        size_t seg_len = (size_t)(p - seg);
        if (seg_len == 0 || seg_len > 255) {
            ext2fs_free_mem(&dir_buf);
            return -1;
        }
        saw_component = 1;

        struct ext2_inode dir_inode;
        memset(&dir_inode, 0, sizeof(dir_inode));
        errcode_t rc = ext2fs_read_inode(fs, cur_ino, &dir_inode);
        if (rc) {
            ext2fs_free_mem(&dir_buf);
            return -3;
        }
        if (!LINUX_S_ISDIR(dir_inode.i_mode)) {
            ext2fs_free_mem(&dir_buf);
            return -1;
        }

        ext2_ino_t next_ino = 0;
        rc = ext2fs_lookup(fs, cur_ino, seg, (int)seg_len, dir_buf, &next_ino);
        if (rc == EXT2_ET_FILE_NOT_FOUND) {
            ext2fs_free_mem(&dir_buf);
            return 1;
        }
        if (rc != 0) {
            ext2fs_free_mem(&dir_buf);
            return -3;
        }
        cur_ino = next_ino;
    }

    ext2fs_free_mem(&dir_buf);
    if (!saw_component) return -1;

    struct ext2_inode leaf;
    memset(&leaf, 0, sizeof(leaf));
    if (ext2fs_read_inode(fs, cur_ino, &leaf) != 0) {
        return -3;
    }
    if (!LINUX_S_ISREG(leaf.i_mode)) {
        return -1;
    }
    if (out_ino) *out_ino = cur_ino;
    if (out_inode) *out_inode = leaf;
    return 0;
}

/*
 * Probe the ext4 rootfs image read-only for optional accelerator & Docker capabilities.
 * Accepts both current descriptive CLI names (tpu-ctl, mfc-encode, camera-ctl in /usr/local/bin
 * or FHS /usr/bin) and legacy v0.2.0 names (headless-tpu.py, headless-mfc-encode.py,
 * headless-camera.py), plus Tensor G5 WAVE6 VPU worker, and reports per-era presence bits so
 * callers can reject mismatched archive pins.
 * Bitmask return (>= 0 on success, < 0 on error):
 *   bit 0  (1):    TPU CLI present (tpu-ctl OR headless-tpu.py)
 *   bit 1  (2):    MFC encode CLI present (mfc-encode OR headless-mfc-encode.py)
 *   bit 2  (4):    Camera CLI present (camera-ctl OR headless-camera.py)
 *   bit 3  (8):    /usr/libexec/docker/cli-plugins/docker-compose exists
 *   bit 4  (16):   /usr/bin/docker exists
 *   bit 5  (32):   /usr/local/bin/tpu-ctl OR /usr/bin/tpu-ctl exists (descriptive layout)
 *   bit 6  (64):   /usr/local/bin/mfc-encode OR /usr/bin/mfc-encode exists (descriptive layout)
 *   bit 7  (128):  /usr/local/bin/camera-ctl OR /usr/bin/camera-ctl exists (descriptive layout)
 *   bit 8  (256):  /usr/local/bin/headless-tpu.py exists (legacy v0.2.x layout)
 *   bit 9  (512):  /usr/local/bin/headless-mfc-encode.py exists (legacy v0.2.x layout)
 *   bit 10 (1024): /usr/local/bin/headless-camera.py exists (legacy v0.2.x layout)
 *   bit 11 (2048): WAVE6 VPU worker exists (/usr/lib/headless-phone/vpu/ or /usr/local/lib/headless-vpu/)
 */
static int probe_regular_file(ext2_filsys fs, const char *path) {
    return lookup_regular_file_nofollow(fs, path, NULL, NULL) == 0 ? 1 : 0;
}

int32_t headless_probe_rootfs_capabilities(void) {
    clear_err();
    initialize_ext2_error_table();

    ext2_filsys fs = NULL;
    if (open_ro_and_validate_geometry(&fs) != 0) {
        return -1;
    }

    int32_t mask = 0;
    int tpu_new = probe_regular_file(fs, "/usr/local/bin/tpu-ctl") || probe_regular_file(fs, "/usr/bin/tpu-ctl");
    int mfc_new = probe_regular_file(fs, "/usr/local/bin/mfc-encode") || probe_regular_file(fs, "/usr/bin/mfc-encode");
    int cam_new = probe_regular_file(fs, "/usr/local/bin/camera-ctl") || probe_regular_file(fs, "/usr/bin/camera-ctl");
    int tpu_old = probe_regular_file(fs, "/usr/local/bin/headless-tpu.py");
    int mfc_old = probe_regular_file(fs, "/usr/local/bin/headless-mfc-encode.py");
    int cam_old = probe_regular_file(fs, "/usr/local/bin/headless-camera.py");
    int vpu_worker =
        probe_regular_file(fs, "/usr/lib/headless-phone/vpu/headless-vpu-worker") ||
        probe_regular_file(fs, "/usr/local/lib/headless-vpu/headless-vpu-worker");

    if (tpu_new || tpu_old) mask |= (1 << 0);
    if (mfc_new || mfc_old) mask |= (1 << 1);
    if (cam_new || cam_old) mask |= (1 << 2);
    if (probe_regular_file(fs, "/usr/libexec/docker/cli-plugins/docker-compose")) mask |= (1 << 3);
    if (probe_regular_file(fs, "/usr/bin/docker")) mask |= (1 << 4);
    if (tpu_new) mask |= (1 << 5);
    if (mfc_new) mask |= (1 << 6);
    if (cam_new) mask |= (1 << 7);
    if (tpu_old) mask |= (1 << 8);
    if (mfc_old) mask |= (1 << 9);
    if (cam_old) mask |= (1 << 10);
    if (vpu_worker) mask |= (1 << 11);

    ext2fs_close_free(&fs);
    return mask;
}

/*
 * Read a small regular file from the staged ext4 image via libext2fs without following symlinks.
 * Supports extent trees, direct/indirect blocks, inline_data, sparse holes, and unwritten extents.
 * Return codes:
 *    0 = ok (*out_len_ptr receives byte length, bytes copied to out_ptr)
 *    1 = absent (path does not exist)
 *   -1 = invalid (symlink, directory, special file, or non-directory ancestor)
 *   -2 = oversized (regular file larger than max_bytes)
 *   -3 = unreadable (corrupt directory/inode, short read, or I/O error)
 */
int32_t headless_read_regular_file(
    const char *path_ptr,
    uint32_t path_len,
    uint8_t *out_ptr,
    uint32_t max_bytes,
    uint32_t *out_len_ptr
) {
    clear_err();
    initialize_ext2_error_table();

    if (!path_ptr || path_len == 0 || path_len >= 4096u || !out_len_ptr) {
        set_err("Invalid arguments to headless_read_regular_file");
        return -3;
    }
    *out_len_ptr = 0;

    char path_buf[4096];
    for (uint32_t i = 0; i < path_len; i++) {
        if (path_ptr[i] == '\0') {
            set_err("Path contains embedded NUL byte");
            return -1;
        }
        path_buf[i] = path_ptr[i];
    }
    path_buf[path_len] = '\0';

    ext2_filsys fs = NULL;
    if (open_ro_and_validate_geometry(&fs) != 0) {
        return -3;
    }

    ext2_ino_t ino = 0;
    struct ext2_inode inode;
    int status = lookup_regular_file_nofollow(fs, path_buf, &ino, &inode);
    if (status != 0) {
        ext2fs_close_free(&fs);
        return status;
    }

    uint64_t fsize = EXT2_I_SIZE(&inode);
    if (fsize > (uint64_t)max_bytes) {
        ext2fs_close_free(&fs);
        return -2;
    }
    if (fsize == 0) {
        *out_len_ptr = 0;
        ext2fs_close_free(&fs);
        return 0;
    }
    if (!out_ptr) {
        ext2fs_close_free(&fs);
        return -3;
    }

    ext2_file_t e2_file = NULL;
    errcode_t rc = ext2fs_file_open(fs, ino, 0, &e2_file);
    if (rc) {
        set_err("ext2fs_file_open failed for '%s': %ld", path_buf, (long)rc);
        ext2fs_close_free(&fs);
        return -3;
    }

    uint32_t want = (uint32_t)fsize;
    uint32_t total_read = 0;
    while (total_read < want) {
        unsigned int got = 0;
        rc = ext2fs_file_read(e2_file, out_ptr + total_read, want - total_read, &got);
        if (rc || got == 0) {
            ext2fs_file_close(e2_file);
            ext2fs_close_free(&fs);
            set_err("ext2fs_file_read failed for '%s' (rc=%ld, got=%u/%u)", path_buf, (long)rc, total_read, want);
            return -3;
        }
        total_read += got;
    }

    ext2fs_file_close(e2_file);
    ext2fs_close_free(&fs);
    *out_len_ptr = total_read;
    return 0;
}

/*
 * Inject cloud-init NoCloud seed files into /var/lib/cloud/seed/nocloud/ with strict
 * permissions (0700 dir, 0644 meta-data, 0600 user-data & network-config, uid=0, gid=0),
 * remove stale network-config when net_len == 0, flush, and re-open read-only to verify
 * byte-for-byte content and inode metadata.
 *
 * Returns 0 on success, non-zero error code on failure (details via headless_last_error_ptr).
 */
int32_t headless_inject_nocloud_seed(
    const uint8_t *meta_ptr,
    uint32_t meta_len,
    const uint8_t *user_ptr,
    uint32_t user_len,
    const uint8_t *net_ptr,
    uint32_t net_len
) {
    clear_err();
    initialize_ext2_error_table();

    if (!meta_ptr || meta_len == 0 || !user_ptr || user_len == 0) {
        set_err("meta-data and user-data must be non-empty");
        return -1;
    }
    if (meta_len > 1024u * 1024u || user_len > 1024u * 1024u || net_len > 1024u * 1024u) {
        set_err("Seed file exceeds 1 MiB safety cap");
        return -2;
    }

    ext2_filsys fs = NULL;
    errcode_t rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_RW | EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &fs);
    if (rc) {
        set_err("ext2fs_open(RW) failed: %ld", (long)rc);
        return -3;
    }

    rc = validate_fs_clean(fs);
    if (rc) {
        ext2fs_close_free(&fs);
        return -4;
    }

    rc = ext2fs_read_bitmaps(fs);
    if (rc) {
        set_err("ext2fs_read_bitmaps failed: %ld", (long)rc);
        ext2fs_close_free(&fs);
        return -5;
    }

    ext2_ino_t var_ino = 0, lib_ino = 0, cloud_ino = 0, seed_ino = 0, nocloud_ino = 0;
    rc = ensure_dir(fs, EXT2_ROOT_INO, "var", 0, &var_ino);
    if (!rc) rc = ensure_dir(fs, var_ino, "lib", 0, &lib_ino);
    if (!rc) rc = ensure_dir(fs, lib_ino, "cloud", 0, &cloud_ino);
    if (!rc) rc = ensure_dir(fs, cloud_ino, "seed", 0, &seed_ino);
    if (!rc) rc = ensure_dir(fs, seed_ino, "nocloud", 0700, &nocloud_ino);
    if (rc) {
        ext2fs_close_free(&fs);
        return -6;
    }

    rc = write_seed_file(fs, nocloud_ino, "meta-data", meta_ptr, meta_len, 0644);
    if (!rc) rc = write_seed_file(fs, nocloud_ino, "user-data", user_ptr, user_len, 0600);
    if (!rc) {
        if (net_ptr && net_len > 0) {
            rc = write_seed_file(fs, nocloud_ino, "network-config", net_ptr, net_len, 0600);
        } else {
            rc = unlink_and_reclaim(fs, nocloud_ino, "network-config");
        }
    }
    if (rc) {
        /* Still flush cleanly or abort? Mark error and close; caller discards scratch image on non-zero return. */
        ext2fs_close_free(&fs);
        return -7;
    }

    rc = ext2fs_close_free(&fs);
    if (rc) {
        set_err("ext2fs_close_free(RW) flush failed: %ld", (long)rc);
        return -8;
    }

    /* Read-only re-open verification pass (mirrors tools/flash.py debugfs cat + stat checks). */
    rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &fs);
    if (rc) {
        set_err("Read-back ext2fs_open(RO) failed: %ld", (long)rc);
        return -9;
    }

    ext2_ino_t verify_dir = 0;
    rc = ext2fs_namei(fs, EXT2_ROOT_INO, EXT2_ROOT_INO, "/var/lib/cloud/seed/nocloud", &verify_dir);
    if (rc) {
        set_err("Read-back verify failed: /var/lib/cloud/seed/nocloud not found (%ld)", (long)rc);
        ext2fs_close_free(&fs);
        return -10;
    }

    struct ext2_inode dir_inode;
    memset(&dir_inode, 0, sizeof(dir_inode));
    rc = ext2fs_read_inode(fs, verify_dir, &dir_inode);
    if (rc) {
        set_err("Read-back verify failed: cannot stat /var/lib/cloud/seed/nocloud (rc=%ld)", (long)rc);
        ext2fs_close_free(&fs);
        return -11;
    }
    if (dir_inode.i_mode != (uint16_t)(LINUX_S_IFDIR | 0700u) ||
        inode_uid(dir_inode) != 0 ||
        inode_gid(dir_inode) != 0) {
        set_err("Read-back verify failed: /var/lib/cloud/seed/nocloud mode/owner invalid (0%o %u:%u)",
                (unsigned)dir_inode.i_mode, (unsigned)inode_uid(dir_inode), (unsigned)inode_gid(dir_inode));
        ext2fs_close_free(&fs);
        return -11;
    }

    rc = verify_seed_file(fs, verify_dir, "meta-data", meta_ptr, meta_len, 0644);
    if (!rc) rc = verify_seed_file(fs, verify_dir, "user-data", user_ptr, user_len, 0600);
    if (!rc) {
        if (net_ptr && net_len > 0) {
            rc = verify_seed_file(fs, verify_dir, "network-config", net_ptr, net_len, 0600);
        } else {
            ext2_ino_t stale = 0;
            errcode_t lrc = ext2fs_lookup(fs, verify_dir, "network-config", 14, NULL, &stale);
            if (lrc != EXT2_ET_FILE_NOT_FOUND) {
                set_err("Read-back verify failed: stale network-config still present");
                rc = EXT2_ET_FILE_EXISTS;
            }
        }
    }

    ext2fs_close_free(&fs);
    return rc ? -12 : 0;
}

/* -------------------------------------------------------------------------
 * Streaming First-Boot Package Staging API (bounded WASM memory: ~512 KiB)
 *
 * Streams arbitrarily large device/kernel packages (.deb / .pkg.tar.zst / .sig)
 * directly into /var/lib/headless-phone/firstboot-pkgs/ (0700, root:root)
 * without allocating full-file buffers in the 64 MiB WASM linear heap.
 * ------------------------------------------------------------------------- */

static ext2_filsys g_stage_fs = NULL;
static ext2_ino_t g_stage_dir_ino = 0;
static ext2_ino_t g_stage_file_ino = 0;
static ext2_file_t g_stage_file = NULL;
static uint64_t g_stage_file_bytes = 0;
static uint16_t g_stage_file_mode = 0644;
static char g_stage_file_name[204];

static ext2_filsys g_verify_fs = NULL;
static ext2_file_t g_verify_file = NULL;

static int is_valid_stage_basename(const char *name, uint32_t len) {
    if (!name || len == 0 || len > 200u) return 0;
    unsigned char c0 = (unsigned char)name[0];
    if (!((c0 >= 'A' && c0 <= 'Z') || (c0 >= 'a' && c0 <= 'z') || (c0 >= '0' && c0 <= '9'))) {
        return 0;
    }
    for (uint32_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)name[i];
        int ok =
            (c >= 'A' && c <= 'Z') ||
            (c >= 'a' && c <= 'z') ||
            (c >= '0' && c <= '9') ||
            c == '.' || c == '_' || c == '+' || c == '~' || c == '@' || c == '-';
        if (!ok) return 0;
    }
    return 1;
}

#define MAX_CLEAR_NAMES 64
struct clear_dir_ctx {
    char names[MAX_CLEAR_NAMES][204];
    int count;
    int error;
};

static int collect_stale_entry_cb(
    ext2_ino_t dir,
    int entry,
    struct ext2_dir_entry *dirent,
    int offset,
    int blocksize,
    char *buf,
    void *priv_data
) {
    (void)dir;
    (void)entry;
    (void)offset;
    (void)blocksize;
    (void)buf;
    struct clear_dir_ctx *ctx = (struct clear_dir_ctx *)priv_data;
    if (!dirent || dirent->inode == 0) return 0;
    unsigned int nlen = ext2fs_dirent_name_len(dirent);
    if (nlen == 1 && dirent->name[0] == '.') return 0;
    if (nlen == 2 && dirent->name[0] == '.' && dirent->name[1] == '.') return 0;
    if (nlen >= sizeof(ctx->names[0]) || ctx->count >= MAX_CLEAR_NAMES) {
        ctx->error = E2BIG;
        return DIRENT_ABORT;
    }
    memcpy(ctx->names[ctx->count], dirent->name, nlen);
    ctx->names[ctx->count][nlen] = '\0';
    ctx->count++;
    return 0;
}

void headless_stage_abort(void) {
    if (g_stage_file) {
        (void)ext2fs_file_close(g_stage_file);
        g_stage_file = NULL;
    }
    if (g_stage_fs && g_stage_file_ino != 0 && g_stage_file_name[0] != '\0') {
        (void)ext2fs_unlink(g_stage_fs, g_stage_dir_ino, g_stage_file_name, g_stage_file_ino, 0);
        (void)reclaim_inode(g_stage_fs, g_stage_file_ino);
    }
    g_stage_file_ino = 0;
    g_stage_file_bytes = 0;
    g_stage_file_name[0] = '\0';
    g_stage_dir_ino = 0;
    if (g_stage_fs) {
        ext2fs_free(g_stage_fs);
        g_stage_fs = NULL;
    }
}

int32_t headless_stage_begin(void) {
    clear_err();
    initialize_ext2_error_table();
    headless_stage_abort();

    errcode_t rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_RW | EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &g_stage_fs);
    if (rc) {
        set_err("stage_begin: ext2fs_open(RW) failed: %ld", (long)rc);
        g_stage_fs = NULL;
        return -1;
    }
    rc = validate_fs_clean(g_stage_fs);
    if (rc) {
        headless_stage_abort();
        return -2;
    }
    rc = ext2fs_read_bitmaps(g_stage_fs);
    if (rc) {
        set_err("stage_begin: ext2fs_read_bitmaps failed: %ld", (long)rc);
        headless_stage_abort();
        return -3;
    }

    ext2_ino_t var_ino = 0, lib_ino = 0, hp_ino = 0, pkgs_ino = 0;
    rc = ensure_dir(g_stage_fs, EXT2_ROOT_INO, "var", 0, &var_ino);
    if (!rc) rc = ensure_dir(g_stage_fs, var_ino, "lib", 0, &lib_ino);
    if (!rc) rc = ensure_dir(g_stage_fs, lib_ino, "headless-phone", 0755, &hp_ino);
    if (!rc) rc = ensure_dir(g_stage_fs, hp_ino, "firstboot-pkgs", 0700, &pkgs_ino);
    if (rc) {
        headless_stage_abort();
        return -4;
    }

    /* Clear any stale files in firstboot-pkgs so re-staging is clean. */
    struct clear_dir_ctx ctx;
    memset(&ctx, 0, sizeof(ctx));
    rc = ext2fs_dir_iterate2(g_stage_fs, pkgs_ino, 0, NULL, collect_stale_entry_cb, &ctx);
    if (rc || ctx.error) {
        set_err("stage_begin: failed to list existing firstboot-pkgs entries (rc=%ld, err=%d)", (long)rc, ctx.error);
        headless_stage_abort();
        return -5;
    }
    for (int i = 0; i < ctx.count; i++) {
        rc = unlink_and_reclaim(g_stage_fs, pkgs_ino, ctx.names[i]);
        if (rc) {
            headless_stage_abort();
            return -6;
        }
    }

    g_stage_dir_ino = pkgs_ino;
    return 0;
}

int32_t headless_stage_file_open(const char *name_ptr, uint32_t name_len, uint32_t mode_perm) {
    clear_err();
    if (!g_stage_fs || g_stage_dir_ino == 0) {
        set_err("stage_file_open: no active staging session");
        return -1;
    }
    if (g_stage_file != NULL || g_stage_file_ino != 0) {
        set_err("stage_file_open: previous staged file is still open");
        return -2;
    }
    if (!is_valid_stage_basename(name_ptr, name_len)) {
        set_err("stage_file_open: invalid staged filename");
        return -3;
    }

    char name[204];
    memcpy(name, name_ptr, name_len);
    name[name_len] = '\0';

    errcode_t rc = unlink_and_reclaim(g_stage_fs, g_stage_dir_ino, name);
    if (rc) return -4;

    uint16_t perm = (uint16_t)(mode_perm & 07777u);
    if (perm == 0) perm = 0644;

    ext2_ino_t new_ino = 0;
    rc = ext2fs_new_inode(g_stage_fs, g_stage_dir_ino, (mode_t)(LINUX_S_IFREG | perm), 0, &new_ino);
    if (rc) {
        set_err("stage_file_open: ext2fs_new_inode(%s) failed: %ld", name, (long)rc);
        return -5;
    }

    rc = ext2fs_link(g_stage_fs, g_stage_dir_ino, name, new_ino, EXT2_FT_REG_FILE);
    if (rc == EXT2_ET_DIR_NO_SPACE) {
        rc = ext2fs_expand_dir(g_stage_fs, g_stage_dir_ino);
        if (!rc) rc = ext2fs_link(g_stage_fs, g_stage_dir_ino, name, new_ino, EXT2_FT_REG_FILE);
    }
    if (rc) {
        set_err("stage_file_open: ext2fs_link(%s) failed: %ld", name, (long)rc);
        return -6;
    }

    ext2fs_inode_alloc_stats2(g_stage_fs, new_ino, +1, 0);

    struct ext2_inode inode;
    memset(&inode, 0, sizeof(inode));
    inode.i_mode = (uint16_t)(LINUX_S_IFREG | perm);
    inode.i_uid = 0;
    inode.i_gid = 0;
    ext2fs_set_i_uid_high(inode, 0);
    ext2fs_set_i_gid_high(inode, 0);
    inode.i_links_count = 1;
    time_t now = g_stage_fs->now ? g_stage_fs->now : 1764800000;
    ext2fs_inode_xtime_set(&inode, i_atime, now);
    ext2fs_inode_xtime_set(&inode, i_ctime, now);
    ext2fs_inode_xtime_set(&inode, i_mtime, now);

    rc = ext2fs_inode_size_set(g_stage_fs, &inode, 0);
    if (!rc) {
        if (ext2fs_has_feature_extents(g_stage_fs->super)) {
            ext2_extent_handle_t handle = NULL;
            inode.i_flags &= ~EXT4_EXTENTS_FL;
            rc = ext2fs_extent_open2(g_stage_fs, new_ino, &inode, &handle);
            if (!rc) ext2fs_extent_free(handle);
        }
    }
    if (!rc) rc = ext2fs_write_new_inode(g_stage_fs, new_ino, &inode);
    if (rc) {
        set_err("stage_file_open: inode init(%s) failed: %ld", name, (long)rc);
        (void)ext2fs_unlink(g_stage_fs, g_stage_dir_ino, name, new_ino, 0);
        (void)reclaim_inode(g_stage_fs, new_ino);
        return -7;
    }

    rc = ext2fs_file_open(g_stage_fs, new_ino, EXT2_FILE_WRITE, &g_stage_file);
    if (rc) {
        set_err("stage_file_open: ext2fs_file_open(%s) failed: %ld", name, (long)rc);
        g_stage_file = NULL;
        (void)ext2fs_unlink(g_stage_fs, g_stage_dir_ino, name, new_ino, 0);
        (void)reclaim_inode(g_stage_fs, new_ino);
        return -8;
    }

    g_stage_file_ino = new_ino;
    g_stage_file_bytes = 0;
    g_stage_file_mode = perm;
    memcpy(g_stage_file_name, name, name_len + 1);
    return 0;
}

int32_t headless_stage_file_write(const uint8_t *chunk_ptr, uint32_t chunk_len) {
    clear_err();
    if (!g_stage_fs || !g_stage_file) {
        set_err("stage_file_write: no open staged file");
        return -1;
    }
    if (chunk_len == 0) return 0;
    if (!chunk_ptr) {
        set_err("stage_file_write: null chunk pointer");
        return -2;
    }

    uint32_t offset = 0;
    while (offset < chunk_len) {
        unsigned int written = 0;
        errcode_t rc = ext2fs_file_write(g_stage_file, chunk_ptr + offset, chunk_len - offset, &written);
        if (rc || written == 0) {
            set_err(
                "stage_file_write(%s) failed (rc=%ld, wrote=%u/%u)",
                g_stage_file_name,
                (long)rc,
                offset,
                chunk_len
            );
            return -3;
        }
        offset += written;
        g_stage_file_bytes += written;
    }
    return 0;
}

int32_t headless_stage_file_close(void) {
    clear_err();
    if (!g_stage_fs || !g_stage_file || g_stage_file_ino == 0) {
        set_err("stage_file_close: no open staged file");
        return -1;
    }

    errcode_t rc = ext2fs_file_close(g_stage_file);
    g_stage_file = NULL;
    if (rc) {
        set_err("stage_file_close(%s): ext2fs_file_close failed: %ld", g_stage_file_name, (long)rc);
        return -2;
    }

    struct ext2_inode inode;
    rc = ext2fs_read_inode(g_stage_fs, g_stage_file_ino, &inode);
    if (!rc) {
        inode.i_mode = (uint16_t)(LINUX_S_IFREG | (g_stage_file_mode & 07777u));
        inode.i_uid = 0;
        inode.i_gid = 0;
        ext2fs_set_i_uid_high(inode, 0);
        ext2fs_set_i_gid_high(inode, 0);
        rc = ext2fs_inode_size_set(g_stage_fs, &inode, (ext2_off64_t)g_stage_file_bytes);
        if (!rc) rc = ext2fs_write_inode(g_stage_fs, g_stage_file_ino, &inode);
    }
    if (rc) {
        set_err("stage_file_close(%s): finalize inode failed: %ld", g_stage_file_name, (long)rc);
        return -3;
    }

    g_stage_file_ino = 0;
    g_stage_file_bytes = 0;
    g_stage_file_name[0] = '\0';
    return 0;
}

int32_t headless_stage_finish(void) {
    clear_err();
    if (!g_stage_fs) {
        set_err("stage_finish: no active staging session");
        return -1;
    }
    if (g_stage_file != NULL || g_stage_file_ino != 0) {
        set_err("stage_finish: staged file still open");
        return -2;
    }
    errcode_t rc = ext2fs_close_free(&g_stage_fs);
    g_stage_fs = NULL;
    g_stage_dir_ino = 0;
    if (rc) {
        set_err("stage_finish: ext2fs_close_free(RW) failed: %ld", (long)rc);
        return -3;
    }
    return 0;
}

void headless_stage_verify_close(void) {
    if (g_verify_file) {
        (void)ext2fs_file_close(g_verify_file);
        g_verify_file = NULL;
    }
    if (g_verify_fs) {
        (void)ext2fs_close_free(&g_verify_fs);
        g_verify_fs = NULL;
    }
}

int32_t headless_stage_verify_open(
    const char *name_ptr,
    uint32_t name_len,
    uint32_t expected_size_lo,
    uint32_t expected_size_hi,
    uint32_t expected_mode_perm
) {
    clear_err();
    initialize_ext2_error_table();
    headless_stage_verify_close();

    if (!is_valid_stage_basename(name_ptr, name_len)) {
        set_err("stage_verify_open: invalid filename");
        return -1;
    }
    char name[204];
    memcpy(name, name_ptr, name_len);
    name[name_len] = '\0';

    errcode_t rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &g_verify_fs);
    if (rc) {
        set_err("stage_verify_open: ext2fs_open(RO) failed: %ld", (long)rc);
        g_verify_fs = NULL;
        return -2;
    }

    ext2_ino_t dir_ino = 0;
    rc = ext2fs_namei(g_verify_fs, EXT2_ROOT_INO, EXT2_ROOT_INO, "/var/lib/headless-phone/firstboot-pkgs", &dir_ino);
    if (rc) {
        set_err("stage_verify_open: /var/lib/headless-phone/firstboot-pkgs missing (%ld)", (long)rc);
        headless_stage_verify_close();
        return -3;
    }
    struct ext2_inode dir_inode;
    rc = ext2fs_read_inode(g_verify_fs, dir_ino, &dir_inode);
    if (rc) {
        set_err("stage_verify_open: failed to read firstboot-pkgs inode (%ld)", (long)rc);
        headless_stage_verify_close();
        return -4;
    }
    if (dir_inode.i_mode != (uint16_t)(LINUX_S_IFDIR | 0700u) || inode_uid(dir_inode) != 0 || inode_gid(dir_inode) != 0) {
        set_err("stage_verify_open: firstboot-pkgs mode/owner invalid (0%o %u:%u)",
                (unsigned)dir_inode.i_mode, (unsigned)inode_uid(dir_inode), (unsigned)inode_gid(dir_inode));
        headless_stage_verify_close();
        return -4;
    }

    ext2_ino_t file_ino = 0;
    rc = ext2fs_lookup(g_verify_fs, dir_ino, name, (int)name_len, NULL, &file_ino);
    if (rc) {
        set_err("stage_verify_open: '%s' not found (%ld)", name, (long)rc);
        headless_stage_verify_close();
        return -5;
    }

    struct ext2_inode finode;
    rc = ext2fs_read_inode(g_verify_fs, file_ino, &finode);
    if (rc) {
        set_err("stage_verify_open: cannot stat '%s' (%ld)", name, (long)rc);
        headless_stage_verify_close();
        return -6;
    }

    uint16_t want_mode = (uint16_t)(LINUX_S_IFREG | (expected_mode_perm & 07777u));
    uint64_t expected_size = ((uint64_t)expected_size_hi << 32) | (uint64_t)expected_size_lo;
    if (finode.i_mode != want_mode) {
        set_err("stage_verify_open: mode mismatch for '%s' (got 0%o, want 0%o)", name, (unsigned)finode.i_mode, (unsigned)want_mode);
        headless_stage_verify_close();
        return -7;
    }
    if (inode_uid(finode) != 0 || inode_gid(finode) != 0) {
        set_err("stage_verify_open: owner mismatch for '%s' (%u:%u)", name, (unsigned)inode_uid(finode), (unsigned)inode_gid(finode));
        headless_stage_verify_close();
        return -8;
    }
    if (EXT2_I_SIZE(&finode) != expected_size) {
        set_err("stage_verify_open: size mismatch for '%s' (got %llu, want %llu)",
                name, (unsigned long long)EXT2_I_SIZE(&finode), (unsigned long long)expected_size);
        headless_stage_verify_close();
        return -9;
    }

    rc = ext2fs_file_open(g_verify_fs, file_ino, 0, &g_verify_file);
    if (rc) {
        set_err("stage_verify_open: ext2fs_file_open(%s, RO) failed: %ld", name, (long)rc);
        g_verify_file = NULL;
        headless_stage_verify_close();
        return -10;
    }
    return 0;
}

int32_t headless_stage_verify_read(uint8_t *dst_ptr, uint32_t max_len) {
    clear_err();
    if (!g_verify_fs || !g_verify_file) {
        set_err("stage_verify_read: no active verify file");
        return -1;
    }
    if (!dst_ptr || max_len == 0 || max_len > 0x7fffffffu) {
        set_err("stage_verify_read: invalid buffer");
        return -2;
    }
    unsigned int got = 0;
    errcode_t rc = ext2fs_file_read(g_verify_file, dst_ptr, max_len, &got);
    if (rc) {
        set_err("stage_verify_read: ext2fs_file_read failed: %ld", (long)rc);
        return -3;
    }
    return (int32_t)got;
}
