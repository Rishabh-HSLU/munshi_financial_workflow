import { caWording } from '../lib/caWording';
import type {
  AuditQueryApplyResult,
  AuditQueryDecision,
  AuditQueryDraft,
  CompiledBalanceSheet,
  CompileMode,
  DetectEntityResponse,
  EntitySchemaInfo,
  EntityType,
  ExportFormat,
  LayoutType,
  LedgerMapping,
  MappingSuggestion,
  PartnerTerms,
  ReconciliationException,
  ReviewDraft,
  TrialBalance,
  Adjustment,
} from './types';

export interface ApiErrorPayload {
  detail?: string | Array<{ msg?: string }>;
  review_draft?: ReviewDraft | AuditQueryDraft;
  debit_sum?: string;
  credit_sum?: string;
  exceptions?: ReconciliationException[];
}

export class ApiRequestError extends Error {
  readonly status: number;
  readonly payload: ApiErrorPayload;

  constructor(message: string, status: number, payload: ApiErrorPayload) {
    super(message);
    this.name = 'ApiRequestError';
    this.status = status;
    this.payload = payload;
  }
}

export interface CostCallback {
  onCost?: (costInr: string) => void;
}

function notifyCost(resp: Response, onCost?: (costInr: string) => void): void {
  const cost = resp.headers.get('X-AI-Cost-INR');
  if (cost != null && onCost) {
    onCost(cost);
  }
}

function extractMessage(data: ApiErrorPayload): string {
  if (typeof data.detail === 'string') return caWording(data.detail);
  if (Array.isArray(data.detail)) {
    return caWording(data.detail.map((e) => e.msg || '').filter(Boolean).join('; '));
  }
  return 'Request could not be completed. Check your inputs and try again.';
}

async function parseApiJson<T>(resp: Response, onCost?: (costInr: string) => void): Promise<T> {
  notifyCost(resp, onCost);
  const data = (await resp.json().catch(() => ({}))) as T & ApiErrorPayload;
  if (!resp.ok) {
    throw new ApiRequestError(extractMessage(data), resp.status, data);
  }
  return data;
}

function postJsonInit(payload: unknown): RequestInit {
  return {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  };
}

export interface ClosedBooks {
  trial_balance: TrialBalance;
  entity_type: EntityType;
  schemas: Record<EntityType, EntitySchemaInfo>;
  mappings: Record<string, LedgerMapping>;
  partners: Record<string, PartnerTerms> | null;
  statement: CompiledBalanceSheet;
  triage: AuditQueryApplyResult;
}

export interface BooksReview {
  file: File;
  draft: AuditQueryDraft;
  exceptions: ReconciliationException[];
  periodEnd: string;
  entityName: string;
  constitution: string;
}

export type IngestResult =
  | {
      ok: true;
      fileName: string;
      sourceFile: File;
      tb: TrialBalance;
      fyAssumed: boolean;
      closedBooks?: ClosedBooks;
      detected?: string[];
    }
  | {
      ok: false;
      fileName: string;
      sourceFile: File;
      error: string;
      payload: ApiErrorPayload;
      booksReview?: BooksReview;
    };

function checkTrialBalance(tb: TrialBalance) {
  if (
    !tb?.header?.entity_name?.trim() ||
    !Array.isArray(tb.lines) ||
    !tb.lines.length ||
    !tb.lines.every((line) =>
      line?.account_name?.trim() &&
      typeof line.current_year_debit === 'string' &&
      typeof line.current_year_credit === 'string',
    )
  ) {
    throw new Error('The Trial Balance could not be verified.');
  }
}

export async function closeRawBooks(
  file: File,
  decisions: Record<string, AuditQueryDecision> = {},
  postingDate: string | null = null,
): Promise<IngestResult> {
  const template = JSON.parse(await file.text());
  if (!template?.books?.period_end || !template.entity_name) {
    throw new Error('Use the completed Raw Books template.');
  }
  // An uploaded template cannot approve its own reconciliation differences.
  const response = await fetch('/api/books/close-and-compile', postJsonInit({
    ...template, decisions, posting_date: postingDate,
  }));
  try {
    const data = await parseApiJson<ClosedBooks>(response);
    checkTrialBalance(data.trial_balance);
    if (!data.statement?.sections?.length || !data.schemas?.[data.entity_type] || !data.mappings || !data.triage) {
      throw new Error('The Raw Books could not be verified.');
    }
    const detected = ['Raw Books'];
    if (template.bank || template.loans?.length) detected.push('Bank/Loan');
    if (template.gst) detected.push('GST');
    if (template.form26as?.length) detected.push('26AS');
    if (template.msme_invoices?.length) detected.push('MSME');
    return {
      ok: true, fileName: file.name, sourceFile: file, tb: data.trial_balance,
      fyAssumed: false, closedBooks: data, detected,
    };
  } catch (err) {
    if (!(err instanceof ApiRequestError)) throw err;
    const { review_draft: draft, exceptions } = err.payload;
    const booksReview = err.status === 422 && draft?.status === 'needs_ca_review' && 'tabs' in draft && exceptions?.length
      ? { file, draft, exceptions, periodEnd: template.books.period_end,
          entityName: template.entity_name, constitution: template.books.entity }
      : undefined;
    return { ok: false, fileName: file.name, sourceFile: file, error: err.message, payload: err.payload, booksReview };
  }
}

