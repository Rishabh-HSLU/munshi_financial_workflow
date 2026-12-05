#!/usr/bin/env python3
"""Enforce that provider clients live only in src/ai and AI stays engine-free."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AI = ROOT / "src" / "ai"
CLIENTS = {"openai", "httpx", "requests", "anthropic", "google.generativeai"}


def imports(path: Path) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        found.extend((name, node.lineno) for name in names)
    return found


def main() -> int:
    violations = []
    f3_gateway = ROOT / "src" / "ingest" / "pdf_trial_balance.py"
    for path in sorted((ROOT / "src").rglob("*.py")):
        in_ai = AI in path.parents or path == AI
        for name, line in imports(path):
            root_name = name.split(".", 1)[0]
            allowed_f3_gateway = path == f3_gateway and name == "src.ai"
            if not in_ai and (root_name in CLIENTS or ((name == "src.ai" or name.startswith("src.ai.")) and not allowed_f3_gateway)):
                violations.append(f"{path.relative_to(ROOT)}:{line}: {name}")
            if in_ai and (name == "engine" or name.startswith("engine.") or name == "src.engine" or name.startswith("src.engine.")):
                violations.append(f"{path.relative_to(ROOT)}:{line}: {name}")
    if violations:
        print("AI gateway boundary violation; keep AI SDK/client imports inside src/ai/ and remove engine imports from src/ai/:")
        print("\n".join(violations))
        return 1
    print("Single-gateway and AI isolation boundary: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
