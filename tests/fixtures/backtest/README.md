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
