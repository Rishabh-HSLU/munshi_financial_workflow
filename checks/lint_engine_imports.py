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
            # Engine modules are in src.engine, so one leading relative level
            # resolves to src; two levels can resolve to src.ai.
            if name == "ai" or name.startswith("ai.") or name == "src.ai" or name.startswith("src.ai."):
                module = name
            elif node.level == 2 and (name == "ai" or name.startswith("ai.")):
                module = f"..{name}" if name else ".."
        if module is not None:
            violations.append(f"{path.relative_to(ROOT)}:{node.lineno}: import from {module!r}")
    return violations


def main() -> int:
    violations = []
    if ENGINE.exists():
        for path in sorted(ENGINE.rglob("*.py")):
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
    print("Engine import boundary: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
