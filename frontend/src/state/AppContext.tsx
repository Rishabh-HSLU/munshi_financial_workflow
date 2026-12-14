import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useToast } from '@astryxdesign/core/Toast';
import {
  applyAuditQueryDecisions,
  compileStatements,
  detectEntity,
  exportStatement,
  fetchAuditQueryDraft,
  ingestTrialBalanceFile,
  suggestMappings,
  type IngestResult,
} from '../api/client';
import type {
  AuditQueryApplyResult,
  AuditQueryDraft,
  AuditTabId,
  ExportFormat,
  ReconciliationException,
  ReviewDraft,
} from '../api/types';
import {
  buildAuditDecisions,
  computeAuditMetrics,
  defaultFyEndPostingDate,
  type BatchEdit,
  type RowEdit,
} from '../lib/auditQueries';
import { caWording } from '../lib/caWording';
import { exactDiff, exactSumDecimals, type UnitMode } from '../lib/decimal';
import {
  buildCompilePayload,
  ensureMappings,
  recomputeJobStatus,
  type ClientJob,
} from '../lib/statements';

export type AppView = 'clients' | 'workspace' | 'queries';
export type LeftTab = 'inspect' | 'adjustments' | 'settings' | 'signoff';
export type RightTab = 'bs' | 'pl' | 'appropriation' | 'cf' | 'notes' | 'pdf';

export interface MultiCompanyGroup {
  name: string;
  items: Array<Extract<IngestResult, { ok: true }>>;
}

export interface AuditQueriesState {
  exceptions: ReconciliationException[];
  draft: AuditQueryDraft | null;
  activeTab: AuditTabId;
  postingDate: string;
  rowEdits: Record<string, RowEdit>;
  batchEdits: Record<string, BatchEdit>;
  postedResult: AuditQueryApplyResult | null;
  loading: boolean;
  error: string;
}

interface AppContextValue {
  view: AppView;
  setView: (view: AppView) => void;
  colorMode: 'light' | 'dark';
  toggleColorMode: () => void;
  costInr: string;
  userId: string;
  jobs: ClientJob[];
  activeJobId: string | null;
  activeJob: ClientJob | null;
  setActiveJobId: (id: string | null) => void;
  openJobWorkspace: (id: string) => void;
  unitMode: UnitMode;
  setUnitMode: (u: UnitMode) => void;
  leftTab: LeftTab;
  setLeftTab: (t: LeftTab) => void;
  rightTab: RightTab;
  setRightTab: (t: RightTab) => void;
  autoRefreshPdf: boolean;
  setAutoRefreshPdf: (on: boolean) => void;
  selectedHead: string | null;
  setSelectedHead: (h: string | null) => void;
  selectedCfRow: { key: string; label: string } | null;
  setSelectedCfRow: (r: { key: string; label: string } | null) => void;
  uploading: boolean;
  integrityBlockJob: ClientJob | null;
  setIntegrityBlockJobId: (id: string | null) => void;
  conflictGroups: MultiCompanyGroup[] | null;
  resolveConflictSplit: () => Promise<void>;
  resolveConflictKeep: (index: number) => Promise<void>;
  dismissConflict: () => void;
  ingestFiles: (files: File[]) => Promise<void>;
  updateJob: (id: string, updater: (job: ClientJob) => ClientJob) => void;
  compileJob: (job: ClientJob) => Promise<void>;
  refreshJobPdf: (job: ClientJob) => Promise<void>;
  downloadJobExport: (job: ClientJob, format: ExportFormat) => Promise<void>;
  rerunSuggestions: (job: ClientJob, silent?: boolean) => Promise<void>;
  compileFromPendingVerification: (job: ClientJob) => Promise<void>;
  audit: AuditQueriesState;
  setAuditTab: (tab: AuditTabId) => void;
  setAuditPostingDate: (d: string) => void;
  setAuditRowEdit: (rowId: string, edit: RowEdit | undefined) => void;
  setAuditBatchEdit: (patternKey: string, edit: BatchEdit) => void;
  loadAuditQueries: (exceptions: ReconciliationException[]) => Promise<void>;
  applyAuditQueries: () => Promise<void>;
}

