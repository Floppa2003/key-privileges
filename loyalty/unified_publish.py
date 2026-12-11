"""Private normalization stage: Sheets -> common views in the SAME spreadsheet.

Never upload this stage's source rows or outputs as public Actions artifacts.
Only counts, digests and sanitized failure codes are printed. Source tabs are read-only, destination allowlist
is disjoint, and each publication is read back. No Google permissions are changed.
"""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime,timezone
from pathlib import Path
from sheets_sync import Sheets, SheetsNetworkError, PUBLICATION_PHASES, paced_request, verify_workbook_capacity
from model import plan_rows, verify_rows
from unified_inputs import read_tables,inputs_from_tables
from unified_normalization import normalize_inputs,digest,dump
from unified_views import SCHEMAS,prepare_views,retire_missing
from practical_scope import select_inputs,VERSION as SCOPE_VERSION
from catalogue_publish import prepare_catalogue, publish_catalogue, verify_catalogue
from document_catalogue import (document_sources, read_archived_documents,
    prepare_documents, publish_documents, verify_documents)
from pdf_archive import current_archive

WRITE_PHASES = {'normalized_records':'write_records', 'normalized_benefits':'write_benefits',
                'normalized_conditions':'write_conditions', 'normalized_codes':'write_codes'}

class UnifiedSheets(Sheets):
    schemas=SCHEMAS
    max_rows=30000

    def request_timeout(self,method,suffix):
        # A large write can still be processing after the usual read timeout.
        # Wait for its acknowledgement; never replay an ambiguous mutation.
        return (45,120) if method.upper()=='POST' and suffix==':batchUpdate' else super().request_timeout(method,suffix)

    def request(self,method,suffix='',**kwargs):
        request = super().request
        return paced_request(self, lambda:request(method,suffix,**kwargs), time)


def _upsert_with_progress(client,title,rows,*,phase,**kwargs):
    if phase not in PUBLICATION_PHASES:
        raise ValueError('Unknown publication phase')
    client.publication_phase=phase
    progress={'mode':'unified_upsert_progress','publication_phase':phase}
    print(dump({**progress,'state':'started'}),file=sys.stderr,flush=True)
    count=client.upsert(title,rows,**kwargs)
    print(dump({**progress,'state':'completed'}),file=sys.stderr,flush=True)
    return count


def _values_fingerprint(tables):
    inputs,_=inputs_from_tables(tables)
    return digest(inputs)


def _readback_metadata(client, widths):
    """Reject successful API responses that cannot identify the written grids."""
    message='Final normalization metadata is incomplete or malformed'
    try:
        meta=client.metadata()
        for name,width in widths.items():
            props=meta[name]; grid=props['gridProperties']
            if (props['title']!=name or type(props['sheetId']) is not int
                    or type(grid['rowCount']) is not int or grid['rowCount']<1
                    or type(grid['columnCount']) is not int or grid['columnCount']<width):
                raise ValueError(message)
    except (AttributeError,KeyError,TypeError) as exc:
        raise ValueError(message) from exc
    return meta


