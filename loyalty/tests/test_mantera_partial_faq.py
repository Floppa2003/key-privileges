"""A failed FAQ cannot discard independently observed Mantera page records."""
import copy
import io
import json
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
from source_diagnostics import ReadError
from source_lifecycle import health_summary, validate_inventories
from test_mantera_lifecycle import OLD, NEW, REMOVED, apply, bundle, memory_and_client
from test_public_reward_sources import html

CONFIG = {'id': mantera.SOURCE, 'name': mantera.PROGRAM, 'url': mantera.URL, 'mode': 'mantera'}


class ManteraPartialFaqTests(unittest.IsolatedAsyncioTestCase):
    async def collect_pages(self, overrides=None):
        pages = {
            mantera.URL: ReadError('access_challenge', status=200, body=html('mantera-smartcaptcha.html')),
            hotel.URL: html('mantera-congress.html'),
            partners.ROSTER_URL: html('mantera-partners.html'),
            partners.RESORT_URL: html('mantera-redemption.html'),
            **(overrides or {}),
        }
        reads = []

        @asynccontextmanager
        async def public_source(browser, url):
            async def read(requested):
                self.assertEqual(requested, url)
                reads.append(requested)
                value = pages[requested]
                if isinstance(value, Exception):
                    raise value
                return value

            yield SimpleNamespace(browser=browser, deadline=float('inf'), read=read)

        with patch.object(collector, 'PublicSource', public_source), \
                patch('public_transport.PublicSource', public_source), redirect_stdout(io.StringIO()):
            report, rows = await collector.one(object(), CONFIG, NEW, 500)
        payload = {'schema_version': 2, 'run_id': 'test-only:partial-faq', 'observed_at': NEW,
                   'sources': [report], 'records': rows}
        return payload, reads

    async def test_faq_challenge_preserves_independent_records_and_partial_health(self):
        payload, reads = await self.collect_pages()
        report, rows = payload['sources'][0], payload['records']
        self.assertEqual((report['status'], report['normalized'], report['failed']), ('partial', 11, 1))
        self.assertEqual(report['coverage'].split(';')[0], 'FAQ_unavailable')
        self.assertEqual(len(rows), 11)
        self.assertEqual(rows[0]['native_id'], 'hotel:mantera-resort-congress')
        self.assertTrue(all(not row['native_id'].startswith('tier:') for row in rows))
        self.assertEqual(set(reads), {mantera.URL, hotel.URL, partners.ROSTER_URL, partners.RESORT_URL})
        self.assertEqual(len(reads), 4)
        error = report['errors'][0]
        self.assertEqual((error['phase'], error['path'], error['reason']), ('faq', '/faq', 'access_challenge'))
        self.assertEqual((error['category'], error['error_type'], error['http_status']),
                         ('access_denied', 'ReadError', 200))
        self.assertEqual(len(error['response_sha256']), 64)
        self.assertTrue(error['exception_chain'])
        self.assertNotIn(mantera.SOURCE, validate_inventories(payload))
        health = health_summary(payload)[0]
        self.assertFalse(health['healthy'])
        self.assertFalse(health['inventory_complete'])
        self.assertFalse(health['blocking'])

    async def test_faq_parse_failure_preserves_independent_records(self):
        payload, _ = await self.collect_pages({mantera.URL: '<html><title>FAQ</title></html>'})
        report = payload['sources'][0]
        self.assertEqual((report['status'], report['normalized']), ('partial', 11))
        self.assertEqual(report['errors'][0]['reason'], 'content_faq_evidence')
        self.assertEqual(report['errors'][0]['category'], 'extraction')

    async def test_all_component_failures_remain_failed_without_inventory(self):
        payload, reads = await self.collect_pages({
            hotel.URL: ReadError('http_503', status=503),
            partners.RESORT_URL: ReadError('access_challenge', status=200),
        })
        report = payload['sources'][0]
        self.assertEqual((report['status'], report['normalized'], report['failed']), ('failed', 0, 3))
        self.assertEqual(payload['records'], [])
        self.assertEqual(reads.count(partners.RESORT_URL), 1)
        self.assertNotIn(partners.ROSTER_URL, reads)
        self.assertNotIn('mantera_public_inventory', report)
        self.assertNotIn(mantera.SOURCE, validate_inventories(payload))
        self.assertTrue(health_summary(payload)[0]['blocking'])

    async def test_partial_refresh_keeps_old_tiers_and_missing_partner_untouched(self):
        memory, client = memory_and_client(bundle(OLD))
        before = copy.deepcopy(memory.tabs['parser_offers']['values'])
        soup = BeautifulSoup(html('mantera-partners.html'), 'html.parser')
        listing = soup.select_one('.accordion__item-content ul')
        next(node for node in listing.find_all('li', recursive=False)
             if node.get_text(' ', strip=True) == REMOVED).decompose()
        payload, _ = await self.collect_pages({partners.ROSTER_URL: str(soup)})
        self.assertEqual(len(payload['records']), 10)
        changes = apply(memory, client, payload)
        self.assertEqual(len(changes), 10)
        after = {row[0]: row for row in memory.tabs['parser_offers']['values'][1:]}
        removed_id = partners.record_id(partners.native_id(REMOVED))
        for row in before[1:]:
            evidence = json.loads(row[20])['public_reward_evidence']
            if evidence.get('tier') or row[0] == removed_id:
                self.assertEqual(after[row[0]], row)
        for row in changes:
            self.assertEqual(after[row[0]][22], NEW)
        self.assertFalse(any('_lifecycle' in json.loads(row[20]) for row in after.values()))


if __name__ == '__main__':
    unittest.main()
