"""Visa travel replay: owned tiers, literal conflicts, documents and atomic groups."""
import copy
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    import solo_visa_travel as visa
except ModuleNotFoundError as exc:
    if exc.name != 'solo_visa_travel':
        raise
    visa = None

from source_diagnostics import ParseError, ReadError
from catalogue_view import record_row
from document_catalogue import document_sources
from sheets_normalized import prepare, SCHEMAS
from unified_normalization import make_input, normalize_record

FIX = Path(__file__).with_name('fixtures_live') / 'solo_visa_travel'
NOW = '2026-12-11T19:00:00+00:00'
HOST = 'https://www.visa.com.ge'
LOUNGE = HOST + '/en_GE/pay-with-visa/promotions/airport-lounge-access.html'
FAST = HOST + '/en_GE/pay-with-visa/promotions/fast_track_international.html'
LOUNGE_PDF = HOST + '/content/dam/VCOM/regional/cemea/genericcis/paywithvisa/promotions/airport-lounge-access/dragonpass-rules-en.pdf'
FAST_PDF = HOST + '/content/dam/VCOM/regional/cemea/genericcis/paywithvisa/promotions/fast_track_international/en-fast-track-int-rules.pdf'
BANK = 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id='
BANK_FAQ = 'https://bankofgeorgia.ge/files/d4163cd0-62b4-4611-83c0-44de08809a39.pdf'
NATIVES = {
    'visa:dragonpass:signature', 'visa:dragonpass:platinum',
    'visa:fasttrack_international:signature', 'visa:fasttrack_international:platinum',
}


def fixtures():
    return {
        LOUNGE: (FIX / 'visa-lounge.html').read_text(),
        FAST: (FIX / 'visa-fasttrack.html').read_text(),
        LOUNGE_PDF: (FIX / 'dragonpass-rules-en.pdf').read_bytes(),
        FAST_PDF: (FIX / 'en-fast-track-int-rules.pdf').read_bytes(),
        BANK + '15373': json.loads((FIX / 'bank-15373.json').read_text()),
        BANK + '15388': json.loads((FIX / 'bank-15388.json').read_text()),
        BANK_FAQ: (FIX / 'bank-dragonpass-faq.pdf').read_bytes(),
    }


def common(row):
    report = dict(source_id='solo_public_rules', name=row['program'], root=LOUNGE, status='ok',
                  normalized=1, discovered=1, failed=0, coverage='fixture', errors=[],
                  region=None, observed_at=NOW)
    values = prepare(dict(schema_version=2, run_id='visa-fixture', observed_at=NOW,
                          records=[row], sources=[report]))['parser_offers'][0]
    raw = make_input(dict(id=row['id'], origin='parser_offers', row=2,
                          fields={key: {'value': value} for key, value in zip(SCHEMAS['parser_offers'], values)}))
    return normalize_record(raw, as_of=NOW[:10]), raw


class Parent:
    def __init__(self):
        self.browser = object()
        self.deadline = time.monotonic() + 180


class Transport:
    def __init__(self, parent, data):
        self.parent, self.data, self.calls, self.enters = parent, data, [], []

    def source(self, browser, root):
        transport = self

        class Child:
            def __init__(self):
                self.host, self.browser = urlsplit(root).hostname, browser
                self.lock, self.request_interval = asyncio.Lock(), 0

            async def __aenter__(self):
                if self.deadline != transport.parent.deadline or browser is not transport.parent.browser:
                    raise AssertionError('absolute source deadline must precede context startup')
                transport.enters.append(root)
                return self

            async def __aexit__(self, *args):
                pass

            async def value(self, kind, url, language=None, **kwargs):
                if kwargs or (kind == 'json' and language != 'en'):
                    raise AssertionError('only the reviewed direct GET interface is allowed')
                transport.calls.append((kind, url))
                item = transport.data[url]
                if isinstance(item, Exception):
                    raise item
                return copy.deepcopy(item)

            async def read(self, url, **kwargs):
                return await self.value('html', url, **kwargs)

            async def read_pdf(self, url):
                return await self.value('pdf', url)

            async def json(self, url, *, language=None):
                return await self.value('json', url, language=language)

            def check_url(self, url):
                if urlsplit(url).hostname != self.host:
                    raise AssertionError('foreign host read')

            async def fetch_read(self, url, **kwargs):
                if kwargs != {'method': 'GET', 'max_redirects': 0}:
                    raise AssertionError('unexpected PDF request')
                body = await self.value('pdf', url)

                class Response:
                    status, headers = 200, {}

                    async def body(self):
                        return body

                response = Response()
                response.url = url
                return response

        return Child()


