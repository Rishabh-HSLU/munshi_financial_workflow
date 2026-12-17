import type { ReactNode } from 'react';
import { AppShell } from '@astryxdesign/core/AppShell';
import { Badge } from '@astryxdesign/core/Badge';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Dialog, DialogHeader } from '@astryxdesign/core/Dialog';
import { Icon } from '@astryxdesign/core/Icon';
import { SideNav, SideNavHeading, SideNavItem, SideNavSection } from '@astryxdesign/core/SideNav';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Switch } from '@astryxdesign/core/Switch';
import { Text } from '@astryxdesign/core/Text';
import { TopNav } from '@astryxdesign/core/TopNav';
import { computeAuditMetrics } from '../lib/auditQueries';
import { VISIBLE_WORKFLOW_COPY } from '../lib/caWording';
import { formatIndianNumber } from '../lib/decimal';
import { ENTITY_LABEL, jobAttentionCount } from '../lib/statements';
import { useApp } from '../state/AppContext';

export function AppFrame({ children }: { children: ReactNode }) {
  const {
    view,
    setView,
    colorMode,
    toggleColorMode,
    costInr,
    jobs,
    activeJob,
    integrityBlockJob,
    setIntegrityBlockJobId,
    conflictGroups,
    resolveConflictSplit,
    resolveConflictKeep,
    dismissConflict,
    audit,
  } = useApp();

  const activeAttention = activeJob ? jobAttentionCount(activeJob) : 0;
  const auditMetrics = computeAuditMetrics(audit.draft, audit.rowEdits, audit.batchEdits);
  const unresolvedAuditCount = audit.draft
    ? Object.values(auditMetrics.tabStats).reduce((acc, s) => acc + s.pending, 0)
    : 0;

  return (
    <AppShell
      height="fill"
      variant="elevated"
      sideNav={
        <SideNav
          collapsible={{ buttonLabel: 'Toggle sidebar' }}
          header={
            <SideNavHeading
              heading="Munshi"
              subheading="CA Practice & Finalization"
            />
          }
          footer={
            <VStack gap={2} padding={2}>
              <Text type="supporting" color="secondary">
                {jobs.length} client{jobs.length === 1 ? '' : 's'} in session
              </Text>
            </VStack>
          }
        >
          <SideNavSection title="Practice Workflow">
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.clientsNav}
              icon={<Icon icon="viewColumns" />}
              isSelected={view === 'clients'}
              endContent={jobs.length > 0 ? <Badge label={String(jobs.length)} variant="neutral" /> : undefined}
              onClick={() => setView('clients')}
            />
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.workspaceNav}
              icon={<Icon icon="check" />}
              isSelected={view === 'workspace'}
              endContent={
                activeAttention > 0 ? <Badge label={String(activeAttention)} variant="warning" /> : undefined
              }
              onClick={() => setView('workspace')}
            />
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.queriesNav}
              icon={<Icon icon="info" />}
              isSelected={view === 'queries'}
              endContent={
                unresolvedAuditCount > 0 ? (
                  <Badge label={String(unresolvedAuditCount)} variant="info" />
                ) : undefined
              }
              onClick={() => setView('queries')}
            />
          </SideNavSection>
        </SideNav>
      }
      topNav={
        <TopNav
          label="Engagement context"
          startContent={
            activeJob ? (
              <HStack gap={2} align="center">
                <Text type="label" weight="semibold">
                  {activeJob.clientName}
                </Text>
                <Text type="supporting" color="secondary">
                  {ENTITY_LABEL[activeJob.entityType] || activeJob.entityType}
                </Text>
                {activeJob.tb ? (
                  <Text type="supporting" color="secondary" hasTabularNumbers>
                    FY {activeJob.tb.header.financial_year_start} to {activeJob.tb.header.financial_year_end}
                  </Text>
                ) : null}
              </HStack>
            ) : (
              <Text type="supporting" color="secondary">
                Select or upload a client Trial Balance to begin statutory finalization
              </Text>
            )
          }
          endContent={
            <HStack gap={4} align="center">
              <Text type="label" color="secondary" hasTabularNumbers>
                AI Spend ₹{formatIndianNumber(costInr, 2)}
              </Text>
              <Switch
                label="Dark Mode"
                size="sm"
                value={colorMode === 'dark'}
                onChange={() => toggleColorMode()}
              />
            </HStack>
          }
        />
      }
    >
      {children}

      <Dialog
        isOpen={Boolean(integrityBlockJob)}
        onOpenChange={(open) => {
          if (!open) setIntegrityBlockJobId(null);
        }}
        width={520}
        purpose="info"
      >
        <DialogHeader
          title="Trial Balance Integrity Block"
          subtitle={integrityBlockJob?.fileName}
          onOpenChange={() => setIntegrityBlockJobId(null)}
          hasDivider
        />
        <VStack gap={4} padding={4}>
          <Banner
            status="error"
            title="Cannot compile financial statements"
            description={
              integrityBlockJob?.blockReason ||
              'The uploaded Trial Balance did not pass exact mathematical validation.'
            }
          />
          {integrityBlockJob?.blockDiff ? (
            <Text type="body" hasTabularNumbers>
              Exact Debit minus Credit difference: ₹{formatIndianNumber(integrityBlockJob.blockDiff, 2)}
            </Text>
          ) : null}
          <HStack justify="end">
            <Button label="Close" variant="primary" onClick={() => setIntegrityBlockJobId(null)} />
          </HStack>
        </VStack>
      </Dialog>

      <Dialog
        isOpen={Boolean(conflictGroups && conflictGroups.length > 1)}
        onOpenChange={(open) => {
          if (!open) dismissConflict();
        }}
        width={560}
        purpose="info"
      >
        <DialogHeader
          title="Multiple Entities Detected"
          subtitle="Choose whether to open separate client engagements or keep one entity."
          onOpenChange={dismissConflict}
          hasDivider
        />
        <VStack gap={3} padding={4}>
          {(conflictGroups || []).map((group, idx) => (
            <HStack key={group.name} justify="between" align="center" gap={3}>
              <VStack gap={1}>
                <Text type="body" weight="semibold">
                  {group.name}
                </Text>
                <Text type="supporting" color="secondary">
                  {group.items.map((i) => i.fileName).join(', ')}
                </Text>
              </VStack>
              <Button
                label="Keep Only This"
                variant="secondary"
                size="sm"
                onClick={() => void resolveConflictKeep(idx)}
              />
            </HStack>
          ))}
          <HStack justify="end" gap={2}>
            <Button label="Cancel" variant="ghost" onClick={dismissConflict} />
            <Button
              label="Split Into Separate Clients"
              variant="primary"
              onClick={() => void resolveConflictSplit()}
            />
          </HStack>
        </VStack>
      </Dialog>
    </AppShell>
  );
}
