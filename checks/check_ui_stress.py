"""Track 6: every repository dataset through local ASGI and Chrome, with mock AI."""
import argparse
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from decimal import Decimal as D
import json
import os
import re
import shutil
from zoneinfo import ZoneInfo
from pathlib import Path
import subprocess
from unittest.mock import patch

from fastapi.testclient import TestClient
from checks import check_ui_legibility as ui
from checks.backtest import Budget, run_case
from checks.overnight_gate import enabled
from src.api.main import app

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'reports/ui_stress'
SUFFIXES = {'.pdf', '.xlsx', '.xls'}


def datasets(root=ROOT):
    tracked = set(
        subprocess.run(['git', 'ls-files', '--cached', '-z'],
                       cwd=root, check=True, capture_output=True, text=True).stdout.split('\0')
    )
    result = subprocess.run(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
                            cwd=root, check=True, capture_output=True, text=True)
    paths = []
    for p in result.stdout.split('\0'):
        if not p:
            continue
        rel = Path(p)
        if rel.suffix.lower() not in SUFFIXES or not (root / rel).is_file():
            continue
        # Untracked dev_corpus smoke copies under tests/fixtures/backtest/ are verified by evals, not Track 6.
        if (
            p not in tracked
            and rel.parent == Path('tests/fixtures/backtest')
            and re.fullmatch(r'TB\d+\.(?:pdf|xlsx|xls)', rel.name, re.I)
        ):
            continue
        paths.append(root / rel)
    return sorted(set(paths))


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


def period_for(path):
    """Reuse only the corpus's verified transcription for this exact input/source."""
    for manifest_path in sorted((ROOT / 'tests/fixtures/backtest').glob('*/manifest.json')):
        manifest = json.loads(manifest_path.read_text())
        inputs = manifest['inputs']
        exact = [p for p in inputs if (manifest_path.parent / p.get('file', p.get('pdf', ''))).resolve() == path.resolve()]
        source = ((manifest_path.parent / manifest['source_file']) if 'source_file' in manifest
                  else manifest_path.parent.parent / 'raw' / (manifest_path.parent.name + '.pdf'))
        if not exact and source.resolve() == path.resolve() and len(inputs) == 1:
            exact = inputs
        if exact:
            if sha256(source.read_bytes()).hexdigest() != manifest['source_sha256']:
                raise ValueError('Verified OCR publisher source hash mismatch')
            return dict(exact[0])
    return {}


def dataset_backtest(path, folder, period, contract, financial_year=None):
    """Exercise the actual F11 validation runner for every inventoried file."""
    case = folder / ('stress-' + sha256(str(path.relative_to(ROOT)).encode()).hexdigest()[:16])
    if case.exists():
        shutil.rmtree(case)
    case.mkdir()
    source = case / ('input' + path.suffix.lower())
    shutil.copyfile(path, source)
    today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
    year = today.year - (today.month < 4)
    header = financial_year or {}
    entry = dict(period, file=source.name,
                 fy_start=period.get('fy_start', header.get('financial_year_start', f'{year}-04-01')),
                 fy_end=period.get('fy_end', header.get('financial_year_end', f'{year+1}-03-31')))
    opening = contract.get('category') == 'opening_difference'
    manifest = dict(source_file=source.name, source_sha256=sha256(source.read_bytes()).hexdigest(),
                    expected_outcome='reject_opening_difference' if opening else 'validate', inputs=[entry])
    if opening:
        manifest['expected_reason'] = 'opening'
    (case / 'manifest.json').write_text(json.dumps(manifest) + '\n')
    try:
        row = run_case(case, mode='mock', budget=Budget(D(0)), debug_root=folder / 'backtest_debug')
    finally:
        source.unlink(missing_ok=True)
    evidence = asdict(row)
    expected = contract.get('pattern')
    if expected and row.status == 'pass' and not opening:
        raise ValueError('Backtest accepted a dataset required to reject')
    accepted = row.status == 'fail' and expected and (re.search(expected, row.reason, re.I) or
        (contract.get('category') == 'offline_ocr_unavailable' and row.nature == 'fixture_contract_error'
         and 'No verified mock transcription' in row.reason))
    if accepted:
        evidence['observed_status'] = row.status
        evidence['status'] = 'expected_rejection'
    elif row.status != 'pass':
        raise ValueError('Backtest ' + str(row.nature) + ': ' + row.reason)
    if D(row.cost_inr) != 0:
        raise ValueError('Mock dataset backtest incurred a non-zero cost')
    return evidence


