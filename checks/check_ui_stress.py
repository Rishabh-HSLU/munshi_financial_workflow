"""Track 6: every repository dataset through local ASGI and Chrome, with mock AI."""
import argparse
from decimal import Decimal as D
import json
import os
import re
from pathlib import Path
import subprocess
from unittest.mock import patch

from fastapi.testclient import TestClient
from checks import check_ui_legibility as ui
from checks.overnight_gate import enabled
from src.api.main import app

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'reports/ui_stress'
SUFFIXES = {'.pdf', '.xlsx', '.xls'}


def datasets(root=ROOT):
    result = subprocess.run(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
                            cwd=root, check=True, capture_output=True, text=True)
    return sorted({root / p for p in result.stdout.split('\0')
                   if p and Path(p).suffix.lower() in SUFFIXES and (root / p).is_file()})


def tie_out(statement):
    for period in ('cy', 'py'):
        assets = statement['total_assets'][period]
        if assets is None:
            continue
        difference = D(assets) - D(statement['total_equity_and_liabilities'][period])
        pending = statement.get('pending_ca_review')
        quarantine = D(pending['amounts'][period]) if pending else D(0)
        if difference + quarantine != 0:
            raise ValueError(f'{period}: draft quarantine does not reconcile exactly')
        if statement.get('is_final_ready') and (difference or pending):
            raise ValueError(f'{period}: Final is not exactly balanced and clear of review')


def backend(path, expected_rejection=None):
    with TestClient(app) as client:
        response = client.post('/ingest', files={'file': (path.name, path.read_bytes())},
                               data={'source_doc_id': path.stem, 'user_id': 'stress-offline'})
        if expected_rejection and response.status_code == 422 and re.search(expected_rejection, response.text, re.I):
            return {'ingest': 422, 'expected_rejection': expected_rejection}
        if response.status_code != 200:
            raise ValueError(f'/ingest HTTP {response.status_code}: {response.text[:500]}')
        tb = response.json()
        for period in ('current_year', 'previous_year'):
            values = [row.get(period + '_debit') for row in tb['lines']]
            if all(v is None for v in values):
                continue
            if sum(D(row[period + '_debit']) - D(row[period + '_credit']) for row in tb['lines']) != 0:
                raise ValueError(f'{period}: ingestion does not balance')
        compiled = client.post('/compile', json={'trial_balance': tb, 'mode': 'draft', 'mappings': {}})
        if compiled.status_code != 200:
            raise ValueError(f'/compile HTTP {compiled.status_code}: {compiled.text[:500]}')
        tie_out(compiled.json())
        return {'ingest': response.status_code, 'compile': compiled.status_code, 'tie_out': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strict', action='store_true')
    args = parser.parse_args(argv)
    if not args.strict and not enabled('track6'):
        print('Track 6 parked; preview with --strict (mock AI only).')
        return 0
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    paths = datasets()
    if not paths:
        raise ValueError('Track 6 requires at least one dataset')
    expectations = json.loads((ROOT / 'tests/fixtures/ui_stress_expectations.json').read_text())
    for index, path in enumerate(paths):
        expected = expectations.get(str(path.relative_to(ROOT)))
        row = {'dataset': str(path.relative_to(ROOT)), 'layer': 'backend', 'nature': None,
               'reason': '', 'status': 'fail'}
        folder = OUT / f'{index:03}-{path.stem}'
        folder.mkdir(exist_ok=True)
        trace = {'console_errors': [], 'page_errors': [], 'http_errors': [], 'http_responses': [],
                 'dom_checks': [], 'screenshots': [], 'status': 'fail'}
        failures = []
        with patch.dict(os.environ, {'AI_PROVIDER': 'mock', 'USD_TO_INR_RATE': '85',
                                     'AI_USAGE_LEDGER': str(folder / 'usage.jsonl')}):
            try:
                row['backend'] = backend(path, expected)
            except Exception as exc:
                failures.append({'layer': 'backend', 'nature': 'deterministic_bug', 'reason': str(exc)})
            # Even backend rejects must reach Chrome: no untested dataset is called passed.
            try:
                with patch.object(ui, 'OUT', folder):
                    ui.run(path.resolve(), True, trace, expected_rejection=expected)
                if trace['status'] != 'pass':
                    raise ValueError('Chrome HTTP/JS/layout checks failed; inspect trace.json')
                if re.search(r'\bF6\b|deterministic compiler|quarantine|abnormal_sign', trace['dom']['text'], re.I):
                    raise ValueError('CA-facing internal jargon')
            except Exception as exc:
                failures.append({'layer': 'ui', 'nature': 'deterministic_bug', 'reason': str(exc)})
            (folder / 'trace.json').write_text(json.dumps(trace, indent=2) + '\n')
        row['failures'] = failures
        if failures:
            row.update(failures[0])
        else:
            row.update(status='pass', reason='ASGI ingestion/compile tie-outs and Chrome HTTP/JS/layout/jargon passed')
        rows.append(row)
        print(json.dumps(row), flush=True)
    (OUT / 'results.json').write_text(json.dumps({'provider': 'mock', 'cost_inr': '0',
                                                'discovered': len(paths), 'tested': len(rows), 'cases': rows}, indent=2) + '\n')
    return int(any(r['status'] != 'pass' for r in rows))


if __name__ == '__main__':
    raise SystemExit(main())
