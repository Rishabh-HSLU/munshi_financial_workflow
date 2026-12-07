"""Guard F15's offline static boundary and paths against the live ASGI app."""

import ast
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = {
    ('GET', '/'), ('POST', '/detect-entity'), ('POST', '/suggest-mappings'),
    ('POST', '/ingest'), ('POST', '/compile'), ('POST', '/export/{file_format}'),
}
# Inspect root-relative literals in HTML, JS, CSS and JSON, including template literals.
LITERAL = re.compile(r'''["'`](/(?!/)[^"'`<>\n]*)["'`]''')
API_CALL = re.compile(r'''\b(?:fetch|axios(?:\.(?:get|post|put|patch|delete))?)\s*\(\s*([^,\n]+)''')
EXTERNAL = re.compile(r'https?://|(?<=["\'`(])//[\w.-]', re.I)
WORKFLOW_TARGETS = {'/ingest', '/detect-entity', '/suggest-mappings', '/compile', '/export/'}
STATIC_FILES = {'index.html', 'style.css', 'app.js'}
PERSISTENCE_IMPORTS = {'sqlite3', 'sqlalchemy', 'shelve', 'pickle', 'redis'}
F15A_HOOKS = {
    'drop-zone': 'add a single upload/drop element with data-testid="drop-zone"',
    'statement-pane': 'add the left interactive statement container with data-testid="statement-pane"',
    'pdf-preview': 'add the right PDF preview iframe with data-testid="pdf-preview"',
    'refresh-pdf': 'add a Refresh PDF button with data-testid="refresh-pdf"',
    'auto-refresh-pdf': 'add a checkbox or role="switch" control with data-testid="auto-refresh-pdf"',
}

F15B_HOOKS = {
    'attention-strip': {'div', 'section', 'aside', 'header', 'p'},
    'attention-list': {'div', 'section', 'aside', 'ul', 'ol'},
}


F15C_HOOKS = {
    'edit-fy': {'button'}, 'edit-entity': {'button'}, 'edit-layout': {'button'},
    'edit-ledger': {'button'}, 'add-year-end-adjustment': {'button'},
    'adjustment-editor': {'dialog', 'form', 'section'},
    'adjustment-purpose': {'input', 'textarea'}, 'adjustment-lines': {'textarea'},
    'save-adjustment': {'button'}, 'cancel-adjustment': {'button'},
}


def f15c_violations(static):
    parser = ShellMarkup()
    for path in sorted(static.rglob('*')):
        if path.is_file() and path.suffix in {'.html', '.js'}:
            parser.feed(path.read_text())
    errors = []
    for hook, tags in F15C_HOOKS.items():
        matches = [(tag, attrs) for tag, attrs in parser.elements if attrs.get('data-testid') == hook]
        if not matches or (hook != 'edit-ledger' and len(matches) != 1) or any(tag not in tags for tag, _ in matches):
            errors.append(f'F15c hook {hook}: expose real markup with the documented element type and cardinality.')
    return errors


def f15b_violations(static: Path) -> list[str]:
    parser = ShellMarkup()
    try:
        for path in sorted(static.rglob('*')):
            if path.is_file() and not path.is_symlink() and path.suffix in {'.html', '.js'}:
                parser.feed(path.read_text(encoding='utf-8'))
                parser.close()
    except UnicodeDecodeError:
        return ['F15b markup rule broken: invalid UTF-8. Fix: save static markup as UTF-8.']
    errors = []
    for hook, tags in F15B_HOOKS.items():
        matches = [tag for tag, attrs in parser.elements if attrs.get('data-testid') == hook]
        if len(matches) != 1 or matches[0] not in tags:
            errors.append(f'F15b attention hook rule broken: {hook}. Fix: expose one data-testid="{hook}" on {", ".join(sorted(tags))}.')
    return errors


class ShellMarkup(HTMLParser):
    """Inspect actual tags, including declarative tags in JS templates, not comments."""

    def __init__(self):
        super().__init__()
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def f15a_violations(static: Path) -> list[str]:
    parser = ShellMarkup()
    for path in sorted(static.rglob('*')):
        if path.is_file() and not path.is_symlink() and path.suffix in {'.html', '.js'}:
            try:
                parser.feed(path.read_text(encoding='utf-8'))
                parser.close()
            except UnicodeDecodeError:
                return ['F15a markup rule broken: static markup is not UTF-8. Fix: save HTML/JavaScript as UTF-8 and expose the shell hooks in markup.']
    errors = []
    for hook, fix in F15A_HOOKS.items():
        matches = [(tag, attrs) for tag, attrs in parser.elements if attrs.get('data-testid') == hook]
        valid = len(matches) == 1
        if valid:
            tag, attrs = matches[0]
            valid = (tag == 'iframe' if hook == 'pdf-preview' else
                     tag == 'button' if hook == 'refresh-pdf' else
                     (tag == 'input' and attrs.get('type', '').lower() == 'checkbox'
                      or attrs.get('role') == 'switch') if hook == 'auto-refresh-pdf' else
                     tag in {'div', 'section', 'main', 'article', 'aside', 'form', 'label', 'input'})
        if not valid:
            errors.append(f'F15a shell hook rule broken: {hook} must occur once on the expected element. Fix: {fix}; keep that hook unique.')
    for tag, attrs in parser.elements:
        if (tag == 'input' and 'required' in attrs
                and attrs.get('type', '').lower() != 'hidden'
                and 'source_doc_id' in {attrs.get('name'), attrs.get('id')}):
            errors.append('F15a upload rule broken: manual source_doc_id input is required. Fix: remove the required attribute and derive source_doc_id from the filename so dropping a file starts ingestion without a form.')
    return errors


