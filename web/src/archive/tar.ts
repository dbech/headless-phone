/**
 * Streaming POSIX ustar / GNU / PAX tar parser for headless-phone boot bundles.
 *
 * Enforces strict defensive limits (max entry count and per-entry byte caps) and only
 * retains requested filenames (ignoring large non-fastboot files like modules-*.tar.zst).
 */

const TAR_BLOCK_SIZE = 512;
const DEFAULT_MAX_ENTRIES = 256;
const DEFAULT_TEXT_CAP = 2 * 1024 * 1024; // 2 MiB

export interface TarStreamSink {
  /** Return true to stream this regular file entry via onEntryChunk/onEntryEnd instead of buffering in RAM. */
  onEntryStart(name: string, size: number): boolean;
  onEntryChunk(name: string, chunk: Uint8Array): void;
  onEntryEnd(name: string): void;
}

export interface TarExtractOptions {
  /** Map of normalized tar entry path -> max permitted byte size. Entries not in map are skipped (unless matched by streamSink). */
  wantedFiles?: Map<string, number>;
  /** Optional zero-copy streaming sink for large entries (e.g. .deb / .pkg.tar.zst payloads). */
  streamSink?: TarStreamSink;
  /** Maximum total entries allowed in the archive (defense against tar bombs). */
  maxEntries?: number;
  /** Reject absolute paths, subdirectories, path traversal, and non-regular entries (other than root `.`/`./` dir). */
  strictFlatFiles?: boolean;
}

function readAsciiZ(buf: Uint8Array, start: number, len: number): string {
  let end = start;
  const limit = start + len;
  while (end < limit && buf[end] !== 0) end += 1;
  return new TextDecoder("utf-8").decode(buf.subarray(start, end));
}

function parseOctalOrBase256(buf: Uint8Array, start: number, len: number): number {
  const first = buf[start] ?? 0;
  // GNU base-256 binary extension (high bit set)
  if ((first & 0x80) !== 0) {
    let val = 0;
    for (let i = start + 1; i < start + len; i += 1) {
      val = val * 256 + (buf[i] ?? 0);
      if (!Number.isSafeInteger(val)) {
        throw new Error("Tar header numeric field exceeds safe integer range");
      }
    }
    return val;
  }
  const str = readAsciiZ(buf, start, len).trim();
  if (!str) return 0;
  if (!/^[0-7]+$/.test(str)) {
    throw new Error(`Invalid octal field in tar header: ${JSON.stringify(str)}`);
  }
  const parsed = Number.parseInt(str, 8);
  if (!Number.isSafeInteger(parsed) || parsed < 0) {
    throw new Error(`Out-of-range octal field in tar header: ${JSON.stringify(str)}`);
  }
  return parsed;
}

function verifyHeaderChecksum(header: Uint8Array): boolean {
  const expected = parseOctalOrBase256(header, 148, 8);
  let unsignedSum = 0;
  let signedSum = 0;
  for (let i = 0; i < TAR_BLOCK_SIZE; i += 1) {
    const b = i >= 148 && i < 156 ? 0x20 : (header[i] ?? 0);
    unsignedSum += b;
    signedSum += b >= 128 ? b - 256 : b;
  }
  return expected === unsignedSum || expected === signedSum;
}

function isZeroBlock(block: Uint8Array): boolean {
  for (let i = 0; i < TAR_BLOCK_SIZE; i += 1) {
    if (block[i] !== 0) return false;
  }
  return true;
}

