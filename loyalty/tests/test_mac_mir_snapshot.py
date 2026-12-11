"""Real catalogue IDs and two Mac observations, with simulated interruption."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

LIB = Path(__file__).parents[1]
sys.path.insert(0,str(LIB))

from collect_normalized import one
from collection_runtime import collect_batch
from mac_mir_snapshot import read_snapshot
from mir_listing_sheet import snapshot_sheet
from normalized import content_hash
from sheets_normalized import prepare, SCHEMAS
from source_lifecycle import health_summary, reconcile_rows

FIXTURE = Path(__file__).parent/'fixtures/reconciled/mir_mac_partial_20261203.json'
CHECKED = '2026-12-03T13:00:00+00:00'
CFG = {'id':'mir','name':'Привет! / Мир / СБП','mode':'mir','url':'https://vamprivet.ru/promo/'}


class MirMacSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'mir.json'
        self.capture = json.loads(FIXTURE.read_text())
        # The fixture preserves a collecting checkpoint and two real details.
        # Finalize that prefix only for an interrupted-run regression.
        self.capture['status'] = 'partial'
        self.capture['completed_at'] = max(item['observed_at'] for item in self.capture['details'])
        self.write()

    def write(self):
        self.path.write_text(json.dumps(self.capture,ensure_ascii=False))

    def bundle(self):
        env = {'MAC_MIR_SNAPSHOT':str(self.path),'MAC_MIR_EXPECT_BLOB':''}
        with patch.dict('os.environ',env):
            report,records = asyncio.run(one(None,CFG,CHECKED,500))
        return {'schema_version':2,'run_id':'mir-mac-test','observed_at':CHECKED,
                'sources':[report],'records':records}

    def test_unfinished_capture_is_rejected(self):
        self.path.write_bytes(FIXTURE.read_bytes())
        with self.assertRaisesRegex(ValueError,'unfinished'):
            read_snapshot(self.path,CHECKED,500)

    def test_actual_individual_times_and_complete_clauses_reach_sheet(self):
        bundle = self.bundle()
        records = bundle['records']
        self.assertEqual(len(records),2)
        self.assertEqual([r['observed_at'] for r in records],
                         [d['observed_at'] for d in self.capture['details']])
        self.assertNotEqual(records[0]['observed_at'],records[1]['observed_at'])
        self.assertIn('Промокод является уникальным и применяется один раз.',records[0]['conditions_text'])
        self.assertTrue(records[0]['details']['rules_urls'])
        cells = prepare(bundle)
        self.assertEqual([r[22] for r in cells['parser_offers']],[r['observed_at'] for r in records])
        self.assertEqual(cells['parser_coverage'][0][12],self.capture['completed_at'])
        self.assertTrue(all([x['region_key'] for x in r['details']['catalog_listings']]==['msk'] for r in records))
        coverage = json.loads(bundle['sources'][0]['coverage'])
        self.assertEqual(coverage['regional_details_expected'],554)
        self.assertEqual(coverage['unique_discovered'],285)
        self.assertEqual(coverage['regional_details_validated'],2)
        health = health_summary(bundle)[0]
        self.assertEqual(health['status'],'partial')
        self.assertTrue(health['blocking'])
        self.assertFalse(health['healthy'])

    def test_url_owned_detail_survives_unknown_listing_xml_ids(self):
        first = self.capture['details'][0]
        path = first['data']['content']['promoDetail']['promo']['promoAction']['url']
        for scope in self.capture['scopes']:
            for item in scope['items']:
                if item['url']==path:
                    item['xml_id'] = None
        self.write()
        self.assertEqual(len(self.bundle()['records']),2)

    def test_wrong_native_identity_or_region_does_not_replace_another_detail(self):
        original = deepcopy(self.capture)
        for corruption in ('native','region','future'):
            self.capture = deepcopy(original)
            detail = self.capture['details'][0]
            if corruption=='native':
                detail['data']['content']['promoDetail']['promo']['promoAction']['xml_id']='wrong-native-id'
            elif corruption=='region':
                detail['ui_region']='Санкт-Петербург и ЛО'
            else:
                detail['observed_at']='2026-12-03T13:01:00Z'
            self.write()
            with self.subTest(corruption=corruption):
                result = self.bundle()
                self.assertEqual(len(result['records']),1)
                self.assertEqual(result['records'][0]['source_url'],original['details'][1]['source_url'])
                self.assertTrue(health_summary(result)[0]['blocking'])

    def test_forged_common_time_or_record_binding_is_rejected(self):
        original = self.bundle()
        for corruption in ('timestamp','binding','receipt'):
            bundle = deepcopy(original)
            record = bundle['records'][0]
            if corruption=='timestamp':
                record['observed_at']=self.capture['completed_at']
            elif corruption=='binding':
                bundle['sources'][0]['mac_mir_snapshot']['records'].pop(record['id'])
            else:
                record['details']['mac_mir_observation']['receipts'][0]['region_key']='spb'
                record['content_sha256']=content_hash(record)
            with self.subTest(corruption=corruption),self.assertRaises(ValueError):
                prepare(bundle)

    def test_blob_and_same_day_are_enforced(self):
        raw = self.path.read_bytes()
        blob = hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
        self.assertEqual(len(read_snapshot(self.path,CHECKED,500,blob)[0]),2)
        with self.assertRaisesRegex(ValueError,'blob_mismatch'):
            read_snapshot(self.path,CHECKED,500,'0'*40)
        with self.assertRaisesRegex(ValueError,'outside_current_day'):
            read_snapshot(self.path,'2026-12-04T13:00:00Z',500)

    def test_observed_native_alias_requires_catalog_id_and_browser_receipt(self):
        alias=json.loads((FIXTURE.parent/'mir_native_alias_20261203.json').read_text())
        self.capture['details'].append(alias)
        self.capture['completed_at']=alias['observed_at']
        self.write()
        bundle=self.bundle()
        row=next(r for r in bundle['records'] if r['native_id']=='6d48c32e-76ca-44ee-819c-fb16c20a31ec')
        self.assertEqual(row['source_url'],alias['canonical_url'])
        receipt=row['details']['mac_mir_observation']['receipts'][0]
        self.assertEqual(receipt['source_url'],alias['source_url'])
        self.assertEqual(receipt['browser_url'],alias['browser_url'])
        prepare(bundle)
        original=deepcopy(self.capture)
        for corruption in ('missing_browser','foreign_browser','unknown_catalog_id'):
            self.capture=deepcopy(original)
            detail=self.capture['details'][-1]
            if corruption=='missing_browser':
                detail.pop('browser_url')
            elif corruption=='foreign_browser':
                detail['browser_url']='https://example.invalid/promo/raznoe/samoe-to-dlya-avto-5/'
            else:
                for scope in self.capture['scopes']:
                    for item in scope['items']:
                        if 'https://vamprivet.ru'+item['url']==detail['source_url']:
                            item['xml_id']=None
            self.write()
            with self.subTest(corruption=corruption):
                result=self.bundle()
                self.assertEqual(len(result['records']),2)
                self.assertTrue(health_summary(result)[0]['blocking'])

    def test_runtime_accepts_verified_different_record_timestamps(self):
        async def run(cfg):
            return await one(None,cfg,CHECKED,500)
        def checkpoint(results,meta):
            bundle = {'schema_version':2,'run_id':'mir-runtime','observed_at':CHECKED,
                      'sources':[report for report,_ in results],
                      'records':[row for _,rows in results for row in rows]}
            prepare(bundle)
        with patch.dict('os.environ',{'MAC_MIR_SNAPSHOT':str(self.path),'MAC_MIR_EXPECT_BLOB':''}):
            result = asyncio.run(collect_batch([CFG],run,lambda cfg:30,checkpoint,CHECKED))
        self.assertEqual(len(result[0][1]),2)
        self.assertEqual(result[0][0]['collection_state'],'finished')

    def test_old_mac_snapshot_does_not_overwrite_newer_mir_row(self):
        bundle = self.bundle()
        rows = prepare(bundle)['parser_offers']
        newer = deepcopy(rows)
        newer[0][22] = CHECKED
        result = reconcile_rows(bundle,[SCHEMAS['parser_offers'],*newer],rows)
        self.assertEqual(result,[rows[1]])

    def complete_alias_bundle(self):
        # Two observed URL forms of the same real public offer. The scoped
        # fixture models separate Mir/SBP memberships to exercise alias merging.
        alias = json.loads((FIXTURE.parent/'mir_native_alias_20261203.json').read_text())
        canonical = deepcopy(alias)
        canonical['source_url'] = canonical['browser_url'] = alias['canonical_url']
        self.capture['details'] = [alias, canonical]
        native = alias['data']['content']['promoDetail']['promo']['promoAction']['xml_id']
        for scope in self.capture['scopes']:
            url = alias['source_url'] if scope['payment'] == 'mir' else alias['canonical_url']
            item = {'url': url.removeprefix('https://vamprivet.ru'), 'xml_id': native}
            scope['items'] = [item] if scope['region'] == 'Москва и МО' else []
            scope['total'] = len(scope['items'])
            scope['pages'] = 1
        self.capture.update(status='complete', errors=[], completed_at=alias['observed_at'])
        self.write()
        return self.bundle()

    def test_alias_receipts_keep_their_individual_payment_profiles(self):
        bundle = self.complete_alias_bundle()
        receipts = bundle['records'][0]['details']['mac_mir_observation']['receipts']
        self.assertEqual([r.get('payment_types') for r in receipts], [['mir'], ['sbp']])
        rows = snapshot_sheet(bundle)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[6][3:7], ['✓', '', '✓', ''])
        self.assertIn('«Мир» · Москва и МО — 1,', rows[3][0])
        self.assertIn('СБП · Москва и МО — 1,', rows[3][0])

    def test_changed_payment_membership_is_rejected_after_record_rehash(self):
        bundle = self.bundle()
        record = bundle['records'][0]
        record['details']['catalog_listings'][0]['payment_types'] = ['mir']
        record['content_sha256'] = content_hash(record)
        with self.assertRaises(ValueError):
            prepare(bundle)

    def test_legacy_multi_alias_multi_payment_membership_requires_source_proof(self):
        from mac_mir_snapshot import digest
        bundle = self.complete_alias_bundle()
        record = bundle['records'][0]
        metadata = bundle['sources'][0]['mac_mir_snapshot']
        for receipt in record['details']['mac_mir_observation']['receipts']:
            receipt.pop('payment_types', None)
        metadata['records'][record['id']]['receipts'] = deepcopy(
            record['details']['mac_mir_observation']['receipts'])
        metadata['records_sha256'] = digest(metadata['records'])
        record['content_sha256'] = content_hash(record)
        with self.assertRaisesRegex(ValueError, 'alias.*profile'):
            snapshot_sheet(bundle)

    def test_publisher_validation_does_not_need_browser_dependencies(self):
        bundle = Path(self.folder.name)/'normalized.json'
        bundle.write_text(json.dumps(self.bundle()))
        script = """
import json,sys
sys.path.insert(0,sys.argv[1])
sys.modules['playwright']=None
from sheets_normalized import prepare
with open(sys.argv[2]) as stream:
    result=prepare(json.load(stream))
assert len(result['parser_offers'])==2
"""
        result = subprocess.run([sys.executable,'-I','-c',script,str(LIB),str(bundle)],
                                capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)


if __name__=='__main__':
    unittest.main()
