#!/usr/bin/env python3
"""Reject imports from src/ai in the engine package."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "src" / "engine"


def imports_ai(path: Path, tree: ast.Module) -> list[str]:
    violations = []
    for node in ast.walk(tree):
        module = None
        if isinstance(node, ast.Import):
            if any(alias.name == "ai" or alias.name.startswith("ai.") or alias.name == "src.ai" or alias.name.startswith("src.ai.") for alias in node.names):
                module = ", ".join(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = node.module or ""
            if name == "ai" or name.startswith("ai.") or name == "src.ai" or name.startswith("src.ai."):
                module = name
            elif any(alias.name == "ai" for alias in node.names):
                if name == "src" or (not name and node.level == len(path.relative_to(ROOT / "src").parts)):
                    module = "src.ai"
        if module is not None:
            violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: import from {module!r}")
    return violations


def check_boundary(package: Path) -> int:
    violations = []
    if package.exists():
        for path in sorted(package.rglob("*.py")):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except (OSError, SyntaxError) as exc:
                print(f"Could not inspect {path.relative_to(ROOT)}: {exc}")
                return 1
            violations.extend(imports_ai(path, tree))
    if violations:
        print("Forbidden src/ai imports found:")
        print("\n".join(violations))
        return 1
    print(f"{package.name.title()} import boundary: OK")
    return 0


def main() -> int:
    return check_boundary(ENGINE)


if __name__ == "__main__":
    raise SystemExit(main())
