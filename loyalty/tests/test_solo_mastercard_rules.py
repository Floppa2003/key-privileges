"""Current issuer-owned Mastercard FAQs: ownership, transport and partial reads."""
import asyncio
import copy
import hashlib
import importlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from public_transport import PublicSource
from source_diagnostics import ParseError, ReadError

FIXTURE = Path(__file__).parent / 'fixtures_live' / 'solo_mastercard_rules'
CATALOG = Path(__file__).parent / 'fixtures_live' / 'solo' / 'catalog-pages.json'
ORIGIN = 'https://bankofgeorgia.ge'
CDN = 'https://ramad.bog.ge/s3/cms/static/files/'
FILES = {14810: '266dc6e6-a882-4e68-9265-6d679a626c82.pdf',
         14806: '559f2180-c53d-4cec-b9ed-71f85a0a3fe0.pdf'}
SLUGS = {14810: 'loungekey', 14806: 'fasttrack'}


def binary(campaign):
    return (FIXTURE / ('mastercard-' + SLUGS[campaign] + '-faq.pdf')).read_bytes()


def owned(campaign):
    data = json.loads(CATALOG.read_text())
    return next(item for page in data['pages'] for item in page['result']['offers']
                if item['campaignId'] == campaign)


class Response:
    def __init__(self, url, data=b'', status=200, location=None):
        self.url, self.data, self.status = url, data, status
        self.headers = {'content-type': 'application/pdf'}
        if location is not None:
            self.headers['location'] = location

    async def body(self):
        return self.data


class PdfBrowser:
    """Finite anonymous transport, usable by the catalogue replay client too."""
    def __init__(self, failures=None, redirect=None, retry_after=None):
        self.failures = failures or {}
        self.redirect = redirect
        self.retry_after = retry_after
        self.calls = []
        self.contexts = []
        self._loyalty_read_locks = {}

    async def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url in self.failures:
            raise self.failures[url]
        if url == ORIGIN + '/files/' + FILES[14810]:
            response = Response(url, status=302, location=self.redirect or CDN + FILES[14810])
            if self.retry_after:
                response.headers['retry-after'] = self.retry_after
            return response
        for campaign, filename in FILES.items():
            if url == CDN + filename:
                return Response(url, binary(campaign))
        raise AssertionError('Unreviewed request: ' + url)

    async def new_context(self, **kwargs):
        context = type('Context', (), {})()
        context.request = type('Requests', (), {'fetch': self.fetch})()
        context.new_page = AsyncMock(return_value=object())
        context.close = AsyncMock()
        self.contexts.append(context)
        return context


async def root_client(browser=None):
    browser = browser or PdfBrowser()
    client = PublicSource(browser, ORIGIN + '/en/offers-hub/catalog/solo?productId=3')
    client.request_interval = 0
    client.deadline = time.monotonic() + 100
    await client.__aenter__()
    return client


class MastercardRulesTests(unittest.TestCase):
    def setUp(self):
        self.rules = importlib.import_module('solo_mastercard_rules')

    def evidence(self, campaign):
        item = owned(campaign)
        return self.rules.parse_document(item, binary(campaign), CDN + FILES[campaign])

    def test_native_faq_retains_all_owned_questions_and_club_scope(self):
        for campaign, count in ((14810, 24), (14806, 11)):
            with self.subTest(campaign=campaign):
                evidence = self.evidence(campaign)
                fields = self.rules.source_fields(owned(campaign), evidence)
                self.assertEqual(len(evidence['questions']), count)
                self.assertIn('SOLO CLUB', fields['scope']['pdf_club_clause'])
                self.assertEqual(fields['scope']['card_product'], 'Mastercard World Elite')
                self.assertFalse(fields['scope']['personal_card_eligibility_verified'])
                self.assertIn('no', fields['scope']['club_spending_requirement'].lower())
                self.assertEqual(fields['document_details']['document_sha256'], hashlib.sha256(binary(campaign)).hexdigest())
                self.assertIn(CDN + FILES[campaign], fields['document_details']['public_aliases'])
        lounge = self.rules.source_fields(owned(14810), self.evidence(14810))
        for phrase in ('USD 35 per person per visit', 'USD 1 pre-authorization',
                       'same flight', 'January 1', 'Apple Pay or Google Pay',
                       'physical card', '3 to 24 hours', 'determined individually'):
            self.assertIn(phrase, lounge['conditions'])
        self.assertIn('pre-authorization', lounge['activation'])
        self.assertIn('source_conditions_conflict', lounge['warnings'])
        self.assertEqual(lounge['scope']['conflicts'][0]['member_tiers'], ['SOLO Premium', 'SOLO X'])
        self.assertNotIn('35', lounge['scope']['club_spending_requirement'])

    def test_pdf_identity_anchor_card_and_text_mutations_are_rejected(self):
        evidence = self.evidence(14810)
        for key, value in (('document_sha256', 'f' * 64), ('campaign_id', 14806),
                           ('final_url', CDN + FILES[14806])):
            with self.subTest(key=key):
                changed = copy.deepcopy(evidence)
                changed[key] = value
                with self.assertRaises(ValueError):
                    self.rules.source_fields(owned(14810), changed)
        changed = copy.deepcopy(evidence)
        changed['questions'][0]['answer'] += ' Unlimited benefits for all cards.'
        with self.assertRaises(ValueError):
            self.rules.source_fields(owned(14810), changed)
        for target in ('https://evil.example/rules.pdf', CDN + FILES[14806]):
            item = owned(14810)
            item['longDesc'] = item['longDesc'].replace(ORIGIN + '/files/' + FILES[14810], target)
            with self.assertRaises(ValueError):
                self.rules.source_fields(item, evidence)

    def test_changed_pdf_values_are_read_without_fixture_numeric_defaults(self):
        from pypdf import PdfReader
        text = PdfReader(io.BytesIO(binary(14806))).pages[0].extract_text()
        text = text.replace('up to 5 guests per visit', 'up to 7 guests per visit').replace('maximum 10', 'maximum 12')
        # A fresh native-text PDF, not a mutation of parsed evidence.
        from test_document_text import pdf
        data = pdf([text.translate(str.maketrans({'•': '-', '–': '-', '’': "'", '“': '"', '”': '"'}))])
        evidence = self.rules.parse_document(owned(14806), data, CDN + FILES[14806])
        fields = self.rules.source_fields(owned(14806), evidence)
        self.assertIn('up to 7 guests per visit', fields['scope']['pdf_club_clause'])
        self.assertIn('maximum 12 guests per year', fields['scope']['pdf_club_clause'])
        self.assertIn('source_conditions_conflict', fields['warnings'])
        self.assertNotEqual(evidence['document_sha256'], hashlib.sha256(binary(14806)).hexdigest())

    def test_original_is_captured_before_faq_shape_failure(self):
        from test_document_text import pdf
        data = pdf(['A valid PDF with an unreviewed new document layout.'])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_CAPTURE_DIR': directory}):
            with self.assertRaises(ValueError):
                self.rules.parse_document(owned(14810), data, CDN + FILES[14810])
            self.assertEqual((Path(directory) / (hashlib.sha256(data).hexdigest() + '.pdf')).read_bytes(), data)

    def test_pdf_cannot_supply_a_different_bank_card_audience(self):
        evidence = self.evidence(14810)
        item = owned(14810)
        item['productCodes'] = 'VISA_SIGNATURE;SOLO'
        item['longDesc'] = item['longDesc'].replace('Mastercard World Elite', 'Visa Signature')
        with self.assertRaises(ValueError):
            self.rules.source_fields(item, evidence)


class MastercardTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_reviewed_redirect_and_direct_cdn_share_parent_budget(self):
        transport = importlib.import_module('solo_pdf_transport')
        browser = PdfBrowser()
        client = await root_client(browser)
        entered_deadlines = []
        original_enter = PublicSource.__aenter__
        async def enter(other):
            entered_deadlines.append(other.deadline)
            return await original_enter(other)
        try:
            with patch.object(PublicSource, '__aenter__', enter):
                for campaign, href in ((14810, ORIGIN + '/files/' + FILES[14810]),
                                       (14806, CDN + FILES[14806])):
                    data, final = await transport.read_pdf(client, href)
                    self.assertEqual(data, binary(campaign))
                    self.assertEqual(final, CDN + FILES[campaign])
            self.assertEqual(entered_deadlines, [client.deadline, client.deadline])
            self.assertTrue(all(call[1]['max_redirects'] == 0 for call in browser.calls))
            self.assertTrue(all('/robots.txt' not in call[0] for call in browser.calls))
            self.assertTrue(all(context.close.await_count == 1 for context in browser.contexts[1:]))
        finally:
            await client.__aexit__(None, None, None)

    async def test_source_on_another_reviewed_host_uses_separate_bank_and_cdn_contexts(self):
        transport = importlib.import_module('solo_pdf_transport')
        browser = PdfBrowser()
        parent = PublicSource(browser, 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/airport-lounge-access.html')
        parent.deadline = time.monotonic() + 100
        async with parent:
            data, final = await transport.read_pdf(parent, ORIGIN + '/files/' + FILES[14810])
        self.assertEqual(data, binary(14810))
        self.assertEqual(final, CDN + FILES[14810])
        self.assertEqual(len(browser.contexts), 3)
        self.assertTrue(all(context.close.await_count == 1 for context in browser.contexts))

    async def test_redirect_with_retry_after_does_not_fetch_destination(self):
        transport = importlib.import_module('solo_pdf_transport')
        browser = PdfBrowser(retry_after='120')
        client = await root_client(browser)
        try:
            with self.assertRaisesRegex(ReadError, 'solo_pdf_retry_after'):
                await transport.read_pdf(client, ORIGIN + '/files/' + FILES[14810])
            self.assertEqual(len(browser.calls), 1)
        finally:
            await client.__aexit__(None, None, None)

    async def test_foreign_mismatched_and_private_redirects_are_never_requested(self):
        transport = importlib.import_module('solo_pdf_transport')
        for target in ('https://evil.example/a.pdf', CDN + FILES[14806],
                       CDN + '../private.pdf', CDN + FILES[14810] + '?token=x',
                       'https://u@ramad.bog.ge/s3/cms/static/files/' + FILES[14810],
                       'https://ramad.bog.ge:8443/s3/cms/static/files/' + FILES[14810]):
            browser = PdfBrowser(redirect=target)
            client = await root_client(browser)
            try:
                with self.subTest(target=target), self.assertRaises(ValueError):
                    await transport.read_pdf(client, ORIGIN + '/files/' + FILES[14810])
                self.assertEqual(len(browser.calls), 1)
            finally:
                await client.__aexit__(None, None, None)

    async def test_expired_budget_and_refusal_do_not_open_another_route(self):
        transport = importlib.import_module('solo_pdf_transport')
        href = ORIGIN + '/files/' + FILES[14810]
        browser = PdfBrowser({href: ReadError('http_403', status=403)})
        client = await root_client(browser)
        try:
            with self.assertRaises(ReadError):
                await transport.read_pdf(client, href)
            self.assertEqual(len(browser.calls), 1)
            client.deadline = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'source_time_budget_reached'):
                await transport.read_pdf(client, href)
            self.assertEqual(len(browser.calls), 1)
        finally:
            await client.__aexit__(None, None, None)


if __name__ == '__main__':
    unittest.main()
