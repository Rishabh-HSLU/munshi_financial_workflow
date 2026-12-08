# F11 client PDF backtest

## Smoke fixtures (dev_corpus only)

These lightweight fixtures are for fast offline testing. Full corpus runs use `MUNSHI_CORPUS_DIR`.

| Filename | Manifest ID | Format | Scan/Digital | Entity Type | Size | SHA-256 |
|----------|-------------|--------|--------------|-------------|------|---------|
| TB014.pdf | TB014 | pdf | digital | Trust / Cultural NGO | 5.6K | `624b0c8250a9414e11ab85eba7bb46f90f068b1d54d72ba351ee82bf5744be57` |
| TB020.pdf | TB020 | pdf | scanned | Educational Institute | 424K | `5d3e2c49fa531bb1971e70eaaec13e2609ea4c3aac890a3211e4af9bd607ff24` |
| TB041.xlsx | TB041 | xlsx | digital | Jewellery Retail / SME (GST) | 5.7K | `14b409bf05d61b94b9fdec3daf5e7a3453d96ae2e5a76a3cd5e269a367750e2f` |

**Note:** These are dev_corpus smoke fixtures only. Full corpus runs use `MUNSHI_CORPUS_DIR`.

Run `./init.sh` for the full offline baseline. Run the corpus on its own from the project root with this command.

```bash
uv run python -m checks.backtest --mode mock
```

Repeat `--case CASE_ID` to select cases by directory name. Each report covers the selected cases.

Live runs require explicit authorization and the environment described in `.env.example`. Use `--mode live --max-inr-budget AMOUNT` with the authorized per-run cap. The runner reserves worst-case cost against the cap before each request and settles from F12 usage. Unknown usage keeps the reservation and stops subsequent live requests.

| Mode | Report | Default usage ledger |
| --- | --- | --- |
| Mock | `reports/backtest_mock.json` | `reports/backtest_mock_usage.jsonl` |
| Live | `reports/backtest_latest.json` | `reports/backtest_usage.jsonl` |

F12 honors `AI_USAGE_LEDGER` in either mode. The runner exits with code 1 if it finds a deterministic bug. Check the case statuses for fixture errors, model misses, and budget stops.

The `debug_artifact` field links to a trace under `reports/debug/<case_id>/` for each live case and each failed or review-bound mock case. Traces record available F3 and F6 completions in attempt order, including rejected responses, and capture ledger and review data as each period progresses.

A case with unresolved F6 mappings earns `pass_draft_review` when F7 quarantines the ledgers and F8 produces all three readable exports. Visual review watermarks are not required; pending-review status and quarantine remain in the JSON report and compiler metadata. The report lists pending ledgers by period and links to the exports under `reports/backtest_drafts/`. Every successfully compiled period, including final cases, also appears in `exported_periods` with its detected entity, confidence/reason, selected layout and retained export paths. Legal form is resolved before F6 taxonomy selection; validation-only and opening-difference rejection cases do not produce financial statements. When the manifest supplies references, F11 checks leaf totals for both final and draft statements and checks total assets after classification is complete.

Each active `manifest.json` records the publisher URL, original hash, one-based input page numbers, and expected outcome. Scanned Tally cases also record their closing-column layout. The original PDFs are in `raw/`. Mock OCR rows and mappings exercise validation and compilation, including the Salafi opening-difference guard. Reference mappings are for regression testing and have no CA sign-off.

| Case | Original trial balance pages | Expected check |
| --- | --- | --- |
| Solar91 Project Four | 15 | Company compilation and exports |
| Picard Angst India | 13 | Company compilation and exports |
| NAPC Radiance | 7 | LLP compilation and exports |
| Sree Venkateswara Transports | 6 | Partnership compilation and exports |
| Salafi ITE | 1 | Hard rejection for Difference in opening balances |
| Isai Ragam | 1–2 | Balanced closing leaf ledgers from searchable text |
| MES Institute of Management | 1–2 | Fixture contract error. Both pages repeat the first page of the trial balance and the continuation is absent. |
| Apeejay School of Management | 2–4 and 6–11 | Validate the two periods independently. Both require verified Vision output and currently report fixture contract errors in mock mode. |

