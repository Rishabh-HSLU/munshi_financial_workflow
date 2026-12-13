"""External controls must catch even offsetting one-paise differences."""

from datetime import date, timedelta
from decimal import Decimal
from unittest import TestCase

from src.books import (
    ReconciliationException,
    reconcile_bank,
    reconcile_gst,
    reconcile_tds,
    section_43bh,
    verify_emi,
)
from src.books.reconcile import (
    BankEntry,
    BankRow,
    BankStatement,
    GSTAmounts,
    GSTOutward,
    LoanPayment,
    MSMEInvoice,
    TDSCredit,
)


def deltas(issues):
    return [(i.source, i.code, i.amount_diff) for i in issues]


class BankTests(TestCase):
    def setUp(self):
        self.deposit = BankEntry(narration="Deposit", inflow="100.33", reference="xyz")
        self.cash = BankEntry(narration="ATM WDL", outflow="25.33")
        self.books = (self.deposit, self.cash)
        self.first = BankRow(
            sequence=1,
            narration="Transfer",
            reference="XYZ",
            inflow="100.33",
            balance="0.33",
        )
        self.last = BankRow(
            sequence=2, narration=" atm   wdl ", outflow="25.33", balance="-25"
        )
        self.od = BankStatement(
            opening="-100", closing="-25", rows=(self.first, self.last)
        )

    def test_negative_od_and_positive_bank(self):
        self.assertEqual(reconcile_bank(self.od, self.books), [])
        bank = BankStatement(
            opening="50.33",
            closing="25.00",
            rows=(BankRow(sequence=1, balance="25", **self.cash.model_dump()),),
        )
        self.assertEqual(reconcile_bank(bank, (self.cash,)), [])

    def test_row_corruption_despite_correct_close(self):
        first = self.first.model_copy(update={"balance": Decimal("0.34")})
        statement = self.od.model_copy(update={"rows": (first, self.last)})
        issues = reconcile_bank(statement, self.books)
        self.assertEqual(deltas(issues), [("bank", "RUNNING_BALANCE", Decimal("0.01"))])
        self.assertEqual(issues[0].metadata["sequence"], "1")

    def test_missing_row_balance_and_close(self):
        last = self.last.model_copy(update={"balance": None})
        issues = reconcile_bank(
            self.od.model_copy(update={"rows": (last,)}), self.books
        )
        self.assertEqual(
            deltas(issues),
            [
                ("bank", "ROW_SEQUENCE", Decimal("0.00")),
                ("bank", "MISSING_BALANCE", Decimal("0.00")),
                ("bank", "CLOSING_BALANCE", Decimal("100.33")),
                ("books", "UNMATCHED_BOOKS", Decimal("-100.33")),
            ],
        )

    def test_brs_and_piece5_round_trip(self):
        fee = BankRow(sequence=2, narration="Bank charges", outflow="1", balance="0")
        row = BankRow(sequence=1, balance="1", **self.cash.model_dump())
        bank = BankStatement(opening="26.33", closing="0", rows=(row, fee))
        cheque = BankEntry(narration="Cheque 101", outflow="25.33")
        issues = reconcile_bank(bank, (cheque,))
        self.assertEqual(
            deltas(issues),
            [
                ("bank", "UNMATCHED_STATEMENT", Decimal("-25.33")),
                ("bank", "BANK_CHARGES", Decimal("-1")),
                ("books", "CHEQUE_IN_TRANSIT", Decimal("25.33")),
            ],
        )
        self.assertEqual(issues[0].narration, "ATM WDL")
        for issue in issues:
            self.assertTrue(issue.requires_ca_triage)
            self.assertEqual(
                ReconciliationException.model_validate_json(issue.model_dump_json()),
                issue,
            )

    def test_no_double_matching(self):
        issues = reconcile_bank(self.od, (*self.books, self.cash))
        self.assertEqual(
            deltas(issues), [("books", "UNMATCHED_BOOKS", Decimal("25.33"))]
        )
        self.assertEqual(issues[0].metadata["book_row"], "3")

    def test_invalid_amounts(self):
        for amounts in (
            {},
            {"inflow": "1", "outflow": "1"},
            {"inflow": 1.25},
            {"outflow": "-1"},
            {"inflow": "1.001"},
            {"inflow": "NaN"},
        ):
            with self.subTest(amounts=amounts), self.assertRaises(ValueError):
                BankEntry(narration="Invalid", **amounts)


