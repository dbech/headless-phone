/*
 * Binary ABI definitions for Chips&Media WAVE6770 VPU driver library
 * (/vendor/lib64/libgc2_vdi_vpu.so) on Google Tensor G5 (lga / rango).
 *
 * All struct sizes, field offsets, enum values, and calling conventions
 * match the runtime library on read-only /vendor/lib64 — zero vendor
 * headers or proprietary blobs required at build time.
 *
 * License: AGPL-3.0-only
 */

#ifndef HEADLESS_VPU_ABI_H
#define HEADLESS_VPU_ABI_H

#include <stddef.h>
#include <stdint.h>

/* Return codes (RetCode) */
#define VPU_RETCODE_SUCCESS                    0
#define VPU_RETCODE_FAILURE                    1
#define VPU_RETCODE_INVALID_HANDLE             2
#define VPU_RETCODE_INVALID_PARAM              3
#define VPU_RETCODE_INSUFFICIENT_FRAME_BUFFERS 8
#define VPU_RETCODE_CALLED_BEFORE              12
#define VPU_RETCODE_NOT_INITIALIZED            13
#define VPU_RETCODE_FRAME_NOT_COMPLETE         15
#define VPU_RETCODE_NOT_SUPPORTED_FEATURE      19
#define VPU_RETCODE_MEMORY_ACCESS_VIOLATION    26

/* Product IDs */
#define VPU_PRODUCT_ID_WAVE677                 3

/* CodStd (bitstreamFormat) */
#define VPU_STD_AVC                            0
#define VPU_STD_HEVC                           12
#define VPU_STD_VP9                            13
#define VPU_STD_AV1                            16

/* FrameBufferFormat */
#define VPU_FORMAT_420                         0
#define VPU_FORMAT_420_P10_16BIT_MSB           5
#define VPU_FORMAT_420_P10_16BIT_LSB           6

/* TiledMapType */
#define VPU_LINEAR_FRAME_MAP                   0
#define VPU_COMPRESSED_FRAME_MAP               18 /* 0x12 */

/* Endianness (converted via vdi_convert_endian -> 128-bit LE) */
#define VPU_ENDIAN_128BIT_LE                   16

/* Bitstream mode */
#define VPU_BS_MODE_PIC_END                    2

/* Aux buffer types (AuxBufferType) */
#define VPU_AUX_FBC_Y_TBL                      0
#define VPU_AUX_FBC_C_TBL                      1
#define VPU_AUX_MV_COL                         2
#define VPU_AUX_AV1_CDF                        3
#define VPU_AUX_VP9_PROB                       4
#define VPU_AUX_PRE_ENT                        5
#define VPU_AUX_SUB_SAMPLE                     6

/* VDI DMA memory types (vdi_buf_info_t.mem_type) */
#define VDI_MEM_DEC_WORK                       0x01
#define VDI_MEM_DEC_FBC                        0x02
#define VDI_MEM_DEC_FBC_Y_TBL                  0x03
#define VDI_MEM_DEC_FBC_C_TBL                  0x04
#define VDI_MEM_DEC_MV_COL                     0x08
#define VDI_MEM_DEC_AV1_CDF                    0x09
#define VDI_MEM_DEC_VP9_PROB                   0x0a
#define VDI_MEM_DEC_TEMP                       0x0d
#define VDI_MEM_LINEAR_CPU                     0x0f /* auto-mmap()ed by vdi_allocate_dma_memory */
#define VDI_MEM_ENC_WORK                       0x11
#define VDI_MEM_ENC_FBC                        0x12
#define VDI_MEM_ENC_FBC_Y_TBL                  0x13
#define VDI_MEM_ENC_FBC_C_TBL                  0x14
#define VDI_MEM_ENC_MV_COL                     0x18
#define VDI_MEM_ENC_AV1_CDF                    0x19
#define VDI_MEM_ENC_SUB_SAMPLE                 0x1a
#define VDI_MEM_ENC_TEMP                       0x1c
#define VDI_MEM_ENC_AR                         0x1d

