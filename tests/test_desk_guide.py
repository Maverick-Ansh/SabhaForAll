"""Original-file verification and reviewer decisions, independent of inference."""
import json
from types import SimpleNamespace

import openpyxl
import pytest

from sabha import desk_guide as guide
from sabha.util import ApiError


def example(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Billing'
    sheet.append(['Summary'])
    sheet.append(['Invoice', 'Amount', 'Owner'])
    sheet.append(['A200', 10, 'Team A'])
    sheet.append(['B100', 15, None])
    sheet.append(['A200', 10, 'Team A'])
    sheet.append(['X300', '=B3+B4', 'Team B'])
    book.save(tmp_path / 'sales.xlsx')
    (tmp_path / 'terms.txt').write_text('Payment is due by 25 May. Read clause 42.', encoding='utf8')
    rows = [
        dict(id=1, name='sales.xlsx', audits=[dict(sheet='Billing', rows=4, duplicates=1, missing={'Owner': 1})]),
        dict(id=2, name='terms.txt', evidence=[
            dict(page=1, quote='Payment is due by 25 May.', tags=['Deadline']),
            dict(page=1, quote='An invented passage.', tags=['Risk']),
        ]),
    ]
    (tmp_path / 'review.json').write_text(json.dumps(rows))
    versions = {r['name']: (tmp_path / r['name']).stat().st_mtime for r in rows}
    drive = SimpleNamespace(index={k: dict(name=k, status='ready', mtime=v) for k, v in versions.items()},
                            path_of=lambda e: tmp_path / e['name'])
    desk = SimpleNamespace(hub=SimpleNamespace(drive=drive), dir=lambda _: tmp_path)
    job = dict(id='sample', versions=versions, ended=1)
    guide.build(desk, job, {})
    return desk, job, guide.path(desk, job)


def test_original_locations(tmp_path):
    desk, job, db = example(tmp_path)
    assert guide.ready(db, job)
    def item(**args):
        found = guide.listing(db, args)
        assert found['total'] == 1
        return guide.inspect(desk, job, found['items'][0]['id'])
    assert item(kind='Missing value')['location'] == 'Billing!C4'
    duplicate = item(kind='Repeated row')
    assert duplicate['prior'] == 3 and duplicate['row'] == 5
    assert item(kind='Sheet check')['proof'] == 'Counts matched'
    assert any(x['location'] == 'Billing!A4:C4' for x in guide.listing(db, {'q': 'B100'})['items'])
    assert item(q='Billing!B6')['record'][1][2] == '=B3+B4'
    assert item(kind='Deadline')['proof'] == 'Text matched'
    assert 'clause 42' in item(kind='Deadline')['context']
    assert item(kind='Risk')['proof'] == 'Mismatch'
    assert item(q='clause 42')['location'] == 'Section 1'


def test_review_log_and_source_changes(tmp_path):
    desk, job, db = example(tmp_path)
    key = guide.listing(db, {'kind': 'Deadline'})['items'][0]['id']
    item = guide.inspect(desk, job, key)
    change = dict(state='follow-up', note='=fake', revision=0, fingerprint=item['fingerprint'])
    guide.decide(desk, job, key, change)
    with pytest.raises(ApiError):
        guide.decide(desk, job, key, change)
    guide.build(desk, job, {})
    assert guide.inspect(desk, job, key)['history'][0]['note'] == '=fake'
    assert "'=fake" in guide.ledger(db).decode('utf-8-sig')
    (tmp_path / 'terms.txt').write_text('New terms')
    assert not guide.inspect(desk, job, key)['current']
    with pytest.raises(ApiError):
        guide.decide(desk, job, key, dict(change, state='reviewed', revision=1))


def test_formula_errors_from_cached_results(tmp_path):
    """A formula reads as text; its #DIV/0! lives only in the result Excel cached. Both must reach the guide."""
    import re
    import zipfile

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = 'Calc'
    sheet.append(['Item', 'Ratio'])
    sheet.append(['a', '=1/0'])
    sheet.append(['b', 2])
    book.save(tmp_path / 'raw.xlsx')
    with zipfile.ZipFile(tmp_path / 'raw.xlsx') as zin, zipfile.ZipFile(tmp_path / 'calc.xlsx', 'w') as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == 'xl/worksheets/sheet1.xml':
                patched = re.sub(rb'<c r="B2"([^>]*)><f>1/0</f>(<v\s*/>|<v></v>)?', rb'<c r="B2" t="e"><f>1/0</f><v>#DIV/0!</v>', data)
                assert patched != data
                data = patched
            zout.writestr(info, data)
    rows = [dict(id=1, name='calc.xlsx', audits=[dict(sheet='Calc', rows=2, duplicates=0, missing={})])]
    (tmp_path / 'review.json').write_text(json.dumps(rows))
    versions = {'calc.xlsx': (tmp_path / 'calc.xlsx').stat().st_mtime}
    drive = SimpleNamespace(index={'calc.xlsx': dict(name='calc.xlsx', status='ready', mtime=versions['calc.xlsx'])},
                            path_of=lambda e: tmp_path / e['name'])
    desk = SimpleNamespace(hub=SimpleNamespace(drive=drive), dir=lambda _: tmp_path)
    job = dict(id='calc', versions=versions, ended=1)
    guide.build(desk, job, {})
    found = guide.listing(guide.path(desk, job), {'kind': 'Cell error'})
    assert found['total'] == 1
    item = guide.inspect(desk, job, found['items'][0]['id'])
    assert item['location'] == 'Calc!B2' and '#DIV/0!' in item['title'] and '=1/0' in item['title']
    # the import reads the error as a blank: counts still agree, and the check says why
    rows[0]['audits'][0]['missing'] = {'Ratio': 1}
    (tmp_path / 'review.json').write_text(json.dumps(rows))
    guide.build(desk, job, {})
    check = guide.inspect(desk, job, guide.listing(guide.path(desk, job), {'kind': 'Sheet check'})['items'][0]['id'])
    assert check['proof'] == 'Counts matched' and 'error cell as a blank' in check['detail']


def test_csv_cells_are_located_like_excel(tmp_path):
    """A CSV opens in Excel as one sheet named after the file: repeats and blanks get those addresses."""
    (tmp_path / 'vendors.csv').write_text('vendor,country,owner\nV1,IN,Ops\nV2,IN,\nV1,IN,Ops\n', encoding='utf8')
    rows = [dict(id=1, name='vendors.csv', audits=[dict(sheet='', rows=3, duplicates=1, missing={'owner': 1})])]
    (tmp_path / 'review.json').write_text(json.dumps(rows))
    versions = {'vendors.csv': (tmp_path / 'vendors.csv').stat().st_mtime}
    drive = SimpleNamespace(index={'vendors.csv': dict(name='vendors.csv', status='ready', mtime=versions['vendors.csv'])},
                            path_of=lambda e: tmp_path / e['name'])
    desk = SimpleNamespace(hub=SimpleNamespace(drive=drive), dir=lambda _: tmp_path)
    job = dict(id='csv', versions=versions, ended=1)
    guide.build(desk, job, {})
    db = guide.path(desk, job)
    def one(kind):
        found = guide.listing(db, {'kind': kind})
        assert found['total'] == 1, kind
        return guide.inspect(desk, job, found['items'][0]['id'])
    assert one('Missing value')['location'] == 'vendors!C3'
    repeat = one('Repeated row')
    assert repeat['prior'] == 2 and repeat['row'] == 4
    assert one('Sheet check')['proof'] == 'Counts matched'
    assert not guide.listing(db, {'kind': 'Coverage'})['total']
