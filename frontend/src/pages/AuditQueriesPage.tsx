import { useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Divider } from '@astryxdesign/core/Divider';
import { FileInput } from '@astryxdesign/core/FileInput';
import { Heading } from '@astryxdesign/core/Heading';
import { Icon } from '@astryxdesign/core/Icon';
import {
  Layout,
  LayoutContent,
  LayoutFooter,
  LayoutHeader,
  LayoutPanel,
} from '@astryxdesign/core/Layout';
import { useResizable } from '@astryxdesign/core/Resizable';
import { List } from '@astryxdesign/core/List';
import { Item } from '@astryxdesign/core/Item';
import { Section } from '@astryxdesign/core/Section';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import { Tab, TabList } from '@astryxdesign/core/TabList';
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import { TextArea } from '@astryxdesign/core/TextArea';
import { TextInput } from '@astryxdesign/core/TextInput';
import { useToast } from '@astryxdesign/core/Toast';
import type { AuditQueryItem, AuditTabId } from '../api/types';
import {
  AUDIT_LEDGER_HEADS,
  AUDIT_TABS,
  auditCounterAccount,
  auditHeadSide,
  computeAuditMetrics,
  effectiveAuditDecision,
  parseUploadedExceptions,
} from '../lib/auditQueries';
import { caWording, VISIBLE_WORKFLOW_COPY } from '../lib/caWording';
import { formatIndianNumber } from '../lib/decimal';
import { useApp } from '../state/AppContext';

const INPUT_ID_PREFIX = 'audit-query-head-input-';

