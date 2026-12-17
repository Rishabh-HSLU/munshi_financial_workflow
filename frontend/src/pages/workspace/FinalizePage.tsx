import { useEffect, useState, type ReactNode } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Button } from '@astryxdesign/core/Button';
import { Drawer, DrawerHeader } from '@astryxdesign/core/Drawer';
import { Heading } from '@astryxdesign/core/Heading';
import { Layout, LayoutContent } from '@astryxdesign/core/Layout';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Table, TableBody, TableCell, TableHeader, TableHeaderCell, TableRow } from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import { useToast } from '@astryxdesign/core/Toast';
import type { CashFlowStatement, StatementNode } from '../../api/types';
import { caWording } from '../../lib/caWording';
import { exactSumDecimals, formatMoney, isZeroDecimal, type UnitMode } from '../../lib/decimal';
import { ENTITY_LABEL, jobLedgerNames, type ClientJob } from '../../lib/statements';
import { useApp, type RightTab } from '../../state/AppContext';
import { ReviewLayout } from '../ReviewPage';
import { SignOffTab } from './SignOffTab';

const styles = stylex.create({
  amountCell: {
    textAlign: 'end',
  },
  noteCell: {
    textAlign: 'center',
  },
  indentSub: {
    paddingInlineStart: 'var(--spacing-5)',
  },
});

type StatementTab = 'bs' | 'pl' | 'cf' | 'notes';

const CF_ROWS: ReadonlyArray<readonly [keyof CashFlowStatement, string, boolean]> = [
  ['profit_before_tax', 'Profit before tax', false],
  ['non_cash_adjustments', 'Non-cash and non-operating adjustments', false],
  ['working_capital_changes', 'Working capital changes and tax refunds', false],
  ['tax_paid', 'Income tax paid', false],
  ['operating', 'Net Cash from Operating Activities (A)', true],
  ['investing', 'Net Cash from Investing Activities (B)', true],
  ['financing', 'Net Cash from Financing Activities (C)', true],
  ['net_change', 'Net Change in Cash (A + B + C)', true],
  ['opening_cash', 'Opening Cash & Cash Equivalents', false],
  ['closing_cash', 'Closing Cash & Cash Equivalents', true],
];

const nodeAmount = (node: StatementNode) => node.amounts?.cy ?? '0';
const nodePyAmount = (node: StatementNode) => node.amounts?.py ?? null;
const nodeVisible = (node: StatementNode) =>
  !isZeroDecimal(nodeAmount(node)) || (nodePyAmount(node) != null && !isZeroDecimal(nodePyAmount(node) as string));

function leafNodes(node: StatementNode): StatementNode[] {
  if (!node.children?.length) return [node];
  return node.children.flatMap(leafNodes);
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function dateParts(iso: string | undefined): { y: number; mo: number; d: number } | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
  return match ? { y: Number(match[1]), mo: Number(match[2]), d: Number(match[3]) } : null;
}

function asAtLabel(parts: { y: number; mo: number; d: number } | null, suffix: string): string {
  return parts ? `As at ${parts.d} ${MONTHS[parts.mo - 1]} ${parts.y} (${suffix})` : `Balance date (${suffix})`;
}

function fyLabel(startYear: number | null, endYear: number | null, suffix: string): string {
  if (endYear == null) return `FY (${suffix})`;
  return `FY ${startYear ?? endYear - 1}–${String(endYear).slice(-2)} (${suffix})`;
}

function AmountCells({ node, bold = false, hasPy }: { node: StatementNode; bold?: boolean; hasPy: boolean }) {
  const { unitMode } = useApp();
  return (
    <>
      <TableCell xstyle={styles.amountCell}>
        <Text weight={bold ? 'bold' : 'normal'} justify="end" display="block" hasTabularNumbers>
          {formatMoney(nodeAmount(node), unitMode)}
        </Text>
      </TableCell>
      {hasPy && (
        <TableCell xstyle={styles.amountCell}>
          <Text color="secondary" justify="end" display="block" hasTabularNumbers>
            {formatMoney(nodePyAmount(node) ?? '', unitMode)}
          </Text>
        </TableCell>
      )}
    </>
  );
}

