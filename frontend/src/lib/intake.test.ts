import { afterEach, describe, expect, it, vi } from 'vitest';
import { ingestClientFile } from '../api/client';
import { describeIntake, emptyBatch } from './intake';
import type { ClientJob } from './statements';

const tb = {
  header: { entity_name: 'Example', financial_year_start: '2025-04-01', financial_year_end: '2026-03-31' },
  lines: [
    { account_name: 'Cash', current_year_debit: '100', current_year_credit: '0' },
    { account_name: 'Capital', current_year_debit: '0', current_year_credit: '100' },
  ],
};
const verified = {
  id: 'current', clientName: 'Example', status: 'needs_review', tb,
  statement: { entity_name: 'Example', sections: [{ name: 'Assets' }] },
} as ClientJob;
const batch = { ...emptyBatch, jobIds: [verified.id] };

describe('Engagement intake', () => {
  it('keeps the initial state quiet and excludes earlier clients, pending uploads and conflicts', () => {
    expect(describeIntake(emptyBatch, [], false, false)).toMatchObject({ reviewJob: null, badges: [], note: '' });
    const invalid = { ...emptyBatch, unverified: ['statement.pdf'] };
    expect(describeIntake(invalid, [verified], false, false)).toMatchObject({
      reviewJob: null, badges: [], note: expect.stringContaining('Trial Balance'),
    });
    expect(describeIntake(batch, [verified], true, false).reviewJob).toBeNull();
    expect(describeIntake(batch, [verified], false, true).reviewJob).toBeNull();
  });

  it.each(['processing', 'blocked', 'ca_review'] as const)('locks review while %s', (status) => {
    const intake = describeIntake(batch, [{ ...verified, status }], false, false);
    expect(intake.reviewJob).toBeNull();
    expect(intake.badges).toEqual([]);
  });

  it('requires a verified balance and statement, even for a ready status', () => {
    for (const missing of [{ tb: null }, { statement: null }, { hardIntegrityBlock: true }]) {
      const job: ClientJob = { ...verified, status: 'ready', ...missing };
      expect(describeIntake(batch, [job], false, false).reviewJob).toBeNull();
    }
  });

  it('keeps the selected client within a batch and lists each detected type once', () => {
    const books = { ...verified, id: 'books', detected: ['Raw Books', 'GST'] };
    const current = { ...batch, jobIds: ['books', verified.id] };
    const intake = describeIntake(current, [books, verified], false, false, verified.id);
    expect(intake.reviewJob).toBe(verified);
    expect(intake.badges).toEqual(['Raw Books', 'GST', 'Trial Balance']);
    expect(intake.note).toContain('Example');
  });
});

describe('File confirmation', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('requires a real response even for a file named Trial Balance', async () => {
    const fetch = vi.fn().mockResolvedValue(Response.json({ header: tb.header, lines: [] }));
    vi.stubGlobal('fetch', fetch);
    await expect(ingestClientFile(new File([''], 'Trial Balance.xlsx'), 'ca')).rejects.toThrow('verified');
    expect(fetch).toHaveBeenCalledWith('/ingest', expect.objectContaining({ body: expect.any(FormData) }));
  });

  it('never trusts decisions embedded in uploaded books or treats an outstanding query as closed', async () => {
    const template = {
      books: { period_end: '2026-03-31' }, entity_name: 'Example', decisions: { one: { action: 'approve' } },
    };
    const file = new File([JSON.stringify(template)], 'books.json');
    const response = Response.json({
      review_draft: { status: 'needs_ca_review', tabs: {} }, exceptions: [{ source: 'bank' }],
    }, { status: 422 });
    const fetch = vi.fn().mockResolvedValue(response);
    vi.stubGlobal('fetch', fetch);
    const result = await ingestClientFile(file, 'ca');
    expect(fetch.mock.calls[0][0]).toBe('/api/books/close-and-compile');
    expect(JSON.parse(fetch.mock.calls[0][1].body).decisions).toEqual({});
    expect(result).toMatchObject({ ok: false, booksReview: { periodEnd: '2026-03-31' } });
  });

  it('uses the books response and labels only the supplied reconciliation evidence', async () => {
    const file = new File([JSON.stringify({
      books: { period_end: '2026-03-31' }, entity_name: 'Example', bank: {}, form26as: [{}], msme_invoices: [],
    })], 'books.json');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({
      trial_balance: tb, entity_type: 'llp', statement: verified.statement, schemas: { llp: {} },
      mappings: {}, partners: null, triage: { client_queries: '' },
    })));
    expect(await ingestClientFile(file, 'ca')).toMatchObject({
      ok: true, tb, detected: ['Raw Books', 'Bank/Loan', '26AS'],
    });
  });
});