export async function ingestClientFile(
  file: File,
  userId: string,
  opts: CostCallback = {},
): Promise<IngestResult> {
  if (/\.json$/i.test(file.name)) return closeRawBooks(file);
  if (!/\.(xlsx?|pdf)$/i.test(file.name)) throw new Error('Unsupported file type.');
  const fd = new FormData();
  fd.set('file', file);
  fd.set('source_doc_id', file.name);
  fd.set('user_id', userId || 'local-ca');
  const resp = await fetch('/ingest', { method: 'POST', body: fd });
  const fyAssumed = resp.headers.get('X-FY-Assumed') === 'true';
  try {
    const tb = await parseApiJson<TrialBalance>(resp, opts.onCost);
    checkTrialBalance(tb);
    return { ok: true, fileName: file.name, sourceFile: file, tb, fyAssumed };
  } catch (err) {
    if (err instanceof ApiRequestError) {
      return {
        ok: false,
        fileName: file.name,
        sourceFile: file,
        error: err.message,
        payload: err.payload,
      };
    }
    throw err;
  }
}

export async function detectEntity(
  trialBalance: TrialBalance,
  entityType?: EntityType | null,
  opts: CostCallback = {},
): Promise<DetectEntityResponse> {
  const payload = entityType
    ? { trial_balance: trialBalance, entity_type: entityType }
    : { trial_balance: trialBalance };
  const resp = await fetch('/detect-entity', postJsonInit(payload));
  return parseApiJson<DetectEntityResponse>(resp, opts.onCost);
}

export async function suggestMappings(
  params: {
    ledger_context: Record<string, string>;
    entity_type: EntityType;
    user_id: string;
    source_doc_id: string;
  },
  opts: CostCallback = {},
): Promise<{ suggestions: MappingSuggestion[] }> {
  const resp = await fetch('/suggest-mappings', postJsonInit(params));
  return parseApiJson<{ suggestions: MappingSuggestion[] }>(resp, opts.onCost);
}

export interface CompilePayload {
  trial_balance: TrialBalance;
  entity_type: EntityType;
  mappings: Record<string, LedgerMapping>;
  suggestions: Array<{
    ledger_name: string;
    head: string | null;
    confidence: string;
    sub_head: string;
  }>;
  adjustments: Adjustment[];
  partners: Record<string, PartnerTerms> | null;
  mode: CompileMode;
  require_ca_approval: boolean;
}

export async function compileStatements(
  payload: CompilePayload,
  opts: CostCallback = {},
): Promise<CompiledBalanceSheet> {
  const resp = await fetch('/compile', postJsonInit(payload));
  const statement = await parseApiJson<CompiledBalanceSheet>(resp, opts.onCost);
  if (!statement?.sections?.length) throw new Error('The financial statements could not be prepared.');
  return statement;
}

export async function exportStatement(
  format: ExportFormat,
  payload: CompilePayload,
  params: {
    unit: 'rupees' | 'lakhs' | 'crores';
    layout?: LayoutType | '';
    allowDraft: boolean;
  },
  opts: CostCallback = {},
): Promise<{ blob: Blob; roundingWarnings: number }> {
  const query = new URLSearchParams({
    allow_draft: params.allowDraft ? 'true' : 'false',
    unit: params.unit,
  });
  if (params.layout) query.set('layout', params.layout);
  const resp = await fetch(`/export/${format}?${query.toString()}`, postJsonInit(payload));
  notifyCost(resp, opts.onCost);
  if (!resp.ok) {
    const data = (await resp.json().catch(() => ({}))) as ApiErrorPayload;
    throw new ApiRequestError(extractMessage(data), resp.status, data);
  }
  const roundingWarnings = Number(resp.headers.get('X-Rounding-Warning-Count') ?? '0');
  const blob = await resp.blob();
  return { blob, roundingWarnings };
}

export async function fetchAuditQueryDraft(
  exceptions: ReconciliationException[],
  userId: string,
  opts: CostCallback = {},
): Promise<AuditQueryDraft> {
  const resp = await fetch(
    '/api/books/triage',
    postJsonInit({ exceptions, user_id: userId || 'local-ca' }),
  );
  notifyCost(resp, opts.onCost);
  const data = (await resp.json().catch(() => ({}))) as {
    review_draft?: AuditQueryDraft;
    detail?: string | Array<{ msg?: string }>;
  };
  if (resp.status === 422 && data.review_draft) {
    return data.review_draft;
  }
  if (!resp.ok) {
    throw new ApiRequestError(extractMessage(data), resp.status, data);
  }
  if (!data.review_draft) {
    throw new ApiRequestError('Unexpected verification draft response.', resp.status, data);
  }
  return data.review_draft;
}

export async function applyAuditQueryDecisions(
  exceptions: ReconciliationException[],
  decisions: Record<string, AuditQueryDecision>,
  postingDate: string,
  opts: CostCallback = {},
): Promise<AuditQueryApplyResult> {
  const resp = await fetch(
    '/api/books/triage/apply',
    postJsonInit({ exceptions, decisions, posting_date: postingDate }),
  );
  return parseApiJson<AuditQueryApplyResult>(resp, opts.onCost);
}
