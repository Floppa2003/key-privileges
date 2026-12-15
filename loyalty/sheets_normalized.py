"""Publish normalized offers and the complete generated regional Mir listing."""
from __future__ import annotations
import argparse
import json
import os
import re
import time
import traceback
from collections import Counter
from copy import deepcopy
from pathlib import Path
from normalized import validate_offer, VERSION
from model import plan_rows, verify_rows
from sheets_sync import Sheets, paced_request, verify_workbook_capacity
from key_hotels import PARSER_ROW_LIMIT, RECORD_LIMIT, observation_time, owned as key_hotel_binding
from practical_scope import publication_rows
from source_lifecycle import reconcile_rows, validate_inventories
from document_retention import DocumentArchiveSheets, retain_documents
from mir_listing_sheet import snapshot_sheet, publish_snapshot_sheet

SCHEMAS = {
 'parser_offers':['ID','Программа','Партнёр','Заголовок','Категория','Тип записи','Типы выгод',
  'Выгода','Условия','Как получить','Промокоды JSON','Ставки JSON','Начало','Окончание',
  'Статус сроков','Статус источника','Ссылка на бенефит','Источник','Тип ссылки','Локатор',
  'Детали JSON','Ограничения JSON','Получено UTC','SHA256','Запуск'],
 'parser_coverage':['ID','Запуск','Источник','Программа','Корневая страница','Статус сбора',
  'Найдено','Нормализовано','Ошибок','Охват','Регион','Ошибки JSON','Получено UTC','Версия парсера'],
}


def dump(value) -> str:
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))


def publication_failure(exc: Exception) -> dict:
    """Record actionable stack locations without exception payloads or locals."""
    errors = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen and len(errors) < 5:
        seen.add(id(current))
        item = {'type': type(current).__name__, 'frames': [
            {'file': frame.filename.replace('\\', '/').rsplit('/', 1)[-1],
             'line': frame.lineno, 'function': frame.name}
            for frame in traceback.extract_tb(current.__traceback__)[-20:]
        ]}
        if isinstance(current, ModuleNotFoundError) and isinstance(current.name, str):
            if len(current.name) <= 160 and re.fullmatch(r'[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*', current.name, re.ASCII):
                item['missing_module'] = current.name
        errors.append(item)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return {'mode': 'normalized_publication_failed', 'verified': False, 'errors': errors}


def prepare(bundle: dict) -> dict[str,list[list[str]]]:
    if bundle.get('schema_version')!=2 or not isinstance(bundle.get('run_id'),str) or not bundle['run_id'] or len(bundle['run_id'])>100:
        raise ValueError('Invalid normalized bundle identity')
    if not bundle.get('sources') or len(bundle['sources'])>128 or len(bundle.get('records',[]))>3000+RECORD_LIMIT:
        raise ValueError('Bundle outside publication bounds')
    owned = sum(r['source_id']=='key' and key_hotel_binding(r['details']) is not None for r in bundle['records'])
    if owned > RECORD_LIMIT or len(bundle['records'])-owned > 3000:
        raise ValueError('Bundle outside source record bounds')
    sources={r['source_id']:r for r in bundle['sources']}
    if len(sources)!=len(bundle['sources']):
        raise ValueError('Duplicate source report')
    validate_inventories(bundle)
    counts=Counter();ids=set();offers=[]
    for r in bundle['records']:
        validate_offer(r)
        if r['id'] in ids or r['source_id'] not in sources or r['observed_at']!=observation_time(sources[r['source_id']],r):
            raise ValueError('Duplicate or foreign observation')
        ids.add(r['id']);counts[r['source_id']]+=1
        offers.append([r['id'],r['program'],r['partner_name'] or '',r['title'],r['category'] or '',
          r['record_kind'],dump(r['benefit_types']),r['benefit_text'],r['conditions_text'],r['redemption_text'],
          dump(r['promo_codes']),dump(r['rates']),r['valid_from'] or '',r['valid_until'] or '',
          r['validity_status'],r['source_status'],r['benefit_url'] or '',r['source_url'],r['link_kind'],r['locator'],
          dump({'tables':r['tables'],**r['details']}),dump(r['warnings']),r['observed_at'],r['content_sha256'],bundle['run_id']])
    reports=[]
    for sid,r in sources.items():
        if r['normalized']!=counts[sid] or r['discovered']<counts[sid] or r['observed_at']!=bundle['observed_at']:
            raise ValueError('Source counts/time contradict normalized records')
        reports.append([bundle['run_id']+':'+sid,bundle['run_id'],sid,r['name'],r['root'],r['status'],
          str(r['discovered']),str(r['normalized']),str(r['failed']),r['coverage'],r['region'] or '',
          dump(r['errors']),observation_time(r) if ('mac_ural_observation' in r or 'mac_mir_snapshot' in r or 'mac_gorod_snapshot' in r) else r['observed_at'],VERSION])
    output={'parser_offers':offers,'parser_coverage':reports}
    for name,rows in output.items():
        plan_rows([SCHEMAS[name]],rows,len(SCHEMAS[name]))
    return output