/* WAVE6 interrupt reason bits */
#define VPU_INT_DEC_INIT_SEQ                   0x0040
#define VPU_INT_PIC_DONE                       0x0100 /* ENC_PIC or DEC_PIC */
#define VPU_INT_ENC_INIT_SEQ                   0x0200 /* or ENC_SET_PARAM */
#define VPU_INT_DEC_UPDATE_FB                  0x0800
#define VPU_INT_BSBUF_FULL                     0x8000

/* GiveCommand IDs */
#define VPU_ENC_PUT_VIDEO_HEADER               0x2d /* 45 */
#define VPU_ENC_GET_QUEUE_STATUS               0x3a /* 58 */
#define VPU_DEC_GET_QUEUE_STATUS               0x3e /* 62 */
#define VPU_GET_ASYNC_CLOSE                    0x42 /* 66 */

/* Header types for VPU_ENC_PUT_VIDEO_HEADER */
#define VPU_HDR_AVC_SPS_PPS                    0x18 /* 24 */
#define VPU_HDR_HEVC_VPS_SPS_PPS               0x1c /* 28 */

/* GOP presets (Wave6) */
#define VPU_GOP_PRESET_ALL_I                   1
#define VPU_GOP_PRESET_LOW_DELAY_P             9 /* IPPP..., zero B-frames */

/* H.264 / HEVC / AV1 profile IDC values */
#define VPU_AVC_PROFILE_BASELINE               66
#define VPU_AVC_PROFILE_MAIN                   77
#define VPU_AVC_PROFILE_HIGH                   100
#define VPU_HEVC_PROFILE_MAIN                  1
#define VPU_AV1_PROFILE_MAIN                   0

/* Buffer sizes matching GC2EncComp / GC2DecComp */
#define VPU_ENC_WORK_BUF_SIZE                  0x140000UL /* 1.25 MiB */
#define VPU_ENC_TEMP_BUF_SIZE                  0x900000UL /* 9 MiB */
#define VPU_ENC_AR_BUF_SIZE                    0x001000UL /* 4 KiB */
#define VPU_DEC_WORK_BUF_SIZE                  0x280000UL /* 2.5 MiB */
#define VPU_DEC_TEMP_BUF_SIZE                  0x900000UL /* 9 MiB */

/* DMA-BUF sync ioctl (standard Linux UAPI) */
#define DMA_BUF_IOCTL_SYNC                     0x40086200UL
#define DMA_BUF_SYNC_READ                      (1ULL << 0)
#define DMA_BUF_SYNC_WRITE                     (2ULL << 0)
#define DMA_BUF_SYNC_RW                        (DMA_BUF_SYNC_READ | DMA_BUF_SYNC_WRITE)
#define DMA_BUF_SYNC_START                     (0ULL << 2)
#define DMA_BUF_SYNC_END                       (1ULL << 2)

/* VPU_Init parameter (24 bytes, passed by value in AAPCS64 via x0) */
typedef struct {
    uint32_t f0;
    uint32_t f1;
    uint32_t f2;
    uint32_t f3; /* set to 1 */
    uint64_t f4;
} vpu_init_param_t;

/* DMA buffer descriptor (48 bytes) */
typedef struct {
    uint64_t size;
    int32_t  fd;
    int32_t  pad0;
    uint64_t phys_addr; /* SMMU IOVA */
    uint64_t base;
    uint64_t virt_addr; /* CPU mapping (auto-filled for VDI_MEM_LINEAR_CPU) */
    uint32_t cached;
    uint32_t pad1;
} vpu_buffer_t;

/* VDI buffer allocation metadata (12 bytes) */
typedef struct {
    int32_t inst_idx;  /* -1 before open, handle->instIndex after open */
    int32_t mem_type;
    int32_t is_secure; /* 0 */
} vdi_buf_info_t;

