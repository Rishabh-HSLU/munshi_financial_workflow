# Statutory statement blueprint

This is the authoritative F14a/F14b presentation and verification contract. Apply the relevant Indian accounting framework and current law to each engagement; these synthetic craft gates do not substitute for professional judgment. The currently available horizontal visual reference is [balance sheet](balance_sheet_ref.png), including the Bluebell Club examples. Reference-image changes are owned separately; do not restore or rename images during harness work.

## Entity forms

- **Company — Schedule III Division I:** vertical only. Face headings I. EQUITY AND LIABILITIES and II. ASSETS; show Share Capital and Reserves & Surplus. Apply the applicable MCA rounding gate and disclose units consistently. Obtain Directors and Statutory Auditor sign-off.
- **LLP — ICAI LLP Guidance Note:** vertical only. Face headings I. PARTNERS' FUNDS AND LIABILITIES and II. ASSETS. Split Partners' Funds into Contribution and Current Account; include Partners' Remuneration in P&L and a Partner Movement Note. Obtain Designated Partners and Auditor sign-off.
- **Partnership firm:** horizontal T-shape by default, vertical optionally. Match the boxed reference grid. Present Trading and P&L with To/By, P&L Appropriation, inner-column Add:/Less: capital and depreciation roll-ups, and Working Notes. Obtain Partners and CA sign-off.
- **Proprietorship:** horizontal T-shape by default, vertical optionally. Match the boxed reference grid. Show Proprietor's Capital with Add: Net Profit and Less: Drawings, Trading and P&L with To/By, and Working Notes. Obtain Proprietor and CA sign-off.
- **NPO, trust, club or educational institution:** horizontal T-shape by default, vertical optionally. Match the boxed Bluebell Club grid. Show Capital Fund Opening (WN 1) with inner-column Add: Surplus and Less: Deficit, Earmarked Funds, Income & Expenditure Account and Working Notes. Obtain Trustees/Committee and Auditor/CA sign-off.

## Common craft and computational gates

Use exact Decimal arithmetic, independently reconcile both sides and profit or surplus, and preserve current and optional prior periods. Render Indian statutory date headings, for example “Balance Sheet as at 31st March, 2026” and “For the year ended 31st March, 2026”; omit an absent comparative column. Never expose internal mapping wrappers. Cross-reference every face Note or Working Note to numbered details. Repeat table headers on continued Notes pages. Keep all text legible and headings with their content.

In PDF and Excel use actual boxed table edges, column dividers, shaded header rows and double rules only for statement grand totals. PDF and Excel review status belongs in UI attention items and JSON metadata, with no visual review watermark. Preserve draft quarantine reconciliation, hard Opening Difference rejection and final Assets = Liabilities + Equity gates. Excel requires true numeric cells, live SUM formulas, Indian comma grouping, parentheses for negatives, fitted widths, and print setup fitting one page wide. Exercise five synthetic entity forms, both draft and final, multi-page notes, long labels, negatives and comparative and non-comparative periods.

Run `./init.sh --strict 14a` or `./init.sh --strict 14b` for offline previews; enabled catalog flags enforce their respective gates in normal runs. Strict workbook checks use LibreOffice Calc. Company and LLP reject horizontal; other forms accept vertical overrides. Resolve entity type from statutory or ledger cues with confidence and reason, while honoring explicit CA overrides. Tests exercise public compile/export endpoints and use independently computed expectations.

## Mandatory craft contract

PDF and Excel have zero interior horizontal gridlines between normal body rows: crisp outer box, shaded header with bottom rule, continuous vertical dividers; horizontal rules only at inner roll-ups, subtotals and totals/grand totals.
Company (Schedule III Division I) and LLP use vertical layout. Partnership, Proprietorship and NPO/Club use horizontal T-shapes matching the Bluebell Club reference images, with short amount-column total rules and inline inner-column roll-ups without empty grid columns.
Each Note and Working Note is a standalone cleanly titled boxed table, never combined. Notes and Working Notes have no blank Note column. Review status lives in UI attention items and JSON metadata.
CA labels never leak internal prefixes (Equity /, Assets /, Liabilities /, Statement of P&L /). Do not duplicate wrapper rows such as Current statement result directly above Net profit or loss.
Every derived or adjusted face figure references a numbered Note or Working Note whose total ties one-to-one to the face, through live formulas in Excel.

## Publication-grade visual polish

