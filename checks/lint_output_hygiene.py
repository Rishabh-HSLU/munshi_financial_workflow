"""Require one flat, replaceable export directory per backtest case."""

from datetime import date
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = Path("reports/backtest_drafts")
ALLOWED = (Path("tests/fixtures"), Path("docs/references"), Path("datasets"))
SUFFIXES = {".pdf", ".xlsx", ".xls", ".csv"}
LOCAL = {".git", ".venv", ".agents", ".codex", ".aws", ".idea", "__pycache__", "holdout_test", "node_modules", "dist"}
FILENAME = re.compile(r"statement-(\d{4}-\d{2}-\d{2})\.(pdf|xlsx|csv)")


def output_violations(root: Path) -> list[str]:
    corpus = root / "tests/fixtures/backtest"
    case_ids = {p.parent.name for name in ("manifest.json", "expected.json") for p in corpus.glob(f"*/{name}")}
    case_ids.update(p.stem for p in (corpus / "raw").glob("*.pdf"))
    violations = []
    for directory, subdirectories, files in root.walk():
        subdirectories[:] = [name for name in subdirectories if name not in LOCAL]
        for name in [*subdirectories, *files]:
            path = directory / name
            relative = path.relative_to(root)
            if any(relative.is_relative_to(allowed) for allowed in ALLOWED):
                continue
            if path.is_symlink():
                if relative == OUTPUT or relative.is_relative_to(OUTPUT):
                    violations.append(f"Remove output symlink: {relative}")
                continue
            if relative.is_relative_to(OUTPUT):
                parts = relative.relative_to(OUTPUT).parts
                if not parts:
                    continue
                if parts[0] not in case_ids:
                    violations.append(f"Unknown/duplicate case folder: {relative}; use the fixture case ID")
                elif path.is_dir() and len(parts) > 1:
                    violations.append(f"Nested/duplicate export folder: {relative}; keep files directly in {OUTPUT / parts[0]}/")
                elif path.is_file():
                    match = FILENAME.fullmatch(name)
                    valid = len(parts) == 2 and match is not None
                    if valid:
                        try:
                            date.fromisoformat(match[1])
                        except ValueError:
                            valid = False
                    if not valid:
                        violations.append(f"Noncanonical export: {relative}; use statement-YYYY-MM-DD.pdf/.xlsx/.csv")
            elif path.is_file() and path.suffix.lower() in SUFFIXES:
                violations.append(f"Stray export: {relative}; move fixtures to tests/fixtures/, references to docs/references/, or regenerate in {OUTPUT}/<case_id>/")
            elif (path.is_dir() and relative != Path("src/export")
                  and not relative.is_relative_to(Path("reports/debug")) and (
                name in case_ids or any(name.startswith(case + "-") for case in case_ids)
                or re.fullmatch(r"(?:exports?|outputs?|backtest_drafts)(?:[-_].*)?", name, re.I)
            )):
                violations.append(f"Stray export folder: {relative}; remove it and regenerate in {OUTPUT}/<case_id>/")
    return sorted(set(violations))


def main() -> int:
    violations = output_violations(ROOT)
    if violations:
        print("Output Hygiene Sensor failed:")
        print("\n".join(violations))
        print("Delete stale generated folders/files after review; never delete source fixtures. "
              "Rerun ./init.sh to regenerate canonical mock outputs and recheck hygiene.")
        return 1
    print("Output Hygiene Sensor: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
