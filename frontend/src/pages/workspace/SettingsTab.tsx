import { useState } from 'react';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Selector } from '@astryxdesign/core/Selector';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { TextArea } from '@astryxdesign/core/TextArea';
import { TextInput } from '@astryxdesign/core/TextInput';
import { useToast } from '@astryxdesign/core/Toast';
import type { EntityType, LayoutType, PartnerTerms } from '../../api/types';
import { caWording } from '../../lib/caWording';
import { ENTITIES, jobLedgerNames, type ClientJob } from '../../lib/statements';
import { useApp } from '../../state/AppContext';

const ENTITY_OPTIONS = ENTITIES.map((e) => ({ value: e.id, label: e.label }));

export function SettingsTab({ job }: { job: ClientJob }) {
  const showToast = useToast();
  const { updateJob, compileJob } = useApp();

  const [entityName, setEntityName] = useState(job.tb?.header.entity_name || job.clientName);
  const [entityType, setEntityType] = useState<EntityType>(job.entityType);
  const [layout, setLayout] = useState<LayoutType | ''>(job.layout);
  const [fyStart, setFyStart] = useState(job.tb?.header.financial_year_start || '');
  const [fyEnd, setFyEnd] = useState(job.tb?.header.financial_year_end || '');
  const [partnersJson, setPartnersJson] = useState(JSON.stringify(job.partners, null, 2));
  const [saving, setSaving] = useState(false);

  const isVerticalOnly = entityType === 'company_schedule_iii' || entityType === 'llp';
  const showPartners = entityType === 'partnership' || entityType === 'llp';

  const layoutOptions = isVerticalOnly
    ? [{ value: 'vertical', label: 'Vertical (Statutory Schedule III / LLP)' }]
    : [
        { value: '', label: 'Entity Default' },
        { value: 'vertical', label: 'Vertical' },
        { value: 'horizontal', label: 'Horizontal (T-Format)' },
      ];

  const handleSave = async () => {
    if (!job.tb) return;
    let parsedPartners: Record<string, PartnerTerms> | null = job.partners;
    if (showPartners && partnersJson.trim() && partnersJson.trim() !== 'null') {
      try {
        parsedPartners = JSON.parse(partnersJson) as Record<string, PartnerTerms>;
      } catch {
        showToast({ body: 'Partner Terms JSON is not valid JSON.', type: 'error' });
        return;
      }
    } else if (!showPartners) {
      parsedPartners = null;
    }

    const entityChanged = entityType !== job.entityType;
    const nextJob: ClientJob = {
      ...job,
      clientName: entityName.trim() || job.clientName,
      entityType,
      layout: isVerticalOnly ? 'vertical' : layout,
      partners: parsedPartners,
      assumptions: [],
      mappings: entityChanged ? {} : job.mappings,
      suggestions: entityChanged ? [] : job.suggestions,
      tb: {
        ...job.tb,
        header: {
          ...job.tb.header,
          entity_name: entityName.trim() || job.tb.header.entity_name,
          financial_year_start: fyStart,
          financial_year_end: fyEnd,
        },
      },
    };
    updateJob(job.id, () => nextJob);
    setSaving(true);
    try {
      await compileJob(nextJob);
      showToast({ body: 'Confirmed Financial Year, Entity Constitution, and Layout.', type: 'info' });
    } catch (err) {
      showToast({
        body: caWording(
          err instanceof Error ? err.message : 'Settings update failed.',
          jobLedgerNames(job),
        ),
        type: 'error',
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card padding={4}>
      <VStack gap={3}>
        <TextInput
          label="Entity Name"
          size="sm"
          value={entityName}
          onChange={(v) => setEntityName(v)}
        />

        <HStack gap={2}>
          <Selector
            label="Entity Constitution"
            size="sm"
            options={ENTITY_OPTIONS}
            value={entityType}
            onChange={(val) => {
              if (!val) return;
              const next = val as EntityType;
              setEntityType(next);
              if (next === 'company_schedule_iii' || next === 'llp') {
                setLayout('vertical');
              }
            }}
            width="100%"
          />
          <Selector
            label="Statement Layout"
            size="sm"
            options={layoutOptions}
            value={isVerticalOnly ? 'vertical' : layout}
            onChange={(val) => {
              if (val != null) setLayout(val as LayoutType | '');
            }}
            isDisabled={isVerticalOnly}
            width="100%"
          />
        </HStack>

        <HStack gap={2}>
          <TextInput
            label="FY Start (YYYY-MM-DD)"
            size="sm"
            value={fyStart}
            onChange={(v) => setFyStart(v)}
            width="100%"
          />
          <TextInput
            label="FY End (YYYY-MM-DD)"
            size="sm"
            value={fyEnd}
            onChange={(v) => setFyEnd(v)}
            width="100%"
          />
        </HStack>

        {showPartners ? (
          <TextArea
            label="Partner Terms JSON (Ratios, Interest, Remuneration)"
            rows={4}
            value={partnersJson}
            onChange={(v) => setPartnersJson(v)}
          />
        ) : null}

        <Button
          label="Confirm FY, Entity & Layout"
          variant="primary"
          isLoading={saving}
          onClick={() => void handleSave()}
          width="100%"
        />
      </VStack>
    </Card>
  );
}
