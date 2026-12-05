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
 * Probe the ext4 rootfs image read-only for optional accelerator & Docker capabilities.
 * Accepts both current descriptive CLI names (tpu-ctl, mfc-encode, camera-ctl) and
 * legacy v0.2.0 names (headless-tpu.py, headless-mfc-encode.py, headless-camera.py),
 * and reports per-era presence bits so callers can reject mismatched archive pins.
 * Bitmask return (>= 0 on success, < 0 on error):
 *   bit 0  (1):    TPU CLI present (tpu-ctl OR headless-tpu.py)
 *   bit 1  (2):    MFC encode CLI present (mfc-encode OR headless-mfc-encode.py)
 *   bit 2  (4):    Camera CLI present (camera-ctl OR headless-camera.py)
 *   bit 3  (8):    /usr/libexec/docker/cli-plugins/docker-compose exists
 *   bit 4  (16):   /usr/bin/docker exists
 *   bit 5  (32):   /usr/local/bin/tpu-ctl exists (descriptive layout)
 *   bit 6  (64):   /usr/local/bin/mfc-encode exists (descriptive layout)
 *   bit 7  (128):  /usr/local/bin/camera-ctl exists (descriptive layout)
 *   bit 8  (256):  /usr/local/bin/headless-tpu.py exists (legacy v0.2.x layout)
 *   bit 9  (512):  /usr/local/bin/headless-mfc-encode.py exists (legacy v0.2.x layout)
 *   bit 10 (1024): /usr/local/bin/headless-camera.py exists (legacy v0.2.x layout)
 */
static int probe_regular_file(ext2_filsys fs, const char *path) {
    ext2_ino_t ino = 0;
    if (ext2fs_namei(fs, EXT2_ROOT_INO, EXT2_ROOT_INO, path, &ino) == 0) {
        struct ext2_inode inode;
        if (ext2fs_read_inode(fs, ino, &inode) == 0 && LINUX_S_ISREG(inode.i_mode)) {
            return 1;
        }
    }
    return 0;
}

int32_t headless_probe_rootfs_capabilities(void) {
    clear_err();
    initialize_ext2_error_table();

    ext2_filsys fs = NULL;
    errcode_t rc = ext2fs_open("/userdata.ext4", EXT2_FLAG_64BITS, 0, 0, opfs_io_manager, &fs);
    if (rc) {
        set_err("Failed to open ext4 image for capability probe: %ld", (long)rc);
        return -1;
    }

    int32_t mask = 0;
    int tpu_new = probe_regular_file(fs, "/usr/local/bin/tpu-ctl");
    int mfc_new = probe_regular_file(fs, "/usr/local/bin/mfc-encode");
    int cam_new = probe_regular_file(fs, "/usr/local/bin/camera-ctl");
    int tpu_old = probe_regular_file(fs, "/usr/local/bin/headless-tpu.py");
    int mfc_old = probe_regular_file(fs, "/usr/local/bin/headless-mfc-encode.py");
    int cam_old = probe_regular_file(fs, "/usr/local/bin/headless-camera.py");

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

    ext2fs_close_free(&fs);
    return mask;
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
    rc = ext2fs_read_inode(fs, verify_dir, &dir_inode);
    if (rc || dir_inode.i_mode != (uint16_t)(LINUX_S_IFDIR | 0700u) || dir_inode.i_uid != 0 || dir_inode.i_gid != 0) {
        set_err("Read-back verify failed: /var/lib/cloud/seed/nocloud mode/owner invalid (0%o %u:%u)",
                (unsigned)dir_inode.i_mode, (unsigned)dir_inode.i_uid, (unsigned)dir_inode.i_gid);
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
