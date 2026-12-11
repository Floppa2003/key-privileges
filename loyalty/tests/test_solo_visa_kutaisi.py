"""Bank-owned Kutaisi rules: real PDF terms, replay, and incomplete reads."""
import copy
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from source_diagnostics import ParseError, ReadError

FIXTURE = Path(__file__).with_name('fixtures_live') / 'solo_visa_kutaisi'
API_URL = 'https://www.visa.com.ge/offers/api/offer/177748?locale=en_ge&siteId=www.visa.com.ge'
PDF_URL = 'https://www.visa.com.ge/content/dam/VCOM/regional/cemea/georgia/pay-with-visa/promotions/lunge-operational-checklist.pdf'
PDF_SHA = '95e349a31875ecfc979b2390bfdd7ec91cc2ba6ff1951c967f65c879912d9e61'


def bank_item():
    return json.loads((FIXTURE / 'bank-17817.json').read_text())['data']['offerDetails']


def responses():
    """The complete two anonymous responses for catalogue replay transports."""
    return {API_URL: json.loads((FIXTURE / 'visa-177748.json').read_text()),
            PDF_URL: (FIXTURE / 'lounge-operational-checklist.pdf').read_bytes()}


class Browser:
    """Only the reviewed anonymous fixture responses, below PublicSource."""
    def __init__(self, data=None):
        self.data = responses() if data is None else data
        self.calls, self.contexts = [], []
        self._loyalty_read_locks = {}

    async def fetch(self, url, **kwargs):
        self.calls.append(url)
        value = self.data[url]
        if isinstance(value, Exception):
            raise value
        class Response:
            status, headers = 200, {}

            async def text(self):
                return json.dumps(value, ensure_ascii=False)

            async def body(self):
                return value
        response = Response()
        response.url = url
        return response

    async def new_context(self, **kwargs):
        class Context:
            closed = False

            async def new_page(self):
                return object()

            async def close(self):
                self.closed = True
        context = Context()
        context.request = SimpleNamespace(fetch=self.fetch)
        self.contexts.append(context)
        return context


