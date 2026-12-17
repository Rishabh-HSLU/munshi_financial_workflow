import { useState } from 'react';
import * as stylex from '@stylexjs/stylex';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { Switch } from '@astryxdesign/core/Switch';
import { Text } from '@astryxdesign/core/Text';
import { useToast } from '@astryxdesign/core/Toast';
import { radiusVars } from '@astryxdesign/core/theme/tokens.stylex';
import { caWording } from '../../lib/caWording';
import { jobLedgerNames, type ClientJob } from '../../lib/statements';
import { useApp } from '../../state/AppContext';

const styles = stylex.create({
  pdfFrame: {
    width: '100%',
    height: '100%',
    minHeight: '70vh',
    borderWidth: '0px',
    borderRadius: radiusVars['--radius-element'],
  },
});

export function PdfPreviewTab({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const { autoRefreshPdf, setAutoRefreshPdf, refreshJobPdf } = useApp();
  const [loading, setLoading] = useState(false);

  const handleRefresh = async () => {
    setLoading(true);
    try {
      await refreshJobPdf(job);
    } catch (err) {
      showToast({
        body: caWording(
          err instanceof Error ? err.message : 'Could not render PDF.',
          jobLedgerNames(job),
        ),
        type: 'error',
      });
    } finally {
      setLoading(false);
    }
  };

  return (
    <VStack gap={3} height="100%">
      <Banner
        status={job.pdfUrl && !job.pdfStale ? 'success' : 'info'}
        title={
          job.pdfUrl
            ? job.pdfStale
              ? 'PDF preview is stale after recent edits'
              : 'PDF preview is up to date (unwatermarked)'
            : 'No PDF rendered yet'
        }
        description="PDF rendering uses exact statutory layout and carries no review watermark."
        endContent={
          <HStack gap={3} align="center">
            <Switch
              label="Auto-refresh PDF"
              size="sm"
              value={autoRefreshPdf}
              onChange={(checked) => setAutoRefreshPdf(checked)}
            />
            <Button
              label="Refresh PDF"
              variant="primary"
              size="sm"
              isLoading={loading}
              onClick={() => void handleRefresh()}
            />
          </HStack>
        }
      />

      {job.pdfUrl ? (
        <iframe
          src={`${job.pdfUrl}#navpanes=0&view=FitH`}
          title="Statutory PDF Preview"
          {...stylex.props(styles.pdfFrame)}
        />
      ) : (
        <Card padding={6}>
          <VStack gap={2} hAlign="center">
            <Text type="body" color="secondary">
              Click Refresh PDF above to render the statutory PDF preview.
            </Text>
          </VStack>
        </Card>
      )}
    </VStack>
  );
}
