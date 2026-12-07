# F11 client PDF backtest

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