class KutaisiRulesTests(unittest.TestCase):
    def test_pdf_adds_operating_terms_and_retains_bank_and_visa_periods(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        data = responses()
        evidence = rules.parse_document(bank_item(), data[API_URL], data[PDF_URL])
        fields = rules.source_fields(bank_item(), evidence)
        for phrase in ('24/7', 'Children under 6 year old', '35$', '3 часа',
                       'Boarding Pass', 'Apple Pay', 'Google Pay',
                       '03.06.2026-31.12.2026', '2027-05-28'):
            self.assertIn(phrase, fields['conditions'])
        self.assertEqual(fields['scope']['bank_period'], {'from': '2026-06-03', 'until': '2026-12-31'})
        self.assertEqual(fields['scope']['visa_period'], {'from': '2026-05-29', 'until': '2027-05-28'})
        self.assertEqual(fields['scope']['bank_shared_annual_uses'], {'Visa Platinum': 6, 'Visa Signature': 10})
        self.assertEqual(fields['scope']['daily_combined_uses'], 2)
        self.assertFalse(fields['scope']['spending_required'])
        self.assertFalse(fields['scope']['personal_card_eligibility_verified'])
        self.assertEqual(fields['scope']['operations']['entry_before_departure_hours'], 3)
        self.assertEqual(fields['scope']['operations']['maximum_stay_hours'], 3)
        self.assertEqual(fields['scope']['operations']['children_free_under_age'], 6)
        self.assertEqual(fields['scope']['operations']['retail_entry_usd'], 35)
        self.assertIn('source_date_conflict', fields['warnings'])
        self.assertNotIn('valid_until', fields)
        self.assertTrue(all(value in fields['conditions'] for value in fields['date_conflict_evidence']))
        self.assertEqual(fields['document_details']['document_sha256'], PDF_SHA)

    def test_a_lounge_only_quota_cannot_be_projected_as_shared_with_fast_track(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        data = responses()
        offer = data[API_URL]
        offer['offerCopy']['richText'] = offer['offerCopy']['richText'].replace(
            'combined for both business lounge and Fast Track.', 'combined for business lounge only.')
        with self.assertRaises(ParseError):
            rules.parse_document(bank_item(), offer, data[PDF_URL])

    def test_replay_rejects_tampered_pages_and_rehashed_foreign_identity(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        data = responses()
        evidence = rules.parse_document(bank_item(), data[API_URL], data[PDF_URL])
        for field, value in (('campaign_id', 14810), ('document_sha256', 'f' * 64),
                             ('visa_api_url', API_URL.replace('177748', '177749'))):
            changed = copy.deepcopy(evidence)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(ParseError):
                rules.source_fields(bank_item(), changed)
        changed = copy.deepcopy(evidence)
        changed['pages'][0]['text'] += '\nFree entry for all cards.'
        changed['binding_sha256'] = rules.digest({k: v for k, v in changed.items() if k != 'binding_sha256'})
        with self.assertRaises(ParseError):
            rules.source_fields(bank_item(), changed)
        changed = copy.deepcopy(evidence)
        changed['api']['offerId'] = '177749'
        changed['api_sha256'] = rules.digest(changed['api'])
        changed['binding_sha256'] = rules.digest({k: v for k, v in changed.items() if k != 'binding_sha256'})
        with self.assertRaises(ParseError):
            rules.source_fields(bank_item(), changed)
        item = bank_item()
        item['longDesc'] = item['longDesc'].replace('www.visa.com.ge', 'unrelated.example')
        with self.assertRaises(ParseError):
            rules.source_fields(item, evidence)

    def test_unrecognized_pdf_is_retained_but_cannot_claim_terms(self):
        from test_document_text import pdf
        rules = importlib.import_module('solo_visa_kutaisi')
        raw = pdf(['A valid new PDF with an unreviewed operational layout.'])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_CAPTURE_DIR': directory}):
            with self.assertRaises(ParseError):
                rules.parse_document(bank_item(), responses()[API_URL], raw)
            self.assertEqual((Path(directory) / (hashlib.sha256(raw).hexdigest() + '.pdf')).read_bytes(), raw)


class KutaisiTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_collector_reads_owned_api_and_archives_original(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        self.assertTrue(callable(getattr(rules, 'collect', None)),
                        'The bank-linked Visa API and operational PDF must be collected')
        browser = Browser()
        parent = SimpleNamespace(browser=browser, deadline=time.monotonic() + 30)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_CAPTURE_DIR': directory}):
            evidence = await rules.collect(parent, bank_item())
            fields = rules.source_fields(bank_item(), evidence)
            self.assertEqual((Path(directory) / (PDF_SHA + '.pdf')).read_bytes(), responses()[PDF_URL])
        self.assertEqual(evidence['visa_offer_id'], '177748')
        self.assertEqual(evidence['campaign_id'], 17817)
        self.assertEqual(len(evidence['pages']), 5)
        self.assertEqual(fields['scope']['operations']['maximum_stay_hours'], 3)
        self.assertEqual(browser.calls, [API_URL, PDF_URL])
        self.assertTrue(all(context.closed for context in browser.contexts))

    async def test_unreadable_pdf_raises_original_failure_without_a_complete_attachment(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        data = responses()
        data[PDF_URL] = ReadError('http_403', status=403)
        browser = Browser(data)
        parent = SimpleNamespace(browser=browser, deadline=time.monotonic() + 30)
        with self.assertRaises(Exception) as caught:
            await rules.collect(parent, bank_item())
        self.assertIsInstance(caught.exception, ReadError)
        self.assertEqual(str(caught.exception), 'http_403')
        self.assertEqual(caught.exception.source_url, PDF_URL)
        self.assertEqual(caught.exception.diagnostic['http_status'], 403)
        self.assertEqual(caught.exception.diagnostic['source_step'], 'visa_operational_pdf')
        self.assertTrue(all(context.closed for context in browser.contexts))

    async def test_foreign_pdf_is_rejected_before_fetch_and_deadline_is_shared(self):
        rules = importlib.import_module('solo_visa_kutaisi')
        data = responses()
        data[API_URL]['merchantTerms']['richText'] = data[API_URL]['merchantTerms']['richText'].replace(
            PDF_URL, 'https://unrelated.example/rules.pdf')
        browser = Browser(data)
        parent = SimpleNamespace(browser=browser, deadline=time.monotonic() + 30)
        with self.assertRaises(ParseError) as caught:
            await rules.collect(parent, bank_item())
        self.assertEqual(caught.exception.source_url, API_URL)
        self.assertEqual(browser.calls, [API_URL])
        parent.deadline = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, 'source_time_budget_reached'):
            await rules.collect(parent, bank_item())
        self.assertEqual(browser.calls, [API_URL])


if __name__ == '__main__':
    unittest.main()
