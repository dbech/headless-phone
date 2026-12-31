/**
 * Shared `fastboot_products` allowlist token validation and normalization used by both
 * `web/scripts/sync-devices.mjs` and `web/src/fastboot/guardrails.ts`.
 *
 * Mirrors `tools/flash.py`'s exact-case product allowlist semantics.
 */

export const FASTBOOT_PRODUCT_TOKEN_RE = /^[A-Za-z0-9._+-]{1,64}$/;

export function assertValidProductToken(value, label, createError = (msg) => new Error(msg)) {
  if (typeof value !== "string") {
    throw createError(
      `Invalid ${label} entry: expected non-empty string, got ${value === null ? "null" : typeof value}`
    );
  }
  const trimmed = value.trim();
  if (!trimmed || !FASTBOOT_PRODUCT_TOKEN_RE.test(trimmed)) {
    throw createError(`Invalid ${label} token: ${JSON.stringify(value)}`);
  }
  return trimmed;
}

/**
 * Parse and normalize a device's `fastboot_products` allowlist (from a whitespace/comma-separated
 * string or string array), always including `codename` first and deduplicating with exact case
 * matching. Rejects empty/null/non-string entries and invalid tokens.
 */
export function normalizeFastbootProducts(raw, codename, options = {}) {
  const {
    label = "fastboot_products",
    rejectDuplicates = false,
    createError = (msg) => new Error(msg),
  } = options || {};

  const normalizedCodename = assertValidProductToken(codename, "codename", createError);
  let tokens = [];

  if (raw === undefined) {
    tokens = [];
  } else if (typeof raw === "string") {
    const trimmedRaw = raw.trim();
    if (trimmedRaw.length > 0) {
      tokens = trimmedRaw
        .split(/[\s,]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .map((t) => assertValidProductToken(t, label, createError));
      if (tokens.length === 0) {
        throw createError(`Invalid ${label} value (no valid tokens): ${JSON.stringify(raw)}`);
      }
    }
  } else if (Array.isArray(raw)) {
    if (raw.length === 0) {
      throw createError(`Invalid ${label}: array cannot be empty`);
    }
    tokens = raw.map((entry) => assertValidProductToken(entry, label, createError));
  } else {
    throw createError(
      `Invalid ${label}: expected string or string[], got ${raw === null ? "null" : typeof raw}`
    );
  }

  if (rejectDuplicates) {
    const rawSeen = new Set();
    for (const token of tokens) {
      if (rawSeen.has(token)) {
        throw createError(`Invalid ${label}: duplicate ${label} entry ${JSON.stringify(token)}`);
      }
      rawSeen.add(token);
    }
  }

  const seen = new Set();
  const result = [];
  for (const token of [normalizedCodename, ...tokens]) {
    if (!seen.has(token)) {
      seen.add(token);
      result.push(token);
    }
  }
  return result;
}
