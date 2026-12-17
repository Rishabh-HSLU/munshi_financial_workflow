import { useRef } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import {
  Layout,
  LayoutContent,
  LayoutHeader,
  LayoutPanel,
} from '@astryxdesign/core/Layout';
import { useResizable } from '@astryxdesign/core/Resizable';
import { SegmentedControl, SegmentedControlItem } from '@astryxdesign/core/SegmentedControl';
import { Selector } from '@astryxdesign/core/Selector';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import { Tab, TabList } from '@astryxdesign/core/TabList';
import { Text } from '@astryxdesign/core/Text';
import { useToast } from '@astryxdesign/core/Toast';
import { caWording, VISIBLE_WORKFLOW_COPY } from '../lib/caWording';
import { formatCompactINR, type UnitMode } from '../lib/decimal';
import { ENTITY_LABEL, jobAttentionCount, jobLedgerNames } from '../lib/statements';
import { useApp, type LeftTab, type RightTab } from '../state/AppContext';
import { PendingVerificationPage } from './PendingVerificationPage';
import { AdjustmentsTab } from './workspace/AdjustmentsTab';
import { BooksQueries, ReviewPage } from './ReviewPage';
import { FinalizePage } from './workspace/FinalizePage';
import { PdfPreviewTab } from './workspace/PdfPreviewTab';
import { SettingsTab } from './workspace/SettingsTab';
import { StatementPaper } from './workspace/StatementPaper';

