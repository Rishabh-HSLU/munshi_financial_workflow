
# Project Rules

## Folder tree

```text
src/
├── ingest/
├── engine/
├── ai/
├── export/
└── api/
checks/
tests/
└── fixtures/
```

## Tooling

Always use `uv` for Python environments, tests, and checks. Never use `pip`.

## Hard boundaries

- `src/engine/` must never import from `src/ai/`.
- Every Balance Sheet build must prove Assets = Liabilities + Equity before exporting.
- Every adjusting entry (Depreciation, Accruals/Provisions, Deferred Tax) must have a non-empty written purpose.
- Never commit `.xlsx`, `.xls`, `.pdf`, or `.csv` files outside `tests/fixtures/`.
