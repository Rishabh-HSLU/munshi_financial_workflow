#!/usr/bin/env python3
"""Keep spreadsheet, PDF, and CSV files in fixtures or generated reports."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ALLOWED = (Path("tests/fixtures"), Path("reports"), Path("docs/references"))
FORBIDDEN_SUFFIXES = {".xlsx", ".xls", ".pdf", ".csv"}


def main() -> int:
    violations = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in FORBIDDEN_SUFFIXES:
            continue
        relative = path.relative_to(ROOT)
        if not any(relative.is_relative_to(directory) for directory in ALLOWED):
            violations.append(relative.as_posix())
    if violations:
        print("Restricted file types found outside tests/fixtures, reports and docs/references:")
        print("\n".join(sorted(violations)))
        return 1
    print("Restricted file locations: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
