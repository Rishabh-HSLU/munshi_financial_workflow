/**
 * Strict Indian Chartered Accountant terminology layer.
 * Translates internal API/compiler terms (HTTP 422, Triage, F6, quarantine,
 * deterministic compiler, abnormal_sign) into CA-friendly wording while
 * preserving verbatim client ledger account names.
 */

const JARGON_REPLACEMENTS: ReadonlyArray<readonly [RegExp, string]> = [
  [/\bHTTP\s*422\b/gi, 'Pending CA Verification'],
  [/\b422\b/g, 'Pending CA Verification'],
  [/\bbooks[- ]triage\b/gi, 'Audit Queries'],
  [/\btriage\b/gi, 'Audit Queries'],
  [/\bF6\b/gi, 'Classification Suggestion'],
  [/\bdeterministic compiler\b/gi, 'statement verification checks'],
  [/\bquarantine\b/gi, 'pending CA review'],
  [/\babnormal_contra_sign\b/gi, 'unexpected contra balance sign'],
  [/\babnormal_sign\b/gi, 'unexpected balance sign'],
  [/\bneeds_ca_review\b/gi, 'Pending CA Verification'],
  [/\bhard_integrity_block\b/gi, 'Trial Balance Integrity Block'],
];

function scrubSegment(segment: string): string {
  let result = segment;
  for (const [pattern, replacement] of JARGON_REPLACEMENTS) {
    result = result.replace(pattern, replacement);
  }
  return result;
}

/**
 * Scrub internal engineering jargon from CA-visible messages while keeping
 * every client ledger name intact verbatim.
 */
export function caWording(text: string | null | undefined, ledgerNames: readonly string[] = []): string {
  const input = String(text ?? '');
  if (!input) return '';
  const sorted = [...new Set(ledgerNames.filter(Boolean))].sort((a, b) => b.length - a.length);
  if (!sorted.length) return scrubSegment(input);

  let rest = input;
  let out = '';
  let buf = '';
  while (rest) {
    const hit = sorted.find((name) => rest.startsWith(name));
    if (hit) {
      out += scrubSegment(buf) + hit;
      buf = '';
      rest = rest.slice(hit.length);
    } else {
      buf += rest[0];
      rest = rest.slice(1);
    }
  }
  return out + scrubSegment(buf);
}

export const VISIBLE_STATUS_COPY = {
  ready: 'Final Ready',
  needs_review: 'Needs CA Review',
  ca_review: 'Pending CA Verification',
  blocked: 'Integrity Block',
  processing: 'Verifying Statements',
} as const;

export const VISIBLE_WORKFLOW_COPY = {
  clientsNav: 'Clients',
  workspaceNav: 'Finalization Workspace',
  queriesNav: 'Audit Queries',
  unclassifiedTab: 'Unclassified Ledgers',
  adjustmentsTab: 'Year-End Adjustments',
  settingsTab: 'Settings',
  signoffTab: 'Sign-Off & Export',
  clientQueryList: 'Client Query List (WhatsApp Ready)',
  confirmVerification: 'Confirm & Compile Statements',
  confirmQueries: 'Confirm & Post Approved Vouchers',
} as const;

export const FORBIDDEN_CA_TERMS_RE = /\b(?:422|triage|F6|quarantine|deterministic compiler|abnormal_sign|abnormal_contra_sign)\b/i;
