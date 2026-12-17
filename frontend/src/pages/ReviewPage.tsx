import { useState, type ReactNode } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Button } from '@astryxdesign/core/Button';
import { Drawer, DrawerHeader } from '@astryxdesign/core/Drawer';
import { Heading } from '@astryxdesign/core/Heading';
import { Layout, LayoutContent } from '@astryxdesign/core/Layout';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { Selector } from '@astryxdesign/core/Selector';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Table, TableBody, TableCell, TableFooter, TableHeader, TableHeaderCell, TableRow } from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { compileStatements, type BooksReview } from '../api/client';
import type { LedgerMapping } from '../api/types';
import { AUDIT_LEDGER_HEADS, AUDIT_TABS, auditCounterAccount, auditHeadSide, effectiveAuditDecision } from '../lib/auditQueries';
import { absDecimalStr, computeCaReviewTotals, exactDiff, exactSumDecimals, formatIndianNumber, isZeroDecimal } from '../lib/decimal';
import { buildStatementPreview, type HeadLine, type StatementPreviewData } from '../lib/statementPreview';
import { buildCompilePayload, recomputeJobStatus, collectPendingReasons, ENTITY_LABEL, jobLedgerNames, jobSubHeads, type ClientJob } from '../lib/statements';
import { useApp, type ReviewUiState } from '../state/AppContext';

const money = (value: string) => '₹' + formatIndianNumber(absDecimalStr(value), Math.max(2, value.split('.')[1]?.length || 0));
const plainAmount = (value: string) => formatIndianNumber(absDecimalStr(value), 2);
const isCreditAmount = (value: string) => value.startsWith('-') && !isZeroDecimal(value);

const DEFAULT_REVIEW_UI: ReviewUiState = { search: '', previewOpen: false, previewTab: 'bs' };
const CUSTOM_LEDGER_OPTION = '__custom_ledger__';

const styles = stylex.create({
  amountCell: {
    textAlign: 'end',
  },
  askClientButton: {
    backgroundColor: 'var(--color-background-surface)',
    borderWidth: 'var(--border-width)',
    borderStyle: 'solid',
    borderColor: 'var(--color-border-control)',
  },
  italic: {
    fontStyle: 'italic',
  },
});

export function ReviewLayout({ name, constitution, end, pending, difference, status, children }: {
  name: string; constitution: string; end?: string; pending: number; difference?: string; status?: string; children: ReactNode;
}) {
  const year = Number(end?.slice(0, 4));
  const fields = [
    ['Entity Name', name],
    ['Constitution', constitution],
    ['Financial Year', year ? (year - 1) + '–' + String(year).slice(-2) : 'To confirm'],
    ['Trial Balance', difference == null ? 'Awaiting verification' : isZeroDecimal(difference) ? 'Tallied · Diff ₹0.00' : 'Unbalanced · Diff ' + money(difference)],
    status ? ['Status', status] : ['Pending CA Items', String(pending)],
  ];
  return (
    <Layout contentWidth={960} padding={5}>
      <LayoutContent isScrollable>
        <VStack gap={6} data-review-table="">
          <HStack justify="between" align="start" gap={4} wrap="wrap" data-review-strip="">
            {fields.map(([label, value]) => (
              <VStack gap={1} key={label}>
                <Text color="secondary" type="supporting">{label}</Text>
                <Text weight="semibold" hasTabularNumbers>{value}</Text>
              </VStack>
            ))}
          </HStack>
          {children}
        </VStack>
      </LayoutContent>
    </Layout>
  );
}

export function VerifyButton({ enabled = false, onVerify }: { enabled?: boolean; onVerify?: () => void }) {
  return (
    <Button label="Verify & Continue to Finalize →" variant={enabled ? 'primary' : 'secondary'}
      data-engagement-continue="" isDisabled={!enabled} onClick={() => enabled && onVerify?.()} />
  );
}

