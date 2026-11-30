"""Replace only the generated reader catalogue, never the five source datasets.

Called within the existing serialized private normalization publication. It
writes no local files, exposes no private contents in logs and performs full
readback. A failed rebuild leaves normalization unpublished, not a fresh success.
"""
from __future__ import annotations
import hashlib
import json
from urllib.parse import quote
from catalogue_view import build_catalogue, HEADERS, VERSION
from sheets_sync import post_batches

TAB = '_ui_catalog'
STATE_RANGE = "'_ui_catalog'!Y1:Z8"
MAX_ROWS = 30001


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def literal(value):
    # Not USER_ENTERED: even a source string starting '=' remains literal text.
    return {'userEnteredValue': {'stringValue': str(value)}}


def read_values(client, a1):
    return client.request('GET', '/values/' + quote(a1, safe=''),
                          params={'valueRenderOption':'FORMULA'}).get('values', [])


def padded(rows, width):
    return [list(row) + [''] * (width-len(row)) for row in rows]


def native_cells(client, title, a1, field):
    data=client.request('GET',params={'ranges':a1,'includeGridData':'true',
        'fields':f'sheets(properties(title),data(rowData.values({field})))'})
    sheets=data.get('sheets',[])
    if len(sheets)!=1 or sheets[0]['properties']['title']!=title:
        raise ValueError('Unexpected native search response')
    return [row.get('values',[]) for block in sheets[0].get('data',[]) for row in block.get('rowData',[])]


def prepare_catalogue(client, records, *, as_of, source_fingerprint, generation):
    meta = client.metadata()
    if TAB not in meta:
        return None  # A workbook without this owner-created UI is out of scope.
    props = meta[TAB]
    grid = props['gridProperties']
    if not 18 <= grid['columnCount'] <= 26 or not 9 <= grid['rowCount'] <= MAX_ROWS:
        raise ValueError('Unexpected reader catalogue dimensions')
    if grid['columnCount'] < 26:
        raise ValueError('Reader catalogue state columns missing')
    old = read_values(client, "'_ui_catalog'!A1:R1")
    if old not in ([HEADERS], [HEADERS[:-1]]):
        raise ValueError('Unexpected reader catalogue header')
    result = build_catalogue(records, as_of=as_of)
    rows = [HEADERS] + result['rows']
    if len(rows) > grid['rowCount'] or not result['rows']:
        raise ValueError('Refusing empty or oversized reader catalogue')
    for row in rows:
        if len(row) != len(HEADERS) or any(not isinstance(v,str) or len(v)>45000 for v in row):
            raise ValueError('Reader catalogue cell contract')
    state = [['Каталог',VERSION], ['Статус','verified'], ['Дата пересчёта',as_of],
             ['Записей',str(len(result['rows']))], ['Поколение',generation],
             ['SHA256',digest(rows)], ['Исходный снимок',source_fingerprint],
             ['Исключено',str(len(result['removed']))]]
    from ui_freshness import UI_TAB, prepare_ui
    ui = prepare_ui(client,meta,read_values)
    if ui is not None:
        end = len(rows)+8
        if end > meta[UI_TAB]['gridProperties']['rowCount']:
            raise ValueError('Native search spill exceeds allocated rows')
        last_col = 'O' if ui['width']==15 else 'N'
        cells = native_cells(client,UI_TAB,f"'{UI_TAB}'!A10:{last_col}{end}",'userEnteredValue')
        if any(cell.get('userEnteredValue') for i,row in enumerate(cells) for j,cell in enumerate(row) if i or j):
            raise ValueError('Manual value blocks native search spill')
    return {'properties':props,'rows':rows,'state':state,'counts':result['counts'],
            'ui':ui}


def verify_catalogue(client, plan, *, publishing=False):
    if plan is None:return
    from ui_freshness import verify_ui, FORMULA_RANGE, UI_TAB
    verify_ui(client,plan.get('ui'),read_values)
    if plan.get('ui') is not None:
        rows=native_cells(client,UI_TAB,FORMULA_RANGE,'effectiveValue')
        effective=rows[0][0].get('effectiveValue',{}) if len(rows)==1 and len(rows[0])==1 else {}
        if (not effective or 'errorValue' in effective or (not publishing and
                effective.get('stringValue')=='Идёт обновление каталога. Дождись завершения проверки.')):
            raise ValueError('Native catalogue search did not calculate')
    actual = read_values(client, f"'_ui_catalog'!A1:R{plan['properties']['gridProperties']['rowCount']}")
    if padded(actual,len(HEADERS)) != plan['rows']:
        raise ValueError('Reader catalogue full readback mismatch')
    if read_values(client, STATE_RANGE) != plan['state']:
        raise ValueError('Reader catalogue state readback mismatch')
    if read_values(client, f"'_ui_catalog'!S1:X{plan['properties']['gridProperties']['rowCount']}"):
        raise ValueError('Obsolete raw catalogue helper remains')


def publish_catalogue(client, plan):
    if plan is None:return
    props = plan['properties']; sid = props['sheetId']
    # This is solely a generated projection. The outer manifest is publishing.
    client.request('POST',':batchUpdate',json={'requests':[{
        'updateCells':{'range':{'sheetId':sid,'startRowIndex':0,
            'endRowIndex':props['gridProperties']['rowCount'],
            'startColumnIndex':0,'endColumnIndex':26},
            'rows':[], 'fields':'userEnteredValue'}}]})
    post_batches(client, ({'updateCells':{'start':{'sheetId':sid,'rowIndex':i,'columnIndex':0},
        'rows':[{'values':[literal(v) for v in row]}], 'fields':'userEnteredValue'}} for i,row in enumerate(plan['rows'])))
    client.request('POST',':batchUpdate',json={'requests':[{
        'updateCells':{'start':{'sheetId':sid,'rowIndex':0,'columnIndex':24},
            'rows':[{'values':[literal(v) for v in row]} for row in plan['state']],
            'fields':'userEnteredValue'}}]})
    from ui_freshness import apply_ui
    apply_ui(client,plan.get('ui'),read_values)
    verify_catalogue(client,plan,publishing=True)
