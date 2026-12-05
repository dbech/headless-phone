/**
 * Strict OpenSSH public key parser & wire-format validator.
 *
 * Goes beyond regex matching by Base64-decoding the public key blob and asserting
 * that the RFC 4253 uint32 length-prefixed wire key-type matches the declared algorithm,
 * plus checking key-type specific minimum payload sizes before permitting ssh_pwauth: false.
 */

export const SSH_KEY_RE =
  /^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)\s+([A-Za-z0-9+/=]{20,})(?:\s+(.*))?$/;

export interface ValidatedSshKey {
  raw: string;
  keyType: string;
  comment: string;
}

function decodeBase64Strict(input: string): Uint8Array | null {
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(input) || input.length % 4 !== 0) {
    return null;
  }
  try {
    if (typeof Buffer !== "undefined") {
      return new Uint8Array(Buffer.from(input, "base64"));
    }
    const bin = atob(input);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      out[i] = bin.charCodeAt(i);
    }
    return out;
  } catch {
    return null;
  }
}

function readSshString(blob: Uint8Array, offset: number): { value: Uint8Array; nextOffset: number } | null {
  if (offset + 4 > blob.byteLength) return null;
  const view = new DataView(blob.buffer, blob.byteOffset, blob.byteLength);
  const len = view.getUint32(offset, false);
  const start = offset + 4;
  if (len === 0 || start + len > blob.byteLength) return null;
  return {
    value: blob.subarray(start, start + len),
    nextOffset: start + len,
  };
}

export function validateSshPublicKey(rawLine: string): { ok: true; key: ValidatedSshKey } | { ok: false; error: string } {
  const trimmed = rawLine.trim();
  if (!trimmed) {
    return { ok: false, error: "Empty SSH public key line" };
  }
  if (/[\r\n\0]/.test(trimmed)) {
    return { ok: false, error: "SSH public key must be a single line" };
  }
  const match = SSH_KEY_RE.exec(trimmed);
  if (!match) {
    return {
      ok: false,
      error: "Unsupported or malformed SSH public key (expected ssh-ed25519, ssh-rsa, ecdsa-sha2-nistp*, or sk-*)",
    };
  }

  const declaredType = match[1]!;
  const b64Payload = match[2]!;
  const comment = (match[3] ?? "").trim();

  const blob = decodeBase64Strict(b64Payload);
  if (!blob || blob.byteLength < 16) {
    return { ok: false, error: "SSH public key Base64 payload could not be decoded" };
  }

  const firstField = readSshString(blob, 0);
  if (!firstField) {
    return { ok: false, error: "SSH public key wire header is truncated or malformed" };
  }
  const wireType = new TextDecoder("ascii").decode(firstField.value);
  if (wireType !== declaredType) {
    return {
      ok: false,
      error: `SSH key type mismatch: line declares '${declaredType}', but Base64 wire blob encodes '${wireType}'`,
    };
  }

  // Verify basic structural fields per key type so truncated/garbage blobs are rejected.
  let cursor = firstField.nextOffset;
  if (declaredType === "ssh-ed25519") {
    const pub = readSshString(blob, cursor);
    if (!pub || pub.value.byteLength !== 32 || pub.nextOffset !== blob.byteLength) {
      return { ok: false, error: "Invalid ssh-ed25519 public key length (expected 32-byte key)" };
    }
  } else if (declaredType === "ssh-rsa") {
    const exp = readSshString(blob, cursor);
    if (!exp) return { ok: false, error: "Truncated ssh-rsa exponent" };
    const mod = readSshString(blob, exp.nextOffset);
    if (!mod || mod.value.byteLength < 128 || mod.nextOffset !== blob.byteLength) {
      return { ok: false, error: "Invalid ssh-rsa modulus (must be >= 1024-bit RSA key)" };
    }
  } else if (declaredType.startsWith("ecdsa-sha2-nistp")) {
    const expectedCurves: Record<string, { curve: string; pointLen: number }> = {
      "ecdsa-sha2-nistp256": { curve: "nistp256", pointLen: 65 },
      "ecdsa-sha2-nistp384": { curve: "nistp384", pointLen: 97 },
      "ecdsa-sha2-nistp521": { curve: "nistp521", pointLen: 133 },
    };
    const spec = expectedCurves[declaredType];
    const curve = readSshString(blob, cursor);
    if (!spec || !curve) return { ok: false, error: "Truncated ECDSA curve identifier" };
    const curveName = new TextDecoder("ascii").decode(curve.value);
    if (curveName !== spec.curve) {
      return {
        ok: false,
        error: `ECDSA curve mismatch: key type '${declaredType}' requires '${spec.curve}', got '${curveName}'`,
      };
    }
    const point = readSshString(blob, curve.nextOffset);
    if (
      !point ||
      point.value.byteLength !== spec.pointLen ||
      point.value[0] !== 0x04 ||
      point.nextOffset !== blob.byteLength
    ) {
      return {
        ok: false,
        error: `Invalid uncompressed SEC1 ECDSA public point for ${spec.curve} (expected ${spec.pointLen} bytes starting with 0x04)`,
      };
    }
  } else if (declaredType === "sk-ssh-ed25519@openssh.com") {
    const pub = readSshString(blob, cursor);
    if (!pub || pub.value.byteLength !== 32) {
      return { ok: false, error: "Invalid sk-ssh-ed25519 key payload" };
    }
    const app = readSshString(blob, pub.nextOffset);
    if (!app || app.nextOffset !== blob.byteLength) {
      return { ok: false, error: "Missing or trailing data in sk-ssh-ed25519 application string" };
    }
  } else if (declaredType === "sk-ecdsa-sha2-nistp256@openssh.com") {
    const curve = readSshString(blob, cursor);
    if (!curve) return { ok: false, error: "Truncated sk-ecdsa curve" };
    const curveName = new TextDecoder("ascii").decode(curve.value);
    if (curveName !== "nistp256") {
      return { ok: false, error: `Invalid sk-ecdsa curve '${curveName}' (expected 'nistp256')` };
    }
    const point = readSshString(blob, curve.nextOffset);
    if (!point || point.value.byteLength !== 65 || point.value[0] !== 0x04) {
      return { ok: false, error: "Invalid uncompressed SEC1 nistp256 public point in sk-ecdsa key" };
    }
    const app = readSshString(blob, point.nextOffset);
    if (!app || app.nextOffset !== blob.byteLength) {
      return { ok: false, error: "Missing or trailing data in sk-ecdsa application string" };
    }
  }

  return {
    ok: true,
    key: {
      raw: trimmed,
      keyType: declaredType,
      comment,
    },
  };
}

export function parseSshKeysBlock(multiline: string): {
  validKeys: ValidatedSshKey[];
  errors: string[];
} {
  const validKeys: ValidatedSshKey[] = [];
  const errors: string[] = [];
  const seen = new Set<string>();

  const lines = multiline.replace(/\r\n/g, "\n").split("\n");
  lines.forEach((raw, idx) => {
    const trimmed = raw.trim();
    if (!trimmed || trimmed.startsWith("#")) return;
    const res = validateSshPublicKey(trimmed);
    if (!res.ok) {
      errors.push(`Line ${idx + 1}: ${res.error}`);
      return;
    }
    if (!seen.has(res.key.raw)) {
      seen.add(res.key.raw);
      validKeys.push(res.key);
    }
  });

  return { validKeys, errors };
}
