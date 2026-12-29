import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";

export class StreamingSha256 {
  private readonly hasher = sha256.create();
  private totalBytes = 0;

  update(chunk: Uint8Array): void {
    this.hasher.update(chunk);
    this.totalBytes += chunk.byteLength;
  }

  get bytesHashed(): number {
    return this.totalBytes;
  }

  digestHex(): string {
    return bytesToHex(this.hasher.digest());
  }
}

export function sha256Hex(data: Uint8Array): string {
  return bytesToHex(sha256(data));
}

const SHA256_LINE_RE = /^([0-9a-fA-F]{64})\s+[* ]?(.+?)\s*$/;

/**
 * Parse a GNU sha256sum file (`<64-hex>  <filename>`) into a Map<normalizedFilename, lowercaseHex>.
 * Normalizes leading `./` so both release and inner boot bundle SHA256SUMS.txt files resolve cleanly.
 */
export function parseSha256Sums(text: string): Map<string, string> {
  const result = new Map<string, string>();
  for (const rawLine of text.replace(/\r\n/g, "\n").split("\n")) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const match = SHA256_LINE_RE.exec(line);
    if (!match) {
      throw new Error(`Malformed SHA256SUMS.txt line: ${JSON.stringify(line)}`);
    }
    const hex = match[1]!.toLowerCase();
    const rawName = match[2]!.trim().replace(/^\.\//, "");
    if (!rawName || rawName.includes("..")) {
      throw new Error(`Invalid filename in SHA256SUMS.txt: ${JSON.stringify(match[2])}`);
    }
    const prev = result.get(rawName);
    if (prev !== undefined && prev !== hex) {
      throw new Error(`Conflicting SHA-256 entries for ${rawName}`);
    }
    result.set(rawName, hex);
  }
  return result;
}

export function assertSha256Match(label: string, actualHex: string, expectedHex: string): void {
  const a = actualHex.toLowerCase();
  const e = expectedHex.toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(e)) {
    throw new Error(`Invalid expected SHA-256 digest for ${label}: ${expectedHex}`);
  }
  if (a !== e) {
    throw new Error(`SHA-256 verification failed for ${label}: got ${a}, expected ${e}`);
  }
}
