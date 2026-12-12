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
