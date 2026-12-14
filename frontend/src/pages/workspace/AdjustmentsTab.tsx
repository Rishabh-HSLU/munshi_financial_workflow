import { useRef, useState } from 'react';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Divider } from '@astryxdesign/core/Divider';
import { Heading } from '@astryxdesign/core/Heading';
import { Item } from '@astryxdesign/core/Item';
import { List } from '@astryxdesign/core/List';
import { Section } from '@astryxdesign/core/Section';
import { Selector } from '@astryxdesign/core/Selector';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { useToast } from '@astryxdesign/core/Toast';
import type { Adjustment, AdjustmentType } from '../../api/types';
import { caWording } from '../../lib/caWording';
import { formatIndianNumber, isValidUnsignedDecimal } from '../../lib/decimal';
import { jobLedgerNames, type ClientJob } from '../../lib/statements';
import { useApp } from '../../state/AppContext';

const ADJUSTMENT_OPTIONS: Array<{ value: AdjustmentType; label: string }> = [
  { value: 'accrual_provision', label: 'Accrual or Provision' },
  { value: 'depreciation', label: 'Depreciation' },
  { value: 'deferred_tax', label: 'Deferred Tax' },
];

export function AdjustmentsTab({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const { updateJob, compileJob } = useApp();
  const seqRef = useRef(0);

  const [type, setType] = useState<AdjustmentType>('accrual_provision');
  const [drAccount, setDrAccount] = useState('');
  const [crAccount, setCrAccount] = useState('');
  const [amount, setAmount] = useState('');
  const [purpose, setPurpose] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const names = jobLedgerNames(job);

  const applyPreset = (preset: 'tax' | 'audit' | 'dep') => {
    if (preset === 'tax') {
      setType('accrual_provision');
      setDrAccount('Income Tax Expense');
      setCrAccount('Provision for Income Tax');
      setAmount('420000.00');
      setPurpose('Provision for Income Tax');
    } else if (preset === 'audit') {
      setType('accrual_provision');
      setDrAccount('Statutory Audit Fees');
      setCrAccount('Audit Fees Payable');
      setAmount('150000.00');
      setPurpose('Statutory Audit Fees Provision');
    } else {
      setType('depreciation');
      setDrAccount('Depreciation Expense');
      setCrAccount('Accumulated Depreciation');
      setAmount('250000.00');
      setPurpose('Year-end Depreciation True-Up');
    }
  };

  const cleanAmount = amount.trim().replaceAll(',', '');
  const amountValid =
    Boolean(cleanAmount) && isValidUnsignedDecimal(cleanAmount) && Number(cleanAmount) > 0;
  const canSubmit =
    Boolean(drAccount.trim()) &&
    Boolean(crAccount.trim()) &&
    drAccount.trim() !== crAccount.trim() &&
    amountValid &&
    Boolean(purpose.trim());

  const handleSubmit = async () => {
    if (!canSubmit) {
      showToast({
        body: 'Supply distinct Debit/Credit ledgers, a positive decimal amount, and a written purpose.',
        type: 'error',
      });
      return;
    }
    seqRef.current += 1;
    const entry: Adjustment = {
      adjustment_id: `year-end-${Date.now()}-${seqRef.current}`,
      adjustment_type: type,
      source: 'human',
      purpose: purpose.trim(),
      lines: [
        { account_name: drAccount.trim(), debit: cleanAmount, credit: '0' },
        { account_name: crAccount.trim(), debit: '0', credit: cleanAmount },
      ],
    };

    const nextJob: ClientJob = { ...job, adjustments: [...job.adjustments, entry] };
    updateJob(job.id, () => nextJob);
    setSubmitting(true);
    try {
      await compileJob(nextJob);
      setDrAccount('');
      setCrAccount('');
      setAmount('');
      setPurpose('');
      showToast({ body: 'Balanced year-end adjustment posted.', type: 'info' });
    } catch (err) {
      updateJob(job.id, () => job);
      showToast({
        body: caWording(err instanceof Error ? err.message : 'Adjustment failed validation.', names),
        type: 'error',
      });
    } finally {
      setSubmitting(false);
    }
  };

  const removeAdjustment = async (id: string) => {
    const nextJob: ClientJob = {
      ...job,
      adjustments: job.adjustments.filter((j) => j.adjustment_id !== id),
    };
    updateJob(job.id, () => nextJob);
    try {
      await compileJob(nextJob);
      showToast({ body: 'Removed year-end adjustment.', type: 'info' });
    } catch (err) {
      updateJob(job.id, () => job);
      showToast({
        body: caWording(err instanceof Error ? err.message : 'Could not remove adjustment.', names),
        type: 'error',
      });
    }
  };

  return (
    <VStack gap={4}>
      <HStack gap={2} wrap="wrap">
        <Button label="+ Tax Provision" variant="secondary" size="sm" onClick={() => applyPreset('tax')} />
        <Button label="+ Audit Fees" variant="secondary" size="sm" onClick={() => applyPreset('audit')} />
        <Button label="+ Depreciation" variant="secondary" size="sm" onClick={() => applyPreset('dep')} />
      </HStack>

      <Card padding={3}>
        <VStack gap={3}>
          <Selector
            label="Adjustment Type"
            size="sm"
            options={ADJUSTMENT_OPTIONS}
            value={type}
            onChange={(val) => {
              if (val) setType(val as AdjustmentType);
            }}
            width="100%"
          />

          <HStack gap={2}>
            <TextInput
              label="Debit Ledger (Dr)"
              size="sm"
              placeholder="e.g. Income Tax Expense"
              value={drAccount}
              onChange={(v) => setDrAccount(v)}
              isRequired
              width="100%"
            />
            <TextInput
              label="Credit Ledger (Cr)"
              size="sm"
              placeholder="e.g. Provision for Tax"
              value={crAccount}
              onChange={(v) => setCrAccount(v)}
              isRequired
              width="100%"
            />
          </HStack>

          <HStack gap={2}>
            <TextInput
              label="Exact Amount (₹)"
              size="sm"
              inputMode="decimal"
              placeholder="150000.00"
              value={amount}
              onChange={(v) => setAmount(v)}
              isRequired
              width="100%"
            />
            <TextInput
              label="Written Purpose"
              size="sm"
              placeholder="Audit fee accrual FY26"
              value={purpose}
              onChange={(v) => setPurpose(v)}
              isRequired
              width="100%"
            />
          </HStack>

          <Button
            label="Post Balanced Adjustment"
            variant="primary"
            isLoading={submitting}
            isDisabled={!canSubmit}
            onClick={() => void handleSubmit()}
            width="100%"
          />
        </VStack>
      </Card>

      <Divider />

      <Section>
        <VStack gap={2}>
          <Heading level={5}>Posted Adjustments ({job.adjustments.length})</Heading>
          {job.adjustments.length === 0 ? (
            <Text type="supporting" color="secondary">
              No year-end closing adjustments posted yet.
            </Text>
          ) : (
            <List density="compact" hasDividers>
              {job.adjustments.map((jv) => (
                <Item
                  key={jv.adjustment_id}
                  label={jv.purpose}
                  description={jv.lines
                    .map((l) => `${Number(l.debit) > 0 ? 'Dr' : 'Cr'} ${l.account_name}`)
                    .join(' / ')}
                  endContent={
                    <HStack gap={2} align="center">
                      <Text type="label" weight="semibold" hasTabularNumbers>
                        ₹{formatIndianNumber(jv.lines[0]?.debit || jv.lines[0]?.credit || '0', 2)}
                      </Text>
                      <Button
                        label="Remove"
                        variant="ghost"
                        size="sm"
                        onClick={() => void removeAdjustment(jv.adjustment_id)}
                      />
                    </HStack>
                  }
                />
              ))}
            </List>
          )}
        </VStack>
      </Section>
    </VStack>
  );
}
