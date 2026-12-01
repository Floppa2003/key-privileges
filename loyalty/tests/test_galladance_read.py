"""Production timeout replay followed by the reviewed GallaDance article."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from collect_normalized import one
from source_diagnostics import ReadError

CFG = next(c for c in json.loads((BASE/'sources_normalized.json').read_text()) if c['id']=='af_galladance')
RAW = (BASE/'tests/fixtures_live/galladance-aeroflot-20261201.html').read_text()
NOW = '2026-12-01T15:18:35.965156+00:00'


class GalladanceRead(unittest.IsolatedAsyncioTestCase):
    async def replay(self, *responses, cfg=CFG, final_url=CFG['url']):
        calls = []
        replies = iter(responses)
        class Client:
            page = SimpleNamespace(url=final_url)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def read(self, url, *, render=False):
                calls.append((url, render))
                value = next(replies)
                if isinstance(value, Exception): raise value
                return value
        with patch('collect_normalized.PublicSource', return_value=Client()):
            report,rows = await one(object(),cfg,NOW,500)
        return report,rows,calls

    async def test_production_timeout_then_real_scoped_detail(self):
        for timeout in (BrowserTimeout('APIRequestContext.fetch: Timeout 20000ms exceeded'), TimeoutError()):
            report,rows,calls = await self.replay(timeout, RAW)
            self.assertEqual(calls, [(CFG['url'],False),(CFG['url'],True)])
            self.assertEqual(report['status'],'ok')
            self.assertEqual(report['errors'],[])
            self.assertEqual(rows[0]['id'],'95a9c3662c7ec811ead90559d353629794392f1a0160e5580ba2086bfde932e7')
            self.assertIn('потраченные 50 рублей',' '.join(rows[0]['conditions_text'].split()))
            self.assertEqual([a['method'] for a in report['read_attempts']],['static_http','browser_navigation'])
            self.assertEqual(report['read_attempts'][0]['error']['error_type'],'TimeoutError')

    async def test_both_failed_or_destination_changed_stays_blocking(self):
        for fallback,final_url in ((ReadError('http_403',status=403),CFG['url']),
                                   (RAW,'https://www.galladance.com/')):
            report,rows,calls = await self.replay(BrowserTimeout('timeout'),fallback,final_url=final_url)
            self.assertEqual(len(calls),2)
            self.assertEqual((report['status'],rows),('failed',[]))
            self.assertEqual(len(report['read_attempts']),2)
            self.assertTrue(report['errors'])

    async def test_non_timeout_refusals_parse_failures_and_other_routes_have_no_fallback(self):
        for failure in (ReadError('http_401',status=401),ReadError('http_403',status=403),
                        ReadError('http_407',status=407),ReadError('http_429',status=429),
                        ReadError('access_challenge'),RuntimeError('robots_disallow'),
                        BrowserError('net::ERR_CERT_AUTHORITY_INVALID'),'<html></html>'):
            report,rows,calls = await self.replay(failure)
            self.assertEqual(calls,[(CFG['url'],False)])
            self.assertEqual((report['status'],rows),('failed',[]))
        report,rows,calls = await self.replay(TimeoutError(),cfg=dict(CFG,id='af_x5_rules'))
        self.assertEqual(len(calls),1)
        self.assertEqual(rows,[])

    async def test_static_success_requires_no_navigation(self):
        report,rows,calls = await self.replay(RAW)
        self.assertEqual(len(rows),1)
        self.assertEqual(calls,[(CFG['url'],False)])
        self.assertEqual(report['read_attempts'],[{'method':'static_http','status':'received'}])