class NormalizedSheets(Sheets):
    schemas=SCHEMAS

    def row_limit(self, title):
        return PARSER_ROW_LIMIT if title=='parser_offers' else super().row_limit(title)

    def request(self, method, suffix='', **kwargs):
        request = super().request
        if not getattr(self,'_pace_requests',False):
            return request(method,suffix,**kwargs)
        return paced_request(self, lambda:request(method,suffix,**kwargs), time)

    def filter_before(self, title, props):
        if title != 'parser_offers':
            return super().filter_before(title,props)
        data = self.request('GET', params={'fields':'sheets(properties(sheetId,title),basicFilter)'})
        sheets = [s for s in data['sheets'] if s['properties']['sheetId'] == props['sheetId']]
        if len(sheets) != 1 or sheets[0]['properties']['title'] != title:
            raise ValueError('Parser basic filter refers to unexpected sheet')
        return deepcopy(sheets[0].get('basicFilter'))

    def update_basic_filter(self, title, props, prior_filter, before_count, end):
        if title != 'parser_offers':
            return super().update_basic_filter(title,props,prior_filter,before_count,end)
        if prior_filter is None:
            return
        grid_range = prior_filter.get('range')
        if not grid_range or prior_filter.get('sortSpecs') or prior_filter.get('tableId'):
            return  # Reapplying a sorted filter can reorder physical source rows.
        prior_end = grid_range.get('endRowIndex')
        if (grid_range.get('sheetId') != props['sheetId'] or grid_range.get('startRowIndex',0) != 0
                or grid_range.get('startColumnIndex',0) != 0 or grid_range.get('endColumnIndex') != len(SCHEMAS[title])+1
                or prior_end is None or prior_end < before_count or prior_end >= end):
            return  # Keep a custom, already sufficient, or open filter range.
        updated = deepcopy(prior_filter)
        updated['range']['endRowIndex'] = end
        current = self.filter_before(title,props)
        if current == updated:
            return  # The service may already have expanded the range with the grid.
        if current != prior_filter:
            raise ValueError('Concurrent parser filter edit')
        self.request('POST', ':batchUpdate', json={'requests':[{'setBasicFilter': {'filter': updated}}]})
        if self.filter_before(title,props) != updated:
            raise ValueError('Parser filter readback mismatch')


class CoverageSheets(NormalizedSheets):
    # One report per source per run accumulates faster than stable offer IDs.
    # Keep the larger history bound local to this append-only public journal.
    schemas={'parser_coverage':SCHEMAS['parser_coverage']}
    max_rows=100000


