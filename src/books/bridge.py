"""Use the engine's own canonical type and a reproducible period-end timestamp."""

from datetime import UTC, datetime, time
from src.engine.trial_balance import (
    LedgerAccountLine,
    TrialBalance as CanonicalTrialBalance,
    TrialBalanceHeader,
)
from .models import ClosedBooks


def to_trial_balance(
    closed: ClosedBooks, entity_name: str, source_doc_id: str
) -> CanonicalTrialBalance:
    books = closed.books
    stamp = datetime.combine(books.period_end, time.max, UTC)
    return CanonicalTrialBalance(
        TrialBalanceHeader(entity_name, books.start, books.period_end),
        tuple(
            LedgerAccountLine(p.account, p.dr, p.cr, source_doc_id, stamp)
            for p in closed.balances
        ),
    )
