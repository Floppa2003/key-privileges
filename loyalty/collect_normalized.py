"""Collect the registered public sources; each source has its own coverage report."""
from __future__ import annotations
import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlencode
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, TimeoutError as BrowserTimeout
from adapters import extract,next_state,s7_catalog,s7_detail,mir_detail,PROGRAMS,node_text,ural_catalog,key_catalog,mir_page_url
from normalized import VERSION,make_offer,content_hash,validate_offer,text,canonical_url
from partner_pages import CONFIG as PARTNER_PAGES
from public_transport import PublicSource
from source_selection import select_sources
from neva_mir import collect as collect_neva_mir
from mir_regions import collect_mir
from reviewed_pdf import extract_rgo_pdf
from t2_regions import collect_t2
from t2_source import closed_powerbank_report, is_closed_powerbank_report
from ural_ui import collect_ural
from announcements import collect_announcements
from selection_source import collect_selection
from tier_sources import collect_utair_tiers, collect_ural_tiers
from read_budget import within_source_budget, stops_catalog
from known_rules import collect_known_rules
from utair_documents import collect_documents
from recovered_sources import collect_recovered
from utair_support import collect_utair
from hse_alumni import collect_hse
from greatlist_alfa import collect as collect_greatlist
from konsierge_source import collect as collect_konsierge
from backit_catalog import collect as collect_backit
from avolta_source import collect as collect_avolta
from mantera_source import collect as collect_mantera
from x5_partners import collect as collect_x5
from magnit_partners import collect as collect_magnit
from gorod_source import collect as collect_gorod
from tsvetnoy_source import collect as collect_tsvetnoy
from flystation_source import collect as collect_flystation
from alfa_access import collect_access as collect_alfa_access
from alfa_public_rules import collect_core as collect_alfa_public_core, collect_cashback as collect_alfa_public_cashback
from alfa_partner_rules import collect as collect_alfa_partner_pdfs


from source_diagnostics import error_record, final_status


async def collect_s7(client,cfg,report,now,limit):
    raw=await within_source_budget(client,lambda:client.read(cfg['url']))
    if 'initialState' not in raw:raw=await within_source_budget(client,lambda:client.read(cfg['url'],render=True))
    candidates=s7_catalog(next_state(raw));report['discovered']=len(candidates)
    report['coverage']='all_unique_codes_in_public_initialState' if len(candidates)<=limit else 'detail_limit_reached'
    records=[]
    for index,entry in enumerate(candidates[:limit]):
        try:
            state=next_state(await within_source_budget(client,lambda:client.read(entry['url'])))
            rs=s7_detail(state,entry['url'],now)
            for r in rs:
                r['details']['catalog_benefit']=entry['catalog_benefit']
                r['details']['category_codes']=entry['category_codes']
                if entry['catalog_benefit'] and entry['catalog_benefit']!=r['benefit_text']:
                    r['warnings'].append('catalog_and_detail_wording_differ_preserved_separately')
                r['content_sha256']=content_hash(r)
            records.extend(rs)
        except Exception as exc:
            report['errors'].append(error_record(exc,'detail',entry['url']))
            if stops_catalog(exc):
                report['errors'][-1]['remaining']=len(candidates[:limit])-index
                break
    return records


def rgo_catalogue_entries(raw,base_url):
    """Keep the live card label beside its link; a logo filename is not a name."""
    soup=BeautifulSoup(raw,'html.parser');entries={}
    for node in soup.select('.loyalty-card__link[href]'):
        url=urljoin(base_url,node['href'])
        card=node.find_parent(class_='loyalty-card')
        heading=card.select_one('.loyalty-card__title') if card else None
        label=' '.join(heading.get_text(' ',strip=True).split()) if heading else ''
        entry=entries.setdefault(url,{'url':url,'label':''})
        if label and label not in entry['label'].split('; '):
            entry['label']='; '.join(filter(None,(entry['label'],label)))
    return list(entries.values())


