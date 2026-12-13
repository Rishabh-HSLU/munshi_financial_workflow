"""Live CMA workbook. Only source values are written as numeric constants."""

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from .engine import NAYAK_LIMIT
from .models import CreditSpread


def divide(top, bottom):
    return f'IF(({bottom})=0,"",ROUND(({top})/({bottom}),2))'


# Row keys resolve to absolute sheet names and the current year's column.
# A prior_ prefix selects the preceding year.
FORMS = {
    "Form I": (
        "Credit limits",
        [
            ("working_capital", "Working capital"),
            ("term", "Term facilities"),
            ("non_fund", "Non-fund facilities"),
            (
                "total_limits",
                "Total limits",
                "SUM({working_capital},{term},{non_fund})",
            ),
            ("msme", "MSME (1 = yes)"),
        ],
    ),
    "Form II": (
        "Operating statement",
        [
            ("turnover", "Turnover"),
            ("cost_of_sales", "Cost of sales"),
            ("operating_expenses", "Operating expenses"),
            ("ebitda", "EBITDA", "{turnover}-{cost_of_sales}-{operating_expenses}"),
            ("depreciation", "Depreciation"),
            ("ebit", "EBIT", "{ebitda}-{depreciation}"),
            ("interest", "Interest"),
            ("pbt", "Profit before tax", "{ebit}-{interest}"),
            ("tax", "Tax"),
            ("pat", "Profit after tax", "{pbt}-{tax}"),
            ("principal_due", "Principal due"),
            ("dividends", "Dividends / drawings"),
            (
                "dscr",
                "DSCR",
                divide("{pat}+{depreciation}+{interest}", "{principal_due}+{interest}"),
            ),
            ("iscr", "ISCR", divide("{ebit}", "{interest}")),
            ("ebitda_pct", "EBITDA %", divide("100*{ebitda}", "{turnover}")),
            ("net_margin_pct", "Net margin %", divide("100*{pat}", "{turnover}")),
        ],
    ),
    "Form III": (
        "Balance sheet",
        [
            ("cash", "Cash"),
            ("inventory", "Inventory"),
            ("receivables", "Trade receivables"),
            ("other_current_assets", "Other current assets"),
            (
                "current_assets",
                "Current assets",
                "SUM({cash},{inventory},{receivables},{other_current_assets})",
            ),
            ("net_fixed_assets", "Net fixed assets"),
            ("other_long_term_assets", "Other long-term assets"),
            (
                "assets",
                "Total assets",
                "SUM({current_assets},{net_fixed_assets},{other_long_term_assets})",
            ),
            ("payables", "Trade payables"),
            ("other_current_liabilities", "Other current liabilities"),
            (
                "ocl",
                "OCL excluding bank debt",
                "{payables}+{other_current_liabilities}",
            ),
            ("bank_borrowings", "Short-term bank borrowings"),
            ("current_liabilities", "Current liabilities", "{ocl}+{bank_borrowings}"),
            ("term_debt", "Term debt"),
            (
                "liabilities",
                "Total outside liabilities",
                "{current_liabilities}+{term_debt}",
            ),
            ("capital", "Paid-in capital"),
            ("reserves", "Reserves"),
            ("net_worth", "Tangible net worth", "{capital}+{reserves}"),
            (
                "bs_drift",
                "Balance sheet difference",
                "ROUND({assets}-{liabilities}-{net_worth},2)",
            ),
            (
                "current_ratio",
                "Current ratio",
                divide("{current_assets}", "{current_liabilities}"),
            ),
            ("tol_tnw", "TOL / TNW", divide("{liabilities}", "{net_worth}")),
            (
                "debt_equity",
                "Debt / equity",
                divide("{bank_borrowings}+{term_debt}", "{net_worth}"),
            ),
        ],
    ),
    "Form IV": (
        "Holding periods",
        [
            (
                "inventory_days",
                "Inventory days",
                divide("365*{inventory}", "{cost_of_sales}"),
            ),
            (
                "receivable_days",
                "Receivable days",
                divide("365*{receivables}", "{turnover}"),
            ),
            (
                "payable_days",
                "Payable days",
                divide("365*{payables}", "{cost_of_sales}"),
            ),
            ("nwc", "Net working capital", "{current_assets}-{current_liabilities}"),
        ],
    ),
    "Form V": (
        "Bank finance",
        [
            ("nwc_margin", "Required NWC (25%)", "ROUND({current_assets}*25%,2)"),
            ("tandon_ii", "Tandon II MPBF", "ROUND({current_assets}*75%-{ocl},2)"),
            (
                "nayak",
                "Nayak (eligible MSMEs)",
                "IF(AND({msme}=1,{working_capital}<="
                + str(NAYAK_LIMIT)
                + '),ROUND({turnover}*20%,2),"")',
            ),
        ],
    ),
    "Form VI": (
        "Funds flow",
        [
            ("capital_change", "Change in capital", "{capital}-{prior_capital}"),
            ("debt_change", "Change in term debt", "{term_debt}-{prior_term_debt}"),
            (
                "net_investment",
                "Net investment",
                "{net_fixed_assets}-{prior_net_fixed_assets}+{depreciation}"
                "+{other_long_term_assets}-{prior_other_long_term_assets}",
            ),
            (
                "lt_sources",
                "Long-term sources",
                "MAX(0,{pat}+{depreciation})+MAX(0,{capital_change})"
                "+MAX(0,{debt_change})+MAX(0,-{net_investment})",
            ),
            (
                "lt_uses",
                "Long-term uses",
                "{dividends}+MAX(0,-{pat}-{depreciation})+MAX(0,-{capital_change})"
                "+MAX(0,-{debt_change})+MAX(0,{net_investment})",
            ),
            ("delta_nwc", "Change in NWC", "{nwc}-{prior_nwc}"),
            (
                "funds_flow_drift",
                "Funds flow difference",
                "ROUND({lt_sources}-{lt_uses}-{delta_nwc},2)",
            ),
        ],
    ),
}


