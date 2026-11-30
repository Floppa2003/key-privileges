"""Exercise the literal source fixtures through the native parser-table reader."""
import copy
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from adapters import key_catalog
from catalogue_view import build_catalogue
from normalized import content_hash, validate_offer
from sheets_normalized import prepare, SCHEMAS
from source_lifecycle import reconcile_rows
from unified_inputs import HEADERS, inputs_from_tables
from unified_normalization import INPUT_TABS, normalize_inputs
from test_sync import FakeSheets

ROOT = Path(__file__).parents[2]
START = '2026-11-30T12:00:00+00:00'
DONE = '2026-11-30T12:04:00+00:00'
DAY = '2026-11-30'
ROSEWOOD = '66e274b9-5d6c-4f48-8966-5401c19b9d33'
FOUR_SEASONS = '58856bb8-ee34-4005-a6d1-b05f64fda45e'
OFFER = '01a2140a-a725-7632-b4ea-f3e9da934c40'
BASE = 'https://traveltg-bot.netlify.app'


def fixture(name):
    return json.loads((ROOT / 'key' / 'fixtures' / name).read_bytes())


def snapshot(*, partial=False, remove_tablet=False, remove_offer=False, scope_day=DAY,
             rosewood_receipt=None, rosewood_inactive=False):
    legacy = fixture('catalog-schema-v1.json')
    collection = fixture('hotel-collection-trimmed.json')
    collection.pop('offers')
    fixtures = ROOT / 'key' / 'fixtures'
    receipts = {FOUR_SEASONS:(fixtures/'four-seasons-bangkok-public-offers.json').read_bytes()}
    if not partial:
        receipts[ROSEWOOD] = rosewood_receipt or (fixtures/'rosewood-bangkok-public-offers.json').read_bytes()
        if remove_offer:  # Fault injection models a verified disappearance, not the captured receipt.
            receipts[ROSEWOOD] = json.dumps({'edition':collection['edition'],'offers':[]},separators=(',',':')).encode()
    offers = [offer for hid,receipt in receipts.items() if not (hid==ROSEWOOD and rosewood_inactive)
              for offer in json.loads(receipt)['offers']]
    if remove_tablet:
        rosewood = next(h for h in collection['hotels'] if h['id'] == ROSEWOOD)
        rosewood['programs'].pop()
    succeeded = sorted(receipts)
    fetched = START.replace(DAY,scope_day)
    collection.update(public_offers=offers, coverage={
        'private_content_collected': False,
        'hotel_index': dict(complete=True, cities=1, destinations=2, hotels=4,
            hotels_without_programmes=1, programme_links=8-int(remove_tablet),
            programme_links_with_terms=7, programme_links_without_terms=1-int(remove_tablet),
            unique_hotel_programmes=6-int(remove_tablet), duplicate_programme_links=2),
        'public_offers': dict(scope='public-property', as_of_date=scope_day, complete=not partial,
            planned=2, succeeded=len(succeeded), failed=int(partial), not_attempted=0,
            succeeded_ids=succeeded, failed_properties=[{'id': ROSEWOOD, 'cause': 'http_403'}] if partial else [],
            not_attempted_properties=[], active_offer_count=len(offers), receipt_budget_bytes=20_000_000,
            receipt_bytes_charged=sum(map(len,receipts.values()))),
        }, provenance=dict(fetched_at=fetched, catalog_sha256=hashlib.sha256(
            (ROOT / 'key' / 'fixtures' / 'hotel-collection-trimmed.json').read_bytes()).hexdigest(),
            public_offer_receipt_sha256={hid:hashlib.sha256(receipt).hexdigest() for hid,receipt in receipts.items()}))
    legacy.update(schema_version=2, fetched_at=fetched, completed_at=DONE.replace(DAY,scope_day), remote_ok=True,
        hotel_collection=collection)
    legacy['source_urls'].update(hotel_collection=BASE+'/assets/collection/catalog.json',
        hotel_detail_prefix=BASE+'/partners?hotel=', hotel_offer_endpoint=BASE+'/.netlify/functions/hotel-collection-offers',
        hotel_offer_detail_prefix=BASE+'/partners?offer=')
    return legacy


def records_for(data):
    return key_catalog(data, data['completed_at'])


