import { useState } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Button } from '@astryxdesign/core/Button';
import { Heading } from '@astryxdesign/core/Heading';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Table, TableBody, TableCell, TableHeader, TableHeaderCell, TableRow } from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { computeCaReviewTotals, isZeroDecimal } from '../lib/decimal';
import type { ClientJob } from '../lib/statements';
import { useApp } from '../state/AppContext';
import { ReviewLayout, VerifyButton } from './ReviewPage';

const styles = stylex.create({
  pdfFrame: { width: '100%', height: '60vh', borderWidth: 0 },
});

export function PendingVerificationPage({ job }: { job: ClientJob }) {
  const { updateJob, compileFromPendingVerification } = useApp();
  const [page, setPage] = useState<number | null>(null);
  const rows = job.reviewRows || [];
  const totals = computeCaReviewTotals(rows);
  const flagged = new Set(job.reviewDraft?.flagged_rows?.map(row => row.row_index));
  const ordered = rows.map((row, index) => ({
    row, index, check: !!(row.flagged || row.needs_side_choice || flagged.has(row.row_index)),
  })).sort((a, b) => Number(b.check) - Number(a.check));
  const complete = totals.balanced && rows.every(row => row.account_name.trim() ||
    (isZeroDecimal(row.debit) && isZeroDecimal(row.credit)));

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

  return (
    <ReviewLayout name={job.clientName} constitution="To confirm" end={job.reviewDraft?.fy_end}
      difference={totals.valid ? totals.diffStr : undefined} pending={ordered.filter(row => row.check).length || 1}>
      <VStack gap={3}>
        <Heading level={2}>Check Trial Balance entries</Heading>
        <Text color="secondary">{totals.valid ? 'Check the marked entries against the original statement.' : 'Enter a positive amount on one side of each entry.'}</Text>
        {page && job.sourcePdfUrl && <iframe title="Original Trial Balance" src={job.sourcePdfUrl + '#page=' + page} {...stylex.props(styles.pdfFrame)} />}
        <Table idKey="row_index" dividers="rows">
          <TableHeader><TableRow isHeaderRow>
            {['Ledger', 'Debit (₹)', 'Credit (₹)', 'Verification'].map(label => <TableHeaderCell key={label}>{label}</TableHeaderCell>)}
          </TableRow></TableHeader>
          <TableBody>
            {ordered.map(({ row, index, check }) => (
              <TableRow key={row.row_index} data-pending={check ? '' : undefined}>
                {(['account_name', 'debit', 'credit'] as const).map(field => (
                  <TableCell key={field}><VStack gap={1}>
                    {field === 'account_name' && check && <Text type="supporting" color="secondary">Check against original</Text>}
                    <TextInput label={({ account_name: 'Ledger', debit: 'Debit', credit: 'Credit' })[field] + ' ' + (index + 1)}
                      isLabelHidden size="sm" inputMode={field === 'account_name' ? 'text' : 'decimal'}
                      value={row[field]} onChange={value => editRow(index, field, value)} />
                  </VStack></TableCell>
                ))}
                <TableCell><HStack gap={1}>
                  {job.sourcePdfUrl && <Button label={page === row.page_number ? 'Hide page' : 'Page ' + (row.page_number || 1)}
                    variant="ghost" size="sm" onClick={() => setPage(page === (row.page_number || 1) ? null : row.page_number || 1)} />}
                  <Button variant="secondary" size="sm" label="Swap Dr/Cr" onClick={() => swapSide(index)} />
                </HStack></TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </VStack>
      <HStack justify="between" gap={3} wrap="wrap">
        <Button label="Confirm entries & group ledgers" variant="secondary" isDisabled={!complete}
          onClick={() => complete && void compileFromPendingVerification(job)} />
        <VerifyButton />
      </HStack>
    </ReviewLayout>
  );
}
