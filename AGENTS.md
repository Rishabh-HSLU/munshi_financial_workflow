```text
handoff_state.json
checks/
├── __init__.py
├── __main__.py
├── audit_diff.py
├── backtest.py
├── backtest_failures.py
├── check_convergence.py
├── check_ui_legibility.py
├── check_ui_stress.py
├── evals/
│   ├── __init__.py
│   ├── __main__.py
│   ├── books_triage_eval.py
│   ├── books_triage_golden.json
│   ├── datalab_bakeoff.py
│   ├── entity_decision_eval.py
│   ├── entity_decision_golden.json
│   ├── f6_decision_eval.py
│   ├── f6_decision_golden.json
│   ├── graduate.py
│   ├── ocr_cache.py
│   ├── rsi_loop1_eval.py
│   ├── run_blind_benchmark.py
│   ├── runner.py
│   ├── stage_a_eval.py
│   ├── graders/
│   │   ├── __init__.py
│   │   └── pdf_e2e.py
│   └── suites/
│       ├── __init__.py
│       ├── any_file_e2e.py
│       ├── base.py
│       └── pdf_e2e.py
├── lint_adjustments_sensor.py
├── lint_agent_docs.py
├── lint_ai_boundary.py
├── lint_ai_routing.py
├── lint_ai_usage.py
├── lint_artifact_locations.py
├── lint_backtest_isolation.py
├── lint_books_imports.py
├── lint_engine_imports.py
├── lint_export_imports.py
├── lint_f6_suggestions.py
├── lint_feature_modes.py
├── lint_gui_contract.py
├── lint_hybrid_ingestion.py
├── lint_output_hygiene.py
├── lint_pdf_ai_sensor.py
├── lint_repo_hygiene.py
├── lint_secret_hygiene.py
├── lint_sensor_immutability.py
├── lint_suspense_validator.py
├── lint_trial_balance_sensors.py
├── overnight_gate.py
├── rsi_loop2_runner.py
├── run_ratchet_loop.sh
├── statutory_cases.py
├── statutory_excel.py
├── statutory_gate.py
├── statutory_layout.py
├── statutory_pdf.py
├── statutory_vectors.py
├── validate_books_oracles.py
└── validate_handoff_state.py
datasets/
docs/
└── references/
    ├── STATUTORY_BLUEPRINT.md
    ├── UI_BLUEPRINT.md
    ├── balance_sheet_ref.png
    ├── LOOP_OBJECTIVES.md
    └── hybrid_ingestion_v2.md
frontend/
reports/
src/
├── credit_spread_router.py
├── ai/
│   ├── __init__.py
│   ├── balance_sheet.py
│   ├── entity_decision.py
│   ├── gateway.py
│   ├── triage.py
│   ├── table_ocr.py
│   └── json_response.py
├── api/
│   ├── __init__.py
│   ├── main.py
│   └── static/
├── books/
│   ├── cma/
│   │   ├── __init__.py
│   │   ├── models.py
│   │   ├── engine.py
│   │   └── excel.py
│   ├── __init__.py
│   ├── models.py
│   ├── ledger.py
│   ├── closing.py
│   ├── schedules.py
│   ├── snapshot.py
│   ├── reconcile/
│   │   ├── __init__.py
│   │   ├── bank_loan.py
│   │   └── tax_statutory.py
│   └── bridge.py
├── engine/
│   ├── adjustments.py
│   ├── balance_sheet.py
│   ├── cash_flow.py
│   ├── entity.py
│   ├── suspense_validator.py
│   └── trial_balance.py
├── export/
│   ├── __init__.py
│   ├── horizontal.py
│   ├── presentation.py
│   └── renderers.py
├── ingest/
│   ├── __init__.py
│   ├── excel_trial_balance.py
│   ├── pdf_trial_balance.py
│   ├── stage1_geometry.py
│   ├── stage2_schema.py
│   ├── stage3_reconcile.py
│   ├── stage4_repair.py
│   ├── html_table_geometry.py
│   ├── stage_a_triage.py
│   ├── stage_b_hierarchy.py
│   ├── stage_b_columns.py
│   ├── stage_b_voting.py
│   ├── stage_b_solver.py
│   ├── rsi_loop1.py
│   └── stage4_vision_extractors.py
└── schema.py
tests/
├── test_books_cma.py
├── test_books_reconcile.py
├── test_books_triage.py
├── test_books_triage_ui.py
├── test_stage00_ui_flow.py
└── fixtures/
    ├── triage_golden.json
    └── backtest/
        └── README.md
```
## Workflow
- Stage 00 Door 2 uses Close Books (Skip Tally) on Clients. Download the JSON template from `GET /api/books/sample/{entity_type}`, replace the books, mappings, reconciliation evidence and CMA years, then upload. `POST /api/books/close-and-compile` requires approval or a client query for each discrepancy. Only approved vouchers post. Verify all five entities and the Chrome downloads offline with `PYTHONPATH=. uv run python -m unittest tests.test_stage00_ui_flow`.
- Piece 7 serves POST `/api/credit/spread` and `/api/credit/spread/excel`. Supply consecutive years, exact INR strings, tangible assets and separate short-term bank debt. Nayak uses the ₹5 crore working-capital limit. Form VI starts after the baseline year and requires reserves to roll forward by PAT less dividends. Undefined ratios are blank. Run `PYTHONPATH=. uv run python -m unittest tests.test_books_cma` with LibreOffice Calc.
- Stage 00-A uses exact Decimal postings. `src/books/schedules.py` reconciles eight schedules and `src/books/snapshot.py` transfers nominal balances and opens the next ledger. Run `PYTHONPATH=. uv run python -m unittest tests.test_books_core tests.test_books_schedules`.
- Stage 00-B returns one `ReconciliationException` per external discrepancy for Piece 5. Supply signed bank balances, one-based statement sequences and unpaid March 31 invoice amounts. Run `PYTHONPATH=. uv run python -m unittest tests.test_books_reconcile`.
- Stage 00-C Piece 5A uses `src.ai.triage.triage_exceptions` with one batched `gemini-decision-2` Decisions call (feature `BOOKS_TRIAGE`, budget `BOOKS_TRIAGE_DECISIONS_BUDGET_INR`, default ₹1) and a gateway ledger under `reports/`. Totals sum absolute differences. Pass original exceptions and explicit row or pattern edits to `apply_ca_decisions`. Approvals require head, head_side, counter_account and purpose. Row queries override batch approvals. Run `PYTHONPATH=. uv run python -m unittest tests.test_books_triage` offline. Only with live authorization use `PYTHONPATH=. uv run python -m src.ai.triage --live --k 3 --no-cache`. Piece 5B owns UI wiring.
- Stage 00-C Piece 5B adds `POST /api/books/triage` (HTTP 422 cockpit draft) and `POST /api/books/triage/apply` (balanced `Dr == Cr` vouchers + WhatsApp queries) plus the keyboard-first Warm-Stone 422 Triage Cockpit (`Enter`, direct-type override, `↑`/`↓`/`Tab`, `Ctrl+Shift+A` batch, `Alt+Q` query drawer, explicit Confirm & Post). Run `PYTHONPATH=. uv run python -m unittest tests.test_books_triage_ui` offline.
- F6 decision/calibration sensor: `checks/evals/f6_decision_eval.py` grades `suggest_head_mappings` on the immutable non-fast-path golden set `checks/evals/f6_decision_golden.json` (45 cases, 9 per entity type): clear-ledger head accuracy, ambiguous-ledger quarantine (false-auto-approve must stay 0%), sign-safety, and a 5-bin calibration summary. `uv run python checks/evals/f6_decision_eval.py --dry-run` is the offline integrity check (stays in the mock/offline gate); bare invocation is the live gate, capped by `--budget-inr` (default ₹2) via the gateway usage ledger.
- Books triage sensor (locked for the shipped `gemini-decision-2` path): `checks/evals/books_triage_eval.py` grades `src.ai.triage.triage_exceptions` on the immutable set `checks/evals/books_triage_golden.json` (24 cases: 12 clear / 8 ambiguous / 4 adversarial across `bank_cash`, `gst`, `tds_26as`, `msme_43bh`): clear exact-head/high-confidence accuracy >= 90%, ambiguous quarantine and adversarial safety 100% to `MANUAL_CA_REVIEW`/low with 0 false high-confidence calls, exact `amount_diff` and `auto_post_allowed=False` preserved, gateway INR spend tracked. `uv run python checks/evals/books_triage_eval.py --dry-run` is the offline integrity check; bare live invocation (default `--budget-inr 1.0`) fails if `triage_exceptions` rejects the configured non-Command-A model or fails closed (`gateway_unavailable`) in live mode.
- Entity decision sensor (locked before the `gemini-decision-2` ambiguous fallback): `checks/evals/entity_decision_eval.py` grades `POST /detect-entity` via TestClient on the immutable set `checks/evals/entity_decision_golden.json` (25 cases: 15 clear, 3 per entity type with no obvious name suffix but unmistakable Indian CA ledger clues, + 10 ambiguous generic/conflicting/prompt-injection): every case must fail deterministic `detect_entity()` with `ValueError`; live targets are clear exact `entity_type` (`ambiguous=false`) >= 90%, ambiguous == 100% `ambiguous=true` with 0 false auto-detections, spend <= `--budget-inr` (default ₹1). `uv run python checks/evals/entity_decision_eval.py --dry-run` is the offline integrity check; `--offline` forces mock mode (₹0, safe `ambiguous=true` fallback).
- Astryx CA Frontend (`frontend/`): React 19 + Vite + StyleX UI built with Meta Business Suite Precision (`munshi-meta` theme). Run `npm run dev` in `frontend/` alongside FastAPI on `:8000`, or `npm run build` to bundle `frontend/dist/` served at `/app`.
- Follow [the UI blueprint](docs/references/UI_BLUEPRINT.md): the shipped UI is the 2-page Warm-Stone dashboard/workspace with the 422 `review_draft` CA Review Cockpit (element-id shell, draggable split pane); the F15a/F15b/F15c and Phase 3 contracts there are gated-legibility history, while `checks/lint_gui_contract.py` is the fast offline contract. Catalog flags (`warm-stone-ui`, `patch3-422-ca-review`) track the shipped state. Loop objectives (3 safe end-states, locked targets, Bucket A->B->C triage): [LOOP_OBJECTIVES.md](docs/references/LOOP_OBJECTIVES.md).
- Use Python 3.13+, `uv`, and Poppler (`pdftotext` and `pdftoppm`). `./init.sh` (see Handoff cadence below) syncs dependencies and runs all sensors, unit tests, and the F11 backtest in mock mode.
- Read `progress.txt` and the feature's `mode` in `feature_list.json`. Verify one feature at a time, mark it passing in the catalog, record evidence in `progress.txt`, then commit.
- `tests/` holds the unit suite (`test_*.py`, run by `unittest discover`) plus `tests/fixtures/`. Keep the map current for project directories, `checks/` modules, and `src/` modules. Keep `.xlsx`, `.xls`, `.pdf`, and `.csv` fixtures under `tests/fixtures/`, external evaluation corpus/manifests under `datasets/` (`datasets/dev_corpus/` git-ignored), and generated artifacts (including `reports/ocr_cache/`) under git-ignored `reports/`, created on demand. Keep visual templates in `docs/references/`. Export only to flat `reports/backtest_drafts/<case_id>/statement-YYYY-MM-DD.pdf/.xlsx/.csv` paths; clear the case folder before each run. The Output Hygiene Sensor checks before and after offline validation.
## Handoff & init cadence
- `handoff_state.json` (root) is machine-checked by `checks/validate_handoff_state.py`: schema, regression lock (`reports/dev_regression_lock.json`), and global invariant commands fail closed. Never weaken it or its tests to pass.
- `./init.sh --startup` first (uv/tooling + sync + handoff validator); `./init.sh --probe` after edits (Ruff + targeted invariant/smoke tests, <2s, no sync); `./init.sh --gate` or bare `./init.sh` before commit (full offline suite + all sensors; `--strict` args still pass through).
- Stall Breaker: 2 consecutive flat `--probe` runs (same failure count, no reduction) = stop retrying that approach—record layer/nature/reason in `progress.txt` and change strategy or escalate; 3 identical failed retries = blocker, report and stop.
- Hypothesis Budget for `probabilistic` and `hybrid` features: list 2–3 distinct candidate approaches before tuning. State what evidence would distinguish the candidates. Record the selected approach and its measured eval delta before further tuning.
## Autonomy Level 2
- Start from `reports/backtest_latest.json` and its linked traces under `reports/debug/`. Use `reports/backtest_mock.json` for the offline baseline and `tests/fixtures/backtest/README.md` for corpus details.
- Diagnose from evidence and implement general fixes with deterministic regression tests. Keep backtest case IDs and entity and party names in fixtures or tests. Run `./init.sh`, record evidence in `progress.txt`, and commit each verified fix before any live rerun.
- Closure loop authorized from `abbfe90`: harness/docs first, then separate source commits; at most two live batches and INR 150 new Cohere spend, including F12 reservations. Run live iterations only with explicit authorization. Respect per-run and total budget caps, including F12 reservations. Stop when the target gate is met, two consecutive live iterations show no progress, or the remaining budget cannot fund another iteration.
## Hard boundaries
- Keep deterministic accounting and export code model-free. The engine never imports AI. Route provider calls through `src/ai/` and validate model output with deterministic rules. F1 uses exact Decimals and equal debits and credits for each supplied period. Every ledger line carries a source ID and timezone-aware timestamp.
- F2 and F3 retain leaf closing balances, skip headers, subtotals, and footers, and handle Indian number formats and Dr/Cr tags. F3 joins wrapped labels and tries Poppler text extraction before rendering pages for Vision fallback.
- Active ingestion is Stage A+B: Stage A (`stage_a_triage.py`, `stage1_geometry.py`) is deterministic/₹0 triage and geometry; Stage B (`stage_b_solver.py`, `stage4_vision_extractors.py`, `stage4_repair.py`) is the exact-Decimal solver plus Tier-1/Tier-2 Vision cascade (Patch 3/3A/3B), emitting HTTP 422 `review_draft` (`needs_ca_review` | `hard_integrity_block`). Follow [the hybrid ingestion v2 spec](docs/references/hybrid_ingestion_v2.md) (top note points to Stage A+B) for `ingest-v2-stage1` through `ingest-v2-stage4`; Stage 1 & Stage 3 stay strictly AI/Cohere-free and `./init.sh` stays 100% offline.
- Stage B defaults to `datalab-auto` whenever `DATALAB_API_KEY` is set; an explicit `STAGE_B_EXTRACTOR` still wins, otherwise `auto`. RSI Loop 1 (`src/ingest/rsi_loop1.py`) runs only after every Stage B tier fails, proposes structural roles via `gemini-decision-2` (feature `RSI_LOOP1`), and accepts a repair only on an exact Decimal tie-out with amounts, names and page citations preserved; every attempt appends one PII-free record to the Loop 2 failure queue under `reports/`.
- Reject unreconciled opening differences in draft and final flows. Require a written purpose for every adjustment. Prove Assets = Liabilities + Equity for final statements and reconcile draft quarantine before export.
## AI configuration
- `src/ai/` reads environment variables and does not auto-load `.env`. FastAPI loads missing `AI_*` settings and `USD_TO_INR_RATE` from the project-root `.env` at startup, skipping the file when `AI_PROVIDER=mock`. Keep secrets in the environment or git-ignored `.env`. Live calls require `AI_BASE_URL`, `AI_API_KEY`, a positive Decimal `USD_TO_INR_RATE`, and configured token rates. The built-in chat rates use Command A benchmarks; `gemini-decision-2` Decisions calls cost USD 0.10 per million input tokens on their own ledger. See `.env.example` for the Cohere compatibility URL and default models.
- Routing checks `AI_MODEL_F3` or `AI_MODEL_F6`, then `AI_MODEL`, then the feature default. Set `AI_USAGE_LEDGER` to a path under `reports/` for standalone calls. `./init.sh` unsets every inherited `AI_MODEL*`/`AI_BASE_URL*`/`AI_API_KEY*` variable and pins `AI_USAGE_LEDGER` under `reports/` so offline runs never spend or write a root ledger; `checks/backtest.py` bounds `gemini-3.5-flash-lite` at its verified 1,048,576 input tokens.
## Statutory craft gates
- Active appropriation/cash-flow gates: `uv run python -m checks.overnight_gate --strict pl-appropriation` or `--strict cash-flow`. Track 6: `uv run python -m checks.check_ui_stress --strict` (mock AI, live local ASGI/Chrome). F13 is parked. F14a covers entity detection, LLP and vertical exports. F14b follows F14a and makes horizontal the default for partnerships and proprietorships.
- Use `./init.sh --strict 14a` or `./init.sh --strict 14b` for a preview, or `./init.sh --strict` for both. Passing catalog flags activate their gates on every run. Strict workbook checks require LibreOffice Calc. Follow [the statutory blueprint](docs/references/STATUTORY_BLUEPRINT.md). Exercise the public compile/export flow and keep synthetic case construction in the harness.
## Convergence and circuit breaker
- For F14a/F14b, run `uv run python checks/check_convergence.py 14a` or `14b`; continue fixing until it exits 0 and rendered PNGs match `docs/references/` and the statutory blueprint. Do not stop after partial commits.
- Commit harness changes separately before editing `src/`; the Sensor-Immutability Guard rejects mixed uncommitted changes.
- Break the loop only when the exact same failing assertion repeats for three iterations with zero reduction in failure count; log its layer, nature, and reason in `progress.txt`. Live budget limits still apply. Keep `progress.txt` under 45 lines: Current State and only four recent milestones.
- Fast craft loop: `uv run python checks/check_convergence.py 14a --entity company` (or `14b --entity partnership`); optional `--layout vertical|horizontal|default` narrows exports and retains all PDF pages as PNGs. Full pre-commit gate: run default `./init.sh`; fast previews never replace it.
- Before human UI review, run `uv run python checks/check_ui_legibility.py` (installed `google-chrome`, mock provider). Use `--tb tests/fixtures/<workbook>.xlsx` to override the fixture and `--strict-f15a` to preview the shell gate; F15a/F15b passing enables their contracts automatically; `--strict-f15b-audit` and `--strict-f15c` preview pending subsets. Inspect `reports/ui_legibility/trace.json`, structured `http.jsonl`, and both PNGs. The full offline gate tests the sensor without launching Chrome. `checks/run_ratchet_loop.sh` supports `--suite any_file_e2e`, an explicit `--budget INR`, and `--objective-queue`, which keeps a commit when `./init.sh` is green and either the suite score improves or a Phase 3 objective flips green without regressing the score.
