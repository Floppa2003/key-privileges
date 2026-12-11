"""Real Visa sources: current tier limits, conflict visibility and atomic failures."""
import copy
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    import solo_visa_services as solo
except ModuleNotFoundError as exc:
    if exc.name != 'solo_visa_services':
        raise
    solo = None

from catalogue_view import record_row
from normalized import validate_offer
from public_reward_projection import validate_record
from sheets_normalized import prepare, SCHEMAS
from source_diagnostics import ParseError
from unified_normalization import make_input, normalize_record

FIX = Path(__file__).with_name('fixtures_live') / 'solo_visa_services'
NOW = '2026-12-11T18:28:00+00:00'
TBL = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/fast-track-georgia.html'
CON = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/concierge.html'
TREE = 'https://www.solo.ge/api/tree/getTree'
CMS = 'https://www.solo.ge/api/pages/pages/68ad86021da31f0007b3eaeb'
BANK = 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id='
SIG = 'visa:fasttrack_tbilisi:signature'
PLAT = 'visa:fasttrack_tbilisi:platinum'
CON_NATIVE = 'visa:concierge'
URL_FILES = {TBL: 'visa-fast-track.html', CON: 'visa-concierge.html',
             BANK + '15369': 'bank-detail-15369.json', BANK + '15372': 'bank-detail-15372.json',
             TREE: 'solo-tree.json', CMS: 'solo-fast-track-cms.json'}


def fixtures():
    return {url: (FIX / name).read_text() for url, name in URL_FILES.items()}


class Response:
    def __init__(self, url, body, status=200):
        self.url, self.status, self.body = url, status, body
        self.headers = {'content-type': 'application/json' if '/api/' in url else 'text/html'}

    async def text(self):
        return self.body


class ReplayBrowser:
    """Only replace the network boundary; real PublicSource handles its policy."""
    def __init__(self, data, failures=()):
        self.data, self.failures, self.requests = data, set(failures), []
        self.contexts_started = 0

    async def new_context(self, **kwargs):
        self.contexts_started += 1
        browser = self

        class Context:
            async def new_page(self):
                return object()

            async def close(self):
                pass

            @property
            def request(self):
                return self

            async def fetch(self, url, **kwargs):
                if url not in URL_FILES:
                    raise AssertionError('unreviewed_source_request')
                if url == TREE:
                    if kwargs.get('method') != 'POST' or kwargs.get('data') != {'checksum': None}:
                        raise AssertionError('unreviewed_tree_request')
                elif kwargs.get('method') != 'GET':
                    raise AssertionError('non_read_request')
                if '/api/' in url:
                    expected_language = 'ka' if url in (TREE, CMS) else 'en'
                    if kwargs.get('headers', {}).get('Accept-Language') != expected_language:
                        raise AssertionError('wrong_source_language')
                browser.requests.append(url)
                return Response(url, browser.data[url], 403 if url in browser.failures else 200)
        return Context()


def reader(row):
    report = dict(source_id='solo_public_rules', name=row['program'], root=TBL,
                  status='ok', normalized=1, discovered=1, failed=0, coverage='fixture',
                  errors=[], region=None, observed_at=NOW)
    values = prepare(dict(schema_version=2, run_id='visa-test', observed_at=NOW,
                          records=[row], sources=[report]))['parser_offers'][0]
    raw = make_input(dict(id=row['id'], origin='parser_offers', row=2,
                          fields={key: {'value': value} for key, value in zip(SCHEMAS['parser_offers'], values)}))
    return normalize_record(raw, as_of=NOW[:10])


class VisaServicesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(solo, 'Visa Tbilisi / Concierge parser is not implemented')

    async def collect(self, data=None, failures=(), now=NOW, deadline=None):
        browser = ReplayBrowser(data or fixtures(), failures)
        parent = SimpleNamespace(browser=browser, deadline=deadline or time.monotonic() + 120)
        report = {'source_id': 'solo_public_rules', 'errors': []}
        rows, coverage = await solo.collect(parent, report, now)
        return {r['native_id']: r for r in rows}, report, coverage, browser

    async def test_real_sources_produce_three_owned_records(self):
        rows, report, coverage, _ = await self.collect()
        self.assertEqual(set(rows), {SIG, PLAT, CON_NATIVE})
        self.assertEqual(report['errors'], [])
        self.assertTrue(coverage['complete'])
        for row in rows.values():
            validate_offer(row)
            validate_record(row)
            self.assertLess(len(json.dumps(row['details'], ensure_ascii=False)), 50000)

    async def test_tbilisi_preserves_three_scoped_limits_and_no_free_claim(self):
        rows, _, _, _ = await self.collect()
        for native, visa_annual, overview_annual, overview_daily in [(SIG, 4, 10, 2), (PLAT, 2, 6, 1)]:
            row = rows[native]
            fields = solo.source_fields(row['details']['public_reward_evidence'])
            limits = fields['scope']['source_limits']
            self.assertEqual(limits['visa'], {'annual': visa_annual, 'uses': 1, 'hours': 24})
            self.assertEqual(limits['bank'], {'annual': visa_annual, 'daily': 1})
            self.assertEqual(limits['solo_overview'], {'annual': overview_annual, 'daily': overview_daily})
            self.assertEqual(row['valid_until'], '2026-12-31')
            self.assertIn('source_conditions_conflict', row['warnings'])
            self.assertNotRegex(row['benefit_text'].lower(), r'бесплат|\bfree\b')
            for literal in ('Apple Pay', 'Google Pay', 'physical', 'Arrival and Departure', 'თბილისის'):
                self.assertIn(literal, row['conditions_text'])

    async def test_reader_shows_concrete_access_and_full_limit_disagreement(self):
        rows, _, _, _ = await self.collect()
        for native, annual, overview, daily in [(SIG, '4', '10', '2'), (PLAT, '2', '6', '1')]:
            rendered, reason = record_row(reader(rows[native]), NOW[:10])
            self.assertIsNone(reason)
            self.assertIn('Fast Track', rendered[2])
            self.assertIn('24', rendered[2])
            for value in (annual + '/год', overview + '/год', daily + '/день'):
                self.assertIn(value, rendered[2])
            self.assertEqual(rendered[12], 'Условия требуют уточнения')

    async def test_concierge_separates_free_assistance_paid_orders_and_undated_service(self):
        rows, _, _, _ = await self.collect()
        row = rows[CON_NATIVE]
        self.assertIsNone(row['valid_until'])
        self.assertIn('24/7', row['benefit_text'])
        self.assertIn('Бесплатный', row['benefit_text'])
        self.assertIn('Visa Signature', row['benefit_text'])
        for marker in ('Visa Platinum', 'pay only for goods and services', 'Private Banker',
                       'https://cngs.link/VisaConcierge.html'):
            self.assertIn(marker, row['conditions_text'] + row['redemption_text'])
        rendered, reason = record_row(reader(row), NOW[:10])
        self.assertIsNone(reason)
        self.assertIn('24/7', rendered[2])

    async def test_changed_current_limits_change_terms_without_changing_id(self):
        before, _, _, _ = await self.collect()
        data = fixtures()
        data[TBL] = data[TBL].replace('Visa Signature 4 times', 'Visa Signature 7 times').replace(
            'Visa Signature and Visa Signature Business — 4 times', 'Visa Signature and Visa Signature Business — 7 times')
        after, report, _, _ = await self.collect(data)
        self.assertEqual(report['errors'], [])
        self.assertEqual(before[SIG]['id'], after[SIG]['id'])
        self.assertNotEqual(before[SIG]['content_sha256'], after[SIG]['content_sha256'])
        fields = solo.source_fields(after[SIG]['details']['public_reward_evidence'])
        self.assertEqual(fields['scope']['source_limits']['visa']['annual'], 7)
        self.assertIn('7/год', after[SIG]['benefit_text'])

    async def test_unrelated_html_and_unordered_bank_codes_do_not_change_record(self):
        before, _, _, _ = await self.collect()
        data = fixtures()
        data[TBL] = data[TBL].replace('</body>', '<footer>Other cards: 999 free visits</footer></body>')
        bank = json.loads(data[BANK + '15369'])
        for field in ('productCodes', 'segmentTypes'):
            bank['data']['offerDetails'][field] = ';'.join(reversed(bank['data']['offerDetails'][field].split(';')))
        data[BANK + '15369'] = json.dumps(bank)
        after, report, _, _ = await self.collect(data)
        self.assertEqual(report['errors'], [])
        self.assertEqual(before[SIG]['content_sha256'], after[SIG]['content_sha256'])
        self.assertNotIn('999', after[SIG]['conditions_text'])

    async def test_missing_visa_faq_keeps_independent_concierge_group(self):
        data = fixtures()
        data[TBL] = data[TBL].replace('id="How_many_times_can_I_use_the_service_-copy"', 'id="retired-faq"')
        rows, report, coverage, _ = await self.collect(data)
        self.assertEqual(set(rows), {CON_NATIVE})
        self.assertFalse(coverage['complete'])
        error = report['errors'][0]
        self.assertEqual(error['phase'], 'visa_services_tbilisi')
        self.assertEqual(error['url'], TBL)
        self.assertIn('selector', error)
        self.assertIn(SIG, error['affected_native_ids'])

    async def test_bank_failure_is_logged_at_actual_api_and_other_group_survives(self):
        rows, report, coverage, _ = await self.collect(failures=[BANK + '15369'])
        self.assertEqual(set(rows), {CON_NATIVE})
        self.assertFalse(coverage['complete'])
        error = report['errors'][0]
        self.assertEqual(error['reason'], 'http_403')
        self.assertEqual(error['url'], BANK + '15369')
        self.assertEqual(error['http_status'], 403)
        self.assertIn('response_sha256', error)

    async def test_wrong_bank_campaign_cannot_supply_matching_text(self):
        data = fixtures()
        bank = json.loads(data[BANK + '15369'])
        bank['data']['offerDetails']['campaignId'] = 99999
        data[BANK + '15369'] = json.dumps(bank)
        rows, report, _, _ = await self.collect(data)
        self.assertEqual(set(rows), {CON_NATIVE})
        self.assertEqual(report['errors'][0]['reason'], 'solo_visa_bank_identity')

    async def test_wrong_canonical_cannot_reuse_tbilisi_marketing(self):
        data = fixtures()
        data[TBL] = data[TBL].replace('<link rel="canonical" href="' + TBL,
                                    '<link rel="canonical" href="https://example.org/stale')
        rows, report, _, _ = await self.collect(data)
        self.assertEqual(set(rows), {CON_NATIVE})
        self.assertEqual(report['errors'][0]['reason'], 'solo_visa_html_identity')

    async def test_wrong_overview_heading_cannot_borrow_international_limits(self):
        data = fixtures()
        cms = json.loads(data[CMS])
        cms['data']['sections'][1]['section']['customDescription'] = cms['data']['sections'][1]['section']['customDescription'].replace('თბილისის', 'სხვა')
        data[CMS] = json.dumps(cms)
        rows, report, _, _ = await self.collect(data)
        self.assertEqual(set(rows), {CON_NATIVE})
        self.assertEqual(report['errors'][0]['reason'], 'solo_visa_tbilisi_overview_owner')

    async def test_concierge_no_longer_free_is_not_published_as_free(self):
        data = fixtures()
        data[CON] = data[CON].replace('This is a free service for Visa Platinum', 'This is a paid service for Visa Platinum')
        rows, report, coverage, _ = await self.collect(data)
        self.assertEqual(set(rows), {SIG, PLAT})
        self.assertFalse(coverage['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'solo_visa_concierge_cost_scope')

    async def test_semantic_visa_failure_is_logged_at_visa_not_last_bank_request(self):
        data = fixtures()
        data[CON] = data[CON].replace('This is a free service for Visa Platinum', 'This is a paid service for Visa Platinum')
        _, report, _, _ = await self.collect(data)
        error = next(e for e in report['errors'] if e['phase'] == 'visa_services_concierge')
        self.assertEqual(error['url'], CON)
        self.assertEqual(error['path'], '/en_GE/pay-with-visa/promotions/concierge.html')

    async def test_repeat_observation_reuses_content_and_rejects_changed_evidence(self):
        first, _, _, _ = await self.collect()
        later, _, _, _ = await self.collect(now='2026-12-12T18:28:00+00:00')
        for native in first:
            self.assertEqual(first[native]['id'], later[native]['id'])
            self.assertEqual(first[native]['content_sha256'], later[native]['content_sha256'])
        evidence = copy.deepcopy(first[SIG]['details']['public_reward_evidence'])
        evidence['url'] = CON
        with self.assertRaises(ParseError):
            solo.source_fields(evidence)

    async def test_expired_parent_budget_does_not_restart_a_fresh_child_budget(self):
        rows, report, coverage, browser = await self.collect(deadline=time.monotonic() + 1)
        self.assertEqual(rows, {})
        self.assertFalse(coverage['complete'])
        self.assertEqual(browser.requests, [])
        self.assertEqual(browser.contexts_started, 0)
        self.assertEqual({e['reason'] for e in report['errors']}, {'source_time_budget_reached'})


if __name__ == '__main__':
    unittest.main()
