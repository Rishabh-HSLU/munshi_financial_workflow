import type { ReactNode } from 'react';
import { Banner } from '@astryxdesign/core/Banner';
import { Button } from '@astryxdesign/core/Button';
import { Card } from '@astryxdesign/core/Card';
import { Heading } from '@astryxdesign/core/Heading';
import { Item } from '@astryxdesign/core/Item';
import { List } from '@astryxdesign/core/List';
import { Section } from '@astryxdesign/core/Section';
import { HStack, VStack } from '@astryxdesign/core/Stack';
import { StatusDot } from '@astryxdesign/core/StatusDot';
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
} from '@astryxdesign/core/Table';
import { Text } from '@astryxdesign/core/Text';
import type { CashFlowStatement, StatementNode } from '../../api/types';
import { formatIndianNumber, formatMoney, isZeroDecimal, type UnitMode } from '../../lib/decimal';
import { ENTITY_LABEL, type ClientJob } from '../../lib/statements';
import { useApp, type RightTab } from '../../state/AppContext';

const CF_ROWS: ReadonlyArray<readonly [keyof CashFlowStatement, string, boolean]> = [
  ['profit_before_tax', 'Profit before tax', false],
  ['non_cash_adjustments', 'Non-cash and non-operating adjustments', false],
  ['working_capital_changes', 'Working capital changes and tax refunds', false],
  ['tax_paid', 'Income tax paid', false],
  ['operating', 'Net Cash from Operating Activities (A)', true],
  ['investing', 'Net Cash from Investing Activities (B)', true],
  ['financing', 'Net Cash from Financing Activities (C)', true],
  ['net_change', 'Net Change in Cash (A + B + C)', true],
  ['opening_cash', 'Opening Cash & Cash Equivalents', false],
  ['closing_cash', 'Closing Cash & Cash Equivalents', true],
];

function gatherScheduleNodes(node: StatementNode | null | undefined, out: StatementNode[]) {
  if (!node) return;
  if (node.children?.length) {
    const hasLeaves = node.children.some((c) => !c.children || !c.children.length);
    if (hasLeaves) out.push(node);
    else node.children.forEach((c) => gatherScheduleNodes(c, out));
  }
}

