#!/usr/bin/env python3
"""Require explicit feature modes and keep deterministic code AI-free."""

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALID_MODES = {"deterministic", "probabilistic", "hybrid"}
EXPECTED_STAGE_MODES = {
    "ingest-v2-stage1": "deterministic",
    "ingest-v2-stage2": "hybrid",
    "ingest-v2-stage3": "deterministic",
    "ingest-v2-stage4": "hybrid",
}
DETERMINISTIC_INGEST_MARKERS = ("stage1", "stage_1", "geometry", "stage3", "stage_3", "reconcile", "dedup")


def _imported_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level and any(alias.name == "ai" for alias in node.names):
            return ["..ai"]
        if module == "src" and any(alias.name == "ai" for alias in node.names):
            return ["src.ai"]
        return [("." * node.level + module) if node.level else module]
    return []


def main() -> int:
    features = json.loads((ROOT / "feature_list.json").read_text(encoding="utf-8"))
    invalid = [str(feature.get("id", "?")) for feature in features if feature.get("mode") not in VALID_MODES]
    if invalid:
        print(f"Missing or invalid mode for feature(s): {', '.join(invalid)}")
        return 1
    by_id = {str(feature.get("id")): feature for feature in features}
    for stage_id, expected_mode in EXPECTED_STAGE_MODES.items():
        if stage_id in by_id and by_id[stage_id].get("mode") != expected_mode:
            print(f"Feature {stage_id} must have mode {expected_mode!r}")
            return 1
    violations = []
    f3_hybrid = any(feature.get("id") == 3 and feature.get("mode") == "hybrid" for feature in features)
    stage2_hybrid = by_id.get("ingest-v2-stage2", {}).get("mode") == "hybrid"
    stage4_hybrid = by_id.get("ingest-v2-stage4", {}).get("mode") == "hybrid"
    for package in (ROOT / "src" / "engine", ROOT / "src" / "ingest"):
        for path in package.rglob("*.py"):
            rel_posix = path.relative_to(ROOT).as_posix().lower()
            strictly_deterministic = package.name == "engine" or any(
                marker in rel_posix for marker in DETERMINISTIC_INGEST_MARKERS
            ) or path.name == "excel_trial_balance.py"
            allowed_hybrid_ingest = not strictly_deterministic and (
                (f3_hybrid and path == ROOT / "src" / "ingest" / "pdf_trial_balance.py")
                or (stage2_hybrid and path.stem.lower().startswith(("stage2", "stage_2")))
                or (stage4_hybrid and path.stem.lower().startswith(("stage4", "stage_4")))
            )
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = _imported_names(node)
                if any(
                    (name == "ai" or name.startswith(("ai.", "src.ai", "..ai", ".ai")) or name == "cohere" or name.startswith("cohere."))
                    and not (allowed_hybrid_ingest and name == "src.ai")
                    for name in names
                ):
                    violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    if violations:
        print("AI imports in deterministic engine/ingest code: " + ", ".join(violations))
        return 1
    print("Feature modes and deterministic import boundary: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
