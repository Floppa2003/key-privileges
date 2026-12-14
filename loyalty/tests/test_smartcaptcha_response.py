"""An observed HTTP 200 challenge must stop before source extraction."""
import hashlib
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parents[1]))
from public_transport import PublicSource, check_response
from source_diagnostics import ReadError, error_record

FIXTURES = Path(__file__).parent / 'fixtures_live' / 'affordable'
BODY = (FIXTURES / 'mantera-smartcaptcha.html').read_text()
URL = 'https://lk.manteratravel.ru/faq'


class SmartCaptchaResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_200_challenge_stops_public_read_without_retry(self):
        response = SimpleNamespace(url=URL, status=200, headers={},
                                   text=AsyncMock(return_value=BODY))
        client = PublicSource(None, URL)
        client.request_interval = 0
        client.context = SimpleNamespace(request=SimpleNamespace(
            fetch=AsyncMock(return_value=response)))
        with self.assertRaises(ReadError) as caught:
            await client.read(URL)
        diagnostic = error_record(caught.exception, 'source', URL)
        self.assertEqual(diagnostic['reason'], 'access_challenge')
        self.assertEqual(diagnostic['category'], 'access_denied')
        self.assertEqual(diagnostic['http_status'], 200)
        self.assertEqual(diagnostic['response_sha256'], hashlib.sha256(BODY.encode()).hexdigest())
        self.assertEqual(diagnostic['response_bytes'], len(BODY.encode()))
        client.context.request.fetch.assert_awaited_once()

    def test_isolated_title_or_form_does_not_block_regular_public_content(self):
        cases = (
            '<title>Вы не робот?</title><p>Ответ на вопрос читателя.</p>',
            '<title>Контакты</title><form id="checkbox-captcha-form"></form>',
            (FIXTURES / 'mantera-faq.html').read_text(),
        )
        for raw in cases:
            with self.subTest(raw=raw[:80]):
                check_response(200, raw)


if __name__ == '__main__':
    unittest.main()