- Place each standalone Note or Working Note title above its table box. Put its line items inside the box and finish at the bottom with a bold Total or Closing Balance row, with a top rule.
- Center the entity name and a single statutory title, such as “Balance Sheet as at 31st March, 2024”; do not repeat a bare statement title above it. Right-align the unit caption above the table.
- Use crisp dark charcoal table borders. Bold major Roman-numeral part headings, center the Note column header and its values on face tables, and draw a crisp top rule above grand totals.
- On the Statement of P&L or Income & Expenditure page, include the accompanying Notes integral-part line, double-underline the final Net Profit / (Loss) or Net Surplus / (Deficit) grand total, and provide both CA and management signature blocks.
- Print “Page X of Y” in the footer of every page.

## Pending P&L Appropriation and Cash Flow gates

These are implementation contracts, parked until their catalog entries pass.
Preview with `uv run python -m checks.overnight_gate --strict pl-appropriation`
or `--strict cash-flow`; `statutory_gate` also enforces activated entries.
To preview the gated Hypothesis or corpus tests before activation, set
`OVERNIGHT_PREVIEW_FEATURE` to the target ID for that test command only (for example
`OVERNIGHT_PREVIEW_FEATURE=cash-flow uv run python -m unittest discover -s tests -p test_overnight_contracts.py`).
All JSON amounts are finite Decimal strings in rupees. Never use float, epsilon,
or a suspense plug to make a statement tie. Retain unrounded exact arithmetic;
round only presentation values with shared ROUND_HALF_UP. CY and supplied PY
must independently satisfy every identity; an absent comparative stays absent.

**P&L Appropriation.** Use the same selected layout as the Balance Sheet:
vertical particulars/CY/PY or boxed To/By T-shape. Include profit brought from P&L,
interest on drawings, interest on capital, partner remuneration/commission and
residual profit/loss shares. Amounts, signs and partner names derive from approved
terms. `profit + interest_on_drawings = interest_on_capital + remuneration +
residual_shares`. Signed losses allocate using the approved ratios, which sum to
exactly 100%. Sum all partner credits/debits exactly to net profit, with drawings
and capital movements shown separately. Opening capital + contributions + profit
allocation - drawings = closing partner funds. Do not duplicate remuneration
already charged to LLP P&L. Non-applicable entities omit appropriation.
Public compile JSON exposes `appropriation`; its `amounts.cy/py` equals net profit
and its leaf allocations sum exactly to that total. PDF/XLSX must show the title,
selected layout, comparative behavior, numeric cells and live total formulas.

**Cash Flow Table.** Always render a table titled `Cash Flow Statement` in UI,
PDF and XLSX, with Operating, Investing and Financing sections (AS-3 indirect).
Public JSON exposes `cash_flow` with Decimal-string fields `profit_before_tax`,
`non_cash_adjustments`, `working_capital_changes`, `tax_paid`, `operating`,
`investing`, `financing`, `net_change`, `opening_cash`, `closing_cash`, and `note`.
Signed adjustments add depreciation and deferred tax expense back, remove disposal
profits/investment income and reverse non-cash items. Working-capital increases in
operating assets reduce cash; increases in operating liabilities increase cash.
Tax paid is non-negative and deducted once. Investing and financing exclude all
non-cash transfers and carry the appropriate approved classifications.
`operating = profit_before_tax + non_cash_adjustments + working_capital_changes
- tax_paid`; `net_change = operating + investing + financing`;
`opening_cash + net_change = closing_cash = Balance Sheet cash and cash equivalents`.
No double counting Tally P&L brought-forward offsets or deferred tax.
Missing opening balances are exactly `0.00` for every opening account, never a
reason to suppress the table; show the explicit note: “Single-year statement:
opening balances assumed to be 0.00.” This is an assumption, not a claim that
historical cash was zero. Retain it in JSON and visible exports. With supplied
openings, derive movements from both periods and omit that assumption note.

The supported non-financial statement forms follow AS-3's interest policy:
interest paid is financing, and interest/dividends received are investing.
Reverse the related P&L accruals out of operating cash flow; move interest
payables, prepayments and receivables out of operating working capital and
compute actual payments/receipts from their movements. Exclude documented
non-cash accruals and capitalisations. Disclose interest paid and investment
income received separately without adding them again to the section totals.
Source: [AS-3 paragraphs 30–32](https://www.mca.gov.in/Ministry/pdf/AS3_16012018.pdf).
