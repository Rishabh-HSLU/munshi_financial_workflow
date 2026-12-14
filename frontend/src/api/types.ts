export type EntityType =
  | 'company_schedule_iii'
  | 'llp'
  | 'partnership'
  | 'proprietorship'
  | 'npo';

export type LayoutType = 'vertical' | 'horizontal';
export type CompileMode = 'draft' | 'final';
export type ExportFormat = 'pdf' | 'xlsx' | 'csv';
export type AdjustmentType = 'accrual_provision' | 'depreciation' | 'deferred_tax';

export interface TrialBalanceHeader {
  entity_name: string;
  financial_year_start: string;
  financial_year_end: string;
}

export interface LedgerAccountLine {
  account_name: string;
  current_year_debit: string;
  current_year_credit: string;
  previous_year_debit?: string | null;
  previous_year_credit?: string | null;
  source_doc_id: string;
  timestamp: string;
}

export interface TrialBalance {
  header: TrialBalanceHeader;
  lines: LedgerAccountLine[];
}

export interface LedgerMapping {
  head: string;
  sub_head: string;
  is_contra: boolean;
  ca_approved: boolean;
}

export interface MappingSuggestion {
  ledger_name: string;
  head: string | null;
  confidence: string;
  sub_head: string;
  rationale?: string;
  requires_review?: boolean;
}

export interface PartnerTerms {
  ratio_percent: string;
  interest_on_capital?: { cy: string; py?: string | null };
  remuneration?: { cy: string; py?: string | null };
  commission?: { cy: string; py?: string | null };
  interest_on_drawings?: { cy: string; py?: string | null };
}

export interface AdjustmentLine {
  account_name: string;
  debit: string;
  credit: string;
  source_doc_id: string;
  timestamp: string;
}

export interface Adjustment {
  adjustment_id: string;
  adjustment_type: AdjustmentType;
  purpose: string;
  lines: AdjustmentLine[];
}

export interface EntitySchemaInfo {
  heads: string[];
  sub_heads: string[];
  partner_names?: string[];
}

export interface DetectEntityResponse {
  ambiguous: boolean;
  entity_type?: EntityType;
  confidence?: string;
  reason?: string;
  schemas: Record<EntityType, EntitySchemaInfo>;
}

export interface PeriodAmounts {
  cy: string;
  py?: string | null;
}

export interface StatementNode {
  name: string;
  amounts: PeriodAmounts;
  children?: StatementNode[];
  is_zero?: boolean;
  is_contra?: boolean;
  quarantine_reason?: string | null;
  source?: LedgerAccountLine | null;
}

export interface AuditWarning {
  code: string;
  ledger_name: string;
  head: string;
  period: 'CY' | 'PY';
  amount: string;
  source_doc_id: string;
}

export interface CashFlowLine {
  label: string;
  amounts: PeriodAmounts;
}

export interface CashFlowSection {
  name: string;
  lines: CashFlowLine[];
  total: PeriodAmounts;
}

export interface CashFlowStatement {
  sections: CashFlowSection[];
  net_change: PeriodAmounts;
  opening_cash: PeriodAmounts;
  closing_cash: PeriodAmounts;
  single_year_note?: string | null;
}

export interface CompiledBalanceSheet {
  entity_name: string;
  entity_type: string;
  financial_year: [string, string];
  ruleset_version: string;
  is_final_ready: boolean;
  sections: StatementNode[];
  profit_and_loss: StatementNode;
  net_profit: PeriodAmounts;
  appropriation: StatementNode | null;
  pending_ca_review: StatementNode | null;
  warnings: AuditWarning[];
  final_ready_reasons: string[];
  total_assets: PeriodAmounts;
  total_equity_and_liabilities: PeriodAmounts;
  cash_flow?: CashFlowStatement | null;
  notes?: Record<string, StatementNode[]> | StatementNode[] | null;
}

export interface ReviewDraftRow {
  row_index: number;
  page_number?: number;
  account_name: string;
  debit: string;
  credit: string;
  needs_side_choice?: boolean;
  flagged?: boolean;
  flag_reason?: string | null;
  delta?: string | null;
}

export interface ReviewDraft {
  status: 'needs_ca_review' | 'hard_integrity_block';
  entity_name?: string;
  fy_start?: string;
  fy_end?: string;
  plain_english_summary?: string;
  diff?: string | null;
  rows?: ReviewDraftRow[];
  flagged_rows?: ReviewDraftRow[];
}

export type AuditTabId = 'bank_cash' | 'gst' | 'tds_26as' | 'msme_43bh';

export interface ReconciliationException {
  source: string;
  code: string;
  amount_diff: string;
  narration: string;
  party?: string | null;
  gstin?: string | null;
  tan?: string | null;
  section?: string | null;
  invoice_no?: string | null;
  due_date?: string | null;
  statement_seq?: number | null;
}

export interface AuditQueryItem extends ReconciliationException {
  id: string;
  pattern_group_key: string;
  suggested_head: string;
  confidence: 'low' | 'medium' | 'high';
  explanation: string;
  client_query_text: string;
  counter_account?: string;
  head_side?: 'dr' | 'cr';
  auto_post_allowed: boolean;
  gateway_unavailable?: boolean;
}

export interface AuditQueryTabPayload {
  items: AuditQueryItem[];
  unresolved_inr: string;
}

export interface AuditQueryDraft {
  status: string;
  tabs: Record<AuditTabId, AuditQueryTabPayload>;
  auto_post_allowed: boolean;
  unresolved_inr: string;
}

export interface AuditQueryDecision {
  action: 'approve' | 'approve_batch' | 'ask_client';
  head?: string;
  counter_account?: string;
  head_side?: 'dr' | 'cr';
  purpose?: string;
  client_query_text?: string;
}

export interface PostedVoucherLine {
  account: string;
  dr: string;
  cr: string;
}

export interface PostedVoucher {
  date: string;
  purpose: string;
  lines: PostedVoucherLine[];
  total_dr: string;
  total_cr: string;
  drift: string;
}

export interface AuditQueryApplyResult {
  vouchers: PostedVoucher[];
  parked: string[];
  client_queries: string;
  total_dr: string;
  total_cr: string;
  drift: string;
}
