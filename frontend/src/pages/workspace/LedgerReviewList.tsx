import { useMemo, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { CheckboxInput } from '@astryxdesign/core/CheckboxInput';
import { Collapsible } from '@astryxdesign/core/Collapsible';
import { Divider } from '@astryxdesign/core/Divider';
import { Heading } from '@astryxdesign/core/Heading';
import { Item } from '@astryxdesign/core/Item';
import { List } from '@astryxdesign/core/List';
import { Section } from '@astryxdesign/core/Section';
import { Selector } from '@astryxdesign/core/Selector';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import { Text } from '@astryxdesign/core/Text';
import { TextInput } from '@astryxdesign/core/TextInput';
import { useToast } from '@astryxdesign/core/Toast';
import { caWording } from '../../lib/caWording';
import { formatIndianNumber } from '../../lib/decimal';
import {
  buildAttentionItems,
  cashFlowLedgersForKey,
  collectLeafNames,
  collectPendingReasons,
  findNodeByName,
  jobAttentionCount,
  jobLedgerNames,
  jobSubHeads,
  type AttentionItem,
  type ClientJob,
} from '../../lib/statements';
import { useApp } from '../../state/AppContext';

export function LedgerReviewList({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const {
    selectedHead,
    setSelectedHead,
    selectedCfRow,
    setSelectedCfRow,
    setLeftTab,
    updateJob,
    compileJob,
    rerunSuggestions,
  } = useApp();

  const [showAutoMatched, setShowAutoMatched] = useState(false);
  const [quickSearch, setQuickSearch] = useState('');
  const [focusedLedger, setFocusedLedger] = useState<string | null>(null);

  const stmt = job.statement;
  const names = useMemo(() => jobLedgerNames(job), [job]);
  const pendingReasons = useMemo(
    () => collectPendingReasons(stmt?.pending_ca_review),
    [stmt?.pending_ca_review],
  );
  const warningsByLedger = useMemo(() => {
    const map = new Map<string, string>();
    for (const w of stmt?.warnings || []) {
      const cleaned = caWording(w.code, names);
      const prev = map.get(w.ledger_name);
      map.set(w.ledger_name, prev ? `${prev}; ${cleaned}` : cleaned);
    }
    return map;
  }, [names, stmt?.warnings]);

  const { needsReviewLedgers, autoMatchedLedgers } = useMemo(() => {
    const review: string[] = [];
    const auto: string[] = [];
    for (const n of names) {
      const m = job.mappings[n];
      if (m?.head && m.ca_approved && !pendingReasons.has(n) && !warningsByLedger.has(n)) continue;
      const s = (job.suggestions || []).find((item) => item.ledger_name === n);
      const conf = s ? Number(s.confidence) : 0;
      const isHighConf = Boolean(m?.head) && conf >= 0.85 && !pendingReasons.has(n) && !warningsByLedger.has(n);
      if (isHighConf) auto.push(n);
      else review.push(n);
    }
    return { needsReviewLedgers: review, autoMatchedLedgers: auto };
  }, [job.mappings, job.suggestions, names, pendingReasons, warningsByLedger]);

  const attnCount = jobAttentionCount(job);
  const attentionItems = useMemo(() => buildAttentionItems(job), [job]);
  const attentionGroups = useMemo(() => {
    const grouped = new Map<AttentionItem['group'], AttentionItem[]>();
    for (const item of attentionItems) {
      const arr = grouped.get(item.group) || [];
      arr.push(item);
      grouped.set(item.group, arr);
    }
    return [...grouped.entries()];
  }, [attentionItems]);

  const heads = job.schemas?.[job.entityType]?.heads || [];
  const headOptions = useMemo(() => heads.map((h) => ({ value: h, label: h })), [heads]);

  const allRoots = stmt
    ? [...(stmt.sections || []), stmt.profit_and_loss, stmt.appropriation, stmt.pending_ca_review].filter(Boolean)
    : [];
  const selectedNode = selectedHead ? findNodeByName(allRoots, selectedHead) : null;
  const cfSelected = !selectedNode ? selectedCfRow : null;
  const drilledTitle = selectedNode ? selectedNode.name : cfSelected ? cfSelected.label : null;
  const drilledNames = selectedNode
    ? [...collectLeafNames(selectedNode)].filter((n) => names.includes(n))
    : cfSelected
      ? cashFlowLedgersForKey(stmt, names, cfSelected.key)
      : [];

  const q = quickSearch.trim().toLowerCase();
  const searchMatches = q
    ? names.filter(
        (n) => n.toLowerCase().includes(q) || (job.mappings[n]?.head || '').toLowerCase().includes(q),
      )
    : [];

  const applyMappingUpdate = async (
    ledgerName: string,
    patch: Partial<{ head: string; sub_head: string; is_contra: boolean; ca_approved: boolean }>,
    toastMsg?: string,
  ) => {
    const current = job.mappings[ledgerName] || {
      head: '',
      sub_head: 'General',
      ca_approved: false,
      is_contra: false,
    };
    const nextJob: ClientJob = {
      ...job,
      mappings: {
        ...job.mappings,
        [ledgerName]: { ...current, ...patch },
      },
    };
    updateJob(job.id, () => nextJob);
    try {
      await compileJob(nextJob);
      if (toastMsg) showToast({ body: toastMsg, type: 'info' });
    } catch (err) {
      showToast({
        body: caWording(err instanceof Error ? err.message : 'Statement compilation failed.', names),
        type: 'error',
      });
    }
  };

  const approveAllHighConf = async () => {
    const nextMappings = { ...job.mappings };
    let count = 0;
    for (const name of autoMatchedLedgers) {
      const m = nextMappings[name];
      if (m?.head && !m.ca_approved) {
        nextMappings[name] = { ...m, ca_approved: true };
        count += 1;
      }
    }
    const nextJob: ClientJob = { ...job, mappings: nextMappings };
    updateJob(job.id, () => nextJob);
    try {
      await compileJob(nextJob);
      showToast({ body: `Confirmed ${count} high-confidence ledgers.`, type: 'info' });
    } catch (err) {
      showToast({
        body: caWording(err instanceof Error ? err.message : 'Approval update failed.', names),
        type: 'error',
      });
    }
  };

  const handleAttentionFix = (item: AttentionItem) => {
    if (item.targetTab === 'settings') {
      setLeftTab('settings');
      return;
    }
    if (item.ledgerName) {
      setFocusedLedger(item.ledgerName);
      setQuickSearch(item.ledgerName);
    }
  };

  const renderLedgerCard = (name: string) => {
    const m = job.mappings[name] || {
      head: '',
      sub_head: 'General',
      ca_approved: false,
      is_contra: false,
    };
    const line = job.tb?.lines.find((l) => l.account_name === name);
    const isDr = line ? Number(line.current_year_debit) > 0 : false;
    const amt = line ? (isDr ? line.current_year_debit : line.current_year_credit) : null;
    const pyAmt =
      line && line.previous_year_debit != null
        ? Number(line.previous_year_debit) > 0
          ? line.previous_year_debit
          : line.previous_year_credit
        : null;
    const s = (job.suggestions || []).find((item) => item.ledger_name === name);
    const reason = [
      pendingReasons.get(name) ? caWording(pendingReasons.get(name)!, names) : '',
      warningsByLedger.get(name) || '',
      s?.rationale ? caWording(s.rationale, names) : '',
    ]
      .filter(Boolean)
      .join(' · ');
    const flagged = !m.head || !m.ca_approved || pendingReasons.has(name) || warningsByLedger.has(name);
    const subs = jobSubHeads(job, m.head);
    const subOptions = subs.map((sh) => ({ value: sh, label: sh }));

    return (
      <Card
        key={name}
        padding={3}
        elevation={focusedLedger === name ? 'low' : 'none'}
      >
        <VStack gap={2}>
          <HStack justify="between" align="start" gap={2}>
            <VStack gap={0.5}>
              <HStack gap={2} align="center">
                <StatusDot
                  variant={flagged ? 'warning' : 'success'}
                  label={flagged ? 'Needs review' : 'Verified'}
                />
                <Text type="body" weight="semibold">
                  {name}
                </Text>
              </HStack>
              <Text type="supporting" color="secondary">
                {line ? line.source_doc_id : 'Year-end adjustment'}
              </Text>
            </VStack>
            <VStack gap={0.5} hAlign="end">
              <Text type="body" weight="semibold" hasTabularNumbers>
                {amt != null ? `₹${formatIndianNumber(amt, 2)} ${isDr ? 'Dr' : 'Cr'}` : 'JV'}
              </Text>
              {pyAmt != null ? (
                <Text type="supporting" color="secondary" hasTabularNumbers>
                  PY ₹{formatIndianNumber(pyAmt, 2)}
                </Text>
              ) : null}
            </VStack>
          </HStack>

          <HStack gap={2} align="end">
            <Selector
              label={`Statement head for ${name}`}
              isLabelHidden
              size="sm"
              hasSearch
              placeholder="Select statement head..."
              options={headOptions}
              value={m.head || undefined}
              onChange={(val) => {
                if (val != null) {
                  void applyMappingUpdate(name, { head: val, ca_approved: false });
                }
              }}
              width="100%"
            />
            {!m.ca_approved ? (
              <Button
                label="Confirm"
                variant="primary"
                size="sm"
                isDisabled={!m.head}
                onClick={() =>
                  void applyMappingUpdate(name, { ca_approved: true }, `Confirmed "${name}".`)
                }
              />
            ) : (
              <Button
                label="Verified"
                variant="secondary"
                size="sm"
                onClick={() => void applyMappingUpdate(name, { ca_approved: false })}
              />
            )}
          </HStack>

          <HStack justify="between" align="center" gap={2}>
            <Selector
              label={`Sub-head for ${name}`}
              isLabelHidden
              size="sm"
              options={subOptions}
              value={m.sub_head}
              onChange={(val) => {
                if (val != null) {
                  void applyMappingUpdate(name, { sub_head: val, ca_approved: false });
                }
              }}
              width={180}
            />
            <CheckboxInput
              label="Contra"
              size="sm"
              value={m.is_contra}
              onChange={(checked) => void applyMappingUpdate(name, { is_contra: checked })}
            />
          </HStack>

          {reason ? (
            <Text type="supporting" color="secondary">
              {reason}
            </Text>
          ) : null}
        </VStack>
      </Card>
    );
  };

  return (
    <VStack gap={4}>
      <Banner
        status={attnCount === 0 ? 'success' : 'warning'}
        title={
          attnCount === 0
            ? 'All ledgers verified and clear for Finalization'
            : `${attnCount} item${attnCount === 1 ? '' : 's'} need your attention`
        }
        description={
          attnCount === 0
            ? 'All classifications and statutory checks passed.'
            : 'Confirm ledger classifications and provisional assumptions below.'
        }
      />

      {attentionGroups.length > 0 ? (
        <Section>
          <VStack gap={2}>
            {attentionGroups.map(([groupName, groupItems]) => (
              <Collapsible
                key={groupName}
                defaultIsOpen
                trigger={
                  <HStack gap={2} align="center">
                    <Text type="label" weight="semibold">
                      {groupName}
                    </Text>
                    <Badge label={String(groupItems.length)} variant="warning" />
                  </HStack>
                }
              >
                <List density="compact" hasDividers>
                  {groupItems.map((item) => (
                    <Item
                      key={item.id}
                      label={`What: ${item.what}`}
                      description={`Why: ${item.why}`}
                      endContent={
                        <Button
                          label="1-Click Fix"
                          variant="ghost"
                          size="sm"
                          onClick={() => handleAttentionFix(item)}
                        />
                      }
                    />
                  ))}
                </List>
              </Collapsible>
            ))}
          </VStack>
        </Section>
      ) : null}

      {drilledTitle ? (
        <Card padding={3} elevation="low">
          <VStack gap={3}>
            <HStack justify="between" align="center">
              <VStack gap={0.5}>
                <Text type="supporting" color="secondary">
                  {cfSelected ? 'Cash Flow line' : 'Selected statement line'}
                </Text>
                <Heading level={5}>{drilledTitle}</Heading>
              </VStack>
              <HStack gap={2}>
                {cfSelected ? (
                  <Button
                    label="+ Post JV"
                    variant="secondary"
                    size="sm"
                    onClick={() => setLeftTab('adjustments')}
                  />
                ) : null}
                <Button
                  label="Close"
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setSelectedHead(null);
                    setSelectedCfRow(null);
                  }}
                />
              </HStack>
            </HStack>
            {drilledNames.length > 0 ? (
              drilledNames.map(renderLedgerCard)
            ) : (
              <Text type="supporting" color="secondary">
                No individual Trial Balance ledgers mapped under this line yet.
              </Text>
            )}
          </VStack>
        </Card>
      ) : (
        <Text type="supporting" color="secondary">
          Tip: Click any line on the right-hand statement to inspect its underlying Trial Balance ledgers.
        </Text>
      )}

      <Divider />

      <Section>
        <VStack gap={3}>
          <HStack justify="between" align="center" gap={2}>
            <Heading level={5}>
              Needs Review ({needsReviewLedgers.length})
            </Heading>
            <Button
              label={job.suggesting ? 'Suggesting...' : 'Re-run Suggestions'}
              variant="secondary"
              size="sm"
              isLoading={Boolean(job.suggesting)}
              onClick={() => void rerunSuggestions(job, false)}
            />
          </HStack>

          {needsReviewLedgers.length > 0 ? (
            needsReviewLedgers.map(renderLedgerCard)
          ) : (
            <HStack gap={2} align="center">
              <StatusDot variant="success" label="All clear" />
              <Text type="body" color="secondary">
                Zero exceptions needing manual review.
              </Text>
            </HStack>
          )}
        </VStack>
      </Section>

      {autoMatchedLedgers.length > 0 ? (
        <Card padding={3}>
          <VStack gap={3}>
            <HStack justify="between" align="center" gap={2}>
              <HStack gap={2} align="center">
                <StatusDot variant="success" label="High confidence" />
                <Text type="label" weight="semibold">
                  {autoMatchedLedgers.length} high-confidence auto-matched
                </Text>
              </HStack>
              <HStack gap={2}>
                <Button
                  label={showAutoMatched ? 'Hide' : 'Inspect'}
                  variant="ghost"
                  size="sm"
                  onClick={() => setShowAutoMatched((v) => !v)}
                />
                <Button
                  label={`Approve All (${autoMatchedLedgers.length})`}
                  variant="primary"
                  size="sm"
                  onClick={() => void approveAllHighConf()}
                />
              </HStack>
            </HStack>
            {showAutoMatched ? autoMatchedLedgers.map(renderLedgerCard) : null}
          </VStack>
        </Card>
      ) : null}

      <Divider />

      <VStack gap={2}>
        <TextInput
          label="Quick ledger search"
          isLabelHidden
          startIcon="search"
          placeholder={`Search ${names.length} ledgers...`}
          value={quickSearch}
          onChange={(v) => setQuickSearch(v)}
          hasClear
          width="100%"
        />
        {q ? (
          searchMatches.length > 0 ? (
            searchMatches.map(renderLedgerCard)
          ) : (
            <Text type="supporting" color="secondary">
              No ledger matching &ldquo;{quickSearch}&rdquo;.
            </Text>
          )
        ) : null}
      </VStack>
    </VStack>
  );
}