def bundle(data, run='test:1'):
    from key_hotels import report_snapshot
    records = records_for(data)
    report = dict(source_id='key', name='KEY', root=BASE+'/', observed_at=data['fetched_at'], region=None,
        errors=[])
    report_snapshot(data, records, report)
    report.update(discovered=len(records), normalized=len(records), failed=len(report['errors']),
                  status='partial' if report['errors'] else 'ok')
    return dict(schema_version=2, run_id=run, observed_at=data['fetched_at'], sources=[report], records=records)


def project(rows, *, as_of=DAY):
    tables = {name: [[] for _ in range(INPUT_TABS[name][0]-1)] + [[{'value': v} for v in header]]
              for name, header in HEADERS.items()}
    tables['parser_offers'].extend([{'value': v} for v in row] for row in rows)
    inputs, _ = inputs_from_tables(tables)
    normalized = normalize_inputs(inputs, as_of=as_of)
    return normalized, {r[13]:r for r in build_catalogue(normalized['records'], as_of=as_of)['rows']}


class KeyHotelPipeline(unittest.TestCase):
    def test_exact_programmes_city_and_unknown_terms_survive_stored_row(self):
        data = snapshot()
        records = records_for(data)
        rosewood = [r for r in records if r['partner_name']=='Rosewood Bangkok' and r['record_kind']!='campaign']
        self.assertEqual(len(rosewood), 3)
        _, rows = project(prepare(bundle(data))['parser_offers'])
        programmes = {r['details']['key_hotel']['programme']: r for r in rosewood}
        self.assertEqual(set(programmes), {'Rosewood Elite', 'Virtuoso', 'Tablet Plus'})
        for programme, r in programmes.items():
            row = rows[r['id']]
            self.assertEqual(row[:2], ['Rosewood Bangkok','KEY'])
            self.assertTrue(row[5].startswith(f'Город: Бангкок (Bangkok)\nБренд: Rosewood\nОтельная программа: {programme}'))
            self.assertEqual(row[9], BASE+'/partners?hotel='+ROSEWOOD)
            self.assertEqual(row[3:5], ['', ''])
            self.assertEqual(row[6], '')
        elite = programmes['Rosewood Elite']; virtuoso = programmes['Virtuoso']; tablet = programmes['Tablet Plus']
        terms = data['hotel_collection']['benefits']
        self.assertEqual(rows[elite['id']][2], '\n'.join(terms['e3d016fa86184870']))
        self.assertEqual(rows[virtuoso['id']][2], '\n'.join(terms['41e61ab07f5b922a']))
        self.assertEqual(rows[tablet['id']][2], 'Условия программы не опубликованы')
        directory = next(r for r in records if r['partner_name']=='Aman Le Melezin')
        self.assertEqual(directory['record_kind'], 'source_observation')
        self.assertIn('Программы не указаны', rows[directory['id']][2])
        marriott = [r for r in records if r['partner_name']=='Algarve Marriott Salgados Golf Resort & Spa']
        self.assertEqual(len(marriott), 1)

    def test_shared_property_catalogue_does_not_merge_programmes_or_claim_rates(self):
        data = snapshot()
        prepared = prepare(bundle(data))['parser_offers']
        normalized, reader = project(prepared)
        group = [n for n in normalized['records'] if n['partner']['name']=='Four Seasons Hotel Bangkok at Chao Phraya River'
                 and n['raw']['details']['key_hotel']['scope']=='programme']
        self.assertEqual(len(group), 2)
        for n in group:
            self.assertIn(n['id'], reader)
            self.assertEqual(n['relationships'], [])
            self.assertIsNone(n['eligibility_verified'])
            self.assertEqual([n[k] for k in ('benefits','conditions','costs','codes')], [[],[],[],[]])
            self.assertIsNone(n['validity']['until'])
            terms = data['hotel_collection']['benefits'][n['raw']['details']['key_hotel']['benefits_ref']]
            self.assertEqual(reader[n['id']][2], '\n'.join(terms))
        self.assertNotEqual(reader[group[0]['id']][2], reader[group[1]['id']][2])

    def test_literal_offer_book_and_stay_scopes_are_separate(self):
        data = snapshot()
        # Substitute the literal Peninsula public offer and property from the exact source fixtures.
        peninsula = fixture('hotel-collection-offer-budget-trimmed.json')
        h = next(h for h in peninsula['hotels'] if h['name']=='The Peninsula Paris')
        receipt_raw = (ROOT/'key'/'fixtures'/'peninsula-paris-public-offers.json').read_bytes()
        receipt = json.loads(receipt_raw)
        outlet = data['hotel_collection']
        outlet['hotels'].append(h)
        outlet['destinations'].extend(c for c in peninsula['destinations'] if c['key']==h['city'])
        outlet['cities'].extend(c for c in peninsula['cities'] if c['key']==h['city'])
        outlet['benefits'][h['programs'][0]['benefits']] = peninsula['benefits'][h['programs'][0]['benefits']]
        outlet['offerWindows'][h['id']] = peninsula['offerWindows'][h['id']]
        outlet['public_offers'].extend(receipt['offers'])
        index = outlet['coverage']['hotel_index']
        index.update(cities=len(outlet['cities']), destinations=len(outlet['destinations']), hotels=5,
            programme_links=10, programme_links_with_terms=8, programme_links_without_terms=2, unique_hotel_programmes=8)
        coverage = outlet['coverage']['public_offers']
        coverage.update(planned=3, succeeded=3, active_offer_count=5)
        coverage['succeeded_ids'].append(h['id']); coverage['succeeded_ids'].sort()
        coverage['receipt_bytes_charged'] += len(receipt_raw)
        outlet['provenance']['public_offer_receipt_sha256'][h['id']] = hashlib.sha256(receipt_raw).hexdigest()
        records = bundle(data)
        normalized, reader = project(prepare(records)['parser_offers'])
        campaigns = [r for r in records['records'] if r['details'].get('key_hotel', {}).get('scope')=='public_offer']
        self.assertEqual(len(campaigns), 5)
        rosewood = next(r for r in campaigns if r['partner_name']=='Rosewood Bangkok')
        row = reader[rosewood['id']]
        self.assertEqual(row[2], 'Третья ночь в подарок')
        self.assertEqual(row[9], BASE+'/partners?offer='+OFFER)
        self.assertIn('Минимум 3 ночи. Только для новых бронирований. Не суммируется с другими предложениями.', row[5])
        fourth_night = next(r for r in campaigns if r['title']=='Четвёртая ночь в подарок')
        self.assertEqual(fourth_night['valid_from'], '2026-11-19')
        self.assertIn('Проживание: 2025-01-01 — 2027-12-31', reader[fourth_night['id']][5])
        for r in campaigns:
            self.assertEqual(r['rates'], [])
            self.assertEqual(r['promo_codes'], [])
        result = {n['id']:n for n in normalized['records']}
        self.assertEqual(result[rosewood['id']]['codes'], [])

    def test_exact_shared_terms_and_public_blackout_remain_independent(self):
        data = snapshot()
        extra = fixture('hotel-collection-reader-trimmed.json')
        collection = data['hotel_collection']
        for field in ('hotels','cities','destinations'):
            collection[field].extend(extra[field])
        for field in ('benefits','offerWindows'):
            collection[field].update(extra[field])
        receipt = (ROOT/'key'/'fixtures'/'hotel-luc-public-offers.json').read_bytes()
        offer, = json.loads(receipt)['offers']
        collection['public_offers'].append(offer)
        index = collection['coverage']['hotel_index']
        index.update(cities=len(collection['cities']), destinations=len(collection['destinations']), hotels=6,
            programme_links=12, programme_links_with_terms=11, unique_hotel_programmes=10)
        coverage = collection['coverage']['public_offers']
        coverage.update(planned=3, succeeded=3, active_offer_count=4)
        coverage['succeeded_ids'].append(offer['hotel']); coverage['succeeded_ids'].sort()
        coverage['receipt_bytes_charged'] += len(receipt)
        collection['provenance']['public_offer_receipt_sha256'][offer['hotel']] = hashlib.sha256(receipt).hexdigest()
        prepared = prepare(bundle(data))['parser_offers']
        _, reader = project(prepared, as_of='2026-12-30')
        lucknam = [r for r in reader.values() if r[0]=='Lucknam Park, Emblems Collection'
                   and 'Отельная программа: Accor' in r[5]]
        self.assertEqual(len(lucknam),2)
        self.assertEqual(lucknam[0][2],lucknam[1][2])
        self.assertTrue(any('Отельная программа: Accor HERA' in r[5].split('\n') for r in lucknam))
        self.assertTrue(any('Отельная программа: Accor' in r[5].split('\n') for r in lucknam))
        promo = next(r for r in reader.values() if r[9] == BASE+'/partners?offer='+offer['id'])
        self.assertEqual(promo[2],'Скидка 20%')
        self.assertIn('Исключения для проживания: 2026-12-30 — 2026-12-31',promo[5])
        self.assertNotIn(promo[13],project(prepared, as_of='2027-01-01')[1])

    def test_legacy_ids_survive_and_malformed_joins_are_fatal(self):
        data = snapshot()
        legacy = fixture('catalog-schema-v1.json')
        before = {r['id'] for r in key_catalog(legacy, DONE)}
        self.assertEqual(len(before), 28)
        self.assertEqual({r['id'] for r in records_for(data) if 'key_hotel' not in r['details']}, before)
        for field in ('city','benefit','programme_count','receipt_edition'):
            altered = copy.deepcopy(data)
            collection = altered['hotel_collection']
            if field == 'city': collection['hotels'][-1]['city'] = 'mismatched-city'
            if field == 'benefit': collection['benefits'].pop('41e61ab07f5b922a')
            if field == 'programme_count': collection['coverage']['hotel_index']['unique_hotel_programmes'] -= 1
            if field == 'receipt_edition': collection['coverage']['public_offers']['succeeded_ids'].pop()
            with self.subTest(field=field), self.assertRaises(ValueError):
                records_for(altered)

    def test_tampered_stored_identity_or_terms_fail_closed(self):
        data = snapshot()
        active = bundle(data)
        original = next(r for r in active['records'] if r['partner_name']=='Rosewood Bangkok')
        tampered = copy.deepcopy(original)
        tampered['benefit_text'] = data['hotel_collection']['benefits']['41e61ab07f5b922a'][0]
        tampered['content_sha256'] = content_hash(tampered)
        with self.assertRaises(ValueError):
            validate_offer(tampered)
        rows = prepare(active)['parser_offers']
        row = next(r for r in rows if r[0]==original['id'])
        row[7] = tampered['benefit_text']
        with self.assertRaises(ValueError):
            project(rows)

    def test_native_key_route_or_locator_requires_the_stored_and_normalized_binding(self):
        data=bundle(snapshot())
        original=next(r for r in data['records'] if r['title']=='Rosewood Bangkok — Virtuoso')
        stored=next(r for r in prepare(data)['parser_offers'] if r[0]==original['id'])
        for keep in ('route','locator'):
            normalized=copy.deepcopy(original)
            details=json.loads(stored[20]); saved=stored.copy()
            for d in (details,normalized['details']):
                d.pop('key_hotel'); d.pop('_source')
            saved[20]=json.dumps(details)
            if keep=='route':
                saved[19]=normalized['locator']='generic'
            else:
                saved[16]=saved[17]=normalized['benefit_url']=normalized['source_url']=BASE+'/lib/data.js'
            # Re-hash a mismapped normalized record without its original native marker.
            normalized['native_id']='generic'; normalized['id']=hashlib.sha256(b'key\ngeneric').hexdigest()
            normalized['content_sha256']=content_hash(normalized)
            with self.subTest(keep=keep), self.assertRaisesRegex(ValueError,'missing binding'):
                validate_offer(normalized)
            with self.subTest(keep=keep), self.assertRaisesRegex(ValueError,'missing binding'):
                project([saved])

    def test_complete_static_inventory_and_partial_offer_run_have_independent_holds(self):
        active = bundle(snapshot())
        first = prepare(active)['parser_offers']
        tablet = next(r for r in first if 'Tablet Plus' in r[3] and r[2]=='Rosewood Bangkok')
        rosewood_offer = next(r for r in first if r[17].endswith(OFFER))
        existing = [HEADERS['parser_offers']] + [r+['keep manual note'] for r in first]
        partial = bundle(snapshot(partial=True, remove_tablet=True), 'test:2')
        upserts = {r[0]:r for r in reconcile_rows(partial, existing, prepare(partial)['parser_offers'])}
        self.assertNotIn(rosewood_offer[0], upserts)
        held = upserts[tablet[0]]
        self.assertEqual(held[:20], tablet[:20]); self.assertEqual(held[21:], tablet[21:])
        _, reader = project([held+['keep manual note'], rosewood_offer])
        self.assertNotIn(tablet[0], reader)
        self.assertIn(rosewood_offer[0], reader)
        complete = bundle(snapshot(remove_tablet=True, remove_offer=True), 'test:3')
        upserts = {r[0]:r for r in reconcile_rows(complete, existing, prepare(complete)['parser_offers'])}
        _, reader = project([upserts[tablet[0]], upserts[rosewood_offer[0]]])
        self.assertEqual(reader, {})
        reopened = {r[0]:r for r in reconcile_rows(active, [existing[0], held+['keep manual note']], first)}
        self.assertEqual(reopened[tablet[0]], tablet)

        prior = snapshot()
        prior['completed_at'] = '2026-11-30T12:03:00+00:00'
        old = bundle(prior, 'old:1')
        stale = reconcile_rows(old, [existing[0], held+['keep manual note']], prepare(old)['parser_offers'])
        self.assertNotIn(tablet[0],{r[0] for r in stale})

    def test_complete_booking_blackout_does_not_hold_offer_through_partial_reopening(self):
        blackout_day='2026-12-01'; reopened_day='2026-12-02'
        receipt=fixture('rosewood-bangkok-public-offers.json')
        receipt['offers'][0]['bookBlackouts']=[[blackout_day,blackout_day]]  # Availability fault injection only.
        raw=json.dumps(receipt,ensure_ascii=False,separators=(',',':')).encode()
        prior=prepare(bundle(snapshot(rosewood_receipt=raw)))['parser_offers']
        rosewood=next(r for r in prior if r[17].endswith(OFFER))
        header=HEADERS['parser_offers']
        blackout=bundle(snapshot(scope_day=blackout_day,rosewood_receipt=raw,rosewood_inactive=True),'blackout:1')
        changes={r[0]:r for r in reconcile_rows(blackout,[header]+prior,prepare(blackout)['parser_offers'])}
        retained=changes.get(rosewood[0],rosewood)
        self.assertNotIn(rosewood[0],project([retained],as_of=blackout_day)[1])
        self.assertEqual(retained,rosewood)
        partial=bundle(snapshot(partial=True,scope_day=reopened_day),'partial:1')
        changes={r[0]:r for r in reconcile_rows(partial,[header,retained],prepare(partial)['parser_offers'])}
        self.assertNotIn(rosewood[0],changes)
        self.assertIn(rosewood[0],project([retained],as_of=reopened_day)[1])

    def test_parser_grows_without_resetting_basic_filter_or_manual_note(self):
        from sheets_normalized import NormalizedSheets
        row = prepare(bundle(snapshot()))['parser_offers'][0]
        header = SCHEMAS['parser_offers'] + ['Ручной комментарий']
        filt = {'range': {'sheetId': 30, 'startRowIndex': 0, 'endRowIndex': 2,
                          'startColumnIndex': 0, 'endColumnIndex': 26},
                'filterSpecs': [{'columnIndex': 1, 'filterCriteria': {'hiddenValues': ['KEY']}}]}
        memory = FakeSheets()
        memory.tabs['parser_offers'] = {'properties': {'title':'parser_offers', 'sheetId':30,
            'gridProperties':{'rowCount':2,'columnCount':26}}, 'values':[header, row+['manual note']]}
        posts = []
        def request(method, suffix='', **kwargs):
            if method == 'GET' and not suffix and 'basicFilter' in kwargs.get('params', {}).get('fields',''):
                return {'sheets':[{'properties':memory.tabs['parser_offers']['properties'], 'basicFilter':copy.deepcopy(filt)}]}
            if method == 'POST':
                posts.extend(kwargs['json']['requests'])
                for req in kwargs['json']['requests']:
                    if 'setBasicFilter' in req:
                        updated = req['setBasicFilter']['filter']
                        filt.clear(); filt.update(copy.deepcopy(updated))
            return memory.request(method, suffix, **kwargs)
        client = NormalizedSheets('fixture', 'token'); client.request = request
        other = row.copy(); other[0] = 'new-position'
        self.assertEqual(client.upsert('parser_offers', [row, other]), 1)
        self.assertEqual(memory.tabs['parser_offers']['values'][1][-1], 'manual note')
        self.assertEqual(filt['filterSpecs'][0]['filterCriteria']['hiddenValues'], ['KEY'])
        self.assertEqual(filt['range']['endRowIndex'], 3)
        self.assertEqual(len([r for r in posts if 'appendDimension' in r]), 1)

    def test_managed_row_history_is_counted_before_any_write(self):
        from sheets_normalized import CoverageSheets, NormalizedSheets, key_preflight
        from unified_publish import publish_all
        from test_unified_live import FakeUnified

        data=bundle(snapshot())
        memory=FakeSheets()
        existing=prepare(data)['parser_offers'][0]
        memory.tabs['parser_offers']={'properties':{'title':'parser_offers','sheetId':30,
            'gridProperties':{'rowCount':30_000,'columnCount':26}},
            'values':[HEADERS['parser_offers']]+[[]]*29_998+[existing+['keep']]}
        def no_writes(method, suffix='', **kwargs):
            self.assertEqual(method,'GET')
            return memory.request(method,suffix,**kwargs)
        offers=NormalizedSheets('fixture','token'); offers.request=no_writes
        coverage=CoverageSheets('fixture','token'); coverage.request=no_writes
        with self.assertRaisesRegex(ValueError,'row bound'):
            key_preflight(offers,coverage,data,prepare(data))

        derived=FakeUnified()
        from unified_views import SCHEMAS as VIEWS
        history=['retained-legacy-id']+['']*(len(VIEWS['normalized_records'])-1)
        derived.tabs['normalized_records']={'properties':{'title':'normalized_records','sheetId':77,
            'gridProperties':{'rowCount':30_000,'columnCount':29}},
            'values':[VIEWS['normalized_records']]+[[]]*29_998+[history]}
        with self.assertRaisesRegex(ValueError,'row bound'):
            publish_all(as_of=DAY,client=derived)
        self.assertTrue(all(method=='GET' for method,_ in derived.calls))

    def test_non_key_records_keep_previous_bundle_boundary(self):
        from test_normalized_sync import bundle as s7_bundle
        other=s7_bundle()['records'][0]
        mixed=bundle(snapshot())
        mixed['records'].extend([other]*3001)
        with self.assertRaisesRegex(ValueError,'source record bounds'):
            prepare(mixed)

    def test_failed_final_reader_readback_restores_publishing_guard(self):
        from unified_publish import publish_all
        from test_unified_live import FakeUnified
        derived=FakeUnified()
        derived.tabs['yandex_discounts_complete_all']['values'].pop()
        current=prepare(bundle(snapshot()))['parser_offers']
        derived.tabs['parser_offers']['properties']['gridProperties']['rowCount']=len(current)+1
        derived.tabs['parser_offers']['values'].extend(current)
        with patch('unified_publish.verify_catalogue',side_effect=ValueError('native formula failed')):
            with self.assertRaisesRegex(ValueError,'native formula failed'):
                publish_all(as_of=DAY,client=derived)
        manifest=next(r for r in derived.tabs['normalization_audit']['values'] if r[0]=='manifest')
        self.assertEqual(manifest[4],'publishing')

    def test_successful_final_response_with_incomplete_metadata_restores_guard(self):
        from unified_publish import publish_all
        from test_unified_live import FakeUnified

        def drop_tab(meta):
            meta.pop('normalized_records')

        def drop_row_count(meta):
            meta['normalized_records']['gridProperties'].pop('rowCount')

        class IncompleteFinalMetadata(FakeUnified):
            def __init__(self, corrupt):
                super().__init__()
                self.corrupt_metadata=corrupt

            def metadata(self):
                meta=copy.deepcopy(super().metadata())
                audit=self.tabs.get('normalization_audit',{}).get('values',[])
                if self.corrupt_metadata and any(row and row[0]=='manifest' and row[4]=='verified' for row in audit):
                    self.corrupt_metadata(meta)
                    self.corrupt_metadata=None
                return meta

        rows=prepare(bundle(snapshot()))['parser_offers']
        for corrupt in (drop_tab,drop_row_count):
            with self.subTest(corrupt=corrupt.__name__):
                client=IncompleteFinalMetadata(corrupt)
                client.tabs['yandex_discounts_complete_all']['values'].pop()
                client.tabs['parser_offers']['properties']['gridProperties']['rowCount']=len(rows)+1
                client.tabs['parser_offers']['values'].extend(rows)
                with self.assertRaisesRegex(ValueError,'[Mm]etadata'):
                    publish_all(as_of=DAY,client=client)
                manifest=next(r for r in client.tabs['normalization_audit']['values'] if r[0]=='manifest')
                self.assertEqual(manifest[4],'publishing')

    def test_parser_read_batches_keep_absolute_rows_and_unmapped_columns(self):
        from unified_inputs import read_tables
        from test_unified_live import FakeUnified
        import re
        memory=FakeUnified(); parser=memory.tabs['parser_offers']
        parser['properties']['gridProperties'].update(rowCount=5001,columnCount=27)
        saved = next(r for r in prepare(bundle(snapshot()))['parser_offers'] if r[2]=='Rosewood Bangkok')
        parser['values'].extend([[]]*4999+[saved+['manual note','unexpected extra cell']])
        original=memory.request; ranges=[]
        def paged(method,suffix='',**kwargs):
            a1=kwargs.get('params',{}).get('ranges','')
            if a1.startswith("'parser_offers'!"):
                ranges.append(a1)
                start,end=map(int,re.search(r'A(\d+):AA(\d+)$',a1).groups())
                rows=parser['values'][start-1:end]
                return {'sheets':[{'properties':{'title':'parser_offers'},'data':[
                    {'startRow':start-1,'rowData':[{'values':[{'userEnteredValue':{'stringValue':v}} for v in row]} for row in rows]}]}]}
            return original(method,suffix,**kwargs)
        memory.request=paged
        tables = read_tables(memory)
        self.assertEqual(ranges,["'parser_offers'!A1:AA2500","'parser_offers'!A2501:AA5000","'parser_offers'!A5001:AA5001"])
        with self.assertRaisesRegex(ValueError,'Unmapped'):
            inputs_from_tables(tables)
        tables['parser_offers'][-1].pop()
        inputs,_=inputs_from_tables(tables)
        record=next(r for r in inputs if r['id']==saved[0])
        self.assertEqual(record['source_row'],5001)
        self.assertEqual(record['original']['fields']['Ручной комментарий']['value'],'manual note')