def key_preflight(offers, coverage, bundle, rows):
    meta = offers.metadata()
    name = 'parser_offers'; journal = 'parser_coverage'
    before = offers.before_upsert(name,meta)
    journal_before = coverage.before_upsert(journal,meta)
    reconciled = reconcile_rows(bundle,before,rows[name])
    added_cells = (offers.projected_cells(name,meta.get(name),before,reconciled)
                   + coverage.projected_cells(journal,meta.get(journal),journal_before,rows[journal]))
    verify_workbook_capacity(meta, added_cells)
    full_before = []
    if name in meta:
        grid = meta[name]['gridProperties']; width = len(SCHEMAS[name])
        if grid['columnCount'] != width+1:
            raise ValueError('Unexpected parser manual column dimensions')
        full_before = offers.read_columns(name,grid['rowCount'],width+1)
        if full_before and full_before[0] != SCHEMAS[name]+['Ручной комментарий']:
            raise ValueError('Unexpected parser manual column header')
        if (len(full_before) > len(before) or
                any(row and not row[0] and any(row) for row in full_before[1:])):
            raise ValueError('Manual parser content outside a managed record')
    return before, reconciled, journal_before, full_before, added_cells


def main():
    p=argparse.ArgumentParser();p.add_argument('--input',default='loyalty-output/normalized.json');p.add_argument('--publish',action='store_true');args=p.parse_args()
    path=Path(args.input)
    size = path.stat().st_size
    if size>64_000_000:
        raise ValueError('Normalized bundle exceeds 64 MB')
    bundle=json.loads(path.read_text())
    key_scope = any(r.get('source_id')=='key' and 'key_hotel_inventory' in r for r in bundle['sources'])
    if size>25_000_000 and not key_scope:
        raise ValueError('Non-KEY normalized bundle exceeds 25 MB')
    prepared=prepare(bundle)
    mir_listing=snapshot_sheet(bundle)
    rows=publication_rows(prepared,{r['id']:r['source_id'] for r in bundle['records']})
    if not args.publish:
        print(dump({'mode':'normalized_dry_run','rows':{k:len(v) for k,v in rows.items()}}));return
    args=(os.environ.get('DISCOUNTS_SPREADSHEET_ID',''),os.environ.get('GOOGLE_ACCESS_TOKEN',''))
    clients={'parser_offers':NormalizedSheets(*args),'parser_coverage':CoverageSheets(*args)}
    offers=clients['parser_offers']; coverage=clients['parser_coverage']
    added_cells=None
    if key_scope:
        offers._pace_requests=True
        coverage._pace_requests=True
        before,reconciled,journal_before,full_before,added_cells=key_preflight(offers,coverage,bundle,rows)
    else:
        before=offers.values('parser_offers',offers.ensure_tab('parser_offers'))
        reconciled=reconcile_rows(bundle,before,rows['parser_offers'])
    retained=retain_documents(DocumentArchiveSheets(*args),before,prepared['parser_offers'],pending_grid_cells=added_cells)
    counts={'parser_documents_archive':retained,'parser_offers':offers.upsert('parser_offers',reconciled,expected_before=before)}
    if key_scope:
        coverage._next_request_at=offers._next_request_at
        counts['parser_coverage']=coverage.upsert('parser_coverage',rows['parser_coverage'],expected_before=journal_before)
        props=offers.metadata()['parser_offers']; width=len(SCHEMAS['parser_offers'])
        actual=offers.read_columns('parser_offers',props['gridProperties']['rowCount'],width+1)
        expected=[list(row) for row in full_before] or [SCHEMAS['parser_offers']+['Ручной комментарий']]
        for i,row in plan_rows(before or [SCHEMAS['parser_offers']],reconciled,width):
            while len(expected)<=i:expected.append([])
            expected[i]=row+expected[i][width:]
        if len(actual)!=len(expected):
            raise ValueError('Normalized parser row count changed after final write')
        verify_rows(actual,[(i,(row+['']*(width+1))[:width+1]) for i,row in enumerate(expected)],width+1)
    else:
        counts['parser_coverage']=coverage.upsert('parser_coverage',rows['parser_coverage'])
    listing_result=publish_snapshot_sheet(offers,mir_listing)
    print(dump({'mode':'normalized_published_readback_verified','changed_rows':counts,
                'mir_listing':listing_result}))

if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(dump(publication_failure(exc)))
        raise SystemExit(1)