async def collect_rgo(client,cfg,report,now,limit):
    raw=await client.read(cfg['url'],render=True)
    page=client.page;exhausted=False
    for _ in range(30):
        more=page.locator('.pagination-more .btn').first
        if not await more.count() or not await more.is_visible():exhausted=True;break
        before=await page.evaluate("""() => ({
            cards: document.querySelectorAll('.loyalty-card').length,
            links: new Set(Array.from(document.querySelectorAll('.loyalty-card__link[href]'),
                                      node => node.href)).size
        })""")
        await more.click(timeout=5000)
        try:
            await within_source_budget(client,lambda:page.wait_for_function("""before => (
                document.querySelectorAll('.loyalty-card').length > before.cards
                && new Set(Array.from(document.querySelectorAll('.loyalty-card__link[href]'),
                                     node => node.href)).size > before.links
            )""",arg=before,timeout=10000))
        except BrowserTimeout:
            report['errors'].append({'phase':'catalog','reason':'load_more_did_not_grow'});break
    else:
        more=page.locator('.pagination-more .btn').first
        exhausted=not await more.count() or not await more.is_visible()
        if not exhausted:
            report['errors'].append({'phase':'catalog','reason':'pagination_iteration_limit_reached'})
    catalogue=await page.content()
    entries=rgo_catalogue_entries(catalogue,cfg['url'])
    urls=[e['url'] for e in entries]
    report['discovered']=len(urls);report['coverage']='load_more_exhausted' if exhausted else 'pagination_not_exhausted'
    records=[]
    for index,entry in enumerate(entries[:limit]):
        url=entry['url']
        try:
            if urlsplit(url).path.lower().endswith('.pdf'):
                data=await within_source_budget(client,lambda:client.read_pdf(url))
                rows=await within_source_budget(client,lambda:asyncio.to_thread(extract_rgo_pdf,data,url,now,
                    label=entry['label'],parent_sha256=hashlib.sha256(catalogue.encode()).hexdigest()))
                records.extend(rows)
                if rows[0]['details']['document_errors']:
                    report['errors'].append({'phase':'document_text','path':urlsplit(url).path,'errors':rows[0]['details']['document_errors']})
            else:
                records.extend(extract('rgo',await within_source_budget(client,lambda:client.read(url)),url,now))
        except Exception as exc:
            report['errors'].append(error_record(exc,'detail',url))
            if stops_catalog(exc):
                report['errors'][-1]['remaining']=len(urls[:limit])-index
                break
    if len(urls)>limit:report['coverage']='detail_limit_reached'
    return records


KEY_NODE_TIMEOUT = 950
KEY_SNAPSHOT_BYTES = 64_000_000


