# Loop Objectives — Safe End-States, Locked Targets, Triage Buckets
Every dev-corpus PDF must land in exactly one safe end-state: no crashes,
no silent wrong totals, no partially-wrong "best effort" numbers.
## The 3 safe end-states
1. `auto_verified`: success; exact `Decimal` Dr == Cr == printed GT.
2. `hard_integrity_block` (422 `review_draft`): fail-closed integrity
   blockers (opening difference; truncated PDF starting Brought Forward).
3. `needs_ca_review` (422 `review_draft`, <= 5 flagged rows): CA resolves
   pinned rows side-by-side with the PDF. Never relax to force a pass.
## Locked targets (dev_corpus, 28 PDFs)
- Regression 100% on `reports/dev_regression_lock.json` (locked PDFs).
- pass@1 >= 23/28 (82%+); pass^3 >= 21/28 (75%+, uncached `--no-cache`
  k=3 trials — no reused OCR/AI disk cache).
- Safe End-State 28/28 (zero crashes/silent wrong totals).
- CA-Review <= 18% (<= 5/28 in `needs_ca_review`); digital ₹0/<2s/PDF.
- NO R&D sweep budget cap: log per-PDF ₹ cost and latency only.
## Triage buckets (fix in this order: A -> B -> C)
- Bucket A (deterministic/outage bugs): crashes, provider outages,
  timeouts, routing/cache faults. Fix first; deterministic, offline.
- Bucket B (OCR/table misses): extraction/solver tie-out misses on
  readable sources. Full freedom to improvise engineering fixes or plug
  in researched models; pause and ask the user for any new API key in
  `.env`, citing specific Bucket-B evidence (PDF, stage, ₹/latency).
- Bucket C (genuine source near-misses): source itself is slightly off
  or != printed total -> clean `needs_ca_review`; never relax `Decimal`
  math or special-case filenames.
## Evidence loop
- Manifest: `datasets/dev_corpus_manifest.json` (expected outcome/PDF);
  printed_total/min_rows omitted where not already known offline.
- Run: `reports/benchmark_extractors.py --k 3 --no-cache --manifest
  datasets/dev_corpus_manifest.json --regression-lock` (non-zero exit
  on any locked-PDF regression). Trials record safe_end_state,
  flagged_row_count, failure layer/nature/bucket/reason/cost_inr/latency_s.
- Keep `blind_holdout/` and `holdout_test/` untouched until final exam.

## Clean-TB Zero-Miss Mandate
All standard clean Indian TB layouts must auto-verify using exact Decimal math at
₹0 and under 2 seconds per PDF. Non-TB statements must abstain with
`MetadataSheetError` at ₹0 before provider routing. Every `needs_ca_review` must
pin at least one source row/control. Tier-2 structuring must switch away from an
exhausted Gemini 429 key rather than repeatedly consuming the same quota.
This is the engineering target; finite synthetic tests do not prove universal
coverage of arbitrary unseen documents or unbounded document sizes.

Research (2026-12-12; vendor documentation):
- [TallyPrime Trial Balance](https://help.tallysolutions.com/tally/trial-balance-tally/)
  exposes opening balances, transactions, net transactions, and closing balances
  through separate report options. It also supports group-wise, ledger-wise, and
  detailed views, so a parser must distinguish parent controls from leaf ledgers.
  [Tally.ERP 9 F12 configuration](https://help.tallysolutions.com/docs/te9rel52/Reports/Display_Financial_Statements/F12_Config_in_Trial_Balance.htm)
  independently documents opening, transactions, and closing views and the net
  debit/credit transaction option.
- [BUSY Trial Balance help](https://busy.in/faqs/final-results/trial-balance/1/)
  documents opening/closing and alphabetical/hierarchical detailed reports;
  [its split Dr/Cr guidance](https://busy.in/faqs/final-results/trial-balance/2/)
  makes a same-account two-sided balance a relevant parser case. The help also
  notes that zero-value vouchers may not appear, so a displayed zero-closing
  account must not be mistaken for an amount-bearing row.
- [Marg ERP's Trial Balance guide](https://care.margcompusoft.com/margerp/trail-balance/55912/1/How-to-view-trial-balance)
  describes the classic T-account format and drill-down from groups to details;
  [its account-group view](https://care.margcompusoft.com/margerp/trail-balance/151399/1/inftrees)
  supports hierarchical exports and duplicate leaf labels under different groups.
- [Zoho Books](https://www.zoho.com/in/books/kb/reports/can-i-view-the-trial-balance-report-with-opening-and-closing-balances.html)
  lets users add opening and closing balance columns to a date-range report,
  making column identity and period scope important.
- [SAP Business One Trial Balance](https://help.sap.com/docs/SAP_BUSINESS_ONE/68a2e87fb29941b5bf959a184d9c6727/45186aeec2f06c1ae10000000a1553f6.html?locale=en-us)
  documents optional opening balances, accumulated debit/credit balances, and
  local, system, and foreign currency values. Those columns cannot be summed as
  though they were one rupee balance.
- [TallyPrime's Trial Balance guide](https://help.tallysolutions.com/tally/trial-balance-tally/)
  says closing stock is not displayed in the Trial Balance, while the separate
  [Stock Summary](https://help.tallysolutions.com/track-your-inventory-stock-summary-tally/)
  and [Stock Group Summary](https://help.tallysolutions.com/track-your-inventory-stock-summary-tally/)
  reports contain inventory quantities, rates, and values. These are useful
  negative examples for deterministic document abstention.

The product docs establish configurable views and hierarchy; they do not claim
that every vendor emits every adversarial combination below. Spaced OCR labels,
wrapped labels, contra children, parentheses, and deliberately awkward control
rows are synthetic parser threats based on common text extraction and accounting
representations, not attributed vendor output.

Permanent adversaries in `tests/test_clean_tb_invariants.py` cover two-column,
net-closing four-column, six-column and horizontal T panels; blank closing GT
with transaction-only GT; partially spaced Grand Total, Carried Over, and Brought
Forward controls; cross-page parent/child rows and
wrapped labels; mixed-sign contra children; active zero closings; duplicate leaf
names and bold rows; Indian grouping, parenthesized negatives and Lakhs/Thousands;
P&L opening ledger inside TB; Balance Sheet, P&L, Stock-In-Hand, Stock Group
Summary, Party Ledger and Day Book abstention; review flags; quota fallback.
These are synthetic parser threats, not claims that every vendor emits every
format. Cross-page label stitching also remains covered by
`tests/test_stage_a_triage.py`. Generated PDFs live under `reports/` only.
