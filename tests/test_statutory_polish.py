import unittest
from types import SimpleNamespace
from unittest.mock import patch

from checks.statutory_layout import Item
from checks.statutory_pdf import verify_page_polish
from checks.statutory_vectors import verify_border_darkness, verify_centered_note_column, verify_note_box


def row(text, x, y, width=40):
    return [Item(text, x, y, x + width, y + 10)]


class PolishTests(unittest.TestCase):
    def test_footer_and_duplicate_title(self):
        rows = [row('Page 1 of 1', 250, 770)]
        verify_page_polish(rows, 600, 800, 1, 1)
        with self.assertRaisesRegex(ValueError, 'Page 1 of 1'):
            verify_page_polish([row('Page 1', 250, 770)], 600, 800, 1, 1)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            verify_page_polish([row('Entity', 270, 10), row('Balance Sheet', 250, 25, 100), row('Balance Sheet as at 31st March, 2024', 200, 40, 200), *rows], 600, 800, 1, 1)

    def test_pnl_page_requires_notes_and_signatures(self):
        rows = [row('Entity', 260, 10, 80), row('Statement of Profit and Loss', 200, 30, 200),
                row('(Amount in INR)', 450, 50, 100), row('Net Profit', 10, 200),
                row('Page 1 of 1', 250, 770)]
        with self.assertRaisesRegex(ValueError, 'integral-part'):
            verify_page_polish(rows, 600, 800, 1, 1)
        rows.insert(-1, row('The accompanying Notes form an integral part', 10, 300, 250))
        with self.assertRaisesRegex(ValueError, 'signature'):
            verify_page_polish(rows, 600, 800, 1, 1)
        rows.insert(-1, row('Chartered Accountants and management', 10, 400, 250))
        verify_page_polish(rows, 600, 800, 1, 1)

    def test_note_box_title_total_and_rule(self):
        page = SimpleNamespace(number=0)
        title, header, body = row('Note 1: Capital', 10, 10), row('Particulars', 10, 30), [row('Total', 10, 60)]
        with patch('checks.statutory_vectors.bold_row', return_value=True):
            verify_note_box(page, title, header, body, 25, 75, True)
            for args in [(15, 75, True), (25, 75, False)]:
                with self.assertRaises(ValueError):
                    verify_note_box(page, title, header, body, *args)
            with self.assertRaisesRegex(ValueError, 'Total'):
                verify_note_box(page, title, header, [row('Capital', 10, 60)], 25, 75, True)
        with patch('checks.statutory_vectors.bold_row', return_value=False):
            with self.assertRaisesRegex(ValueError, 'bold'):
                verify_note_box(page, title, header, body, 25, 75, True)

    def test_continued_note_requires_matching_total_before_next_note(self):
        title, header = row('Note 1: Capital', 10, 10), row('Particulars', 10, 30)
        continuation = SimpleNamespace(get_text=lambda: 'Particulars\nTotal Capital\nNote 2: Assets')
        page = SimpleNamespace(number=0, rect=SimpleNamespace(height=800), parent=[None, continuation])
        verify_note_box(page, title, header, [row('Capital', 10, 700)], 25, 730, False)
        continuation.get_text = lambda: 'Particulars\nNote 2: Assets\nTotal Capital'
        with self.assertRaisesRegex(ValueError, 'Total'):
            verify_note_box(page, title, header, [row('Capital', 10, 700)], 25, 730, False)

    def test_note_column(self):
        header = row('Note', 44, 10, 12)
        verify_centered_note_column(header, [row('1', 48, 30, 4)], 0, 100, [40, 60], 'face')
        with self.assertRaisesRegex(ValueError, 'center Note numbers'):
            verify_centered_note_column(header, [row('1', 41, 30, 4)], 0, 100, [40, 60], 'face')

    def test_border_color(self):
        rect = SimpleNamespace(width=100, height=0)
        page = SimpleNamespace(number=0, get_drawings=lambda: [dict(color=(.2, .2, .2), rect=rect, stroke_opacity=1)])
        verify_border_darkness(page)
        page.get_drawings = lambda: [dict(color=(.85, .85, .85), rect=rect, stroke_opacity=1)]
        with self.assertRaisesRegex(ValueError, 'charcoal'):
            verify_border_darkness(page)


if __name__ == '__main__':
    unittest.main()
