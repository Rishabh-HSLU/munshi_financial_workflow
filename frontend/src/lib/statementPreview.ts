import { absDecimalStr, exactDiff, exactSumDecimals, isZeroDecimal } from './decimal';

/**
 * Live draft roll-up for the Statement Preview drawer.
 *
 * Amounts are the signed ledger balances used on Page 2 (Dr positive, Cr
 * negative, adjustments included). Balance Sheet asset heads are debit-normal
 * and equity/liability heads are credit-normal, mirroring the compiler, so
 * head lines carry side-normal signed totals. Unmapped rows are grouped by
 * balance sign into Unclassified Credits/Debits so both Balance Sheet totals
 * stay honest (and tie on a tallied trial balance) mid-flight.
 */

export interface PreviewInputRow {
  name: string;
  /** Signed amount: debit positive, credit negative. */
  amount: string;
  /** Statutory head from the current mapping, or '' when unclassified. */
  head: string;
}

export interface HeadLine {
  head: string;
  /** Side-normal signed total (assets/Revenue conventions per statement). */
  amount: string;
}

export interface UnclassifiedLine {
  count: number;
  amount: string;
}

export interface StatementPreviewData {
  unclassifiedCount: number;
  equityLiabilities: HeadLine[];
  unclassifiedCredits: UnclassifiedLine | null;
  totalEquityLiabilities: string;
  assets: HeadLine[];
  unclassifiedDebits: UnclassifiedLine | null;
  totalAssets: string;
  profitLoss: {
    lines: HeadLine[];
    revenue: string;
    expenses: string;
    netProfit: string;
  };
}

export interface HeadClassification {
  assetHeads?: ReadonlySet<string>;
  equityLiabilityHeads?: ReadonlySet<string>;
  profitHeads?: ReadonlySet<string>;
  headOrder?: readonly string[];
}

const FALLBACK_PROFIT_HEADS: ReadonlySet<string> = new Set(['Revenue', 'Expenses']);

const FALLBACK_ASSET_HEADS: ReadonlySet<string> = new Set([
  'Property, plant and equipment',
  'Capital work-in-progress',
  'Intangible assets',
  'Intangible assets under development',
  'Investments',
  'Non-current investments',
  'Current investments',
  'Deferred tax assets (net)',
  'Long-term loans and advances',
  'Other non-current assets',
  'Inventories',
  'Trade receivables',
  'Cash and cash equivalents',
  'Loans and advances',
  'Short-term loans and advances',
  'Other assets',
  'Other current assets',
]);

const FALLBACK_EQUITY_LIABILITY_HEADS: ReadonlySet<string> = new Set([
  'Share capital',
  'Reserves and surplus',
  'Money received against share warrants',
  'Share application money pending allotment',
  'Long-term borrowings',
  'Deferred tax liabilities (net)',
  'Other long-term liabilities',
  'Long-term provisions',
  'Short-term borrowings',
  'Trade payables',
  'Other current liabilities',
  'Short-term provisions',
  'Capital fund',
  'Earmarked funds',
  'Contribution',
  'Current Account',
  'Loans from partners',
  'Secured loans',
  'Unsecured loans',
  'Current liabilities',
  'Current liabilities and provisions',
  "Partners' capital accounts",
  "Partners' current accounts",
  "Partners' drawings",
  "Proprietor's capital",
  "Proprietor's drawings",
  'Provisions',
  'Other liabilities',
]);

const isCreditBalance = (amount: string) => amount.startsWith('-') && !isZeroDecimal(amount);
const isDebitBalance = (amount: string) => !amount.startsWith('-') && !isZeroDecimal(amount);

export type PreviewSide = 'profitLoss' | 'assets' | 'equityLiabilities';

export function classifyPreviewHead(
  head: string,
  amount: string,
  classification: HeadClassification = {},
): PreviewSide {
  const profitHeads = classification.profitHeads?.size ? classification.profitHeads : FALLBACK_PROFIT_HEADS;
  if (profitHeads.has(head) || FALLBACK_PROFIT_HEADS.has(head)) return 'profitLoss';
  if (classification.assetHeads?.has(head) || FALLBACK_ASSET_HEADS.has(head)) return 'assets';
  if (classification.equityLiabilityHeads?.has(head) || FALLBACK_EQUITY_LIABILITY_HEADS.has(head)) {
    return 'equityLiabilities';
  }
  // Unknown mapped head: fall back to the balance side so totals still tie.
  return isCreditBalance(amount) ? 'equityLiabilities' : 'assets';
}

