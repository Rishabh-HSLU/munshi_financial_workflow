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

F15b is deterministic and pending (`passes: false`). Decisions #3 and #6 require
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
replacement, then toggles it off. The default Chrome run retains F15a checks.
