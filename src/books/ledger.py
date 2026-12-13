"""Debit-positive balances. Validate each journal before updating any account."""

from collections import defaultdict
from decimal import Decimal
from .models import Books, Posting, Voucher, ZERO


class Ledger:
    def __init__(self, books: Books):
        self.books = books
        self.net: dict[str, Decimal] = defaultdict(Decimal)
        self.entries: list[Voucher] = []
        self.notes = {}
        if books.start > books.period_end:
            raise ValueError("Invalid reporting period")
        if len({p.account for p in books.opening_balances}) != len(
            books.opening_balances
        ):
            raise ValueError("Duplicate opening balance")
        self.post(books.opening_balances, "UNBALANCED_OPENING")
        for voucher in books.vouchers:
            if not books.start <= voucher.date <= books.period_end:
                raise ValueError("Voucher outside reporting period")
            self.post(voucher.lines)

    def post(self, lines, error="UNBALANCED_VOUCHER"):
        if sum((p.dr - p.cr for p in lines), ZERO):
            raise ValueError(error)
        for p in lines:
            self.net[p.account] += p.dr - p.cr

    def journal(self, purpose, **amounts):
        lines = tuple(
            Posting(account=name, dr=max(value, ZERO), cr=max(-value, ZERO))
            for name, value in amounts.items()
            if value
        )
        if lines:
            entry = Voucher(date=self.books.period_end, purpose=purpose, lines=lines)
            self.post(entry.lines)
            self.entries.append(entry)

    def transfer(self, purpose, debit, credit, amount):
        if debit == credit:
            raise ValueError("Identical transfer accounts")
        self.journal(purpose, **{debit: amount, credit: -amount})

    def balances(self):
        return tuple(
            Posting(account=k, dr=max(v, ZERO), cr=max(-v, ZERO))
            for k, v in self.net.items()
            if v
        )
