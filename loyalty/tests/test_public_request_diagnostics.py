"""Keep the failing public API endpoint and a bounded network cause."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout
from public_transport import PublicSource
from source_diagnostics import error_record

SOURCE = 'https://gorodtroika.ru/bonus-plus/coupons'
REQUEST = 'https://gorodtroika.ru/api/system/regions?region_id=1&hint=PRIVATE_VALUE#PRIVATE_FRAGMENT'
PRIVATE_LOG = '\nCall log:\n  - GET https://private.test/?token=PRIVATE_TOKEN\n  - authorization: Bearer PRIVATE_TOKEN'


class NetworkCauseTests(unittest.TestCase):
    def test_api_request_first_line_has_only_a_known_network_reason(self):
        cases = (
            ('getaddrinfo EAI_AGAIN private.test', 'dns_temporary_failure', 'transport'),
            ('getaddrinfo ENOTFOUND private.test', 'dns_name_not_found', 'transport'),
            ('read ECONNRESET', 'connection_reset', 'transport'),
            ('connect ECONNREFUSED 127.0.0.1:443', 'connection_refused', 'transport'),
            ('connect ETIMEDOUT 127.0.0.1:443', 'connection_timed_out', 'timeout'),
            ('socket hang up', 'connection_closed', 'transport'),
            ('Client network socket disconnected before secure TLS connection was established',
             'tls_connection_closed', 'transport'),
            ('unable to verify the first certificate', 'certificate_verification_failed', 'tls_verification'),
            ('self-signed certificate in certificate chain', 'certificate_self_signed_chain', 'tls_verification'),
            ('CERT_HAS_EXPIRED', 'certificate_expired', 'tls_verification'),
        )
        for detail, reason, category in cases:
            with self.subTest(detail=detail):
                row = error_record(BrowserError('APIRequestContext.fetch: ' + detail + PRIVATE_LOG), 'source', SOURCE)
                self.assertEqual((row['reason'], row['category']), (reason, category))
                for private in ('PRIVATE_TOKEN', 'private.test', 'Bearer'):
                    self.assertNotIn(private, json.dumps(row))

    def test_call_log_and_url_cannot_supply_a_network_cause(self):
        messages = (
            'APIRequestContext.fetch: unknown failure\nCall log:\n  - GET https://private.test/?hint=getaddrinfo EAI_AGAIN',
            'APIRequestContext.fetch: unknown failure\nCall log:\n  - GET https://private.test/?hint=ERR_CONNECTION_RESET',
            'APIRequestContext.fetch: request failed for https://private.test/?hint=ERR_CONNECTION_RESET',
            'APIRequestContext.fetch: request failed for https://private.test/?hint=socket hang up',
            'APIRequestContext.fetch: request failed for https://private.test/?hint=getaddrinfo EAI_AGAIN',
            'APIRequestContext.fetch: ERR_PRIVATE_TOKEN',
            'Page.goto: request failed for https://private.test/?hint=ERR_CONNECTION_RESET',
        )
        for message in messages:
            with self.subTest(message=message):
                row = error_record(BrowserError(message), 'source', SOURCE)
                self.assertEqual((row['reason'], row['category']), ('Error', 'unknown'))
                self.assertNotIn('private.test', json.dumps(row))
                self.assertNotIn('PRIVATE_TOKEN', json.dumps(row))

    def test_chromium_error_at_start_retains_its_classification(self):
        row = error_record(BrowserError('Page.goto: net::ERR_CONNECTION_RESET at https://private.test/' + PRIVATE_LOG), 'source')
        self.assertEqual((row['reason'], row['category']), ('ERR_CONNECTION_RESET', 'transport'))


class PublicRequestPathTests(unittest.IsolatedAsyncioTestCase):
    def client(self, *, status=200, body='{}', request_error=None, body_error=None):
        response = SimpleNamespace(url=REQUEST, status=status, headers={},
                                   text=AsyncMock(side_effect=body_error, return_value=body))
        client = PublicSource(None, SOURCE)
        client.request_interval = 0
        client.context = SimpleNamespace(request=SimpleNamespace(
            fetch=AsyncMock(side_effect=request_error, return_value=response)))
        return client

    async def failure(self, client, method='json'):
        with patch('public_transport.asyncio.sleep', new=AsyncMock()):
            try:
                await getattr(client, method)(REQUEST)
            except Exception as exc:
                return exc, error_record(exc, 'source', SOURCE)
        self.fail('expected a failed public read')

    def assert_endpoint(self, row):
        self.assertEqual(row['path'], '/bonus-plus/coupons')
        self.assertEqual(row.get('request_path'), '/api/system/regions')
        for private in ('PRIVATE_VALUE', 'PRIVATE_FRAGMENT', 'PRIVATE_TOKEN', 'private.test', 'Bearer', 'region_id'):
            self.assertNotIn(private, json.dumps(row))

    async def test_fetch_failures_preserve_actual_endpoint_and_retry_policy(self):
        for detail, reason, attempts in (
            ('socket hang up', 'connection_closed', 1),
            ('Client network socket disconnected before secure TLS connection was established', 'tls_connection_closed', 1),
            ('getaddrinfo EAI_AGAIN private.test', 'dns_temporary_failure', 3),
        ):
            with self.subTest(detail=detail):
                original = BrowserError('APIRequestContext.fetch: ' + detail + PRIVATE_LOG)
                client = self.client(request_error=original)
                caught, row = await self.failure(client)
                self.assertIs(caught, original)
                self.assertEqual((row['reason'], row.get('operation')), (reason, 'public_request'))
                self.assertEqual(client.context.request.fetch.await_count, attempts)
                self.assert_endpoint(row)

    async def test_node_reset_recovers_regions_without_mutating_request(self):
        regions = {'elements': [{'id': 1, 'name': 'Москва'}]}
        client = self.client(body=json.dumps(regions))
        fetch = client.context.request.fetch
        fetch.side_effect = [BrowserError('APIRequestContext.fetch: read ECONNRESET' + PRIVATE_LOG + '\n  - ← 200 OK'),
                             fetch.return_value]
        with patch('public_transport.asyncio.sleep', new=AsyncMock()):
            data = await client.json(REQUEST)
        self.assertEqual(data, regions)
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(fetch.await_args_list[0], fetch.await_args_list[1])
        self.assertEqual(fetch.await_args_list[0].args, (REQUEST,))
        self.assertEqual(fetch.await_args_list[0].kwargs,
                         {'timeout': 20000, 'method': 'GET', 'data': None, 'headers': {}})

    async def test_node_reset_exhaustion_keeps_three_attempts_and_last_error(self):
        failures = [BrowserError('APIRequestContext.fetch: read ECONNRESET' + PRIVATE_LOG) for _ in range(3)]
        client = self.client()
        fetch = client.context.request.fetch
        fetch.side_effect = [*failures, fetch.return_value]
        caught, row = await self.failure(client)
        self.assertIs(caught, failures[-1])
        self.assertEqual((row['reason'], row['category'], row.get('operation')),
                         ('connection_reset', 'transport', 'public_request'))
        self.assertEqual(fetch.await_count, 3)
        self.assertTrue(all(call == fetch.await_args_list[0] for call in fetch.await_args_list))
        self.assert_endpoint(row)

    async def test_other_network_errors_and_call_log_markers_do_not_retry(self):
        messages = (
            'APIRequestContext.fetch: Client network socket disconnected before secure TLS connection was established',
            'APIRequestContext.fetch: unable to verify the first certificate',
            'APIRequestContext.fetch: CERT_HAS_EXPIRED',
            'APIRequestContext.fetch: socket hang up',
            'APIRequestContext.fetch: connect ECONNREFUSED 127.0.0.1:443',
            'APIRequestContext.fetch: unknown failure\nCall log:\n  - GET https://private.test/?hint=getaddrinfo EAI_AGAIN',
            'APIRequestContext.fetch: unknown failure\nCall log:\n  - GET https://private.test/?hint=net::ERR_CONNECTION_RESET',
            'APIRequestContext.fetch: request failed for https://private.test/?hint=net::ERR_CONNECTION_RESET',
            'APIRequestContext.fetch: request failed for https://private.test/?hint=read ECONNRESET',
            'Page.goto: unknown failure\nCall log:\n  - GET https://private.test/?hint=net::ERR_CONNECTION_RESET',
        )
        for message in messages:
            with self.subTest(message=message):
                original = BrowserError(message)
                client = self.client(request_error=original)
                caught, row = await self.failure(client)
                self.assertIs(caught, original)
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_endpoint(row)

    async def test_http_access_refusal_and_rate_limit_are_not_retried(self):
        for status in (403, 429):
            with self.subTest(status=status):
                client = self.client(status=status, body='PRIVATE_TOKEN')
                _, row = await self.failure(client)
                self.assertEqual(row.get('http_status'), status)
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_endpoint(row)

    async def test_refusal_headers_prevent_retry_when_body_resets_or_times_out(self):
        for status in (403, 429):
            for failure_type, detail in ((BrowserError, 'read ECONNRESET'),
                                         (BrowserTimeout, 'Timeout 20000ms exceeded.')):
                with self.subTest(status=status, failure_type=failure_type):
                    original = failure_type('APIRequestContext.fetch: ' + detail + PRIVATE_LOG
                                            + f'\n  - ← {status} Refused\n  - set-cookie: PRIVATE_TOKEN')
                    client = self.client(request_error=original)
                    caught, row = await self.failure(client)
                    self.assertIs(caught, original)
                    self.assertEqual(client.context.request.fetch.await_count, 1)
                    self.assertEqual(row.get('http_status'), status)
                    if status == 429:
                        self.assertEqual(row['category'], 'rate_limited')
                        self.assertEqual(row['reason'], 'connection_reset' if failure_type is BrowserError else 'TimeoutError')
                    self.assert_endpoint(row)

    async def test_url_or_header_value_cannot_supply_a_refusal_status(self):
        for line in ('  - GET https://private.test/?hint=← 403',
                     '  - x-note: ← 403 Forbidden'):
            with self.subTest(line=line):
                original = BrowserError('APIRequestContext.fetch: read ECONNRESET' + PRIVATE_LOG + '\n' + line)
                client = self.client(request_error=original)
                _, row = await self.failure(client)
                self.assertEqual(client.context.request.fetch.await_count, 3)
                self.assertNotIn('http_status', row)
                self.assert_endpoint(row)

    async def test_response_body_failure_keeps_endpoint_and_status(self):
        for method in ('read', 'json'):
            with self.subTest(method=method):
                original = BrowserError('APIResponse.text: failed' + PRIVATE_LOG)
                client = self.client(body_error=original)
                caught, row = await self.failure(client, method)
                self.assertIs(caught, original)
                self.assertEqual((row.get('operation'), row.get('http_status')), ('response_body', 200))
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_endpoint(row)

    async def test_rate_limit_category_survives_response_body_failure(self):
        for method in ('read', 'json'):
            with self.subTest(method=method):
                original = BrowserError('APIResponse.text: failed' + PRIVATE_LOG)
                client = self.client(status=429, body_error=original)
                caught, row = await self.failure(client, method)
                self.assertIs(caught, original)
                self.assertEqual((row['category'], row.get('http_status'), row.get('operation')),
                                 ('rate_limited', 429, 'response_body'))
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_endpoint(row)

    async def test_http_failure_keeps_endpoint_without_publishing_body(self):
        for method in ('read', 'json'):
            with self.subTest(method=method):
                client = self.client(status=503, body='upstream PRIVATE_TOKEN')
                _, row = await self.failure(client, method)
                self.assertEqual((row['reason'], row['category'], row.get('http_status')),
                                 ('http_503', 'upstream_unavailable', 503))
                self.assertEqual(client.context.request.fetch.await_count, 3)
                self.assert_endpoint(row)

    async def test_invalid_json_keeps_endpoint_and_fingerprint(self):
        client = self.client(body='{"PRIVATE_TOKEN":')
        _, row = await self.failure(client)
        self.assertEqual((row['reason'], row.get('http_status')), ('source_invalid_json', 200))
        self.assertEqual(len(row['response_sha256']), 64)
        self.assertEqual(client.context.request.fetch.await_count, 1)
        self.assert_endpoint(row)

    async def test_access_challenge_keeps_endpoint_without_retry(self):
        client = self.client(body='<title>Вы не робот?</title><form id="checkbox-captcha-form">PRIVATE_TOKEN</form>')
        _, row = await self.failure(client)
        self.assertEqual((row['reason'], row['category']), ('access_challenge', 'access_denied'))
        self.assertEqual(client.context.request.fetch.await_count, 1)
        self.assert_endpoint(row)


if __name__ == '__main__':
    unittest.main()
