import unittest
from checks.statutory_vectors import verify_clean_labels, verify_note_table, verify_body_rule

class CraftContractTests(unittest.TestCase):
    def test_labels(self):
        verify_clean_labels('Capital\nNet profit or loss')
        for text in ('Equity / Capital', 'Assets / Cash', 'Liabilities / Payable', 'Statement of P&L / Sales', 'Current statement result\nNet profit or loss'):
            with self.assertRaises(ValueError):
                verify_clean_labels(text)

    def test_notes(self):
        verify_note_table(['Note 1 Capital', 'Particulars', 'Amount'], 'Notes')
        for labels in (['Note', 'Amount'], ['Note 1 Capital', 'Note 2 Cash']):
            with self.assertRaises(ValueError):
                verify_note_table(labels, 'Notes')

    def test_rules(self):
        verify_body_rule('Cash', 'Bank', False, 'PDF/Excel')
        verify_body_rule('Cash', 'Total', True, 'PDF/Excel')
        with self.assertRaises(ValueError):
            verify_body_rule('Cash', 'Bank', True, 'PDF/Excel')