export function StatementPaper({
  job,
  rightTab,
  unitMode,
}: {
  job: ClientJob;
  rightTab: Exclude<RightTab, 'pdf'>;
  unitMode: UnitMode;
}) {
  const { selectedHead, setSelectedHead, selectedCfRow, setSelectedCfRow, setLeftTab } = useApp();
  const stmt = job.statement;

  if (!stmt) {
    return (
      <Card padding={6}>
        <Text type="body" color="secondary">
          Compiling statutory statements...
        </Text>
      </Card>
    );
  }

  const unitLabel =
    unitMode === 'crores'
      ? '(₹ in Crores)'
      : unitMode === 'lakhs'
        ? '(₹ in Lakhs)'
        : '(Amount in ₹)';
  const fyEnd = job.tb?.header.financial_year_end || '';
  const hasPY = job.hasPY;

  const inspectNode = (name: string) => {
    setSelectedHead(name);
    setSelectedCfRow(null);
    setLeftTab('inspect');
  };

  const inspectCf = (key: string, label: string) => {
    setSelectedHead(null);
    setSelectedCfRow({ key, label });
    setLeftTab('inspect');
  };

  const renderNodeRows = (node: StatementNode, depth = 0, path = node.name): ReactNode[] => {
    const isSection = depth === 0;
    const isLeaf = !node.children || !node.children.length;
    const isSelected = selectedHead === node.name;
    const indentPrefix = depth > 1 ? '  '.repeat(depth - 1) : '';

    const rows: ReactNode[] = [
      <TableRow key={path}>
        <TableCell>
          {isSection ? (
            <Text type="label" weight="bold">
              {node.name}
            </Text>
          ) : (
            <Button
              label={`${indentPrefix}${node.name}`}
              variant={isSelected ? 'secondary' : 'ghost'}
              size="sm"
              onClick={() => inspectNode(node.name)}
            />
          )}
        </TableCell>
        <TableCell>
          <Text
            type="body"
            weight={isSection ? 'semibold' : 'normal'}
            justify="end"
            display="block"
            hasTabularNumbers
          >
            {isSection ? '' : formatMoney(node.amounts?.cy, unitMode)}
          </Text>
        </TableCell>
        {hasPY ? (
          <TableCell>
            <Text
              type="body"
              color="secondary"
              justify="end"
              display="block"
              hasTabularNumbers
            >
              {isSection ? '' : formatMoney(node.amounts?.py, unitMode)}
            </Text>
          </TableCell>
        ) : null}
      </TableRow>,
    ];

    if (!isLeaf && node.children) {
      // Different heads can each have a "General" group in this flat table.
      for (const [index, child] of node.children.entries()) {
        rows.push(...renderNodeRows(child, depth + 1, `${path}/${index}-${child.name}`));
      }
      if (isSection) {
        rows.push(
          <TableRow key={`total-${node.name}`}>
            <TableCell>
              <Text type="label" weight="bold">
                TOTAL {node.name.toUpperCase()}
              </Text>
            </TableCell>
            <TableCell>
              <Text type="body" weight="bold" justify="end" display="block" hasTabularNumbers>
                {formatMoney(node.amounts?.cy, unitMode)}
              </Text>
            </TableCell>
            {hasPY ? (
              <TableCell>
                <Text
                  type="body"
                  weight="semibold"
                  color="secondary"
                  justify="end"
                  display="block"
                  hasTabularNumbers
                >
                  {formatMoney(node.amounts?.py, unitMode)}
                </Text>
              </TableCell>
            ) : null}
          </TableRow>,
        );
      }
    }
    return rows;
  };

  const paperHeader = (title: string) => (
    <VStack gap={1} hAlign="center">
      <Heading level={4}>{stmt.entity_name}</Heading>
      <Text type="body" weight="semibold">
        {title}
      </Text>
      <Text type="supporting" color="secondary">
        {ENTITY_LABEL[stmt.entity_type] || stmt.entity_type} · {unitLabel}
      </Text>
    </VStack>
  );

  if (rightTab === 'pl') {
    return (
      <Card padding={5}>
        <VStack gap={4}>
          {paperHeader(`Statement of Profit and Loss for the period ended ${fyEnd}`)}
          <Table idKey="name" density="compact" dividers="rows">
            <TableHeader>
              <TableRow isHeaderRow>
                <TableHeaderCell>Particulars</TableHeaderCell>
                <TableHeaderCell>Current Year</TableHeaderCell>
                {hasPY ? <TableHeaderCell>Previous Year</TableHeaderCell> : null}
              </TableRow>
            </TableHeader>
            <TableBody>
              {stmt.profit_and_loss ? (
                renderNodeRows(stmt.profit_and_loss, 0)
              ) : (
                <TableRow>
                  <TableCell colSpan={hasPY ? 3 : 2}>
                    <Text type="body" color="secondary">
                      No Profit &amp; Loss data compiled yet.
                    </Text>
                  </TableCell>
                </TableRow>
              )}
              <TableRow>
                <TableCell>
                  <Text type="label" weight="bold">
                    Net Profit / (Loss)
                  </Text>
                </TableCell>
                <TableCell>
                  <Text type="body" weight="bold" justify="end" display="block" hasTabularNumbers>
                    {formatMoney(stmt.net_profit?.cy, unitMode)}
                  </Text>
                </TableCell>
                {hasPY ? (
                  <TableCell>
                    <Text type="body" color="secondary" justify="end" display="block" hasTabularNumbers>
                      {formatMoney(stmt.net_profit?.py, unitMode)}
                    </Text>
                  </TableCell>
                ) : null}
              </TableRow>
            </TableBody>
          </Table>
        </VStack>
      </Card>
    );
  }

  if (rightTab === 'appropriation') {
    return (
      <Card padding={5}>
        <VStack gap={4}>
          {paperHeader('Profit & Loss Appropriation Account')}
          {stmt.appropriation ? (
            <Table idKey="name" density="compact" dividers="rows">
              <TableHeader>
                <TableRow isHeaderRow>
                  <TableHeaderCell>Particulars</TableHeaderCell>
                  <TableHeaderCell>Current Year</TableHeaderCell>
                  {hasPY ? <TableHeaderCell>Previous Year</TableHeaderCell> : null}
                </TableRow>
              </TableHeader>
              <TableBody>{renderNodeRows(stmt.appropriation, 0)}</TableBody>
            </Table>
          ) : (
            <Text type="body" color="secondary">
              Not applicable for this entity constitution.
            </Text>
          )}
        </VStack>
      </Card>
    );
  }

  if (rightTab === 'cf') {
    const cf = stmt.cash_flow;
    return (
      <Card padding={5}>
        <VStack gap={4}>
          {paperHeader('Cash Flow Statement (AS-3 Indirect Method)')}
          {cf ? (
            <>
              <Table idKey="key" density="compact" dividers="rows">
                <TableHeader>
                  <TableRow isHeaderRow>
                    <TableHeaderCell>Cash Flow Particulars</TableHeaderCell>
                    <TableHeaderCell>Current Year</TableHeaderCell>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {CF_ROWS.map(([key, label, isBold]) => {
                    const active = selectedCfRow?.key === key;
                    return (
                      <TableRow key={key}>
                        <TableCell>
                          <Button
                            label={label}
                            variant={active ? 'secondary' : 'ghost'}
                            size="sm"
                            onClick={() => inspectCf(String(key), label)}
                          />
                        </TableCell>
                        <TableCell>
                          <Text
                            type="body"
                            weight={isBold ? 'bold' : 'normal'}
                            justify="end"
                            display="block"
                            hasTabularNumbers
                          >
                            {formatMoney(String(cf[key] ?? '0'), unitMode)}
                          </Text>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
              <HStack justify="between" align="center">
                <HStack gap={2} align="center">
                  <StatusDot
                    variant={cf.is_reconciled ? 'success' : 'warning'}
                    label={cf.is_reconciled ? 'Reconciled' : 'Pending'}
                  />
                  <Text type="label">
                    {cf.is_reconciled
                      ? 'Cash Flow Reconciled · Opening + Net Change == Closing Cash'
                      : 'Cash Flow Pending Reconciliation'}
                  </Text>
                </HStack>
                <Text type="supporting" color="secondary">
                  Click any line to inspect ledgers
                </Text>
              </HStack>
              {cf.review_reason ? (
                <Banner status="warning" title="Cash Flow Review Note" description={cf.review_reason} />
              ) : null}
              {cf.note ? (
                <Text type="supporting" color="secondary">
                  {cf.note}
                </Text>
              ) : null}
            </>
          ) : (
            <Text type="body" color="secondary">
              AS-3 Indirect Cash Flow requires comparative balances or cash schedule data.
            </Text>
          )}
        </VStack>
      </Card>
    );
  }

  if (rightTab === 'notes') {
    const scheduleNodes: StatementNode[] = [];
    (stmt.sections || []).forEach((s) => gatherScheduleNodes(s, scheduleNodes));
    if (stmt.profit_and_loss) gatherScheduleNodes(stmt.profit_and_loss, scheduleNodes);

    return (
      <Card padding={5}>
        <VStack gap={5}>
          {paperHeader('Notes to Accounts & Schedules')}
          {scheduleNodes.length > 0 ? (
            scheduleNodes.map((node, idx) => (
              <Section key={`${node.name}-${idx}`}>
                <VStack gap={2}>
                  <Heading level={5}>
                    Note {idx + 1}: {node.name}
                  </Heading>
                  <Table idKey="name" density="compact" dividers="rows">
                    <TableHeader>
                      <TableRow isHeaderRow>
                        <TableHeaderCell>Particulars</TableHeaderCell>
                        <TableHeaderCell>{fyEnd || 'Current Year'}</TableHeaderCell>
                        {hasPY ? <TableHeaderCell>Previous Year</TableHeaderCell> : null}
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {(node.children || []).map((child) => (
                        <TableRow key={child.name}>
                          <TableCell>
                            <Button
                              label={child.name}
                              variant={selectedHead === child.name ? 'secondary' : 'ghost'}
                              size="sm"
                              onClick={() => inspectNode(child.name)}
                            />
                          </TableCell>
                          <TableCell>
                            <Text type="body" justify="end" display="block" hasTabularNumbers>
                              {formatMoney(child.amounts?.cy, unitMode)}
                            </Text>
                          </TableCell>
                          {hasPY ? (
                            <TableCell>
                              <Text
                                type="body"
                                color="secondary"
                                justify="end"
                                display="block"
                                hasTabularNumbers
                              >
                                {formatMoney(child.amounts?.py, unitMode)}
                              </Text>
                            </TableCell>
                          ) : null}
                        </TableRow>
                      ))}
                      <TableRow>
                        <TableCell>
                          <Text type="label" weight="bold">
                            Total {node.name}
                          </Text>
                        </TableCell>
                        <TableCell>
                          <Text type="body" weight="bold" justify="end" display="block" hasTabularNumbers>
                            {formatMoney(node.amounts?.cy, unitMode)}
                          </Text>
                        </TableCell>
                        {hasPY ? (
                          <TableCell>
                            <Text
                              type="body"
                              weight="semibold"
                              color="secondary"
                              justify="end"
                              display="block"
                              hasTabularNumbers
                            >
                              {formatMoney(node.amounts?.py, unitMode)}
                            </Text>
                          </TableCell>
                        ) : null}
                      </TableRow>
                    </TableBody>
                  </Table>
                </VStack>
              </Section>
            ))
          ) : (
            <Text type="body" color="secondary">
              Notes to Accounts populate automatically once ledgers are mapped to heads.
            </Text>
          )}
          {job.adjustments.length > 0 ? (
            <Section>
              <VStack gap={2}>
                <Heading level={5}>Posted Year-End Adjustments ({job.adjustments.length})</Heading>
                <List density="compact" hasDividers>
                  {job.adjustments.map((adj) => (
                    <Item
                      key={adj.adjustment_id}
                      label={adj.purpose}
                      endContent={
                        <Text type="label" hasTabularNumbers>
                          {formatMoney(adj.lines[0]?.debit || adj.lines[0]?.credit || '0', unitMode)}
                        </Text>
                      }
                    />
                  ))}
                </List>
              </VStack>
            </Section>
          ) : null}
        </VStack>
      </Card>
    );
  }

  // Default: Balance Sheet
  const diffCy = stmt.balance_difference?.cy || '0';
  const tallied = isZeroDecimal(diffCy);

  return (
    <Card padding={5}>
      <VStack gap={4}>
        {paperHeader(`Balance Sheet as at ${fyEnd}`)}
        <Table idKey="name" density="compact" dividers="rows">
          <TableHeader>
            <TableRow isHeaderRow>
              <TableHeaderCell>Particulars</TableHeaderCell>
              <TableHeaderCell>{fyEnd || 'Current Year'}</TableHeaderCell>
              {hasPY ? <TableHeaderCell>Previous Year</TableHeaderCell> : null}
            </TableRow>
          </TableHeader>
          <TableBody>{(stmt.sections || []).flatMap((sec) => renderNodeRows(sec, 0))}</TableBody>
        </Table>

        <HStack justify="between" align="center">
          <HStack gap={2} align="center">
            <StatusDot variant={tallied ? 'success' : 'error'} label={tallied ? 'Tallied' : 'Difference'} />
            <Text type="label" weight="semibold" hasTabularNumbers>
              {tallied
                ? 'Balance Sheet Tallied · Equity & Liabilities == Assets'
                : `Difference: ₹${formatIndianNumber(diffCy, 2)}`}
            </Text>
          </HStack>
          <Text type="supporting" color="secondary">
            Exact Decimal
          </Text>
        </HStack>

        {stmt.pending_ca_review?.children?.length ? (
          <Banner
            status="warning"
            title="Pending CA Classification"
            description={`${stmt.pending_ca_review.children.length} unclassified group(s) — review in Unclassified Ledgers on the left.`}
          />
        ) : null}
      </VStack>
    </Card>
  );
}
