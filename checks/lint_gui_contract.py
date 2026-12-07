"""Guard F15's offline static boundary and paths against the live ASGI app."""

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
    if not static.exists() and not feature['passes']:
        return []
    errors = []
    if not static.is_dir():
        errors.append('F15 UI rule broken: src/api/static/ is missing. Fix: add the offline UI directory before marking F15 passing.')
    registered = {(method, route.path) for route in routes
                  for method in (getattr(route, 'methods', None) or ())}
    for method, path in sorted(REQUIRED - registered):
        errors.append(f'F15 route rule broken: {method} {path} is not registered. Fix: register that method and path on the FastAPI app.')
    patterns = [route_pattern(route.path) for route in routes if getattr(route, 'methods', None)]
    for path in sorted(static.rglob('*')):
        relative = path.relative_to(root)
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
            continue
        if EXTERNAL.search(content):
            errors.append(f'F15 offline rule broken: {relative} references an external HTTP(S) or protocol-relative URL. Fix: vendor the resource inside src/api/static/ and use a local URL.')
        for call in API_CALL.finditer(content):
            argument = call[1].strip()
            if not argument.startswith(('"/', "'/", '`/')):
                errors.append(f'F15 inspectable API rule broken: {relative} uses a non-root-literal API target. Fix: use an explicit root-relative path in fetch/axios so the sensor can verify it against live routes.')
        for match in LITERAL.finditer(content):
            target = re.sub(r'\$\{[^}]+\}', '{parameter}', match[1])
            target = re.split(r'[?#]', target)[0]
            # Local assets are files, not API calls; constrain resolution to the static tree.
            asset = (static / target.removeprefix('/static/').lstrip('/')).resolve()
            if asset.is_relative_to(static.resolve()) and asset.is_file():
                continue
            if not any(pattern.fullmatch(target) for pattern in patterns):
                errors.append(f'F15 API drift rule broken: {relative} references unregistered path {target}. Fix: use a registered FastAPI path or register the intended endpoint.')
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
