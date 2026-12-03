#!/usr/bin/env python3
"""Reject spreadsheet, PDF, and CSV files outside tests/fixtures."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ALLOWED = (Path("tests") / "fixtures").as_posix()
FORBIDDEN_SUFFIXES = {".xlsx", ".xls", ".pdf", ".csv"}


def main() -> int:
    violations = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in FORBIDDEN_SUFFIXES:
            continue
        relative = path.relative_to(ROOT).as_posix()
        if not (relative == ALLOWED or relative.startswith(ALLOWED + "/")):
            violations.append(relative)
    if violations:
        print("Restricted file types found outside tests/fixtures:")
        print("\n".join(sorted(violations)))
        return 1
    print("Restricted file locations: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