async def key_refresh(output):
    proc = await asyncio.create_subprocess_exec('node','key/refresh.mjs','--output-dir',output,
        stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
    try:
        if await asyncio.wait_for(proc.wait(),timeout=KEY_NODE_TIMEOUT):
            raise RuntimeError('key_live_refresh_failed')
    finally:
        if proc.returncode is None:
            try: proc.kill()
            except ProcessLookupError: pass
            await proc.wait()


async def collect_key(report):
    from key_hotels import report_snapshot, stamp
    # A private per-run output also fences off yesterday's committed snapshot.
    with tempfile.TemporaryDirectory(prefix='loyalty-key-') as output:
        await key_refresh(output)
        paths = {name: Path(output, name + '.json') for name in ('catalog', 'status')}
        if paths['catalog'].stat().st_size > KEY_SNAPSHOT_BYTES or paths['status'].stat().st_size > 2_000_000:
            raise ValueError('key_snapshot_byte_bound_exceeded')
        data, status = (json.loads(paths[name].read_bytes()) for name in paths)
    completed = data['completed_at']
    if (status['schema_version'] != 2 or status['content_sha256'] != data['content_sha256']
            or status['completed_at'] != completed or status['fetched_at'] != data['fetched_at']
            or not 0 <= (datetime.now(timezone.utc)-stamp(completed)).total_seconds() <= 120):
        raise ValueError('key_snapshot_not_fresh_or_unpaired')
    records=key_catalog(data,completed)
    report_snapshot(data, records, report)
    report['discovered']=len(records)
    return records


async def read_html_page(client, cfg, report):
    url = cfg['url']
    render = cfg.get('render', True)
    readiness = {'ready_selector': cfg['ready_selector']} if cfg.get('ready_selector') else {}
    if cfg['id'] != 'af_galladance':
        return await client.read(url, render=render, **readiness)
    if url != PARTNER_PAGES['af_galladance']['url'] or render or readiness:
        raise ValueError('galladance_unreviewed_route')

    async def attempt(render_page):
        entry = {'method': 'browser_navigation' if render_page else 'static_http'}
        report.setdefault('read_attempts', []).append(entry)
        try:
            body = await client.read(url, render=render_page)
            if render_page and canonical_url(client.page.url) != canonical_url(url):
                raise ValueError('galladance_article_redirected')
        except Exception as exc:
            entry.update(status='failed', error=error_record(exc, 'page_read', url))
            raise
        entry['status'] = 'received'
        return body

    try:
        return await attempt(False)
    except (BrowserTimeout, TimeoutError):
        # Only a transport timeout on this static GET permits the other public read.
        return await attempt(True)


async def one(browser,cfg,now,limit,mac_snapshot=None,mac_blob=''):
    report={'source_id':cfg['id'],'name':cfg['name'],'root':cfg['url'],'status':'failed',
            'discovered':0,'normalized':0,'failed':0,'coverage':'not_collected',
            'region':None,'errors':[],'observed_at':now,
            'route_kind':'access_probe' if cfg['mode']=='probe' else 'collector'}
    records=[];client=None
    deadline=time.monotonic()+source_budget(cfg)
    try:
        mac_snapshot = mac_snapshot or os.getenv('MAC_URAL_SNAPSHOT')
        mac_blob = mac_blob or os.getenv('MAC_URAL_EXPECT_BLOB','')
        imported = False
        mir_path = os.getenv('MAC_MIR_SNAPSHOT')
        mir_blob = os.getenv('MAC_MIR_EXPECT_BLOB','')
        gorod_path = os.getenv('MAC_GOROD_SNAPSHOT')
        gorod_blob = os.getenv('MAC_GOROD_EXPECT_BLOB','')
        if (mac_snapshot or mac_blob) and cfg['id'] in ('ural','ural_tiers'):
            from mac_ural_snapshot import read_snapshot
            try:
                records, evidence = read_snapshot(mac_snapshot,cfg['id'],now,limit,mac_blob)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
                report['mac_ural_attempt'] = 'unavailable_or_invalid'
                if mac_blob:
                    raise ValueError('required_mac_ural_snapshot_rejected') from exc
            else:
                report.update(evidence)
                imported = True
        if (mir_path or mir_blob) and cfg['id']=='mir':
            from mac_mir_snapshot import read_snapshot
            try:
                records,evidence = read_snapshot(mir_path,now,limit,mir_blob)
            except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
                report['mac_mir_attempt'] = 'unavailable_or_invalid'
                if mir_blob:
                    raise ValueError('required_mac_mir_snapshot_rejected') from exc
            else:
                report.update(evidence)
                imported = True
        if (gorod_path or gorod_blob) and cfg['id']=='gorod_public':
            from mac_gorod_snapshot import read_snapshot
            try:
                records,evidence = await read_snapshot(gorod_path,now,limit,gorod_blob)
            except (OSError,ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
                report['mac_gorod_attempt'] = 'unavailable_or_invalid'
                if gorod_blob:
                    raise ValueError('required_mac_gorod_snapshot_rejected') from exc
            else:
                report.update(evidence)
                imported = True
        if imported:pass
        elif cfg['mode']=='key':records=await collect_key(report)
        elif cfg['mode']=='retired_campaign' and cfg['id']=='t2_powerbank':
            closed_powerbank_report(report, now)
        elif cfg['mode']=='recovered':records=await collect_recovered(cfg,report,now,limit)
        elif cfg['id']=='utair':records=await collect_utair(cfg,report,now,limit)
        elif cfg['id']=='alfa_only_partner_offers':await collect_alfa_access(cfg,report)
        elif cfg['id']=='alfa_only_public_rules':records=await collect_alfa_public_core(cfg,report,now,limit)
        elif cfg['id']=='alfa_only_cashback_rules':records=await collect_alfa_public_cashback(cfg,report,now,limit)
        elif cfg['id']=='alfa_only_partner_pdf_offers':records=await collect_alfa_partner_pdfs(cfg,report,now,limit)
        elif cfg['id']=='konsierge_public':records=await collect_konsierge(browser,cfg,report,now,limit)
        else:
            async with PublicSource(browser,cfg['url']) as client:
                client.deadline=deadline
                mode=cfg['mode']
                if mode=='x5_public':records=await collect_x5(client,cfg,report,now,limit)
                elif mode=='magnit_public':records=await collect_magnit(client,cfg,report,now,limit)
                elif mode=='gorod_public':records=await collect_gorod(client,cfg,report,now,limit)
                elif mode=='tsvetnoy_public':records=await collect_tsvetnoy(client,cfg,report,now,limit)
                elif mode=='flystation_public':records=await collect_flystation(client,cfg,report,now,limit)
                elif mode=='solo_public_offers':
                    from solo_catalog import collect as collect_solo_catalog
                    records=await collect_solo_catalog(client,cfg,report,now,limit)
                elif mode=='solo_public_rules':
                    from solo_rules import collect as collect_solo_rules
                    records=await collect_solo_rules(client,cfg,report,now,limit)
                elif mode=='backit':records=await collect_backit(client,cfg,report,now,limit)
                elif mode=='avolta':records=await collect_avolta(client,cfg,report,now,limit)
                elif mode=='mantera':records=await collect_mantera(client,cfg,report,now,limit)
                elif mode=='greatlist':records=await collect_greatlist(client,cfg,report,now,limit)
                elif mode=='hse':records=await collect_hse(client,cfg,report,now,limit)
                elif mode=='s7':records=await collect_s7(client,cfg,report,now,limit)
                elif mode=='ural':records=await collect_ural(client,cfg,report,now,limit)
                elif mode=='rgo':records=await collect_rgo(client,cfg,report,now,limit)
                elif mode=='neva_mir':
                    records, metrics = await collect_neva_mir(client, cfg, now)
                    report.update(metrics)
                elif mode=='mir':records=await collect_mir(client,cfg,report,now,limit)
                elif mode=='t2':records=await collect_t2(client,cfg,report,now,limit)
                elif mode=='announcements':records=await collect_announcements(client,cfg,report,now,limit)
                elif mode=='selection':records=await collect_selection(client,cfg,report,now,limit)
                elif mode=='utair_tiers':records=await collect_utair_tiers(client,cfg,report,now,limit)
                elif mode=='ural_tiers':records=await collect_ural_tiers(client,cfg,report,now,limit)
                elif mode=='known_rules':records=await collect_known_rules(client,cfg,report,now,limit)
                elif mode=='utair_documents':records=await collect_documents(client,cfg,report,now,limit)
                elif mode=='html':
                    raw=await read_html_page(client,cfg,report)
                    records=extract(cfg['id'],raw,cfg['url'],now)
                    if not records:
                        raw=await read_html_page(client,cfg,report)
                        records=extract(cfg['id'],raw,cfg['url'],now)
                    if not records:raise RuntimeError('no_offer_blocks_found')
                    report['discovered']=len(records);report['coverage']=cfg.get('coverage_scope','all_matched_blocks_on_public_page')
                else:
                    await client.read(cfg['url'],render=True)
                    report['coverage']='page_accessible_adapter_not_yet_implemented'
                    report['errors'].append({'phase':'extraction','reason':'no_reviewed_adapter'})
        for r in records:
            validate_offer(r)
            if r['details'].get('extraction_method')=='source_pdf_original_only':
                report['errors'].append({'phase':'document_text','reason':'pdf_original_requires_viewing',
                    'document_sha256':r['details']['document_sha256']})
        # One physical document can create several bounded evidence parts.
        report['discovered_items']=report['discovered']
        report['discovered']=max(report['discovered'],len(records))
        report['normalized']=len(records)
        if not is_closed_powerbank_report(report):
            report['status']=final_status(records,report['errors'])
    except Exception as exc:
        phase='source'
        report['errors'].append(error_record(exc,phase,cfg['url']))
        report['status']=final_status(records,report['errors'])
        report['normalized']=len(records)
    report['failed']=len(report['errors'])
    print(json.dumps({k:report[k] for k in ('source_id','status','discovered','normalized','failed')},ensure_ascii=False),flush=True)
    return report,records


def source_budget(cfg):
    budget=cfg.get("timeout_seconds",900 if cfg.get("id")=="mir" else 420)
    if type(budget) is not int or not 30<=budget<=1000:
        raise ValueError("invalid_source_timeout")
    return budget


async def bounded_source(factory,sem,timeout=420):
    # A queued source has not started its network budget yet.
    async with sem:
        return await asyncio.wait_for(factory(),timeout=timeout)


async def main():
    p=argparse.ArgumentParser();p.add_argument('--limit',type=int,default=200);p.add_argument('--out',default='loyalty-output');p.add_argument('--sources',default='',help='Comma-separated registered source IDs; blank retains the full scheduled scope');args=p.parse_args()
    if not 1<=args.limit<=500:p.error('limit must be 1..500')
    cfgs=select_sources(json.loads(Path(__file__).with_name('sources_normalized.json').read_text()),args.sources)
    now=datetime.now(timezone.utc).isoformat();run_id=os.getenv('GITHUB_RUN_ID',now)+':'+os.getenv('GITHUB_RUN_ATTEMPT','1')
    out=Path(args.out);out.mkdir(parents=True,exist_ok=True)
    from collection_runtime import collect_batch, atomic_json
    bundle = None
    def checkpoint(results, runtime):
        nonlocal bundle
        bundle={'schema_version':2,'run_id':run_id,'observed_at':now,
                'sources':[r for r,_ in results],
                'records':[r for _,rows in results for r in rows],
                'collection_runtime':runtime}
        atomic_json(out/'normalized.json',bundle)
    # Preserve code identity even if a later read or browser cleanup fails.
    manifest={str(f):hashlib.sha256(f.read_bytes()).hexdigest() for f in Path('loyalty').glob('*.py')}
    atomic_json(out/'code_hashes.json',manifest)
    async with async_playwright() as p:
        browser=await p.chromium.launch()
        browser._loyalty_read_locks={}
        try:
            await collect_batch(cfgs,lambda cfg:one(browser,cfg,now,args.limit),
                                source_budget,checkpoint,now)
        finally:
            await asyncio.wait_for(browser.close(),timeout=10)
    reports=bundle['sources'];records=bundle['records']
    with (out/'offers.jsonl').open('w',encoding='utf8') as f:
        for r in records:f.write(json.dumps(r,ensure_ascii=False)+'\n')
    (out/'coverage.json').write_text(json.dumps(reports,ensure_ascii=False,indent=2),encoding='utf8')
    lines=['# Public loyalty collection','',f'Run: {run_id}',f'Observed: {now}',f"Collection execution: {bundle['collection_runtime']['state']}; completed {bundle['collection_runtime']['completed_sources']}/{len(cfgs)} source workers. Source health is reported separately.",'',
           '| Source | Records | Discovered | Status | Coverage |','|---|---:|---:|---|---|']
    lines.extend(f"| {r['source_id']} | {r['normalized']} | {r['discovered']} | {r['status']} | {r['coverage']} |" for r in reports)
    lines.extend(['','Counts include membership plans and campaigns, not only unique partners. Source publication is not proof of user eligibility. Failed observations never delete stored offers or refresh their dates. Complete reviewed Backit/Avolta inventories may reversibly withhold unsupported offers; the three public reward sources have a separate 7-day reader freshness limit, not an inferred expiry date.'])
    summary='\n'.join(lines)+'\n';(out/'summary.md').write_text(summary,encoding='utf8')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as f:f.write(summary)
    if not records:
        from source_lifecycle import validate_inventories
        if not validate_inventories(bundle):raise SystemExit(2)

if __name__=='__main__':asyncio.run(main())