function statementHeadClassification(job: ClientJob) {
  const assetHeads = new Set<string>();
  const equityLiabilityHeads = new Set<string>();
  const profitHeads = new Set<string>();
  const [assets, equity, liabilities] = job.statement?.sections || [];
  assets?.children?.forEach((head) => assetHeads.add(head.name));
  equity?.children?.forEach((head) => equityLiabilityHeads.add(head.name));
  liabilities?.children?.forEach((head) => equityLiabilityHeads.add(head.name));
  job.statement?.profit_and_loss?.children?.forEach((head) => profitHeads.add(head.name));
  return {
    assetHeads,
    equityLiabilityHeads,
    profitHeads,
    headOrder: job.schemas?.[job.entityType]?.heads || [],
  };
}

function PreviewAmount({ value, bold = false, italic = false }: { value: string; bold?: boolean; italic?: boolean }) {
  return (
    <TableCell xstyle={styles.amountCell}>
      <Text weight={bold ? 'bold' : 'normal'} justify="end" display="block" hasTabularNumbers xstyle={italic ? styles.italic : undefined}>
        {formatIndianNumber(value, 2)}
      </Text>
    </TableCell>
  );
}

function PreviewHeadRows({ lines }: { lines: HeadLine[] }) {
  return lines.map((line) => (
    <TableRow key={line.head}>
      <TableCell><Text>{line.head}</Text></TableCell>
      <PreviewAmount value={line.amount} />
    </TableRow>
  ));
}

function StatementPreviewDrawer({ job, preview, ui, setUi }: {
  job: ClientJob;
  preview: StatementPreviewData;
  ui: ReviewUiState;
  setUi: (patch: Partial<ReviewUiState>) => void;
}) {
  const isCompany = job.entityType === 'company_schedule_iii';
  const headLabel = isCompany ? 'Schedule III Head' : 'Statutory Head';
  const unclassifiedLabel = preview.unclassifiedCount === 1 ? '1 ledger unclassified' : `${preview.unclassifiedCount} ledgers unclassified`;
  const bs = ui.previewTab === 'bs';
  return (
    <Drawer
      isOpen={ui.previewOpen}
      onOpenChange={(open) => setUi({ previewOpen: open })}
      label="Statement Preview"
      width={540}
    >
      <Layout
        header={
          <DrawerHeader
            title="Statement Preview"
            subtitle={'Live draft · ' + unclassifiedLabel}
            onOpenChange={(open) => setUi({ previewOpen: open })}
            hasDivider
          />
        }
        content={
          <LayoutContent isScrollable>
            <VStack gap={4} padding={4}>
              <SegmentedControl
                label="Preview statement type"
                layout="fill"
                value={ui.previewTab}
                onChange={(value) => setUi({ previewTab: value as 'bs' | 'pl' })}
              >
                <SegmentedControlItem value="bs" label="Balance Sheet" />
                <SegmentedControlItem value="pl" label="Profit & Loss" />
              </SegmentedControl>
              <Table idKey="head" dividers="rows">
                <TableHeader>
                  <TableRow isHeaderRow>
                    <TableHeaderCell>{headLabel}</TableHeaderCell>
                    <TableHeaderCell xstyle={styles.amountCell}>Amount (₹)</TableHeaderCell>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {bs ? <>
                    <TableRow>
                      <TableCell colSpan={2}><Text type="supporting" weight="semibold" color="secondary">EQUITY &amp; LIABILITIES</Text></TableCell>
                    </TableRow>
                    <PreviewHeadRows lines={preview.equityLiabilities} />
                    {preview.unclassifiedCredits && (
                      <TableRow>
                        <TableCell><Text xstyle={styles.italic}>Unclassified Credits ({preview.unclassifiedCredits.count})</Text></TableCell>
                        <PreviewAmount value={preview.unclassifiedCredits.amount} />
                      </TableRow>
                    )}
                    <TableRow>
                      <TableCell><Text weight="bold">Total Equity &amp; Liabilities</Text></TableCell>
                      <PreviewAmount value={preview.totalEquityLiabilities} bold />
                    </TableRow>
                    <TableRow>
                      <TableCell colSpan={2}><Text type="supporting" weight="semibold" color="secondary">ASSETS</Text></TableCell>
                    </TableRow>
                    <PreviewHeadRows lines={preview.assets} />
                    {preview.unclassifiedDebits && (
                      <TableRow>
                        <TableCell><Text xstyle={styles.italic}>Unclassified Debits ({preview.unclassifiedDebits.count})</Text></TableCell>
                        <PreviewAmount value={preview.unclassifiedDebits.amount} />
                      </TableRow>
                    )}
                    <TableRow>
                      <TableCell><Text weight="bold">Total Assets</Text></TableCell>
                      <PreviewAmount value={preview.totalAssets} bold />
                    </TableRow>
                  </> : <>
                    <PreviewHeadRows lines={preview.profitLoss.lines} />
                    <TableRow>
                      <TableCell><Text weight="bold">Net Profit / (Loss)</Text></TableCell>
                      <PreviewAmount value={preview.profitLoss.netProfit} bold />
                    </TableRow>
                  </>}
                </TableBody>
              </Table>
              <Text type="supporting" color="secondary">
                Totals include unclassified balances. Classify pending rows to finalize{' '}
                {isCompany ? 'Schedule III' : 'statutory'} notes.
              </Text>
            </VStack>
          </LayoutContent>
        }
      />
    </Drawer>
  );
}