const AppContext = createContext<AppContextValue | null>(null);

function drCrPair(payload: { debit_sum?: string; credit_sum?: string } | string): [string, string] | null {
  const clean = (v: string) => v.replaceAll(',', '').replace(/[^\d.-]/g, '');
  if (typeof payload === 'object' && payload.debit_sum != null && payload.credit_sum != null) {
    return [clean(String(payload.debit_sum)), clean(String(payload.credit_sum))];
  }
  const text = typeof payload === 'string' ? payload : '';
  for (const pat of [
    /debits?\s+(-?[\d.,]+)\s*!=\s*credits?\s+(-?[\d.,]+)/i,
    /total_dr=(-?[\d.,]+)[,\s]+total_cr=(-?[\d.,]+)/i,
    /Line totals \(Dr (-?[\d.,]+), Cr (-?[\d.,]+)\)/i,
  ]) {
    const m = text.match(pat);
    if (m) return [clean(m[1]), clean(m[2])];
  }
  return null;
}

export function AppProvider({
  colorMode,
  onToggleColorMode,
  children,
}: {
  colorMode: 'light' | 'dark';
  onToggleColorMode: () => void;
  children: ReactNode;
}) {
  const showToast = useToast();
  const [view, setView] = useState<AppView>('clients');
  const [costInr, setCostInr] = useState('0.00');
  const [jobs, setJobs] = useState<ClientJob[]>([]);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [unitMode, setUnitMode] = useState<UnitMode>('rupees');
  const [leftTab, setLeftTab] = useState<LeftTab>('inspect');
  const [rightTab, setRightTab] = useState<RightTab>('bs');
  const [autoRefreshPdf, setAutoRefreshPdf] = useState(false);
  const [selectedHead, setSelectedHead] = useState<string | null>(null);
  const [selectedCfRow, setSelectedCfRow] = useState<{ key: string; label: string } | null>(null);
  const [uploading, setUploading] = useState(false);
  const [integrityBlockJobId, setIntegrityBlockJobId] = useState<string | null>(null);
  const [conflictGroups, setConflictGroups] = useState<MultiCompanyGroup[] | null>(null);
  const [audit, setAudit] = useState<AuditQueriesState>({
    exceptions: [],
    draft: null,
    activeTab: 'bank_cash',
    postingDate: defaultFyEndPostingDate(),
    rowEdits: {},
    batchEdits: {},
    postedResult: null,
    loading: false,
    error: '',
  });
  const jobsRef = useRef(jobs);
  jobsRef.current = jobs;
  const userId = 'local-ca';

  const updateJob = useCallback((id: string, updater: (job: ClientJob) => ClientJob) => {
    setJobs((prev) => prev.map((j) => (j.id === id ? updater(j) : j)));
  }, []);

  const activeJob = useMemo(
    () => jobs.find((j) => j.id === activeJobId) || null,
    [jobs, activeJobId],
  );

  const integrityBlockJob = useMemo(
    () => jobs.find((j) => j.id === integrityBlockJobId) || null,
    [jobs, integrityBlockJobId],
  );

  const refreshJobPdf = useCallback(
    async (job: ClientJob) => {
      if (!job.tb) return;
      const useFinal = job.mode === 'final' && job.canFinal;
      const payload = buildCompilePayload(job, useFinal ? 'final' : 'draft');
      const { blob } = await exportStatement(
        'pdf',
        payload,
        { unit: unitMode, layout: job.layout, allowDraft: !useFinal },
        { onCost: setCostInr },
      );
      const url = URL.createObjectURL(blob);
      updateJob(job.id, (prev) => {
        if (prev.pdfUrl) URL.revokeObjectURL(prev.pdfUrl);
        return { ...prev, pdfUrl: url, pdfStale: false };
      });
    },
    [unitMode, updateJob],
  );

  const compileJob = useCallback(
    async (job: ClientJob) => {
      if (!job.tb) return;
      const ensured = { ...job, mappings: ensureMappings(job), revision: job.revision + 1, pdfStale: true };
      updateJob(job.id, () => ensured);
      const stmt = await compileStatements(buildCompilePayload(ensured, 'draft'), { onCost: setCostInr });
      const withStmt: ClientJob = { ...ensured, statement: stmt };
      const statusNext = recomputeJobStatus(withStmt);
      const finalized: ClientJob = { ...withStmt, ...statusNext };
      updateJob(job.id, () => finalized);
      if (autoRefreshPdf) {
        await refreshJobPdf(finalized).catch((e: Error) => showToast({ body: caWording(e.message), type: 'error' }));
      }
    },
    [autoRefreshPdf, refreshJobPdf, showToast, updateJob],
  );

  const rerunSuggestions = useCallback(
    async (job: ClientJob, silent = false) => {
      if (!job.tb) return;
      updateJob(job.id, (prev) => ({ ...prev, suggesting: true }));
      try {
        const ledgerContext = Object.fromEntries(
          job.tb.lines.map((l) => [
            l.account_name,
            `CY debit ${l.current_year_debit}, credit ${l.current_year_credit}`,
          ]),
        );
        const data = await suggestMappings(
          {
            ledger_context: ledgerContext,
            entity_type: job.entityType,
            user_id: userId,
            source_doc_id: job.tb.lines[0]?.source_doc_id || job.fileName,
          },
          { onCost: setCostInr },
        );
        const suggestions = data.suggestions || [];
        const nextMappings = { ...job.mappings };
        for (const s of suggestions) {
          if (!nextMappings[s.ledger_name]?.ca_approved) {
            nextMappings[s.ledger_name] = {
              head: s.head || '',
              sub_head: s.sub_head || 'General',
              ca_approved: false,
              is_contra: false,
            };
          }
        }
        const updated: ClientJob = { ...job, suggestions, mappings: nextMappings, suggesting: false };
        await compileJob(updated);
        if (!silent) {
          showToast({ body: `Applied ${suggestions.length} classification suggestions for CA review.`, type: 'info' });
        }
      } catch (err) {
        updateJob(job.id, (prev) => ({ ...prev, suggesting: false }));
        const msg = err instanceof Error ? err.message : 'Classification suggestions failed.';
        if (silent) {
          await compileJob({ ...job, suggesting: false });
        } else {
          showToast({ body: caWording(msg), type: 'error' });
        }
      }
    },
    [compileJob, showToast, updateJob],
  );

  const launchJobFromIngest = useCallback(
    async (ingested: IngestResult) => {
      const id = `job-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      if (!ingested.ok) {
        const rawDraft = ingested.payload.review_draft;
        const draft: ReviewDraft | null =
          rawDraft && ('rows' in rawDraft || rawDraft.status === 'hard_integrity_block')
            ? (rawDraft as ReviewDraft)
            : null;
        const pair = drCrPair(ingested.payload) || drCrPair(ingested.error);
        const isCaReview =
          draft != null &&
          draft.status === 'needs_ca_review' &&
          Array.isArray(draft.rows) &&
          draft.rows.length > 0;
        const isHardBlock = draft?.status === 'hard_integrity_block';
        const sourcePdfUrl =
          ingested.sourceFile && /\.pdf$/i.test(ingested.fileName)
            ? URL.createObjectURL(ingested.sourceFile)
            : null;
        const firstFlagPage = draft?.flagged_rows?.[0]?.page_number || draft?.rows?.[0]?.page_number || 1;
        const jobObj: ClientJob = {
          id,
          clientName: draft?.entity_name || ingested.fileName.replace(/\.[^/.]+$/, ''),
          fileName: ingested.fileName,
          entityType: 'proprietorship',
          status: isCaReview ? 'ca_review' : 'blocked',
          hardIntegrityBlock: Boolean(isHardBlock),
          blockReason: caWording(draft?.plain_english_summary || ingested.error),
          blockDiff: draft?.diff != null ? String(draft.diff) : pair ? exactDiff(pair[0], pair[1]) : null,
          sourcePdfUrl,
          reviewDraft: draft,
          reviewRows: isCaReview
            ? draft!.rows!.map((r) => ({
                ...r,
                page_number: r.page_number || 1,
                account_name: r.account_name || '',
                debit: r.debit && r.debit !== '0' ? String(r.debit) : '0',
                credit: r.credit && r.credit !== '0' ? String(r.credit) : '0',
              }))
            : [],
          reviewPage: firstFlagPage,
          tb: null,
          sumDr: '0.00',
          hasPY: false,
          schemas: null,
          statement: null,
          mappings: {},
          suggestions: [],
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
        setJobs((prev) => [jobObj, ...prev]);
        if (isCaReview) {
          setActiveJobId(id);
          setView('workspace');
          showToast({
            body: 'Pending CA Verification — review highlighted rows beside the source PDF.',
            type: 'info',
          });
        } else {
          setIntegrityBlockJobId(id);
        }
        return;
      }

      const tb = ingested.tb;
      const sumDr = exactSumDecimals(tb.lines.map((l) => l.current_year_debit));
      const hasPY = tb.lines.some((l) => l.previous_year_debit != null);
      const job: ClientJob = {
        id,
        clientName: tb.header.entity_name,
        fileName: ingested.fileName,
        entityType: 'proprietorship',
        status: 'processing',
        tb,
        sumDr,
        hasPY,
        schemas: null,
        statement: null,
        mappings: {},
        suggestions: [],
        adjustments: [],
        partners: null,
        assumptions: ingested.fyAssumed ? ['FY inferred — confirm April–March dates in Settings.'] : [],
        mode: 'draft',
        layout: '',
        pdfUrl: null,
        pdfStale: true,
        canFinal: false,
        revision: 0,
      };
      setJobs((prev) => [job, ...prev]);

      try {
        const det = await detectEntity(tb, null, { onCost: setCostInr });
        const entityType = det.ambiguous || !det.entity_type ? 'proprietorship' : det.entity_type;
        const assumptions = [...job.assumptions];
        if (det.ambiguous || Number(det.confidence ?? 0) < 0.9) {
          assumptions.push('Entity type is provisional — confirm in Settings.');
        }
        const nextJob: ClientJob = {
          ...job,
          schemas: det.schemas,
          entityType,
          assumptions,
          layout: entityType === 'company_schedule_iii' || entityType === 'llp' ? 'vertical' : '',
        };
        updateJob(id, () => nextJob);
        await rerunSuggestions(nextJob, true);
        showToast({ body: `${nextJob.clientName} classified and ready for CA review.`, type: 'info' });
      } catch (err) {
        const msg = err instanceof Error ? err.message : 'Entity detection failed.';
        updateJob(id, (prev) => ({ ...prev, status: 'blocked', blockReason: caWording(msg) }));
        showToast({ body: caWording(msg), type: 'error' });
      }
    },
    [rerunSuggestions, showToast, updateJob],
  );

  const ingestFiles = useCallback(
    async (files: File[]) => {
      if (!files.length) return;
      setUploading(true);
      try {
        const results = await Promise.all(
          files.map((file) => ingestTrialBalanceFile(file, userId, { onCost: setCostInr })),
        );
        const succeeded = results.filter((r): r is Extract<IngestResult, { ok: true }> => r.ok);
        const failed = results.filter((r): r is Extract<IngestResult, { ok: false }> => !r.ok);

        for (const f of failed) {
          await launchJobFromIngest(f);
        }

        const byCompany = new Map<string, MultiCompanyGroup>();
        for (const r of succeeded) {
          const name = (r.tb.header.entity_name || 'Unknown Entity').trim();
          const key = name.toLowerCase();
          if (!byCompany.has(key)) {
            byCompany.set(key, { name, items: [] });
          }
          byCompany.get(key)!.items.push(r);
        }
        const groups = [...byCompany.values()];
        if (groups.length > 1) {
          setConflictGroups(groups);
        } else if (groups.length === 1) {
          for (const item of groups[0].items) {
            await launchJobFromIngest(item);
          }
        }
      } finally {
        setUploading(false);
      }
    },
    [launchJobFromIngest],
  );

  const resolveConflictSplit = useCallback(async () => {
    const groups = conflictGroups;
    setConflictGroups(null);
    if (!groups) return;
    for (const g of groups) {
      for (const item of g.items) {
        await launchJobFromIngest(item);
      }
    }
    showToast({ body: `Split into ${groups.length} separate client engagements.`, type: 'info' });
  }, [conflictGroups, launchJobFromIngest, showToast]);

  const resolveConflictKeep = useCallback(
    async (idx: number) => {
      const groups = conflictGroups;
      setConflictGroups(null);
      const chosen = groups?.[idx];
      if (!chosen) return;
      for (const item of chosen.items) {
        await launchJobFromIngest(item);
      }
      showToast({ body: `Loaded ${chosen.name} engagement.`, type: 'info' });
    },
    [conflictGroups, launchJobFromIngest, showToast],
  );

  const downloadJobExport = useCallback(
    async (job: ClientJob, format: ExportFormat) => {
      if (!job.tb) return;
      const useFinal = job.mode === 'final' && job.canFinal;
      const { blob } = await exportStatement(
        format,
        buildCompilePayload(job, useFinal ? 'final' : 'draft'),
        { unit: unitMode, layout: job.layout, allowDraft: !useFinal },
        { onCost: setCostInr },
      );
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      const safeName = (job.tb.header.entity_name || 'financial-statements').replace(/[^a-z0-9]+/gi, '_');
      a.href = url;
      a.download = `${safeName}.${format}`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast({ body: `Downloaded ${safeName}.${format}`, type: 'info' });
    },
    [showToast, unitMode],
  );

  const compileFromPendingVerification = useCallback(
    async (job: ClientJob) => {
      const rows = job.reviewRows || [];
      const nowIso = new Date().toISOString();
      const lines = rows
        .map((r) => ({
          account_name: r.account_name.trim(),
          current_year_debit: r.debit.trim().replaceAll(',', '') || '0',
          current_year_credit: r.credit.trim().replaceAll(',', '') || '0',
          source_doc_id: job.fileName,
          timestamp: nowIso,
        }))
        .filter(
          (l) =>
            l.account_name &&
            (l.current_year_debit !== '0' && l.current_year_debit !== '0.00' ||
              l.current_year_credit !== '0' && l.current_year_credit !== '0.00'),
        );
      if (!lines.length) {
        showToast({ body: 'At least one non-zero ledger row is required.', type: 'error' });
        return;
      }
      const today = new Date();
      const fyYear = today.getMonth() < 3 ? today.getFullYear() - 1 : today.getFullYear();
      const tb = {
        header: {
          entity_name: job.clientName || job.fileName.replace(/\.pdf$/i, ''),
          financial_year_start: job.reviewDraft?.fy_start || `${fyYear}-04-01`,
          financial_year_end: job.reviewDraft?.fy_end || `${fyYear + 1}-03-31`,
        },
        lines,
      };
      const nextJob: ClientJob = {
        ...job,
        tb,
        sumDr: exactSumDecimals(lines.map((l) => l.current_year_debit)),
        hasPY: false,
        status: 'processing',
        pdfUrl: null,
        pdfStale: true,
        revision: job.revision + 1,
      };
      updateJob(job.id, () => nextJob);
      try {
        const det = await detectEntity(tb, null, { onCost: setCostInr });
        const entityType = det.ambiguous || !det.entity_type ? 'proprietorship' : det.entity_type;
        const assumptions = det.ambiguous || Number(det.confidence ?? 0) < 0.9
          ? ['Entity type is provisional — confirm in Settings.']
          : [];
        const withSchema: ClientJob = {
          ...nextJob,
          schemas: det.schemas,
          entityType,
          assumptions,
          layout: entityType === 'company_schedule_iii' || entityType === 'llp' ? 'vertical' : '',
        };
        updateJob(job.id, () => withSchema);
        await rerunSuggestions(withSchema, true);
        showToast({ body: `${withSchema.clientName} balanced and compiled.`, type: 'info' });
      } catch (err) {
        updateJob(job.id, (prev) => ({ ...prev, status: 'ca_review', tb: null }));
        showToast({
          body: caWording(err instanceof Error ? err.message : 'Verification failed.'),
          type: 'error',
        });
      }
    },
    [rerunSuggestions, showToast, updateJob],
  );

  const loadAuditQueries = useCallback(
    async (exceptions: ReconciliationException[]) => {
      setAudit((prev) => ({ ...prev, loading: true, error: '' }));
      try {
        const draft = await fetchAuditQueryDraft(exceptions, userId, { onCost: setCostInr });
        setAudit((prev) => ({
          ...prev,
          exceptions: [...exceptions],
          draft,
          activeTab: 'bank_cash',
          rowEdits: {},
          batchEdits: {},
          postedResult: null,
          loading: false,
          error: '',
        }));
        setView('queries');
      } catch (err) {
        const msg = caWording(err instanceof Error ? err.message : 'Could not load audit queries.');
        setAudit((prev) => ({ ...prev, loading: false, error: msg }));
        showToast({ body: msg, type: 'error' });
      }
    },
    [showToast],
  );

  const applyAuditQueries = useCallback(async () => {
    const metrics = computeAuditMetrics(audit.draft, audit.rowEdits, audit.batchEdits);
    if (metrics.stagedCount === 0) {
      showToast({ body: 'Confirm at least one entry or park a client query first.', type: 'error' });
      return;
    }
    setAudit((prev) => ({ ...prev, loading: true, error: '' }));
    try {
      const decisions = buildAuditDecisions(audit.rowEdits, audit.batchEdits);
      const postedResult = await applyAuditQueryDecisions(
        audit.exceptions,
        decisions,
        audit.postingDate,
        { onCost: setCostInr },
      );
      setAudit((prev) => ({ ...prev, postedResult, loading: false }));
      showToast({
        body: `Posted ${postedResult.vouchers.length} balanced voucher(s) (Drift ₹${postedResult.drift}).`,
        type: 'info',
      });
    } catch (err) {
      const msg = caWording(err instanceof Error ? err.message : 'Could not post vouchers.');
      setAudit((prev) => ({ ...prev, loading: false, error: msg }));
      showToast({ body: msg, type: 'error' });
    }
  }, [audit, showToast]);

  const openJobWorkspace = useCallback((id: string) => {
    setActiveJobId(id);
    setView('workspace');
    setLeftTab('inspect');
    setRightTab('bs');
    setSelectedHead(null);
    setSelectedCfRow(null);
  }, []);

  const value: AppContextValue = {
    view,
    setView,
    colorMode,
    toggleColorMode: onToggleColorMode,
    costInr,
    userId,
    jobs,
    activeJobId,
    activeJob,
    setActiveJobId,
    openJobWorkspace,
    unitMode,
    setUnitMode,
    leftTab,
    setLeftTab,
    rightTab,
    setRightTab,
    autoRefreshPdf,
    setAutoRefreshPdf,
    selectedHead,
    setSelectedHead,
    selectedCfRow,
    setSelectedCfRow,
    uploading,
    integrityBlockJob,
    setIntegrityBlockJobId,
    conflictGroups,
    resolveConflictSplit,
    resolveConflictKeep,
    dismissConflict: () => setConflictGroups(null),
    ingestFiles,
    updateJob,
    compileJob,
    refreshJobPdf,
    downloadJobExport,
    rerunSuggestions,
    compileFromPendingVerification,
    audit,
    setAuditTab: (tab) => setAudit((prev) => ({ ...prev, activeTab: tab })),
    setAuditPostingDate: (postingDate) => setAudit((prev) => ({ ...prev, postingDate })),
    setAuditRowEdit: (rowId, edit) =>
      setAudit((prev) => {
        const next = { ...prev.rowEdits };
        if (edit === undefined) delete next[rowId];
        else next[rowId] = edit;
        return { ...prev, rowEdits: next };
      }),
    setAuditBatchEdit: (patternKey, edit) =>
      setAudit((prev) => ({
        ...prev,
        batchEdits: { ...prev.batchEdits, [patternKey]: edit },
      })),
    loadAuditQueries,
    applyAuditQueries,
  };

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used inside AppProvider');
  return ctx;
}