class KeyCollectorTiming(unittest.IsolatedAsyncioTestCase):
    async def test_completion_timestamp_controls_freshness_after_long_collection(self):
        from collect_normalized import collect_key
        data = snapshot(partial=True)
        async def replay(output):
            status={k:data[k] for k in ('schema_version','content_sha256','completed_at','fetched_at')}
            for name, value in (('catalog',data),('status',status)):
                Path(output,name+'.json').write_text(json.dumps(value),encoding='utf-8')
        report={'observed_at':START,'source_id':'key','errors':[]}
        asyncio.get_running_loop().slow_callback_duration=1.0
        with patch('collect_normalized.key_refresh',replay), patch('collect_normalized.datetime') as clock:
            clock.now.return_value=datetime.fromisoformat(DONE)
            records=await collect_key(report)
        self.assertTrue(records)
        self.assertEqual({r['observed_at'] for r in records},{DONE})
        self.assertEqual(report['observed_at'],START)
        self.assertEqual(report['errors'][0]['reason'],'key_hotel_public_offers_partial')

    async def test_node_child_is_killed_and_reaped_at_timeout(self):
        from collect_normalized import key_refresh
        proc = await asyncio.create_subprocess_exec(sys.executable,'-c','import time; time.sleep(30)')
        with patch('collect_normalized.asyncio.create_subprocess_exec',return_value=proc), \
             patch('collect_normalized.KEY_NODE_TIMEOUT',0.01):
            with self.assertRaises(asyncio.TimeoutError):
                await key_refresh('unused-output-directory')
        self.assertIsNotNone(proc.returncode)
