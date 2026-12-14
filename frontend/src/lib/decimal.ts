/**
 * Exact BigInt-scaled Decimal arithmetic and Indian Rupee formatting.
 * Zero binary floating-point arithmetic is used for monetary totals or diffs.
 */

export type UnitMode = 'rupees' | 'lakhs' | 'crores';

const DECIMAL_RE = /^-?\d+(?:\.\d+)?$/;
const UNSIGNED_DECIMAL_RE = /^\d+(?:\.\d+)?$/;

export function cleanNumericInput(raw: string | number | null | undefined): string {
  return String(raw ?? '')
    .trim()
    .replaceAll(',', '');
}

export function isValidUnsignedDecimal(raw: string | number | null | undefined): boolean {
  const s = cleanNumericInput(raw);
  return s === '' || UNSIGNED_DECIMAL_RE.test(s);
}

export function parseExactScaled(raw: string | number | null | undefined, scale: number): bigint | null {
  const s = cleanNumericInput(raw);
  if (!s) return 0n;
  if (!DECIMAL_RE.test(s)) return null;
  const neg = s.startsWith('-');
  const unsigned = neg ? s.slice(1) : s;
  const [whole = '0', frac = ''] = unsigned.split('.');
  const padded = (whole || '0') + frac.slice(0, scale).padEnd(scale, '0');
  const mag = BigInt(padded);
  return neg ? -mag : mag;
}

export function formatExactScaled(val: bigint, scale: number): string {
  const neg = val < 0n;
  const abs = neg ? -val : val;
  if (scale <= 0) {
    return `${neg ? '-' : ''}${abs.toString()}.00`;
  }
  const digits = abs.toString().padStart(scale + 1, '0');
  return `${neg ? '-' : ''}${digits.slice(0, -scale)}.${digits.slice(-scale)}`;
}

function maxScale(values: readonly string[], minScale = 2): number {
  let scale = minScale;
  for (const v of values) {
    const idx = v.indexOf('.');
    if (idx !== -1) {
      scale = Math.max(scale, v.length - idx - 1);
    }
  }
  return scale;
}

export function exactSumDecimals(values: ReadonlyArray<string | number | null | undefined>): string {
  const clean = values
    .map(cleanNumericInput)
    .filter((v) => v !== '' && DECIMAL_RE.test(v));
  if (!clean.length) return '0.00';
  const scale = maxScale(clean, 2);
  let total = 0n;
  for (const v of clean) {
    const parsed = parseExactScaled(v, scale);
    if (parsed !== null) total += parsed;
  }
  return formatExactScaled(total, scale);
}

export function exactDiff(a: string | number | null | undefined, b: string | number | null | undefined): string {
  const cleanA = cleanNumericInput(a) || '0';
  const cleanB = cleanNumericInput(b) || '0';
  const negB = cleanB.startsWith('-') ? cleanB.slice(1) : `-${cleanB}`;
  return exactSumDecimals([cleanA, negB]);
}

export function absDecimalStr(value: string | number | null | undefined): string {
  const clean = cleanNumericInput(value) || '0';
  return clean.startsWith('-') ? clean.slice(1) : clean;
}

export function compareDecimals(a: string, b: string): -1 | 0 | 1 {
  const cleanA = cleanNumericInput(a) || '0';
  const cleanB = cleanNumericInput(b) || '0';
  if (!DECIMAL_RE.test(cleanA) || !DECIMAL_RE.test(cleanB)) return 0;
  const scale = maxScale([cleanA, cleanB], 2);
  const pa = parseExactScaled(cleanA, scale) ?? 0n;
  const pb = parseExactScaled(cleanB, scale) ?? 0n;
  if (pa < pb) return -1;
  if (pa > pb) return 1;
  return 0;
}

export function isZeroDecimal(value: string | null | undefined): boolean {
  const clean = cleanNumericInput(value) || '0';
  if (!DECIMAL_RE.test(clean)) return true;
  const scale = maxScale([clean], 2);
  return (parseExactScaled(clean, scale) ?? 0n) === 0n;
}

