import unittest
from PIL import Image
from base64 import b64decode, b64encode
from io import BytesIO
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from struct import unpack
from unittest.mock import patch

from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.pdf_trial_balance import _ocr_table_reference, _closing_column_guide, _extract_pages, _render_page_images, read_pdf_trial_balance


FIXTURE = Path(__file__).parent / "fixtures" / "multipage_trial_balance.pdf"
CORPUS = FIXTURE.parent / "backtest"


class PdfTrialBalanceTests(unittest.TestCase):
    def read(self, **kwargs):
        return read_pdf_trial_balance(
            FIXTURE, source_doc_id="test", user_id="system",
            financial_year_start=date(2025, 4, 1), financial_year_end=date(2026, 3, 31), **kwargs,
        )

    def vision(self, rows, *, response_template="{}", layout=None, **metadata):
        with patch("src.ingest.pdf_trial_balance._extract_pages", return_value=[""]), \
             patch("src.ingest.pdf_trial_balance._render_page_images", return_value=[]), \
             patch("src.ingest.pdf_trial_balance.call_ai") as gateway:
            gateway.side_effect = lambda messages, **kwargs: kwargs["validate_response"](
                response_template.format(json.dumps({"rows": rows, **metadata}))
            )
            trial = self.read(scanned_tally_layout=layout)
        self.assertEqual(gateway.call_args.kwargs["response_format"], {"type": "json_object"})
        return trial, gateway.call_args.args[0][0]["content"][0]["text"]

    def test_tally_deduplicates_nested_subtotals_with_flat_depths(self):
        rows = [
            ("Operating Assets", "1,100.30 Dr"), ("Bank Accounts", "1,000.10 Dr"),
            ("Main Bank", "1,000.10 Dr"), ("Sundry Debtors", "100.20 Dr"),
            ("Capital Account", "1,100.30 Cr"), ("Share Capital", "1,100.30 Cr"),
            ("Settled creditor", None),
        ]
        structured = [dict(account_name=name, depth=0, closing=cell) for name, cell in rows]
        trial, _ = self.vision(structured, layout="signed_closing",
                               grand_total={"debit": "230", "credit": "230"})
        self.assertEqual([(line.account_name, line.current_year_debit, line.current_year_credit)
                          for line in trial.lines], [
            ("Main Bank", Decimal("1000.10"), Decimal(0)), ("Sundry Debtors", Decimal("100.20"), Decimal(0)),
            ("Share Capital", Decimal(0), Decimal("1100.30")),
        ])

    def test_mixed_side_group_matches_only_indented_children(self):
        rows = [dict(account_name=name, closing=value, depth=depth) for name, value, depth in [
            ("Capital Account", "30 Dr", 0), ("Accumulated loss", "130 Dr", 1),
            ("Share capital", "100 Cr", 1), ("Trade payable", "30 Cr", 0),
        ]]
        trial, _ = self.vision(rows, layout="signed_closing")
        self.assertEqual([line.account_name for line in trial.lines],
                         ["Accumulated loss", "Share capital", "Trade payable"])

    def test_signed_column_guide_preserves_row_alignment_and_requires_headers(self):
        image = Image.new("L", (240, 100), 255)
        for x in (30, 150, 215):
            image.putpixel((x, 80), 0)
        header = "left\ttop\twidth\theight\ttext\n"
        cells = "".join(f"{x}\t20\t10\t10\t{word}\n" for x, word in
                        [(75, "Balance"), (115, "Debit"), (155, "Credit"), (195, "Balance")])
        with patch("src.ingest.pdf_trial_balance.shutil.which", return_value="ocr"), \
             patch("src.ingest.pdf_trial_balance.subprocess.run") as ocr:
            ocr.return_value.stdout = header + cells
            guide = _closing_column_guide(FIXTURE, image)
            self.assertEqual([x for x in range(guide.width) if guide.getpixel((x, 80)) == 0], [30, 105])
            ocr.return_value.stdout = header + cells.replace("Debit", "Amount")
            self.assertIsNone(_closing_column_guide(FIXTURE, image))

    def test_signed_scan_sends_only_projected_page_when_available(self):
        pdf = CORPUS / "picard_angst_pvt_ltd" / "trial_balance.pdf"
        guide = Image.new("L", (100, 200), "white")
        with patch("src.ingest.pdf_trial_balance._closing_column_guide", return_value=guide):
            images = _render_page_images(pdf, 1, signed_guide=True)
        self.assertEqual(len(images), 1)
        png = b64decode(images[0]["image_url"]["url"].split(",", 1)[1])
        self.assertEqual(unpack(">II", png[16:24]), guide.size)

    def test_retry_reference_keeps_empty_cells_and_distinct_money_columns(self):
        with BytesIO() as png:
            Image.new("L", (150, 50)).save(png, format="PNG")
            url = "data:image/png;base64," + b64encode(png.getvalue()).decode()
        with patch("src.ingest.pdf_trial_balance.shutil.which", return_value="ocr"), \
             patch("src.ingest.pdf_trial_balance.subprocess.run") as ocr:
            ocr.return_value.stdout = (
                b"block_num\tpar_num\tline_num\tleft\ttext\n"
                b"1\t1\t1\t1\tCash\n1\t1\t1\t30\t42\n1\t1\t2\t1\tClosed\n"
                b"1\t2\t1\t1\tCapital\n1\t2\t1\t60\t42\n"
            )
            lines = _ocr_table_reference([{"image_url": {"url": url}}]).splitlines()
        self.assertEqual(lines[0].index("42"), 30)
        self.assertEqual(lines[1].strip(), "Closed")
        self.assertEqual(lines[2].index("42"), 60)

    def test_tally_strips_summary_rows_and_validates_separate_printed_total(self):
        pair = [{"account_name": "Brought Forward"},
                {"account_name": "Sales Accounts", "debit": None, "credit": "250"},
                {"account_name": "Product sales", "debit": None, "credit": "250"},
                {"account_name": "Carried Over", "debit": "illegible", "credit": "250"},
                {"account_name": "Bank Accounts", "debit": "250", "credit": None},
                {"account_name": "Grand Total", "debit": "250", "credit": "250"}]
        trial, _ = self.vision(pair, layout="closing_pair", grand_total={"debit": "250", "credit": "250"})
        self.assertEqual([line.account_name for line in trial.lines], ["Product sales", "Bank Accounts"])
        with self.assertRaisesRegex(ValueError, "do not reconcile"):
            self.vision(pair, layout="closing_pair", grand_total={"debit": "500", "credit": "500"})

    def test_tally_keeps_equal_ordinary_ledgers_despite_guessed_depth(self):
        rows = [dict(account_name="Rent Expense", depth=0, closing="50,000 Dr"),
                dict(account_name="Salary Expense", depth=1, closing="50,000 Dr"),
                dict(account_name="Capital", depth=0, closing="1,00,000 Cr")]
        trial, _ = self.vision(rows, layout="signed_closing")
        self.assertEqual([(line.account_name, line.current_year_debit) for line in trial.lines[:2]],
                         [("Rent Expense", Decimal(50000)), ("Salary Expense", Decimal(50000))])

    def test_tally_keeps_known_groups_without_consecutive_exact_same_side_matches(self):
        rows = [dict(account_name="Fixed Assets", depth=0, closing="50.01 Dr"),
                dict(account_name="Equipment", depth=1, closing="50.00 Dr"),
                dict(account_name="Current Liabilities", depth=0, closing="50.00 Cr"),
                dict(account_name="Rental deposit", depth=1, closing="49.99 Dr"),
                dict(account_name="Rent payable", depth=1, closing="50.00 Cr"),
                dict(account_name="Capital", depth=0, closing="50.00 Cr")]
        trial, _ = self.vision(rows, layout="signed_closing")
        self.assertEqual([line.account_name for line in trial.lines], [row["account_name"] for row in rows])

    def test_tally_rejects_unsigned_transactions_and_opening_difference_parent(self):
        with self.assertRaisesRegex(ValueError, "requires Dr or Cr"):
            self.vision([dict(account_name="Capital", depth=0, closing="500")], layout="signed_closing")
        with self.assertRaises(OpeningDifferenceError):
            self.vision([dict(account_name="Difference in Opening Balances", depth=0, closing=None),
                         dict(account_name="Cash", depth=1, closing="42 Dr")], layout="signed_closing")

    def test_vision_accepts_markdown_fenced_json(self):
        rows = [
            {"account_name": "Cash `[branch]`", "debit": "42", "credit": "0"},
            {"account_name": "Capital", "debit": "0", "credit": "42"},
        ]
        for language in ("json", ""):
            with self.subTest(language=language):
                trial, _ = self.vision(rows, response_template=f"```{language}\n{{}}\n```")
                self.assertEqual(len(trial.lines), 2)

    def test_vision_closing_only_prompt_and_indian_amounts(self):
        trial, prompt = self.vision([
            {"account_name": "Cash", "debit": "₹ 1,23,456.78 Dr", "credit": None},
            {"account_name": "Capital", "debit": " - ", "credit": "1 23 456.78 Cr"},
            {"account_name": "Bank", "debit": "42", "credit": ""},
            {"account_name": "Payables", "debit": "0", "credit": "42"},
            {"account_name": "Carried Over", "debit": "123498.78", "credit": "123498.78"},
            {"account_name": "Brought Forward", "debit": "123498.78", "credit": "123498.78"},
        ])
        self.assertEqual(
            [(line.account_name, line.current_year_debit, line.current_year_credit) for line in trial.lines],
            [("Cash", Decimal("123456.78"), Decimal(0)), ("Capital", Decimal(0), Decimal("123456.78")),
             ("Bank", Decimal(42), Decimal(0)), ("Payables", Decimal(0), Decimal(42))],
        )
        for instruction in ("Closing Balance columns ONLY", "four-column", "ignore Opening Balance and all Transactions",
                            "parent-group subtotal when its indented children", "plain unformatted decimal string",
                            "Grand Total appears only under Transactions"):
            self.assertIn(instruction, prompt)

    def test_vision_validates_rows_with_missing_or_unreadable_grand_total(self):
        rows = [
            {"account_name": "Cash", "debit": "123456.78", "credit": "0"},
            {"account_name": "Capital", "debit": "0", "credit": "123456.78"},
        ]
        for metadata in (
            {},
            {"grand_total": None},
            {"grand_total": "illegible"},
            {"grand_total": {"debit": "123456.78"}},
            {"grand_total": {"debit": "123456.78", "credit": None}},
            {"grand_total": {"debit": "123456.78", "credit": "—"}},
            {"grand_total": {"debit": "123456.78", "credit": "illegible"}},
            {"grand_total": {"debit": "₹ 1,23,456.78 Dr", "credit": "1 23 456.78 Cr"}},
        ):
            with self.subTest(metadata=metadata):
                trial, prompt = self.vision(rows, **metadata)
                self.assertEqual(trial.lines[0].current_year_debit, Decimal("123456.78"))
                self.assertNotIn("Prior extraction", prompt)

        with self.assertRaisesRegex(ValueError, '"debit_minus_printed": "-1.00"'):
            self.vision(rows, grand_total={"debit": "₹ 1,23,457.78 Dr", "credit": "1 23 457.78 Cr"})

    def test_vision_rejects_wrong_side_invalid_amount_and_json_numbers(self):
        for debit, error in [("50 Cr", ValueError), ("-50 Dr", ValueError), ("NaN", ValueError),
                             ("1e2", ValueError), (50, TypeError), (50.25, TypeError)]:
            with self.subTest(debit=debit), self.assertRaises(error):
                self.vision([{"account_name": "Cash", "debit": debit, "credit": "0"}])

    def test_vision_opening_difference_takes_precedence_over_amount_validation(self):
        with self.assertRaises(OpeningDifferenceError):
            self.vision([
                {"account_name": "Cash", "debit": "illegible", "credit": "0"},
                {"account_name": "Difference in Opening Balances", "debit": None, "credit": None},
            ])

    def test_generic_layout_retains_leaf_before_an_unrelated_group(self):
        page = "\n".join([
            "Particulars   Closing",
            "Cash          100 Dr",
            "Liabilities   100 Cr",
            "  Payables    100 Cr",
        ])
        with patch("src.ingest.pdf_trial_balance._extract_pages", return_value=[page]):
            trial = self.read()
        self.assertEqual([line.account_name for line in trial.lines], ["Cash", "Payables"])

    def test_four_column_text_uses_closing_and_ignores_transactions(self):
        page = "\n".join([
            "Particulars       Opening      Transactions       Closing",
            "                  Balance      Debit       Credit  Balance",
            "Cash              90 Dr        65          55      100 Dr",
            "Capital           90 Cr        55          65      100 Cr",
            "Closed ledger     50 Dr                    50",
        ])
        with patch("src.ingest.pdf_trial_balance._extract_pages", return_value=[page]), \
             patch("src.ingest.pdf_trial_balance.call_ai") as gateway:
            trial = self.read()
        gateway.assert_not_called()
        self.assertEqual([(line.current_year_debit, line.current_year_credit) for line in trial.lines],
                         [(Decimal(100), Decimal(0)), (Decimal(0), Decimal(100))])

    def test_image_only_scans_and_salafi_render_settings(self):
        for case in ("napc_radiance_llp", "picard_angst_pvt_ltd"):
            self.assertFalse(any(page.strip() for page in _extract_pages(CORPUS / case / "trial_balance.pdf")))
        scans = (
            (CORPUS / "raw" / "salafi_scanned_opening_diff.pdf", 1, (1488, 2105)),
            (FIXTURE, 2, (1530, 1980)),
            (CORPUS / "apeejay_audited_tb" / "trial_balance_2023.pdf", 3, (1116, 1575)),
        )
        for pdf, count, dimensions in scans:
            with self.subTest(pdf=pdf.name):
                page_count = len(_extract_pages(pdf))
                self.assertEqual(page_count, count)
                images = _render_page_images(pdf, page_count)
                self.assertEqual(len(images), count)
                png = b64decode(images[0]["image_url"]["url"].split(",", 1)[1])
                width, height, bit_depth, color_type = unpack(">IIBB", png[16:26])
                self.assertEqual((width, height), dimensions)
                self.assertEqual((bit_depth, color_type), (8, 0))

    def test_multipage_leaf_closing_balances_and_audit_metadata(self):
        tb = read_pdf_trial_balance(
            FIXTURE,
            source_doc_id="pdf-sample-1",
            entity_name="Example Trading Co.",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
            timestamp=datetime(2026, 4, 1, tzinfo=timezone.utc),
        )
        self.assertEqual([line.account_name for line in tb.lines],
                         ["Main Current Account", "Share Capital"])
        self.assertEqual([(line.current_year_debit, line.current_year_credit) for line in tb.lines],
                         [(Decimal("1000"), Decimal("0")), (Decimal("0"), Decimal("1000"))])
        self.assertTrue(all(type(line.current_year_debit) is Decimal for line in tb.lines))
        self.assertTrue(all(line.source_doc_id == "pdf-sample-1" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))


if __name__ == "__main__":
    unittest.main()