/* Rectangle (16 bytes) */
typedef struct {
    int32_t left;
    int32_t top;
    int32_t right;
    int32_t bottom;
} vpu_rect_t;

/* Aux buffer size query for encoder (20 bytes) */
typedef struct {
    int32_t width;
    int32_t height;
    int32_t aux_type;
    int32_t mirror;
    int32_t rot_angle;
} vpu_enc_aux_size_info_t;

/* Single aux buffer entry (24 bytes) */
typedef struct {
    uint32_t index;
    uint32_t pad;
    uint64_t size;
    uint64_t addr;
} vpu_aux_buf_t;

/* Aux buffer registration descriptor (24 bytes) */
typedef struct {
    uint32_t       num;
    uint32_t       pad0;
    vpu_aux_buf_t *buf_array;
    uint32_t       type;
    uint32_t       pad1;
} vpu_aux_buf_info_t;

/* FrameBuffer (136 bytes = 0x88) */
typedef struct {
    uint64_t buf_y;           /* +0 */
    uint64_t buf_cb;          /* +8 */
    uint64_t buf_cr;          /* +16 (-1 for NV12 / compressed) */
    int32_t  buf_y_size;      /* +24 */
    int32_t  buf_cb_size;     /* +28 */
    int32_t  buf_cr_size;     /* +32 */
    int32_t  cbcr_interleave; /* +36 (1 for NV12) */
    int32_t  nv21;            /* +40 (0 for NV12) */
    int32_t  endian;          /* +44 (16) */
    int32_t  my_index;        /* +48 */
    int32_t  map_type;        /* +52 (0=linear, 18=compressed FBC) */
    int32_t  stride;          /* +56 */
    int32_t  width;           /* +60 */
    int32_t  height;          /* +64 */
    int32_t  pad68;           /* +68 */
    uint64_t size;            /* +72 */
    int32_t  luma_bit_depth;  /* +80 (8) */
    int32_t  chroma_bit_depth;/* +84 (8) */
    int32_t  format;          /* +88 (0=FORMAT_420) */
    int32_t  pad92;           /* +92 */
    int32_t  seq_no;          /* +96 */
    int32_t  update_fb_info;  /* +100 (1) */
    int32_t  pad104;          /* +104 */
    int32_t  chroma_idc;      /* +108 */
    uint8_t  reserved[24];    /* +112..+135 */
} vpu_frame_buffer_t;

/* FrameBufferAllocInfo for VPU_DecAllocateFrameBuffer (52+ bytes -> 64 bytes) */
typedef struct {
    int32_t map_type;         /* +0 (18 = compressed) */
    int32_t num;              /* +4 (1) */
    int32_t type;             /* +8 (0 = FB_TYPE_CODEC) */
    int32_t format;           /* +12 (0 = FORMAT_420) */
    int32_t stride;           /* +16 */
    int32_t pad20;            /* +20 */
    int32_t height;           /* +24 */
    int32_t size;             /* +28 */
    int32_t luma_bit_depth;   /* +32 */
    int32_t chroma_bit_depth; /* +36 */
    int32_t endian;           /* +40 (16) */
    int32_t cbcr_interleave;  /* +44 (1) */
    int32_t nv21;             /* +48 (0) */
    int32_t pad52[3];
} vpu_fb_alloc_info_t;

/* EncHeaderParam for VPU_EncGiveCommand(VPU_ENC_PUT_VIDEO_HEADER) */
typedef struct {
    uint64_t buf;         /* +0 IOVA */
    uint64_t size;        /* +8 in: capacity, out: written size */
    uint32_t header_type; /* +16 (0x18 AVC, 0x1c HEVC) */
    uint32_t pad[3];
} vpu_enc_header_param_t;