def backend(path, expected_rejection=None, expected_total=None):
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
        total = sum(D(row['current_year_debit']) for row in tb['lines'])
        if expected_total is not None and total != D(expected_total):
            raise ValueError('Closing leaf total differs from verified corpus reference')
        detected = client.post('/detect-entity', json={'trial_balance': tb})
        if detected.status_code != 200:
            raise ValueError(f'/detect-entity HTTP {detected.status_code}')
        detection = detected.json()
        entity = 'proprietorship' if detection.get('ambiguous') else detection['entity_type']
        compiled = client.post('/compile', json={'trial_balance': tb, 'entity_type': entity, 'mode': 'draft', 'mappings': {}})
        if compiled.status_code != 200:
            raise ValueError(f'/compile HTTP {compiled.status_code}: {compiled.text[:500]}')
        tie_out(compiled.json())
        return {'ingest': response.status_code, 'compile': compiled.status_code, 'tie_out': True,
                'leaf_total': str(total), 'financial_year': tb['header']}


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
        contract = expectations.get(str(path.relative_to(ROOT)), {})
        if isinstance(contract, str):
            contract = {'pattern': contract, 'category': 'opening_difference'}
        expected = contract.get('pattern')
        period = period_for(path)
        mock = json.dumps({'rows': period['mock_rows'], 'grand_total': None}) if 'mock_rows' in period else 'Mock response'
        row = {'dataset': str(path.relative_to(ROOT)), 'layer': 'backend', 'nature': None,
               'reason': '', 'status': 'fail'}
        folder = OUT / f'{index:03}-{path.stem}'
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir()
        trace = {'console_errors': [], 'page_errors': [], 'http_errors': [], 'http_responses': [],
                 'dom_checks': [], 'screenshots': [], 'status': 'fail'}
        failures = []
        with patch.dict(os.environ, {'AI_PROVIDER': 'mock', 'USD_TO_INR_RATE': '85',
                                     'AI_USAGE_LEDGER': str(folder / 'usage.jsonl'), 'AI_MOCK_RESPONSE': mock}):
            try:
                row['backend'] = backend(path, expected, period.get('expected_leaf_total'))
            except Exception as exc:
                failures.append({'layer': 'backend', 'nature': 'deterministic_bug', 'reason': str(exc)})
            try:
                row['backtest'] = dataset_backtest(path, folder, period, contract, row.get('backend', {}).get('financial_year'))
            except Exception as exc:
                failures.append({'layer': 'backtest', 'nature': 'deterministic_bug', 'reason': str(exc)})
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
            row.update(status='pass', outcome='expected_rejection' if expected else 'accepted',
                       reason='ASGI + F11 backtest + Chrome passed' + (' explicit rejection: ' + contract.get('reason', expected) if expected else ' exact draft tie-outs and HTTP/JS/layout/jargon checks'))
        rows.append(row)
        print(json.dumps(row), flush=True)
    (OUT / 'results.json').write_text(json.dumps({'provider': 'mock', 'cost_inr': '0',
                                                'discovered': len(paths), 'tested': len(rows),
                                                'accepted': sum(r.get('outcome') == 'accepted' for r in rows),
                                                'expected_rejections': sum(r.get('outcome') == 'expected_rejection' for r in rows), 'cases': rows}, indent=2) + '\n')
    return int(any(r['status'] != 'pass' for r in rows))


if __name__ == '__main__':
    raise SystemExit(main())
