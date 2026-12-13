"""Audit Python changes since HEAD.

Use an inline # audit: allow on intentional findings. For a removed test,
a replacement comment may name the removed scope: # audit: allow deleted Class.test_name
"""
import ast
from io import StringIO
from pathlib import Path
import re
import subprocess
import tokenize

ROOT = Path(__file__).resolve().parents[1]
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def allowed_lines(source):
    return {token.start[0] for token in tokenize.generate_tokens(StringIO(source).readline)
            if token.type == tokenize.COMMENT and re.match(r"#\s*audit:\s*allow\b", token.string)}


def test_defs(tree, prefix=()):
    for node in ast.iter_child_nodes(tree):
        scope = prefix
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = (*prefix, node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                yield scope, node.lineno
        yield from test_defs(node, scope)


def findings(path, before, after, added):
    tree = ast.parse(after)
    allowed = allowed_lines(after)
    if path.startswith("tests/"):
        removed = dict(test_defs(ast.parse(before)))
        old_allowed = allowed_lines(before)
        current = dict(test_defs(tree))
        source_lines = after.splitlines()
        permitted = {source_lines[line - 1].strip() for line in added & allowed}
        for name, lineno in removed.items():
            marker = f"# audit: allow deleted {'.'.join(name)}"
            if name not in current and lineno not in old_allowed and marker not in permitted:
                yield f"{path}:{lineno}: deleted {'.'.join(name)}"
    for node in ast.walk(tree):
        lines = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if ast.unparse(target) in {"unittest.skip", "unittest.skipIf", "unittest.skipUnless"}:
                    if target.lineno in added and target.lineno not in allowed:
                        yield f"{path}:{target.lineno}: unittest skip decorator"
        elif isinstance(node, ast.Call):
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "skipTest"
                    or isinstance(node.func, ast.Name) and node.func.id == "skipTest"):
                lines.add(node.func.end_lineno)
        elif isinstance(node, ast.ExceptHandler):
            if node.type is None:
                lines.add(node.lineno)
            elif (isinstance(node.type, ast.Name) and node.type.id == "Exception"
                  and len(node.body) == 1 and isinstance(node.body[0], ast.Pass)):
                lines.update((node.lineno, node.body[0].lineno))
        if lines & added and not lines & allowed:
            yield f"{path}:{min(lines)}: skipTest or broad exception handler"


def audit(root):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True)

    tracked = git("diff", "--no-renames", "--name-only", "-z", "HEAD", "--", "*.py").split("\0")
    new = git("ls-files", "--others", "--exclude-standard", "-z", "--", "*.py").split("\0")
    for path in filter(None, tracked + new):
        file = root / path
        after = file.read_text() if file.is_file() else ""
        before = ""
        if path in new:
            added = set(range(1, len(after.splitlines()) + 1))
        else:
            diff = git("--literal-pathspecs", "diff", "--no-ext-diff", "--no-renames", "-U0", "HEAD", "--", path)
            added = set()
            for start, count in HUNK.findall(diff):
                added.update(range(int(start), int(start) + int(count or 1)))
            if path.startswith("tests/") and "new file mode " not in diff.split("@@", 1)[0]:
                before = git("show", f"HEAD:{path}")
        yield from findings(path, before, after, added)


if __name__ == "__main__":
    errors = list(audit(ROOT))
    if errors:
        print("\n".join(errors))
    raise SystemExit(bool(errors))
