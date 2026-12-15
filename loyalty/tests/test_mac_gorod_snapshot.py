"""A paginated public catalogue replayed through the real Gorod collector."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest
from unittest.mock import AsyncMock, patch

LIB = Path(__file__).parents[1]
sys.path.insert(0, str(LIB))

from collect_normalized import one
from collection_runtime import collect_batch
from normalized import content_hash
from sheets_normalized import prepare, SCHEMAS
from source_lifecycle import health_summary, reconcile_rows, validate_inventories
from test_catalogue_expansion import coupon, gorod, bundle as live_bundle

HOST = 'https://gorodtroika.ru'
ROOT = HOST + '/bonus-plus/coupons'
CHECKED = '2026-12-15T09:00:00+00:00'
CFG = dict(id='gorod_public', name='Город / Тройка', mode='gorod_public', url=ROOT)


def capture():
    """Synthetic pagination around existing reviewed partner/coupon shapes."""
    result = dict(schema_version=1, source_url=ROOT,
                  started_at='2026-12-15T08:00:00Z', completed_at='2026-12-15T08:01:00Z',
                  status='complete', responses=[], errors=[])

    def add(kind, path, data):
        # A fixture response hash is distinct from the scoped JSON hash. The
        # actual capture computes this before stripping unrelated page state.
        result['responses'].append(dict(kind=kind, url=HOST+path,
            observed_at=f"2026-12-15T08:00:{len(result['responses'])+1:02d}Z",
            http_status=200, response_sha256=hashlib.sha256(('fixture body '+path).encode()).hexdigest(),
            data=data))

    add('json', '/api/system/regions?region_id=1',
        {'elements':[{'id':1,'name':'Москва'},{'id':2,'name':'Санкт-Петербург'}]})
    add('json', '/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1',
        {'elements':[{'id':3211,'name':'Отелло'}], 'hasMore':True, 'searchId':'public-cursor'})
    add('json', '/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1&element_id=3211&search_id=public-cursor',
        {'elements':[{'id':3212,'name':'Второй партнёр'}], 'hasMore':False})
    add('json', '/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=2',
        {'elements':[{'id':3211,'name':'Отелло'}], 'hasMore':False})
    add('json', '/api/bonus_plus/coupons/partners?limit=10&region_id=1',
        {'elements':[{'id':3507,'coupons':{'elements':[{'id':19560,'name':'Кофе'}],
                                         'hasMore':True,'total':2}}], 'hasMore':True})
    add('json', '/api/bonus_plus/coupons/partners?limit=10&region_id=1&element_id=3507',
        {'elements':[{'id':3212,'coupons':{'elements':[],'hasMore':False}}], 'hasMore':False})
    add('json', '/api/bonus_plus/coupons/partners?limit=10&region_id=2',
        {'elements':[{'id':3507,'coupons':{'elements':[{'id':19560,'name':'Кофе'}],
                                         'hasMore':False}}], 'hasMore':False})
    for pid, name in ((3211,'Отелло'), (3212,'Второй партнёр'), (3507,'Tasty Coffee')):
        evidence = gorod()['data']
        evidence['partner'].update(id=pid, name=name)
        for row in evidence['earn']['bonusByLevel']:
            row['level'] = {key:row['level'][key] for key in ('id','number','name')}
        if pid==3507:
            evidence['earn']['bonusByLevel'] = []
        inner = [{'id':19560,'name':'Кофе'}, {'id':19561,'name':'Второй купон'}] if pid==3507 else []
        add('partner', '/partners/'+str(pid),
            {'partnerData':evidence['partner'], 'partnerBonusesEarn':evidence['earn'],
             'partnerBonusesSpend':evidence['spend'],
             'partnerCouponsData':{'elements':inner,'hasMore':False,'total':len(inner)}})
    for cid in (19560,19561):
        data = coupon()['data']
        data['id'] = cid
        add('coupon', '/bonus-plus/coupons/'+str(cid), {'couponData':data})
    return result


class GorodMacSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'gorod.json'
        self.capture = capture()
        self.write()

    def write(self):
        self.path.write_text(json.dumps(self.capture, ensure_ascii=False), encoding='utf8')

    def bundle(self, *, expected='', limit=500, checked=CHECKED):
        env = {'MAC_GOROD_SNAPSHOT':str(self.path), 'MAC_GOROD_EXPECT_BLOB':expected}
        with patch.dict('os.environ', env), patch('collect_normalized.PublicSource') as network:
            network.side_effect = AssertionError('Snapshot import attempted a network read')
            report, records = asyncio.run(one(None, CFG, checked, limit))
        self.assertFalse(network.called, 'A verified Mac snapshot must be replayed without network')
        return dict(schema_version=2, run_id='gorod-mac-test', observed_at=checked,
                    sources=[report], records=records)

    def blob(self):
        raw = self.path.read_bytes()
        return hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()

    def read(self, **kwargs):
        from mac_gorod_snapshot import read_snapshot
        return asyncio.run(read_snapshot(self.path,CHECKED,500,**kwargs))

    def test_paginated_catalogue_inner_coupons_and_own_times_reach_publisher(self):
        bundle = self.bundle()
        report = bundle['sources'][0]
        self.assertEqual(report['status'], 'ok')
        self.assertEqual({row['native_id'] for row in bundle['records']},
                         {'partner:3211','partner:3212','coupon:19560','coupon:19561'})
        self.assertEqual(report['native_inventory_v1']['excluded'],
                         {'partner:3507':'no_concrete_partner_benefit'})
        self.assertEqual(report['discovered'], 5)
        by_url = {receipt['url']:receipt for receipt in self.capture['responses']}
        for row in bundle['records']:
            receipt = by_url[row['source_url']]
            self.assertEqual(row['observed_at'], receipt['observed_at'])
            evidence = row['details']['public_reward_evidence']
            self.assertEqual(evidence['page_sha256'], receipt['response_sha256'])
            self.assertIn('mac_gorod_observation', row['details'])
        cells = prepare(bundle)
        self.assertEqual([row[22] for row in cells['parser_offers']],
                         [row['observed_at'] for row in bundle['records']])
        self.assertEqual(cells['parser_coverage'][0][12], self.capture['completed_at'])
        self.assertTrue(health_summary(bundle)[0]['healthy'])
        self.assertIn('gorod_public', validate_inventories(bundle))

    def test_missing_detail_preserves_other_fresh_rows_without_retiring_or_refreshing_old(self):
        original = self.bundle()
        existing = prepare(original)['parser_offers']
        self.capture['responses'] = [r for r in self.capture['responses']
                                    if r['url']!=HOST+'/bonus-plus/coupons/19561']
        self.capture['status'] = 'partial'
        self.capture['errors'] = [{'operation':'coupon','request_path':'/bonus-plus/coupons/19561',
                                  'reason':'connection_reset','observed_at':'2026-12-15T08:00:40Z'}]
        self.write()
        partial = self.bundle()
        self.assertEqual(partial['sources'][0]['status'], 'partial')
        self.assertEqual(len(partial['records']), 3)
        self.assertFalse(partial['sources'][0]['native_inventory_v1']['complete'])
        self.assertTrue(health_summary(partial)[0]['blocking'])
        self.assertNotIn('gorod_public', validate_inventories(partial))
        cells = prepare(partial)['parser_offers']
        changed = reconcile_rows(partial, [SCHEMAS['parser_offers'],*existing], cells)
        self.assertEqual(changed, cells)
        missing = next(row for row in existing if row[17].endswith('/19561'))
        self.assertNotIn(missing[0], {row[0] for row in changed})

    def test_large_interrupted_capture_keeps_diagnostics_within_publisher_cell_limit(self):
        # A real Mac capture stopped after 429 and left 181 requested details
        # without receipts. Reproduce that scale with paginated synthetic IDs.
        native = [{'id':3211,'name':'Отелло'},{'id':3212,'name':'Второй партнёр'}]
        native += [{'id':10000+i,'name':'Недочитанный партнёр '+str(i)} for i in range(181)]
        pages = []
        for offset in range(0,len(native),30):
            receipt = deepcopy(self.capture['responses'][1])
            receipt['url'] = HOST+'/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1'
            if offset:
                receipt['url'] += '&element_id='+str(native[offset-1]['id'])+'&search_id=public-cursor'
            receipt['data'] = {'elements':native[offset:offset+30],
                               'hasMore':offset+30<len(native),'searchId':'public-cursor'}
            pages.append(receipt)
        self.capture['responses'] = self.capture['responses'][:1]+pages+self.capture['responses'][3:]
        self.capture['status'] = 'partial'
        self.capture['errors'] = [{'operation':'partner','request_path':'/partners/10000',
            'reason':'http_refusal','http_status':429,'observed_at':'2026-12-15T08:00:40Z'}]
        self.write()
        bundle = self.bundle(expected=self.blob())
        report = bundle['sources'][0]
        self.assertEqual(len(bundle['records']),4)
        self.assertEqual(report['status'],'partial')
        # This used to fail in model.cell: repeated replay exception chains
        # expanded parser_coverage!L2 beyond its unchanged 40,000-char bound.
        cells = prepare(bundle)
        self.assertLessEqual(len(cells['parser_coverage'][0][11]),40000)
        missing = [e for e in report['errors'] if e['reason']=='mac_gorod_missing_response']
        self.assertEqual(len(missing),1)
        self.assertEqual(missing[0]['remaining'],181)
        self.assertLessEqual(len(missing[0]['native_examples']),10)
        self.assertTrue(any(e.get('http_status')==429 and e['request_path']=='/partners/10000'
                            for e in report['errors']))
        self.assertFalse(health_summary(bundle)[0]['healthy'])
        self.assertTrue(health_summary(bundle)[0]['blocking'])
        self.assertIn('rate_limited',health_summary(bundle)[0]['error_categories'])
        self.assertNotIn('gorod_public',validate_inventories(bundle))

    def test_exact_blob_failure_is_closed_without_cloud_fallback(self):
        bundle = self.bundle(expected='0'*40)
        self.assertEqual(bundle['records'], [])
        self.assertEqual(bundle['sources'][0]['status'], 'failed')

    def test_exact_bytes_and_scoped_payload_keep_distinct_hashes(self):
        from mac_gorod_snapshot import digest
        bundle = self.bundle(expected=self.blob())
        by_url = {r['url']:r for r in self.capture['responses']}
        for row in bundle['records']:
            binding = row['details']['mac_gorod_observation']
            self.assertEqual(binding['blob'],self.blob())
            self.assertEqual(binding['scoped_payload_sha256'],digest(by_url[row['source_url']]['data']))
            self.assertNotEqual(binding['response_sha256'],binding['scoped_payload_sha256'])

    def test_missing_detail_cannot_be_called_complete_by_capture_label(self):
        self.capture['responses'].pop()
        self.write()
        bundle = self.bundle(expected=self.blob())
        self.assertEqual(len(bundle['records']),3)
        self.assertEqual(bundle['sources'][0]['status'],'partial')
        self.assertFalse(health_summary(bundle)[0]['inventory_complete'])
        self.assertTrue(health_summary(bundle)[0]['blocking'])

    def test_truncated_coupon_group_cannot_claim_its_last_page_is_complete(self):
        # If hasMore lies, the original collector no longer requests the
        # partner's expanded list. Explicit total still proves a missing card.
        group = self.capture['responses'][4]['data']['elements'][0]['coupons']
        group['hasMore'] = False
        self.capture['responses'] = [r for r in self.capture['responses'] if r['url'] not in
            (HOST+'/partners/3507', HOST+'/bonus-plus/coupons/19561')]
        self.write()
        bundle = self.bundle(expected=self.blob())
        self.assertFalse(health_summary(bundle)[0]['healthy'])
        self.assertNotIn('gorod_public',validate_inventories(bundle))
        self.assertEqual(bundle['records'],[])

    def test_duplicate_coupon_ids_cannot_replace_missing_cards_in_one_list(self):
        for location in ('group','inner'):
            self.capture = capture()
            if location=='group':
                listing = self.capture['responses'][4]['data']['elements'][0]['coupons']
                listing['hasMore'] = False
                self.capture['responses'] = [r for r in self.capture['responses']
                                            if r['url']!=HOST+'/partners/3507']
            else:
                listing = self.capture['responses'][9]['data']['partnerCouponsData']
            listing['elements'] = [listing['elements'][0],deepcopy(listing['elements'][0])]
            self.capture['responses'] = [r for r in self.capture['responses']
                                        if r['url']!=HOST+'/bonus-plus/coupons/19561']
            self.write()
            with self.subTest(location=location):
                bundle = self.bundle(expected=self.blob())
                self.assertFalse(health_summary(bundle)[0]['healthy'])
                self.assertNotIn('gorod_public',validate_inventories(bundle))
                self.assertEqual(bundle['records'],[])

    def test_captured_preexcluded_coupon_is_accounted_without_becoming_an_offer(self):
        self.capture['responses'][9]['data']['partnerCouponsData']['elements'][1]['name'] = 'Кредитная карта'
        self.capture['responses'][-1]['data']['couponData']['name'] = 'Кредитная карта'
        self.write()
        bundle = self.bundle(expected=self.blob())
        self.assertEqual(bundle['sources'][0]['status'],'ok')
        self.assertEqual(len(bundle['records']),3)
        self.assertEqual(bundle['sources'][0]['native_inventory_v1']['excluded']['coupon:19561'],
                         'financial_or_acquisition_ad')
        self.assertTrue(health_summary(bundle)[0]['healthy'])
        original = deepcopy(self.capture)
        for field,value in (('id',9999),('name','Скидка на кофе'),('partner',{'id':3212,'name':'Другой','available':True})):
            self.capture = deepcopy(original)
            self.capture['responses'][-1]['data']['couponData'][field] = value
            self.write()
            with self.subTest(field=field),self.assertRaises(ValueError):
                self.read()

    def test_nested_state_cannot_hide_inside_a_scalar_public_field(self):
        for kind,field in (('partner','specialConditions'),('coupon','terms')):
            self.capture = capture()
            receipt = next(r for r in self.capture['responses'] if r['kind']==kind)
            receipt['data'][kind+'Data'][field] = {'session':'PRIVATE'}
            self.write()
            with self.subTest(kind=kind),self.assertRaises(ValueError):
                self.read()

    def test_observed_presence_type_array_survives_full_import_without_network(self):
        fixtures = Path(__file__).parent
        online = json.loads((fixtures/'fixtures/reconciled/gorod_coupon_discounts_20261114.json').read_text())
        offline = json.loads((fixtures/'fixtures_live/observed-owned-bonus-followup-20261114.json').read_text())
        observed = [online['records'][10]['evidence']['data']['partner']['presenceType'],
                    offline['records'][49]['evidence']['data']['partner']['presenceType']]
        self.assertEqual(observed,[['online'],['offline']])
        for presence in observed:
            self.capture = capture()
            self.capture['responses'][7]['data']['partnerData']['presenceType'] = presence
            self.write()
            with self.subTest(presence=presence):
                bundle = self.bundle(expected=self.blob())
                self.assertEqual(bundle['sources'][0]['status'],'ok')
                row = next(r for r in bundle['records'] if r['native_id']=='partner:3211')
                self.assertEqual(row['details']['public_reward_evidence']['data']['partner']['presenceType'],presence)
                self.assertTrue(health_summary(bundle)[0]['healthy'])
                self.assertEqual(len(prepare(bundle)['parser_offers']),4)
        for presence in ({'session':'PRIVATE'},[{'session':'PRIVATE'}],[['offline']],[1],[True],[''],
                         ['x'*101],['offline']*17,'offline'):
            self.capture = capture()
            self.capture['responses'][7]['data']['partnerData']['presenceType'] = presence
            self.write()
            with self.subTest(invalid=presence),self.assertRaises(ValueError):
                self.read()

    def test_cursor_region_and_inner_inventory_corruption_never_authorize_retirement(self):
        original = deepcopy(self.capture)
        for mode in ('missing_cursor','wrong_search_cursor','wrong_region','duplicate_page',
                     'missing_inner_page','detail_native_conflict','foreign_receipt'):
            self.capture = deepcopy(original)
            if mode=='missing_cursor':
                self.capture['responses'].pop(2)
            elif mode=='wrong_search_cursor':
                self.capture['responses'][2]['url'] = self.capture['responses'][2]['url'].replace('public-cursor','wrong-cursor')
            elif mode=='wrong_region':
                self.capture['responses'][3]['url'] = self.capture['responses'][3]['url'].replace('region_id=2','region_id=3')
            elif mode=='duplicate_page':
                self.capture['responses'][2]['data']['elements'] = deepcopy(self.capture['responses'][1]['data']['elements'])
            elif mode=='missing_inner_page':
                self.capture['responses'][9]['data']['partnerCouponsData']['hasMore'] = True
            elif mode=='detail_native_conflict':
                self.capture['responses'][7]['data']['partnerData']['id'] = 9999
            else:
                extra = deepcopy(self.capture['responses'][-1])
                extra['url'] = HOST+'/bonus-plus/coupons/9999'
                self.capture['responses'].append(extra)
            self.write()
            with self.subTest(mode=mode):
                bundle = self.bundle(expected=self.blob())
                self.assertNotIn('gorod_public',validate_inventories(bundle))
                self.assertFalse(health_summary(bundle)[0]['healthy'])

    def test_unrelated_or_private_state_and_duplicate_receipts_are_rejected(self):
        original = deepcopy(self.capture)
        for mode in ('foreign_host','query','duplicate','private_root','private_nested','unfinished','status'):
            self.capture = deepcopy(original)
            if mode=='foreign_host':
                self.capture['responses'][0]['url'] = 'https://other.invalid/api/system/regions?region_id=1'
            elif mode=='query':
                self.capture['responses'][0]['url'] += '&session=PRIVATE'
            elif mode=='duplicate':
                self.capture['responses'].append(deepcopy(self.capture['responses'][0]))
            elif mode=='private_root':
                self.capture['responses'][7]['data']['account'] = {'email':'PRIVATE'}
            elif mode=='private_nested':
                self.capture['responses'][7]['data']['partnerData']['howTo']['items'][0]['session'] = 'PRIVATE'
            elif mode=='unfinished':
                self.capture['status'] = 'collecting'
            else:
                self.capture['responses'][0]['http_status'] = 429
            self.write()
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                self.read()

    def test_time_bounds_and_moscow_day_fail_closed(self):
        original = deepcopy(self.capture)
        for value in ('2026-12-14T20:59:59Z','2026-12-15T09:00:01Z','2026-12-15T08:00:10',
                      '2026-12-15T08:00:10+03:00','2026-12-15T07:59:59Z'):
            self.capture = deepcopy(original)
            self.capture['responses'][-1]['observed_at'] = value
            self.write()
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.read()
        self.capture = deepcopy(original)
        self.write()
        bundle = self.bundle(expected=self.blob(),checked='2026-12-15T21:00:00Z')
        self.assertEqual(bundle['records'],[])

    def test_optional_stale_or_invalid_snapshot_uses_original_public_route(self):
        for mode in ('stale','malformed'):
            if mode=='malformed':
                self.path.write_text('{')
            env = {'MAC_GOROD_SNAPSHOT':str(self.path),'MAC_GOROD_EXPECT_BLOB':''}
            with self.subTest(mode=mode),patch.dict('os.environ',env), \
                    patch('collect_normalized.PublicSource') as network, \
                    patch('collect_normalized.collect_gorod',new_callable=AsyncMock) as live:
                live.return_value = []
                report,records = asyncio.run(one(None,CFG,'2026-12-16T09:00:00Z',500))
                network.assert_called_once()
                live.assert_awaited_once()
                self.assertEqual(report['mac_gorod_attempt'],'unavailable_or_invalid')
                self.assertNotIn('mac_gorod_snapshot',report)

    def test_partial_or_limit_has_no_complete_inventory_even_with_usable_rows(self):
        for mode in ('partial_label','capture_error','limit'):
            self.capture = capture()
            if mode=='partial_label':
                self.capture['status'] = 'partial'
            elif mode=='capture_error':
                self.capture['errors'] = [{'operation':'capture','request_path':'/',
                    'reason':'capture_incomplete','observed_at':'2026-12-15T08:00:40Z'}]
            self.write()
            with self.subTest(mode=mode):
                bundle = self.bundle(limit=1 if mode=='limit' else 500)
                self.assertEqual(len(bundle['records']),1 if mode=='limit' else 4)
                self.assertFalse(health_summary(bundle)[0]['healthy'])
                self.assertTrue(health_summary(bundle)[0]['blocking'])
                self.assertNotIn('gorod_public',validate_inventories(bundle))
                prepare(bundle)

    def test_changed_record_time_payload_or_binding_is_rejected_after_rehash(self):
        original = self.bundle()
        for mode in ('time','provenance','binding','inventory'):
            bundle = deepcopy(original)
            row = bundle['records'][0]
            report = bundle['sources'][0]
            if mode=='time':
                row['observed_at'] = CHECKED
            elif mode=='provenance':
                row['details']['public_reward_evidence']['page_sha256'] = 'f'*64
            elif mode=='binding':
                report['mac_gorod_snapshot']['records'].pop(row['id'])
            else:
                report['native_inventory_v1']['ids'].append('coupon:99999')
            row['content_sha256'] = content_hash(row)
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                prepare(bundle)

    def test_old_capture_neither_overwrites_newer_row_nor_undoes_newer_hold(self):
        bundle = self.bundle()
        incoming = prepare(bundle)['parser_offers']
        for mode in ('newer_observation','newer_hold'):
            existing = deepcopy(incoming)
            if mode=='newer_observation':
                existing[0][22] = '2026-12-15T08:30:00Z'
            else:
                existing[0][22] = '2026-12-15T07:00:00Z'
                details = json.loads(existing[0][20])
                details['_lifecycle'] = {'version':1,'state':'withheld','source_id':'gorod_public',
                    'reason':'not_in_complete_inventory','checked_at':'2026-12-15T08:30:00Z'}
                existing[0][20] = json.dumps(details)
            with self.subTest(mode=mode):
                changes = reconcile_rows(bundle,[SCHEMAS['parser_offers'],*existing],incoming)
                self.assertEqual(changes,incoming[1:])

    def test_complete_inventory_cannot_retire_a_row_newer_than_its_catalogue(self):
        bundle = self.bundle()
        incoming = prepare(bundle)['parser_offers']
        evidence = coupon()
        evidence.update(native='coupon:19562',url=HOST+'/bonus-plus/coupons/19562')
        evidence['data']['id'] = 19562
        for observed,held in (('2026-12-15T08:00:30Z',False),('2026-12-15T07:00:00Z',True)):
            absent = prepare(live_bundle('gorod_public',[evidence],now=observed))['parser_offers'][0]
            changes = reconcile_rows(bundle,[SCHEMAS['parser_offers'],absent],incoming)
            with self.subTest(observed=observed):
                held_rows = [row for row in changes if row[0]==absent[0]]
                self.assertEqual(bool(held_rows),held)
                if held:
                    self.assertEqual(held_rows[0][22],observed)
                    lifecycle = json.loads(held_rows[0][20])['_lifecycle']
                    self.assertEqual(lifecycle['checked_at'],self.capture['responses'][0]['observed_at'])

    def test_runtime_accepts_verified_individual_capture_times(self):
        async def run(cfg):
            return await one(None,cfg,CHECKED,500)
        def checkpoint(results,meta):
            prepare(dict(schema_version=2,run_id='gorod-runtime',observed_at=CHECKED,
                         sources=[r for r,_ in results],records=[row for _,rows in results for row in rows]))
        with patch.dict('os.environ',{'MAC_GOROD_SNAPSHOT':str(self.path),'MAC_GOROD_EXPECT_BLOB':self.blob()}), \
                patch('collect_normalized.PublicSource',side_effect=AssertionError('unexpected network')):
            results = asyncio.run(collect_batch([CFG],run,lambda cfg:30,checkpoint,CHECKED))
        self.assertEqual(len(results[0][1]),4)
        self.assertEqual(results[0][0]['collection_state'],'finished')

    def test_publisher_validation_does_not_import_browser_sdk(self):
        path = Path(self.folder.name)/'normalized.json'
        path.write_text(json.dumps(self.bundle()))
        script = """
import json,sys
sys.path.insert(0,sys.argv[1])
sys.modules['playwright']=None
from sheets_normalized import prepare
with open(sys.argv[2]) as stream:
    rows=prepare(json.load(stream))
assert len(rows['parser_offers'])==4
"""
        result = subprocess.run([sys.executable,'-I','-c',script,str(LIB),str(path)],
                                capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)


if __name__=='__main__':
    unittest.main()
