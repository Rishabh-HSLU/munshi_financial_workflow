"""Independent Stage 00-A oracle replay and final compilation."""

import json
from decimal import Decimal as D
from pathlib import Path
from unittest import TestCase
from src.books import Books, close_books, to_trial_balance
from src.books.models import Posting
from src.engine.balance_sheet import LedgerMapping, PartnerTerms, compile_balance_sheet

ROOT = Path(__file__).parent / "fixtures" / "books"


def inputs(case):
    def clean(data):
        if isinstance(data, list):
            return list(map(clean, data))
        if isinstance(data, dict):
            return {
                k: clean(v)
                for k, v in data.items()
                if not k.startswith("expected_")
                and k
                not in {
                    "days",
                    "rule",
                    "section",
                    "annual_qualifying_total",
                    "maximum_deductible_rate",
                    "first_slab",
                    "floor",
                    "first_rate",
                    "excess_rate",
                    "annual_threshold",
                    "tds_rate",
                }
            }
        return data

    return Books.model_validate(clean({k: case[k] for k in Books.model_fields}))


def fixture(name):
    return inputs(json.loads((ROOT / f"{name}.json").read_text()))


class BooksTests(TestCase):
    def test_oracles(self):
        valid = rejected = 0
        for path in sorted(ROOT.glob("*.json")):
            with self.subTest(path=path.stem):
                case = json.loads(path.read_text())
                books = inputs(case)
                if case["outcome"] == "REJECT_ERROR":
                    with self.assertRaises(ValueError) as caught:
                        close_books(books)
                    self.assertEqual(str(caught.exception), case["expected_error"])
                    rejected += 1
                    continue
                closed = close_books(books)
                self.assertCountEqual(
                    closed.balances, [Posting(**row) for row in case["expected_tb"]]
                )
                expected_entries = case["expected_closing_entries"]
                self.assertEqual(len(closed.closing_entries), len(expected_entries))
                for entry, expected_entry in zip(
                    closed.closing_entries, expected_entries, strict=True
                ):
                    self.assertEqual(entry.date.isoformat(), expected_entry["date"])
                    self.assertCountEqual(
                        entry.lines, [Posting(**row) for row in expected_entry["lines"]]
                    )
                if "expected_disclosure" in case["facts"]:
                    disclosure = case["facts"]["expected_disclosure"].copy()
                    for name in ("expense", "outstanding"):
                        disclosure[name] = D(disclosure[name])
                    self.assertEqual(
                        closed.disclosures["related_parties"], (disclosure,)
                    )
                for key, value in case["facts"].items():
                    if key.startswith("expected_") and key != "expected_disclosure":
                        expected = (
                            {k: D(v) for k, v in value.items()}
                            if isinstance(value, dict)
                            else D(value)
                        )
                        self.assertEqual(
                            closed.disclosures[key.removeprefix("expected_")], expected
                        )
                for asset in case["facts"].get("tax_assets", []):
                    self.assertEqual(
                        closed.disclosures["tax_depreciation"][asset["machine"]],
                        D(asset["expected_tax_depreciation"]),
                    )
                valid += 1
        self.assertEqual((valid, rejected), (20, 5))

    def test_partner_threshold_is_individual(self):
        data = fixture("partnership_tds_crossing").model_dump()
        data["vouchers"][1]["lines"][1]["account"] = "Partner B current"
        result = close_books(Books(**data))
        self.assertEqual(result.disclosures["tds"], D("0.00"))
        self.assertEqual(
            result.disclosures["partner_grid"]["Partner B current"], D(6000)
        )

    def test_existing_withholding_is_not_duplicated(self):
        books = fixture("partnership_tds_crossing")
        closed = close_books(books)
        replay = books.model_copy(
            update={"vouchers": books.vouchers + closed.closing_entries}
        )
        self.assertEqual(close_books(replay).closing_entries, ())

    def test_schedule_ii_and_tax_block(self):
        data = fixture("company_sch3_div1_deferred_liability").model_dump()
        data["vouchers"] = ()
        data["facts"].update(
            book_carrying_value=None,
            closing_tax_wdv=None,
            schedule_ii_depreciation="10000",
            tax_opening_wdv="100000",
            tax_block_rate="0.20",
        )
        self.assertCountEqual(
            close_books(Books(**data)).balances,
            close_books(fixture("company_sch3_div1_deferred_liability")).balances,
        )

    def test_posting_precision(self):
        for value in (1.1, "0.001", "Infinity", "-1.00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Posting(account="Bank", dr=value)

    def smoke(self, name, entity, heads, total):
        closed = close_books(fixture(name))
        tb = to_trial_balance(closed, "Sample", name)
        self.assertTrue(
            all(
                line.source_doc_id == name and line.timestamp.utcoffset() is not None
                for line in tb.lines
            )
        )
        partners = (
            {"A": PartnerTerms(D(60)), "B": PartnerTerms(D(40))}
            if entity in {"partnership", "llp"}
            else None
        )
        sheet = compile_balance_sheet(
            tb,
            entity_type=entity,
            partners=partners,
            mappings={
                k: LedgerMapping(v)
                for k, v in {"Bank": "Cash and cash equivalents", **heads}.items()
            },
        )
        self.assertTrue(sheet.is_final_ready, sheet.final_ready_reasons)
        self.assertEqual(sheet.total_assets.cy, D(total))
        self.assertEqual(sheet.total_assets.cy, sheet.total_equity_and_liabilities.cy)
        self.assertEqual(sheet.balance_difference.cy, D("0.00"))

    def test_proprietorship(self):
        self.smoke(
            "proprietorship_drawings",
            "proprietorship",
            {"Owner capital": "Proprietor's capital"},
            92500,
        )

    def test_partnership(self):
        self.smoke(
            "partnership_remuneration",
            "partnership",
            {
                "Partner A capital": "Partners' capital accounts",
                "Partner A current": "Partners' current accounts",
                "Partner remuneration": "Expenses",
                "TDS payable": "Other liabilities",
                "Fee income": "Revenue",
            },
            800000,
        )

    def test_llp(self):
        self.smoke(
            "llp_maturity",
            "llp",
            {
                "Partner contributions": "Contribution",
                "Term loan": "Long-term borrowings",
                "Current maturities": "Short-term borrowings",
            },
            160000,
        )

    def test_company(self):
        self.smoke(
            "company_sch3_div1_current_maturities",
            "company_schedule_iii",
            {
                "Share capital": "Share capital",
                "Non-current borrowing": "Long-term borrowings",
                "Current maturities": "Short-term borrowings",
            },
            190000,
        )

    def test_npo(self):
        self.smoke(
            "npo_trust_general",
            "npo",
            {
                "General fund": "Capital fund",
                "Legal provision": "Provisions",
                "Audit payable": "Other liabilities",
            },
            100000,
        )
