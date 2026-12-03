"""Use the stored, real Ural cards and rules to check Mac import invariants."""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

from bs4 import BeautifulSoup

LIB = Path(__file__).parents[1]
sys.path.insert(0, str(LIB))

from collect_normalized import one
from key_hotels import observation_time
from mac_ural_snapshot import read_snapshot, validate_time
from sheets_normalized import prepare, SCHEMAS
from source_lifecycle import reconcile_rows
from tier_sources import URAL_URL
from ural_ui import ROOT

FIX = Path(__file__).parent / 'fixtures' / 'reconciled'
SEEN = '2026-12-02T23:19:42.747Z'
CHECKED = '2026-12-03T03:00:00+00:00'


def stored_capture():
    original = json.loads((FIX / 'ural_expanded_coupons_20261203.json').read_text())
    partners = []
    for card in original['cards']:
        node = BeautifulSoup(card['html'], 'html.parser')
        detail = node.select_one('.uan-styled-text')
        preview = node.select_one('.margin-top--20px')
        partners.append({'id':card['id'].removeprefix('partner_'),
                         'name':node.select_one('.uk-accordion-title').get_text(' ',strip=True),
                         'category':card['category'],
                         'text':{'detail':detail.decode_contents(),
                                 'preview':preview.decode_contents() if preview else ''}})
    return {'schema_version':1,
            'partners':{'source_url':ROOT,'observed_at':SEEN,
                        'cards':[{'id':card['id'],'html':card['html']} for card in original['cards']],
                        'catalog':{'partners':partners,
                                   'category':[{'id':key,'name':key,'text':val}
                                               for key,val in original['category_notes'].items()]}},
            'rules':{'source_url':URAL_URL,'observed_at':SEEN,
                     'article_html':(FIX / 'ural_wings_rules_20261114.html').read_text()}}


class MacUralSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'capture.json'
        self.capture = stored_capture()
        self.write()

    def write(self):
        self.path.write_text(json.dumps(self.capture, ensure_ascii=False))

    def test_exact_native_ids_and_published_terms_survive(self):
        rows, evidence = read_snapshot(self.path,'ural',CHECKED,500)
        by_id = {r['native_id']:r for r in rows}
        self.assertEqual(len(rows),2)
        self.assertEqual(by_id['partner_3172']['promo_codes'],['крылья7','крылья10','крылья13'])
        self.assertIn('через агентство бонусы/скидки не предоставляются',by_id['partner_3172']['conditions_text'])
        self.assertEqual(evidence['mac_ural_observation']['observed_at'],SEEN)
        tiers,_ = read_snapshot(self.path,'ural_tiers',CHECKED,500)
        self.assertEqual(len(tiers),3)

    def test_stale_future_or_naive_observation_cannot_refresh_health(self):
        for value in ('2026-12-02T20:59:59Z','2026-12-03T03:00:01Z','2026-12-03T02:00:00'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                validate_time(value,CHECKED)
        self.assertEqual(validate_time(SEEN,CHECKED),SEEN)

    def test_missing_duplicated_or_foreign_cards_rejected(self):
        for mode in ('missing','duplicate','foreign'):
            capture = deepcopy(self.capture)
            if mode == 'missing':
                capture['partners']['cards'].pop()
            elif mode == 'duplicate':
                capture['partners']['cards'][1] = capture['partners']['cards'][0]
            else:
                capture['partners']['cards'][1]['id'] = 'partner_1'
            self.path.write_text(json.dumps(capture))
            with self.subTest(mode=mode),self.assertRaises(ValueError):
                read_snapshot(self.path,'ural',CHECKED,500)

    def test_exact_blob_binding(self):
        data = self.path.read_bytes()
        blob = hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
        rows, _ = read_snapshot(self.path,'ural',CHECKED,500,blob)
        self.assertTrue(rows)
        with self.assertRaisesRegex(ValueError,'blob_mismatch'):
            read_snapshot(self.path,'ural',CHECKED,500,'0'*40)

    def test_normal_entrypoint_and_sheet_keep_real_observation(self):
        cfg = {'id':'ural','name':'Крылья','url':ROOT,'mode':'ural'}
        report,records = asyncio.run(one(None,cfg,CHECKED,500,str(self.path)))
        self.assertEqual(report['status'],'ok')
        self.assertEqual(report['observed_at'],CHECKED)
        self.assertEqual(observation_time(report),SEEN)
        bundle = {'schema_version':2,'run_id':'mac-test','observed_at':CHECKED,
                  'sources':[report],'records':records}
        sheets = prepare(bundle)
        self.assertTrue(all(row[22] == SEEN for row in sheets['parser_offers']))
        self.assertEqual(sheets['parser_coverage'][0][12],SEEN)
        # A late repeated dispatch cannot replace a newer snapshot's text/time.
        existing = deepcopy(sheets['parser_offers'])
        existing[0][22] = CHECKED
        merged = reconcile_rows(bundle,[SCHEMAS['parser_offers'],*existing],sheets['parser_offers'])
        self.assertEqual(merged,[sheets['parser_offers'][1]])

    def test_required_invalid_snapshot_fails_without_cloud_fallback(self):
        cfg = {'id':'ural','name':'Крылья','url':ROOT,'mode':'ural'}
        report,records = asyncio.run(one(None,cfg,CHECKED,500,str(self.path),'0'*40))
        self.assertEqual(report['status'],'failed')
        self.assertEqual(records,[])

    def test_detail_limit_is_reported(self):
        cfg = {'id':'ural','name':'Крылья','url':ROOT,'mode':'ural'}
        report,records = asyncio.run(one(None,cfg,CHECKED,1,str(self.path)))
        self.assertEqual(len(records),1)
        self.assertEqual(report['discovered'],2)
        self.assertEqual(report['errors'][0]['reason'],'detail_limit_reached')

    def test_empty_json_detail_uses_own_card_and_category_terms(self):
        self.capture['partners']['catalog']['partners'][0]['text']['detail'] = ''
        self.write()
        rows,_ = read_snapshot(self.path,'ural',CHECKED,500)
        row = rows[0]
        self.assertEqual(row['details']['retrieval_method'],'same_native_id_HTML_fallback')
        self.assertEqual(row['promo_codes'],['крылья7','крылья10','крылья13'])
        self.assertIn('через агентство бонусы/скидки не предоставляются',row['conditions_text'])
        node = BeautifulSoup(self.capture['partners']['cards'][0]['html'],'html.parser')
        node.select_one('.uk-accordion-content').clear()
        self.capture['partners']['cards'][0]['html'] = str(node)
        self.write()
        with self.assertRaisesRegex(ValueError,'card_scope'):
            read_snapshot(self.path,'ural',CHECKED,500)


if __name__ == '__main__':
    unittest.main()
