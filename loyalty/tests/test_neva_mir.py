"""Replay the merchant's published promotions index captured on 2026-12-01."""
from pathlib import Path
import sys
import unittest

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parents[1]))
from source_diagnostics import ReadError
from sheets_normalized import prepare
from test_lifecycle_pipeline import reader
from neva_mir import CAMPAIGN, INDEX, collect

RAW = Path(__file__).with_name('fixtures_live').joinpath('neva-mir-promotions.html').read_text()
NOW = '2026-12-01T09:00:00+00:00'


class NevaMir(unittest.IsolatedAsyncioTestCase):
    async def run_capture(self, raw=RAW, status=404, now=NOW, index_error=None):
        class Reader:
            async def read(self, url):
                if url == INDEX:
                    if index_error: raise index_error
                    return raw
                if url != CAMPAIGN:
                    raise AssertionError(url)
                if status == 200:
                    return RAW
                raise ReadError(f'http_{status}', status=status)
        return await collect(Reader(), {'url': CAMPAIGN}, now)

    async def test_expired_original_identity_and_scoped_current_evidence(self):
        from hashlib import sha256
        from urllib.parse import urlsplit
        records, report = await self.run_capture()
        [row] = records
        self.assertEqual(row['id'], sha256(('mir_neva\n'+urlsplit(CAMPAIGN).path).encode()).hexdigest())
        self.assertEqual(row['source_status'], 'archived')
        source = dict(report, source_id='mir_neva', name=row['program'], root=CAMPAIGN, status='ok',
                      normalized=1, failed=0, region=None, errors=[], observed_at=NOW)
        bundle = dict(schema_version=2, run_id='replay', observed_at=NOW, sources=[source], records=records)
        captured = prepare(bundle)['parser_offers'][0]
        self.assertIsNone(reader(captured, NOW[:10])[0])
        self.assertEqual(row['valid_until'], '2026-09-30')
        self.assertEqual(row['validity_status'], 'expired_by_published_end')
        self.assertEqual(report['current_offers'], 0)
        self.assertEqual(report['catalog_items_checked'], 11)
        self.assertEqual(report['retired_campaign']['detail_http_status'], 404)
        self.assertEqual(report['retired_campaign']['index_sha256'], sha256(RAW.encode()).hexdigest())

    async def test_replaying_the_legacy_record_cannot_revive_the_closed_campaign(self):
        import json
        from urllib.parse import urlsplit
        from normalized import make_offer
        from sheets_normalized import SCHEMAS
        from source_lifecycle import reconcile_rows

        rows, _ = await self.run_capture()
        archived = rows[0]
        real_samples = json.loads(Path(__file__).with_name('fixtures').joinpath(
            'observed_reward_percentages_20261114.json').read_text())
        old_terms = next(sample['text'] for sample in real_samples if sample['source_url'] == CAMPAIGN)
        previous = make_offer('mir_neva', urlsplit(CAMPAIGN).path, archived['program'], 'Нева Тревел',
                              old_terms, CAMPAIGN, '2026-09-30T12:00:00+00:00')

        def stored(row):
            stamp = row['observed_at']
            source = dict(source_id='mir_neva', name=row['program'], root=CAMPAIGN, status='ok',
                          normalized=1, discovered=1, failed=0, coverage='replay', region=None,
                          errors=[], observed_at=stamp)
            bundle = dict(schema_version=2,run_id='replay',observed_at=stamp,sources=[source],records=[row])
            return bundle, prepare(bundle)['parser_offers']

        old_bundle, old_rows = stored(previous)
        new_bundle, new_rows = stored(archived)
        header = SCHEMAS['parser_offers']
        self.assertEqual(reconcile_rows(new_bundle,[header,*old_rows],new_rows),new_rows)
        self.assertEqual(reconcile_rows(old_bundle,[header,*new_rows],old_rows),[])
        tied = make_offer('mir_neva', previous['native_id'], previous['program'], 'Нева Тревел',
                          old_terms, CAMPAIGN, NOW)
        tied_bundle, tied_rows = stored(tied)
        self.assertEqual(reconcile_rows(tied_bundle,[header,*new_rows],tied_rows),[])

    async def test_unavailable_changed_or_restored_detail_is_not_retirement(self):
        for status in (403, 429, 503, 200):
            with self.subTest(status=status):
                records, report = await self.run_capture(status=status)
                self.assertEqual(records[0]['source_status'], 'archived')
                self.assertIsNone(report['current_offers'])
                self.assertEqual(report['errors'][0]['phase'], 'campaign_detail')
        records, report = await self.run_capture(index_error=TimeoutError())
        self.assertEqual(records[0]['valid_until'], '2026-09-30')
        self.assertIsNone(report['current_offers'])
        self.assertEqual(report['errors'][0]['phase'], 'promotions_index')
        with self.assertRaises((ValueError, RuntimeError)):
            await self.run_capture(now='2026-09-30T22:00:00+00:00')

    async def test_truncated_swapped_and_paginated_listing_rejected(self):
        for mutation in ('card', 'state', 'link', 'title', 'teaser', 'pagination'):
            soup = BeautifulSoup(RAW, 'html.parser')
            card = soup.select_one('.stock')
            if mutation == 'card': card.decompose()
            if mutation == 'state': soup.script.decompose()
            if mutation == 'link': card.select_one('a')['href'] = '/ru/'
            if mutation == 'title': card.select_one('h3').string = 'Changed'
            if mutation == 'teaser': card.select_one('.stock-title-content > div').clear()
            if mutation == 'pagination':
                nxt = soup.new_tag('a', rel='next', href='?page=2')
                soup.append(nxt)
            with self.subTest(mutation=mutation):
                records, report = await self.run_capture(str(soup))
                self.assertEqual(records[0]['source_status'], 'archived')
                self.assertIsNone(report['current_offers'])
                self.assertTrue(report['errors'])

    async def test_potential_replacement_in_current_index_requires_review(self):
        # Change only a real card's teaser; its official name and URL remain intact.
        soup = BeautifulSoup(RAW, 'html.parser')
        soup.select_one('.stock-title-content > div').string = 'Кешбэк при оплате картой «Мир»'
        records, report = await self.run_capture(str(soup))
        self.assertEqual(records[0]['valid_until'], '2026-09-30')
        self.assertIsNone(report['current_offers'])
        self.assertEqual(report['errors'][0]['reason'], 'neva_mir_possible_replacement')
