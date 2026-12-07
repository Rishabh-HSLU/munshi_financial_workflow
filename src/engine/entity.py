"""Deterministic legal-form evidence, resolved before taxonomy selection."""

from dataclasses import dataclass
from decimal import Decimal
import re

from src.schema import approved_heads


@dataclass(frozen=True, slots=True)
class EntityDetection:
    entity_type: str
    confidence: Decimal
    reason: str


def detect_entity(header, lines, override: str | None = None) -> EntityDetection:
    if override is not None:
        approved_heads(override)
        return EntityDetection(override, Decimal("1"), "Explicit CA entity_type override")
    name = header.entity_name.casefold()
    labels = "\n".join(line.account_name.casefold() for line in lines)
    # Legal suffixes take precedence over generic capital-account vocabulary.
    rules = (
        ("llp", r"\bllp\b|limited liability partnership", name, "LLP statutory designation"),
        ("company_schedule_iii", r"\blimited\b|\bltd\b|\bpvt\b|\bprivate\b", name, "Company legal suffix"),
        ("llp", r"designated partner|partners?['’]? contribution", labels, "Designated partner contribution ledger"),
        ("company_schedule_iii", r"equity share capital|paid.up share capital|share warrants", labels, "Share-capital ledger"),
        ("npo", r"\b(?:club|charitable trust|educational institution|foundation)\b", name, "Nonprofit statutory designation"),
        ("npo", r"\bcapital fund\b", labels, "Capital fund ledger"),
        ("proprietorship", r"proprietor|sole trader", labels + "\n" + name, "Proprietor capital or statutory designation"),
        ("partnership", r"partner.*(?:capital|current)|partnership", labels + "\n" + name, "Partner capital/current accounts"),
    )
    for entity, pattern, text, reason in rules:
        if re.search(pattern, text):
            return EntityDetection(entity, Decimal("0.95"), reason)
    owners = {re.sub(r"\bcapital\s+(?:a/c|account)\b.*", "", line).strip()
              for line in labels.splitlines()
              if re.search(r"\bcapital\s+(?:a/c|account)\b", line)}
    if len(owners - {""}) >= 2:
        return EntityDetection("partnership", Decimal("0.85"), "Multiple distinct owner capital accounts")
    if (re.search(r"(?m)^\s*capital(?:\s+(?:a/c|account))?(?:\s*\(\d{1,2}\s+[a-z]+\s+\d{4}\))?\s*$", labels)
            and re.search(r"(?m)^\s*drawings(?:\s+(?:a/c|account))?\s*$", labels)):
        return EntityDetection("proprietorship", Decimal("0.85"), "Standalone capital and drawings ledgers")
    raise ValueError("Ambiguous legal form: supply an explicit CA entity_type override")
