#!/usr/bin/env python3
"""Keep spreadsheet, PDF, and CSV files in fixtures or generated reports."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ALLOWED = (Path("tests/fixtures"), Path("reports"), Path("docs/references"), Path("datasets"))
FORBIDDEN_SUFFIXES = {".xlsx", ".xls", ".pdf", ".csv"}
IGNORED_DIRS = {".git", ".venv", ".agents", ".aws", ".codex", ".idea", "__pycache__", "holdout_test", "node_modules", "dist"}


def main() -> int:
    violations = []
    for directory, subdirectories, files in ROOT.walk():
        subdirectories[:] = [name for name in subdirectories if name not in IGNORED_DIRS]
        for name in files:
            path = directory / name
            if path.suffix.lower() not in FORBIDDEN_SUFFIXES:
                continue
            relative = path.relative_to(ROOT)
            if not any(relative.is_relative_to(directory_name) for directory_name in ALLOWED):
                violations.append(relative.as_posix())
    if violations:
        print("Restricted file types found outside tests/fixtures, reports and docs/references:")
        print("\n".join(sorted(violations)))
        return 1
    print("Restricted file locations: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
