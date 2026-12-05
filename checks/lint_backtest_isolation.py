"""Reject fixture-specific identifiers in production source."""

import json
from pathlib import Path
import re
from unicodedata import normalize


ROOT = Path(__file__).resolve().parents[1]
NAME_FIELDS = {"entity_name", "entity_names", "party_name", "party_names", "partner_name", "partner_names"}
SEPARATORS = re.compile(r"[\W_]+")


def metadata_terms(value: object, case_ids: set[str], names: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "case_id" and isinstance(item, str):
                case_ids.add(item)
            elif key in NAME_FIELDS:
                if isinstance(item, str):
                    names.add(item)
                elif isinstance(item, list):
                    names.update(name for name in item if isinstance(name, str))
            elif key == "partner_ratios" and isinstance(item, dict):
                names.update(item)
            metadata_terms(item, case_ids, names)
    elif isinstance(value, list):
        for item in value:
            metadata_terms(item, case_ids, names)


def fixture_terms(corpus: Path) -> tuple[set[str], set[str]]:
    case_ids = {path.stem for path in (corpus / "raw").glob("*.pdf")}
    names: set[str] = set()
    for path in sorted(corpus.rglob("*.json")):
        metadata = json.loads(path.read_text(encoding="utf-8"))
        if path.name == "manifest.json":
            case_ids.add(path.parent.name)
        metadata_terms(metadata, case_ids, names)
    if not case_ids or not names:
        raise ValueError(f"Missing backtest case IDs or names in {corpus}.")
    return case_ids, names


def folded(text: str) -> str:
    return normalize("NFKC", text).casefold()


def name_words(text: str) -> str:
    return SEPARATORS.sub(" ", folded(text)).strip()


def source_violations(src: Path, case_ids: set[str], names: set[str]) -> list[str]:
    ids = {case_id: folded(case_id.strip()) for case_id in sorted(case_ids) if case_id.strip()}
    words = {name: f" {name_words(name)} " for name in sorted(names) if name_words(name)}
    violations = []
    for directory, subdirectories, files in src.walk():
        if "__pycache__" in subdirectories:
            subdirectories.remove("__pycache__")
        for filename in files:
            path = directory / filename
            relative = path.relative_to(src.parent)
            content = path.read_text(encoding="utf-8", errors="replace")
            identifiers = folded(relative.as_posix()), folded(content)
            normalized = f" {name_words(relative.as_posix())} ", f" {name_words(content)} "
            violations.extend(f"{relative}: case ID {term!r}" for term, match in ids.items()
                              if any(match in text for text in identifiers))
            violations.extend(f"{relative}: fixture name {term!r}" for term, match in words.items()
                              if any(match in text for text in normalized))
    return sorted(violations)


def main() -> int:
    try:
        case_ids, names = fixture_terms(ROOT / "tests/fixtures/backtest")
        violations = source_violations(ROOT / "src", case_ids, names)
    except (OSError, ValueError) as exc:
        print(f"Anti-overfitting sensor could not inspect the corpus or source: {exc}")
        return 1
    if violations:
        print("Anti-overfitting sensor failed. Fix the general algorithm, never hardcode fixture names")
        print("\n".join(violations))
        return 1
    print("Anti-overfitting sensor: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