export function ReviewPage({ job }: { job: ClientJob }) {
  const { compileJob, updateJob, setLeftTab, reviewUiByJob, setReviewUi } = useApp();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const ui = reviewUiByJob[job.id] || DEFAULT_REVIEW_UI;
  const setUi = (patch: Partial<ReviewUiState>) => setReviewUi(job.id, patch);
  const tb = job.tb!;
  const amounts = tb.lines.map(line => ({ debit: line.current_year_debit, credit: line.current_year_credit }));
  const totals = computeCaReviewTotals(amounts);
  const reasons = collectPendingReasons(job.statement?.pending_ca_review);
  const warnings = new Set(job.statement?.warnings?.map(w => w.ledger_name));
  const options = (job.schemas?.[job.entityType]?.heads || []).map(value => ({ value, label: value }));
  const balances = new Map<string, string[]>();
  function add(name: string, debit: string, credit: string) {
    const values = balances.get(name) ?? [];
    values.push(exactDiff(debit, credit));
    balances.set(name, values);
  }
  for (const line of tb.lines) add(line.account_name, line.current_year_debit, line.current_year_credit);
  for (const entry of job.adjustments) for (const line of entry.lines) add(line.account_name, line.debit, line.credit);
  const allRows = jobLedgerNames(job).map(name => {
    const mapping = job.mappings[name];
    const amount = exactSumDecimals(balances.get(name) ?? []);
    const warning = warnings.has(name);
    const verified = mapping?.ca_approved && mapping.head && !warning && !reasons.has(name);
    const rank = warning || !mapping?.head ? 0 : verified ? 2 : 1;
    const suggested = (job.suggestions || []).find(item => item.ledger_name === name && item.head);
    return { name, amount, mapping, warning, verified, rank, suggested };
  }).sort((a,b) => a.rank - b.rank);
  const search = ui.search.trim().toLowerCase();
  const rows = search
    ? allRows.filter(row => row.name.toLowerCase().includes(search) || (row.mapping?.head || '').toLowerCase().includes(search))
    : allRows;
  const pending = allRows.filter(row => !row.verified).length + job.assumptions.length;
  const ready = !busy && !pending && totals.balanced && !!job.statement &&
    !job.statement.pending_ca_review && !job.statement.warnings.length &&
    isZeroDecimal(job.statement.balance_difference.cy) && isZeroDecimal(job.statement.balance_difference.py);
  const suggestedUnconfirmed = allRows.filter(row =>
    !row.verified && row.mapping?.head && !row.mapping.ca_approved && row.suggested);
  const debitTotal = exactSumDecimals(allRows.map(row => isCreditAmount(row.amount) ? '0' : absDecimalStr(row.amount)));
  const creditTotal = exactSumDecimals(allRows.map(row => isCreditAmount(row.amount) ? absDecimalStr(row.amount) : '0'));
  const preview = buildStatementPreview(
    allRows.map(row => ({ name: row.name, amount: row.amount, head: row.mapping?.head || '' })),
    statementHeadClassification(job),
  );

  async function verify() {
    if (!ready) return;
    setBusy(true);
    try {
      const statement = await compileStatements(buildCompilePayload(job, 'final'));
      const checked = { ...job, statement };
      const status = recomputeJobStatus(checked);
      if (!status.canFinal) throw new Error();
      updateJob(job.id, () => ({ ...checked, ...status }));
      setLeftTab('signoff');
    } catch {
      setError('Check the ledger grouping and statement balances before finalizing.');
    } finally {
      setBusy(false);
    }
  }
  async function applyMappingPatches(patches: Record<string, Partial<LedgerMapping>>) {
    if (busy) return;
    setBusy(true);
    setError('');
    const mappings = { ...job.mappings };
    for (const [name, patch] of Object.entries(patches)) {
      mappings[name] = { ...job.mappings[name], ca_approved: false, ...patch };
    }
    try {
      await compileJob({ ...job, canFinal: false, mode: 'draft', mappings });
    } catch {
      updateJob(job.id, () => job);
      setError('Check the statutory head and balance for ' + Object.keys(patches).join(', ') + '.');
    } finally {
      setBusy(false);
    }
  }
  const change = (name: string, patch: Partial<LedgerMapping>) => applyMappingPatches({ [name]: patch });
  async function confirmAllSuggested() {
    await applyMappingPatches(Object.fromEntries(suggestedUnconfirmed.map(row => [row.name, {
      ca_approved: true,
      is_contra: row.warning || row.mapping?.is_contra,
    }])));
  }
  return (
    <ReviewLayout name={job.clientName} constitution={ENTITY_LABEL[job.entityType]} end={tb.header.financial_year_end}
      difference={totals.valid ? totals.diffStr : undefined} pending={pending}>
      <VStack gap={4}>
        <HStack justify="between" align="center" wrap="wrap" gap={2}>
          <Heading level={2}>Ledger Grouping</Heading>
          <HStack gap={2} wrap="wrap" align="center">
            {suggestedUnconfirmed.length > 0 && (
              <Button variant="secondary" size="sm" label="Confirm All Suggested" isDisabled={busy}
                onClick={() => void confirmAllSuggested()} />
            )}
            <Button variant="ghost" size="sm" label="Preview statement" onClick={() => setUi({ previewOpen: true })} />
            <Button variant="ghost" size="sm" label="Year-end adjustments" onClick={() => setLeftTab('adjustments')} />
            <Button variant="ghost" size="sm" label="Engagement details" onClick={() => setLeftTab('settings')} />
          </HStack>
        </HStack>
        {job.assumptions.length > 0 && !job.booksQueries &&
          <Text color="secondary">Confirm the constitution and financial year in Engagement details.</Text>}
        {allRows.length > 10 && (
          <HStack justify="end">
            <TextInput label="Search ledgers" isLabelHidden size="sm" width={240} startIcon="search"
              placeholder="Search ledgers" hasClear value={ui.search} isDisabled={busy}
              onChange={value => setUi({ search: value })} />
          </HStack>
        )}
        <Table idKey="name" dividers="rows">
          <TableHeader>
            <TableRow isHeaderRow>
              <TableHeaderCell>Ledger</TableHeaderCell>
              <TableHeaderCell xstyle={styles.amountCell}>Debit (₹)</TableHeaderCell>
              <TableHeaderCell xstyle={styles.amountCell}>Credit (₹)</TableHeaderCell>
              <TableHeaderCell>Statutory Head</TableHeaderCell>
              <TableHeaderCell>Status</TableHeaderCell>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map(({ name, amount, mapping, warning, verified, rank }) => {
              const subs = jobSubHeads(job, mapping?.head || '');
              const credit = isCreditAmount(amount);
              return (
                <TableRow key={name} data-pending={rank === 0 ? '' : undefined}>
                  <TableCell>
                    <VStack gap={1}>
                      <Text weight="medium">{name}</Text>
                      {rank === 0 && <Text type="supporting" color="secondary">{warning ? 'Check Dr/Cr balance' : 'Pending classification'}</Text>}
                    </VStack>
                  </TableCell>
                  <TableCell xstyle={styles.amountCell}>
                    <Text hasTabularNumbers justify="end" display="block">{credit ? '—' : plainAmount(amount)}</Text>
                  </TableCell>
                  <TableCell xstyle={styles.amountCell}>
                    <Text hasTabularNumbers justify="end" display="block">{credit ? plainAmount(amount) : '—'}</Text>
                  </TableCell>
                  <TableCell>
                    <VStack gap={1}>
                      <Selector label={'Statutory head for ' + name} isLabelHidden size="sm" width={260}
                        options={options} value={mapping?.head || undefined} placeholder="Select statutory head"
                        hasSearch isDisabled={busy} onChange={head => head && void change(name, { head, is_contra: false })} />
                      {mapping?.head && subs.length > 1 && (mapping.sub_head !== 'General' || /[Pp]artner|[Cc]ontribution/.test(mapping.head)) && <Selector label={'Sub-head for ' + name} isLabelHidden
                        size="sm" width={260} options={subs.map(value => ({ value, label: value }))}
                        value={mapping.sub_head} isDisabled={busy} onChange={value => value && void change(name, { sub_head: value })} />}
                    </VStack>
                  </TableCell>
                  <TableCell>
                    {verified ? <Text color="secondary">✓ Verified</Text>
                      : !mapping?.head ? <Text color="secondary">Unclassified</Text>
                      : <Button variant="secondary" size="sm" isDisabled={busy}
                          label={warning ? 'Confirm contra' : 'Confirm'}
                          onClick={() => void change(name, { ca_approved: true, is_contra: warning || mapping.is_contra })} />}
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
          <TableFooter>
            <TableRow>
              <TableCell><Text weight="bold">Total</Text></TableCell>
              <TableCell xstyle={styles.amountCell}>
                <Text weight="bold" hasTabularNumbers justify="end" display="block">{plainAmount(debitTotal)}</Text>
              </TableCell>
              <TableCell xstyle={styles.amountCell}>
                <Text weight="bold" hasTabularNumbers justify="end" display="block">{plainAmount(creditTotal)}</Text>
              </TableCell>
              <TableCell><Text> </Text></TableCell>
              <TableCell><Text> </Text></TableCell>
            </TableRow>
          </TableFooter>
        </Table>
      </VStack>
      <StatementPreviewDrawer job={job} preview={preview} ui={ui} setUi={setUi} />
      {job.detected?.length && <VStack gap={2}>
        <Heading level={4}>Audit Queries</Heading>
        <Text color="secondary">{job.booksQueries || 'No outstanding queries.'}</Text>
      </VStack>}
      <HStack align="center" justify="between" wrap="wrap" gap={3}>
        <Text color="secondary" type="supporting" role="status">
          {error || (pending ? 'Review the pending items before finalizing.' : 'All ledgers verified and ready to finalize.')}
        </Text>
        <VerifyButton enabled={ready} onVerify={verify} />
      </HStack>
    </ReviewLayout>
  );
}

function LedgerCombobox({ label, options, value, isDisabled, onChange }: {
  label: string;
  options: string[];
  value: string;
  isDisabled?: boolean;
  onChange: (value: string) => void;
}) {
  const [custom, setCustom] = useState(false);
  if (custom) {
    return (
      <HStack gap={1} align="center">
        <TextInput label={label} isLabelHidden size="sm" width={150} placeholder="Enter ledger"
          value={value} isDisabled={isDisabled} onChange={onChange} />
        <Button label="List" variant="ghost" size="sm" isDisabled={isDisabled} onClick={() => setCustom(false)} />
      </HStack>
    );
  }
  const selectorOptions = [
    ...options.map(option => ({ value: option, label: option })),
    ...(value && !options.includes(value) ? [{ value, label: value }] : []),
    { value: CUSTOM_LEDGER_OPTION, label: 'Custom ledger…' },
  ];
  return (
    <Selector label={label} isLabelHidden size="sm" width={170} options={selectorOptions}
      value={value || undefined} placeholder="Select ledger" hasSearch isDisabled={isDisabled}
      onChange={next => {
        if (!next) return;
        if (next === CUSTOM_LEDGER_OPTION) setCustom(true);
        else onChange(next);
      }} />
  );
}

export function BooksQueries({ review }: { review: BooksReview }) {
  const { audit, setAuditRowEdit, applyAuditQueries, jobs } = useApp();
  const rows = AUDIT_TABS.flatMap(tab => (review.draft.tabs[tab.id]?.items ?? []).map(item => ({
    item, label: tab.label, decision: effectiveAuditDecision(item, audit.rowEdits, audit.batchEdits),
  })));
  const pending = rows.filter(row => row.decision.status === 'pending').length;
  const entity = ({ company_sch3_div1: 'company_schedule_iii', npo_trust: 'npo' } as Record<string,string>)[review.constitution] || review.constitution;
  const ledgerNames = [...new Set([
    ...jobs.flatMap(job => jobLedgerNames(job)),
    ...AUDIT_LEDGER_HEADS,
    ...rows.flatMap(row => row.item.suggested_head && row.item.suggested_head !== 'MANUAL_CA_REVIEW' ? [row.item.suggested_head] : []),
  ])];
  return (
    <ReviewLayout name={review.entityName} constitution={ENTITY_LABEL[entity] || 'To confirm'} end={review.periodEnd} pending={pending}>
      <VStack gap={4}>
        <Heading level={2}>Audit Queries</Heading>
        <Text color="secondary">Check each difference against the books. Approve the entry or ask the client for clarification.</Text>
        <Table idKey="id" dividers="rows">
          <TableHeader><TableRow isHeaderRow>
            <TableHeaderCell>Source</TableHeaderCell>
            <TableHeaderCell>Particulars</TableHeaderCell>
            <TableHeaderCell xstyle={styles.amountCell}>Difference (₹)</TableHeaderCell>
            <TableHeaderCell>Ledger</TableHeaderCell>
            <TableHeaderCell>CA Decision</TableHeaderCell>
          </TableRow></TableHeader>
          <TableBody>
            {rows.map(({item, label, decision}) => {
              const head = audit.rowEdits[item.id]?.draftHead ?? (item.suggested_head === 'MANUAL_CA_REVIEW' ? '' : item.suggested_head);
              return <TableRow key={item.id}>
                <TableCell>{label}</TableCell>
                <TableCell><VStack gap={1}>
                  <Text>{item.narration}</Text>
                  <Text type="supporting" color="secondary">{item.client_query_text}</Text>
                </VStack></TableCell>
                <TableCell xstyle={styles.amountCell}>
                  <Text hasTabularNumbers justify="end" display="block">
                    {plainAmount(item.amount_diff)} {auditHeadSide(item.amount_diff) === 'dr' ? 'Dr' : 'Cr'}
                  </Text>
                </TableCell>
                <TableCell><LedgerCombobox label={'Ledger for ' + item.narration} options={ledgerNames}
                  value={decision.head || head} isDisabled={decision.status !== 'pending' || audit.loading}
                  onChange={draftHead => setAuditRowEdit(item.id, { draftHead })} /></TableCell>
                <TableCell><HStack gap={1} align="center">
                  {decision.status === 'pending' ? <>
                    <Button label="Approve" size="sm" variant="secondary" isDisabled={!head.trim() || audit.loading}
                      onClick={() => setAuditRowEdit(item.id, { action: 'approve', head: head.trim(), counter_account: auditCounterAccount(item.source),
                        head_side: auditHeadSide(item.amount_diff), purpose: 'CA verified ' + item.narration })} />
                    <Button label="Ask client" size="sm" variant="secondary" xstyle={styles.askClientButton} isDisabled={audit.loading}
                      onClick={() => setAuditRowEdit(item.id, { action: 'ask_client', client_query_text: item.client_query_text })} />
                  </> : <>
                    <Text>{decision.status === 'parked' ? 'Ask client' : 'Approved'}</Text>
                    <Button label="Edit" variant="ghost" size="sm" isDisabled={audit.loading} onClick={() => setAuditRowEdit(item.id, { draftHead: decision.head || head })} />
                  </>}
                </HStack></TableCell>
              </TableRow>;
            })}
          </TableBody>
        </Table>
      </VStack>
      <HStack justify="between" align="center" wrap="wrap" gap={3}>
        {audit.error && <Text color="secondary">{audit.error}</Text>}
        {pending ? <Text type="supporting" color="secondary">Resolve each query before grouping the ledgers.</Text> :
          <Button label="Confirm & Post Approved Vouchers" variant="secondary"
            isDisabled={audit.loading} onClick={() => void applyAuditQueries()} />}
        <VerifyButton />
      </HStack>
    </ReviewLayout>
  );
}