export function AuditQueriesPage() {
  const showToast = useToast();
  const {
    audit,
    setView,
    setAuditTab,
    setAuditPostingDate,
    setAuditRowEdit,
    setAuditBatchEdit,
    loadAuditQueries,
    applyAuditQueries,
  } = useApp();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const queryPanel = useResizable({
    defaultSize: 360,
    minSize: 280,
    maxSize: 520,
    direction: 'horizontal',
    containerRef,
  });

  const [jsonText, setJsonText] = useState('');
  const [selectedJsonFile, setSelectedJsonFile] = useState<File | File[] | null>(null);
  const [loaderError, setLoaderError] = useState('');

  const metrics = useMemo(
    () => computeAuditMetrics(audit.draft, audit.rowEdits, audit.batchEdits),
    [audit.batchEdits, audit.draft, audit.rowEdits],
  );

  const activeItems = audit.draft?.tabs?.[audit.activeTab]?.items || [];

  const handleLoadJson = async (rawText: string) => {
    setLoaderError('');
    try {
      const parsed = parseUploadedExceptions(JSON.parse(rawText));
      await loadAuditQueries(parsed);
      showToast({ body: `Loaded ${parsed.length} audit exceptions for CA review.`, type: 'info' });
    } catch (err) {
      const msg = caWording(err instanceof Error ? err.message : 'Invalid exceptions JSON.');
      setLoaderError(msg);
      showToast({ body: msg, type: 'error' });
    }
  };

  const handleFileUpload = (files: File | File[] | null) => {
    setSelectedJsonFile(files);
    const file = Array.isArray(files) ? files[0] : files;
    if (!file) return;
    void file.text().then((text) => {
      setJsonText(text);
      return handleLoadJson(text);
    });
  };

  const focusRow = (idx: number) => {
    const el = document.querySelector<HTMLInputElement>(`input[name="${INPUT_ID_PREFIX}${idx}"]`);
    if (el) {
      el.focus();
      el.select();
    }
  };

  const approveRow = (item: AuditQueryItem, head: string) => {
    const cleanHead = head.trim();
    if (!cleanHead || cleanHead === 'MANUAL_CA_REVIEW') return;
    setAuditRowEdit(item.id, {
      action: 'approve',
      head: cleanHead,
      counter_account: auditCounterAccount(item.source),
      head_side: auditHeadSide(item.amount_diff),
      purpose: `CA verified: ${item.narration}`,
    });
  };

  const handleRowKeyDown = (
    e: KeyboardEvent<HTMLInputElement>,
    item: AuditQueryItem,
    idx: number,
  ) => {
    const eff = effectiveAuditDecision(item, audit.rowEdits, audit.batchEdits);
    if (e.key === 'Enter') {
      e.preventDefault();
      const chosen =
        eff.head.trim() ||
        (item.suggested_head && item.suggested_head !== 'MANUAL_CA_REVIEW' ? item.suggested_head : '');
      if (chosen) {
        approveRow(item, chosen);
      }
      if (idx + 1 < activeItems.length) {
        focusRow(idx + 1);
      }
      return;
    }

    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (idx + 1 < activeItems.length) focusRow(idx + 1);
      return;
    }

    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (idx - 1 >= 0) focusRow(idx - 1);
      return;
    }

    if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 'a') {
      e.preventDefault();
      const head =
        eff.head.trim() ||
        (item.suggested_head && item.suggested_head !== 'MANUAL_CA_REVIEW' ? item.suggested_head : '');
      if (!head) {
        showToast({ body: 'Enter or accept a ledger head before batch-applying.', type: 'error' });
        return;
      }
      setAuditBatchEdit(item.pattern_group_key, {
        head,
        counter_account: auditCounterAccount(item.source),
        head_side: auditHeadSide(item.amount_diff),
        purpose: `CA batch verified: ${item.narration}`,
      });
      showToast({ body: `Batch-applied "${head}" across matching entries.`, type: 'info' });
      return;
    }

    if (e.altKey && e.key.toLowerCase() === 'q') {
      e.preventDefault();
      setAuditRowEdit(item.id, {
        action: 'ask_client',
        client_query_text: item.client_query_text || 'Please clarify this entry and share supporting proof.',
      });
      showToast({ body: 'Parked entry into Client Query List.', type: 'info' });
    }
  };

  const copyWhatsapp = async () => {
    if (!metrics.whatsappText) {
      showToast({ body: 'No parked client queries to copy yet.', type: 'error' });
      return;
    }
    try {
      await navigator.clipboard?.writeText(metrics.whatsappText);
    } catch {
      // Clipboard may be restricted in headless contexts; preview box remains selectable.
    }
    showToast({ body: 'Client query list copied for WhatsApp.', type: 'info' });
  };

  if (!audit.draft) {
    return (
      <Layout
        contentWidth={960}
        padding={5}
        header={
          <LayoutHeader hasDivider paddingBlockEnd={3}>
            <HStack justify="between" align="center" gap={3}>
              <HStack gap={3} align="center">
                <Button label="← Clients" variant="ghost" size="sm" onClick={() => setView('clients')} />
                <VStack gap={0.5}>
                  <Heading level={3}>{VISIBLE_WORKFLOW_COPY.queriesNav}</Heading>
                  <Text type="supporting" color="secondary">
                    Keyboard-first CA review for Bank/Cash, GST, 26AS/AIS, and MSME 43B(h) discrepancies.
                  </Text>
                </VStack>
              </HStack>
            </HStack>
          </LayoutHeader>
        }
        content={
          <LayoutContent>
            <VStack gap={4}>
              {loaderError ? <Banner status="error" title="Could not parse exceptions" description={loaderError} /> : null}
              <Card padding={4}>
                <VStack gap={4}>
                  <FileInput
                    label="Upload Reconciliation Exceptions JSON"
                    description="Supports standard exception arrays or golden audit fixture JSON files."
                    mode="dropzone"
                    accept=".json,application/json"
                    isLoading={audit.loading}
                    value={selectedJsonFile}
                    onChange={handleFileUpload}
                    placeholder="Drop exceptions JSON here, or click to select file"
                    width="100%"
                  />
                  <Divider label="or paste JSON" />
                  <TextArea
                    label="Paste exceptions JSON"
                    rows={5}
                    placeholder='[{"source": "bank", "code": "BANK_CHARGES", "amount_diff": "-59.00", "narration": "SMS Fee"}]'
                    value={jsonText}
                    onChange={(v) => setJsonText(v)}
                  />
                  <HStack justify="end">
                    <Button
                      label="Load Audit Queries"
                      variant="primary"
                      isLoading={audit.loading}
                      isDisabled={!jsonText.trim()}
                      onClick={() => void handleLoadJson(jsonText)}
                    />
                  </HStack>
                </VStack>
              </Card>
            </VStack>
          </LayoutContent>
        }
      />
    );
  }

  return (
    <Layout
      ref={containerRef}
      padding={4}
      header={
        <LayoutHeader hasDivider paddingBlockEnd={3}>
          <HStack justify="between" align="center" gap={3} wrap="wrap">
            <HStack gap={3} align="center" wrap="wrap">
              <Button label="← Clients" variant="ghost" size="sm" onClick={() => setView('clients')} />
              <VStack gap={0.5}>
                <HStack gap={2} align="center">
                  <Heading level={4}>{VISIBLE_WORKFLOW_COPY.queriesNav}</Heading>
                  <Badge
                    label={`Unresolved ₹${formatIndianNumber(metrics.totalUnresolvedInr, 2)}`}
                    variant={metrics.totalUnresolvedInr === '0.00' ? 'success' : 'warning'}
                  />
                  <Badge label={`${metrics.stagedCount} staged`} variant="neutral" />
                  <Badge label={`${metrics.parkedItems.length} parked`} variant="info" />
                </HStack>
                <Text type="supporting" color="secondary">
                  Review exceptions and confirm vouchers — nothing posts until you explicitly confirm.
                </Text>
              </VStack>
            </HStack>

            <HStack gap={3} align="end">
              <TextInput
                label="Posting Date"
                size="sm"
                value={audit.postingDate}
                onChange={(v) => setAuditPostingDate(v)}
                width={150}
              />
              <Button
                label={VISIBLE_WORKFLOW_COPY.confirmQueries}
                variant="primary"
                isLoading={audit.loading}
                isDisabled={metrics.stagedCount === 0}
                onClick={() => void applyAuditQueries()}
              />
            </HStack>
          </HStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent isScrollable>
          <VStack gap={4}>
            <TabList
              value={audit.activeTab}
              onChange={(v) => setAuditTab(v as AuditTabId)}
              hasDivider
            >
              {AUDIT_TABS.map((tab) => {
                const st = metrics.tabStats[tab.id];
                return (
                  <Tab
                    key={tab.id}
                    value={tab.id}
                    label={`${tab.label} (${st?.total ?? 0} · ₹${formatIndianNumber(st?.unresolvedInr ?? '0', 2)})`}
                  />
                );
              })}
            </TabList>

            <datalist id="auditLedgerHeadsDatalist">
              {AUDIT_LEDGER_HEADS.map((head) => (
                <option key={head} value={head} />
              ))}
            </datalist>

            <Table idKey="id" density="compact" dividers="rows" hasHover>
              <TableHeader>
                <TableRow isHeaderRow>
                  <TableHeaderCell>Evidence (Date · Narration · ₹ · Rule)</TableHeaderCell>
                  <TableHeaderCell>Classification &amp; Suggestion</TableHeaderCell>
                  <TableHeaderCell>Status</TableHeaderCell>
                </TableRow>
              </TableHeader>
              <TableBody>
                {activeItems.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={3}>
                      <Text type="body" color="secondary">
                        No exceptions under this source tab.
                      </Text>
                    </TableCell>
                  </TableRow>
                ) : (
                  activeItems.map((item, idx) => {
                    const eff = effectiveAuditDecision(item, audit.rowEdits, audit.batchEdits);
                    const dateLabel = item.metadata?.date || audit.postingDate;
                    const suggested = item.suggested_head || 'MANUAL_CA_REVIEW';
                    const hasSuggestion = suggested !== 'MANUAL_CA_REVIEW';

                    return (
                      <TableRow key={item.id}>
                        <TableCell>
                          <VStack gap={1}>
                            <HStack justify="between" gap={3}>
                              <Text type="body" weight="semibold">
                                {item.narration}
                              </Text>
                              <Text
                                type="body"
                                weight="semibold"
                                hasTabularNumbers
                                color={item.amount_diff.startsWith('-') ? 'primary' : 'accent'}
                              >
                                ₹{formatIndianNumber(item.amount_diff, 2)}
                              </Text>
                            </HStack>
                            <Text type="supporting" color="secondary" hasTabularNumbers>
                              {dateLabel} · {item.source} · {caWording(item.code)}
                            </Text>
                          </VStack>
                        </TableCell>
                        <TableCell>
                          <VStack gap={1}>
                            <TextInput
                              label={`Ledger head for ${item.narration}`}
                              isLabelHidden
                              size="sm"
                              value={eff.head}
                              placeholder={
                                hasSuggestion
                                  ? `Enter accepts "${suggested}" or type override`
                                  : 'Type ledger head or Alt+Q to ask client'
                              }
                              onChange={(val) => {
                                const trimmed = val.trim();
                                if (trimmed && AUDIT_LEDGER_HEADS.includes(trimmed)) {
                                  approveRow(item, trimmed);
                                } else {
                                  setAuditRowEdit(item.id, {
                                    action: trimmed ? 'approve' : undefined,
                                    head: trimmed || undefined,
                                    draftHead: val,
                                    counter_account: auditCounterAccount(item.source),
                                    head_side: auditHeadSide(item.amount_diff),
                                    purpose: `CA verified: ${item.narration}`,
                                  });
                                }
                              }}
                              onKeyDown={(e) => handleRowKeyDown(e, item, idx)}
                              htmlName={`${INPUT_ID_PREFIX}${idx}`}
                            />
                            <HStack gap={2} align="center" wrap="wrap">
                              <Text type="supporting" color="secondary">
                                Suggestion: {hasSuggestion ? suggested : 'Manual CA review'} ({item.confidence}) —{' '}
                                {caWording(item.rationale)}
                              </Text>
                              {hasSuggestion && eff.status === 'pending' ? (
                                <Button
                                  label="Accept"
                                  variant="ghost"
                                  size="sm"
                                  onClick={() => approveRow(item, suggested)}
                                />
                              ) : null}
                            </HStack>
                          </VStack>
                        </TableCell>
                        <TableCell>
                          <HStack gap={2} align="center">
                            <StatusDot
                              variant={
                                eff.status === 'staged'
                                  ? 'success'
                                  : eff.status === 'parked'
                                    ? 'accent'
                                    : 'warning'
                              }
                              label={eff.status}
                            />
                            <Text type="label">
                              {eff.status === 'staged'
                                ? eff.action === 'approve_batch'
                                  ? 'Batch Staged'
                                  : 'Staged'
                                : eff.status === 'parked'
                                  ? 'Parked (Query)'
                                  : 'Pending'}
                            </Text>
                          </HStack>
                        </TableCell>
                      </TableRow>
                    );
                  })
                )}
              </TableBody>
            </Table>

            {audit.postedResult ? (
              <Section>
                <Card padding={4}>
                  <VStack gap={3}>
                    <HStack justify="between" align="center">
                      <Heading level={5}>
                        Posted Vouchers ({audit.postedResult.vouchers.length}) · Drift ₹
                        {audit.postedResult.drift}
                      </Heading>
                      <Badge
                        label={`Dr ₹${formatIndianNumber(audit.postedResult.total_dr, 2)} = Cr ₹${formatIndianNumber(audit.postedResult.total_cr, 2)}`}
                        variant="success"
                      />
                    </HStack>
                    <List density="compact" hasDividers>
                      {audit.postedResult.vouchers.map((v, idx) => (
                        <Item
                          key={`${v.date}-${idx}`}
                          label={`${v.purpose} (${v.date}) · Drift ₹${v.drift}`}
                          description={v.lines
                            .map((l) => `${l.account}: Dr ₹${l.dr} / Cr ₹${l.cr}`)
                            .join(' | ')}
                        />
                      ))}
                    </List>
                    {audit.postedResult.client_queries ? (
                      <TextArea
                        label="Consolidated Client Queries"
                        isReadOnly
                        rows={4}
                        value={audit.postedResult.client_queries}
                        onChange={() => {}}
                      />
                    ) : null}
                  </VStack>
                </Card>
              </Section>
            ) : null}
          </VStack>
        </LayoutContent>
      }
      end={
        <LayoutPanel hasDivider padding={3} resizable={queryPanel.props}>
          <VStack gap={3}>
            <HStack justify="between" align="center">
              <Heading level={5}>{VISIBLE_WORKFLOW_COPY.clientQueryList}</Heading>
              <Badge label={String(metrics.parkedItems.length)} variant="info" />
            </HStack>

            {metrics.parkedItems.length === 0 ? (
              <Text type="supporting" color="secondary">
                Press Alt+Q on any focused row to park an open query for the client.
              </Text>
            ) : (
              <>
                <List density="compact" hasDividers>
                  {metrics.parkedItems.map(({ item, question }) => (
                    <Item
                      key={item.id}
                      label={`${item.narration} · ₹${formatIndianNumber(item.amount_diff, 2)}`}
                      description={question}
                    />
                  ))}
                </List>
                <TextArea
                  label="WhatsApp Message Preview"
                  isReadOnly
                  rows={6}
                  value={metrics.whatsappText}
                  onChange={() => {}}
                />
                <Button
                  label="Copy for WhatsApp"
                  variant="secondary"
                  icon={<Icon icon="copy" />}
                  onClick={() => void copyWhatsapp()}
                />
              </>
            )}
          </VStack>
        </LayoutPanel>
      }
      footer={
        <LayoutFooter hasDivider padding={2}>
          <HStack gap={4} wrap="wrap">
            <Text type="supporting" color="secondary">
              Enter: Accept suggestion &amp; next row
            </Text>
            <Text type="supporting" color="secondary">
              Type directly: Immediate override
            </Text>
            <Text type="supporting" color="secondary">
              ↑ / ↓ / Tab: Move rows
            </Text>
            <Text type="supporting" color="secondary">
              Ctrl+Shift+A: Batch apply pattern
            </Text>
            <Text type="supporting" color="secondary">
              Alt+Q: Park to Client Query List
            </Text>
          </HStack>
        </LayoutFooter>
      }
    />
  );
}
