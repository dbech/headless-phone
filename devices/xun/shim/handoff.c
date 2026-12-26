// SPDX-License-Identifier: GPL-2.0-only
/*
 * What our kernel needs from the bootloader's DTB, copied into our own:
 *
 *  - the RAM map (/memory reg). It differs between the 4/6/8 GB models, and it
 *    leaves out memory that belongs to the secure firmware. Linux using that
 *    memory hangs a CPU for good, typically minutes into a heavy load.
 *  - the bootconfig at the end of the bootloader's ramdisk (active slot etc.),
 *    appended to our initrd.
 *
 * Runs with the MMU off, so only aligned accesses (-mstrict-align); no libc.
 */
typedef unsigned int u32;
typedef unsigned long u64;
typedef unsigned char u8;

#define FDT_MAGIC	0xd00dfeed
#define BC_MAGIC	"#BOOTCONFIG\n"
#define BC_MAGIC_LEN	12
#define BC_MAX		0x8000

static u32 be32(const u8 *p)
{
	return (u32)p[0] << 24 | p[1] << 16 | p[2] << 8 | p[3];
}

static u64 be64(const u8 *p)
{
	return (u64)be32(p) << 32 | be32(p + 4);
}

static void put_be64(u8 *p, u64 v)
{
	int i;

	for (i = 7; i >= 0; i--, v >>= 8)
		p[i] = v;
}

/* s matches name; at a node, a unit address may follow */
static int match(const u8 *s, const char *name, int node)
{
	while (*name)
		if (*s++ != (u8)*name++)
			return 0;
	return !*s || (node && *s == '@');
}

/* property of a node directly under the root */
static u8 *find_prop(u8 *fdt, const char *node, const char *prop, u32 *len)
{
	u8 *p, *end, *str;
	int depth = 0, in = 0;

	if (!fdt || be32(fdt) != FDT_MAGIC)
		return 0;
	p = fdt + be32(fdt + 8);
	str = fdt + be32(fdt + 12);
	end = p + be32(fdt + 36);
	while (p < end) {
		u32 tok = be32(p), l;

		p += 4;
		if (tok == 1) {			/* FDT_BEGIN_NODE */
			if (++depth == 2)
				in = match(p, node, 1);
			for (l = 0; p[l]; l++)
				;
			p += (l + 4) & ~3u;
		} else if (tok == 2) {		/* FDT_END_NODE */
			if (depth-- == 2)
				in = 0;
		} else if (tok == 3) {		/* FDT_PROP */
			l = be32(p);
			if (in && depth == 2 && match(str + be32(p + 4), prop, 0)) {
				*len = l;
				return p + 8;
			}
			p += 8 + ((l + 3) & ~3u);
		} else if (tok != 4) {		/* FDT_NOP */
			return 0;
		}
	}
	return 0;
}

/* 0 if copied, else our DTB keeps its own map: only what every model has */
int copy_memory(u8 *abl, u8 *ours)
{
	u32 al = 0, ol = 0, i;
	u8 *a = find_prop(abl, "memory", "reg", &al);
	u8 *o = find_prop(ours, "memory", "reg", &ol);
	u64 total = 0;

	if (!a || !o || !al || al % 16 || al > ol)
		return 1;
	for (i = 0; i < al; i += 16)
		total += be64(a + i + 8);
	if (!total)
		return 1;
	for (i = 0; i < ol; i++)	/* Linux ignores zero-sized entries */
		o[i] = i < al ? a[i] : 0;
	return 0;
}

static int is_magic(const u8 *p)
{
	int i;

	for (i = 0; i < BC_MAGIC_LEN; i++)
		if (p[i] != (u8)BC_MAGIC[i])
			return 0;
	return 1;
}

/* returns the new end of the initrd */
u8 *copy_bootconfig(u8 *abl, u8 *ours, u8 *rd_end)
{
	u32 l, size, i;
	u8 *ap = find_prop(abl, "chosen", "linux,initrd-end", &l);
	u8 *op, *src;

	if (!ap || (l != 4 && l != 8))
		return rd_end;
	src = (u8 *)(l == 8 ? be64(ap) : be32(ap));
	op = find_prop(ours, "chosen", "linux,initrd-end", &l);
	if (!src || !op || l != 8)
		return rd_end;
	/*
	 * data, u32 size, u32 checksum (little endian), magic; like Linux, allow
	 * for up to 3 bytes of padding. The size need not be a multiple of 4.
	 */
	for (i = 0; ; i++, src--) {
		if (i == 4)
			return rd_end;
		if (is_magic(src - BC_MAGIC_LEN))
			break;
	}
	src -= BC_MAGIC_LEN + 8;
	size = src[0] | src[1] << 8 | src[2] << 16 | (u32)src[3] << 24;
	if (!size || size > BC_MAX)
		return rd_end;
	src -= size;
	size += 8 + BC_MAGIC_LEN;
	for (i = 0; i < size; i++)
		rd_end[i] = src[i];
	put_be64(op, (u64)(rd_end + size));
	return rd_end + size;
}