const isCreditNormalProfitHead = (head: string) => /revenue|income|gain/i.test(head);

export function buildStatementPreview(
  rows: readonly PreviewInputRow[],
  classification: HeadClassification = {},
): StatementPreviewData {
  const order = new Map((classification.headOrder || []).map((head, index) => [head, index]));
  const byHead = (a: HeadLine, b: HeadLine) => {
    const oa = order.get(a.head) ?? Number.MAX_SAFE_INTEGER;
    const ob = order.get(b.head) ?? Number.MAX_SAFE_INTEGER;
    return oa - ob || a.head.localeCompare(b.head);
  };

  const assetBuckets = new Map<string, string[]>();
  const liabilityBuckets = new Map<string, string[]>();
  const profitBuckets = new Map<string, string[]>();
  let unclassifiedCount = 0;
  const unclassifiedCreditAmounts: string[] = [];
  const unclassifiedDebitAmounts: string[] = [];
  let creditCount = 0;
  let debitCount = 0;

  const push = (map: Map<string, string[]>, head: string, value: string) => {
    const values = map.get(head) ?? [];
    values.push(value);
    map.set(head, values);
  };

  for (const row of rows) {
    const head = (row.head || '').trim();
    if (!head) {
      unclassifiedCount += 1;
      if (isCreditBalance(row.amount)) {
        creditCount += 1;
        unclassifiedCreditAmounts.push(absDecimalStr(row.amount));
      } else if (isDebitBalance(row.amount)) {
        debitCount += 1;
        unclassifiedDebitAmounts.push(absDecimalStr(row.amount));
      }
      continue;
    }
    const side = classifyPreviewHead(head, row.amount, classification);
    if (side === 'assets') {
      push(assetBuckets, head, row.amount);
    } else if (side === 'equityLiabilities') {
      push(liabilityBuckets, head, exactDiff('0', row.amount));
    } else {
      push(profitBuckets, head, isCreditNormalProfitHead(head) ? exactDiff('0', row.amount) : row.amount);
    }
  }

  const toLines = (buckets: Map<string, string[]>): HeadLine[] =>
    [...buckets.entries()]
      .map(([head, values]) => ({ head, amount: exactSumDecimals(values) }))
      .filter((line) => !isZeroDecimal(line.amount))
      .sort(byHead);

  const assets = toLines(assetBuckets);
  const equityLiabilities = toLines(liabilityBuckets);
  const profitLines = toLines(profitBuckets);

  const unclassifiedCredits: UnclassifiedLine | null = creditCount
    ? { count: creditCount, amount: exactSumDecimals(unclassifiedCreditAmounts) }
    : null;
  const unclassifiedDebits: UnclassifiedLine | null = debitCount
    ? { count: debitCount, amount: exactSumDecimals(unclassifiedDebitAmounts) }
    : null;

  const sumLines = (lines: HeadLine[], extra?: string | null) =>
    exactSumDecimals([...lines.map((line) => line.amount), ...(extra ? [extra] : [])]);

  const revenue = exactSumDecimals(
    profitLines.filter((line) => isCreditNormalProfitHead(line.head)).map((line) => line.amount),
  );
  const expenses = exactSumDecimals(
    profitLines.filter((line) => !isCreditNormalProfitHead(line.head)).map((line) => line.amount),
  );

  return {
    unclassifiedCount,
    equityLiabilities,
    unclassifiedCredits,
    totalEquityLiabilities: sumLines(equityLiabilities, unclassifiedCredits?.amount),
    assets,
    unclassifiedDebits,
    totalAssets: sumLines(assets, unclassifiedDebits?.amount),
    profitLoss: {
      lines: profitLines,
      revenue,
      expenses,
      netProfit: exactDiff(revenue, expenses),
    },
  };
}
