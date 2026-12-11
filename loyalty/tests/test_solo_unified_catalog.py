"""One verified SOLO/card query, complete paging and safe historical replay."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).parents[1]))
import solo_catalog
from normalized import validate_offer
from public_reward_projection import make_record
from public_transport import catalog_post_allowed
from sheets_normalized import prepare, SCHEMAS
from source_diagnostics import ParseError, ReadError
from source_lifecycle import reconcile_rows, validate_inventories
from test_solo_catalog import ReplayClient, fixture as previous_fixture
from test_solo_card_catalog import item_in
from test_solo_mastercard_rules import CDN, FILES


FIXTURE = Path(__file__).parent / 'fixtures_live' / 'solo_unified_catalog'
PROFILE = 'solo_cards_combined'
SOURCE = 'solo_public_offers'
ROOT = ('https://bankofgeorgia.ge/en/offers-hub/catalog?'
        'soloCampaign=true&productId=3%3B10%3B8%3B9')
API = ('https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offers?'
       'soloCampaign=true&productId=3%3B10%3B8%3B9&'
       'pageInfo=true&pageNumber=0&pageSize=20')
NOW = '2026-12-11T22:10:16+00:00'


def fixtures():
    return [json.loads((FIXTURE / f'page-{number}.json').read_text()) for number in range(6)]


def provenance():
    return json.loads((FIXTURE / 'provenance.json').read_text())


def historical():
    return json.loads((FIXTURE / 'historical-v3-rows.json').read_text())


def saved_bundle():
    value = historical()
    observed = value['source_run']['observed_at']
    rows = value['records']
    report = dict(source_id=SOURCE, name='SOLO Club — Bank of Georgia', root=ROOT,
                  errors=[], region=None, observed_at=observed, status='ok',
                  normalized=len(rows), discovered=len(rows), failed=0,
                  coverage='Exact three-record subset of historical production v3')
    return dict(schema_version=2, run_id=value['source_run']['run_id'],
                observed_at=observed, sources=[report], records=rows)


class UnifiedReplayClient(ReplayClient):
    """Use actual complete responses; only the network boundary is replaced."""
    def __init__(self, pages=None, *, failures=None, pdf_failures=None):
        super().__init__(fallback=previous_fixture()['fallback_detail_ka'],
                         pdf_failures=pdf_failures)
        self.unified_pages = copy.deepcopy(pages if pages is not None else fixtures())
        self.failures = failures or {}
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
                or set(query) != {'soloCampaign', 'productId', 'pageInfo', 'pageNumber', 'pageSize'}
                or query['soloCampaign'] != 'true' or query['productId'] != '3;10;8;9'
                or query['pageInfo'] != 'true' or query['pageSize'] != '20'):
            raise AssertionError('Request left the observed unified SOLO/card query')
        number = int(query['pageNumber'])
        self.catalogue_requests.append(url)
        if number in self.failures:
            raise self.failures[number]
        return copy.deepcopy(self.unified_pages[number])


class SoloUnifiedCatalogueTests(unittest.TestCase):
    def collect(self, pages=None, *, failures=None, pdf_failures=None, now=NOW):
        client = UnifiedReplayClient(pages, failures=failures, pdf_failures=pdf_failures)
        cfg = {'id': SOURCE, 'url': ROOT, 'catalogue_profiles': [PROFILE]}
        report = dict(source_id=SOURCE, name='SOLO Club — Bank of Georgia', root=ROOT,
                      errors=[], region=None, observed_at=now)
        try:
            rows = asyncio.run(solo_catalog.collect(client, cfg, report, now, 500))
        except ParseError as exc:
            self.fail('The verified unified catalogue must be collectable: ' + str(exc))
        report.update(normalized=len(rows), failed=len(report['errors']),
                      status='partial' if report['errors'] else 'ok')
        bundle = dict(schema_version=2, run_id='solo-unified-fixture:1', observed_at=now,
                      sources=[report], records=rows)
        return rows, report, bundle, client

    def test_exact_unified_read_is_allowed_and_emitted(self):
        self.assertTrue(catalog_post_allowed(API, {}))
        try:
            actual = solo_catalog.page_url(0, PROFILE)
        except ParseError as exc:
            self.fail('The verified unified query needs a bounded profile: ' + str(exc))
        self.assertEqual(actual, API)

    def test_unified_read_rejects_false_duplicate_or_extra_filters(self):
        for invalid in (API.replace('soloCampaign=true', 'soloCampaign=false'),
                        API.replace('soloCampaign=true', 'soloCampaign=True'),
                        API + '&soloCampaign=true', API + '&productId=3%3B10%3B8%3B9',
                        API + '&categoryId=12', API + '&activate=true',
                        API.replace('3%3B10%3B8%3B9', '3%3B10%3B8'),
                        API.replace('3%3B10%3B8%3B9', '3%3B10%3B8%3B9%3B13')):
            with self.subTest(url=invalid):
                self.assertFalse(catalog_post_allowed(invalid, {}))
        self.assertFalse(catalog_post_allowed(API, {'activate': True}))
        self.assertTrue(catalog_post_allowed(API.replace('soloCampaign=true&', ''), {}))

    def test_six_real_pages_keep_inventory_and_add_the_linked_hotel_privilege(self):
        rows, report, bundle, client = self.collect()
        source = provenance()
        self.assertEqual(client.catalogue_requests, [page['url'] for page in source['pages']])
        self.assertEqual(len(client.catalogue_requests), 6)
        self.assertEqual(len(rows), 106)
        self.assertEqual(report['discovered'], 109)
        self.assertEqual(report['errors'], [])
        inventory = report['native_inventory_v1']
        self.assertTrue(inventory['complete'])
        self.assertEqual(sorted(inventory['ids']), source['expected_inventory_ids'])
        self.assertEqual(sorted(row['native_id'] for row in rows),
                         sorted(source['expected_published_native_ids'] + ['campaign:15392']))
        self.assertEqual(inventory['excluded'], {
            'campaign:18824': 'no_concrete_partner_benefit',
            'campaign:20436': 'not_started_offer',
            'campaign:20456': 'not_started_offer',
        })
        self.assertIn(SOURCE, validate_inventories(bundle))
        coverage = json.loads(report['coverage'])
        profile, = coverage['profiles']
        self.assertEqual(profile['profile'], PROFILE)
        self.assertEqual(profile['filters'], {'soloCampaign': 'true', 'productId': '3;10;8;9'})
        self.assertEqual((profile['expected_total'], profile['observed_count'], profile['complete']),
                         (109, 109, True))
        for row in rows:
            self.assertEqual(row['id'], hashlib.sha256((SOURCE + '\n' + row['native_id']).encode()).hexdigest())
            evidence = row['details']['public_reward_evidence']
            self.assertEqual(evidence['projection_version'], 4 if row['native_id'] in ('campaign:15392', 'campaign:17817') else 3)
            self.assertEqual(evidence['catalogue_profile'], PROFILE)
            self.assertEqual(evidence['page']['profile'], PROFILE)
            validate_offer(row)
        # A separately allowed product-only request cannot replace the exact
        # request bound to an existing flag-restricted evidence profile.
        changed = copy.deepcopy(rows[0]['details']['public_reward_evidence'])
        changed['page']['url'] = changed['page']['url'].replace('soloCampaign=true&', '')
        changed['page_sha256'] = solo_catalog.digest(changed['page'])
        with self.assertRaises((ParseError, ValueError)):
            solo_catalog.source_fields(changed)

    def test_unified_records_reject_false_solo_flag_or_an_unselected_product(self):
        for field, value in (('soloCampaign', False), ('productCodes', 'VISA_CARDS'),
                             ('productCodes', 'STUDENTS')):
            pages = fixtures()
            item_in(pages, 19202)[field] = value
            with self.subTest(field=field, value=value):
                rows, report, bundle, _ = self.collect(pages)
                self.assertNotIn('campaign:19202', {row['native_id'] for row in rows})
                self.assertTrue(any(error.get('native') == 'campaign:19202' for error in report['errors']))
                self.assertFalse(report['native_inventory_v1']['complete'])
                self.assertEqual(validate_inventories(bundle), {})

    def test_zero_primary_unified_catalogue_is_an_error_not_an_empty_success(self):
        page = fixtures()[0]
        page['result'].update(offers=[], totalItemCount=0, totalPageCount=0, currentItemCount=0)
        rows, report, bundle, _ = self.collect([page])
        self.assertEqual(rows, [])
        self.assertTrue(report['errors'])
        self.assertFalse(report.get('native_inventory_v1', {}).get('complete', False))
        self.assertEqual(validate_inventories(bundle), {})

    def test_page_one_403_keeps_first_page_and_never_retires_an_unread_historical_offer(self):
        previous = next(row for row in prepare(saved_bundle())['parser_offers']
                        if row[0] == hashlib.sha256((SOURCE + '\ncampaign:14810').encode()).hexdigest())
        old = copy.deepcopy(previous)
        rows, report, bundle, client = self.collect(failures={
            1: ReadError('http_403', status=403, body='Request blocked')})
        self.assertEqual(len(rows), 20)
        self.assertEqual(report['discovered'], 20)
        self.assertNotIn('campaign:14810', {row['native_id'] for row in rows})
        self.assertEqual(client.catalogue_requests, [API, API.replace('pageNumber=0', 'pageNumber=1')])
        self.assertFalse(report['native_inventory_v1']['complete'])
        error, = report['errors']
        self.assertEqual((error['phase'], error['catalogue_profile'], error['page_number'], error['http_status']),
                         ('catalog', PROFILE, 1, 403))
        self.assertEqual(error['request_url'], API.replace('pageNumber=0', 'pageNumber=1'))
        self.assertEqual(validate_inventories(bundle), {})
        incoming = prepare(bundle)['parser_offers']
        changes = reconcile_rows(bundle, [SCHEMAS['parser_offers'], previous], incoming)
        self.assertNotIn(previous[0], {row[0] for row in changes})
        self.assertEqual(previous, old)

    def test_saved_v3_rules_replay_without_changes_to_dates_or_mastercard_faqs(self):
        for row in historical()['records']:
            with self.subTest(native=row['native_id']):
                evidence = copy.deepcopy(row['details']['public_reward_evidence'])
                self.assertEqual(evidence['projection_version'], 3)
                self.assertEqual(evidence['catalogue_profile'], 'solo')
                self.assertEqual(make_record(SOURCE, evidence, row['observed_at']), row)
                validate_offer(row)

    def test_unified_mastercard_evidence_requires_the_bound_faq(self):
        rows, report, _, _ = self.collect()
        self.assertEqual(report['errors'], [])
        cards = {row['native_id']: row for row in rows if row['native_id'] in
                 ('campaign:14806', 'campaign:14810')}
        self.assertEqual(len(cards), 2)
        for native, row in cards.items():
            evidence = row['details']['public_reward_evidence']
            self.assertIn('Frequently Asked Questions', row['conditions_text'])
            self.assertIn('document_sha256', row['details'])
            for mutation in ('missing', 'wrong_faq'):
                changed = copy.deepcopy(evidence)
                if mutation == 'missing':
                    del changed['mastercard_pdf']
                else:
                    other = cards['campaign:14806' if native == 'campaign:14810' else 'campaign:14810']
                    changed['mastercard_pdf'] = copy.deepcopy(other['details']['public_reward_evidence']['mastercard_pdf'])
                with self.subTest(native=native, mutation=mutation), self.assertRaises((ParseError, ValueError)):
                    solo_catalog.source_fields(changed)

    def test_required_faq_failure_does_not_publish_an_api_only_mastercard_record(self):
        rows, report, bundle, _ = self.collect(pdf_failures={
            CDN + FILES[14810]: ReadError('http_403', status=403, body='Unavailable')})
        self.assertEqual(len(rows), 105)
        self.assertNotIn('campaign:14810', {row['native_id'] for row in rows})
        self.assertIn('campaign:14806', {row['native_id'] for row in rows})
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertTrue(any(error['phase'] == 'linked_pdf' for error in report['errors']))
        self.assertEqual(validate_inventories(bundle), {})

    def test_repeat_unified_collection_has_deterministic_ids_and_semantic_hashes(self):
        first, _, _, _ = self.collect()
        second, _, _, _ = self.collect(now='2026-12-11T22:15:16+00:00')
        self.assertEqual(len({row['id'] for row in first}), 106)
        self.assertEqual(sorted((row['id'], row['content_sha256']) for row in first),
                         sorted((row['id'], row['content_sha256']) for row in second))


if __name__ == '__main__':
    unittest.main()
