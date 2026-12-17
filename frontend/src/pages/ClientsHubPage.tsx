import { useMemo, useState } from 'react';
import { Badge } from '@astryxdesign/core/Badge';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { FileInput } from '@astryxdesign/core/FileInput';
import { Heading } from '@astryxdesign/core/Heading';
import { Icon } from '@astryxdesign/core/Icon';
import { Layout, LayoutContent, LayoutHeader } from '@astryxdesign/core/Layout';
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
import { TextInput } from '@astryxdesign/core/TextInput';
import { VISIBLE_STATUS_COPY } from '../lib/caWording';
import { formatCompactINR } from '../lib/decimal';
import { ENTITY_LABEL, jobAttentionCount, type ClientJob, type JobStatus } from '../lib/statements';
import { useApp } from '../state/AppContext';

type FilterTab = 'all' | JobStatus;

function statusVariant(status: JobStatus): 'success' | 'warning' | 'error' | 'accent' | 'neutral' {
  if (status === 'ready') return 'success';
  if (status === 'needs_review' || status === 'ca_review') return 'warning';
  if (status === 'blocked') return 'error';
  return 'accent';
}

export function ClientsHubPage() {
  const {
    jobs,
    uploading,
    ingestFiles,
    openJobWorkspace,
    setIntegrityBlockJobId,
    downloadJobExport,
    setView,
  } = useApp();
  const [selectedFiles, setSelectedFiles] = useState<File | File[] | null>(null);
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

  const handleFileDrop = (files: File | File[] | null) => {
    setSelectedFiles(files);
    if (!files) return;
    const list = Array.isArray(files) ? files : [files];
    if (list.length > 0) {
      void ingestFiles(list).finally(() => setSelectedFiles(null));
    }
  };

  return (
    <Layout
      contentWidth={960}
      padding={5}
      header={
        <LayoutHeader hasDivider paddingBlockEnd={4}>
          <HStack justify="between" align="center" gap={4} wrap="wrap">
            <VStack gap={1}>
              <Heading level={2}>Client Engagements</Heading>
              <Text type="body" color="secondary">
                Drop any Trial Balance (.xlsx, .xls, or .pdf) to start statutory finalization immediately.
              </Text>
            </VStack>
            <HStack gap={2}>
              <Button
                label="Open Audit Queries"
                variant="secondary"
                icon={<Icon icon="info" />}
                onClick={() => setView('queries')}
              />
              {readyJobs.length > 0 ? (
                <Button
                  label={`Export ${readyJobs.length} Final PDF${readyJobs.length > 1 ? 's' : ''}`}
                  variant="primary"
                  onClick={() => {
                    for (const j of readyJobs) {
                      void downloadJobExport(j, 'pdf');
                    }
                  }}
                />
              ) : null}
            </HStack>
          </HStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent>
          <VStack gap={5}>
            <Card padding={4}>
              <FileInput
                label="Upload Trial Balance"
                description="No upfront client setup or financial year form required — dates and entity constitution are inferred automatically."
                mode="dropzone"
                accept=".xlsx,.xls,.pdf"
                isMultiple
                isLoading={uploading}
                value={selectedFiles}
                onChange={handleFileDrop}
                placeholder="Drop .xlsx, .xls, or .pdf Trial Balance files here, or browse"
                width="100%"
              />
            </Card>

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
                              {jobs.length === 0
                                ? 'No client Trial Balances loaded yet. Drop a file above to begin.'
                                : 'No engagements match your current filter.'}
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
                                {ENTITY_LABEL[job.entityType] || job.entityType}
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
                                <StatusDot
                                  variant={statusVariant(job.status)}
                                  label={VISIBLE_STATUS_COPY[job.status]}
                                />
                                <Text type="label">{VISIBLE_STATUS_COPY[job.status]}</Text>
                                {attn > 0 ? <Badge label={String(attn)} variant="warning" /> : null}
                              </HStack>
                            </TableCell>
                            <TableCell>
                              {job.status === 'blocked' ? (
                                <Button
                                  label="Inspect Block"
                                  variant="secondary"
                                  size="sm"
                                  onClick={() => setIntegrityBlockJobId(job.id)}
                                />
                              ) : job.status === 'ca_review' ? (
                                <Button
                                  label="Verify Rows"
                                  variant="primary"
                                  size="sm"
                                  onClick={() => openJobWorkspace(job.id)}
                                />
                              ) : (
                                <Button
                                  label="Open Workspace"
                                  variant="primary"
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
              </VStack>
            </Section>
          </VStack>
        </LayoutContent>
      }
    />
  );
}
