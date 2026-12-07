"""Pending Step 0 contracts; previews never activate catalog flags."""
import argparse
from decimal import Decimal as D
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
FEATURES = ('pl-appropriation', 'cash-flow', 'ruff-burndown')
SINGLE_YEAR_NOTE = 'Single-year statement: opening balances assumed to be 0.00.'


def enabled(feature):
    return os.getenv('OVERNIGHT_PREVIEW_FEATURE') == feature or any(str(f['id']).removeprefix('F') == feature and f['passes'] is True
               for f in json.loads((ROOT / 'feature_list.json').read_text()))


def amount(value):
    if not isinstance(value, str) or not D(value).is_finite():
        raise ValueError('Require finite Decimal strings')
    return D(value)


def leaves(node):
    if node.get('children'):
        return [leaf for child in node['children'] for leaf in leaves(child)]
    return [node]


def verify_appropriation(statement):
    node = statement.get('appropriation')
    if not node:
        raise ValueError('Expose P&L Appropriation and partner allocations')
    for period in ('cy', 'py'):
        profit = statement['net_profit'].get(period)
        if profit is None:
            if node['amounts'].get(period) is not None:
                raise ValueError('Do not invent appropriation comparatives')
            continue
        total = sum((amount(n['amounts'][period]) for n in leaves(node)), D(0))
        if total != amount(profit) or amount(node['amounts'][period]) != total:
            raise ValueError(f'{period}: appropriation does not tie exactly to profit')


def verify_cash_flow(statement, cash, opening, single_year):
    flow = statement.get('cash_flow')
    if not flow:
        raise ValueError('Always expose Cash Flow Statement')
    fields = ('profit_before_tax', 'non_cash_adjustments', 'working_capital_changes',
              'tax_paid', 'operating', 'investing', 'financing', 'net_change',
              'opening_cash', 'closing_cash')
    v = {field: amount(flow[field]) for field in fields}
    if v['tax_paid'] < 0:
        raise ValueError('Tax paid must be non-negative')
    if v['operating'] != v['profit_before_tax'] + v['non_cash_adjustments'] + v['working_capital_changes'] - v['tax_paid']:
        raise ValueError('Indirect operating bridge differs')
    if v['net_change'] != v['operating'] + v['investing'] + v['financing']:
        raise ValueError('Cash flow sections do not sum')
    if v['opening_cash'] != opening or v['closing_cash'] != cash or opening + v['net_change'] != cash:
        raise ValueError('Cash flow does not tie exactly to Balance Sheet cash')
    if single_year and (opening != 0 or flow.get('note') != SINGLE_YEAR_NOTE):
        raise ValueError('Missing explicit single-year zero-opening note')
    if not single_year and flow.get('note') == SINGLE_YEAR_NOTE:
        raise ValueError('Supplied opening balances must not be described as assumed')


def export_text(content, fmt, title=None):
    if fmt == 'pdf' and title:
        import pymupdf
        with pymupdf.open(stream=content, filetype='pdf') as document:
            return '\n'.join(page.get_text() for page in document if title in page.get_text())
    if fmt == 'pdf':
        return subprocess.run(['pdftotext', '-', '-'], input=content,
                              check=True, capture_output=True).stdout.decode()
    workbook = load_workbook(BytesIO(content), data_only=False)
    try:
        sheets = [sheet for sheet in workbook if title is None or title.lower() in sheet.title.lower()]
        if not sheets:
            raise ValueError(f'Missing dedicated {title} worksheet')
        cells = [c.value for sheet in sheets for row in sheet for c in row if c.value is not None]
        numeric = any(isinstance(c.value, (int, float)) for sheet in workbook for row in sheet for c in row)
        if not numeric or not any(str(c).startswith('=') for c in cells):
            raise ValueError('Require numeric Excel cells and live formulas')
        return '\n'.join(map(str, cells))
    finally:
        workbook.close()


def run_feature(feature):
    if feature == 'ruff-burndown':
        subprocess.run(['uv', 'run', 'ruff', 'check', '--isolated', '--select', 'E9,F,B',
                        '--ignore-noqa', '--no-cache', 'src'], cwd=ROOT, check=True)
        if 'per-file-ignores' in (ROOT / 'pyproject.toml').read_text():
            raise ValueError('Remove the deferred Ruff exception configuration')
        return
    from checks.statutory_cases import make_case
    from checks.statutory_gate import response
    for entity in (('partnership',) if feature == 'pl-appropriation' else ('company_schedule_iii', 'llp', 'proprietorship')):
        for comparative in (False, True):
            case = make_case(entity, 7349)
            body = dict(case.body, mode='final', entity_type=entity)
            rows = body['trial_balance']['lines']
            # A prior period identical to current is balanced and implies zero movements.
            for row in rows:
                for side in ('debit', 'credit'):
                    key = 'previous_year_' + side
                    if comparative:
                        row[key] = row['current_year_' + side]
                    else:
                        row.pop(key, None)
            statement = response('/compile', body).json()
            if feature == 'pl-appropriation':
                verify_appropriation(statement)
            else:
                cash = sum((D(r['current_year_debit']) - D(r['current_year_credit']) for r in rows
                            if body['mappings'][r['account_name']]['head'] == 'Cash and cash equivalents'), D(0))
                verify_cash_flow(statement, cash, cash if comparative else D('0.00'), not comparative)
            layouts = ('vertical', 'horizontal') if entity == 'partnership' else ('vertical',)
            for layout in layouts:
                for fmt in ('pdf', 'xlsx'):
                    content = response('/export/' + fmt, body, layout=layout).content
                    title = 'Appropriation' if feature == 'pl-appropriation' else 'Cash Flow Statement'
                    text = export_text(content, fmt, title)
                    if title not in text:
                        raise ValueError(f'{layout} {fmt}: missing {title}')
                    if feature == 'pl-appropriation' and layout == 'horizontal' and not all(word in text for word in ('To', 'By')):
                        raise ValueError('Horizontal appropriation requires To/By sides')
                    if feature == 'cash-flow' and not comparative and SINGLE_YEAR_NOTE not in ' '.join(text.split()):
                        raise ValueError(f'{fmt}: missing single-year note')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strict', choices=FEATURES)
    args = parser.parse_args(argv)
    errors = []
    for feature in FEATURES:
        if enabled(feature) or args.strict == feature:
            try:
                run_feature(feature)
            except Exception as exc:
                errors.append(dict(layer='statutory', nature='deterministic_bug', reason=f'{feature}: {exc}'))
    for error in errors:
        print(json.dumps(error))
    if not errors:
        print('Pending statement/Ruff gates: OK (only activated or explicit targets executed)')
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
