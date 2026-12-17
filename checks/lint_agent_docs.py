"""Check the AGENTS.md map and the placement of generated files."""

import json
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[1]
LINE_CAP = 250
REPORTS = Path("reports")
LOCAL_DIRECTORIES = {".agents", ".aws", ".codex", ".git", ".idea", ".venv", "holdout_test"}
TREE_ENTRY = re.compile(r"((?:│   |    )*(?:[├└]── )?)([\w.-]+)(/?)")
ARTIFACT_DIRECTORY = {"debug", "diagnostics", "dumps", "report", "reports", "traces", "backtest_drafts"}
ARTIFACT_NAME = re.compile(
    r"(?:^|[._-])(?:debug|diagnostics?|dumps?|reports?|traces?)(?:[._-]|$)"
    r"|^backtest(?:[._-].+)?\.(?:json|jsonl)$|\.log(?:\.\d+)?$|\.jsonl$",
    re.IGNORECASE,
)


def documented_paths(guide: str) -> dict[Path, bool]:
    lines = guide.splitlines()
    if len(lines) >= LINE_CAP:
        raise ValueError(f"Keep AGENTS.md under {LINE_CAP} lines ({len(lines)} found).")
    _, opening, remainder = guide.partition("```text\n")
    tree, closing, _ = remainder.partition("\n```")
    if not opening or not closing or not tree:
        raise ValueError("Keep the directory map in a fenced text block in AGENTS.md.")

    entries = {}
    parents = []
    for line in tree.splitlines():
        match = TREE_ENTRY.fullmatch(line)
        if not match or match[2] in {".", ".."}:
            raise ValueError(f"Invalid AGENTS.md tree entry: {line!r}")
        prefix, name, directory = match.groups()
        depth = len(prefix) // 4
        if depth > len(parents) or (prefix and not prefix.endswith("── ")):
            raise ValueError(f"Missing parent directory in the AGENTS.md tree: {line!r}")
        parents = parents[:depth]
        path = Path(*parents, name)
        if path in entries:
            raise ValueError(f"Duplicate AGENTS.md tree entry: {path}")
        entries[path] = bool(directory)
        if directory:
            parents.append(name)
    return entries


def tree_violations(root: Path, entries: dict[Path, bool]) -> list[str]:
    actual = {path.relative_to(root) for path in root.iterdir()
              if path.is_dir() and path.name not in LOCAL_DIRECTORIES | {"__pycache__"}}
    for directory, subdirectories, files in (root / "src").walk():
        if "__pycache__" in subdirectories:
            subdirectories.remove("__pycache__")
        actual.update((directory / name).relative_to(root) for name in subdirectories)
        actual.update((directory / name).relative_to(root) for name in files if name.endswith(".py"))
    checks_root = root / "checks"
    if checks_root.is_dir():
        for directory, subdirectories, files in checks_root.walk():
            if "__pycache__" in subdirectories:
                subdirectories.remove("__pycache__")
            actual.update((directory / name).relative_to(root) for name in subdirectories)
            actual.update((directory / name).relative_to(root)
                          for name in files if name.endswith((".py", ".sh")))

    violations = [f"Undocumented path: {path}" for path in sorted(actual - entries.keys())]
    for path, directory in sorted(entries.items()):
        if path == REPORTS and directory and not (root / path).exists():
            continue
        full_path = root / path
        if not (full_path.is_dir() if directory else full_path.is_file()):
            kind = "directory" if directory else "file"
            violations.append(f"Documented {kind} is missing: {path}")
    if entries.get(REPORTS) is not True:
        violations.append("Document reports/ in the AGENTS.md tree.")
    return violations


TOP_DIRECTORIES = {"checks", "datasets", "docs", "frontend", "reports", "src", "tests"}
MARKDOWN_FILES = {Path("AGENTS.md"), Path("docs/references/UI_BLUEPRINT.md"), Path("docs/references/STATUTORY_BLUEPRINT.md"),
                  Path("docs/references/hybrid_ingestion_v2.md"), Path("docs/references/LOOP_OBJECTIVES.md"),
                  Path("tests/fixtures/backtest/README.md")}
DOC_FILES = {Path("docs/references/STATUTORY_BLUEPRINT.md"), Path("docs/references/UI_BLUEPRINT.md"),
             Path("docs/references/hybrid_ingestion_v2.md"), Path("docs/references/LOOP_OBJECTIVES.md"),
             Path("docs/references/balance_sheet_reference.png"),
             Path("docs/references/balance_sheet_ref.png"), Path("docs/references/note_2.png")}