class LoanTests(TestCase):
    def test_split_and_expense(self):
        args = dict(
            opening="1000",
            principal="90",
            interest="10",
            emi="100",
            closing="910",
            booked_expense="10",
        )
        self.assertEqual(verify_emi(LoanPayment(**args)), [])
        args.update(booked_expense="100")
        self.assertEqual(
            deltas(verify_emi(LoanPayment(**args))),
            [("loan", "FULL_EMI_EXPENSE", Decimal("90"))],
        )
        args.update(emi="99.99", closing="910.01", booked_expense="9")
        self.assertEqual(
            deltas(verify_emi(LoanPayment(**args))),
            [
                ("loan", "EMI_SPLIT", Decimal("-0.01")),
                ("loan", "LOAN_CLOSING", Decimal("0.01")),
                ("loan", "INTEREST_EXPENSE", Decimal("-1")),
            ],
        )


class TaxTests(TestCase):
    def test_gst_no_netting(self):
        outward = GSTOutward(sales="100", cgst="9", sgst="9", igst="0")
        itc = GSTAmounts(cgst="1", sgst="1", igst="2")
        args = dict(
            books_outward=outward,
            gstr1=outward,
            gstr3b_outward=outward,
            books_itc=itc,
            gstr2b=itc,
            gstr3b_itc=itc,
        )
        self.assertEqual(reconcile_gst(**args), [])
        args.update(
            gstr1=GSTOutward(sales="99", cgst="9", sgst="9", igst="0"),
            gstr3b_outward=GSTOutward(sales="100", cgst="9.01", sgst="8.99", igst="0"),
            gstr2b=GSTAmounts(cgst="1", sgst="1", igst="1"),
            gstr3b_itc=GSTAmounts(cgst="2", sgst="1", igst="2"),
        )
        self.assertEqual(
            deltas(reconcile_gst(**args)),
            [
                ("GSTR-1", "OUTWARD_SALES", Decimal("-1")),
                ("GSTR-3B", "OUTWARD_CGST", Decimal("0.01")),
                ("GSTR-3B", "OUTWARD_SGST", Decimal("-0.01")),
                ("GSTR-2B", "ITC_IGST", Decimal("-1")),
                ("GSTR-3B", "ITC_CGST", Decimal("1")),
            ],
        )

    def test_tds_aggregation_and_independent_reports(self):
        row = TDSCredit(tan="abc", section="194j", tds="5", income="50")
        total = TDSCredit(tan="ABC", section="194J", tds="10", income="100")
        self.assertEqual(reconcile_tds((row, row), (total,), (total,)), [])
        changed = TDSCredit(tan="ABC", section="194J", tds="9.99", income="101")
        self.assertEqual(
            deltas(reconcile_tds((total,), (total,), (changed,))),
            [("AIS", "TDS", Decimal("-0.01")), ("AIS", "INCOME", Decimal("1"))],
        )

    def test_missing_tan_or_section(self):
        row = TDSCredit(tan="ABC", section="194J", tds="5", income="50")
        for change in ({"tan": "XYZ"}, {"section": "194C"}):
            issues = reconcile_tds((row,), (row.model_copy(update=change),))
            missing = [i for i in issues if i.code == "UNMATCHED_TAN_SECTION"]
            self.assertEqual(
                {i.amount_diff for i in missing}, {Decimal("5"), Decimal("-5")}
            )
            self.assertTrue(all(i.source == "26AS" for i in missing))
        self.assertEqual(reconcile_tds((row,), (row,), ())[0].source, "AIS")


class CutoffTests(TestCase):
    cutoff = date(2026, 3, 31)

    def invoice(self, days, **changes):
        args = dict(
            invoice="A1",
            accepted_on=self.cutoff - timedelta(days=days),
            outstanding="10.51",
            size="micro",
            activity="manufacturer",
            written_agreement=False,
        )
        return MSMEInvoice(**(args | changes))

    def test_strict_deadlines(self):
        for limit, size, activity in [
            (15, "micro", "manufacturer"),
            (45, "small", "service_provider"),
        ]:
            args = dict(size=size, activity=activity, written_agreement=limit == 45)
            invoices = (self.invoice(limit, **args), self.invoice(limit + 1, **args))
            issues = section_43bh(invoices, self.cutoff)
            self.assertEqual(
                deltas(issues), [("43B(h)", "MSME_DISALLOWANCE", Decimal("10.51"))]
            )
            self.assertEqual(issues[0].metadata["due"], "2026-03-30")

    def test_exempt_and_paid(self):
        invoices = tuple(
            self.invoice(60, **changes)
            for changes in (
                {"size": "medium"},
                {"size": "non_msme"},
                {"activity": "trader"},
                {"outstanding": "0"},
            )
        )
        self.assertEqual(section_43bh(invoices, self.cutoff), [])

    def test_cutoff_guards(self):
        with self.assertRaises(ValueError):
            section_43bh((), date(2026, 4, 1))
        for changes in (
            {"size": "unknown"},
            {"activity": "unknown"},
            {"written_agreement": "false"},
            {"outstanding": "-1"},
        ):
            with self.assertRaises(ValueError):
                self.invoice(60, **changes)
