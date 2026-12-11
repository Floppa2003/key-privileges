"""The reviewed public Bank of Georgia file route, never a global host bypass."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urljoin, urlsplit

from read_budget import within_source_budget
from source_diagnostics import ParseError, ReadError

BANK = 'bankofgeorgia.ge'
CDN = 'ramad.bog.ge'
UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
PREFIXES = {BANK: '/files/', CDN: '/s3/cms/static/files/'}


def checked_url(value):
    if not isinstance(value, str) or len(value) > 400:
        raise ParseError('solo_pdf_url_scope')
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or parsed.netloc not in PREFIXES
                or parsed.query or parsed.fragment or parsed.username or parsed.password
                or parsed.port is not None):
            raise ValueError()
        match = re.fullmatch(re.escape(PREFIXES[parsed.netloc]) + '(' + UUID + r')[.]pdf', parsed.path)
        if not match:
            raise ValueError()
    except ValueError:
        raise ParseError('solo_pdf_url_scope') from None
    return parsed.netloc, match[1]


def checked_pair(source, target):
    source_host, source_id = checked_url(source)
    target_host, target_id = checked_url(target)
    if source_id != target_id or (target != source and (source_host, target_host) != (BANK, CDN)):
        raise ParseError('solo_pdf_redirect_identity')
    return target


async def _response(client, url):
    client.check_url(url)
    try:
        async with client.lock:
            await asyncio.sleep(client.request_interval)
            response = await client.fetch_read(url, method='GET', max_redirects=0)
    except Exception as exc:
        exc.source_url = url
        raise
    if response.url != url:
        raise ParseError('solo_pdf_unexpected_redirect')
    if response.status in (301, 302, 303, 307, 308) and response.headers.get('retry-after'):
        error = ReadError('solo_pdf_retry_after', status=response.status)
        error.source_url = url
        raise error
    return response


async def _bytes(response):
    if response.status != 200:
        error = ReadError('http_' + str(response.status), status=response.status)
        error.source_url = response.url
        raise error
    data = await response.body()
    if len(data) > 6_000_000:
        raise ReadError('source_response_too_large')
    if not data.startswith(b'%PDF-'):
        raise ReadError('not_a_pdf')
    from pdf_archive import capture_if_enabled
    capture_if_enabled(data)
    return data


async def read_pdf(client, url):
    """One reviewed bank redirect, then one CDN response, sharing the deadline."""
    # URL/evidence validation also runs in the publisher without Playwright.
    from public_transport import PublicSource

    host, _ = checked_url(url)
    target = url
    if host == BANK:
        if client.host != BANK:
            bank = PublicSource(client.browser, url)
            bank.deadline = getattr(client, 'deadline', float('inf'))
            await within_source_budget(client, bank.__aenter__)
            try:
                return await read_pdf(bank, url)
            finally:
                await bank.__aexit__(None, None, None)
        response = await within_source_budget(client, lambda: _response(client, url))
        if response.status not in (301, 302, 303, 307, 308):
            return await within_source_budget(client, lambda: _bytes(response)), url
        location = response.headers.get('location')
        if not location:
            raise ParseError('solo_pdf_redirect_missing_location')
        target = checked_pair(url, urljoin(url, location))
        if target == url or checked_url(target)[0] != CDN:
            raise ParseError('solo_pdf_redirect_identity')
    other = PublicSource(client.browser, target)
    other.deadline = getattr(client, 'deadline', float('inf'))
    # Set the absolute deadline before entering, including optional transport setup.
    await within_source_budget(client, other.__aenter__)
    try:
        response = await within_source_budget(other, lambda: _response(other, target))
        return await within_source_budget(other, lambda: _bytes(response)), target
    finally:
        await other.__aexit__(None, None, None)