class VisaTravel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(visa, 'Visa travel adapter has not been implemented')

    async def collect(self, data=None, parent=None):
        parent = parent or Parent()
        transport = Transport(parent, data or fixtures())
        report = {'source_id': 'solo_public_rules', 'errors': []}
        with patch('public_transport.PublicSource', transport.source):
            rows, coverage = await visa.collect(parent, report, NOW)
        return {r['native_id']: r for r in rows}, report, coverage, transport

    async def test_real_sources_yield_exactly_four_replayable_rules_with_documents(self):
        rows, report, coverage, transport = await self.collect()
        self.assertEqual(set(rows), NATIVES)
        self.assertEqual(report['errors'], [])
        self.assertTrue(coverage['complete'])
        self.assertEqual(len([c for c in transport.calls if c[0] == 'pdf']), 3)
        for native, row in rows.items():
            e = row['details']['public_reward_evidence']
            f = visa.source_fields(e)
            self.assertEqual(e['projection_family'], 'solo_visa_travel_v1')
            self.assertEqual(f['native'], native)
            self.assertEqual(f['document_details']['document_sha256'], row['details']['document_sha256'])
            required = {'document_sha256', 'public_aliases', 'discovery_label', 'extraction_method'}
            self.assertEqual(set(f['document_details']), required | ({'additional_documents'} if 'dragonpass' in native else set()))
            self.assertLess(len(json.dumps(row['details'], ensure_ascii=False)), 50000)

    async def test_lounge_card_amounts_are_not_business_or_wealth_entitlements(self):
        rows, *_ = await self.collect()
        for card, count in [('signature', '10'), ('platinum', '6')]:
            r = rows['visa:dragonpass:' + card]
            self.assertIn(count, r['benefit_text'])
            self.assertIn('1500', r['benefit_text'])
            self.assertNotIn('Business', r['benefit_text'])
            self.assertIn('5000', r['conditions_text'])
            self.assertIn('same flight', r['conditions_text'])
            self.assertIn('USD 32', r['conditions_text'])
            self.assertIn('24 hours', r['conditions_text'])
            self.assertIn('Wealth', r['conditions_text'])
            self.assertIn('смешивает SOLO и Wealth', r['conditions_text'])
            self.assertIn('calendar year', r['conditions_text'])
            self.assertIn('January 1st', r['conditions_text'])
            self.assertIn(BANK_FAQ, r['conditions_text'])
            self.assertEqual(len(r['details']['additional_documents']), 1)

    async def test_fasttrack_preserves_calendar_campaign_conflict_and_card_local_limits(self):
        rows, *_ = await self.collect()
        s = rows['visa:fasttrack_international:signature']
        p = rows['visa:fasttrack_international:platinum']
        for row in (s, p):
            self.assertIn('per year', row['conditions_text'])
            self.assertIn('Term of Validity of the Campaign', row['conditions_text'])
            self.assertIn('5 (five) QR code per month', row['conditions_text'])
            self.assertIn('source_conditions_conflict', row['warnings'])
            self.assertIn('35 days', row['conditions_text'])
            self.assertIn('last 5 days', row['conditions_text'])
        self.assertIn('3 (three) QR codes per calendar year', s['conditions_text'])
        self.assertNotIn('3 (three) QR codes per calendar year', p['conditions_text'])

    async def test_scoped_dates_do_not_falsely_extend_bank_offer_or_claim_date_conflict(self):
        rows, *_ = await self.collect()
        for row in rows.values():
            self.assertEqual(row['valid_from'], '2026-01-01')
            self.assertEqual(row['valid_until'], '2026-12-31')
            self.assertIn('Bank of Georgia', row['conditions_text'])
            self.assertIn('30.09.2027', row['conditions_text'])
            # Bank campaign and generic Visa program dates have different scope.
            self.assertNotIn('source_date_conflict', row['warnings'])
            self.assertFalse(visa.source_fields(row['details']['public_reward_evidence']).get('date_conflict_evidence'))

    async def test_quota_mutation_uses_current_html_and_keeps_stable_native_identity(self):
        before, *_ = await self.collect()
        data = fixtures()
        data[LOUNGE] = data[LOUNGE].replace('up to 6 times per year', 'up to 7 times per year')
        after, report, *_ = await self.collect(data)
        self.assertEqual(report['errors'], [])
        native = 'visa:dragonpass:platinum'
        self.assertEqual(before[native]['id'], after[native]['id'])
        self.assertNotEqual(before[native]['benefit_text'], after[native]['benefit_text'])
        self.assertIn('7', after[native]['benefit_text'])

    async def test_missing_owned_quota_fails_only_its_atomic_pair(self):
        data = fixtures()
        data[LOUNGE] = data[LOUNGE].replace('up to 6 times per year', 'terms available from your bank')
        rows, report, coverage, _ = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'fasttrack' in n})
        self.assertFalse(coverage['complete'])
        self.assertIn('selector', report['errors'][0])
        self.assertIn('native', report['errors'][0])
        self.assertTrue(report['errors'][0]['url'].startswith(HOST))

    async def test_mandatory_pdf_failure_keeps_other_group_without_degraded_rows(self):
        data = fixtures()
        data[FAST_PDF] = ReadError('http_503', status=503)
        rows, report, coverage, _ = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'dragonpass' in n})
        self.assertFalse(coverage['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'http_503')
        self.assertEqual(report['errors'][0]['url'], FAST_PDF)

    async def test_bank_faq_is_mandatory_and_failure_cannot_publish_degraded_lounge(self):
        data = fixtures()
        data[BANK_FAQ] = ReadError('http_403', status=403)
        rows, report, coverage, _ = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'fasttrack' in n})
        self.assertFalse(coverage['complete'])
        self.assertEqual(report['errors'][0]['url'], BANK_FAQ)

    async def test_foreign_pdf_link_is_rejected_before_fetch(self):
        data = fixtures()
        data[LOUNGE] = data[LOUNGE].replace(LOUNGE_PDF.removeprefix(HOST), 'https://unrelated.example/rules.pdf')
        rows, report, _, transport = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'fasttrack' in n})
        self.assertTrue(report['errors'])
        self.assertFalse(any('unrelated.example' in u for _, u in transport.calls))

    async def test_bank_binding_is_required_and_not_an_account_activation_claim(self):
        data = fixtures()
        data[BANK + '15388']['data']['offerDetails']['soloCampaign'] = False
        rows, report, *_ = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'dragonpass' in n})
        self.assertIn('bank', report['errors'][0]['reason'])
        for row in rows.values():
            self.assertIn('личную доступность', row['conditions_text'])

    async def test_duplicate_owned_faq_cannot_silently_pick_first(self):
        data = fixtures()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(data[FAST], 'html.parser')
        panel = next(p for p in soup.select('div.panel.section')
                     if p.select_one('dt h3') and p.select_one('dt h3').get_text(' ', strip=True) == 'How is a month calculated?')
        panel.insert_after(copy.copy(panel))
        data[FAST] = str(soup)
        rows, report, *_ = await self.collect(data)
        self.assertEqual(set(rows), {n for n in NATIVES if 'dragonpass' in n})
        self.assertTrue(report['errors'])

    async def test_evidence_tampering_is_rejected_by_replay(self):
        rows, *_ = await self.collect()
        e = copy.deepcopy(rows['visa:dragonpass:signature']['details']['public_reward_evidence'])
        e['native'] = 'visa:dragonpass:platinum'
        with self.assertRaises(ParseError):
            visa.source_fields(e)

    async def test_deadline_prevents_new_reads_instead_of_resetting_child_budget(self):
        parent = Parent()
        parent.deadline = time.monotonic() - 1
        rows, report, coverage, transport = await self.collect(parent=parent)
        self.assertEqual(rows, {})
        self.assertEqual(transport.calls, [])
        self.assertFalse(coverage['complete'])
        self.assertTrue(all('budget' in e['reason'] for e in report['errors']))

    async def test_airport_scopes_and_timing_conflicts_are_visible(self):
        rows, *_ = await self.collect()
        text = rows['visa:fasttrack_international:signature']['conditions_text']
        for marker in ('20-minute', 'Schengen', 'CTA', 'NAP', 'no later than',
                       '72', '48', 'not available at European airports upon arrival'):
            self.assertIn(marker, text)
        self.assertIn('состав аэропортов', text)

    async def test_unexpected_second_group_parser_failure_keeps_first_group(self):
        original = visa._html_owner

        def malformed(group, raw):
            if group == 'fasttrack_international':
                raise ValueError('unexpected_parser_shape')
            return original(group, raw)

        with patch.object(visa, '_html_owner', malformed):
            rows, report, coverage, _ = await self.collect()
        self.assertEqual(set(rows), {n for n in NATIVES if 'dragonpass' in n})
        self.assertFalse(coverage['complete'])
        self.assertEqual(report['errors'][0]['reason'], 'unexpected_parser_shape')

    async def test_unowned_page_nonce_and_bank_countdown_do_not_change_content(self):
        before, _, old_coverage, _ = await self.collect()
        data = fixtures()
        data[FAST] = data[FAST].replace('</head>', '<script>window.unrelatedNonce="new";</script></head>')
        d = data[BANK + '15388']['data']['offerDetails']
        d['daysLeft'] = 1
        d['isOfferActivated'] = True
        after, report, new_coverage, _ = await self.collect(data)
        self.assertEqual(report['errors'], [])
        for native in NATIVES:
            self.assertEqual(before[native]['content_sha256'], after[native]['content_sha256'])
        self.assertNotEqual(old_coverage, new_coverage)

    async def test_actual_reader_keeps_headline_ambiguity_and_both_lounge_documents(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_CAPTURE_DIR': directory, 'PDF_ARCHIVE_DIR': directory}):
            rows, *_ = await self.collect()
            for native, row in rows.items():
                normalized, raw = common(row)
                rendered, reason = record_row(normalized, NOW[:10])
                self.assertIsNone(reason)
                self.assertEqual(rendered[2], row['benefit_text'])
                self.assertIn('личную доступность', rendered[5])
                self.assertIn('Условия требуют уточнения', rendered[12])
                self.assertIn(row['details']['document_sha256'] + '.pdf', rendered[17])
                docs = document_sources([raw])
                self.assertEqual(len(docs), 2 if 'dragonpass' in native else 1)

    async def test_pdf_quota_mutation_updates_only_its_source_owned_card(self):
        before, *_ = await self.collect()
        original = visa.pdf_pages
        fast_bytes = fixtures()[FAST_PDF]

        def edited(data):
            pages = original(data)
            if data == fast_bytes:
                changed = re.sub(r'10\s+\(ten\)', '11 (eleven)', pages[2])
                self.assertNotEqual(changed, pages[2])
                pages[2] = changed
            return pages

        with patch.object(visa, 'pdf_pages', edited):
            after, report, *_ = await self.collect()
        self.assertEqual(report['errors'], [])
        native = 'visa:fasttrack_international:signature'
        self.assertEqual(before[native]['id'], after[native]['id'])
        self.assertIn('до 11 QR', after[native]['benefit_text'])
        self.assertIn('HTML — 10 в год', after[native]['benefit_text'])
        self.assertEqual(before['visa:fasttrack_international:platinum']['benefit_text'], after['visa:fasttrack_international:platinum']['benefit_text'])

    async def test_foreign_pdf_owner_cannot_be_accepted_by_recomputing_digest(self):
        rows, *_ = await self.collect()
        e = copy.deepcopy(rows['visa:dragonpass:signature']['details']['public_reward_evidence'])
        e['owner']['pdf']['url'] = 'https://other.example/source.pdf'
        bounded = {key: e[key] for key in ('source_key', 'native', 'owner', 'locator')}
        e['owner_sha256'] = hashlib.sha256(json.dumps(bounded, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        with self.assertRaises(ParseError):
            visa.source_fields(e)

    async def test_shorter_visa_georgia_period_cannot_be_extended_by_bank_end(self):
        data = fixtures()
        data[LOUNGE] = data[LOUNGE].replace('December 31, 2026', 'December 30, 2026')
        rows, report, *_ = await self.collect(data)
        self.assertEqual(report['errors'], [])
        self.assertEqual(rows['visa:dragonpass:signature']['valid_until'], '2026-12-30')
        self.assertEqual(rows['visa:dragonpass:platinum']['valid_until'], '2026-12-30')
        self.assertEqual(rows['visa:fasttrack_international:signature']['valid_until'], '2026-12-31')


if __name__ == '__main__':
    unittest.main()
