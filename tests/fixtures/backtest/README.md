# F11 client PDF backtest

Run the offline baseline from the project root.

```bash
uv run python -m checks.backtest --mode mock
```

`./init.sh` runs the same mock command. To run live manually, export the Cohere compatibility URL, API key, and exchange rate described in `.env.example`, then run:

```bash
uv run python -m checks.backtest --mode live --max-inr-budget 50
```

The cap defaults to INR 50 per invocation. The gateway reserves worst-case input and output cost before transmission, then settles against F12 usage. Unknown usage keeps the reservation and stops subsequent live requests. The full input context reservation may block a request even when its eventual charge would have fit. Live mode writes `reports/backtest_latest.json` and defaults to `reports/backtest_usage.jsonl`. Mock mode writes `reports/backtest_mock.json` and defaults to `reports/backtest_mock_usage.jsonl`. F12 honors `AI_USAGE_LEDGER` in either mode. An exit code of 1 means at least one deterministic bug was found.

A case with unresolved F6 mappings earns `pass_draft_review` when F7 quarantines the ledgers and F8 produces all three watermarked exports. The report links the generated files under `reports/backtest_drafts/` and lists the pending names by period. F11 checks the leaf reference for both final and draft statements. The final assets reference applies only to completed classifications.

Live cases and failed or review-bound mock cases link to a run-specific JSON trace under `reports/debug/<case_id>/`. Each period records the available F3 and F6 completions in attempt order, including rejected responses, plus extracted ledgers, mapping overrides and review decisions when those stages complete.

For scanned Tally trees, the manifest records the observed column layout. Picard and Solar91 have a single signed closing column and a transaction footer. SVT has separate closing debit and credit columns and a closing footer. Vision transcribes rows in document order. F3 strips footer rows, removes expanded subtotals using exact same-side closing sums, and validates the surviving balances. A single matching child is sufficient for a predefined Tally group. Other subtotals require at least two consecutive children.

Each of the eight active case directories has a `manifest.json` with publisher URL, original hash, input page locations, and expected outcome. Page numbers are one-based. The original PDFs are in `raw/`. Mock OCR rows and mappings are source-derived fixtures for testing the handoff through validation and compilation. The Salafi mock provides the offending ledger label to exercise the opening-difference guard. Reference mappings are for regression testing and have no CA sign-off.

| Case | Original trial balance pages | Expected check |
| --- | --- | --- |
| Solar91 Project Four | 15 | Company compilation and exports |
| Picard Angst India | 13 | Company compilation and exports |
| NAPC Radiance | 7 | Partnership compilation and exports |
| Sree Venkateswara Transports | 6 | Partnership compilation and exports |
| Salafi ITE | 1 | Hard rejection for Difference in opening balances |
| Isai Ragam | 1–2 | Balanced closing leaf ledgers from searchable text |
| MES Institute of Management | 1–2 | Fixture contract error. Both pages repeat the first page of the trial balance and the continuation is absent. |
| Apeejay School of Management | 2–4 and 6–11 | Validate the two periods independently. Both require verified Vision output and currently report fixture contract errors in mock mode. |

Earlier `expected.json` cases and the CA review workbook are archival material. F11 discovers cases from `manifest.json` and the eight publisher PDFs under `raw/`.

Record fixture entities in `entity_name` and named counterparties in `party_names` as cases are added. The anti-overfitting sensor reads these fields, partner ratio names, and case IDs from the corpus metadata. Use these fields for proper names from the source documents and mock rows.