/* Opaque byte-backed buffers for large WAVE6 structs (exact offsets verified from binary) */
#define VPU_ENC_OPEN_PARAM_SIZE   0x4960 /* 18784 */
#define VPU_ENC_INIT_INFO_SIZE    0x0100 /* 256 */
#define VPU_ENC_PARAM_SIZE        0x0180 /* 384 (GC2EncComp zeroes 312B) */
#define VPU_ENC_OUT_INFO_SIZE     0x0300 /* 768 (GC2EncComp uses 0x288=648B) */

#define VPU_DEC_OPEN_PARAM_SIZE   0x0200 /* 512 (fillDecOpenParam uses <=448B) */
#define VPU_DEC_INIT_INFO_SIZE    0x0200 /* 512 */
#define VPU_DEC_PARAM_SIZE        0x0140 /* 320 */
#define VPU_DEC_UPD_FB_INFO_SIZE  0x1280 /* 4736 (GC2DecComp zeroes 0x1218=4632B) */
#define VPU_DEC_OUT_INFO_SIZE     0x2500 /* 9472 (GC2DecComp zeroes 0x24c0=9408B) */

/* EncOpenParam field offsets */
#define EOP_BITSTREAM_BUF         0    /* uint64_t */
#define EOP_BITSTREAM_SIZE        8    /* uint32_t */
#define EOP_BITSTREAM_FORMAT      12   /* int32_t: 0=AVC, 12=HEVC, 16=AV1 */
#define EOP_PIC_WIDTH             20   /* int32_t (aligned to 8) */
#define EOP_PIC_HEIGHT            24   /* int32_t (aligned to 8) */
#define EOP_INTERNAL_BIT_DEPTH    160  /* int32_t: 8 */
#define EOP_DECODING_REFRESH_TYPE 164  /* int32_t: 2 (HEVC IDR) */
#define EOP_IDR_PERIOD            168  /* int32_t: AVC idrPeriod */
#define EOP_INTRA_PERIOD          172  /* int32_t: GOP size */
#define EOP_GOP_PRESET_IDX        176  /* int32_t: 1=ALL_I, 9=LOW_DELAY_P */
#define EOP_RC_ENABLE             184  /* int32_t: 1 */
#define EOP_FRAME_RATE            188  /* uint32_t: integer fps */
#define EOP_BIT_RATE              192  /* uint32_t: bps */
#define EOP_VBV_BUFFER_SIZE       196  /* int32_t: ms (e.g. 1000) */
#define EOP_HVS_QSCALE            204  /* int32_t: 1 */
#define EOP_EN_CU_LEVEL_RC        208  /* int32_t: 1 */
#define EOP_MIN_QP_DELTA          212  /* int32_t: 2 */
#define EOP_MAX_QP_DELTA          216  /* int32_t: 10 */
#define EOP_RC_WEIGHT_PARAM       224  /* int32_t: 128 */
#define EOP_CBR                   236  /* int32_t: 0=VBR, 1=CBR */
#define EOP_HEVC_STRONG_INTRA     264  /* int32_t: 1 (HEVC) */
#define EOP_HEVC_AV1_FLAG272      272  /* int32_t: 1 (HEVC/AV1) */
#define EOP_HEVC_FLAG292          292  /* int32_t: 1 (HEVC) */
#define EOP_FORCED_IDR_HEADER     296  /* int32_t: 1 (prepend SPS/PPS on IDR) */
#define EOP_AVC_CABAC             304  /* int32_t: 1 (Main/High), 0 (Baseline) */
#define EOP_AVC_TRANSFORM_8X8     308  /* int32_t: 1 (High), 0 (Baseline/Main) */
#define EOP_AVC_HEVC_FLAG312      312  /* int32_t: 1 (AVC/HEVC) */
#define EOP_FLAG316               316  /* int32_t: 1 (disabled if non-aligned AV1) */
#define EOP_HEVC_SAO              332  /* int32_t: 1 (HEVC) */
#define EOP_AV1_FLAG336           336  /* int32_t: 1 (AV1) */
#define EOP_AV1_FLAG340           340  /* int32_t: 1 (AV1) */
#define EOP_LEVEL_IDC             456  /* int32_t: 0=auto */
#define EOP_TIER_IDC              460  /* int32_t: 0=Main */
#define EOP_PROFILE_IDC           464  /* int32_t */
#define EOP_AV1_FLAG468           468  /* int32_t: 1 (AV1) */
#define EOP_AV1_NUM_ROW_TILES     472  /* int32_t: 1 (AV1) */
#define EOP_CONF_WIN_RIGHT        484  /* int32_t */
#define EOP_CONF_WIN_BOTTOM       488  /* int32_t */
#define EOP_FLAG500               500  /* int32_t: 85 (0x55) */
#define EOP_FLAG1248              1248 /* int32_t: 1 */
#define EOP_AVC_HEVC_FLAG1292     1292 /* int32_t: 1 (AVC/HEVC) */
#define EOP_AV1_COLOR_FLAG1320    1320 /* int32_t: 1 (AV1) */
#define EOP_CBCR_INTERLEAVE       1620 /* int32_t: 1 (NV12) */
#define EOP_NV21                  1624 /* int32_t: 0 (NV12) */
#define EOP_PACKED_ENDIAN1628     1628 /* int32_t: 16 */
#define EOP_STREAM_ENDIAN         1632 /* int32_t: 16 */
#define EOP_SOURCE_ENDIAN         1636 /* int32_t: 0 or 16 */
#define EOP_LINE_BUF_INT_EN       1644 /* int32_t: 0 */
#define EOP_SRC_FORMAT            1652 /* int32_t: 0 (FORMAT_420) */
#define EOP_OUTPUT_FORMAT         1656 /* int32_t: 0 (FORMAT_420) */
#define EOP_SRC_BIT_DEPTH         1660 /* int32_t: 8 */
#define EOP_CORE_IDX              1664 /* int32_t: 0 */
#define EOP_NUM_USE_VCORE         1676 /* int32_t: 1 */
#define EOP_VCORE_CORE_IDC        1680 /* int32_t: 0 */
#define EOP_TEMP_BUF_ADDR         1792 /* uint64_t */
#define EOP_TEMP_BUF_SIZE         1800 /* uint32_t */
#define EOP_WORK_BUF_ADDR         1840 /* uint64_t */
#define EOP_WORK_BUF_SIZE         1848 /* uint32_t */
#define EOP_AR_BUF_ADDR           1856 /* uint64_t */
#define EOP_FLAG1908              1908 /* int32_t: 1 */
#define EOP_INST_MODE             0x495c /* int32_t: 6 */

