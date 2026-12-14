"""Independent official Resort evidence survives an unavailable FAQ/roster."""
import copy
import io
import sys
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).parents[1]))
import collect_normalized as collector
import mantera_hotel as hotel
import mantera_partners as partners
import mantera_source as mantera
import mantera_resort as resort
from mantera_rules import PDF_LINKS
from normalized import content_hash, validate_offer
from source_diagnostics import ReadError
from source_lifecycle import health_summary, validate_inventories
from sheets_normalized import prepare
from test_lifecycle_pipeline import reader
from test_mantera_lifecycle import apply, bundle, memory_and_client
from test_public_reward_sources import html

NOW = '2026-12-14T20:21:52+00:00'
CONFIG = {'id': mantera.SOURCE, 'name': mantera.PROGRAM, 'url': mantera.URL, 'mode': 'mantera'}


class IndependentResortTests(unittest.IsolatedAsyncioTestCase):
    async def collect_pages(self, overrides=None, limit=500):
        pages = {
            mantera.URL: ReadError('access_challenge', status=200),
            hotel.URL: html('mantera-congress.html'),
            partners.ROSTER_URL: ReadError('access_challenge', status=200),
            partners.RESORT_URL: html('mantera-resort-independent.html'),
            **(overrides or {}),
        }
        reads = []

        @asynccontextmanager
        async def public_source(browser, url):
            async def read(requested):
                self.assertEqual(requested, url)
                reads.append(requested)
                value = pages.get(requested, ReadError('http_503', status=503))
                if isinstance(value, BaseException):
                    raise value
                return value
            yield SimpleNamespace(browser=browser, deadline=float('inf'), read=read, read_pdf=read)

        with patch.object(collector, 'PublicSource', public_source), \
                patch('public_transport.PublicSource', public_source), redirect_stdout(io.StringIO()):
            report, rows = await collector.one(object(), CONFIG, NOW, limit)
        return {'schema_version': 2, 'run_id': 'test-only:independent-resort', 'observed_at': NOW,
                'sources': [report], 'records': rows}, reads

    async def test_roster_denial_preserves_resort_records_and_reader(self):
        payload, reads = await self.collect_pages()
        report, rows = payload['sources'][0], payload['records']
        self.assertEqual((report['status'], len(rows)), ('partial', 18))
        resort_rows = [r for r in rows if r['source_url'] == partners.RESORT_URL]
        self.assertEqual(len(resort_rows), 17)
        self.assertEqual(sum(r['partner_name'] == hotel.NAME for r in rows), 1)
        self.assertTrue(all(r['native_id'].startswith('resort-partner:') for r in resort_rows))
        self.assertTrue(all(not r['native_id'].startswith(('tier:', 'public-partner:')) for r in rows))
        self.assertEqual(reads.count(partners.RESORT_URL), 1)
        self.assertEqual(reads.count(partners.ROSTER_URL), 1)
        self.assertNotIn('mantera_public_inventory', report)
        self.assertNotIn(mantera.SOURCE, validate_inventories(payload))
        health = health_summary(payload)[0]
        self.assertEqual((health['healthy'], health['inventory_complete'], health['blocking']), (False, False, False))
        for values in prepare(payload)['parser_offers']:
            view, reason = reader(values, NOW[:10])
            self.assertIsNone(reason)
            self.assertIsNotNone(view)

    async def test_independent_refresh_preserves_old_faq_and_roster_rows(self):
        memory, client = memory_and_client(bundle('2026-12-06T10:00:00+00:00'))
        before = copy.deepcopy(memory.tabs['parser_offers']['values'])
        payload, _ = await self.collect_pages()
        self.assertEqual(len(payload['records']), 18)
        apply(memory, client, payload)
        after = {row[0]: row for row in memory.tabs['parser_offers']['values'][1:]}
        for row in before[1:]:
            if row[0] != partners.record_id('hotel:mantera-resort-congress'):
                self.assertEqual(after[row[0]], row)

    async def test_successful_original_pair_keeps_ids_and_reads_resort_once(self):
        payload, reads = await self.collect_pages({
            mantera.URL: html('mantera-faq.html'),
            partners.ROSTER_URL: html('mantera-partners.html'),
            partners.RESORT_URL: html('mantera-redemption.html'),
        })
        self.assertEqual(payload['sources'][0]['status'], 'ok')
        self.assertEqual({row['id'] for row in payload['records']}, {row['id'] for row in bundle(NOW)['records']})
        self.assertEqual(reads.count(partners.RESORT_URL), 1)
        self.assertTrue(health_summary(payload)[0]['inventory_complete'])

    async def test_resort_denial_does_not_retry_it_or_invent_fallback(self):
        payload, reads = await self.collect_pages({partners.RESORT_URL: ReadError('access_challenge', status=200)})
        self.assertEqual([row['native_id'] for row in payload['records']], ['hotel:mantera-resort-congress'])
        self.assertEqual(reads.count(partners.RESORT_URL), 1)
        self.assertNotIn(partners.ROSTER_URL, reads)
        self.assertEqual(payload['sources'][0]['errors'][-1]['phase'], 'public_partner_inventory')
        self.assertEqual(payload['sources'][0]['errors'][-1]['url'], partners.RESORT_URL)

    async def test_independent_records_still_obey_the_source_limit(self):
        payload, _ = await self.collect_pages(limit=17)
        self.assertEqual(payload['records'], [])
        self.assertEqual(payload['sources'][0]['status'], 'failed')
        self.assertEqual(payload['sources'][0]['errors'][-1]['reason'], 'mantera_record_limit')

    async def test_document_refusal_does_not_switch_to_another_publication(self):
        congress = html('mantera-congress.html') + '<a href="' + PDF_LINKS[hotel.URL] + '">Условия Программы лояльности</a>'
        payload, reads = await self.collect_pages({
            hotel.URL: congress,
            PDF_LINKS[partners.RESORT_URL]: ReadError('access_challenge', status=200),
        })
        self.assertEqual(len(payload['records']), 18)
        self.assertEqual([url for url in reads if url in PDF_LINKS.values()], [PDF_LINKS[partners.RESORT_URL]])
        error = payload['sources'][0]['errors'][-1]
        self.assertEqual((error['phase'], error['category']), ('published_programme_rules', 'access_denied'))

    async def test_unlinked_documents_are_not_read(self):
        soup = BeautifulSoup(html('mantera-resort-independent.html'), 'html.parser')
        soup.select_one('.content-download-list').decompose()
        payload, reads = await self.collect_pages({partners.RESORT_URL: str(soup)})
        self.assertEqual(len(payload['records']), 18)
        self.assertFalse(any(url in PDF_LINKS.values() for url in reads))