export function formatIndianNumber(valStr: string | number | null | undefined, decimals = 2): string {
  const rawInput = cleanNumericInput(valStr) || '0';
  if (!DECIMAL_RE.test(rawInput)) return String(valStr ?? '—');
  const neg = rawInput.startsWith('-');
  const unsigned = neg ? rawInput.slice(1) : rawInput;
  const [wholeRaw = '0', fracRaw = ''] = unsigned.split('.');
  const trimmedWhole = wholeRaw.replace(/^0+(?=\d)/, '') || '0';
  const grouped = trimmedWhole.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ',');
  const intPart = (grouped ? `${grouped},` : '') + trimmedWhole.slice(-3);
  const frac = decimals > 0 ? `.${fracRaw.padEnd(decimals, '0').slice(0, decimals)}` : '';
  const isZero = /^0+$/.test(trimmedWhole) && (!frac || /^0+$/.test(frac.slice(1)));
  if (neg && !isZero) return `(${intPart}${frac})`;
  return `${intPart}${frac}`;
}

function scaleDecimalByPowerOfTen(valStr: string, shift: number): string {
  const neg = valStr.startsWith('-');
  const unsigned = neg ? valStr.slice(1) : valStr;
  const [whole = '0', frac = ''] = unsigned.split('.');
  const digits = (whole + frac).padStart(shift + 3, '0');
  const splitIdx = digits.length - (frac.length + shift);
  const intDigits = splitIdx > 0 ? digits.slice(0, splitIdx) : '0';
  const fracDigits = (splitIdx >= 0 ? digits.slice(splitIdx) : '0'.repeat(-splitIdx) + digits).padEnd(3, '0');
  // Round half-up at 2 decimal places using exact BigInt
  const keep = intDigits + fracDigits.slice(0, 2);
  const nextDigit = Number(fracDigits[2] ?? '0');
  let scaled = BigInt(keep);
  if (nextDigit >= 5) scaled += 1n;
  const formatted = formatExactScaled(neg ? -scaled : scaled, 2);
  return formatted;
}

export function formatMoney(value: string | number | null | undefined, unit: UnitMode = 'rupees'): string {
  if (value == null || value === '') return '—';
  const str = cleanNumericInput(value);
  if (!DECIMAL_RE.test(str)) return String(value);
  if (unit === 'rupees') return formatIndianNumber(str, 2);
  const shift = unit === 'crores' ? 7 : 5;
  return formatIndianNumber(scaleDecimalByPowerOfTen(str, shift), 2);
}

export function formatCompactINR(decimalStr: string | null | undefined): string {
  const str = absDecimalStr(decimalStr);
  if (!DECIMAL_RE.test(str)) return '₹0.00';
  if (compareDecimals(str, '10000000') >= 0) {
    return `₹${formatIndianNumber(scaleDecimalByPowerOfTen(str, 7), 2)} Cr`;
  }
  if (compareDecimals(str, '100000') >= 0) {
    return `₹${formatIndianNumber(scaleDecimalByPowerOfTen(str, 5), 2)} L`;
  }
  return `₹${formatIndianNumber(str, 2)}`;
}

export interface ReviewRowLike {
  debit: string;
  credit: string;
}

export interface CaReviewTotals {
  valid: boolean;
  balanced: boolean;
  drStr: string;
  crStr: string;
  diffStr: string;
}

export function computeCaReviewTotals(rows: readonly ReviewRowLike[]): CaReviewTotals {
  const vals: string[] = [];
  let valid = true;
  for (const r of rows) {
    const dr = cleanNumericInput(r.debit);
    const cr = cleanNumericInput(r.credit);
    if ((dr && !UNSIGNED_DECIMAL_RE.test(dr)) || (cr && !UNSIGNED_DECIMAL_RE.test(cr))) {
      valid = false;
    }
    vals.push(dr || '0', cr || '0');
  }
  const scale = maxScale(vals, 2);
  let drSum = 0n;
  let crSum = 0n;
  if (valid) {
    for (const r of rows) {
      const dr = parseExactScaled(r.debit, scale);
      const cr = parseExactScaled(r.credit, scale);
      if (dr === null || cr === null || (dr > 0n && cr > 0n)) {
        valid = false;
        break;
      }
      drSum += dr;
      crSum += cr;
    }
  }
  const diff = drSum - crSum;
  return {
    valid,
    balanced: valid && diff === 0n && drSum > 0n,
    drStr: formatExactScaled(drSum, scale),
    crStr: formatExactScaled(crSum, scale),
    diffStr: formatExactScaled(diff, scale),
  };
}
