import { useMemo, useRef, useState } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Heading } from '@astryxdesign/core/Heading';
import { Icon } from '@astryxdesign/core/Icon';
import {
  Layout,
  LayoutContent,
  LayoutHeader,
  LayoutPanel,
} from '@astryxdesign/core/Layout';
import { useResizable } from '@astryxdesign/core/Resizable';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { radiusVars } from '@astryxdesign/core/theme/tokens.stylex';
import { caWording, VISIBLE_WORKFLOW_COPY } from '../lib/caWording';
import { computeCaReviewTotals, formatIndianNumber } from '../lib/decimal';
import type { ClientJob } from '../lib/statements';
import { useApp } from '../state/AppContext';

const styles = stylex.create({
  pdfFrame: {
    width: '100%',
    height: '100%',
    minHeight: '72vh',
    borderWidth: '0px',
    borderRadius: radiusVars['--radius-element'],
  },
  flaggedRow: {
    backgroundColor: 'var(--color-warning-muted)',
  },
});

export function PendingVerificationPage({ job }: { job: ClientJob }) {
  const { setView, updateJob, compileFromPendingVerification } = useApp();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const pdfPanel = useResizable({
    defaultSize: 520,
    minSize: 320,
    maxSize: 820,
    direction: 'horizontal',
    containerRef,
  });
  const [page, setPage] = useState<number>(job.reviewPage || 1);

  const rows = job.reviewRows || [];
  const totals = useMemo(() => computeCaReviewTotals(rows), [rows]);
  const flaggedRows = job.reviewDraft?.flagged_rows || [];

  const editRow = (idx: number, field: 'account_name' | 'debit' | 'credit', value: string) => {
    updateJob(job.id, (prev) => {
      const nextRows = [...(prev.reviewRows || [])];
      if (!nextRows[idx]) return prev;
      nextRows[idx] = { ...nextRows[idx], [field]: value };
      return { ...prev, reviewRows: nextRows };
    });
  };

  const swapSide = (idx: number) => {
    updateJob(job.id, (prev) => {
      const nextRows = [...(prev.reviewRows || [])];
      const cur = nextRows[idx];
      if (!cur) return prev;
      nextRows[idx] = { ...cur, debit: cur.credit || '0', credit: cur.debit || '0' };
      return { ...prev, reviewRows: nextRows };
    });
  };

  const jumpToPage = (pg: number, rowIndex?: number) => {
    setPage(pg);
    if (rowIndex != null) {
      document.getElementById(`pending-row-${rowIndex}`)?.scrollIntoView({ block: 'center' });
    }
  };

  const pdfSrc = job.sourcePdfUrl ? `${job.sourcePdfUrl}#page=${page}&navpanes=0&view=FitH` : '';

  return (
    <Layout
      ref={containerRef}
      padding={4}
      header={
        <LayoutHeader hasDivider paddingBlockEnd={3}>
          <HStack justify="between" align="center" gap={3} wrap="wrap">
            <HStack gap={3} align="center">
              <Button
                label="← Clients"
                variant="ghost"
                size="sm"
                onClick={() => setView('clients')}
              />
              <VStack gap={0.5}>
                <HStack gap={2} align="center">
                  <Heading level={4}>{job.clientName}</Heading>
                  <Badge label="Pending CA Verification" variant="warning" />
                </HStack>
                <Text type="supporting" color="secondary">
                  {job.fileName} ·{' '}
                  {caWording(
                    job.reviewDraft?.plain_english_summary ||
                      'Review highlighted rows beside the source PDF so Debit equals Credit exactly.',
                  )}
                </Text>
              </VStack>
            </HStack>

            <Button
              label={VISIBLE_WORKFLOW_COPY.confirmVerification}
              variant="primary"
              isDisabled={!totals.balanced}
              onClick={() => void compileFromPendingVerification(job)}
            />
          </HStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent isScrollable>
          <VStack gap={3}>
            {!totals.valid ? (
              <Banner
                status="error"
                title="Invalid amount entered"
                description="Enter non-negative decimals on only one side (Debit or Credit) per ledger row."
              />
            ) : (
              <Banner
                status={totals.balanced ? 'success' : 'warning'}
                title={
                  totals.balanced
                    ? 'Exact Balance Verified · Difference ₹0.00'
                    : `Difference ₹${formatIndianNumber(totals.diffStr, 2)}`
                }
                description={`Total Debit ₹${formatIndianNumber(totals.drStr, 2)} · Total Credit ₹${formatIndianNumber(totals.crStr, 2)}`}
              />
            )}

            {flaggedRows.length > 0 ? (
              <HStack gap={2} wrap="wrap">
                {flaggedRows.map((f) => (
                  <Button
                    key={`${f.row_index}-${f.account_name}`}
                    label={`p.${f.page_number || 1} · ${f.account_name}${f.delta ? ` (${f.delta})` : ''}`}
                    variant="secondary"
                    size="sm"
                    onClick={() => jumpToPage(f.page_number || 1, f.row_index)}
                  />
                ))}
              </HStack>
            ) : null}

            <Table idKey="row_index" density="compact" dividers="rows">
              <TableHeader>
                <TableRow isHeaderRow>
                  <TableHeaderCell>Page</TableHeaderCell>
                  <TableHeaderCell>Account Name</TableHeaderCell>
                  <TableHeaderCell>Debit (₹)</TableHeaderCell>
                  <TableHeaderCell>Credit (₹)</TableHeaderCell>
                  <TableHeaderCell>Side</TableHeaderCell>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((r, idx) => (
                  <TableRow key={r.row_index}>
                    <TableCell>
                      <Button
                        label={`p.${r.page_number || 1}`}
                        variant="ghost"
                        size="sm"
                        onClick={() => jumpToPage(r.page_number || 1)}
                      />
                    </TableCell>
                    <TableCell>
                      <VStack
                        gap={1}
                        xstyle={r.flagged ? styles.flaggedRow : undefined}
                      >
                        <TextInput
                          label={`Account row ${idx + 1}`}
                          isLabelHidden
                          size="sm"
                          value={r.account_name}
                          onChange={(val) => editRow(idx, 'account_name', val)}
                        />
                        {r.flag_reason ? (
                          <Text type="supporting" color="secondary">
                            {caWording(r.flag_reason)}
                          </Text>
                        ) : null}
                      </VStack>
                    </TableCell>
                    <TableCell>
                      <TextInput
                        label={`Debit row ${idx + 1}`}
                        isLabelHidden
                        size="sm"
                        inputMode="decimal"
                        value={r.debit}
                        onChange={(val) => editRow(idx, 'debit', val)}
                      />
                    </TableCell>
                    <TableCell>
                      <TextInput
                        label={`Credit row ${idx + 1}`}
                        isLabelHidden
                        size="sm"
                        inputMode="decimal"
                        value={r.credit}
                        onChange={(val) => editRow(idx, 'credit', val)}
                      />
                    </TableCell>
                    <TableCell>
                      {r.needs_side_choice ? (
                        <Button
                          label="Swap Dr/Cr"
                          variant="secondary"
                          size="sm"
                          onClick={() => swapSide(idx)}
                        />
                      ) : (
                        <StatusDot
                          variant={r.flagged ? 'warning' : 'neutral'}
                          label={r.flagged ? 'Flagged for verification' : 'Verified row'}
                        />
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </VStack>
        </LayoutContent>
      }
      end={
        <LayoutPanel hasDivider padding={3} resizable={pdfPanel.props}>
          <VStack gap={3} height="100%">
            <HStack justify="between" align="center">
              <Text type="label" weight="semibold" hasTabularNumbers>
                Source PDF · Page {page}
              </Text>
              <HStack gap={2}>
                <Button
                  label="Prev"
                  variant="secondary"
                  size="sm"
                  icon={<Icon icon="chevronLeft" />}
                  isDisabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                />
                <Button
                  label="Next"
                  variant="secondary"
                  size="sm"
                  icon={<Icon icon="chevronRight" />}
                  onClick={() => setPage((p) => p + 1)}
                />
              </HStack>
            </HStack>
            {pdfSrc ? (
              <iframe
                src={pdfSrc}
                title="Source Trial Balance PDF"
                {...stylex.props(styles.pdfFrame)}
              />
            ) : (
              <Banner
                status="info"
                title="Source PDF preview unavailable"
                description="Edit the extracted ledger rows on the left to balance Debit and Credit."
              />
            )}
          </VStack>
        </LayoutPanel>
      }
    />
  );
}