function normalizeTarPath(raw: string): string {
  return raw.replace(/^\.\//, "").replace(/^\/+/, "");
}

function parsePaxRecords(bytes: Uint8Array): Map<string, string> {
  const decoder = new TextDecoder("utf-8");
  const records = new Map<string, string>();
  let pos = 0;
  while (pos < bytes.byteLength) {
    let sp = pos;
    while (sp < bytes.byteLength && bytes[sp] !== 0x20) sp += 1;
    if (sp >= bytes.byteLength) break;
    const lenStr = decoder.decode(bytes.subarray(pos, sp));
    const recLen = Number.parseInt(lenStr, 10);
    if (!Number.isFinite(recLen) || recLen <= sp - pos + 1 || pos + recLen > bytes.byteLength) break;
    let bodyEnd = pos + recLen;
    if (bodyEnd > sp + 1 && bytes[bodyEnd - 1] === 0x0a) {
      bodyEnd -= 1;
    }
    const body = decoder.decode(bytes.subarray(sp + 1, bodyEnd));
    const eq = body.indexOf("=");
    if (eq > 0) {
      records.set(body.slice(0, eq), body.slice(eq + 1));
    }
    pos += recLen;
  }
  return records;
}

type ParserState = "header" | "data" | "padding" | "done";

export class StreamingTarExtractor {
  private readonly wantedFiles: Map<string, number>;
  private readonly streamSink: TarStreamSink | null;
  private readonly maxEntries: number;
  private readonly strictFlatFiles: boolean;
  private readonly extracted = new Map<string, Uint8Array>();

  private state: ParserState = "header";
  private headerBuf = new Uint8Array(TAR_BLOCK_SIZE);
  private headerFilled = 0;
  private zeroBlocksSeen = 0;
  private entryCount = 0;

  private currentName = "";
  private currentType = 0;
  private currentSize = 0;
  private currentRemaining = 0;
  private currentPadRemaining = 0;
  private currentChunks: Uint8Array[] | null = null;
  private currentBuffer: Uint8Array | null = null;
  private currentBufferOffset = 0;
  private currentStreaming = false;

  private pendingLongName: string | null = null;
  private pendingPaxSize: number | null = null;

  constructor(options: TarExtractOptions) {
    this.wantedFiles = new Map();
    if (options.wantedFiles) {
      for (const [k, v] of options.wantedFiles.entries()) {
        this.wantedFiles.set(normalizeTarPath(k), v);
      }
    }
    this.streamSink = options.streamSink ?? null;
    this.maxEntries = options.maxEntries ?? DEFAULT_MAX_ENTRIES;
    this.strictFlatFiles = options.strictFlatFiles ?? false;
  }

  push(chunk: Uint8Array): void {
    let offset = 0;
    while (offset < chunk.byteLength && this.state !== "done") {
      if (this.state === "header") {
        const take = Math.min(TAR_BLOCK_SIZE - this.headerFilled, chunk.byteLength - offset);
        this.headerBuf.set(chunk.subarray(offset, offset + take), this.headerFilled);
        this.headerFilled += take;
        offset += take;

        if (this.headerFilled === TAR_BLOCK_SIZE) {
          this.headerFilled = 0;
          this.processHeader(this.headerBuf);
        }
      } else if (this.state === "data") {
        const take = Math.min(this.currentRemaining, chunk.byteLength - offset);
        const slice = chunk.subarray(offset, offset + take);
        if (this.currentStreaming && this.streamSink) {
          this.streamSink.onEntryChunk(this.currentName, slice);
        } else if (this.currentBuffer !== null) {
          this.currentBuffer.set(slice, this.currentBufferOffset);
          this.currentBufferOffset += take;
        } else if (this.currentChunks !== null) {
          this.currentChunks.push(slice.slice());
        }
        this.currentRemaining -= take;
        offset += take;

        if (this.currentRemaining === 0) {
          this.completeEntryData();
          this.state = this.currentPadRemaining > 0 ? "padding" : "header";
        }
      } else if (this.state === "padding") {
        const take = Math.min(this.currentPadRemaining, chunk.byteLength - offset);
        this.currentPadRemaining -= take;
        offset += take;
        if (this.currentPadRemaining === 0) {
          this.state = "header";
        }
      }
    }
  }

  finish(): Map<string, Uint8Array> {
    if (this.state === "data" && this.currentRemaining > 0) {
      throw new Error(`Truncated tar entry '${this.currentName}' (${this.currentRemaining} bytes missing)`);
    }
    if (this.state === "header" && this.headerFilled > 0) {
      throw new Error("Truncated tar header at end of stream");
    }
    return this.extracted;
  }

  private processHeader(hdr: Uint8Array): void {
    if (isZeroBlock(hdr)) {
      this.zeroBlocksSeen += 1;
      if (this.zeroBlocksSeen >= 2) {
        this.state = "done";
      }
      return;
    }
    this.zeroBlocksSeen = 0;

    if (!verifyHeaderChecksum(hdr)) {
      throw new Error("Corrupt tar header checksum");
    }

    this.entryCount += 1;
    if (this.entryCount > this.maxEntries) {
      throw new Error(`Tar archive exceeds maximum allowed entry count (${this.maxEntries})`);
    }

    const baseName = readAsciiZ(hdr, 0, 100);
    const prefix = readAsciiZ(hdr, 345, 155);
    const rawName = prefix ? `${prefix}/${baseName}` : baseName;
    const typeFlag = hdr[156] ?? 0;
    const parsedSize = parseOctalOrBase256(hdr, 124, 12);

    const isMetaRecord = typeFlag === 0x4c /* 'L' GNU LongName */ || typeFlag === 0x78 /* 'x' PAX */ || typeFlag === 0x67 /* 'g' PAX global */;
    const effectiveSize = !isMetaRecord && this.pendingPaxSize !== null ? this.pendingPaxSize : parsedSize;
    const effectiveName = !isMetaRecord && this.pendingLongName !== null ? this.pendingLongName : rawName;

    if (!isMetaRecord) {
      this.pendingLongName = null;
      this.pendingPaxSize = null;
    }

    if (!isMetaRecord && this.strictFlatFiles) {
      const isRootDir = (effectiveName === "." || effectiveName === "./") && typeFlag === 0x35 /* '5' dir */;
      if (!isRootDir) {
        if (typeFlag !== 0 && typeFlag !== 0x30 /* '0' regular file */) {
          throw new Error(
            `Tar archive contains unsupported non-regular entry '${effectiveName}' (typeflag=0x${typeFlag.toString(16)})`
          );
        }
        if (effectiveName.startsWith("/")) {
          throw new Error(`Tar archive contains unsafe absolute path '${effectiveName}'`);
        }
        const stripped = effectiveName.startsWith("./") ? effectiveName.slice(2) : effectiveName;
        if (!stripped || stripped.includes("/") || stripped.includes("\\") || stripped === "." || stripped === "..") {
          throw new Error(`Tar archive contains unsafe or nested path '${effectiveName}'`);
        }
      }
    }

    this.currentName = normalizeTarPath(effectiveName);
    this.currentType = typeFlag;
    this.currentSize = effectiveSize;
    this.currentRemaining = effectiveSize;
    const rem = effectiveSize % TAR_BLOCK_SIZE;
    this.currentPadRemaining = rem === 0 ? 0 : TAR_BLOCK_SIZE - rem;
    this.currentBuffer = null;
    this.currentBufferOffset = 0;
    this.currentChunks = null;
    this.currentStreaming = false;

    if (isMetaRecord) {
      if (effectiveSize > DEFAULT_TEXT_CAP) {
        throw new Error(`Tar metadata record too large (${effectiveSize} bytes)`);
      }
      this.currentChunks = [];
    } else if (typeFlag === 0 || typeFlag === 0x30 /* '0' regular file */) {
      const cap = this.wantedFiles.get(this.currentName);
      if (cap !== undefined) {
        if (effectiveSize > cap) {
          throw new Error(
            `Boot bundle entry '${this.currentName}' (${effectiveSize} bytes) exceeds partition/safety limit (${cap} bytes)`
          );
        }
        this.currentBuffer = new Uint8Array(effectiveSize);
      } else if (this.streamSink && this.streamSink.onEntryStart(this.currentName, effectiveSize)) {
        this.currentStreaming = true;
      }
    }

    if (effectiveSize === 0) {
      this.completeEntryData();
      this.state = "header";
    } else {
      this.state = "data";
    }
  }

  private completeEntryData(): void {
    if (this.currentType === 0x4c /* 'L' */ && this.currentChunks) {
      const merged = concatBytes(this.currentChunks, this.currentSize);
      this.pendingLongName = new TextDecoder("utf-8").decode(merged).replace(/\0+$/, "");
    } else if (this.currentType === 0x78 /* 'x' */ && this.currentChunks) {
      const merged = concatBytes(this.currentChunks, this.currentSize);
      const pax = parsePaxRecords(merged);
      const p = pax.get("path");
      if (p) this.pendingLongName = p;
      const sz = pax.get("size");
      if (sz) {
        const parsed = Number.parseInt(sz, 10);
        if (Number.isSafeInteger(parsed) && parsed >= 0) {
          this.pendingPaxSize = parsed;
        }
      }
    } else if (this.currentStreaming && this.streamSink) {
      this.streamSink.onEntryEnd(this.currentName);
    } else if (this.currentBuffer !== null) {
      this.extracted.set(this.currentName, this.currentBuffer);
    }

    this.currentBuffer = null;
    this.currentChunks = null;
    this.currentStreaming = false;
  }
}

function concatBytes(chunks: Uint8Array[], totalLen: number): Uint8Array {
  const out = new Uint8Array(totalLen);
  let off = 0;
  for (const c of chunks) {
    out.set(c, off);
    off += c.byteLength;
  }
  return out;
}
