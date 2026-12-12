# Hybrid Ingestion v2 Architecture Specification

Authoritative Step 0 contract for the 4-stage unified Trial Balance ingestion pipeline across `.pdf` (digital and scanned), `.xlsx`, and `.xls` inputs. All implementation work must proceed sequentially across `ingest-v2-stage1` through `ingest-v2-stage4`, followed by `corpus-accounting` activation to zero skipped tests.

> **Active path (2026-12-12):** Stage A+B (`stage_a_triage.py`/`stage1_geometry.py` deterministic triage + `stage_b_solver.py` exact-Decimal solver with Tier-1/Tier-2 Vision cascade in `stage4_vision_extractors.py`/`stage4_repair.py`, Patch 3/3A/3B) is the shipped ingestion path behind `POST /ingest` (HTTP 422 `review_draft` CA review). This v2 document remains the reference contract for the Stage 1–4 boundaries below; new work follows Stage A+B.

## Core Boundaries & Invariants

- **Strict AI Isolation (Stages 1 & 3):** `src/ingest/stage1_geometry.py`, `src/ingest/stage3_reconcile.py`, `src/ingest/excel_trial_balance.py`, and any `stage1_*` / `stage3_*` symbols are purely deterministic (`₹0`) and **must never** import `src.ai`, `ai`, `cohere`, `openai`, `anthropic`, `httpx`, `requests`, `urllib`, `http.client`, `socket`, or `google.generativeai`.
- **Single AI Gateway (Stages 2 & 4):** All Cohere `Command A` calls (`command-a-plus-05-2026` / `command-a-vision-07-2025`) must route exclusively through `src/ai/gateway.py` (`call_ai`) with F12 `UsageRecord` metering and `CallPolicy` budget reservation/settlement. Direct `cohere` SDK imports outside `src/ai/` are forbidden.
- **Offline CI Guarantee:** `./init.sh` must remain 100% offline (`AI_PROVIDER=mock`, zero live HTTP/socket calls, `₹0` spend).
- **Exact Accounting & Fail-Closed:** Use exact `Decimal` arithmetic (`0` tolerance; never `float`), enforce `reject_opening_difference()` before subtotal elimination or balancing, and never synthesize balancing plugs. Never invent or cross-contaminate rows across pages or periods.

```text
Input (.pdf / .xlsx / .xls)
  │
  ▼
[Stage 1: ₹0 Per-Page (x, y) Geometry] ──► DocumentGeometry(pages, GeoRow + bbox + indent_x)
  │   (deterministic; NO AI/Cohere)
  ▼
[Stage 2: Schema & Header Mapping]     ──► ColumnSchema(table_start, closing intervals, metadata)
  │   (₹0 fast-path; Command A top-20-row fallback, cached offline)
  ▼
[Stage 3: Dedup & Exact Decimal Tie-Out] ─► TrialBalance (clean) OR Stage3FlagReport(FlaggedBoxes)
  │   (deterministic; Grand Total table_end; NO AI/Cohere)
  ▼
[Stage 4: Surgical Vision Crop Repair]  ──► <= 5 box crops/file ─► Stage 3 re-verification ─► TrialBalance / Fail-Closed Log
```

---

## Stage 1 — ₹0 Per-Page `(x, y)` Geometry (`src/ingest/stage1_geometry.py`, `mode: deterministic`)

Produce a uniform geometric representation (`DocumentGeometry`) with exact row bounding boxes across all supported file formats at **₹0** AI cost.

1. **Canonical Data Structures:**
   - `GeoToken(text, x0, y0, x1, y1, conf, source_kind)`: word/cell token in page coordinate space (PDF points for digital, rendered PNG pixels for scanned, `(col_idx, row_idx)` grid units for Excel).
   - `GeoCell(text, x0, y0, x1, y1, conf)`: horizontally adjacent token cluster inside a row.
   - `GeoRow(page_number, row_index, bbox, cells, indent_x)`: logical horizontal row with union bounding box `bbox = (x0, y0, x1, y1)` and leading-label horizontal indent `indent_x`.
   - `PageGeometry(page_number, width, height, source_kind, dpi, tokens, rows)`.
2. **Path A — Digital PDF (`pymupdf` + Stamp/Watermark Removal):**
   - Extract per-page words/spans via `pymupdf` (`fitz`) when a page has genuine vector text (not an image-only scan or invisible OCR overlay).
   - Remove rotated/diagonal stamp or watermark spans (`dir != (1, 0)`), oversized faint watermarks, non-table margin stamps/seals, and running page numbers outside table bounds.
   - Cluster remaining words into rows by overlapping vertical midpoint `y_mid` within `0.45 * median_line_height`, ordered by `x0`, preserving horizontal spacing so blank cells remain blank.
   - Merge wrapped multi-line particulars labels (label-only row at matching `indent_x` without closing numbers) into the associated row while expanding its union `bbox`.