def publish_all(*,as_of=None,client=None):
    as_of=datetime.now(timezone.utc).date().isoformat() if as_of is None else as_of
    client=client or UnifiedSheets(os.environ.get('DISCOUNTS_SPREADSHEET_ID',''),os.environ.get('GOOGLE_ACCESS_TOKEN',''))
    client.publication_phase='source_read'
    tables=read_tables(client)
    inputs,inventory=inputs_from_tables(tables)
    if not inputs:raise ValueError('No source records; refusing empty publication')
    practical,excluded=select_inputs(inputs)
    result=normalize_inputs(practical,as_of=as_of)
    result['audit'].update(publication_scope=SCOPE_VERSION,excluded_bulk_records=excluded,
        input_records_before_scope=len(inputs),source_snapshot_sha256=digest(inputs))
    result['audit']['input_inventory']=inventory
    views=prepare_views(result)
    generation=next(row[-1] for row in views['normalization_audit'] if row[0]=='manifest')
    client.publication_phase='preflight'
    catalogue=prepare_catalogue(client,result['records'],as_of=as_of,
        source_fingerprint=digest(inputs),generation=generation)
    archived_documents=read_archived_documents(client) if catalogue is not None else []
    documents=prepare_documents(client,document_sources(inputs)+archived_documents,
        generation=generation,as_of=as_of) if catalogue is not None else None
    meta=client.metadata()
    before={name:client.before_upsert(name,meta) for name in views}
    incoming={name:retire_missing(before[name],rows,len(SCHEMAS[name])) if name!='normalization_audit' else rows
              for name,rows in views.items()}
    added=sum(client.projected_cells(name,meta.get(name),before[name],rows) for name,rows in incoming.items())
    if documents is not None:
        old_grid=(documents['properties'] or {}).get('gridProperties',{})
        added+=max(0,documents['row_count']-old_grid.get('rowCount',0))*15
    if catalogue is not None and (catalogue['ui'] or {}).get('width')==14:
        from ui_freshness import UI_TAB
        added+=meta[UI_TAB]['gridProperties']['rowCount']
    verify_workbook_capacity(meta,added)
    if _values_fingerprint(read_tables(client))!=digest(inputs):raise ValueError('Source changed before publication')
    if documents is not None and read_archived_documents(client)!=archived_documents:
        raise ValueError('Document source archive changed before publication')
    audit=[row.copy() for row in views['normalization_audit']]
    for row in audit:
        if row[0]=='manifest':row[4]='publishing'
    _upsert_with_progress(client,'normalization_audit',audit,phase='mark_publishing',
        expected_before=before['normalization_audit'])
    counts={};expected={}
    for name,rows in incoming.items():
        if name=='normalization_audit':continue
        old=before[name]; w=len(SCHEMAS[name])
        changes=plan_rows(old or [SCHEMAS[name]],rows,w)
        positions={r[0]:i for i,r in enumerate(old) if r}
        positions.update((r[0],i) for i,r in changes)
        expected[name]=[(positions[r[0]],r) for r in rows]
        counts[name]=_upsert_with_progress(client,name,rows,phase=WRITE_PHASES[name],expected_before=old)
        props=client.metadata()[name]
        end=max([1,len(old)]+[i+1 for i,_ in changes])
        client.request('POST',':batchUpdate',json={'requests':[{'setBasicFilter':{'filter':{
            'range':{'sheetId':props['sheetId'],'startRowIndex':0,'endRowIndex':end,'startColumnIndex':0,'endColumnIndex':w+1},
            'criteria':{str(w-2):{'condition':{'type':'TEXT_EQ','values':[{'userEnteredValue':'current'}]}}}
        }}}]})
    client.publication_phase='write'
    publish_catalogue(client,catalogue)
    publish_documents(client,documents)
    client.publication_phase='source_recheck'
    if _values_fingerprint(read_tables(client))!=digest(inputs):raise ValueError('Source changed during publication; manifest remains unverified')
    if documents is not None and read_archived_documents(client)!=archived_documents:
        raise ValueError('Document source archive changed during publication; manifest remains unverified')
    for row in views['normalization_audit']:
        if row[0]=='manifest':row[4]='verified'
    audit_tab='normalization_audit'; width=len(SCHEMAS[audit_tab])
    widths={name:len(SCHEMAS[name]) for name in views}
    if catalogue is not None:
        from catalogue_publish import TAB as CATALOGUE_TAB
        widths[CATALOGUE_TAB]=26
        if catalogue['ui'] is not None:
            from ui_freshness import UI_TAB
            widths[UI_TAB]=15
    if documents is not None:
        from document_catalogue import TAB as DOCUMENTS_TAB
        widths[DOCUMENTS_TAB]=15
    try:
        _upsert_with_progress(client,audit_tab,views[audit_tab],phase='mark_verified')
        # Independently read every expected value after the final material write.
        client.publication_phase='final_readback'
        meta=_readback_metadata(client,widths)
        for name,checks in expected.items():verify_rows(client.values(name,meta[name]),checks,len(SCHEMAS[name]))
        actual=client.values(audit_tab,meta[audit_tab]); pos={r[0]:i for i,r in enumerate(actual) if r}
        verify_rows(actual,[(pos.get(r[0],len(actual)),r) for r in views[audit_tab]],width)
        verify_catalogue(client,catalogue)
        verify_documents(client,documents)
    except (ValueError,AttributeError,IndexError,KeyError,TypeError) as exc:
        # Only revert an independently observed manifest from this generation.
        # A transport failure can leave ambiguous write state and must stop.
        client.publication_phase='manifest_recovery'
        current=client.values(audit_tab,_readback_metadata(client,{audit_tab:width})[audit_tab])
        verified=next(row for row in views[audit_tab] if row[0]=='manifest')
        if verified in current:
            publishing=next(row for row in audit if row[0]=='manifest')
            _upsert_with_progress(client,audit_tab,[publishing],phase='manifest_recovery',expected_before=current)
        if isinstance(exc,ValueError):
            raise
        raise ValueError('Malformed final normalization readback') from exc
    print(dump({'mode':'unified_views_published_and_readback_verified','records':len(inputs),
                'rows':{k:len(v) for k,v in views.items()},'source_snapshot_sha256':digest(inputs),
                'reader_catalogue':catalogue['counts'] if catalogue else None,
                'reader_documents':{'documents':len(documents['rows'])-1,
                    'archived_copies':sum(bool(row[5]) for row in documents['rows'][1:])} if documents else None}))
    return result