/* EncInitialInfo field offsets */
#define EII_MIN_FB_COUNT          0  /* int32_t */
#define EII_MIN_SRC_FB_COUNT      4  /* int32_t */
#define EII_REQ_MV_BUF_COUNT      8  /* int32_t */
#define EII_MAX_LATENCY_PICS      12 /* int32_t */
#define EII_SEQ_INIT_ERR          16 /* int32_t */
#define EII_WARN_INFO             20 /* int32_t */

/* EncParam field offsets */
#define EP_SOURCE_FRAME           0   /* vpu_frame_buffer_t * */
#define EP_PIC_STREAM_ADDR        24  /* uint64_t */
#define EP_PIC_STREAM_SIZE        32  /* uint32_t */
#define EP_FORCE_I_PICTURE        56  /* uint32_t */
#define EP_FORCE_PIC_TYPE         60  /* uint32_t */
#define EP_SRC_IDX                64  /* int32_t */
#define EP_SRC_END_FLAG           68  /* uint32_t */
#define EP_IMPLICIT_HEADER_ENC    72  /* uint32_t: 1 */
#define EP_CODE_OPT_76            76  /* uint32_t: 1 on drain */
#define EP_PTS                    288 /* uint64_t */
#define EP_AV1_FLAG296            296 /* int32_t: 2 (AV1) */
#define EP_DRAIN_FLAG304          304 /* int32_t: 7 on drain */

