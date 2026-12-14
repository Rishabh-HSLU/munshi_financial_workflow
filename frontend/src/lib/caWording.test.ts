import { describe, expect, it } from 'vitest';
import {
  caWording,
  FORBIDDEN_CA_TERMS_RE,
  VISIBLE_STATUS_COPY,
  VISIBLE_WORKFLOW_COPY,
} from './caWording';

describe('Indian CA terminology enforcement', () => {
  it('scrubs internal engineering jargon from messages', () => {
    const cleaned = caWording(
      'HTTP 422 books-triage failed F6 deterministic compiler quarantine abnormal_sign',
    );
    expect(cleaned).not.toMatch(FORBIDDEN_CA_TERMS_RE);
    expect(cleaned).toContain('Pending CA Verification');
    expect(cleaned).toContain('Audit Queries');
    expect(cleaned).toContain('Classification Suggestion');
    expect(cleaned).toContain('statement verification checks');
    expect(cleaned).toContain('pending CA review');
    expect(cleaned).toContain('unexpected balance sign');
  });

  it('preserves client ledger names verbatim even if they contain internal words', () => {
    const ledgerName = 'F6 quarantine abnormal_sign';
    const message = `${ledgerName}: deterministic compiler quarantine abnormal_contra_sign`;
    const result = caWording(message, [ledgerName]);
    expect(result.startsWith(ledgerName)).toBe(true);
    expect(result).not.toContain('deterministic compiler');
    expect(result).not.toContain('abnormal_contra_sign');
  });

  it('never exposes forbidden terms in visible status or workflow labels', () => {
    const allVisibleCopy = [
      ...Object.values(VISIBLE_STATUS_COPY),
      ...Object.values(VISIBLE_WORKFLOW_COPY),
    ];
    for (const label of allVisibleCopy) {
      expect(label).not.toMatch(FORBIDDEN_CA_TERMS_RE);
    }
  });
});
