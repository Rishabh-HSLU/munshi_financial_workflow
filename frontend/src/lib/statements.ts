import type { CompilePayload } from '../api/client';
import type {
  Adjustment,
  CompiledBalanceSheet,
  CompileMode,
  EntitySchemaInfo,
  EntityType,
  LayoutType,
  LedgerMapping,
  MappingSuggestion,
  PartnerTerms,
  ReviewDraft,
  ReviewDraftRow,
  StatementNode,
  TrialBalance,
} from '../api/types';
import { caWording } from './caWording';

export const ENTITIES: ReadonlyArray<{ id: EntityType; label: string }> = [
  { id: 'company_schedule_iii', label: 'Company · Schedule III Div I' },
  { id: 'llp', label: 'LLP · Statement of Account' },
  { id: 'partnership', label: 'Partnership Firm' },
  { id: 'proprietorship', label: 'Proprietorship' },
  { id: 'npo', label: 'NPO / Trust / Institution' },
];

export const ENTITY_LABEL: Record<string, string> = Object.fromEntries(
  ENTITIES.map((e) => [e.id, e.label]),
);

const PARTNER_HEADS: Record<string, readonly string[]> = {
  partnership: ["Partners' drawings", "Partners' capital accounts", "Partners' current accounts"],
  llp: ['Contribution', 'Current Account'],
};

export type JobStatus = 'processing' | 'needs_review' | 'ready' | 'ca_review' | 'blocked';

export interface ClientJob {
  id: string;
  clientName: string;
  fileName: string;
  detected?: string[];
  booksQueries?: string;
  entityType: EntityType;
  status: JobStatus;
  tb: TrialBalance | null;
  sumDr: string;
  hasPY: boolean;
  schemas: Record<EntityType, EntitySchemaInfo> | null;
  statement: CompiledBalanceSheet | null;
  mappings: Record<string, LedgerMapping>;
  suggestions: MappingSuggestion[];
  adjustments: Adjustment[];
  partners: Record<string, PartnerTerms> | null;
  assumptions: string[];
  mode: CompileMode;
  layout: LayoutType | '';
  pdfUrl: string | null;
  pdfStale: boolean;
  canFinal: boolean;
  revision: number;
  suggesting?: boolean;
  hardIntegrityBlock?: boolean;
  blockReason?: string;
  blockDiff?: string | null;
  sourcePdfUrl?: string | null;
  reviewDraft?: ReviewDraft | null;
  reviewRows?: ReviewDraftRow[];
  reviewPage?: number;
}

export function jobLedgerNames(job: Pick<ClientJob, 'tb' | 'adjustments'> | null | undefined): string[] {
  if (!job?.tb) return [];
  const names = new Set(job.tb.lines.map((l) => l.account_name));
  for (const adj of job.adjustments || []) {
    for (const line of adj.lines || []) {
      names.add(line.account_name);
    }
  }
  return [...names];
}

export function jobSubHeads(
  job: Pick<ClientJob, 'schemas' | 'entityType' | 'partners'>,
  head: string,
): string[] {
  const schema = job.schemas?.[job.entityType];
  if (!schema) return ['General'];
  if (!(PARTNER_HEADS[job.entityType] || []).includes(head)) {
    return schema.sub_heads;
  }
  const partnerNames = Object.keys(job.partners || {});
  return partnerNames.length ? partnerNames : schema.partner_names || schema.sub_heads;
}

export function ensureMappings(
  job: Pick<ClientJob, 'tb' | 'adjustments' | 'suggestions' | 'mappings' | 'schemas' | 'entityType' | 'partners'>,
): Record<string, LedgerMapping> {
  const names = jobLedgerNames(job);
  const next: Record<string, LedgerMapping> = { ...job.mappings };
  for (const name of names) {
    const suggestion = (job.suggestions || []).find((item) => item.ledger_name === name);
    const current = next[name] || {
      head: suggestion?.head || '',
      sub_head: suggestion?.sub_head || 'General',
      ca_approved: false,
      is_contra: false,
    };
    const subs = jobSubHeads(job, current.head);
    const sub_head = subs.length && !subs.includes(current.sub_head) ? subs[0] : current.sub_head;
    next[name] = { ...current, sub_head };
  }
  return next;
}

export function collectPendingReasons(
  node: StatementNode | null | undefined,
  out: Map<string, string> = new Map(),
): Map<string, string> {
  if (!node) return out;
  if (node.name && node.quarantine_reason) {
    const existing = out.get(node.name);
    out.set(node.name, existing ? `${existing}; ${node.quarantine_reason}` : node.quarantine_reason);
  }
  for (const child of node.children || []) {
    collectPendingReasons(child, out);
  }
  return out;
}

