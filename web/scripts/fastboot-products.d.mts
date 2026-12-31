export const FASTBOOT_PRODUCT_TOKEN_RE: RegExp;

export function assertValidProductToken(
  value: unknown,
  label: string,
  createError?: (message: string) => Error
): string;

export function normalizeFastbootProducts(
  raw: unknown,
  codename: string,
  options?: {
    label?: string;
    rejectDuplicates?: boolean;
    createError?: (message: string) => Error;
  }
): string[];
