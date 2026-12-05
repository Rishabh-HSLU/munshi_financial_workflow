
# Project Rules

## Folder tree

```text
AGENTS.md
init.sh
feature_list.json
progress.txt
src/
├── ingest/
├── engine/
├── ai/
├── export/
└── api/
checks/
tests/
└── fixtures/
```

## Tooling

Run checks and tests with `./init.sh`. It uses `uv`; never use `pip`. PDF ingestion also requires Poppler's `pdftotext` utility.

## AI Provider Configuration

The AI gateway uses Cohere's OpenAI-compatible API at `https://api.cohere.ai/compatibility/v1` by default. Configure `AI_API_KEY` in an ignored local `.env` file (never commit real keys). Model routing is feature-specific: F3 scanned-PDF OCR uses `AI_MODEL_F3` (default `command-a-vision-07-2025`); F6 Schedule III mappings and adjustment purposes use `AI_MODEL_F6` (default `command-a-plus-05-2026`). If a feature-specific variable is unset, routing falls back to `AI_MODEL`, then that feature's default. Set `USD_TO_INR_RATE` for live-call cost accounting. `.env.example` documents the variable names with a placeholder key.

## Session 2+ loop

1. Read `progress.txt`; build one feature from `feature_list.json`.
2. Verify with `./init.sh`; flip that feature's `"passes": true` when complete.
3. Commit the change and log the result to `progress.txt`.

## Feature Mode Rule

- Read the feature's `mode` in `feature_list.json` before writing code.
- The mode defines the target prototype architecture: deterministic, probabilistic, or hybrid.
- Deterministic features must never call models or use heuristics where exact rules exist.
- Probabilistic and hybrid features must isolate AI calls inside `src/ai/` and pass their output through a deterministic validator in `src/engine/`.

## Hard boundaries

- `src/engine/` must never import from `src/ai/`.
- Every Balance Sheet build must prove Assets = Liabilities + Equity before exporting.
- Every adjusting entry (Depreciation, Accruals/Provisions, Deferred Tax) must have a non-empty written purpose.
- Never commit `.xlsx`, `.xls`, `.pdf`, or `.csv` files outside `tests/fixtures/`.

## Feature 1 Guide: Canonical Trial Balance schema

- `src/engine/` owns the canonical Trial Balance schema: Header (entity info, FY dates) and Ledger Account Lines (Current Year + optional Previous Year). No adjusting entries yet.
- **Sensor 1 (No Floats):** All money fields must use exact fixed-point decimals; raw floats must fail immediately.
- **Sensor 2 (Trial Balance Equality):** Total Current Year debits must equal total credits (and same for Previous Year when present), failing loudly on any ₹0.01 mismatch.
- **Sensor 3 (Audit Trail):** Every ledger line must include a non-empty `source_doc_id` and a timezone-aware timestamp.

## Feature 2 Guide: Excel Trial Balance reader

- `src/ingest/` owns the Excel Trial Balance reader, outputting the canonical Trial Balance schema from `src/engine/`. All sample `.xlsx` test files must live inside `tests/fixtures/`.
- **Sensor 1 (No Parent-Group Double Counting):** When a sheet contains parent group subtotals above child ledgers, ingest only the leaf ledgers so grand totals never double.
- **Sensor 2 (Indian Numbering & Dr/Cr Parsing):** Parse lakhs/crores commas, inline Dr/Cr tags, separate Debit/Credit columns, and blanks/dashes into exact fixed-point decimals with zero floats.
- **Sensor 3 (Header Clutter Resilience):** Automatically skip top banner rows (company name, address, date) and bottom footers/grand totals, while attaching `source_doc_id` and a timezone-aware timestamp to every line.
- **Sensor 4 (Legacy .xls Support):** Parse legacy `.xls` fixtures from `tests/fixtures/` as cleanly as `.xlsx` fixtures.
- **Sensor 5 (Closing-Balance-Only Extraction):** When a sheet has Opening Balance, Transactions, and Closing Balance columns, ingest only Closing Balance and ignore Opening Balance and Transactions.
- **Sensor 6 (Opening-Difference Flagging):** If a Trial Balance contains a “Difference in Opening Balances” row, flag or reject it loudly instead of treating it as a normal account.

## Feature 3 Guide: PDF Trial Balance reader

- `src/ingest/` owns the PDF Trial Balance reader and outputs the canonical Trial Balance schema from `src/engine/`. PDF ingestion requires Poppler's `pdftotext` utility.
- **Sensor 1 (No Carry-Forward or Totals Pollution):** Exclude C/F, B/F, Page Total, and Grand Total rows from ledger lines.
- **Sensor 2 (Wrapped Account Names):** Merge account names that wrap across PDF text lines before interpreting their amounts.
- **Sensor 3 (Closing Balance, Leaf Ledgers, and Audit Metadata):** Extract only Closing Balance amounts, exclude parent-group subtotals, and attach a non-empty `source_doc_id` and timezone-aware timestamp to every ledger line.