def allowlist_violations(root: Path) -> list[str]:
    violations = []
    for path in root.iterdir():
        if path.is_dir() and path.name not in TOP_DIRECTORIES | LOCAL_DIRECTORIES | {"__pycache__"}:
            violations.append(f"Unapproved top-level directory: {path.name}")
    for directory, subdirectories, files in root.walk():
        if directory == root:
            subdirectories[:] = [d for d in subdirectories if d not in LOCAL_DIRECTORIES | {"reports", "__pycache__", "node_modules", "dist", ".astryx"}]
        else:
            subdirectories[:] = [d for d in subdirectories if d not in {"__pycache__", "node_modules", "dist", ".astryx"}]
        for name in files:
            path = (directory / name).relative_to(root)
            if path.suffix.lower() in {".md", ".markdown"} and path not in MARKDOWN_FILES and path.parts[0] != "frontend":
                violations.append(f"Unapproved Markdown document: {path}")
            if path.parts[0] == "docs" and path not in DOC_FILES:
                violations.append(f"Unapproved docs file: {path}")
        if directory.relative_to(root).parts[:1] == ("docs",) and directory.relative_to(root) not in {Path("docs"), Path("docs/references")}:
            violations.append(f"Unapproved docs directory: {directory.relative_to(root)}")
    return violations


def hygiene_violations(root: Path) -> list[str]:
    violations = []
    ignored = subprocess.run(["git", "check-ignore", "--no-index", "--quiet", "reports/"],
                             cwd=root, check=False)
    if ignored.returncode != 0:
        violations.append("Git must ignore reports/. Add '/reports/' to .gitignore.")
    if (root / REPORTS).is_symlink():
        violations.append("reports/ must be a directory inside the repository.")
    tracked = subprocess.run(["git", "ls-files", "-z", "--", "reports"],
                             cwd=root, check=True, capture_output=True, text=True).stdout
    # Exact-path exceptions: the benchmark harness and its regression lock are
    # hand-maintained sources that live under reports/ (still git-ignored as a
    # whole; only these two files are force-added).
    tracked_exceptions = {"reports/benchmark_extractors.py", "reports/dev_regression_lock.json"}
    violations.extend(f"Remove generated file from the Git index: {path}"
                      for path in tracked.split("\0") if path and path not in tracked_exceptions)

    for directory, subdirectories, files in root.walk():
        excluded = {"__pycache__", "node_modules", "dist", ".astryx"}
        if directory == root:
            excluded |= LOCAL_DIRECTORIES | {REPORTS.name}
        subdirectories[:] = [name for name in subdirectories if name not in excluded]
        for name in files:
            path = (directory / name).relative_to(root)
            in_artifact_directory = any(part.casefold() in ARTIFACT_DIRECTORY for part in path.parts[:-1])
            named_artifact = path.suffix != ".py" and ARTIFACT_NAME.search(name)
            if in_artifact_directory or named_artifact:
                violations.append(f"Move generated debug/report file to reports/: {path}")
    return sorted(violations)


def ui_doc_violations(root):
    catalog = json.loads((root / 'feature_list.json').read_text())
    blueprint = (root / 'docs/references/UI_BLUEPRINT.md').read_text()
    errors = []
    for key in ('15a', '15b'):
        feature = next(f for f in catalog if str(f['id']) == key)
        status = 'active' if feature['passes'] else 'pending'
        section = blueprint.split('## F' + key + ' objective', 1)[-1].split('\n## ', 1)[0]
        if not re.search(r'\b' + status + r'\b', section) or re.search(r'passes[:=]\s*(?:`?\s*)' + str(not feature['passes']).lower(), section):
            errors.append(f'UI blueprint F{key} status must match catalog: {status}.')
    return errors


def main() -> int:
    guide = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    try:
        entries = documented_paths(guide)
    except ValueError as exc:
        print(f"Doc-drift & hygiene sensor failed: {exc}")
        return 1
    violations = tree_violations(ROOT, entries) + hygiene_violations(ROOT) + allowlist_violations(ROOT) + ui_doc_violations(ROOT)
    if len((ROOT / "progress.txt").read_text().splitlines()) >= 45:
        violations.append("Keep progress.txt under 45 lines with only four recent milestones.")
    for requirement in ("Python 3.13+", "uv", "pdftotext", "pdftoppm",
                        "AI_BASE_URL", "reads environment variables", "does not auto-load `.env`"):
        if requirement not in guide:
            violations.append(f"AGENTS.md must document {requirement}.")
    if violations:
        print("Doc-drift & hygiene sensor failed. Update AGENTS.md to match the repo and keep generated files in reports/.")
        print("\n".join(violations))
        return 1
    print("Doc-drift & hygiene sensor: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
