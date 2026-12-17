import { useMemo, useState } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Heading } from '@astryxdesign/core/Heading';
import { Icon } from '@astryxdesign/core/Icon';
import { Layout, LayoutContent } from '@astryxdesign/core/Layout';
import { Section } from '@astryxdesign/core/Section';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Token } from '@astryxdesign/core/Token';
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
import { TextInput } from '@astryxdesign/core/TextInput';
import { VISIBLE_STATUS_COPY } from '../lib/caWording';
import { formatCompactINR } from '../lib/decimal';
import { ENTITY_LABEL, jobAttentionCount, type ClientJob, type JobStatus } from '../lib/statements';
import { useApp } from '../state/AppContext';

type FilterTab = 'all' | JobStatus;

function ClientFileDropzone() {
  const { ingestFiles, uploading } = useApp();
  const [dragging, setDragging] = useState(false);

  const attach = (files: FileList | null) => {
    if (!uploading && files?.length) void ingestFiles(Array.from(files));
  };

  return (
    <VStack
      as="label"
      align="center"
      justify="center"
      gap={2}
      paddingInline={5}
      paddingBlockStart={6}
      paddingBlockEnd={4}
      xstyle={[styles.dropzone, dragging && styles.dragging]}
      onDragOver={(event) => {
        event.preventDefault();
        if (!uploading) setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(event) => {
        event.preventDefault();
        setDragging(false);
        attach(event.dataTransfer.files);
      }}
    >
      <input
        type="file"
        multiple
        accept=".xlsx,.xls,.pdf,.json"
        aria-label="Attach client files"
        aria-describedby="client-file-types"
        disabled={uploading}
        onChange={(event) => {
          attach(event.currentTarget.files);
          event.currentTarget.value = '';
        }}
        {...stylex.props(styles.picker)}
      />
      <Icon icon="upload" color="secondary" size="md" xstyle={styles.uploadIcon} />
      <Text>
        Drop client files here, or <Text xstyle={styles.browse}>browse</Text>
      </Text>
      <Text id="client-file-types" type="supporting" color="secondary">
        Accepts .xlsx, .xls, or .pdf — Trial Balance, Raw Books, Bank/Loan, GST, 26AS &amp; MSME are auto-detected.
      </Text>
    </VStack>
  );
}

export function ClientsHubPage() {
  const { jobs, intake, openJobWorkspace, reviewBooks } = useApp();
  const { reviewJob, badges, pendingBooks } = intake;
  const [continueFocused, setContinueFocused] = useState(false);
  const note = intake.note || (!reviewJob && continueFocused ? 'Attach a Trial Balance or Raw Books first.' : '');

  return (
    <Layout contentWidth={960} padding={5}>
      <LayoutContent isScrollable>
        <VStack gap={6}>
          <VStack gap={4}>
            <Heading level={2}>Engagements</Heading>
            <ClientFileDropzone />
          </VStack>
          <HStack justify="between" align="center" wrap="wrap" gap={3}>
            <VStack id="intake-status" gap={1} role="status" xstyle={styles.status}>
              {badges.length > 0 && (
                <HStack gap={2} wrap="wrap">
                  {badges.map((badge) => (
                    <Token key={badge} label={badge} color="gray" size="sm" />
                  ))}
                </HStack>
              )}
              {note && (
                <HStack align="center" gap={1} wrap="wrap">
                  <Text type="supporting" color="secondary">{note}</Text>
                  {pendingBooks && (
                    <Button
                      label="Review in Audit Queries"
                      variant="ghost"
                      size="sm"
                      onClick={() => reviewBooks(pendingBooks)}
                    />
                  )}
                </HStack>
              )}
            </VStack>
            <Button
              label="Continue to Review & Verify"
              endContent={<Icon icon="arrowUp" size="sm" xstyle={styles.arrow} />}
              variant={reviewJob ? "primary" : "secondary"}
              data-engagement-continue=""
              xstyle={styles.continueButton}
              isDisabled={!reviewJob}
              aria-describedby="intake-status"
              onFocus={() => setContinueFocused(true)}
              onBlur={() => setContinueFocused(false)}
              onClick={() => reviewJob && openJobWorkspace(reviewJob.id)}
            />
          </HStack>
          {jobs.length ? (
            <EngagementList />
          ) : (
            <VStack paddingBlockStart={6} align="center">
              <Text color="secondary" justify="center">Uploaded client engagements will appear here.</Text>
            </VStack>
          )}
        </VStack>
      </LayoutContent>
    </Layout>
  );
}

function EngagementList() {
  const { jobs, openJobWorkspace, setIntegrityBlockJobId, downloadJobExport } = useApp();
  const [filterStatus, setFilterStatus] = useState<FilterTab>('all');
  const [searchQuery, setSearchQuery] = useState('');

  const filteredJobs = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return jobs.filter((job) => {
      if (filterStatus !== 'all' && job.status !== filterStatus) return false;
      if (!q) return true;
      return (
        job.clientName.toLowerCase().includes(q) ||
        job.fileName.toLowerCase().includes(q) ||
        (ENTITY_LABEL[job.entityType] || '').toLowerCase().includes(q)
      );
    });
  }, [filterStatus, jobs, searchQuery]);

  const readyJobs = useMemo(() => jobs.filter((j) => j.status === 'ready'), [jobs]);

  return (
    <Section>
      <VStack gap={3}>
        <HStack justify="between" align="center" gap={3} wrap="wrap">
          <TabList
            value={filterStatus}
            onChange={(v) => setFilterStatus(v as FilterTab)}
            size="sm"
          >
            <Tab value="all" label={`All (${jobs.length})`} />
            <Tab
              value="needs_review"
              label={`Needs Review (${jobs.filter((j) => j.status === 'needs_review').length})`}
            />
            <Tab
              value="ca_review"
              label={`Pending Verification (${jobs.filter((j) => j.status === 'ca_review').length})`}
            />
            <Tab
              value="ready"
              label={`Final Ready (${readyJobs.length})`}
            />
            <Tab
              value="blocked"
              label={`Blocked (${jobs.filter((j) => j.status === 'blocked').length})`}
            />
          </TabList>

          <TextInput
            label="Filter clients"
            isLabelHidden
            startIcon="search"
            placeholder="Search client or file name..."
            value={searchQuery}
            onChange={(v) => setSearchQuery(v)}
            hasClear
            width={280}
          />
        </HStack>

        <Table idKey="id" density="compact" dividers="rows" hasHover>
          <TableHeader>
            <TableRow isHeaderRow>
              <TableHeaderCell>Client &amp; Source</TableHeaderCell>
              <TableHeaderCell>Entity Constitution</TableHeaderCell>
              <TableHeaderCell>Financial Year</TableHeaderCell>
              <TableHeaderCell>Trial Balance Total</TableHeaderCell>
              <TableHeaderCell>Verification Status</TableHeaderCell>
              <TableHeaderCell>Action</TableHeaderCell>
            </TableRow>
          </TableHeader>
          <TableBody>
            {filteredJobs.length === 0 ? (
              <TableRow>
                <TableCell colSpan={6}>
                  <VStack gap={1} paddingBlock={4} hAlign="center">
                    <Text type="body" color="secondary">
                      No engagements match your current filter.
                    </Text>
                  </VStack>
                </TableCell>
              </TableRow>
            ) : (
              filteredJobs.map((job: ClientJob) => {
                const attn = jobAttentionCount(job);
                return (
                  <TableRow key={job.id}>
                    <TableCell>
                      <VStack gap={0.5}>
                        <Text type="body" weight="semibold">
                          {job.clientName}
                        </Text>
                        <Text type="supporting" color="secondary">
                          {job.fileName}
                        </Text>
                      </VStack>
                    </TableCell>
                    <TableCell>
                      <Text type="body" color="secondary">
                        {job.tb ? ENTITY_LABEL[job.entityType] : '—'}
                      </Text>
                    </TableCell>
                    <TableCell>
                      <Text type="body" color="secondary" hasTabularNumbers>
                        {job.tb
                          ? `${job.tb.header.financial_year_start} to ${job.tb.header.financial_year_end}`
                          : 'Pending'}
                      </Text>
                    </TableCell>
                    <TableCell>
                      <Text type="body" weight="medium" hasTabularNumbers>
                        {job.tb ? formatCompactINR(job.sumDr) : '—'}
                      </Text>
                    </TableCell>
                    <TableCell>
                      <HStack gap={2} align="center">
                        <Text type="label">{VISIBLE_STATUS_COPY[job.status]}</Text>
                        {attn > 0 ? <Badge label={String(attn)} variant="neutral" /> : null}
                      </HStack>
                    </TableCell>
                    <TableCell>
                      {job.status === 'blocked' ? (
                        <Button
                          label="View Details"
                          variant="secondary"
                          size="sm"
                          onClick={() => setIntegrityBlockJobId(job.id)}
                        />
                      ) : job.status === 'ca_review' ? (
                        <Button
                          label="Verify Rows"
                          variant="secondary"
                          size="sm"
                          onClick={() => openJobWorkspace(job.id)}
                        />
                      ) : (
                        <Button
                          label="Open Workspace"
                          isDisabled={job.status === 'processing'}
                          variant="secondary"
                          size="sm"
                          onClick={() => openJobWorkspace(job.id)}
                        />
                      )}
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
        {readyJobs.length > 0 && (
          <HStack justify="end">
            <Button
              label={`Export ${readyJobs.length} Final PDF${readyJobs.length > 1 ? 's' : ''}`}
              variant="secondary"
              onClick={() => {
                for (const job of readyJobs) void downloadJobExport(job, 'pdf');
              }}
            />
          </HStack>
        )}
      </VStack>
    </Section>
  );
}

const styles = stylex.create({
  dropzone: {
    position: 'relative',
    minHeight: 'clamp(14rem, 38.25dvh, 21.5rem)',
    textAlign: 'center',
    backgroundColor: {
      default: 'color-mix(in srgb, var(--color-background-muted) 75%, var(--color-background-surface))',
      ':hover': 'var(--color-background-muted)',
    },
    borderWidth: 'var(--border-width)',
    borderStyle: 'dashed',
    borderColor: {
      default: 'var(--color-border-control)',
      ':hover': 'var(--color-text-secondary)',
    },
    borderRadius: 'var(--radius-element)',
    outlineColor: 'var(--color-text-primary)',
    outlineStyle: { default: null, ':focus-within': 'solid' },
    outlineWidth: 'var(--spacing-0-5)',
    outlineOffset: 'var(--spacing-0-5)',
  },
  dragging: {
    backgroundColor: 'var(--color-background-body)',
    borderColor: 'var(--color-text-primary)',
  },
  picker: {
    position: 'absolute',
    inset: 0,
    width: '100%',
    height: '100%',
    opacity: 0,
    cursor: { default: 'pointer', ':disabled': 'progress' },
  },
  uploadIcon: {
    opacity: 0.8,
  },
  status: {
    minWidth: 0,
    overflowWrap: 'anywhere',
  },
  browse: {
    textDecoration: 'underline',
  },
  continueButton: {
    marginInlineStart: 'auto',
    minHeight: 'var(--spacing-9)',
  },
  arrow: {
    transform: 'rotate(90deg)',
  },
});
