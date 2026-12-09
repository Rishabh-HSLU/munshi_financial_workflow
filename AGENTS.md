# Project Rules

```text
.env.example
.gitignore
AGENTS.md
init.sh
feature_list.json
progress.txt
pyproject.toml
uv.lock
checks/
├── backtest.py
├── check_convergence.py
├── check_ui_stress.py
├── overnight_gate.py
├── check_ui_legibility.py
├── evals/
├── lint_sensor_immutability.py
├── lint_gui_contract.py
├── lint_hybrid_ingestion.py
├── lint_agent_docs.py
├── lint_output_hygiene.py
└── run_ratchet_loop.sh
datasets/
docs/
└── references/
    ├── STATUTORY_BLUEPRINT.md
    ├── UI_BLUEPRINT.md
    └── hybrid_ingestion_v2.md
reports/
src/
├── ai/
│   ├── __init__.py
│   ├── balance_sheet.py
│   ├── gateway.py
│   └── json_response.py
├── api/
│   ├── __init__.py
│   ├── main.py
│   └── static/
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
│   └── stage4_repair.py
└── schema.py
tests/
└── fixtures/
    └── backtest/
        └── README.md
```

## Workflow

- Follow [the UI blueprint](docs/references/UI_BLUEPRINT.md) for the locked Phase A decisions and active F15a/F15b/F15b-audit/F15c contracts; each activates only on its own catalog flag.

- Use Python 3.13+, `uv`, and Poppler (`pdftotext` and `pdftoppm`). `./init.sh` syncs dependencies and runs all sensors, unit tests, and the F11 backtest in mock mode.
- Read `progress.txt` and the feature's `mode` in `feature_list.json`. Verify one feature at a time, mark it passing in the catalog, record evidence in `progress.txt`, then commit.
- Keep the map current for project directories and `src/` modules. Keep `.xlsx`, `.xls`, `.pdf`, and `.csv` fixtures under `tests/fixtures/`, external evaluation corpus/manifests under `datasets/` (`datasets/dev_corpus/` git-ignored), and generated artifacts (including `reports/ocr_cache/`) under git-ignored `reports/`, created on demand.
- Keep visual templates in `docs/references/`. Export only to flat `reports/backtest_drafts/<case_id>/statement-YYYY-MM-DD.pdf/.xlsx/.csv` paths; clear the case folder before each run. The Output Hygiene Sensor checks before and after offline validation.

## Autonomy Level 2

- Start from `reports/backtest_latest.json` and its linked traces under `reports/debug/`. Use `reports/backtest_mock.json` for the offline baseline and `tests/fixtures/backtest/README.md` for corpus details.
- Diagnose from the evidence and implement general fixes with deterministic regression tests. Keep backtest case IDs and entity and party names in fixtures or tests.
- Run `./init.sh`, record evidence in `progress.txt`, and commit each verified fix before any live rerun.
- Closure loop authorized from `abbfe90`: harness/docs first, then separate source commits; at most two live batches and INR 150 new Cohere spend, including F12 reservations.
- Run live iterations only with explicit authorization. Respect per-run and total budget caps, including F12 reservations.
- Stop when the target gate is met, two consecutive live iterations show no progress toward it, or the remaining budget cannot fund another iteration.

## Hard boundaries

- Keep deterministic accounting and export code model-free. The engine never imports AI. Route provider calls through `src/ai/` and validate model output with deterministic rules.
- F1 uses exact Decimals and equal debits and credits for each supplied period. Every ledger line carries a source ID and timezone-aware timestamp.
- F2 and F3 retain leaf closing balances, skip headers, subtotals, and footers, and handle Indian number formats and Dr/Cr tags. F3 joins wrapped labels and tries Poppler text extraction before rendering pages for Vision fallback.
- Follow [the hybrid ingestion v2 spec](docs/references/hybrid_ingestion_v2.md) for `ingest-v2-stage1` through `ingest-v2-stage4`; Stage 1 & Stage 3 stay strictly AI/Cohere-free and `./init.sh` stays 100% offline.
- Reject unreconciled opening differences in draft and final flows. Require a written purpose for every adjustment. Prove Assets = Liabilities + Equity for final statements and reconcile draft quarantine before export.

## AI configuration

- `src/ai/` reads environment variables and does not auto-load `.env`. Keep secrets in the environment or git-ignored `.env`.
- Live calls require `AI_BASE_URL`, `AI_API_KEY`, a positive Decimal `USD_TO_INR_RATE`, and configured token rates. The built-in rates use Command A benchmarks. See `.env.example` for the Cohere compatibility URL and default models.
- Routing checks `AI_MODEL_F3` or `AI_MODEL_F6`, then `AI_MODEL`, then the feature default. Set `AI_USAGE_LEDGER` to a path under `reports/` for standalone calls.

## Statutory craft gates

- Active appropriation/cash-flow gates: `uv run python -m checks.overnight_gate --strict pl-appropriation` or `--strict cash-flow`. Track 6: `uv run python -m checks.check_ui_stress --strict` (mock AI, live local ASGI/Chrome).
- F13 is parked. F14a covers entity detection, LLP and vertical exports. F14b follows F14a and makes horizontal the default for partnerships and proprietorships.
- Use `./init.sh --strict 14a` or `./init.sh --strict 14b` for a preview, or `./init.sh --strict` for both. Passing catalog flags activate their gates on every run. Strict workbook checks require LibreOffice Calc.
- Follow [the statutory blueprint](docs/references/STATUTORY_BLUEPRINT.md). Exercise the public compile/export flow and keep synthetic case construction in the harness.

## Convergence and circuit breaker

- For F14a/F14b, run `uv run python checks/check_convergence.py 14a` or `14b`; continue fixing until it exits 0 and rendered PNGs match `docs/references/` and the statutory blueprint. Do not stop after partial commits.
- Commit harness changes separately before editing `src/`; the Sensor-Immutability Guard rejects mixed uncommitted changes.
- Break the loop only when the exact same failing assertion repeats for three iterations with zero reduction in failure count; log its layer, nature, and reason in `progress.txt`. Live budget limits still apply.

- Keep progress.txt under 45 lines: Current State and only four recent milestones.
- Fast craft loop: `uv run python checks/check_convergence.py 14a --entity company` (or `14b --entity partnership`); optional `--layout vertical|horizontal|default` narrows exports. This runs only the selected statutory gate and retains all PDF pages as PNGs.
- Full pre-commit gate: run default `./init.sh`; fast previews never replace it.

- Before human UI review, run `uv run python checks/check_ui_legibility.py` (installed `google-chrome`, mock provider). Use `--tb tests/fixtures/<workbook>.xlsx` to override the fixture and `--strict-f15a` to preview the shell gate; F15a/F15b passing enables their existing contracts automatically; `--strict-f15b-audit` and `--strict-f15c` preview pending subsets. Inspect `reports/ui_legibility/trace.json`, structured `http.jsonl`, and both PNGs. The full offline gate tests the sensor without launching Chrome.