/* EncOutputInfo field offsets */
#define EOI_BITSTREAM_BUF         0   /* uint64_t */
#define EOI_BITSTREAM_SIZE        8   /* uint32_t */
#define EOI_PIC_TYPE              16  /* int32_t (0=I, 1=P, ...) */
#define EOI_RECON_FRAME_IDX       24  /* int32_t */
#define EOI_ENC_SRC_IDX           220 /* int32_t (-2=EOS/delay, -3=header) */
#define EOI_ERROR_REASON          232 /* int32_t */
#define EOI_WARN_INFO             236 /* int32_t */
#define EOI_PTS                   560 /* uint64_t */

/* DecOpenParam field offsets */
#define DOP_BITSTREAM_FORMAT      0   /* int32_t: 0=AVC, 12=HEVC, 13=VP9, 16=AV1 */
#define DOP_CBCR_INTERLEAVE       20  /* int32_t: 1 */
#define DOP_WTL_ENABLE            28  /* int32_t: 1 */
#define DOP_STREAM_ENDIAN         48  /* int32_t: 16 */
#define DOP_BITSTREAM_MODE        52  /* int32_t: 2 (BS_MODE_PIC_END) */
#define DOP_CORE_IDX              56  /* int32_t: 0 */
#define DOP_AXCACHE_128           128 /* uint32_t: 0x3ff */
#define DOP_AXCACHE_140           140 /* uint32_t: 0x01000000 */
#define DOP_FLAG232               232 /* uint32_t: 11 */
#define DOP_FLAG240               240 /* uint32_t: 0x311 */
#define DOP_NUM_USE_VCORE         264 /* int32_t: 1 */
#define DOP_AV1_FORMAT            280 /* int32_t: 1 (OBU) for AV1 */
#define DOP_IS_SECURE             312 /* int32_t: 0 */
#define DOP_PRIORITY              316 /* int32_t: 0 */
#define DOP_TEMP_BUF_ADDR         320 /* uint64_t */
#define DOP_TEMP_BUF_SIZE         328 /* uint32_t */
#define DOP_WORK_BUF_ADDR         368 /* uint64_t */
#define DOP_WORK_BUF_SIZE         376 /* uint32_t */
#define DOP_NON_REF_FBC           420 /* int32_t: 1 */
#define DOP_INST_MODE             444 /* int32_t: 6 */

/* DecInitialInfo field offsets */
#define DII_PIC_WIDTH             0   /* int32_t */
#define DII_PIC_HEIGHT            4   /* int32_t */
#define DII_CROP_RECT             16  /* vpu_rect_t (left, top, right, bottom) */
#define DII_MIN_FB_COUNT          48  /* int32_t */
#define DII_REQ_MV_BUF_COUNT      52  /* int32_t (reg 0x3e4) */
#define DII_FRAME_BUF_DELAY       56  /* int32_t (reg 0x32c) */
#define DII_CHROMA_IDC            204 /* int32_t */
#define DII_LUMA_BIT_DEPTH        208 /* int32_t */
#define DII_CHROMA_BIT_DEPTH      212 /* int32_t */
#define DII_SEQ_INIT_ERR          232 /* int32_t */
#define DII_WARN_INFO             236 /* int32_t */
#define DII_SEQ_NO                336 /* int32_t */

/* DecParam field offsets */
#define DP_PTS                    232 /* uint64_t (sp+312 - sp+80 = 232) */
#define DP_EOS_FLAG               240 /* int32_t (sp+320 - sp+80 = 240) */

/* DecUpdateFbInfo field offsets */
#define DUFB_FLAGS                0   /* uint32_t: bit0=ALLOC_FBC, bit1=ALLOC_MV, bit3=SEQ_CHANGE */
#define DUFB_INIT_INFO            8   /* embedded DecInitialInfo */
#define DUFB_FBC_IDX              404 /* int32_t (sp+604 - sp+200) */
#define DUFB_MV_IDX               408 /* int32_t (sp+608 - sp+200) */

