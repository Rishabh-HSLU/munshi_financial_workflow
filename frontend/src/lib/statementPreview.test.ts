import { describe, expect, it } from 'vitest';
import { buildStatementPreview } from './statementPreview';

describe('statement preview roll-up', () => {
  it('groups unmapped rows into italic-class unclassified lines so the Balance Sheet ties', () => {
    const preview = buildStatementPreview([
      { name: 'Bank', amount: '-125000.00', head: '' },
      { name: 'Capital', amount: '-125000.00', head: '' },
      { name: 'Drawings', amount: '125000.00', head: '' },
      { name: 'Cash in Hand', amount: '125000.00', head: 'Cash and cash equivalents' },
    ]);

    expect(preview.unclassifiedCount).toBe(3);
    expect(preview.unclassifiedCredits).toEqual({ count: 2, amount: '250000.00' });
    expect(preview.unclassifiedDebits).toEqual({ count: 1, amount: '125000.00' });
    expect(preview.assets).toEqual([{ head: 'Cash and cash equivalents', amount: '125000.00' }]);
    expect(preview.equityLiabilities).toEqual([]);
    expect(preview.totalEquityLiabilities).toBe('250000.00');
    expect(preview.totalAssets).toBe('250000.00');
  });

  it('rolls mapped Balance Sheet heads to their side and ties when fully classified', () => {
    const preview = buildStatementPreview([
      { name: 'Cash in Hand', amount: '125000.00', head: 'Cash and cash equivalents' },
      { name: 'Bank', amount: '-125000.00', head: 'Short-term borrowings' },
      { name: 'Capital', amount: '-125000.00', head: 'Share capital' },
      { name: 'Drawings', amount: '125000.00', head: 'Other current assets' },
    ]);

    expect(preview.unclassifiedCount).toBe(0);
    expect(preview.unclassifiedCredits).toBeNull();
    expect(preview.unclassifiedDebits).toBeNull();
    expect(preview.assets.map((line) => line.head)).toEqual([
      'Cash and cash equivalents',
      'Other current assets',
    ]);
    expect(preview.equityLiabilities.map((line) => line.amount)).toEqual([
      '125000.00',
      '125000.00',
    ]);
    expect(preview.totalAssets).toBe('250000.00');
    expect(preview.totalEquityLiabilities).toBe('250000.00');
  });

  it('rolls Revenue and Expenses into a live Profit & Loss with net profit', () => {
    const preview = buildStatementPreview([
      { name: 'Sales', amount: '-300000.00', head: 'Revenue' },
      { name: 'Rent Paid', amount: '100000.00', head: 'Expenses' },
      { name: 'Bank', amount: '-200000.00', head: 'Cash and cash equivalents' },
    ]);

    expect(preview.profitLoss.revenue).toBe('300000.00');
    expect(preview.profitLoss.expenses).toBe('100000.00');
    expect(preview.profitLoss.netProfit).toBe('200000.00');
    // A credit balance mapped to an asset head nets against assets.
    expect(preview.assets).toEqual([{ head: 'Cash and cash equivalents', amount: '-200000.00' }]);
    expect(preview.totalAssets).toBe('-200000.00');
  });

  it('honours schema head order for lines within a section', () => {
    const preview = buildStatementPreview(
      [
        { name: 'Cash in Hand', amount: '10.00', head: 'Cash and cash equivalents' },
        { name: 'Stock', amount: '20.00', head: 'Inventories' },
      ],
      { headOrder: ['Inventories', 'Cash and cash equivalents'] },
    );

    expect(preview.assets.map((line) => line.head)).toEqual([
      'Inventories',
      'Cash and cash equivalents',
    ]);
  });
});
