"""Replay the anonymous SOLO API; no customer session or live network in tests."""
import asyncio
import copy
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parents[1]))
from normalized import content_hash, validate_offer
from source_diagnostics import ParseError, ReadError
from sheets_normalized import prepare, SCHEMAS
from unified_normalization import make_input, normalize_record
from catalogue_view import record_row
from public_transport import PublicSource
from types import SimpleNamespace
from test_solo_mastercard_rules import PdfBrowser, Response as PdfResponse, CDN, FILES, binary

FIXTURE = Path(__file__).parent / 'fixtures_live' / 'solo' / 'catalog-pages.json'
NOW = '2026-12-11T16:35:51+00:00'
ROOT = 'https://bankofgeorgia.ge/en/offers-hub/catalog/solo?segment=SOLO'
SOURCE = 'solo_public_offers'


def fixture():
    return json.loads(FIXTURE.read_text())


def common(row):
    observed = row['observed_at']
    report = dict(source_id=SOURCE, name=row['program'], root=ROOT, status='ok',
                  normalized=1, discovered=1, failed=0, coverage='fixture',
                  errors=[], region=None, observed_at=observed)
    values = prepare(dict(schema_version=2, run_id='solo:fixture', observed_at=observed,
                          records=[row], sources=[report]))['parser_offers'][0]
    raw = make_input(dict(id=row['id'], origin='parser_offers', row=2,
                          fields={key: {'value': value} for key, value in
                                  zip(SCHEMAS['parser_offers'], values)}))
    return normalize_record(raw, as_of=observed[:10])


HOTEL_URL = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/visa-luxury-hotel-collection.html'


class HtmlResponse:
    def __init__(self, body, url=HOTEL_URL, content_type='text/html'):
        self.url, self.status, self.body = url, 200, body
        self.headers = {'content-type': content_type}

    async def text(self):
        return self.body


class CatalogBrowser(PdfBrowser):
    """The catalogue's linked public HTML and PDFs use real transport validation."""
    def __init__(self, failures=None):
        super().__init__(failures)
        self.hotel_html = (FIXTURE.parent.parent / 'solo_visa_hotels' / 'visa-luxury-hotels.html').read_text()
        from test_solo_visa_kutaisi import responses
        self.kutaisi_responses = responses()

    async def fetch(self, url, **kwargs):
        if url in self.kutaisi_responses:
            self.calls.append((url, kwargs))
            if kwargs.get('method') != 'GET':
                raise AssertionError('The linked Kutaisi terms are public GETs only')
            if url in self.failures:
                raise self.failures[url]
            data = self.kutaisi_responses[url]
            if isinstance(data, bytes):
                return PdfResponse(url, data)
            return HtmlResponse(json.dumps(data, ensure_ascii=False), url, 'application/json')
        if url != HOTEL_URL:
            return await super().fetch(url, **kwargs)
        if kwargs.get('method') != 'GET':
            raise AssertionError('The linked hotel page is a public GET only')
        if url in self.failures:
            raise self.failures[url]
        return HtmlResponse(self.hotel_html)


class ReplayClient(PublicSource):
    """Only the known public query is served; all parsing/projection stays real."""
    def __init__(self, pages=None, fallback=None, pdf_failures=None):
        super().__init__(CatalogBrowser(pdf_failures), ROOT)
        self.context = SimpleNamespace(request=SimpleNamespace(fetch=self.browser.fetch))
        self.request_interval = 0
        self.pages = pages if pages is not None else fixture()['pages']
        self.fallback = fallback

    async def json(self, url, *, method='GET', data=None, content_type=None, language):
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        if (url == 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id=15539'
                and method == 'GET' and data is None and language == 'ka'):
            if isinstance(self.fallback, Exception):
                raise self.fallback
            return copy.deepcopy(self.fallback or {'data': {'offerDetails': {}}})
        if (parsed.scheme != 'https' or parsed.netloc != 'bankofgeorgia.ge'
                or parsed.path != '/api/bog-b/offers-hub/get-offers'
                or set(query) != {'productId', 'pageInfo', 'pageNumber', 'pageSize'}
                or query['productId'] != ['3'] or query['pageInfo'] != ['true']
                or query['pageSize'] != ['20'] or method != 'POST' or data != {}
                or content_type != 'application/json' or language != 'en'):
            raise AssertionError('The collector left the verified anonymous SOLO query')
        result = self.pages[int(query['pageNumber'][0])]
        if isinstance(result, Exception):
            raise result
        return copy.deepcopy(result)