3. **Path B — Scanned PDF (Poppler `pdftoppm` + Tesseract TSV):**
   - Trigger per page when selectable text is absent or sparse (`< 20` non-whitespace chars or image-dominated overlay).
   - Render page via `pdftoppm` (deterministic grayscale DPI, e.g., 220–300 DPI) so `GeoRow.bbox` maps 1:1 onto rendered PNG pixel coordinates for Stage 4 cropping.
   - Extract TSV tokens via local `tesseract ... --psm 6 tsv` (`₹0`). Drop border/speck artifacts (non-alphanumeric punctuation with low confidence) and cluster rows by `y_mid` across the full page width—ignoring Tesseract `block_num` splits caused by vertical column dividers.
4. **Path C — Excel Grid (`.xlsx` / `.xls`):**
   - Load worksheets via existing deterministic reader rules (`_workbook_rows` / `_select_workbook_rows` preserving 1900/1904 epochs, date-cell vs numeric serial distinction, and single-TB sheet selection).
   - Emit synthetic `(x0 = col, y0 = row, x1 = col + 1, y1 = row + 1)` tokens with `indent_x` derived from raw leading-space indentation so Stages 2 and 3 execute identically across Excel and PDF.

---

## Stage 2 — Schema & Header Mapping (`src/ingest/stage2_schema.py`, `mode: hybrid`)

Map Stage 1 geometric x-intervals onto semantic accounting columns and detect `table_start` and header metadata (`entity_name`, `fy_start`, `fy_end`, `closing_layout`).

1. **Output Contract (`ColumnSchema`):**
   - `table_start: tuple[int, int]` (`(page_number, row_index)` of the first data row).
   - `header_signature: tuple[str, ...]` and column x-intervals `(x_min, x_max)` for `particulars` and closing columns (`closing_dr`, `closing_cr`, or `closing_signed`, plus optional `opening_*`, `tx_*`, `unadjusted_*`, `adjustment_*`).
   - `layout`: `"closing_pair" | "signed_closing" | "adjusted_derived" | "single_amount"`.
   - `schema_source`: `"deterministic_fast_path" | "command_a_cached" | "command_a_live"`.
2. **₹0 Deterministic Header Fast-Path:**
   - Scan candidate 1–3 row header bands near the top of the first table page; normalize multi-row merged headings (e.g. `Particulars | Opening Balance | Transactions (Debit / Credit) | Closing Balance (Debit / Credit)`).
   - Resolve non-overlapping, monotonically increasing x-intervals for Particulars and Closing Balance (ignoring Opening/Transactions columns except when deriving missing Adjusted Closing columns).
   - Verify data-row numeric/Dr-Cr alignment against the inferred closing intervals. If unambiguous, emit `ColumnSchema` at **₹0** with zero AI calls.
3. **Cohere `Command A` Top-20-Row Fallback (Cached for Offline Tests):**
   - Invoked **only** when the deterministic fast-path fails (e.g., garbled OCR header, missing header captions, or ambiguous multi-pair layout).
   - Send strictly the first `<= 20` geometric rows (`page_number`, `row_index`, cell `(x0, x1, text)` grid, plus optional cropped header strip—never the full document) to Cohere `Command A` (`command-a-plus-05-2026` or configured model) via `src.ai.gateway.call_ai`.
   - Deterministically validate that returned column x-intervals map to non-overlapping Stage 1 intervals and parse closing amounts on sample rows.
   - Support content-addressed offline schema cache (keyed by SHA-256 of normalized top-20 rows) plus `AI_PROVIDER=mock` / `CallPolicy` so all automated tests and `./init.sh` stay `₹0` and offline.

---

## Stage 3 — ₹0 Deduplication, `Grand Total`-Anchored `table_end` & Exact `Decimal` Tie-Out (`src/ingest/stage3_reconcile.py`, `mode: deterministic`)

Project rows deterministically, anchor table termination at `Grand Total`, eliminate parent subtotals bottom-up, and verify exact `Decimal` equality at **₹0** AI cost.

1. **Deterministic Column Projection:**
   - Assign each Stage 1 `GeoCell` in rows `>= table_start` to its overlapping Stage 2 column x-interval (`particulars`, `closing_dr`, `closing_cr`, `closing_signed`). Blank closing cells **remain blank**; never shift subsequent columns left/up.
   - Drop repeated multi-page column headers matching Stage 2 `header_signature` and page furniture (`B/F`, `C/F`, `Brought Forward`, `Carried Over`, `Page Total`, `continued`).
   - Run `reject_opening_difference(account_name)` on every row **before** subtotal deduplication or balancing so any opening difference raises `OpeningDifferenceError` even if `0` or illegible.
2. **`Grand Total`-Anchored `table_end`:**
   - Identify the authoritative closing `Grand Total` (or final balanced `Total` footer aligned with Stage 2 closing x-intervals).
   - Anchor `table_end` at that row so trailing schedules, notes, post-total workings, and secondary period tables are excluded.
   - Extract `printed_grand_total: tuple[Decimal, Decimal] | None` verbatim as exact `Decimal`s (never computed from line items; ignored for single signed-closing columns lacking a Dr/Cr total pair).
