# Phase A UI blueprint

These seven decisions are locked. F15a is Subset 1: the shell and smart defaults.
The remaining Phase A interactions guide later subsets; they do not activate F15a.

1. **Drop to preview, zero upfront forms.** Use one drop zone for .xlsx/.xls/.pdf.
   Derive `source_doc_id` from the filename. Infer FY and entity from the document;
   otherwise use the current Indian FY (April–March, Asia/Kolkata) and Proprietorship
   as editable provisional defaults. Label assumptions for CA attention. Never block
   upload on source ID, FY, entity name or entity selection.
2. **Overleaf split-screen.** Left: an interactive financial statement. Right:
   a live, unwatermarked PDF preview with PDF and Excel download actions.
   Keep both panes visible on desktop; retain access to both on narrow screens.
3. **Quiet summary strip.** Say “N items need your attention” at the top, using
   Indian CA wording (FY, Trial Balance, ledger, year-end adjustment, CA review).
   Each attention item jumps to its statement line or relevant header badge.
4. **Click to edit in place.** Editable header badges expose FY/entity/layout;
   ledger rows expose reclassification; `+ Year-End Adjustment` opens a balanced
   journal editor requiring a written purpose. Preserve source audit metadata.
5. **Two refresh speeds.** Recompute Left numbers instantly after edits. Default
   to one-click `Refresh PDF`; offer an `Auto-refresh PDF` toggle, initially off.
   Show when the PDF is stale and replace it after a successful refresh.
6. **Expanded grouped attention list.** Show expanded groups with sub-lists using
   `What · Why · 1-Click Fix`. Use deterministic explanation templates plus F6
   rationale where available. CA approval remains explicit for suggested changes.
7. **Immediate preview, automatic Final eligibility.** Generate the live,
   unwatermarked preview immediately after drop and ingestion, even during review.
   Auto-unlock Final when all attention items are resolved and deterministic
   reconciliation/finalization gates pass. Opening differences remain rejected.

Preview and downloaded PDF/Excel files carry no visual review watermark. Review
status lives in the UI ("N items need your attention") and JSON response metadata.
Preserve hard Opening Difference rejection, deterministic Assets = Liabilities +
Equity checks, draft quarantine reconciliation and metadata, and final export gates.
Final exports still require resolved quarantine.

## Warm-Stone UI + 422 CA Review Cockpit (active)

The shipped UI is the 2-page Warm-Stone interface in `src/api/static/`
(page 1: multi-client dashboard; page 2: workspace with draggable split
pane), superseding the Phase A ``data-testid`` shell for the fast GUI
sensor. Shell identity is by element id in `index.html` (`appRoot`,
`navDashboardBtn`, `navWorkspaceBtn`, `fileUploadInput`, `costPill`,
modal/toast containers); workspace panes are rendered by `app.js`.

On `POST /ingest` HTTP 422, a `needs_ca_review` `review_draft` opens the
CA Review Cockpit: editable, amber-highlighted flagged rows on the left
(exact `Decimal` Dr/Cr totals, one side per row) beside the source PDF on
the right, with page jump and `Confirm & Compile` enabled only when the
rows balance exactly. A `hard_integrity_block` draft (e.g. Opening
Difference) never opens the cockpit; it shows an integrity-block modal.
Failed uploads retain prior jobs on the dashboard. The retired F15a/F15b/
F15c and Phase-3 ``data-testid`` hook contracts below are retained only as
the gated Chrome-legibility history in `checks/check_ui_legibility.py`;
the fast sensor in `checks/lint_gui_contract.py` enforces routes, literal
workflow targets, offline assets, and stateless imports.

## F15a objective and fast contract

F15 stays passing. F15a is active, deterministic and `passes: true`, with its shell
contract enforced on every offline validation. Its scope is one drop zone, editable smart FY/entity defaults,
the two-pane shell, live PDF preview, refresh controls and PDF/Excel downloads.

The active fast sensor requires these exact `data-testid` attributes
on real markup elements in `src/api/static/` (HTML or JavaScript templates):

| Hook | Element contract |
| --- | --- |
| `drop-zone` | Single upload/drop container or file input |
| `statement-pane` | Left interactive statement container |
| `pdf-preview` | Right PDF preview `iframe` |
| `refresh-pdf` | `button` for Refresh PDF |
| `auto-refresh-pdf` | Checkbox input or element with `role="switch"` |

No manual `source_doc_id` input may have the HTML boolean `required` attribute.
The fast sensor checks structural hooks and this upload constraint; behavioral
acceptance (defaults, live preview, downloads and export gates) uses UI/API
verification. The Chrome legibility sensor also checks that `#status` and visible
sticky/fixed footers do not overlap either pane's bounding box, initially or after
upload; offline regression tests cover its acceptance rules. Existing F15 boundary
checks stay active.

## F15b objective and gated contract

F15b is deterministic and active (`passes: true`). Decisions #3 and #6 require
an attention count strip and expanded grouped sub-lists with What · Why · 1-Click
Fix text. Each fix jumps to a statement line or relevant header badge and moves
keyboard focus to that target (use `tabindex="-1"` for non-focusable targets).

| Hook | Element contract |
| --- | --- |
| `attention-strip` | Unique `div`, `section`, `aside`, `header` or `p` showing the attention count |
| `attention-list` | Unique `div`, `section`, `aside`, `ul` or `ol` containing expanded groups and their sub-lists |