/* DecOutputInfo field offsets (base = sp+0x260 = sp+608) */
#define DOI_PIC_TYPE              24   /* int32_t (sp+632) */
#define DOI_RC_DISPLAY            72   /* vpu_rect_t (+0x48) */
#define DOI_STREAM_IOVA           568  /* uint64_t (sp+1176) */
#define DOI_OUTPUT_FLAG           864  /* int32_t (sp+1472) */
#define DOI_LAST_FRAME            912  /* int32_t (sp+1520) */
#define DOI_RELEASE_COUNT         916  /* int32_t (sp+1524) */
#define DOI_RELEASE_FRAMES        920  /* vpu_frame_buffer_t[31] (+0x398) */
#define DOI_DISP_COUNT            5152 /* int32_t (sp+5760 = 0x1420) */
#define DOI_DISP_FRAMES           5160 /* vpu_frame_buffer_t[31] (+0x1428) */

/* Packed (width, height) passed by value to VPU_DecGetAuxBufSize */
typedef struct {
    int32_t width;
    int32_t height;
} vpu_size_pair_t;

/* Compile-time layout assertions */
_Static_assert(sizeof(vpu_init_param_t) == 24, "vpu_init_param_t must be 24B");
_Static_assert(sizeof(vpu_buffer_t) == 48, "vpu_buffer_t must be 48B");
_Static_assert(sizeof(vdi_buf_info_t) == 12, "vdi_buf_info_t must be 12B");
_Static_assert(sizeof(vpu_enc_aux_size_info_t) == 20, "vpu_enc_aux_size_info_t must be 20B");
_Static_assert(sizeof(vpu_aux_buf_t) == 24, "vpu_aux_buf_t must be 24B");
_Static_assert(sizeof(vpu_aux_buf_info_t) == 24, "vpu_aux_buf_info_t must be 24B");
_Static_assert(sizeof(vpu_frame_buffer_t) == 136, "vpu_frame_buffer_t must be 136B");
_Static_assert(sizeof(vpu_size_pair_t) == 8, "vpu_size_pair_t must be 8B");