3. **Bottom-Up Subtotal Deduplication:**
   - Quantize Stage 1 `indent_x` into relative indentation depths per table and apply bottom-up subtree deduplication (`_deduplicate_tally_subtotals` logic: known `_TALLY_GROUPS`, single-child/multi-child exact sum proof, and indentation-bounded mixed-side net proof).
   - Retain standalone balance-bearing groups that lack displayed children.
4. **Exact `Decimal` Tie-Out & `FlaggedBox` Emission:**
   - Parse amounts with exact `Decimal` (Indian grouping, `₹`/`INR`, `(negative)`, `Dr`/`Cr` validation; reject floats/scientific notation/`NaN`/conflicting `Dr`/`Cr` suffixes).
   - Verify exact equality: `sum(debit) == sum(credit)` AND (if `printed_grand_total` exists) `sum(debit) == printed_debit` and `sum(credit) == printed_credit`.
   - If clean -> return canonical `TrialBalance` (`F1` source ID + timezone-aware UTC timestamp).
   - If tie-out fails or cells are unparseable/low-confidence -> emit `Stage3FlagReport` containing exact discrepancy totals and **only** the suspect `FlaggedBox(kind, page_number, row_index, bbox, raw_text, reason)` items for Stage 4.

---

## Stage 4 — Surgical Vision Crop Repair (`src/ingest/stage4_repair.py`, `mode: hybrid`)

Repair Stage-3 flagged regions with tight Vision crops, re-verify deterministically, and fail closed with structured diagnostics.

1. **Hard Crop Budget (`<= 5` crops/file):**
   - `MAX_CROPS_PER_FILE = 5`. Stage 4 **never** submits full-page or whole-document Vision dumps.
   - Crop only the `bbox` of each Stage-3 `FlaggedBox` (with narrow vertical padding and an aligned column-header strip so `Closing Dr / Cr` column alignment is explicit).
   - If Stage 3 flags `> 5` boxes, rank deterministically: (1) unparsed/mismatched `Grand Total` anchor, (2) unparseable/non-numeric closing cells, (3) lowest OCR confidence or column-straddling tokens, (4) rows whose balance/difference matches the exact tie-out residual. If blockers exceed the 5-crop budget, fail closed without exceeding `5` calls.
2. **Gateway Execution & Deterministic Re-Verification:**
   - Route each crop request through `src.ai.gateway.call_ai` (`feature="F3"`, `command-a-vision-07-2025`, `response_format={"type": "json_object"}`), preserving F12 usage accounting and mock/offline testability.
   - Patch **only** the targeted `FlaggedBox` cells in the Stage 3 table; reject `OpeningDifferenceError`, invalid JSON, non-Decimal strings, conflicting `Dr`/`Cr` tags, or out-of-scope edits.
   - Re-run Stage 3 deterministic bottom-up deduplication, `Grand Total` check, and exact `Decimal` tie-out.
3. **Fail-Closed & Structured Failure Log:**
   - Never apply balancing plugs or approximate tolerances.
   - If the tie-out still fails after `<= 5` crops (or any Vision output fails validation), reject cleanly (`HTTP 422` at `/ingest`, preserving prior UI state) and emit a structured failure record:
     - `source_doc_id`, `stage` (`"stage4"`), `crop_count` (`<= 5`), `flagged_boxes` (`page_number`, `row_index`, `bbox`, `kind`, `reason`), `debit_sum`, `credit_sum`, `debit_minus_credit`, `printed_grand_total`, `debit_minus_printed`, `credit_minus_printed`, `repair_attempts`, and `rejection_reason`.

---

## Sequential Rollout & Sensor Enforcement

1. `ingest-v2-stage1` (`deterministic`, `passes: false`) — Stage 1 `(x, y)` geometry & stamp removal.
2. `ingest-v2-stage2` (`hybrid`, `passes: false`) — Stage 2 deterministic fast-path + cached Command A top-20 fallback.
3. `ingest-v2-stage3` (`deterministic`, `passes: false`) — Stage 3 dedup, `Grand Total` anchor & exact `Decimal` tie-out.
4. `ingest-v2-stage4` (`hybrid`, `passes: false`) — Stage 4 `<= 5` Vision crop repair, Stage 3 re-verification & fail-closed log.
5. `corpus-accounting` (`hybrid`, `passes: false`) — Final activation target eliminating the 3 pending skipped tests (`test_pending_corpus_accounting.py`) for 0 skips across the offline suite.

`checks/lint_hybrid_ingestion.py`, `checks/lint_feature_modes.py`, and `checks/lint_ai_boundary.py` enforce Stage 1 & Stage 3 AI/Cohere isolation and keep `./init.sh` 100% offline.
