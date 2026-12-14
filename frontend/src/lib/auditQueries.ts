import type {
  AuditQueryDecision,
  AuditQueryDraft,
  AuditQueryItem,
  AuditTabId,
  ReconciliationException,
} from '../api/types';
import { absDecimalStr, exactSumDecimals } from './decimal';

export const AUDIT_TABS: ReadonlyArray<{ id: AuditTabId; label: string }> = [
  { id: 'bank_cash', label: 'Bank / Cash' },
  { id: 'gst', label: 'GST' },
  { id: 'tds_26as', label: '26AS / AIS' },
  { id: 'msme_43bh', label: 'MSME 43B(h)' },
];

export const AUDIT_LEDGER_HEADS: readonly string[] = [
  'Cash in Hand',
  'Drawings',
  'Bank Charges',
  'Input GST',
  'Output GST',
  'TDS Receivable',
  'Income',
  'MSME 43B(h)',
  'Office Cash',
  'Office Petty Cash',
  'Partner Drawings',
  'Bank Account',
  'GST Payable',
  'TDS Payable',
  'Sundry Creditors',
];

export interface RowEdit {
  action?: 'approve' | 'ask_client';
  head?: string;
  counter_account?: string;
  head_side?: 'dr' | 'cr';
  purpose?: string;
  client_query_text?: string;
  draftHead?: string;
}

export interface BatchEdit {
  head: string;
  counter_account: string;
  head_side: 'dr' | 'cr';
  purpose: string;
}

export type EffectiveDecision =
  | {
      status: 'parked';
      action: 'ask_client';
      head: '';
      clientQueryText: string;
    }
  | {
      status: 'staged';
      action: 'approve' | 'approve_batch';
      head: string;
      counterAccount: string;
      headSide: 'dr' | 'cr';
      purpose: string;
    }
  | {
      status: 'pending';
      action: null;
      head: string;
      clientQueryText: string;
    };

export function auditCounterAccount(source: string): string {
  if (source === 'bank' || source === 'books' || source === 'loan') return 'Bank Account';
  if (source === 'GSTR-1' || source === 'GSTR-2B' || source === 'GSTR-3B') return 'GST Payable';
  if (source === '26AS' || source === 'AIS') return 'TDS Payable';
  return 'Sundry Creditors';
}

export function auditHeadSide(amountDiff: string): 'dr' | 'cr' {
  return String(amountDiff ?? '').trim().startsWith('-') ? 'dr' : 'cr';
}

export function defaultFyEndPostingDate(now: Date = new Date()): string {
  const endYear = now.getMonth() >= 3 ? now.getFullYear() + 1 : now.getFullYear();
  return `${endYear}-03-31`;
}

export function parseUploadedExceptions(raw: unknown): ReconciliationException[] {
  if (!Array.isArray(raw)) {
    throw new Error('Supply a JSON array of audit exceptions.');
  }
  const normalized: ReconciliationException[] = raw.map((entry, idx) => {
    const candidate =
      entry && typeof entry === 'object' && 'issue' in entry && entry.issue && typeof entry.issue === 'object'
        ? (entry as { issue: Record<string, unknown> }).issue
        : (entry as Record<string, unknown>);
    if (!candidate || typeof candidate !== 'object') {
      throw new Error(`Row ${idx + 1} is not a valid exception object.`);
    }
    const source = String(candidate.source ?? '').trim();
    const code = String(candidate.code ?? '').trim();
    const narration = String(candidate.narration ?? '').trim();
    const amountDiffRaw = candidate.amount_diff;
    if (!source || !code || !narration || typeof amountDiffRaw !== 'string') {
      throw new Error(`Row ${idx + 1} must contain source, code, narration, and decimal-string amount_diff.`);
    }
    const item: ReconciliationException = {
      source,
      code,
      amount_diff: amountDiffRaw,
      narration,
    };
    if (typeof candidate.requires_ca_triage === 'boolean') {
      item.requires_ca_triage = candidate.requires_ca_triage;
    }
    if (candidate.metadata && typeof candidate.metadata === 'object') {
      item.metadata = Object.fromEntries(
        Object.entries(candidate.metadata as Record<string, unknown>).map(([k, v]) => [k, String(v ?? '')]),
      );
    }
    return item;
  });
  if (!normalized.length) {
    throw new Error('The uploaded JSON contains zero audit exceptions.');
  }
  return normalized;
}