The fast GUI sensor requires these hooks only when F15b passes. Chrome checks
activate with `--strict-f15b` or F15b passing: both hooks must be visible after
upload, groups must expose expanded lists, and each item must include What, Why
and a 1-Click Fix link or button. Fix controls use `href="#target-id"` or
`data-target="target-id"`. The sensor selects a target outside the viewport,
clicks its fix, and verifies scrolling, visibility and keyboard focus. It also
clicks Refresh PDF and requires a new, loaded PDF, verifies Auto-refresh starts
off, toggles it on, edits the entity-name badge and requires automatic PDF
replacement, then toggles it off. The default Chrome run enforces active F15a and F15b checks. New audit requirements remain gated by F15b-audit, independently of the passing F15b baseline.

## Active audit hardening and Decision #4

F15b-audit is active (`passes: true`); `--strict-f15b-audit` also previews it
in Chrome and offline regressions. Preview gated Node tests with
`OVERNIGHT_PREVIEW_FEATURE=15b-audit uv run python -m unittest discover -s tests -p test_pending_ui_audit.py`. Traverse all nested `pending_ca_review.children`
(at least three levels); preserve each leaf reason even for approved mappings.
CA-visible generated explanations must not expose F6, deterministic compiler,
quarantine or abnormal_sign. Keep ledger names verbatim. Jump targets require
`tabindex="-1"`, visibility and actual keyboard focus. After a rejected `/ingest`,
retain the previous statement, mappings, PDF and controls; the next valid upload
must succeed without reload.

F15c is active (`passes: true`); static and Chrome gates run by default.
`--strict-f15c` remains available for explicit previews.
Expose real markup hooks: `edit-fy`, `edit-entity`, `edit-layout` (buttons),
`edit-ledger` (one button per ledger), `add-year-end-adjustment` (button labelled
`+ Year-End Adjustment`), `adjustment-editor` (dialog/form/section),
`adjustment-purpose` (input/textarea), `adjustment-lines` (textarea of journal-line JSON), `save-adjustment` and `cancel-adjustment`
(buttons). Hidden editor hooks may occur once before opening. Edit buttons use `aria-controls` for their editor container; Escape closes temporary editors and restores opener focus; ledger rows remain visible. Badge/ledger clicks
must open and focus the corresponding editor. A blank purpose or unbalanced entry
cannot save; cancel changes nothing. A balanced purposeful entry saves once,
updates numbers, retains source IDs/timestamps, and marks the PDF stale with
Auto-refresh off. Enter/Space must work on edit controls.

Track 6 uses live local ASGI and Chrome CDP, always with the mock provider. It
covers the fast repository fixtures, including explicit expected rejections, at
INR 0; the heavy backtest corpus and git-ignored corpora stay with the F11
backtest and the `any_file_e2e` eval (OCR-cached). Track 6 is active and runs
during init; `--strict` also runs it. Results distinguish accepted inputs from
explicit expected refusals. Missing mock OCR transcriptions prove safe refusal
only; no successful OCR coverage is claimed.

## Phase 3 sprint objectives

These four objectives are pending (`passes: false`) and each activates only on its
own catalog flag. They are tracked in `feature_list.json` as
`phase3-f6-batching`, `phase3-stage2-output-cap`, `phase3-multitab-excel-e2e`, and
`phase3-functional-ui`.

1. **F6 batching + keyword fast-path** (`phase3-f6-batching`, hybrid). Batch and cap
   the F6 ledger context, add a deterministic keyword fast-path ahead of the model,
   retry with backoff inside the 120 s read window, book known billed usage on
   timeout, and send an explicit `max_output_tokens` on every live call. Verify with
   targeted `checks.evals --case` runs plus `./init.sh`.
2. **Stage 2 output cap + Stage 2/3/4 digital/scanned fixes**
   (`phase3-stage2-output-cap`, hybrid). Every live `call_ai` site sends an explicit
   `max_output_tokens`; the content-addressed Stage 2 schema cache is shared across
   trials; and Stage 2/3/4 projection and repair are fixed for digital (TB002-class)
   and scanned (TB020clean/TB029clean-class) documents so hard files no longer fail
   closed. Stage 1 and Stage 3 stay strictly AI/Cohere-free. The `lint_ai_usage`
   sensor enforces the cap debt: while this flag is pending it fails on any new
   uncapped `call_ai` site, and once the flag passes it requires zero.
3. **Multi-tab Excel E2E** (`phase3-multitab-excel-e2e`, deterministic). Select the
   populated Trial Balance worksheet across multi-sheet `.xlsx`/`.xls` workbooks and
   drive `/ingest -> /compile -> /export` through the `any_file_e2e` suite, retaining
   the explicit rejection contract for workbooks that contain no input Trial Balance.
4. **Functional UI** (`phase3-functional-ui`, deterministic). Ship an actionable 422
   recovery panel, 1-click statement/working-notes tabs, and a live diagnostics bar
   (stage / route / latency / cost). Superseded by the Warm-Stone ids and 422 CA Review Cockpit above
   (the `data-testid` hooks below are the retired Phase-3 draft):

   | Hook | Element contract |
   | --- | --- |
   | `recovery-panel` | `div`, `section`, `aside` or `form` explaining a rejected upload |
   | `recovery-retry` | `button` that re-opens the drop zone without a reload |
   | `tab-statement` | `button` selecting the interactive statement view |
   | `tab-working-notes` | `button` selecting the working-notes view |
   | `working-notes-pane` | `div`, `section` or `aside` container for working notes |
   | `diagnostics-bar` | `div`, `section`, `aside` or `header` showing live diagnostics |
   | `diagnostics-stage` | element showing the current pipeline stage |
   | `diagnostics-route` | element showing the active API route |
   | `diagnostics-latency` | element showing the last request latency |
   | `diagnostics-cost` | element showing the running F12 cost |

   The static sensor and Chrome checks activate only when `phase3-functional-ui`
   passes; rejected `/ingest` calls must retain the previous statement, mappings and
   PDF until the next valid upload succeeds without a reload.