interface FaceView {
  expanded: ReadonlySet<string>;
  noteNumberByNode: ReadonlyMap<StatementNode, number>;
  unitMode: UnitMode;
  onToggle: (key: string) => void;
  onJumpNote: (note: number) => void;
}

function ExpandToggle({ expandKey, expanded, name, onToggle }: {
  expandKey: string; expanded: boolean; name: string; onToggle: (key: string) => void;
}) {
  return (
    <Button
      label={expanded ? `Collapse ${name}` : `Expand ${name}`}
      variant="ghost"
      size="sm"
      onClick={() => onToggle(expandKey)}
    >
      {expanded ? '⌄' : '›'}
    </Button>
  );
}

function NoteCell({ noteNumber, onJumpNote }: { noteNumber?: number; onJumpNote: (note: number) => void }) {
  return (
    <TableCell xstyle={styles.noteCell}>
      {noteNumber != null && (
        <Button label={`Note ${noteNumber}`} variant="ghost" size="sm" onClick={() => onJumpNote(noteNumber)}>
          {String(noteNumber)}
        </Button>
      )}
    </TableCell>
  );
}

function leafRows(job: ClientJob, head: StatementNode, keyPrefix: string, view: FaceView): ReactNode[] {
  const rows: ReactNode[] = [];
  for (const sub of head.children ?? []) {
    if (!nodeVisible(sub)) continue;
    const caption = sub.name && sub.name !== 'General' ? sub.name : '';
    for (const leaf of leafNodes(sub)) {
      if (!nodeVisible(leaf)) continue;
      rows.push(
        <TableRow key={`${keyPrefix}/${head.name}/${sub.name}/${leaf.name}`}>
          <TableCell>
            <VStack gap={0} xstyle={styles.indentSub}>
              <Text color="secondary">{leaf.name}</Text>
              {caption && <Text type="supporting" color="secondary">{caption}</Text>}
            </VStack>
          </TableCell>
          <NoteCell onJumpNote={view.onJumpNote} />
          <AmountCells node={leaf} hasPy={job.hasPY} />
        </TableRow>,
      );
    }
  }
  return rows;
}

function headRows(job: ClientJob, head: StatementNode, keyPrefix: string, view: FaceView): ReactNode[] {
  const expandKey = `${keyPrefix}/${head.name}`;
  const leaves = leafRows(job, head, keyPrefix, view);
  const expanded = view.expanded.has(expandKey);
  return [
    <TableRow key={expandKey}>
      <TableCell>
        <HStack gap={1} align="center">
          {leaves.length > 0
            ? <ExpandToggle expandKey={expandKey} expanded={expanded} name={head.name} onToggle={view.onToggle} />
            : <Text color="secondary"> </Text>}
          <Text weight="medium">{head.name}</Text>
        </HStack>
      </TableCell>
      <NoteCell noteNumber={view.noteNumberByNode.get(head)} onJumpNote={view.onJumpNote} />
      <AmountCells node={head} hasPy={job.hasPY} />
    </TableRow>,
    ...(expanded ? leaves : []),
  ];
}

function sectionGroupRows(job: ClientJob, label: string, heads: StatementNode[], total: string | null, totalLabel: string, totalPy: string | null | undefined, view: FaceView) {
  const visibleHeads = heads.filter(nodeVisible);
  const rows: ReactNode[] = [
    <TableRow key={`section-${label}`}>
      <TableCell colSpan={job.hasPY ? 4 : 3}>
        <Text type="supporting" weight="semibold" color="secondary">{label.toUpperCase()}</Text>
      </TableCell>
    </TableRow>,
  ];
  for (const head of visibleHeads) rows.push(...headRows(job, head, label, view));
  if (total != null) {
    rows.push(
      <TableRow key={`total-${label}`}>
        <TableCell><Text weight="bold">{totalLabel}</Text></TableCell>
        <NoteCell onJumpNote={view.onJumpNote} />
        <TableCell xstyle={styles.amountCell}>
          <Text weight="bold" justify="end" display="block" hasTabularNumbers>{formatMoney(total, view.unitMode)}</Text>
        </TableCell>
        {job.hasPY && (
          <TableCell xstyle={styles.amountCell}>
            <Text weight="bold" color="secondary" justify="end" display="block" hasTabularNumbers>
              {formatMoney(totalPy ?? '', view.unitMode)}
            </Text>
          </TableCell>
        )}
      </TableRow>,
    );
  }
  return rows;
}

