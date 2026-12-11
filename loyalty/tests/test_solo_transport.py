"""Anonymous SOLO API reads: a narrow catalog POST, locale and useful failures."""
import hashlib
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parents[1]))
from public_transport import PublicSource
from source_diagnostics import ReadError, error_record


ROOT = 'https://bankofgeorgia.ge/en/offers-hub/catalog/solo?productId=3'
API = ('https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offers'
       '?productId=3&pageInfo=true&pageNumber=0&pageSize=20')


class SoloTransportTests(unittest.IsolatedAsyncioTestCase):
    def client(self, url=API, body='{"code":0,"result":{"offers":[]}}'):
        response = SimpleNamespace(url=url, status=200, headers={},
                                   text=AsyncMock(return_value=body),
                                   json=AsyncMock(side_effect=lambda: json.loads(body)))
        client = PublicSource(None, ROOT)
        client.request_interval = 0
        client.context = SimpleNamespace(request=SimpleNamespace(fetch=AsyncMock(return_value=response)))
        return client

    async def test_observed_read_only_solo_catalog_post_reaches_public_api(self):
        client = self.client()
        result = await client.json(API, method='POST', data={}, language='en')
        self.assertEqual(result, {'code': 0, 'result': {'offers': []}})
        client.context.request.fetch.assert_awaited_once_with(
            API, timeout=20000, method='POST', data={}, headers={'Accept-Language': 'en'})

    async def test_catalog_post_cannot_change_product_scope_or_send_operations(self):
        cases = [
            (API.replace('productId=3', 'productId=4'), {}),
            (API + '&activate=true', {}),
            (API + '&productId=3', {}),
            (API.replace('get-offers', 'activate-offer'), {}),
            (API.replace('pageNumber=0', 'pageNumber=-1'), {}),
            (API.replace('pageSize=20', 'pageSize=5000'), {}),
            (API, {'activate': True}),
            (API, '{}'),
        ]
        for url, data in cases:
            with self.subTest(url=url, data=data):
                client = self.client(url)
                with self.assertRaisesRegex(RuntimeError, 'non_catalog_post_refused'):
                    await client.json(url, method='POST', data=data)
                client.context.request.fetch.assert_not_awaited()

    async def test_source_owned_cms_get_has_explicit_language(self):
        url = 'https://www.solo.ge/api/debit-cards/pages/641db04d62f905f77cca2b97'
        client = self.client(url, '{"data":{"packages":{}}}')
        client.host = 'www.solo.ge'
        result = await client.json(url, language='en')
        self.assertEqual(result, {'data': {'packages': {}}})
        self.assertEqual(client.context.request.fetch.await_args.kwargs['headers'], {'Accept-Language': 'en'})

    async def test_reviewed_card_catalogues_reach_api_without_broadening_scope(self):
        # These are the requests emitted by the current public catalogue, after
        # resolving the two obsolete Visa deep-link selectors via get-categories.
        queries = [
            'productId=3%3B13&categoryId=12&brandId=133882%3B134068%3B134149%3B134125%3B133723%3B134171%3B134074%3B133986%3B134204',
            'productId=3%3B10&categoryId=12&brandId=134167%3B133800%3B134072%3B133802%3B123028%3B134070%3B134189%3B134169%3B134147%3B133995',
            'productId=8&categoryId=109',
            'productId=9&categoryId=109',
            'productId=10&categoryId=109',
        ]
        prefix = 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offers?'
        for query in queries:
            url = prefix + query + '&pageInfo=true&pageNumber=0&pageSize=20'
            with self.subTest(query=query):
                client = self.client(url)
                self.assertEqual(await client.json(url, method='POST', data={}, language='en'),
                                 {'code': 0, 'result': {'offers': []}})
                self.assertEqual(client.context.request.fetch.await_count, 1)

    async def test_card_catalogue_post_rejects_unknown_legacy_or_widened_filters(self):
        prefix = 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offers?'
        for query in ('productId=13', 'productId=3%3B13&categoryId=12',
                      'productId=8&categoryId=12', 'productId=10&categoryId=109&activate=true',
                      'productCode=VISA_CREDIT_PLATINUM&categories=109',
                      'productId=8&categoryId=109&categoryId=109'):
            url = prefix + query + '&pageInfo=true&pageNumber=0&pageSize=20'
            with self.subTest(query=query):
                client = self.client(url)
                with self.assertRaisesRegex(RuntimeError, 'non_catalog_post_refused'):
                    await client.json(url, method='POST', data={}, language='en')
                client.context.request.fetch.assert_not_awaited()

    async def test_invalid_language_never_reaches_network(self):
        client = self.client()
        with self.assertRaisesRegex(ValueError, 'invalid_source_language'):
            await client.json(API, language='en\r\nAuthorization: private')
        client.context.request.fetch.assert_not_awaited()

    async def test_non_json_success_keeps_response_fingerprint_in_diagnostic(self):
        body = '<html><title>Temporary maintenance</title><p>Try later</p></html>'
        client = self.client(body=body)
        with self.assertRaises(ReadError) as caught:
            await client.json(API)
        diagnostic = error_record(caught.exception, 'catalog', API)
        self.assertEqual(diagnostic['reason'], 'source_invalid_json')
        self.assertEqual(diagnostic['http_status'], 200)
        self.assertEqual(diagnostic['response_sha256'], hashlib.sha256(body.encode()).hexdigest())
        self.assertEqual(diagnostic['response_bytes'], len(body.encode()))
        self.assertNotIn(body, str(diagnostic))
        self.assertEqual(client.context.request.fetch.await_count, 1)


if __name__ == '__main__':
    unittest.main()
