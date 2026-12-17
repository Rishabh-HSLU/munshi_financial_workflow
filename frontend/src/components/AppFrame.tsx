import type { ReactNode } from 'react';
import * as stylex from '@stylexjs/stylex';
import { AppShell } from '@astryxdesign/core/AppShell';
import { Button } from '@astryxdesign/core/Button';
import { Dialog, DialogHeader } from '@astryxdesign/core/Dialog';
import { Icon } from '@astryxdesign/core/Icon';
import { Layout, LayoutContent, LayoutHeader } from '@astryxdesign/core/Layout';
import { SideNav, SideNavHeading, SideNavItem, SideNavSection } from '@astryxdesign/core/SideNav';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Switch } from '@astryxdesign/core/Switch';
import { Text } from '@astryxdesign/core/Text';
import { TopNav, TopNavItem } from '@astryxdesign/core/TopNav';
import { VISIBLE_WORKFLOW_COPY } from '../lib/caWording';
import { formatIndianNumber } from '../lib/decimal';
import { useApp } from '../state/AppContext';

export function AppFrame({ children }: { children: ReactNode }) {
  const {
    view,
    setView,
    colorMode,
    toggleColorMode,
    activeJob,
    intake,
    reviewBooks,
    openJobWorkspace,
    leftTab,
    setLeftTab,
    integrityBlockJob,
    setIntegrityBlockJobId,
    conflictGroups,
    resolveConflictSplit,
    resolveConflictKeep,
    dismissConflict,
  } = useApp();

  const job = view === 'workspace' ? activeJob : intake.reviewJob;
  const checkingBooks = view === 'workspace' && leftTab === 'books';
  const attaching = view === 'clients';
  const signingOff = view === 'workspace' && leftTab === 'signoff';
  const review = () => {
    if (job) openJobWorkspace(job.id);
  };

  return (
    <AppShell
      height="fill"
      variant="wash"
      xstyle={styles.shell}
      sideNav={
        <SideNav
          collapsible={{ buttonLabel: 'Toggle sidebar' }}
          header={<SideNavHeading heading="Munshi" xstyle={styles.brand} />}
          xstyle={styles.sidebar}
        >
          <SideNavSection title="Workflow">
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.clientsNav}
              icon={<Icon icon="viewColumns" />}
              isSelected={attaching}
              onClick={() => setView('clients')}
            />
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.workspaceNav}
              icon={<Icon icon="check" />}
              isSelected={view === 'workspace'}
              onClick={job ? review : () => setView('workspace')}
            />
            <SideNavItem
              label={VISIBLE_WORKFLOW_COPY.queriesNav}
              icon={<Icon icon="info" />}
              isSelected={view === 'queries'}
              onClick={() => intake.pendingBooks ? reviewBooks(intake.pendingBooks) : setView('queries')}
            />
          </SideNavSection>
        </SideNav>
      }
      topNav={
        <TopNav
          label="Appearance"
          endContent={
            <Switch label="Dark Mode" size="sm" value={colorMode === 'dark'} onChange={toggleColorMode} />
          }
        />
      }
    >
      <Layout
        padding={0}
        header={
          <LayoutHeader hasDivider padding={0} paddingBlockEnd={0}>
            <TopNav label="Engagement steps" xstyle={styles.steps} data-engagement-steps="">
              <TopNavItem
                label="Attach Files"
                isSelected={attaching}
                onClick={() => setView('clients')}
              />
              <TopNavItem
                label="Review & Verify"
                isSelected={checkingBooks || (view === 'workspace' && !signingOff)}
                isDisabled={!job && !intake.pendingBooks}
                onClick={() => !job && intake.pendingBooks ? reviewBooks(intake.pendingBooks) : review()}
              />
              <TopNavItem
                label="Finalize & Export"
                isSelected={signingOff}
                isDisabled={checkingBooks || !job?.canFinal}
                onClick={() => {
                  if (checkingBooks || !job?.canFinal) return;
                  openJobWorkspace(job.id);
                  setLeftTab('signoff');
                }}
              />
            </TopNav>
          </LayoutHeader>
        }
      >
        <LayoutContent xstyle={styles.surface}>{children}</LayoutContent>
      </Layout>

      <Dialog
        isOpen={Boolean(integrityBlockJob)}
        onOpenChange={(open) => {
          if (!open) setIntegrityBlockJobId(null);
        }}
        width={520}
        purpose="info"
      >
        <DialogHeader
          title="Check the Trial Balance"
          subtitle={integrityBlockJob?.fileName}
          onOpenChange={() => setIntegrityBlockJobId(null)}
          hasDivider
        />
        <VStack gap={4} padding={4}>
          <Text>{integrityBlockJob?.blockReason || 'Check the balances and upload the corrected file.'}</Text>
          {integrityBlockJob?.blockDiff ? (
            <Text type="body" hasTabularNumbers>
              Debits less credits amount to ₹{formatIndianNumber(integrityBlockJob.blockDiff, 2)}.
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

const styles = stylex.create({
  shell: {
    color: 'var(--color-text-primary)',
    '--color-accent': 'var(--color-text-primary)',
    '--color-on-accent': 'var(--color-background-surface)',
    '--color-text-accent': 'var(--color-text-primary)',
    '--color-icon-accent': 'var(--color-icon-primary)',
  },
  sidebar: {
    '--color-neutral': 'color-mix(in srgb, var(--color-text-primary) 6%, transparent)',
    color: 'var(--color-text-primary)',
  },
  brand: {
    marginBlockStart: 'calc(-1 * var(--spacing-1))',
    marginBlockEnd: 'var(--spacing-4)',
  },
  steps: {
    maxWidth: '60rem',
    marginInline: 'auto',
    paddingBlock: 'var(--spacing-1)',
    paddingInline: {
      default: 'var(--spacing-6)',
      '@media (max-width: 30rem)': 'var(--spacing-2)',
    },
  },
  surface: {
    backgroundColor: 'var(--color-background-surface)',
    borderStartStartRadius: {
      default: 'var(--radius-page)',
      '@media (max-width: 48rem)': 0,
    },
  },
});