interface ScheduleNote {
  name: string;
  total: StatementNode;
  rows: StatementNode[];
}

/** One note per visible statutory head, in Balance Sheet order: Equity & Liabilities, then Assets, then P&L. */
function scheduleNotes(stmt: NonNullable<ClientJob['statement']>): ScheduleNote[] {
  const notes: ScheduleNote[] = [];
  const addNote = (total: StatementNode) => {
    const rows = (total.children ?? []).flatMap(leafNodes).filter(nodeVisible);
    if (rows.length) notes.push({ name: total.name, total, rows });
  };
  const sections = stmt.sections ?? [];
  const ordered = [
    ...sections.filter((section) => section.name !== 'Assets'),
    ...sections.filter((section) => section.name === 'Assets'),
  ];
  for (const section of ordered) {
    for (const head of section.children ?? []) {
      if (nodeVisible(head)) addNote(head);
    }
  }
  for (const group of stmt.profit_and_loss?.children ?? []) {
    if (nodeVisible(group)) addNote(group);
  }
  return notes;
}

export function FinalizePage({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const { downloadJobExport, setLeftTab, rightTab, setRightTab, unitMode, setUnitMode } = useApp();
  const [signoffOpen, setSignoffOpen] = useState(false);
  const [expandedHeads, setExpandedHeads] = useState<ReadonlySet<string>>(new Set());
  const [noteTarget, setNoteTarget] = useState<number | null>(null);
  const stmt = job.statement;
  const hasCashFlow = Boolean(stmt?.cash_flow);
  const requestedTab: StatementTab =
    rightTab === 'pl' || rightTab === 'cf' || rightTab === 'notes' ? rightTab : 'bs';
  const tab: StatementTab = requestedTab === 'cf' && !hasCashFlow ? 'bs' : requestedTab;
  const diff = stmt?.balance_difference.cy;
  const tallied = diff != null && isZeroDecimal(diff);

  const notes = stmt ? scheduleNotes(stmt) : [];
  const noteNumberByNode = new Map<StatementNode, number>();
  notes.forEach((note, index) => noteNumberByNode.set(note.total, index + 1));

  const jumpToNote = (note: number) => {
    setNoteTarget(note);
    setRightTab('notes');
  };

  useEffect(() => {
    if (tab !== 'notes' || noteTarget == null) return;
    const el = document.getElementById(`finalize-note-${noteTarget}`);
    if (el) {
      el.scrollIntoView({ block: 'start' });
      setNoteTarget(null);
    }
  }, [tab, noteTarget]);

  const toggleHead = (key: string) =>
    setExpandedHeads((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  const view: FaceView = { expanded: expandedHeads, noteNumberByNode, unitMode, onToggle: toggleHead, onJumpNote: jumpToNote };

  const handleExport = async (format: 'pdf' | 'xlsx') => {
    try {
      await downloadJobExport(job, format);
    } catch (err) {
      showToast({
        body: caWording(err instanceof Error ? err.message : 'Export could not be completed.', jobLedgerNames(job)),
        type: 'error',
      });
    }
  };

  const unitSuffix = unitMode === 'lakhs' ? '₹ Lakhs' : unitMode === 'crores' ? '₹ Cr' : '₹';
  const fyEndParts = dateParts(job.tb?.header.financial_year_end);
  const fyStartParts = dateParts(job.tb?.header.financial_year_start);
  const pyEndParts = fyEndParts ? { ...fyEndParts, y: fyEndParts.y - 1 } : null;
  const cyHeader = tab === 'pl'
    ? fyLabel(fyStartParts?.y ?? null, fyEndParts?.y ?? null, unitSuffix)
    : tab === 'cf'
      ? `Amount (${unitSuffix})`
      : asAtLabel(fyEndParts, unitSuffix);
  const pyHeader = tab === 'pl'
    ? fyLabel(fyStartParts ? fyStartParts.y - 1 : null, fyEndParts ? fyEndParts.y - 1 : null, unitSuffix)
    : asAtLabel(pyEndParts, unitSuffix);

  const balanceSheetRows = () => {
    if (!stmt) return [];
    const sections = stmt.sections || [];
    const assets = sections.find((section) => section.name === 'Assets');
    const others = sections.filter((section) => section.name !== 'Assets');
    const equityLabel = others.map((section) => section.name).join(' & ') || 'Equity & Liabilities';
    const sumSections = (list: StatementNode[]) => exactSumDecimals(list.map(nodeAmount));
    return [
      ...sectionGroupRows(
        job,
        equityLabel,
        others.flatMap((section) => section.children ?? []),
        stmt.total_equity_and_liabilities?.cy ?? sumSections(others),
        'Total Equity & Liabilities',
        stmt.total_equity_and_liabilities?.py,
        view,
      ),
      ...(assets ? sectionGroupRows(
        job,
        assets.name,
        assets.children ?? [],
        stmt.total_assets?.cy ?? nodeAmount(assets),
        'Total Assets',
        stmt.total_assets?.py,
        view,
      ) : []),
    ];
  };

  const profitLossRows = () => {
    if (!stmt?.profit_and_loss) return [];
    const groups = (stmt.profit_and_loss.children ?? []).filter(nodeVisible);
    const rows: ReactNode[] = [];
    for (const group of groups) {
      rows.push(
        <TableRow key={`pl-${group.name}`}>
          <TableCell colSpan={job.hasPY ? 4 : 3}>
            <Text type="supporting" weight="semibold" color="secondary">{group.name.toUpperCase()}</Text>
          </TableCell>
        </TableRow>,
      );
      const groupNote = view.noteNumberByNode.get(group);
      let noteShown = false;
      for (const sub of group.children ?? []) {
        if (!nodeVisible(sub)) continue;
        const expandKey = `pl/${group.name}/${sub.name}`;
        const leaves = leafNodes(sub).filter(nodeVisible);
        const expanded = view.expanded.has(expandKey);
        const showNote = groupNote != null && !noteShown ? groupNote : undefined;
        if (showNote != null) noteShown = true;
        rows.push(
          <TableRow key={expandKey}>
            <TableCell>
              <HStack gap={1} align="center">
                {leaves.length > 0
                  ? <ExpandToggle expandKey={expandKey} expanded={expanded} name={sub.name} onToggle={view.onToggle} />
                  : <Text color="secondary"> </Text>}
                <Text weight="medium">{sub.name}</Text>
              </HStack>
            </TableCell>
            <NoteCell noteNumber={showNote} onJumpNote={view.onJumpNote} />
            <AmountCells node={sub} hasPy={job.hasPY} />
          </TableRow>,
        );
        if (expanded) {
          for (const leaf of leaves) {
            rows.push(
              <TableRow key={`${expandKey}/${leaf.name}`}>
                <TableCell>
                  <VStack gap={0} xstyle={styles.indentSub}>
                    <Text color="secondary">{leaf.name}</Text>
                  </VStack>
                </TableCell>
                <NoteCell onJumpNote={view.onJumpNote} />
                <AmountCells node={leaf} hasPy={job.hasPY} />
              </TableRow>,
            );
          }
        }
      }
    }
    rows.push(
      <TableRow key="pl-net-profit">
        <TableCell><Text weight="bold">Net Profit / (Loss)</Text></TableCell>
        <NoteCell onJumpNote={view.onJumpNote} />
        <TableCell xstyle={styles.amountCell}>
          <Text weight="bold" justify="end" display="block" hasTabularNumbers>
            {formatMoney(stmt.net_profit?.cy ?? '0', unitMode)}
          </Text>
        </TableCell>
        {job.hasPY && (
          <TableCell xstyle={styles.amountCell}>
            <Text weight="bold" color="secondary" justify="end" display="block" hasTabularNumbers>
              {formatMoney(stmt.net_profit?.py ?? '', unitMode)}
            </Text>
          </TableCell>
        )}
      </TableRow>,
    );
    return rows;
  };

  const cashFlowContent = () => {
    const cf = stmt?.cash_flow;
    if (!cf) {
      return <Text color="secondary">Cash flow is not available for this engagement yet.</Text>;
    }
    return (
      <VStack gap={3}>
        <Table idKey="key" dividers="rows">
          <TableHeader>
            <TableRow isHeaderRow>
              <TableHeaderCell>Particulars</TableHeaderCell>
              <TableHeaderCell xstyle={styles.amountCell}>{cyHeader}</TableHeaderCell>
            </TableRow>
          </TableHeader>
          <TableBody>
            {CF_ROWS.map(([key, label, isBold]) => (
              <TableRow key={key}>
                <TableCell>
                  <Text weight={isBold ? 'bold' : 'normal'} color={isBold ? 'primary' : 'secondary'}>{label}</Text>
                </TableCell>
                <TableCell xstyle={styles.amountCell}>
                  <Text weight={isBold ? 'bold' : 'normal'} justify="end" display="block" hasTabularNumbers>
                    {formatMoney(String(cf[key] ?? '0'), unitMode)}
                  </Text>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        <Text type="supporting" color="secondary" role="status">
          {cf.is_reconciled
            ? 'Cash flow reconciled · Opening + Net Change = Closing Cash'
            : 'Cash flow pending reconciliation'}
        </Text>
        {cf.review_reason && <Text type="supporting" color="secondary">{cf.review_reason}</Text>}
        {cf.note && <Text type="supporting" color="secondary">{cf.note}</Text>}
      </VStack>
    );
  };

  const notesContent = () => {
    if (!stmt) return <Text color="secondary">Notes populate once ledgers are mapped to statutory heads.</Text>;
    if (!notes.length) {
      return <Text color="secondary">Notes populate once ledgers are mapped to statutory heads.</Text>;
    }
    return notes.map((note, index) => (
      <VStack gap={2} key={`${note.name}-${index}`} id={`finalize-note-${index + 1}`}>
        <Heading level={5}>Note {index + 1} · {note.name}</Heading>
        <Table idKey="name" dividers="rows">
          <TableHeader>
            <TableRow isHeaderRow>
              <TableHeaderCell>Particulars</TableHeaderCell>
              <TableHeaderCell xstyle={styles.amountCell}>Amount ({unitSuffix})</TableHeaderCell>
              {job.hasPY && <TableHeaderCell xstyle={styles.amountCell}>Previous year ({unitSuffix})</TableHeaderCell>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {note.rows.map((leaf) => (
              <TableRow key={leaf.name}>
                <TableCell><Text color="secondary">{leaf.name}</Text></TableCell>
                <AmountCells node={leaf} hasPy={job.hasPY} />
              </TableRow>
            ))}
            <TableRow>
              <TableCell><Text weight="bold">Total {note.name}</Text></TableCell>
              <AmountCells node={note.total} bold hasPy={job.hasPY} />
            </TableRow>
          </TableBody>
        </Table>
      </VStack>
    ));
  };

  return (
    <ReviewLayout
      name={job.clientName}
      constitution={ENTITY_LABEL[job.entityType]}
      end={job.tb?.header.financial_year_end}
      difference={diff}
      pending={0}
      status={job.mode === 'final' ? 'Final sign-off' : 'Ready to export'}
    >
      <VStack gap={4}>
        <HStack justify="between" align="center" wrap="wrap" gap={2}>
          <Heading level={2}>Finalize &amp; Export</Heading>
          <HStack gap={2} wrap="wrap" align="center">
            <Button variant="ghost" size="sm" label="← Back to Review" onClick={() => setLeftTab('inspect')} />
            <Button variant="ghost" size="sm" label="Sign-off & validation" onClick={() => setSignoffOpen(true)} />
            <Button variant="secondary" size="sm" label="Download Excel" onClick={() => void handleExport('xlsx')} />
            <Button variant="primary" size="sm" label="Export PDF" onClick={() => void handleExport('pdf')} />
          </HStack>
        </HStack>

        <HStack justify="between" align="center" wrap="wrap" gap={2}>
          <SegmentedControl
            label="Statement"
            value={tab}
            onChange={(value) => setRightTab(value as RightTab)}
            size="sm"
          >
            <SegmentedControlItem value="bs" label="Balance Sheet" />
            <SegmentedControlItem value="pl" label="Profit & Loss" />
            {hasCashFlow && <SegmentedControlItem value="cf" label="Cash Flow" />}
            <SegmentedControlItem value="notes" label="Notes to Accounts" />
          </SegmentedControl>
          <SegmentedControl
            label="Presentation rounding"
            value={unitMode}
            onChange={(value) => setUnitMode(value as UnitMode)}
            size="sm"
          >
            <SegmentedControlItem value="rupees" label="₹ Exact" />
            <SegmentedControlItem value="lakhs" label="₹ Lakhs" />
            <SegmentedControlItem value="crores" label="₹ Cr" />
          </SegmentedControl>
        </HStack>

        {tab === 'notes' ? (
          <VStack gap={5}>{notesContent()}</VStack>
        ) : tab === 'cf' ? (
          cashFlowContent()
        ) : (
          <VStack gap={3}>
            <Table idKey="name" dividers="rows">
              <TableHeader>
                <TableRow isHeaderRow>
                  <TableHeaderCell>Particulars</TableHeaderCell>
                  <TableHeaderCell xstyle={styles.noteCell}>Note</TableHeaderCell>
                  <TableHeaderCell xstyle={styles.amountCell}>{cyHeader}</TableHeaderCell>
                  {job.hasPY && <TableHeaderCell xstyle={styles.amountCell}>{pyHeader}</TableHeaderCell>}
                </TableRow>
              </TableHeader>
              <TableBody>
                {!stmt && (
                  <TableRow>
                    <TableCell colSpan={job.hasPY ? 4 : 3}><Text color="secondary">Compiling statutory statements…</Text></TableCell>
                  </TableRow>
                )}
                {tab === 'bs' ? balanceSheetRows() : profitLossRows()}
              </TableBody>
            </Table>
            {tab === 'bs' && diff != null && (
              <Text type="supporting" color="secondary" role="status">
                {tallied
                  ? `Balance Sheet tallied · Diff ₹${formatMoney('0', unitMode)}`
                  : `Balance Sheet unbalanced · Diff ₹${formatMoney(diff, unitMode)}`}
              </Text>
            )}
            {tab === 'pl' && !(stmt?.profit_and_loss?.children ?? []).some(nodeVisible) && (
              <Text type="supporting" color="secondary">
                No revenue or expense ledgers are classified yet.
              </Text>
            )}
          </VStack>
        )}
      </VStack>

      <Drawer
        isOpen={signoffOpen}
        onOpenChange={setSignoffOpen}
        label="Sign-off and validation"
        width={480}
      >
        <Layout
          header={
            <DrawerHeader
              title="Sign-off & validation"
              subtitle={ENTITY_LABEL[job.entityType]}
              onOpenChange={setSignoffOpen}
              hasDivider
            />
          }
          content={
            <LayoutContent isScrollable>
              <VStack gap={4} padding={4}>
                <SignOffTab job={job} />
              </VStack>
            </LayoutContent>
          }
        />
      </Drawer>
    </ReviewLayout>
  );
}
