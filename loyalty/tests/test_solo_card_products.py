"""The selected products retain SOLO and non-SOLO offers with their own terms."""
import asyncio
import copy
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).parents[1]))
import solo_catalog
from normalized import validate_offer
from public_transport import catalog_post_allowed
from source_diagnostics import ParseError
from source_lifecycle import validate_inventories
from test_solo_catalog import ReplayClient, fixture as previous_fixture
from test_solo_card_catalog import item_in


FIXTURE = Path(__file__).parent / 'fixtures_live' / 'solo_card_products'
PROFILE = 'solo_card_products'
SOURCE = 'solo_public_offers'
ROOT = 'https://bankofgeorgia.ge/en/offers-hub/catalog?productId=3%3B10%3B8%3B9'
API = ('https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offers?'
       'productId=3%3B10%3B8%3B9&pageInfo=true&pageNumber=0&pageSize=20')
NOW = '2026-12-11T22:23:02+00:00'


def fixtures():
    return [json.loads((FIXTURE / f'page-{number}.json').read_text()) for number in range(6)]


class ProductReplayClient(ReplayClient):
    def __init__(self, pages=None):
        super().__init__(fallback=previous_fixture()['fallback_detail_ka'])
        self.pages = copy.deepcopy(pages if pages is not None else fixtures())
        self.catalogue_requests = []

    async def json(self, url, *, method='GET', data=None, content_type=None, language):
        parsed = urlsplit(url)
        if parsed.path == '/api/bog-b/offers-hub/get-offer-details':
            return await super().json(url, method=method, data=data,
                                      content_type=content_type, language=language)
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        query = dict(pairs)
        if (parsed.scheme != 'https' or parsed.netloc != 'bankofgeorgia.ge'
                or parsed.path != '/api/bog-b/offers-hub/get-offers'
                or len(pairs) != len(query) or method != 'POST' or data != {}
                or content_type != 'application/json' or language != 'en'
                or set(query) != {'productId', 'pageInfo', 'pageNumber', 'pageSize'}
                or query['productId'] != '3;10;8;9'
                or query['pageInfo'] != 'true' or query['pageSize'] != '20'):
            raise AssertionError('Request left the reviewed product-only catalogue')
        self.catalogue_requests.append(url)
        return copy.deepcopy(self.pages[int(query['pageNumber'])])


class SoloCardProductTests(unittest.TestCase):
    def collect(self, pages=None):
        client = ProductReplayClient(pages)
        report = dict(source_id=SOURCE, name='SOLO Club — Bank of Georgia', root=ROOT,
                      errors=[], region=None, observed_at=NOW)
        try:
            rows = asyncio.run(solo_catalog.collect(client,
                {'id': SOURCE, 'url': ROOT, 'catalogue_profiles': [PROFILE]}, report, NOW, 500))
        except ParseError as exc:
            self.fail('The selected product-only catalogue must be collectable: ' + str(exc))
        report.update(normalized=len(rows), failed=len(report['errors']),
                      status='partial' if report['errors'] else 'ok')
        bundle = dict(schema_version=2, run_id='solo-card-products-fixture:1',
                      observed_at=NOW, sources=[report], records=rows)
        return rows, report, bundle, client

    def test_exact_product_only_query_is_allowed_without_a_solo_flag(self):
        self.assertTrue(catalog_post_allowed(API, {}))
        self.assertEqual(solo_catalog.page_url(0, PROFILE), API)
        for invalid in (API + '&productId=3%3B10%3B8%3B9',
                        API.replace('3%3B10%3B8%3B9', '3%3B10%3B8'),
                        API + '&categoryId=12', API + '&activate=true'):
            with self.subTest(url=invalid):
                self.assertFalse(catalog_post_allowed(invalid, {}))

    def test_all_110_campaigns_keep_existing_ids_and_add_only_the_owned_wm_offer(self):
        rows, report, bundle, client = self.collect()
        provenance = json.loads((FIXTURE / 'provenance.json').read_text())
        self.assertEqual(client.catalogue_requests, [page['url'] for page in provenance['pages']])
        self.assertEqual((len(rows), report['discovered'], report['errors']), (107, 110, []))
        inventory = report['native_inventory_v1']
        self.assertTrue(inventory['complete'])
        self.assertEqual(sorted(inventory['ids']), provenance['expected_inventory_ids'])
        self.assertEqual(sorted(row['native_id'] for row in rows),
                         sorted(provenance['expected_published_native_ids'] + ['campaign:15392']))
        self.assertEqual(set(inventory['ids']) - set(provenance['previous_inventory_ids']), {'campaign:16545'})
        self.assertEqual(len(inventory['excluded']), 3)
        self.assertIn(SOURCE, validate_inventories(bundle))
        profile, = json.loads(report['coverage'])['profiles']
        self.assertEqual(profile['filters'], {'productId': '3;10;8;9'})
        for row in rows:
            validate_offer(row)
            self.assertEqual(row['details']['public_reward_evidence']['catalogue_profile'], PROFILE)
        added = next(row for row in rows if row['native_id'] == 'campaign:16545')
        evidence = added['details']['public_reward_evidence']
        self.assertIs(evidence['data']['soloCampaign'], False)
        self.assertEqual(evidence['data']['segmentTypes'], 'WM')
        fields = solo_catalog.source_fields(evidence)
        self.assertFalse(fields['scope']['personal_card_eligibility_verified'])
        self.assertIn('Wealth Management card', added['conditions_text'])
        self.assertIn('Wealth Management card', added['benefit_text'])
        self.assertIn('source_date_conflict', fields['warnings'])
        self.assertEqual(fields['date_conflict_evidence'],
                         ['Until May 31', 'Promotion period: 28.03.2026-31.12.2026'])

    def test_zero_product_catalogue_is_failure_not_an_empty_inventory(self):
        page = fixtures()[0]
        page['result'].update(offers=[], totalItemCount=0, totalPageCount=0, currentItemCount=0)
        rows, report, bundle, _ = self.collect([page])
        self.assertEqual(rows, [])
        self.assertTrue(report['errors'])
        self.assertFalse(report.get('native_inventory_v1', {}).get('complete', False))
        self.assertEqual(validate_inventories(bundle), {})

    def test_solo_flag_is_not_required_but_a_selected_product_still_is(self):
        pages = fixtures()
        item_in(pages, 16545)['productCodes'] = 'VISA_CREDIT_INFINITE'
        rows, report, bundle, _ = self.collect(pages)
        self.assertNotIn('campaign:16545', {row['native_id'] for row in rows})
        self.assertTrue(any(error.get('native') == 'campaign:16545' for error in report['errors']))
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(validate_inventories(bundle), {})