export function effectiveAuditDecision(
  item: AuditQueryItem,
  rowEdits: Record<string, RowEdit>,
  batchEdits: Record<string, BatchEdit>,
): EffectiveDecision {
  const rowEdit = rowEdits[item.id];
  const batchEdit = batchEdits[item.pattern_group_key];
  if (rowEdit?.action === 'ask_client') {
    return {
      status: 'parked',
      action: 'ask_client',
      head: '',
      clientQueryText:
        rowEdit.client_query_text || item.client_query_text || 'Please clarify this entry and share supporting documents.',
    };
  }
  if (rowEdit?.action === 'approve' && rowEdit.head) {
    return {
      status: 'staged',
      action: 'approve',
      head: rowEdit.head,
      counterAccount: rowEdit.counter_account || auditCounterAccount(item.source),
      headSide: rowEdit.head_side || auditHeadSide(item.amount_diff),
      purpose: rowEdit.purpose || `CA verification: ${item.narration}`,
    };
  }
  if (!rowEdit && batchEdit?.head) {
    return {
      status: 'staged',
      action: 'approve_batch',
      head: batchEdit.head,
      counterAccount: batchEdit.counter_account || auditCounterAccount(item.source),
      headSide: batchEdit.head_side || auditHeadSide(item.amount_diff),
      purpose: batchEdit.purpose || `CA batch verification: ${item.narration}`,
    };
  }
  return {
    status: 'pending',
    action: null,
    head: rowEdit?.draftHead || '',
    clientQueryText: item.client_query_text || '',
  };
}

export interface AuditMetrics {
  totalUnresolvedInr: string;
  stagedCount: number;
  approvedCount: number;
  parkedItems: Array<{ item: AuditQueryItem; question: string }>;
  whatsappText: string;
  tabStats: Record<AuditTabId, { total: number; pending: number; unresolvedInr: string }>;
}

export function computeAuditMetrics(
  draft: AuditQueryDraft | null,
  rowEdits: Record<string, RowEdit>,
  batchEdits: Record<string, BatchEdit>,
): AuditMetrics {
  const tabs = draft?.tabs;
  const tabStats = {} as AuditMetrics['tabStats'];
  const unresolvedValues: string[] = [];
  const queryLines: string[] = [];
  const parkedItems: AuditMetrics['parkedItems'] = [];
  let stagedCount = 0;
  let approvedCount = 0;

  for (const tab of AUDIT_TABS) {
    const items = tabs?.[tab.id]?.items || [];
    const tabUnresolved: string[] = [];
    let tabPending = 0;
    for (const item of items) {
      const eff = effectiveAuditDecision(item, rowEdits, batchEdits);
      const absAmt = absDecimalStr(item.amount_diff);
      if (eff.status === 'staged') {
        stagedCount += 1;
        approvedCount += 1;
      } else {
        tabUnresolved.push(absAmt);
        unresolvedValues.push(absAmt);
        if (eff.status === 'parked') {
          stagedCount += 1;
          parkedItems.push({ item, question: eff.clientQueryText });
          const label = String(item.narration || '').replace(/\s+/g, ' ').trim();
          queryLines.push(`${queryLines.length + 1}. ${item.source} · ${label} · ₹${item.amount_diff} — ${eff.clientQueryText}`);
        } else {
          tabPending += 1;
        }
      }
    }
    tabStats[tab.id] = {
      total: items.length,
      pending: tabPending,
      unresolvedInr: exactSumDecimals(tabUnresolved),
    };
  }

  return {
    totalUnresolvedInr: exactSumDecimals(unresolvedValues),
    stagedCount,
    approvedCount,
    parkedItems,
    whatsappText: queryLines.join('\n'),
    tabStats,
  };
}

export function buildAuditDecisions(
  rowEdits: Record<string, RowEdit>,
  batchEdits: Record<string, BatchEdit>,
): Record<string, AuditQueryDecision> {
  const decisions: Record<string, AuditQueryDecision> = {};
  for (const [pattern, batch] of Object.entries(batchEdits)) {
    if (batch?.head) {
      decisions[pattern] = {
        action: 'approve_batch',
        head: batch.head,
        counter_account: batch.counter_account,
        head_side: batch.head_side,
        purpose: batch.purpose,
      };
    }
  }
  for (const [rowId, edit] of Object.entries(rowEdits)) {
    if (edit?.action === 'approve' && edit.head) {
      decisions[rowId] = {
        action: 'approve',
        head: edit.head,
        counter_account: edit.counter_account,
        head_side: edit.head_side,
        purpose: edit.purpose,
      };
    } else if (edit?.action === 'ask_client') {
      decisions[rowId] = {
        action: 'ask_client',
        client_query_text: edit.client_query_text,
      };
    }
  }
  return decisions;
}
