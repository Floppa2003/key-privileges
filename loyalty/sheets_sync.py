"""Opt-in Google Sheets publisher. Only parser_inbox/parser_runs are writable.
Requires an OAuth access token obtained outside the browser collection job.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from urllib.parse import quote
import requests
from model import cell, make_record, is_offer, plan_rows, verify_rows

MAX_BATCH_BYTES = 1_800_000
WORKBOOK_CELL_LIMIT = 10_000_000
PUBLICATION_PHASES = frozenset({
    'source_read', 'preflight', 'write', 'source_recheck',
    'mark_verified', 'final_readback', 'manifest_recovery',
    'mark_publishing', 'write_records', 'write_benefits', 'write_conditions', 'write_codes',
})


class SheetsNetworkError(RuntimeError):
    """Keep a public diagnostic descriptor, never the request or exception text."""
    def __init__(self, method, suffix, cause, phase=None):
        super().__init__('Google Sheets network failure; commit state must be checked before retry')
        self.method = method.upper() if method.upper() in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'} else 'OTHER'
        self.endpoint = ('metadata' if suffix == '' else 'values' if suffix.startswith('/values/')
                         else 'batch_update' if suffix == ':batchUpdate' else 'other')
        name = type(cause).__name__
        self.exception_type = name if getattr(requests.exceptions, name, None) is type(cause) else 'RequestException'
        self.retryable = (isinstance(cause, (requests.Timeout, requests.ConnectionError,
                                           requests.exceptions.ChunkedEncodingError))
                          and not isinstance(cause, requests.exceptions.SSLError))
        self.attempts = 1
        self.phase = phase if isinstance(phase, str) and phase in PUBLICATION_PHASES else None

    def public_details(self):
        details = {'sheets_method': self.method, 'sheets_endpoint': self.endpoint,
                   'sheets_exception_type': self.exception_type, 'sheets_attempts': self.attempts}
        if self.phase is not None:
            details['publication_phase'] = self.phase
        return details


def post_batches(client, operations):
    batch = []; size = len('{"requests": []}')
    for operation in operations:
        # requests posts JSON using ASCII escaping. Counting UTF-8 before that
        # encoding underestimates payloads containing non-ASCII source text.
        weight = len(json.dumps(operation)) + 2
        if weight + len('{"requests": []}') > MAX_BATCH_BYTES:
            raise ValueError('Individual Sheets operation exceeds the request byte bound')
        if batch and size + weight > MAX_BATCH_BYTES:
            client.request('POST', ':batchUpdate', json={'requests':batch})
            batch = []; size = len('{"requests": []}')
        batch.append(operation); size += weight
    if batch:
        client.request('POST', ':batchUpdate', json={'requests':batch})


def verify_workbook_capacity(metadata, added_cells):
    allocated = sum(p['gridProperties']['rowCount'] * p['gridProperties']['columnCount']
                    for p in metadata.values() if 'gridProperties' in p)
    if allocated + added_cells > WORKBOOK_CELL_LIMIT:
        raise ValueError('Projected workbook exceeds the safe cell bound')


def paced_request(client, send, clock):
    # Only explicit quota rejections can safely retry a write.
    for attempt in range(3):
        wait=getattr(client,'_next_request_at',0)-clock.monotonic()
        if wait>0:clock.sleep(wait)
        client._next_request_at=clock.monotonic()+1.1
        try:return send()
        except SheetsNetworkError as exc:
            exc.attempts=attempt+1
            # One replay of the exact read is safe; an ambiguous write is not.
            # Share the outer budget so quota and network retries cannot multiply.
            if exc.method!='GET' or not exc.retryable or attempt!=0:raise
            print(json.dumps({'mode':'sheets_read_retry',**exc.public_details()},sort_keys=True),flush=True)
        except RuntimeError as exc:
            if str(exc)!='Google Sheets HTTP 429' or attempt==2:raise
            clock.sleep(30*(attempt+1))

SCHEMAS = {
    'parser_inbox': ['ID', 'Источник', 'Заголовок страницы', 'Ссылка на карточку',
                     'Текст страницы — требует разбора', 'Статус', 'Получено UTC', 'SHA256 текста', 'Запуск'],
    'parser_runs': ['ID', 'Запуск', 'Источник', 'Статус сбора', 'Найдено ссылок',
                    'Сохранено страниц', 'Охват', 'Ошибки', 'Получено UTC'],
}


def prepare(bundle: dict) -> dict[str, list[list[str]]]:
    if bundle.get('schema_version') != 1 or not isinstance(bundle.get('run_id'), str) or len(bundle['run_id']) > 100:
        raise ValueError('Invalid bundle schema/run ID')
    cfgs = {c['id']: c for c in json.loads(Path(__file__).with_name('sources.json').read_text())}
    reports = {r['source']: r for r in bundle['sources']}
    if len(reports) != len(bundle['sources']) or set(reports) - set(cfgs):
        raise ValueError('Unexpected/duplicate source report')
    if len(bundle['records']) > 300:
        raise ValueError('Record bound exceeded')
    rows, ids, counts = [], set(), dict.fromkeys(reports, 0)
    for r in bundle['records']:
        cfg = cfgs.get(r['source'])
        if not cfg or not is_offer(r['url'], cfg) or r['source'] not in reports:
            raise ValueError('Record URL/source not allowlisted')
        checked = make_record(r['source'], r['url'], r['title'], r['terms'], r['observed_at'])
        if checked != r or r['id'] in ids or r['observed_at'] != bundle['observed_at']:
            raise ValueError('Inconsistent, duplicate or modified record')
        ids.add(r['id'])
        counts[r['source']] += 1
        rows.append([r['id'], cfg['name'], r['title'], r['url'], r['terms'],
                     'Автосбор: условия и актуальность требуют проверки', r['observed_at'], r['content_sha256'], bundle['run_id']])
    runs = []
    for source, r in reports.items():
        if r['record_count'] != counts[source] or (counts[source] and r['status'] != 'sample_collected'):
            raise ValueError('Report counts/status do not match records')
        runs.append([bundle['run_id'] + ':' + source, bundle['run_id'], cfgs[source]['name'], r['status'],
                     str(r['candidate_count']), str(r['record_count']), r['coverage'],
                     json.dumps(r['errors'], ensure_ascii=False), bundle['observed_at']])
    output = {'parser_inbox': rows, 'parser_runs': runs}
    for title, records in output.items():
        plan_rows([SCHEMAS[title]], records, len(SCHEMAS[title]))
    return output


class Sheets:
    schemas = SCHEMAS
    max_rows = 5000

    def row_limit(self, title):
        return self.max_rows

    def __init__(self, spreadsheet_id: str, token: str):
        if not spreadsheet_id or not token or any(x not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for x in spreadsheet_id):
            raise ValueError('Missing/invalid spreadsheet ID or Google access token')
        self.root = f'https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}'
        self.session = requests.Session()
        self.session.headers['Authorization'] = 'Bearer ' + token

    def request_timeout(self, method, suffix):
        return 45

    def request(self, method: str, suffix: str = '', **kwargs) -> dict:
        try:
            r = self.session.request(method, self.root + suffix, timeout=self.request_timeout(method,suffix), **kwargs)
        except requests.RequestException as exc:
            raise SheetsNetworkError(method,suffix,exc,getattr(self,'publication_phase',None)) from None
        if r.status_code >= 400:
            # Do not put bearer tokens, private sheet URLs or API response bodies in public CI logs.
            raise RuntimeError(f'Google Sheets HTTP {r.status_code}')
        return r.json()

    def metadata(self) -> dict:
        d = self.request('GET', params={'fields': 'sheets.properties(sheetId,title,hidden,gridProperties)'})
        return {s['properties']['title']: s['properties'] for s in d['sheets']}

    def values(self, title: str, props: dict) -> list[list]:
        n = props['gridProperties']['rowCount']
        width = len(self.schemas[title])
        if n > self.row_limit(title) or props['gridProperties']['columnCount'] < width:
            raise ValueError('Managed sheet outside safe dimensions')
        return self.read_columns(title,n,width)

    def read_columns(self, title, n, width):
        col, index = "", width
        while index:
            index, remainder = divmod(index-1,26)
            col = chr(65+remainder)+col
        a1 = f"'{title}'!A1:{col}{n}"
        return self.request('GET', '/values/' + quote(a1, safe=''), params={'valueRenderOption': 'FORMULA'}).get('values', [])

    def ensure_tab(self, title: str) -> dict:
        if title not in self.schemas:
            raise ValueError('Refusing to write to a non-parser sheet')
        width = len(self.schemas[title])
        meta = self.metadata()
        if title not in meta:
            self.request('POST', ':batchUpdate', json={'requests': [{'addSheet': {'properties': {
                'title': title, 'gridProperties': {'rowCount': 1000, 'columnCount': width+1, 'frozenRowCount': 1}}}}]})
            meta = self.metadata()
        props = meta[title]
        existing = self.values(title, props)
        if existing and existing[0] != self.schemas[title]:
            raise ValueError('Existing parser sheet has an unexpected schema; refusing overwrite')
        if not existing:
            sid = props['sheetId']
            self.request('POST', ':batchUpdate', json={'requests': [
                {'updateCells': {'range': {'sheetId':sid,'startRowIndex':0,'endRowIndex':1,'startColumnIndex':0,'endColumnIndex':width+1},
                                 'rows':[{'values':[cell(x) for x in self.schemas[title] + ['Ручной комментарий']]}], 'fields':'userEnteredValue'}},
                {'repeatCell': {'range': {'sheetId':sid,'startRowIndex':0,'endRowIndex':1,'startColumnIndex':0,'endColumnIndex':width+1},
                                'cell': {'userEnteredFormat': {'textFormat': {'bold':True},'wrapStrategy':'WRAP'}}, 'fields':'userEnteredFormat'}},
                {'updateDimensionProperties': {'range': {'sheetId':sid,'dimension':'COLUMNS','startIndex':0,'endIndex':width+1},
                                                'properties': {'pixelSize':180},'fields':'pixelSize'}},
                {'updateDimensionProperties': {'range': {'sheetId':sid,'dimension':'COLUMNS','startIndex':4,'endIndex':5},
                                                'properties': {'pixelSize':420},'fields':'pixelSize'}}]})
            if self.values(title, props)[0] != self.schemas[title]:
                raise ValueError('Header creation readback failed')
        return props

    def before_upsert(self, title, metadata):
        """Take a read-only snapshot, including absent or uninitialized tabs."""
        props = metadata.get(title)
        before = self.values(title, props) if props is not None else []
        if before and before[0] != self.schemas[title]:
            raise ValueError('Existing parser sheet has an unexpected schema; refusing overwrite')
        return before

    def projected_cells(self, title, props, before, incoming):
        width = len(self.schemas[title])
        planned = plan_rows(before or [self.schemas[title]], incoming, width)
        end = max((i + 1 for i,_ in planned), default=len(before))
        if end > self.row_limit(title):
            raise ValueError('Managed sheet row bound exceeded')
        if props is None:
            return max(1000, end) * (width + 1)
        grid = props['gridProperties']
        return max(0, end - grid['rowCount']) * grid['columnCount']

    def filter_before(self, title, props):
        return None

    def update_basic_filter(self, title, props, prior_filter, before_count, end):
        self.request('POST', ':batchUpdate', json={'requests':[{'setBasicFilter': {'filter': {'range': {
            'sheetId':props['sheetId'],'startRowIndex':0,'endRowIndex':max(before_count,end),
            'startColumnIndex':0,'endColumnIndex':len(self.schemas[title])+1}}}}]})

    def upsert(self, title: str, incoming: list[list[str]], *, expected_before=None) -> int:
        props = self.ensure_tab(title)
        width = len(self.schemas[title])
        before = self.values(title, props)
        if expected_before is not None and before != (expected_before or [self.schemas[title]]):
            raise ValueError('Concurrent edit detected before reconciliation write')
        changes = plan_rows(before, incoming, width)
        if not changes:
            return 0
        end = max(n for n, _ in changes) + 1
        if end > self.row_limit(title):
            raise ValueError('Managed sheet row bound exceeded')
        if self.values(title, props) != before:
            raise ValueError('Concurrent edit detected; refusing stale write')
        prior_filter = self.filter_before(title, props)
        if end > props['gridProperties']['rowCount']:
            self.request('POST', ':batchUpdate', json={'requests':[{'appendDimension': {'sheetId':props['sheetId'],'dimension':'ROWS','length':end-props['gridProperties']['rowCount']}}]})
            grown = self.metadata()[title]
            if (grown['sheetId'] != props['sheetId'] or grown['gridProperties']['columnCount'] != props['gridProperties']['columnCount']
                    or not end <= grown['gridProperties']['rowCount'] <= self.row_limit(title)):
                raise ValueError('Unexpected managed sheet dimensions after append')
            props = grown
        # Bounded requests; never clear/delete or write to the trailing manual column.
        post_batches(self, ({'updateCells': {'range': {'sheetId':props['sheetId'],'startRowIndex':n,'endRowIndex':n+1,
                'startColumnIndex':0,'endColumnIndex':width}, 'rows':[{'values':[cell(x) for x in row]}],
                'fields':'userEnteredValue'}} for n,row in changes))
        verify_rows(self.values(title, props), changes, width)
        self.update_basic_filter(title, props, prior_filter, len(before), end)
        # Final value readback after the last material operation.
        verify_rows(self.values(title, props), changes, width)
        return len(changes)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument('--input', default='loyalty-output/bundle.json')
    p.add_argument('--publish', action='store_true')
    args = p.parse_args()
    data = Path(args.input)
    if data.stat().st_size > 20000000:
        raise ValueError('Bundle size bound exceeded')
    rows = prepare(json.loads(data.read_text(encoding='utf-8')))
    if not args.publish:
        print(json.dumps({'mode':'dry_run','rows':{k:len(v) for k,v in rows.items()}}))
        return
    client = Sheets(os.environ.get('DISCOUNTS_SPREADSHEET_ID', ''), os.environ.get('GOOGLE_ACCESS_TOKEN', ''))
    verified = {name:client.upsert(name, values) for name,values in rows.items()}
    print(json.dumps({'mode':'published_and_readback_verified','changed_rows':verified}))

if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'Publication failed ({type(exc).__name__}); do not treat this run as a verified sync.')
        raise SystemExit(1)