def route_pattern(path: str) -> re.Pattern:
    parts = re.split(r'(\{[^{}]+\})', path)
    return re.compile(''.join(r'[^/]+' if part.startswith('{') else re.escape(part)
                              for part in parts))


def violations(root: Path, routes) -> list[str]:
    catalog = json.loads((root / 'feature_list.json').read_text())
    feature = next((f for f in catalog if str(f['id']) in {'15', 'F15'}), None)
    if feature is None:
        return ['F15 catalog rule broken: F15 is missing. Fix: add the deterministic F15 target with passes=false.']
    static = root / 'src/api/static'
    shell_active = any(str(f['id']) in {'15a', 'F15a'} and f['passes'] is True for f in catalog)
    attention_active = any(str(f['id']) in {'15b', 'F15b'} and f['passes'] is True for f in catalog)
    if not static.exists() and not feature['passes'] and not shell_active and not attention_active:
        return []
    errors = f15a_violations(static) if shell_active else []
    if any(str(f['id']) in {'15c', 'F15c'} and f['passes'] is True for f in catalog):
        errors.extend(f15c_violations(static))
    if attention_active:
        errors.extend(f15b_violations(static))
    for path in sorted((root / 'src/api').rglob('*.py')):
        try:
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            errors.append(f'F15 stateless inspection rule broken: cannot parse {path.relative_to(root)} ({exc}). Fix: provide valid UTF-8 Python so imports can be checked.')
            continue
        for node in ast.walk(tree):
            modules = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                       else [node.module or ''] if isinstance(node, ast.ImportFrom) and not node.level else [])
            for module in modules:
                if module.split('.')[0] in PERSISTENCE_IMPORTS:
                    errors.append(f'F15 stateless API rule broken: {path.relative_to(root)} imports {module}. Fix: remove the persistence/session import and pass workflow state explicitly in request/response JSON.')
    if not static.is_dir():
        errors.append('F15 UI rule broken: src/api/static/ is missing. Fix: add the offline UI directory before marking F15 passing.')
    registered = {(method, route.path) for route in routes
                  for method in (getattr(route, 'methods', None) or ())}
    for method, path in sorted(REQUIRED - registered):
        errors.append(f'F15 route rule broken: {method} {path} is not registered. Fix: register that method and path on the FastAPI app.')
    patterns = [route_pattern(route.path) for route in routes if getattr(route, 'methods', None)]
    referenced = set()
    files = [path for path in static.rglob('*') if path.is_file() or path.is_symlink()]
    if len(files) > 3:
        errors.append('F15 UI file budget rule broken: src/api/static/ has more than 3 files. Fix: consolidate the UI into index.html, style.css, and app.js.')
    line_count = 0
    for path in sorted(static.rglob('*')):
        relative = path.relative_to(root)
        if (path.is_file() or path.is_symlink()) and path.relative_to(static).as_posix() not in STATIC_FILES:
            errors.append(f'F15 UI allowlist rule broken: {relative} is not allowed. Fix: consolidate its content into top-level index.html, style.css, or app.js and remove this file.')
        if path.name in {'package.json', 'node_modules'}:
            errors.append(f'F15 zero-build rule broken: {relative} is forbidden. Fix: remove it and use plain offline HTML/CSS/JavaScript.')
        if path.is_symlink():
            errors.append(f'F15 offline boundary rule broken: {relative} is a symlink. Fix: store the asset directly inside src/api/static/.')
            continue
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            errors.append(f'F15 UI text rule broken: {relative} is not UTF-8 text. Fix: use UTF-8 HTML, CSS, or JavaScript within the allowed files.')
            continue
        line_count += len(content.splitlines())
        if EXTERNAL.search(content):
            errors.append(f'F15 offline rule broken: {relative} references an external HTTP(S) or protocol-relative URL. Fix: vendor the resource inside src/api/static/ and use a local URL.')
        for call in API_CALL.finditer(content):
            argument = call[1].strip()
            if not argument.startswith(('"/', "'/", '`/')):
                errors.append(f'F15 inspectable API rule broken: {relative} uses a non-root-literal API target. Fix: use an explicit root-relative path in fetch/axios so the sensor can verify it against live routes.')
        for match in LITERAL.finditer(content):
            target = re.sub(r'\$\{[^}]+\}', '{parameter}', match[1])
            target = re.split(r'[?#]', target)[0]
            referenced.update(required for required in WORKFLOW_TARGETS
                              if target == required or required == '/export/' and target.startswith(required))
            # Local assets are files, not API calls; constrain resolution to the static tree.
            asset = (static / target.removeprefix('/static/').lstrip('/')).resolve()
            if asset.is_relative_to(static.resolve()) and asset.is_file():
                continue
            if not any(pattern.fullmatch(target) for pattern in patterns):
                errors.append(f'F15 API drift rule broken: {relative} references unregistered path {target}. Fix: use a registered FastAPI path or register the intended endpoint.')
    if line_count > 600:
        errors.append(f'F15 UI line budget rule broken: static files total {line_count} lines (maximum 600). Fix: simplify the UI to at most 600 combined lines across index.html, style.css, and app.js.')
    if static.is_dir():
        for target in sorted(WORKFLOW_TARGETS - referenced):
            errors.append(f'F15 workflow coverage rule broken: static UI does not reference {target}. Fix: wire the corresponding workflow action to an explicit root-relative API target in the UI.')
    return sorted(set(errors))


def main() -> int:
    sys.path.insert(0, str(ROOT))
    try:
        from src.api.main import app
        errors = violations(ROOT, app.routes)
    except Exception as exc:
        errors = [f'F15 inspection rule broken: cannot inspect catalog, static files or live routes ({exc}). Fix: repair the input or app import and rerun this sensor.']
    if errors:
        print('\n'.join(errors))
        return 1
    print('GUI contract sensor: OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
