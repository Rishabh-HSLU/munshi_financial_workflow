"""Keep the books package deterministic and its arithmetic decimal-based."""

import ast
from importlib.util import resolve_name
from pathlib import Path

BOOKS = Path(__file__).resolve().parents[1] / "src" / "books"


def violations(books=BOOKS):
    errors = []
    for path in sorted(books.rglob("*.py")):
        package = ".".join(("src", "books", *path.parent.relative_to(books).parts))
        tree = ast.parse(path.read_bytes(), filename=str(path))
        float_names = {"float"}
        for node in ast.walk(tree):
            imports = []
            if isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                imports = [base, *(f"{base}.{alias.name}" for alias in node.names)]
                if base == "builtins":
                    float_names.update(a.asname or a.name for a in node.names if a.name == "float")
            if any(name == "src.ai" or name.startswith("src.ai.") for name in imports):
                errors.append(f"{path}:{node.lineno}: Use deterministic books inputs and calculations here.")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id in float_names
                or isinstance(node.func, ast.Attribute) and node.func.attr == "float"
            ):
                errors.append(f"{path}:{node.lineno}: Construct Decimal from an exact string here.")
    return errors


if __name__ == "__main__":
    problems = violations()
    print("\n".join(problems) if problems else "Books imports and decimal arithmetic: OK")
    raise SystemExit(bool(problems))
