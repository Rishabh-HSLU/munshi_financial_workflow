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
reports/
src/
├── ai/
│   ├── __init__.py
│   ├── balance_sheet.py
│   ├── gateway.py
│   └── json_response.py
├── api/
│   ├── __init__.py
│   └── main.py
├── engine/
│   ├── adjustments.py
│   ├── balance_sheet.py
│   ├── suspense_validator.py
│   └── trial_balance.py
├── export/
│   ├── __init__.py
│   ├── presentation.py
│   └── renderers.py
├── ingest/
│   ├── __init__.py
│   ├── excel_trial_balance.py
│   └── pdf_trial_balance.py
└── schema.py
tests/
└── fixtures/
    └── backtest/
```

## Tooling and session loop

- Use Python 3.13+, uv, and Poppler (`pdftotext` and `pdftoppm`). Run all checks and tests with `./init.sh`.
- Read `progress.txt` and the feature's `mode` in `feature_list.json` before implementation.
- Build one feature, verify with `./init.sh`, mark it passing, update `progress.txt`, and commit.
- Keep `.xlsx`, `.xls`, `.pdf`, and `.csv` fixtures in `tests/fixtures/`. Put generated reports, debug traces, usage logs, and backtest draft exports in git-ignored `reports/`, which is created on demand.
- Keep the map current when adding or removing top-level folders or modules under `src/`. Local Git, editor, virtualenv, agent, and cloud config directories are outside the map.

## Level-2 Autonomous Loop

- Read `reports/backtest_latest.json` and the linked traces under `reports/debug/`. Diagnose root causes independently from the evidence.
- Implement general fixes only. Keep backtest case IDs and entity and party names in fixtures or tests. Add deterministic regression tests for each fix.
- Run `./init.sh` in mock mode, record the evidence in `progress.txt`, and commit each verified step before any live rerun.
- Run live iterations only when authorized. Respect the authorized per-run and total budget caps, including F12 reservations.
- Stop when the target gate is met, two consecutive live iterations show no progress toward it, or the remaining budget cannot fund another iteration.

## Architecture and financial invariants

- Deterministic features use exact rules and never call models.
- Hybrid and probabilistic features isolate provider calls in `src/ai/` and pass model output through deterministic engine validation. The engine must never import AI.
- F1 owns the canonical Trial Balance. Use exact Decimals, equal debits and credits for each supplied period, and a source ID and timezone-aware timestamp on each line.
- F2 and F3 ingest leaf ledgers and closing balances. Skip headers, subtotals, and footers. Handle Indian number formats, Dr/Cr tags, and wrapped PDF labels.
- F3 tries PDF text extraction first and renders pages for vision fallback.
- F4 rejects unreconciled opening differences. Every Balance Sheet must prove Assets = Liabilities + Equity before export.
- Every adjusting entry must have a non-empty written purpose.

## AI configuration

- `src/ai/` reads environment variables and does not auto-load `.env`.
- Live calls require `AI_BASE_URL`, `AI_API_KEY`, and a positive Decimal `USD_TO_INR_RATE`. See `.env.example` for Cohere's compatibility URL and placeholders. Keep keys in an ignored local `.env` or the environment.
- Model routing uses the feature-specific variable, then `AI_MODEL`, then the feature default.
- F3 uses `AI_MODEL_F3` and defaults to `command-a-vision-07-2025`.
- F6 uses `AI_MODEL_F6` and defaults to `command-a-plus-05-2026`.
- Live token accounting uses configured model rates. The built-in Vision and Plus rates are estimates based on Command A pricing. Explicit gateway rates can reflect a provider contract.
