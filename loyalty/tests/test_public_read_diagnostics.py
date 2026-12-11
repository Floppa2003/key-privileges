"""Public read failures retain a safe stack and cannot be replaced by cleanup."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from playwright.async_api import Error as BrowserError
from public_transport import PublicSource
from source_diagnostics import ReadError, error_record
import solo_visa_services

URL = 'https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id=15369'
SECRET = 'Bearer PRIVATE_TOKEN https://private.test/?token=PRIVATE_TOKEN'


class PublicReadDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def client(self, *, request_error=None, body_error=None):
        response = SimpleNamespace(url=URL, status=200, headers={},
                                   text=AsyncMock(side_effect=body_error, return_value='{}'))
        client = PublicSource(None, URL)
        client.request_interval = 0
        client.context = SimpleNamespace(request=SimpleNamespace(
            fetch=AsyncMock(side_effect=request_error, return_value=response)))
        return client

    async def failure(self, operation):
        try:
            await operation()
        except Exception as exc:
            return exc, error_record(exc, 'visa_services_tbilisi', URL)
        self.fail('expected a failed public read')

    def assert_safe_chain(self, row, key='exception_chain'):
        chain = row.get(key, [])
        self.assertTrue(chain, row)
        self.assertLessEqual(len(chain), 3)
        for item in chain:
            self.assertTrue(item['type'])
            self.assertLessEqual(len(item['frames']), 8)
            for frame in item['frames']:
                self.assertEqual(set(frame), {'file', 'line', 'function'})
                self.assertNotIn('/', frame['file'])
                self.assertNotIn('\\', frame['file'])
        serialized = json.dumps(row)
        for private in ('PRIVATE_TOKEN', 'private.test', 'Bearer', '/workspace/'):
            self.assertNotIn(private, serialized)

    async def test_unknown_request_keeps_type_stage_stack_without_new_retries(self):
        for failure_type in (BrowserError, Exception):
            with self.subTest(failure_type=failure_type):
                failure = failure_type('APIRequestContext.fetch: ' + SECRET)
                client = self.client(request_error=failure)
                caught, row = await self.failure(lambda: client.json(URL, language='en'))
                self.assertIs(caught, failure)
                self.assertEqual(row.get('operation'), 'public_request')
                self.assertEqual(row['category'], 'unknown')
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_safe_chain(row)

    async def test_response_text_failure_has_body_stage_and_http_status(self):
        for method in ('read', 'json'):
            with self.subTest(method=method):
                failure = BrowserError('APIResponse.text: ' + SECRET)
                client = self.client(body_error=failure)
                caught, row = await self.failure(lambda: getattr(client, method)(URL))
                self.assertIs(caught, failure)
                self.assertEqual(row.get('operation'), 'response_body')
                self.assertEqual(row.get('http_status'), 200)
                self.assertEqual(row['category'], 'unknown')
                self.assertEqual(client.context.request.fetch.await_count, 1)
                self.assert_safe_chain(row)

    async def test_known_dns_failure_retains_classification_and_three_attempts(self):
        failure = BrowserError('APIRequestContext.fetch: getaddrinfo EAI_AGAIN ' + SECRET)
        client = self.client(request_error=failure)
        with patch('public_transport.asyncio.sleep', new=AsyncMock()):
            caught, row = await self.failure(lambda: client.json(URL))
        self.assertIs(caught, failure)
        self.assertEqual((row['reason'], row['category']), ('dns_temporary_failure', 'transport'))
        self.assertEqual(client.context.request.fetch.await_count, 3)
        self.assertEqual(row.get('operation'), 'public_request')
        self.assert_safe_chain(row)

    def test_unknown_error_chain_is_bounded_and_never_uses_message_as_a_code(self):
        def fail(depth):
            if depth:
                return fail(depth - 1)
            raise BrowserError('privatecredential')
        previous = None
        for _ in range(5):
            try:
                fail(12)
            except BrowserError as exc:
                exc.__cause__ = previous
                previous = exc
        row = error_record(previous, 'read')
        self.assertEqual((row['reason'], row['category']), ('Error', 'unknown'))
        self.assertNotIn('privatecredential', json.dumps(row))
        self.assert_safe_chain(row)
        self.assertEqual(len(row['exception_chain']), 3)
        self.assertEqual(len(row['exception_chain'][0]['frames']), 8)

    async def service_failure(self, primary_factory=None, *, open_failure=False):
        class Child:
            def __init__(self, *args):
                pass

            async def __aenter__(self):
                if open_failure:
                    raise BrowserError('Context open: ' + SECRET)
                return self

            async def read(self, url):
                if primary_factory:
                    raise primary_factory()
                return '<html>read completed</html>'

            async def __aexit__(self, *args):
                raise BrowserError('Context close: ' + SECRET)

        report = {'errors': []}
        with patch('public_transport.PublicSource', Child):
            rows, coverage = await solo_visa_services.collect(
                SimpleNamespace(browser=None), report, '2026-12-11T22:38:31+00:00')
        self.assertEqual(rows, [])
        self.assertFalse(coverage['complete'])
        return report['errors']

    async def test_service_cleanup_retains_primary_read_error_and_close_stack(self):
        errors = await self.service_failure(lambda: ReadError('http_503', status=503, body=SECRET))
        self.assertEqual(len(errors), 2)
        for row in errors:
            self.assertEqual((row['reason'], row.get('http_status')), ('http_503', 503))
            self.assertEqual(row.get('operation'), 'public_read')
            self.assert_safe_chain(row)
            self.assert_safe_chain(row, 'cleanup_exception_chain')
            self.assertEqual(row['cleanup_exception_chain'][0]['type'], 'Error')

    async def test_service_close_only_failure_is_identified(self):
        errors = await self.service_failure()
        for row in errors:
            self.assertEqual(row.get('operation'), 'context_close')
            self.assertEqual(row['category'], 'unknown')
            self.assert_safe_chain(row)

    async def test_service_open_failure_is_not_misattributed_to_request(self):
        errors = await self.service_failure(open_failure=True)
        for row in errors:
            self.assertEqual(row.get('operation'), 'context_open')
            self.assert_safe_chain(row)

    async def test_service_cleanup_does_not_replace_cancellation(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.service_failure(asyncio.CancelledError)


if __name__ == '__main__':
    unittest.main()