def references(column):
    return {
        key: f"'{sheet}'!{get_column_letter(column)}{row}"
        for sheet, (_, rows) in FORMS.items()
        for row, (key, *_) in enumerate(rows, 3)
    }


def workbook_bytes(report: CreditSpread) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for sheet, (title, rows) in FORMS.items():
        page = book.create_sheet(sheet)
        page.freeze_panes = "B3"
        page.column_dimensions["A"].width = 34
        page.append([title, *(year.inputs.year for year in report.years)])
        page.append(
            ["INR • blue = input", *(year.inputs.kind for year in report.years)]
        )
        for header in page["1:2"]:
            for cell in header:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="194B50")
        for col, year in enumerate(report.years, 2):
            page.column_dimensions[get_column_letter(col)].width = 20
            refs = references(col)
            if col > 2:
                refs.update({"prior_" + k: v for k, v in references(col - 1).items()})
            inputs = year.inputs.model_dump()
            inputs.update(inputs.pop("limits"), msme=int(report.msme))
            for row, (key, label, *formula) in enumerate(rows, 3):
                page.cell(row, 1, label)
                if sheet == "Form VI" and col == 2:
                    continue
                if formula:
                    expression = formula[0].format_map(refs)
                    # Keep intermediate monetary movements exact to the paise in Calc.
                    if not expression.startswith(("IF(", "ROUND(")):
                        expression = f"ROUND({expression},2)"
                    value = "=" + expression
                else:
                    value = inputs[key]
                cell = page.cell(row, col, value)
                cell.number_format = "#,##0.00;[Red](#,##0.00);0.00"
                cell.font = Font(
                    color="183D41" if formula else "175BBC", bold=bool(formula)
                )
                if key.endswith("_drift"):
                    cell.fill = PatternFill("solid", fgColor="DBEFE6")
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
