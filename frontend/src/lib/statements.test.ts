import { describe, expect, it } from 'vitest';
import type { AuditQueryDraft, AuditQueryItem } from '../api/types';
import {
  buildAuditDecisions,
  computeAuditMetrics,
  defaultFyEndPostingDate,
  effectiveAuditDecision,
  parseUploadedExceptions,
  type BatchEdit,
  type RowEdit,
} from './auditQueries';
import {
  buildCompilePayload,
  ensureMappings,
  jobAttentionCount,
  recomputeJobStatus,
  type ClientJob,
} from './statements';

function makeSampleJob(): ClientJob {
  return {
    id: 'job-1',
    clientName: 'Acme Traders',
    fileName: 'acme.xlsx',
    entityType: 'proprietorship',
    status: 'needs_review',
    tb: {
      header: {
        entity_name: 'Acme Traders',
        financial_year_start: '2025-04-01',
        financial_year_end: '2026-03-31',
      },
      lines: [
        {
          account_name: 'Cash in Hand',
          current_year_debit: '1000.00',
          current_year_credit: '0.00',
          source_doc_id: 'acme.xlsx',
          timestamp: '2026-03-31T00:00:00Z',
        },
        {
          account_name: 'Capital Account',
          current_year_debit: '0.00',
          current_year_credit: '1000.00',
          source_doc_id: 'acme.xlsx',
          timestamp: '2026-03-31T00:00:00Z',
        },
      ],
    },
    sumDr: '1000.00',
    hasPY: false,
    schemas: {
      proprietorship: {
        heads: ['Cash and cash equivalents', "Proprietor's capital"],
        sub_heads: ['General'],
      },
    } as ClientJob['schemas'],
    statement: null,
    mappings: {},
    suggestions: [
      {
        ledger_name: 'Cash in Hand',
        head: 'Cash and cash equivalents',
        confidence: '0.95',
        sub_head: 'General',
      },
    ],
    adjustments: [],
    partners: null,
    assumptions: [],
    mode: 'draft',
    layout: '',
    pdfUrl: null,
    pdfStale: true,
    canFinal: false,
    revision: 0,
  };
}

describe('statement job logic', () => {
  it('ensures mappings, computes attention count, and builds exact compile payload', () => {
    const job = makeSampleJob();
    job.mappings = ensureMappings(job);
    expect(job.mappings['Cash in Hand']?.head).toBe('Cash and cash equivalents');
    expect(jobAttentionCount(job)).toBe(2);

    const payload = buildCompilePayload(job);
    expect(payload.require_ca_approval).toBe(true);
    expect(Object.keys(payload.mappings)).toEqual(['Cash in Hand']);
    expect(recomputeJobStatus(job)).toEqual({ canFinal: false, status: 'needs_review' });
  });
});

describe('audit query logic', () => {
  const item1: AuditQueryItem = {
    id: '1-aaa',
    pattern_group_key: 'snap:bank:UNMATCHED_STATEMENT:dr:ATM WDL',
    source: 'bank',
    code: 'UNMATCHED_STATEMENT',
    amount_diff: '-2000.00',
    narration: 'ATM WDL 001',
    suggested_head: 'Cash in Hand',
    confidence: 'high',
    rationale: 'Possible cash withdrawal.',
    client_query_text: 'Please confirm who collected the cash.',
    auto_post_allowed: false,
  };
  const item2: AuditQueryItem = {
    ...item1,
    id: '2-bbb',
    amount_diff: '-500.25',
    narration: 'ATM WDL 002',
  };
  const draft: AuditQueryDraft = {
    status: 'needs_ca_review',
    auto_post_allowed: false,
    unresolved_inr: '2500.25',
    tabs: {
      bank_cash: { items: [item1, item2], unresolved_inr: '2500.25' },
      gst: { items: [], unresolved_inr: '0.00' },
      tds_26as: { items: [], unresolved_inr: '0.00' },
      msme_43bh: { items: [], unresolved_inr: '0.00' },
    },
  };

  it('row ask_client overrides batch approval and updates unresolved metrics exactly', () => {
    const batchEdits: Record<string, BatchEdit> = {
      [item1.pattern_group_key]: {
        head: 'Office Petty Cash',
        counter_account: 'Bank Account',
        head_side: 'dr',
        purpose: 'Petty cash withdrawal',
      },
    };
    const rowEdits: Record<string, RowEdit> = {
      [item2.id]: {
        action: 'ask_client',
        client_query_text: 'Who collected cash?',
      },
    };

    expect(effectiveAuditDecision(item1, rowEdits, batchEdits).action).toBe('approve_batch');
    expect(effectiveAuditDecision(item2, rowEdits, batchEdits).action).toBe('ask_client');

    const metrics = computeAuditMetrics(draft, rowEdits, batchEdits);
    expect(metrics.approvedCount).toBe(1);
    expect(metrics.parkedItems).toHaveLength(1);
    expect(metrics.totalUnresolvedInr).toBe('500.25');
    expect(metrics.whatsappText).toContain('Who collected cash?');

    const decisions = buildAuditDecisions(rowEdits, batchEdits);
    expect(decisions[item1.pattern_group_key]?.action).toBe('approve_batch');
    expect(decisions[item2.id]?.action).toBe('ask_client');
  });

  it('parses both plain exception arrays and triage_golden issue wrappers', () => {
    const parsed = parseUploadedExceptions([
      {
        issue: { source: 'bank', code: 'BANK_CHARGES', amount_diff: '-59.00', narration: 'SMS Fee' },
        expected_head: 'Bank Charges',
      },
    ]);
    expect(parsed).toEqual([
      { source: 'bank', code: 'BANK_CHARGES', amount_diff: '-59.00', narration: 'SMS Fee' },
    ]);
  });

  it('computes March 31 FY end date', () => {
    expect(defaultFyEndPostingDate(new Date('2026-12-15T00:00:00Z'))).toBe('2027-03-31');
    expect(defaultFyEndPostingDate(new Date('2026-02-10T00:00:00Z'))).toBe('2026-03-31');
  });
});
