"""Check source module references and handoff documentation offline."""

import ast
import json
import re
import subprocess
import tomllib
from importlib.util import resolve_name
from pathlib import Path

if __package__:
    from .lint_agent_docs import documented_paths
else:
    from lint_agent_docs import documented_paths

ROOT = Path(__file__).resolve().parents[1]


def has_cli_guard(tree):
    for node in tree.body:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            test = node.test
            if len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq):
                left, right = test.left, test.comparators[0]
                if isinstance(right, ast.Name):
                    left, right = right, left
                if (isinstance(left, ast.Name) and left.id == "__name__"
                        and isinstance(right, ast.Constant) and right.value == "__main__"):
                    return True
    return False


def module_errors(root):
    project = tomllib.loads((root / "pyproject.toml").read_text()).get("project", {})
    entrypoints = {target.split(":")[0] for target in project.get("scripts", {}).values()}
    referenced = set()
    candidates = {}
    for folder in ("src", "tests", "checks"):
        for path in (root / folder).rglob("*.py"):
            parts = path.relative_to(root).with_suffix("").parts
            module = ".".join(parts)
            tree = ast.parse(path.read_bytes(), filename=str(path))
            if folder == "src" and path.stem not in {"__init__", "__main__"} and module not in entrypoints and not has_cli_guard(tree):
                candidates[module] = path.relative_to(root)
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    base = resolve_name("." * node.level + (node.module or ""), ".".join(parts[:-1]))
                    imports.add(base)
                    imports.update(f"{base}.{alias.name}" for alias in node.names)
            referenced.update(imports - {module})
    return [f"Import {path} from a real caller or remove the unused module."
            for name, path in sorted(candidates.items()) if name not in referenced]


def violations(root):
    errors = module_errors(root)
    guide = (root / "AGENTS.md").read_text()
    paths = {p for p, directory in documented_paths(guide).items() if p.parts[0] == "src" and not directory}
    paths.update(Path(p) for p in re.findall(r"\bsrc/(?:[\w.-]+/)*[\w-]+\.[\w]+", guide))
    for path in sorted(paths):
        if not (root / path).is_file():
            errors.append(f"Correct the missing {path} reference in AGENTS.md or restore the file.")

    state = json.loads((root / "handoff_state.json").read_text())
    commit = state.get("checkpoint_commit") if isinstance(state, dict) else None
    fix = "Set checkpoint_commit in handoff_state.json to a verified full SHA within 10 commits of HEAD."
    if not isinstance(commit, str) or not re.fullmatch("[a-f0-9]{40}", commit):
        errors.append(fix)
    elif subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=root, capture_output=True).returncode:
        errors.append(fix)
    else:
        count = subprocess.check_output(["git", "rev-list", "--count", f"{commit}..HEAD"], cwd=root)
        if int(count) > 10:
            errors.append(f"Checkpoint is {int(count)} commits behind HEAD. {fix}")
    return errors


def main():
    try:
        errors = violations(ROOT)
    except (OSError, ValueError, SyntaxError, ImportError, subprocess.SubprocessError) as exc:
        errors = [f"Repair the source, documentation, or Git input identified here and rerun the hygiene check: {exc}"]
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