class ResortProjectionTests(unittest.TestCase):
    def test_own_participation_date_controls_the_reader_period_and_status(self):
        for date_text, start, status in (
            ('01.01.2027', '2027-01-01', 'Ещё не началось'),
            ('13.12.2026', '2026-12-13', 'Срок не указан'),
            ('14.12.2026', '2026-12-14', 'Срок не указан'),
        ):
            with self.subTest(participation=date_text):
                soup = BeautifulSoup(html('mantera-resort-independent.html'), 'html.parser')
                soup.select_one('.filter-card-about span').string = 'участник с ' + date_text
                row = resort.parse(str(soup), NOW)[0]
                self.assertEqual(row['valid_from'], start)
                self.assertEqual(row['observed_at'], NOW)
                report = dict(source_id=mantera.SOURCE, name=mantera.PROGRAM, root=resort.URL,
                              status='partial', normalized=1, discovered=1, failed=1,
                              coverage='test-only:participation-date', region=None,
                              errors=[{'reason': 'test_only'}], observed_at=NOW)
                payload = dict(schema_version=2, run_id='test-only:participation-date',
                               observed_at=NOW, sources=[report], records=[row])
                view, reason = reader(prepare(payload)['parser_offers'][0], NOW[:10])
                self.assertIsNone(reason)
                self.assertEqual(view[6], 'с ' + start)
                self.assertEqual(view[12], status)

    def test_invalid_participation_date_fails_closed(self):
        soup = BeautifulSoup(html('mantera-resort-independent.html'), 'html.parser')
        soup.select_one('.filter-card-about span').string = 'участник с 31.02.2027'
        with self.assertRaises(ValueError):
            resort.parse(str(soup), NOW)

    def test_only_named_redemption_hotels_receive_numeric_rates(self):
        rows = resort.parse(html('mantera-resort-independent.html'), NOW, exclude_congress=True)
        self.assertEqual(len(rows), 17)
        for row in rows:
            validate_offer(row)
            fields = resort.source_fields(row['details']['public_reward_evidence'])
            confirmed = row['partner_name'] in partners.REDEMPTION_ALIASES.values()
            self.assertEqual([term['value'] for term in fields['terms'] if term['kind'] == 'redeem_points'],
                             ['20', '20', '30', '40', '50'] if confirmed else [])
            if not confirmed:
                self.assertEqual([term['kind'] for term in fields['terms']], ['partner_privilege'])
                self.assertNotIn('%', row['benefit_text'])
                self.assertIn('отдельно не подтверждены', row['conditions_text'])

    def test_congress_participation_is_retained_when_own_hotel_page_is_absent(self):
        rows = resort.parse(html('mantera-resort-independent.html'), NOW)
        self.assertEqual(len(rows), 18)
        self.assertEqual(sum(row['partner_name'] == 'Mantera Resort & Congress 5*' for row in rows), 1)

    def test_unknown_redemption_alias_does_not_inherit_three_hotel_rates(self):
        raw = html('mantera-resort-independent.html').replace('Долина 960, Кортьярд и Марриотт', 'Новый Марриотт другой город')
        rows = resort.parse(raw, NOW)
        for row in rows:
            fields = resort.source_fields(row['details']['public_reward_evidence'])
            self.assertEqual([term['kind'] for term in fields['terms']], ['partner_privilege'])
            self.assertIn('Новый Марриотт другой город', row['conditions_text'])

    def test_participant_dom_ownership_and_duplicates(self):
        raw = html('mantera-resort-independent.html')
        expected = {row['id'] for row in resort.parse(raw, NOW)}
        self.assertEqual({row['id'] for row in resort.parse(raw + '<footer><h4>Фальшивый Марриотт</h4></footer>', NOW)}, expected)
        for change in ('duplicate_card', 'missing_membership', 'duplicate_block'):
            soup = BeautifulSoup(raw, 'html.parser')
            block = soup.select_one('.filter-cards-carousel')
            if change == 'duplicate_card':
                block.append(copy.copy(block.select_one('.filter-card')))
            elif change == 'missing_membership':
                block.select_one('.filter-card-about span').decompose()
            else:
                block.insert_after(copy.copy(block))
            with self.assertRaises(ValueError):
                resort.parse(str(soup), NOW)

    def test_rehash_cannot_change_identity_scope_or_document_link(self):
        row = resort.parse(html('mantera-resort-independent.html'), NOW)[0]
        for field, value in [('source_url', partners.ROSTER_URL), ('partner_name', 'Сочи Марриотт Красная Поляна 5*'),
                             ('benefit_text', 'Оплата бонусами до 50%'), ('native_id', 'tier:Гость')]:
            damaged = copy.deepcopy(row)
            damaged[field] = value
            damaged['content_sha256'] = content_hash(damaged)
            with self.assertRaises(ValueError):
                validate_offer(damaged)
        damaged = copy.deepcopy(row)
        damaged['details'].update(document_sha256='0' * 64, public_aliases=['https://other.invalid/doc.pdf'],
                                  discovery_label='test', extraction_method='test')
        damaged['content_sha256'] = content_hash(damaged)
        with self.assertRaisesRegex(ValueError, 'document_evidence_mismatch'):
            validate_offer(damaged)


if __name__ == '__main__':
    unittest.main()
