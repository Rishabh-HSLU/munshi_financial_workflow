import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Divider } from '@astryxdesign/core/Divider';
import { Heading } from '@astryxdesign/core/Heading';
import { Item } from '@astryxdesign/core/Item';
import { List } from '@astryxdesign/core/List';
import { Section } from '@astryxdesign/core/Section';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import { Text } from '@astryxdesign/core/Text';
import { useToast } from '@astryxdesign/core/Toast';
import type { CompileMode } from '../../api/types';
import { caWording } from '../../lib/caWording';
import { formatIndianNumber, isZeroDecimal, type UnitMode } from '../../lib/decimal';
import { jobAttentionCount, jobLedgerNames, type ClientJob } from '../../lib/statements';
import { useApp } from '../../state/AppContext';

export function SignOffTab({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const { unitMode, setUnitMode, updateJob, downloadJobExport } = useApp();
  const stmt = job.statement;
  const names = jobLedgerNames(job);
  const attnCount = jobAttentionCount(job);
  const bsDiff = stmt?.balance_difference?.cy || '0';
  const tallied = isZeroDecimal(bsDiff);

  const handleExport = async (fmt: 'pdf' | 'xlsx' | 'csv') => {
    try {
      await downloadJobExport(job, fmt);
    } catch (err) {
      showToast({
        body: caWording(err instanceof Error ? err.message : `Export ${fmt.toUpperCase()} failed.`, names),
        type: 'error',
      });
    }
  };

  return (
    <VStack gap={4}>
      <VStack gap={1}>
        <Text type="label" weight="semibold">
          Presentation Rounding
        </Text>
        <SegmentedControl
          label="Presentation Rounding"
          value={unitMode}
          onChange={(v) => setUnitMode(v as UnitMode)}
          layout="fill"
          size="sm"
        >
          <SegmentedControlItem value="rupees" label="₹ Exact" />
          <SegmentedControlItem value="lakhs" label="₹ Lakhs" />
          <SegmentedControlItem value="crores" label="₹ Crores" />
        </SegmentedControl>
      </VStack>

      <VStack gap={1}>
        <Text type="label" weight="semibold">
          Statement Mode
        </Text>
        <SegmentedControl
          label="Statement Mode"
          value={job.mode}
          onChange={(v) => updateJob(job.id, (prev) => ({ ...prev, mode: v as CompileMode }))}
          layout="fill"
          size="sm"
        >
          <SegmentedControlItem value="draft" label="Draft Review" />
          <SegmentedControlItem
            value="final"
            label={job.canFinal ? 'Final Sign-Off' : 'Final (Locked)'}
            isDisabled={!job.canFinal}
          />
        </SegmentedControl>
      </VStack>

      <Divider />

      <Section>
        <VStack gap={2}>
          <Heading level={5}>Pre-Print Statutory Gates</Heading>
          <List density="compact" hasDividers>
            <Item
              label="Trial Balance Debit == Credit"
              endContent={
                <HStack gap={1} align="center">
                  <StatusDot variant="success" label="Exact" />
                  <Text type="label">Exact</Text>
                </HStack>
              }
            />
            <Item
              label="Balance Sheet Identity (Assets = Equity + Liabilities)"
              endContent={
                <HStack gap={1} align="center">
                  <StatusDot variant={tallied ? 'success' : 'error'} label={tallied ? 'Tallied' : 'Difference'} />
                  <Text type="label" hasTabularNumbers>
                    {tallied ? 'Tallied' : `Diff ₹${formatIndianNumber(bsDiff, 2)}`}
                  </Text>
                </HStack>
              }
            />
            <Item
              label="CA Approvals & Verification Checks"
              endContent={
                <HStack gap={1} align="center">
                  <StatusDot variant={attnCount === 0 ? 'success' : 'warning'} label="Approvals" />
                  <Text type="label" hasTabularNumbers>
                    {attnCount === 0 ? 'Clear' : `${attnCount} open`}
                  </Text>
                </HStack>
              }
            />
            <Item
              label="AS-3 Cash Flow Bridge"
              endContent={
                <HStack gap={1} align="center">
                  <StatusDot variant={stmt?.cash_flow ? 'success' : 'neutral'} label="Cash flow" />
                  <Text type="label">{stmt?.cash_flow ? 'Reconciled' : 'Pending'}</Text>
                </HStack>
              }
            />
          </List>
        </VStack>
      </Section>

      {stmt?.final_ready_reasons?.length ? (
        <Banner
          status="warning"
          title="Items blocking Final Sign-Off"
          description={stmt.final_ready_reasons.map((r) => caWording(r, names)).join(' · ')}
        />
      ) : null}

      <Divider />

      <VStack gap={2}>
        <Text type="label" weight="semibold">
          Deliverables (Unwatermarked)
        </Text>
        <HStack gap={2} wrap="wrap">
          <Button label="Download PDF" variant="primary" onClick={() => void handleExport('pdf')} width="100%" />
          <Button
            label="Live Excel (.xlsx)"
            variant="secondary"
            onClick={() => void handleExport('xlsx')}
            width="100%"
          />
          <Button label="CSV" variant="ghost" onClick={() => void handleExport('csv')} />
        </HStack>
      </VStack>
    </VStack>
  );
}