class SoloCatalogTests(unittest.TestCase):
    def setUp(self):
        try:
            self.solo = importlib.import_module('solo_catalog')
        except ModuleNotFoundError as exc:
            if exc.name != 'solo_catalog':
                raise
            self.fail('SOLO catalogue collection and source-owned projection are not implemented')

    def collect(self, pages=None, now=NOW, limit=1200, fallback=None, pdf_failures=None):
        report = {'source_id': SOURCE, 'errors': []}
        rows = asyncio.run(self.solo.collect(
            ReplayClient(pages, fallback, pdf_failures), {'id': SOURCE, 'url': ROOT}, report, now, limit))
        return rows, report

    def test_mastercard_pdf_failure_does_not_replace_complete_terms_with_api_only(self):
        url = CDN + FILES[14810]
        rows, report = self.collect(fallback=fixture()['fallback_detail_ka'],
                                   pdf_failures={url: ReadError('http_403', status=403)})
        self.assertEqual(len(rows), 105)
        self.assertNotIn('campaign:14810', {row['native_id'] for row in rows})
        self.assertIn('campaign:14806', {row['native_id'] for row in rows})
        self.assertFalse(report['native_inventory_v1']['complete'])
        error, = report['errors']
        self.assertEqual(error['native'], 'campaign:14810')
        self.assertEqual(error['phase'], 'linked_pdf')
        self.assertEqual(error['reason'], 'http_403')

    def test_two_current_mastercard_cards_require_pdf_evidence_without_id_changes(self):
        rows, report = self.collect(fallback=fixture()['fallback_detail_ka'])
        self.assertTrue(report['native_inventory_v1']['complete'])
        for campaign in (14810, 14806):
            row = next(row for row in rows if row['native_id'] == 'campaign:' + str(campaign))
            self.assertEqual(row['details']['public_reward_evidence']['projection_version'], 3)
            self.assertIn('mastercard_pdf', row['details']['public_reward_evidence'])
            self.assertIn('document_sha256', row['details'])
            self.assertIn('Frequently Asked Questions', row['conditions_text'])

    def test_previous_version_without_pdf_still_replays_with_the_same_identity(self):
        from public_reward_projection import make_record
        rows, _ = self.collect()
        current = next(row for row in rows if row['native_id'] == 'campaign:14810')
        evidence = copy.deepcopy(current['details']['public_reward_evidence'])
        evidence['projection_version'] = 1
        del evidence['mastercard_pdf']
        previous = make_record(SOURCE, evidence, NOW)
        validate_offer(previous)
        self.assertEqual(previous['id'], current['id'])
        self.assertNotIn('document_sha256', previous['details'])
        self.assertNotIn('USD 35 per person per visit', previous['conditions_text'])
        evidence['mastercard_pdf'] = current['details']['public_reward_evidence']['mastercard_pdf']
        with self.assertRaises(ParseError):
            self.solo.source_fields(evidence)

    def test_actual_reader_retains_pdf_clauses_verified_copy_and_bound_metadata(self):
        from pdf_archive import capture_pdf
        rows, _ = self.collect()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_ARCHIVE_DIR': directory}):
            for campaign in (14810, 14806):
                capture_pdf(binary(campaign), directory=directory)
                row = next(row for row in rows if row['native_id'] == 'campaign:' + str(campaign))
                shown, reason = record_row(common(row), NOW[:10])
                self.assertIsNone(reason)
                self.assertIn('Frequently Asked Questions', shown[5])
                self.assertTrue(shown[17].endswith('/' + row['details']['document_sha256'] + '.pdf'))
                if campaign == 14810:
                    self.assertIn('USD 35 per person per visit', shown[5])
                    self.assertIn('Apple Pay or Google Pay', '\n'.join(shown[4:6]))
                    self.assertEqual(shown[12], 'Условия требуют уточнения')
                bad = copy.deepcopy(row)
                bad['details']['document_sha256'] = 'f' * 64
                bad['content_sha256'] = content_hash(bad)
                with self.assertRaises(ValueError):
                    validate_offer(bad)

    def test_missing_conditions_remain_error_when_original_language_is_also_empty(self):
        rows, report = self.collect()
        # KEBURIA's actual English longDesc is <p> </p>; a headline is not terms.
        self.assertEqual(len(rows), 105)
        self.assertEqual(report['discovered'], 109)
        self.assertEqual([(error['reason'], error['native']) for error in report['errors']],
                         [('solo_full_conditions_missing', 'campaign:15539')])
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['native_inventory_v1']['excluded'], {
            'campaign:20436': 'not_started_offer',
            'campaign:20456': 'not_started_offer',
            'campaign:18824': 'no_concrete_partner_benefit',
        })
        self.assertEqual(len({row['id'] for row in rows}), 105)
        for row in rows:
            validate_offer(row)

    def test_lounge_eligibility_and_linked_terms_survive_source_projection(self):
        rows, _ = self.collect()
        lounge = next(row for row in rows if row['native_id'] == 'campaign:14810')
        self.assertEqual(lounge['source_url'],
                         'https://bankofgeorgia.ge/en/offers-hub/details/14810')
        for literal in ('SOLO Club', 'max. 5 guests per visit', 'total 10 guests per year',
                        'SOLO Premium', '1,500 GEL',
                        'https://bankofgeorgia.ge/files/266dc6e6-a882-4e68-9265-6d679a626c82.pdf'):
            self.assertIn(literal, lounge['conditions_text'])
        self.assertFalse(lounge['details']['account_used'])
        fields = self.solo.source_fields(lounge['details']['public_reward_evidence'])
        self.assertEqual(fields['scope']['source_product_codes'],
                         ['MASTERCARD_WORLD_ELITE', 'SOLO'])
        self.assertEqual(fields['terms'][0]['kind'], 'partner_privilege')
        self.assertEqual(lounge['valid_until'], '2026-12-31')

    def test_empty_english_terms_recover_from_bound_official_georgian_detail(self):
        rows, report = self.collect(fallback=fixture()['fallback_detail_ka'])
        self.assertEqual(len(rows), 106)
        self.assertEqual(report['errors'], [])
        self.assertTrue(report['native_inventory_v1']['complete'])
        keburia = next(row for row in rows if row['native_id'] == 'campaign:15539')
        self.assertEqual(keburia['source_url'],
                         'https://bankofgeorgia.ge/ka/offers-hub/details/15539')
        self.assertIn('ქეშბექი ბრუნდება 2-3 სამუშაო დღეში.', keburia['conditions_text'])
        self.assertIn('source_conditions_language_ka_fallback', keburia['warnings'])
        self.assertIn('10% Cashback', keburia['benefit_text'])
        validate_offer(keburia)

    def test_api_failure_keeps_finished_pages_and_blocks_retirement(self):
        pages = fixture()['pages']
        pages[1] = ReadError('http_503', status=503, body='temporarily unavailable')
        rows, report = self.collect(pages)
        self.assertEqual(len(rows), 20)
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'http_503')
        self.assertEqual(report['errors'][0]['native'], 'page:1')
        self.assertEqual(report['errors'][0]['http_status'], 503)
        self.assertEqual(len(report['errors'][0]['response_sha256']), 64)

    def test_fallback_http_failure_records_the_actual_request_and_native_identity(self):
        rows, report = self.collect(fallback=ReadError('http_503', status=503, body='ka unavailable'))
        self.assertEqual(len(rows), 105)
        error = report['errors'][0]
        self.assertEqual(error['native'], 'campaign:15539')
        self.assertEqual(error['reason'], 'http_503')
        self.assertEqual(error['path'], '/api/bog-b/offers-hub/get-offer-details')
        self.assertEqual(error['request_url'],
                         'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id=15539')
        self.assertEqual(error['http_status'], 503)
        self.assertEqual(len(error['response_sha256']), 64)
        self.assertFalse(report['native_inventory_v1']['complete'])

    def test_changing_page_totals_do_not_claim_complete_inventory(self):
        pages = fixture()['pages']
        pages[1]['result']['totalItemCount'] = 110
        rows, report = self.collect(pages)
        self.assertEqual(len(rows), 20)
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'solo_pagination_changed')

    def test_repeated_page_cannot_duplicate_rows_or_finish_inventory(self):
        pages = fixture()['pages']
        pages[1] = copy.deepcopy(pages[0])
        rows, report = self.collect(pages)
        self.assertEqual(len(rows), 20)
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'solo_duplicate_campaign')

    def test_item_count_mismatch_fails_before_accepting_incomplete_page(self):
        pages = fixture()['pages']
        pages[0]['result']['offers'].pop()
        rows, report = self.collect(pages)
        self.assertEqual(rows, [])
        self.assertEqual(report['errors'][0]['reason'], 'solo_page_count_mismatch')

    def test_nonzero_api_code_is_a_diagnostic_not_a_false_empty_success(self):
        pages = fixture()['pages']
        pages[0] = {'code': 500, 'result': None, 'error': 'upstream message'}
        rows, report = self.collect(pages)
        self.assertEqual(rows, [])
        self.assertEqual(report['errors'][0]['reason'], 'solo_api_code_nonzero')

    def test_detail_limit_retains_observed_inventory_without_retirement(self):
        rows, report = self.collect(limit=5)
        self.assertEqual(len(rows), 5)
        self.assertEqual(report['discovered'], 109)
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'solo_detail_limit_reached')

    def test_student_product_is_not_made_solo_by_the_segment_label(self):
        raw = fixture()
        raw['pages'][0]['result']['offers'][0] = raw['out_of_scope_student']
        rows, report = self.collect(raw['pages'], fallback=raw['fallback_detail_ka'])
        self.assertNotIn('campaign:17409', {row['native_id'] for row in rows})
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'solo_product_filter_drift')

    def test_fallback_cannot_donate_another_campaigns_conditions(self):
        fallback = fixture()['fallback_detail_ka']
        fallback['data']['offerDetails']['campaignId'] = 17409
        rows, report = self.collect(fallback=fallback)
        self.assertNotIn('campaign:15539', {row['native_id'] for row in rows})
        self.assertEqual(report['errors'][0]['reason'], 'solo_fallback_identity_mismatch')

    def test_evidence_and_native_binding_cannot_be_bypassed_by_rehashing_row(self):
        rows, _ = self.collect()
        original = next(row for row in rows if row['native_id'] == 'campaign:14810')
        for field, value in [('longDesc', '<p>Unconditional free lounge for all</p>'),
                             ('campaignId', 17409), ('productCodes', 'STUDENTS')]:
            row = copy.deepcopy(original)
            row['details']['public_reward_evidence']['data'][field] = value
            row['content_sha256'] = content_hash(row)
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_offer(row)
        evidence = copy.deepcopy(original['details']['public_reward_evidence'])
        evidence['page']['url'] = evidence['page']['url'].replace('productId=3', 'productId=6')
        evidence['page_sha256'] = self.solo.digest(evidence['page'])
        with self.assertRaisesRegex(ParseError, 'solo_page_evidence_identity'):
            self.solo.source_fields(evidence)

    def test_countdown_and_anonymous_activation_do_not_change_offer_content(self):
        raw = fixture()
        original, _ = self.collect(raw['pages'], fallback=raw['fallback_detail_ka'])
        changed = copy.deepcopy(raw['pages'])
        for page in changed:
            for item in page['result']['offers']:
                item['daysLeft'] -= 1
                item['isOfferActivated'] = False
        repeated, _ = self.collect(changed, fallback=raw['fallback_detail_ka'])
        self.assertEqual([(row['id'], row['content_sha256']) for row in original],
                         [(row['id'], row['content_sha256']) for row in repeated])

    def test_native_unordered_code_reordering_keeps_content_and_raw_receipts(self):
        raw = fixture()
        original, original_report = self.collect(raw['pages'], fallback=raw['fallback_detail_ka'])
        changed = copy.deepcopy(raw)
        offers = [item for page in changed['pages'] for item in page['result']['offers']]
        offers.append(changed['fallback_detail_ka']['data']['offerDetails'])
        for item in offers:
            for key in ('productCodes', 'segmentTypes'):
                item[key] = ';'.join(reversed(item[key].split(';')))
        repeated, report = self.collect(changed['pages'], fallback=changed['fallback_detail_ka'])
        self.assertEqual([(row['id'], row['content_sha256']) for row in original],
                         [(row['id'], row['content_sha256']) for row in repeated])
        old_coverage = json.loads(original_report['coverage'])
        new_coverage = json.loads(report['coverage'])
        self.assertNotEqual(old_coverage['pages'][0]['response_json_sha256'],
                            new_coverage['pages'][0]['response_json_sha256'])

    def test_code_canonicalization_does_not_hide_duplicates_or_malformed_syntax(self):
        for invalid in ('SOLO;SOLO', 'SOLO; WM'):
            raw = fixture()
            raw['pages'][0]['result']['offers'][0]['productCodes'] = invalid
            rows, report = self.collect(raw['pages'], fallback=raw['fallback_detail_ka'])
            with self.subTest(invalid=invalid):
                self.assertNotIn('campaign:19202', {row['native_id'] for row in rows})
                self.assertEqual(report['errors'][0]['reason'], 'solo_audience_fields_invalid')
                self.assertFalse(report['native_inventory_v1']['complete'])

    def test_literal_discount_and_cashback_remain_linked_to_card_conditions(self):
        rows, _ = self.collect()
        for native, kind, value in [('campaign:16390', 'discount', '20'),
                                    ('campaign:19508', 'cashback', '25'),
                                    ('campaign:16427', 'cashback', '30')]:
            row = next(row for row in rows if row['native_id'] == native)
            normalized = common(row)
            with self.subTest(native=native):
                self.assertEqual([(term['kind'], term.get('value'), term.get('unit'))
                                  for term in normalized['benefits']], [(kind, value, 'percent')])
                self.assertTrue(normalized['benefits'][0]['condition_ids'])
                self.assertFalse(normalized['benefits'][0]['scope']['personal_card_eligibility_verified'])
                self.assertIsNone(normalized['eligibility_verified'])
        club = common(next(row for row in rows if row['native_id'] == 'campaign:16427'))
        self.assertIn('SOLO CLUB Visa Signature', '\n'.join(
            club['benefits'][0]['scope']['published_eligibility_clauses']))

    def test_source_rate_conflict_is_preserved_without_advertising_one_percentage(self):
        rows, _ = self.collect()
        row = next(row for row in rows if row['native_id'] == 'campaign:19669')
        self.assertIn('source_summary_rate_conflict', row['warnings'])
        self.assertIn('20% Discount', row['conditions_text'])
        self.assertIn('15% discount', row['conditions_text'])
        self.assertIn('20%', row['benefit_text'])
        self.assertIn('15%', row['benefit_text'])
        self.assertIn('требует уточнения', row['benefit_text'])
        self.assertEqual(common(row)['benefits'][0]['kind'], 'partner_privilege')
        self.assertIsNone(common(row)['benefits'][0].get('value'))
        visible, reason = record_row(common(row), NOW[:10])
        self.assertIsNone(reason)
        self.assertIn('требует уточнения', visible[2])
        self.assertIn('20%', visible[2])
        self.assertIn('15%', visible[2])

    def test_up_to_body_rate_is_not_flattened_to_exact_headline(self):
        data = fixture()
        item = next(item for page in data['pages'] for item in page['result']['offers']
                    if item['campaignId'] == 16390)
        item['longDesc'] = '<p>Pay with your SOLO card and receive up to 20% discount depending on the service.</p>'
        rows, _ = self.collect(data['pages'])
        row = next(row for row in rows if row['native_id'] == 'campaign:16390')
        benefit = common(row)['benefits'][0]
        self.assertEqual((benefit['kind'], benefit['value'], benefit['qualifier']),
                         ('discount', '20', 'up_to'))
        self.assertIn('up to 20%', row['benefit_text'])

    def test_unrelated_equal_percentage_cannot_confirm_the_headline_rate(self):
        data = fixture()
        item = next(item for page in data['pages'] for item in page['result']['offers']
                    if item['campaignId'] == 16390)
        item['longDesc'] = ('<p>Pay with your SOLO card and receive a 15% discount. '
                            'The standard nonmember deposit is 20% of the booking cost.</p>')
        rows, _ = self.collect(data['pages'])
        row = next(row for row in rows if row['native_id'] == 'campaign:16390')
        self.assertEqual(common(row)['benefits'][0]['kind'], 'partner_privilege')
        self.assertIn('source_summary_rate_conflict', row['warnings'])

    def test_owned_until_date_disagreements_reach_reader_status(self):
        rows, _ = self.collect()
        for native, literal in [('campaign:19741', 'Until November 1st'),
                                ('campaign:20416', 'Until 8 July')]:
            row = next(row for row in rows if row['native_id'] == native)
            normalized = common(row)
            with self.subTest(native=native):
                self.assertIn('source_date_conflict', row['warnings'])
                self.assertIn(literal, row['conditions_text'])
                self.assertEqual(normalized['validity']['status'], 'source_date_conflict')
                visible, reason = record_row(normalized, NOW[:10])
                self.assertIsNone(reason)
                self.assertIn('Проверь срок', visible)
        healthy = next(row for row in rows if row['native_id'] == 'campaign:19668')
        self.assertNotIn('source_date_conflict', healthy['warnings'])

    def test_rate_change_keeps_identity_and_uses_new_owned_value(self):
        data = fixture()
        rows, _ = self.collect(data['pages'])
        before = next(row for row in rows if row['native_id'] == 'campaign:16390')
        item = next(item for page in data['pages'] for item in page['result']['offers']
                    if item['campaignId'] == 16390)
        item['benefitValue'] = 21
        for key in ('benefText', 'shortDesc', 'longDesc'):
            item[key] = item[key].replace('20%', '21%')
        rows, _ = self.collect(data['pages'])
        after = next(row for row in rows if row['native_id'] == 'campaign:16390')
        self.assertEqual(before['id'], after['id'])
        self.assertNotEqual(before['content_sha256'], after['content_sha256'])
        self.assertEqual(common(after)['benefits'][0]['value'], '21')

    def test_non_numeric_lounge_and_original_language_survive_actual_reader(self):
        rows, _ = self.collect(fallback=fixture()['fallback_detail_ka'])
        for native, literal in [('campaign:14810', 'total 10 guests per year'),
                                ('campaign:15539', 'ქეშბექი ბრუნდება 2-3 სამუშაო დღეში.')]:
            row = next(row for row in rows if row['native_id'] == native)
            projected, reason = record_row(common(row), NOW[:10])
            with self.subTest(native=native):
                self.assertIsNone(reason)
                self.assertIn(literal, '\n'.join(str(value) for value in projected))

    def test_all_current_owned_catalogue_privileges_reach_reader(self):
        rows, _ = self.collect(fallback=fixture()['fallback_detail_ka'])
        dropped = []
        for row in rows:
            visible, reason = record_row(common(row), NOW[:10])
            if visible is None:
                dropped.append((row['native_id'], reason))
        self.assertEqual(dropped, [])

    def test_vague_ads_excluded_but_unnumbered_special_rate_kept(self):
        rows, report = self.collect(fallback=fixture()['fallback_detail_ka'])
        ids = {row['native_id'] for row in rows}
        self.assertIn('campaign:15392', ids)
        self.assertNotIn('campaign:18824', ids)
        self.assertNotIn('campaign:15392', report['native_inventory_v1']['excluded'])
        self.assertEqual(report['native_inventory_v1']['excluded']['campaign:18824'],
                         'no_concrete_partner_benefit')
        self.assertTrue(report['native_inventory_v1']['complete'])
        jbs = next(row for row in rows if row['native_id'] == 'campaign:19635')
        self.assertIn('special rate exclusively for SOLO customers', jbs['benefit_text'])
        self.assertIn('не указан', jbs['benefit_text'])
        self.assertNotIn('5%', jbs['benefit_text'])
        self.assertEqual(common(jbs)['benefits'][0]['kind'], 'partner_privilege')

    def test_club_lounge_and_scala_headlines_use_their_owned_benefit_clauses(self):
        rows, _ = self.collect()
        lounge = next(row for row in rows if row['native_id'] == 'campaign:14810')
        self.assertIn('SOLO Club', lounge['benefit_text'])
        self.assertIn('unlimited free access', lounge['benefit_text'])
        self.assertIn('max. 5 guests per visit', lounge['benefit_text'])
        scala = next(row for row in rows if row['native_id'] == 'campaign:16445')
        self.assertIn('15% − on the full package', scala['benefit_text'])
        self.assertIn('10% − on architecture and design', scala['benefit_text'])


if __name__ == '__main__':
    unittest.main()