export function FinalizationWorkspacePage() {
  const showToast = useToast();
  const {
    jobs,
    audit,
    activeJob,
    setActiveJobId,
    setView,
    leftTab,
    setLeftTab,
    rightTab,
    setRightTab,
    unitMode,
    setUnitMode,
    setSelectedHead,
    setSelectedCfRow,
    downloadJobExport,
    refreshJobPdf,
  } = useApp();

  const containerRef = useRef<HTMLDivElement | null>(null);
  const leftPanel = useResizable({
    defaultSize: 470,
    minSize: 320,
    maxSize: 720,
    direction: 'horizontal',
    containerRef,
  });

  if (leftTab === 'books' && audit.booksReview) return <BooksQueries review={audit.booksReview} />;

  if (activeJob && activeJob.status === 'ca_review' && activeJob.reviewDraft) {
    return <PendingVerificationPage job={activeJob} />;
  }

  if (!activeJob || !activeJob.tb) {
    return (
      <Layout contentWidth={640} padding={6}>
        <LayoutContent>
          <Card padding={6}>
            <VStack gap={3} hAlign="center">
              <Text type="body" color="secondary">
                No client Trial Balance is open in the Finalization Workspace yet.
              </Text>
              <Button label="← Go to Clients" variant="primary" onClick={() => setView('clients')} />
            </VStack>
          </Card>
        </LayoutContent>
      </Layout>
    );
  }

  if (leftTab === 'inspect') return <ReviewPage key={activeJob.id} job={activeJob} />;
  if (leftTab === 'signoff') return <FinalizePage job={activeJob} />;

  const stmt = activeJob.statement;
  const attnCount = jobAttentionCount(activeJob);
  const jvCount = activeJob.adjustments.length;
  const compiledJobs = jobs.filter((j) => Boolean(j.tb));
  const clientOptions = compiledJobs.map((j) => ({ value: j.id, label: j.clientName }));

  const handleRightTabChange = (tab: string) => {
    const next = tab as RightTab;
    setRightTab(next);
    if (next === 'pdf' && !activeJob.pdfUrl) {
      void refreshJobPdf(activeJob).catch((err: Error) => {
        showToast({ body: caWording(err.message, jobLedgerNames(activeJob)), type: 'error' });
      });
    }
  };

  const handleExport = async (fmt: 'pdf' | 'xlsx') => {
    try {
      await downloadJobExport(activeJob, fmt);
    } catch (err) {
      showToast({
        body: caWording(
          err instanceof Error ? err.message : `Export ${fmt.toUpperCase()} failed.`,
          jobLedgerNames(activeJob),
        ),
        type: 'error',
      });
    }
  };

  return (
    <Layout
      ref={containerRef}
      padding={3}
      header={
        <LayoutHeader hasDivider paddingBlockEnd={3}>
          <HStack justify="between" align="center" gap={3} wrap="wrap">
            <HStack gap={3} align="center" wrap="wrap">
              <Button label="← Clients" variant="ghost" size="sm" onClick={() => setView('clients')} />
              <Selector
                label="Active Client"
                isLabelHidden
                size="sm"
                options={clientOptions}
                value={activeJob.id}
                onChange={(val) => {
                  if (val) {
                    setActiveJobId(val);
                    setSelectedHead(null);
                    setSelectedCfRow(null);
                  }
                }}
                width={220}
              />
              <Text type="supporting" color="secondary">
                {ENTITY_LABEL[activeJob.entityType] || activeJob.entityType}
              </Text>
            </HStack>

            <HStack gap={3} align="center">
              <HStack gap={1.5} align="center">
                <StatusDot variant="success" label="Debit equals Credit" />
                <Text type="label" hasTabularNumbers>
                  Dr = Cr {formatCompactINR(activeJob.sumDr)}
                </Text>
              </HStack>
              <Button label="Excel" variant="secondary" size="sm" onClick={() => void handleExport('xlsx')} />
              <Button label="Export PDF" variant="primary" size="sm" onClick={() => void handleExport('pdf')} />
            </HStack>
          </HStack>
        </LayoutHeader>
      }
      start={
        <LayoutPanel hasDivider padding={3} isScrollable resizable={leftPanel.props}>
          <VStack gap={4}>
            <TabList
              value={leftTab}
              onChange={(v) => setLeftTab(v as LeftTab)}
              size="sm"
              hasDivider
            >
              <Tab
                value="inspect"
                label="Ledger Grouping"
                endContent={attnCount > 0 ? <Badge label={String(attnCount)} variant="warning" /> : undefined}
              />
              <Tab
                value="adjustments"
                label={VISIBLE_WORKFLOW_COPY.adjustmentsTab}
                endContent={jvCount > 0 ? <Badge label={String(jvCount)} variant="neutral" /> : undefined}
              />
              <Tab value="settings" label={VISIBLE_WORKFLOW_COPY.settingsTab} />
              {activeJob.canFinal ? <Tab value="signoff" label={VISIBLE_WORKFLOW_COPY.signoffTab} /> : null}
            </TabList>

            {leftTab === 'adjustments' ? <AdjustmentsTab job={activeJob} /> : null}
            {leftTab === 'settings' ? <SettingsTab job={activeJob} /> : null}
          </VStack>
        </LayoutPanel>
      }
      content={
        <LayoutContent isScrollable padding={2}>
          <VStack gap={3}>
            <HStack justify="between" align="center" gap={3} wrap="wrap">
              <TabList value={rightTab} onChange={handleRightTabChange} size="sm">
                <Tab value="bs" label="Balance Sheet" />
                <Tab value="pl" label="Statement of P&L" />
                {stmt?.appropriation ? <Tab value="appropriation" label="P&L Appropriation" /> : null}
                <Tab value="cf" label="Cash Flow (AS-3)" />
                <Tab value="notes" label="Notes & Schedules" />
                <Tab value="pdf" label="Live PDF Preview" />
              </TabList>

              <SegmentedControl
                label="Display Unit"
                size="sm"
                value={unitMode}
                onChange={(v) => setUnitMode(v as UnitMode)}
              >
                <SegmentedControlItem value="rupees" label="₹ Exact" />
                <SegmentedControlItem value="lakhs" label="₹ Lakhs" />
                <SegmentedControlItem value="crores" label="₹ Cr" />
              </SegmentedControl>
            </HStack>

            {rightTab === 'pdf' ? (
              <PdfPreviewTab job={activeJob} />
            ) : (
              <StatementPaper job={activeJob} rightTab={rightTab} unitMode={unitMode} />
            )}
          </VStack>
        </LayoutContent>
      }
    />
  );
}