export function jobAttentionCount(job: ClientJob | null | undefined): number {
  if (!job || job.status === 'blocked' || !job.tb) return 0;
  const names = jobLedgerNames(job);
  const pending = collectPendingReasons(job.statement?.pending_ca_review);
  let count = (job.assumptions || []).length;
  for (const name of names) {
    const m = job.mappings[name];
    if (!m?.head || !m.ca_approved || pending.has(name)) {
      count += 1;
    }
  }
  count += (job.statement?.warnings || []).length;
  return count;
}

export function recomputeJobStatus(job: ClientJob): { canFinal: boolean; status: JobStatus } {
  if (job.status === 'blocked' || job.status === 'ca_review') {
    return { canFinal: false, status: job.status };
  }
  const names = jobLedgerNames(job);
  const allApproved =
    names.length > 0 && names.every((n) => Boolean(job.mappings[n]?.head && job.mappings[n]?.ca_approved));
  const ready = Boolean(
    job.statement?.is_final_ready &&
      allApproved &&
      !(job.assumptions || []).length &&
      !(job.statement?.warnings || []).length,
  );
  return {
    canFinal: ready,
    status: ready ? 'ready' : 'needs_review',
  };
}

export function buildCompilePayload(job: ClientJob, modeOverride?: CompileMode): CompilePayload {
  if (!job.tb) {
    throw new Error('Cannot compile without a Trial Balance.');
  }
  const cleanMappings = Object.fromEntries(
    Object.entries(job.mappings || {}).filter(([, m]) => Boolean(m && m.head)),
  );
  return {
    trial_balance: job.tb,
    entity_type: job.entityType,
    mappings: cleanMappings,
    suggestions: (job.suggestions || []).map(({ ledger_name, head, confidence, sub_head }) => ({
      ledger_name,
      head,
      confidence: String(confidence),
      sub_head: sub_head || 'General',
    })),
    adjustments: job.adjustments || [],
    partners: job.partners || null,
    mode: modeOverride || job.mode || 'draft',
    require_ca_approval: true,
  };
}

export function collectLeafNames(node: StatementNode | null | undefined, set: Set<string> = new Set()): Set<string> {
  if (!node) return set;
  if (!node.children || !node.children.length) {
    if (node.name) set.add(node.name);
    return set;
  }
  for (const child of node.children) {
    collectLeafNames(child, set);
  }
  return set;
}

export function findNodeByName(roots: ReadonlyArray<StatementNode | null | undefined>, targetName: string): StatementNode | null {
  for (const root of roots) {
    if (!root) continue;
    if (root.name === targetName) return root;
    if (root.children?.length) {
      const hit = findNodeByName(root.children, targetName);
      if (hit) return hit;
    }
  }
  return null;
}

const CF_INVESTING = new Set([
  'Property, plant and equipment',
  'Capital work-in-progress',
  'Intangible assets',
  'Intangible assets under development',
  'Investments',
  'Non-current investments',
  'Current investments',
  'Long-term loans and advances',
  'Other non-current assets',
]);
const CF_BORROWINGS = new Set([
  'Long-term borrowings',
  'Short-term borrowings',
  'Loans from partners',
  'Other long-term liabilities',
]);
const CF_DEFERRED = new Set(['Deferred tax assets (net)', 'Deferred tax liabilities (net)']);