def _failure_details(exc):
    """Only recognized, already sanitized Sheets errors may reach public logs."""
    details = {'mode': 'unified_publication_failed', 'error_type': type(exc).__name__}
    if isinstance(exc, RuntimeError):
        message = str(exc)
        status = re.fullmatch(r'Google Sheets HTTP ([45][0-9]{2})', message)
        if status:
            details['sheets_http_status'] = int(status[1])
        elif message == 'Google Sheets network failure; commit state must be checked before retry':
            details['sheets_network_failure'] = True
            if isinstance(exc,SheetsNetworkError):
                details.update(exc.public_details())
    return details


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--publish',action='store_true')
    p.add_argument('--as-of')
    p.add_argument('--offline-input',help='Local canonical source tables; may contain private data')
    p.add_argument('--out',help='Local output directory; forbidden with --publish')
    args=p.parse_args()
    if args.publish:
        if args.out or args.offline_input:p.error('Live publication never writes local/export artifacts')
        with current_archive() as archive_commit:
            print(dump({'mode':'public_pdf_snapshot_verified','commit_sha':archive_commit}))
            publish_all(as_of=args.as_of)
        return
    if not args.offline_input:p.error('Use --publish or --offline-input')
    path=Path(args.offline_input)
    if path.stat().st_size>50000000:raise ValueError('Offline input bound exceeded')
    tables=json.loads(path.read_text(encoding='utf8'))['sheets'];inputs,inventory=inputs_from_tables(tables)
    practical,excluded=select_inputs(inputs)
    result=normalize_inputs(practical,as_of=datetime.now(timezone.utc).date().isoformat() if args.as_of is None else args.as_of)
    result['audit'].update(publication_scope=SCOPE_VERSION,excluded_bulk_records=excluded,
        input_records_before_scope=len(inputs),source_snapshot_sha256=digest(inputs))
    result['audit']['input_inventory']=inventory
    views=prepare_views(result)
    if args.out:
        target=Path(args.out);target.mkdir(parents=True,exist_ok=True)
        (target/'normalized.json').write_text(dump(result),encoding='utf8')
        (target/'records.jsonl').write_text(''.join(dump(r)+'\n' for r in result['records']),encoding='utf8')
        for group in ('benefits','conditions','costs','codes'):
            (target/(group+'.jsonl')).write_text(''.join(dump(x)+'\n' for r in result['records'] for x in r[group]),encoding='utf8')
        (target/'audit.json').write_text(dump(result['audit']),encoding='utf8')
        (target/'views.json').write_text(dump(views),encoding='utf8')
    print(dump({'mode':'offline_unified_verified','records':len(practical),'views':{k:len(v) for k,v in views.items()}}))

if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(f'Unified normalization failed ({type(exc).__name__}); publication is not certified.')
        print(dump(_failure_details(exc)))
        raise SystemExit(1)
