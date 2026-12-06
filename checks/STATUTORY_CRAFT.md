# Big-4 statutory craft rubric

Each applicable row is a release requirement. Run `./init.sh --strict 14a` for vertical and `./init.sh --strict 14b` for horizontal. Plain `./init.sh` enforces every enabled stage. Both previews run offline. Calc recalculates and prints the original Excel files in a temporary directory under reports/.

| Area | Acceptance evidence |
| --- | --- |
| Entity first | Omit entity_type on public compile/export requests. Read general statutory or ledger cues. Return the resolved entity_type and entity_detection with a confidence from 0 to 1 and a written reason. An explicit entity_type resolves an unlabelled TB. Renaming a client must preserve the result. |
| Layout | Companies and LLPs reject explicit horizontal in draft and final. Firms and sole traders accept both layouts. From F14b their omitted layout produces a two-sided horizontal artifact and explicit vertical produces a stacked one. |
| Arithmetic | Use exact Decimal amounts through compilation. Reconcile assets, equity and liabilities and net profit against independently computed inputs. Display rounded amounts in the selected unit. |
| LLP | Group Contribution and Current Account under Partners’ Funds. Charge Partners’ Remuneration in P&L and disclose movements by partner with opening, changes and closing balances. [ICAI Guidance Note](https://publication.icai.org/publication/914) |
| Excel | Use numeric inputs and live cell references for every subtotal and total. Recalculated amounts must reconcile. Apply Indian grouping and parenthesized negatives, size columns for displayed values and wrap long names. Set print area, paper, orientation and fit-to-width; style headers, borders and double rules. |
| PDF | Use Indian grouping, parentheses and visible double rules. Resolve face Note and Working Note references to numbered detail. Provide CA and management sign-offs. Put a pale diagonal DRAFT on every draft page. Keep headings with content and all ledger names readable across pages. |
| Horizontal | Put To and By on opposite sides of Trading and P&L. Show opening capital, profit and drawings, and gross plant less depreciation in inner columns, with net balances outside. Align liabilities and assets and their equal totals across the page. |
| Stress evidence | Exercise four entity forms, opaque client identifiers, shuffled ledgers, long names, negative amounts, multi-page notes and both states. The fixture-name source scan runs on every invocation. |

The probes use the existing compile body and export query parameters. The new LLP test mappings use Contribution and Current Account. The exercise requests hundreds for companies and rupees for the other entities. The PDF geometry and raster checks sample concrete defects on this corpus. Visual review still matters for typography and professional judgment.
