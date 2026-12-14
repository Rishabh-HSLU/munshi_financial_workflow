import { describe, expect, it } from 'vitest';
import {
  absDecimalStr,
  computeCaReviewTotals,
  exactDiff,
  exactSumDecimals,
  formatCompactINR,
  formatIndianNumber,
  formatMoney,
} from './decimal';

describe('exact Decimal arithmetic and Indian formatting', () => {
  it('sums arbitrary fractional rupees without binary float drift', () => {
    expect(exactSumDecimals(['0.10', '0.20'])).toBe('0.30');
    expect(exactSumDecimals(['123456.789', '0.211'])).toBe('123457.000');
    expect(exactDiff('1000.50', '1000.50')).toBe('0.00');
    expect(exactDiff('500.25', '750.50')).toBe('-250.25');
    expect(absDecimalStr('-33140.88')).toBe('33140.88');
  });

  it('formats Indian grouping and accounting parentheses', () => {
    expect(formatIndianNumber('1234567.89', 2)).toBe('12,34,567.89');
    expect(formatIndianNumber('-1234567.89', 2)).toBe('(12,34,567.89)');
    expect(formatIndianNumber('-0.00', 2)).toBe('0.00');
    expect(formatMoney('1234567.89', 'lakhs')).toBe('12.35');
    expect(formatMoney('12345678.90', 'crores')).toBe('1.23');
    expect(formatCompactINR('150000')).toBe('₹1.50 L');
    expect(formatCompactINR('25000000')).toBe('₹2.50 Cr');
  });

  it('validates single-sided Dr/Cr rows and detects exact balance', () => {
    const balanced = computeCaReviewTotals([
      { debit: '1,23,456.78', credit: '0' },
      { debit: '0', credit: '123456.78' },
    ]);
    expect(balanced.valid).toBe(true);
    expect(balanced.balanced).toBe(true);
    expect(balanced.diffStr).toBe('0.00');

    const twoSided = computeCaReviewTotals([{ debit: '100', credit: '100' }]);
    expect(twoSided.valid).toBe(false);
    expect(twoSided.balanced).toBe(false);
  });
});
