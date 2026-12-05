# Original-source accounting backtest

The twelve case directories contain the publisher files byte-for-byte. Each `expected.json` records the direct download URL, SHA-256, trial-balance page range or worksheet, and the accounting or extraction checks supported by that source. The original PDF packets retain their covers, supporting statements, and surrounding pages. For review, use the pages listed in the manifest. All page numbers refer to positions in the PDF, starting at 1.

Open `CA_REVIEW_PACK.xlsx` for the Master Sign-Off tab, source links, published figures, accounting notes and blank CA sign-off fields. An empty metric means the source supplies no reliable reference for that field at the selected stage. INR references use exact decimal strings. The review pack points directly to the source tables.

## Coverage

| Source | What to inspect |
| --- | --- |
| Solar91 Project Seven and MFL Trading filings | Genuine scanned trial-balance pages. The target pages have image data and no selectable text. Solar91 includes deferred tax. MFL identifies Ind AS. |
| Anna Adarsh College | An actual Tally screenshot with an INR 6.00 credit opening difference, even though reported debits and credits agree. |
| BSPTCL regulatory annexure and NDMC trial balance | Original 43-page and 32-page text tables. BSPTCL puts opening balances, transaction amounts, and closing balances side by side and carries totals across page breaks. NDMC supplies 1,010 numbered account rows. |
| Karnataka corporation manual and BAOU university tutorial | Embedded Tally screenshots inside otherwise searchable publications, with group and comparative-column layouts. |
| ICAI Haria, MNO, Mittal and Mohan | Published exercises for company, partnership and proprietorship accounting, including a Devanagari trial balance. These test exam-table layouts and published adjustments. |
| ScaleSaathi workbook | A publisher-authored, fictional worked example with a filled worksheet and adjustment formulas. |

This source-first corpus supersedes the constructed fixtures in commit `3d05b24`. Public originals matching the earlier native Hinglish and rural spreadsheet cases, the specific unbalanced partnership draft case, and the engineered 0.01 casting example remain gaps. The Tally examples here are screenshots and filing reports, and the one spreadsheet is a publisher example. Several sources exercise extraction only. Their document scope, layout or reporting framework requires support beyond the current pipeline before a full statement can be scored.