export function cashFlowLedgersForKey(
  stmt: CompiledBalanceSheet | null | undefined,
  names: readonly string[],
  key: string,
): string[] {
  if (!stmt) return [];
  const nameSet = new Set(names);
  const [assets, equity, liabilities] = stmt.sections || [];
  const pl = stmt.profit_and_loss;
  const leavesOf = (node: StatementNode | null | undefined) =>
    [...collectLeafNames(node)].filter((n) => nameSet.has(n));
  const headsMatching = (section: StatementNode | null | undefined, pred: (h: StatementNode) => boolean) => {
    if (!section?.children) return [];
    const out = new Set<string>();
    section.children.filter(pred).forEach((h) => leavesOf(h).forEach((n) => out.add(n)));
    return [...out];
  };
  const isTax = (n: string) =>
    /current tax|income[ -]?tax|taxation|tax expense|provision for tax|advance tax|\bTDS\b/i.test(n);
  const isDep = (n: string) => /depreciation|amorti[sz]ation/i.test(n);
  const isInterest = (n: string) => /\binterest\b|finance (?:costs?|charges?)/i.test(n);
  const isInvInc = (n: string) =>
    /profit.*(?:sale|disposal)|investment income|\binterest\b|\bdividends?\b|loss.*(?:sale|disposal)/i.test(n);
  const allPl = leavesOf(pl);
  const cashLedgers = headsMatching(assets, (h) => h.name === 'Cash and cash equivalents');

  if (key === 'opening_cash' || key === 'closing_cash') return cashLedgers;
  if (key === 'profit_before_tax') return allPl;
  if (key === 'tax_paid') return names.filter(isTax);
  if (key === 'non_cash_adjustments') {
    const defLedgers = [
      ...headsMatching(assets, (h) => CF_DEFERRED.has(h.name)),
      ...headsMatching(liabilities, (h) => CF_DEFERRED.has(h.name)),
    ];
    return [...new Set([...allPl.filter((n) => isDep(n) || isInterest(n) || isInvInc(n)), ...defLedgers])];
  }
  if (key === 'working_capital_changes') {
    const wcAssets = headsMatching(
      assets,
      (h) => !CF_INVESTING.has(h.name) && !CF_DEFERRED.has(h.name) && h.name !== 'Cash and cash equivalents',
    );
    const wcLiabs = headsMatching(liabilities, (h) => !CF_BORROWINGS.has(h.name) && !CF_DEFERRED.has(h.name));
    return [...new Set([...wcAssets, ...wcLiabs])].filter((n) => !isTax(n));
  }
  if (key === 'operating') {
    const wc = cashFlowLedgersForKey(stmt, names, 'working_capital_changes');
    const tx = cashFlowLedgersForKey(stmt, names, 'tax_paid');
    return [...new Set([...allPl, ...wc, ...tx])];
  }
  if (key === 'investing') {
    const invAssets = headsMatching(assets, (h) => CF_INVESTING.has(h.name));
    const invPl = allPl.filter((n) => isInvInc(n) || isDep(n));
    return [...new Set([...invAssets, ...invPl])];
  }
  if (key === 'financing') {
    const eq = leavesOf(equity);
    const bor = headsMatching(liabilities, (h) => CF_BORROWINGS.has(h.name));
    const finPl = allPl.filter(isInterest);
    return [...new Set([...eq, ...bor, ...finPl])];
  }
  if (key === 'net_change') return cashLedgers.length ? cashLedgers : [...names];
  return [];
}

export interface AttentionItem {
  id: string;
  group: 'Assumptions' | 'Unclassified Ledgers' | 'Verification Warnings';
  what: string;
  why: string;
  targetTab: 'inspect' | 'settings';
  ledgerName?: string;
}

export function buildAttentionItems(job: ClientJob): AttentionItem[] {
  const items: AttentionItem[] = [];
  const names = jobLedgerNames(job);
  const pending = collectPendingReasons(job.statement?.pending_ca_review);
  const warningsByLedger = new Map<string, string>();
  for (const w of job.statement?.warnings || []) {
    const cleaned = caWording(w.code, names);
    const prev = warningsByLedger.get(w.ledger_name);
    warningsByLedger.set(w.ledger_name, prev ? `${prev}; ${cleaned}` : cleaned);
  }

  (job.assumptions || []).forEach((assumption, idx) => {
    items.push({
      id: `assumption-${idx}`,
      group: 'Assumptions',
      what: caWording(assumption, names),
      why: 'Inferred from document defaults — confirm before Final sign-off.',
      targetTab: 'settings',
    });
  });

  for (const name of names) {
    const m = job.mappings[name];
    const s = (job.suggestions || []).find((item) => item.ledger_name === name);
    const pReason = pending.get(name);
    const wReason = warningsByLedger.get(name);
    if (!m?.head || !m.ca_approved || pReason || wReason) {
      const reasons = [
        !m?.head ? 'No statement head assigned yet.' : !m.ca_approved ? 'Awaiting CA confirmation.' : '',
        pReason ? caWording(pReason, names) : '',
        wReason ? caWording(wReason, names) : '',
        s?.rationale ? caWording(s.rationale, names) : '',
      ].filter(Boolean);
      items.push({
        id: `ledger-${name}`,
        group: wReason ? 'Verification Warnings' : 'Unclassified Ledgers',
        what: name,
        why: reasons.join(' · ') || 'Requires CA review.',
        targetTab: 'inspect',
        ledgerName: name,
      });
    }
  }
  return items;
}
