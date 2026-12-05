#!/usr/bin/env python3
"""Require explicit feature modes and keep deterministic code AI-free."""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALID_MODES = {"deterministic", "probabilistic", "hybrid"}


def main() -> int:
    features = json.loads((ROOT / "feature_list.json").read_text(encoding="utf-8"))
    invalid = [str(feature.get("id", "?")) for feature in features if feature.get("mode") not in VALID_MODES]
    if invalid:
        print(f"Missing or invalid mode for feature(s): {', '.join(invalid)}")
        return 1
    violations = []
    f3_hybrid = any(feature.get("id") == 3 and feature.get("mode") == "hybrid" for feature in features)
    for package in (ROOT / "src" / "engine", ROOT / "src" / "ingest"):
        for path in package.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = ([alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                allowed_f3_gateway = f3_hybrid and path == ROOT / "src" / "ingest" / "pdf_trial_balance.py"
                if any((name == "ai" or name.startswith(("ai.", "src.ai", "..ai"))) and not
                       (allowed_f3_gateway and name == "src.ai") for name in names):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    if violations:
        print("AI imports in deterministic engine/ingest code: " + ", ".join(violations))
        return 1
    print("Feature modes and deterministic import boundary: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