/* Dynamically resolved libgc2_vdi_vpu.so API */
typedef struct {
    void *dl;

    int32_t (*VPU_GetProductId)(uint32_t coreIdx);
    int32_t (*VPU_Init)(vpu_init_param_t param, uint32_t coreIdx);
    int32_t (*VPU_DeInit)(uint32_t coreIdx);
    int32_t (*VPU_GetVersionInfo)(uint32_t coreIdx, uint32_t *ver, uint32_t *rev, uint32_t *prod);
    int32_t (*VPU_GetFrameBufSize)(void *handle, uint32_t coreIdx, int32_t stride, int32_t height,
                                   int32_t mapType, int32_t format, int32_t interleave, void *dramCfg);
    int32_t (*VPU_GetFrameBufStride)(void *handle, int32_t width, int32_t height,
                                     int32_t mapType, int32_t format, int32_t interleave);
    int32_t (*VPU_WaitInterruptEx)(void *handle, int32_t timeout_ms);
    void    (*VPU_ClearInterruptEx)(void *handle, int32_t reason);

    int32_t (*vdi_allocate_dma_memory)(uint32_t coreIdx, vpu_buffer_t *vb, vdi_buf_info_t *info);
    void    (*vdi_free_dma_memory)(uint32_t coreIdx, vpu_buffer_t *vb, vdi_buf_info_t *info);

    /* Encoder */
    int32_t (*VPU_EncOpen)(void **handle, void *openParam);
    int32_t (*VPU_EncIssueSeqInit)(void *handle);
    int32_t (*VPU_EncCompleteSeqInit)(void *handle, void *initialInfo);
    int32_t (*VPU_EncGetAuxBufSize)(void *handle, vpu_enc_aux_size_info_t sizeInfo, uint64_t *size);
    int32_t (*VPU_EncRegisterAuxBuffer)(void *handle, vpu_aux_buf_info_t info);
    int32_t (*VPU_EncRegisterFrameBuffer)(void *handle, vpu_frame_buffer_t *bufArray, int32_t num,
                                          int32_t stride, int32_t height, int32_t mapType);
    int32_t (*VPU_EncGiveCommand)(void *handle, int32_t cmd, void *param);
    int32_t (*VPU_EncStartOneFrame)(void *handle, void *encParam);
    int32_t (*VPU_EncGetOutputInfo)(void *handle, void *outputInfo);
    int32_t (*VPU_EncClose)(void *handle);

    /* Decoder */
    int32_t (*VPU_DecOpen)(void **handle, void *openParam);
    int32_t (*VPU_DecSetRdPtr)(void *handle, uint64_t addr, int32_t updateWrPtr);
    int32_t (*VPU_DecUpdateBitstreamBuffer)(void *handle, uint64_t size);
    int32_t (*VPU_DecIssueSeqInit)(void *handle);
    int32_t (*VPU_DecCompleteSeqInit)(void *handle, void *initialInfo);
    int32_t (*VPU_DecGetAuxBufSize)(void *handle, vpu_size_pair_t size, int32_t auxType, uint64_t *sizeOut);
    int32_t (*VPU_DecRegisterAuxBuffer)(void *handle, vpu_aux_buf_info_t info);
    int32_t (*VPU_DecAllocateFrameBuffer)(void *handle, vpu_fb_alloc_info_t *info, vpu_frame_buffer_t *fb);
    int32_t (*VPU_DecRegisterFrameBufferEx)(void *handle, vpu_frame_buffer_t *bufArray,
                                            int32_t numNonLinear, int32_t numLinear,
                                            int32_t stride, int32_t height, int32_t mapType);
    int32_t (*VPU_DecRegisterDisplayBuffer)(void *handle, vpu_frame_buffer_t dispFb);
    int32_t (*VPU_DecGetUpdateFrameBufferInfo)(void *handle, void *updateInfo);
    int32_t (*VPU_DecUpdateFrameBuffer)(void *handle, vpu_frame_buffer_t *fbcFb, vpu_frame_buffer_t *linearFb,
                                        int32_t mvIndex, int32_t picWidth, int32_t picHeight);
    int32_t (*VPU_DecStartOneFrame)(void *handle, void *decParam);
    int32_t (*VPU_DecGetOutputInfo)(void *handle, void *outputInfo);
    int32_t (*VPU_DecGiveCommand)(void *handle, int32_t cmd, void *param);
    int32_t (*VPU_DecClose)(void *handle);
} vpu_api_t;

static inline int32_t vpu_handle_inst_idx(void *handle) {
    return handle ? *(const int32_t *)((const uint8_t *)handle + 4) : -1;
}

static inline void wr_i32(uint8_t *base, size_t off, int32_t v) {
    __builtin_memcpy(base + off, &v, sizeof(v));
}
static inline void wr_u32(uint8_t *base, size_t off, uint32_t v) {
    __builtin_memcpy(base + off, &v, sizeof(v));
}
static inline void wr_u64(uint8_t *base, size_t off, uint64_t v) {
    __builtin_memcpy(base + off, &v, sizeof(v));
}
static inline void wr_ptr(uint8_t *base, size_t off, const void *p) {
    __builtin_memcpy(base + off, &p, sizeof(p));
}
static inline int32_t rd_i32(const uint8_t *base, size_t off) {
    int32_t v;
    __builtin_memcpy(&v, base + off, sizeof(v));
    return v;
}
static inline uint32_t rd_u32(const uint8_t *base, size_t off) {
    uint32_t v;
    __builtin_memcpy(&v, base + off, sizeof(v));
    return v;
}
static inline uint64_t rd_u64(const uint8_t *base, size_t off) {
    uint64_t v;
    __builtin_memcpy(&v, base + off, sizeof(v));
    return v;
}

#endif /* HEADLESS_VPU_ABI_H */