Earlier `expected.json` cases and the CA review workbook are archival material. F11 discovers cases from `manifest.json` and the eight publisher PDFs under `raw/`.

Record fixture entities in `entity_name` and named counterparties in `party_names` as cases are added. The anti-overfitting sensor reads these fields, partner ratio names, and case IDs from the corpus metadata. Use these fields for proper names from the source documents and mock rows.

## Step 0 harness additions

Manifests may supply a corpus-local `source_file` and per-period `file` for
`.xlsx`/`.xls` as well as existing `pdf` inputs. SHA-256 and containment checks
apply to all formats. Explicit `fy_start`/`fy_end` remain the baseline contract;
F2 date-cell inference has its own pending corpus regression. Archival
`expected.json` files are not silently promoted to executable manifests.

Each report also writes `<report-stem>_failures.jsonl`; debug traces carry
`layer`, `nature`, `reason`. `svt_partnership/vision_422_replay.json` records the
user-reported Dr 9978018.00 / Cr 0 versus printed 2491714.00 each, using a minimal
aggregate payload to reproduce HTTP 422. It is not a verified transcription;
the original failing PDF remains `svt_partnership/trial_balance.pdf`.

Authorized live backtests share one F12 ledger for the whole session. The runner
clamps the effective per-run budget to the lower of the requested amount and
INR 1000 minus prior ledger spend. A non-blocking file lock serializes runs;
`<ledger-stem>.reservation.json` retains a request's worst-case reservation until
F12 settles it. Unknown billing, a crash with a reservation, corrupt accounting,
or an unpriced live failure blocks further requests pending reconciliation.
Do not rotate or truncate the ledger to evade the cap. These controls protect the
backtest call policy; standalone gateway callers have no global cap and must not
be used for the overnight loop. Step 0 makes no live calls.

Track 6 discovers all Git-visible PDF/XLSX/XLS datasets, including untracked
fixtures, and writes per-dataset backend/CDP evidence under `reports/ui_stress/`.
`tests/fixtures/ui_stress_expectations.json` explicitly permits selected 422
rejections by reason; other failures remain failures. The sweep runs with mock
AI against real local ASGI/Chrome, never Cohere. Preview with
`uv run python -m checks.check_ui_stress --strict`; activation runs it in init.

## Complete overnight dataset sweep

Track 6 reuses verified `mock_rows` only for the matching extracted input or a
single-period publisher source, after checking its publisher SHA-256. The local
ASGI server and Chrome receive the same canonical mock response. Ambiguous
legal forms use the UI's explicit provisional Proprietorship override for draft
compilation. Every dataset also reaches `checks.backtest.run_case` in mock
validation mode through a generated, hash-checked manifest under `reports/`.
The original eight-case mock backtest still exercises its complete export scope.

`tests/fixtures/ui_stress_expectations.json` records narrow, per-file rejection
patterns and reasons. A missing verified OCR transcription tests safe refusal,
not OCR accuracy or successful ingestion; the review sign-off workbook is not
a TB input. Opening differences must remain rejected. These outcomes are
reported separately from accepted inputs, with the original backtest failure
attribution retained. No live OCR coverage is claimed.

## Explicit unpriced-billing override

A user-authorized run may pass `--allow-unpriced-billing AUTHORIZATION_REASON`.
Strict refusal remains the default. The override leaves all original usage rows
unchanged and includes known historical charges in the INR 1000 ceiling. It
records the authorization and pre-run ledger hash/count in the report; unknown
historical charges are explicitly waived, not described as reconciled.

New calls without reliable usage consume their entire pre-request reservation.
`<ledger-stem>.upper_bounds.jsonl` durably attributes each bound to its usage
line/hash before the reservation is released. Those bounds count against later
runs, alongside known charges. Reports distinguish known `total_cost_inr` from
`unpriced_usage_upper_bound_inr` and `budget_accounted_inr`. Concurrency locks,
crash reservations and the hard spend ceiling remain active. Do not rotate or
truncate the original ledger.
