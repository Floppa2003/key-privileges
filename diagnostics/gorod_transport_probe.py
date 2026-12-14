"""Temporary, read-only comparison of stock clients for one public Gorod GET.

No retries, credentials, proxy/UA changes, TLS exceptions or persisted bodies.
Playwright buffers bodies internally: MAX_BYTES bounds accepted/parsed bodies;
requests additionally stops its streaming read at that limit.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'loyalty'))
from public_transport import check_response
from source_diagnostics import ReadError, api_request_reason, category

URL = 'https://gorodtroika.ru/api/system/regions?region_id=1'
REQUEST_PATH = '/api/system/regions'
TIMEOUT_SECONDS = 20
MAX_BYTES = 262144
REFUSALS = {401, 403, 407, 429, 451}
CHROMIUM_CODES = {
    'ERR_CONNECTION_RESET': ('connection_reset', 'transport'),
    'ERR_CONNECTION_CLOSED': ('connection_closed', 'transport'),
    'ERR_CONNECTION_REFUSED': ('connection_refused', 'transport'),
    'ERR_NAME_NOT_RESOLVED': ('dns_name_not_found', 'transport'),
    'ERR_CONNECTION_TIMED_OUT': ('connection_timed_out', 'timeout'),
    'ERR_TIMED_OUT': ('connection_timed_out', 'timeout'),
    'ERR_EMPTY_RESPONSE': ('connection_closed', 'transport'),
    'ERR_CERT_AUTHORITY_INVALID': ('certificate_verification_failed', 'tls_verification'),
    'ERR_CERT_DATE_INVALID': ('certificate_date_invalid', 'tls_verification'),
    'ERR_CERT_COMMON_NAME_INVALID': ('certificate_name_mismatch', 'tls_verification'),
    'ERR_SSL_PROTOCOL_ERROR': ('tls_protocol_error', 'transport'),
}


class ProbeDeadline(Exception):
    pass


def failure(row, reason, error_category, *, stop=False):
    row.update(status='failed', reason=reason, category=error_category, stop_comparison=stop)
    return row


def exception_nodes(exc):
    pending, seen = [exc], set()
    while pending and len(seen) < 12:
        value = pending.pop(0)
        if not isinstance(value, BaseException) or id(value) in seen:
            continue
        seen.add(id(value))
        yield value
        pending.extend([value.__cause__, value.__context__, getattr(value, 'reason', None)])
        pending.extend(item for item in value.args if isinstance(item, BaseException))


def python_cause(exc):
    nodes = list(exception_nodes(exc))
    if any(isinstance(item, ssl.SSLCertVerificationError) for item in nodes):
        return 'certificate_verification_failed', 'tls_verification'
    if any(isinstance(item, ssl.SSLEOFError) for item in nodes):
        return 'tls_connection_closed', 'transport'
    if isinstance(exc, (ProbeDeadline, requests.exceptions.Timeout, TimeoutError)):
        return 'connection_timed_out', 'timeout'
    for item in nodes:
        if isinstance(item, socket.gaierror):
            return ('dns_temporary_failure' if item.errno == socket.EAI_AGAIN else 'dns_name_not_found'), 'transport'
        if isinstance(item, OSError) and item.errno == errno.ECONNRESET:
            return 'connection_reset', 'transport'
        if isinstance(item, http.client.RemoteDisconnected):
            return 'connection_closed', 'transport'
    if isinstance(exc, requests.exceptions.SSLError):
        return 'tls_failure_unclassified', 'unknown'
    if isinstance(exc, requests.exceptions.ConnectionError):
        return 'connection_failure_unclassified', 'transport'
    return 'unknown_error', 'unknown'


def browser_cause(exc):
    if isinstance(exc, (BrowserTimeout, TimeoutError)):
        return 'connection_timed_out', 'timeout'
    if isinstance(exc, BrowserError):
        reason = api_request_reason(str(exc))
        if reason:
            return reason, category(reason)
        first = str(exc).split('\n', 1)[0].rstrip('\r')
        code = re.match(r'^Page\.goto: net::(ERR_[A-Z_]+)(?=$|[ \t])', first)
        if code and code[1] in CHROMIUM_CODES:
            return CHROMIUM_CODES[code[1]]
    return 'unknown_error', 'unknown'


def node_observed_status(exc):
    # Playwright 1.57 logs this before reading the body. Preserve only the status
    # if a reset/body failure occurred after headers; never output Call log.
    statuses = re.findall(r'^[ \t]*-[ \t]+←[ \t]+([1-5][0-9]{2})(?:[ \t].*)?$', str(exc), re.M)
    return int(statuses[-1]) if statuses else None


def http_stop(row, status):
    row['http_status'] = status
    if status in REFUSALS:
        return failure(row, 'http_refusal', 'rate_limited' if status == 429 else 'access_denied', stop=True)
    if 300 <= status < 400:
        return failure(row, 'redirect_not_followed', 'access_policy', stop=True)
    return None


def inspect_body(row, status, raw):
    if len(raw) > MAX_BYTES:
        return failure(row, 'response_too_large', 'response_shape', stop=True)
    row.update(response_bytes=len(raw), response_sha256=hashlib.sha256(raw).hexdigest())
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return failure(row, 'response_not_utf8', 'response_shape', stop=True)
    try:
        # Inspect challenge content even if the server used an error status.
        check_response(200, text)
    except ReadError:
        return failure(row, 'access_challenge', 'access_denied', stop=True)
    if text.lstrip().startswith('<'):
        return failure(row, 'unexpected_html', 'response_shape', stop=True)
    if not 200 <= status < 300:
        return failure(row, 'http_error', 'upstream_unavailable' if status >= 500 else 'response_shape')
    try:
        data = json.loads(text)
        regions = data['elements']
        valid = (isinstance(regions, list) and 1 <= len(regions) <= 30
                 and all(isinstance(item, dict) and type(item.get('id')) is int for item in regions)
                 and len({item['id'] for item in regions}) == len(regions))
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        return failure(row, 'invalid_regions_json', 'response_shape', stop=True)
    row.update(status='ok', reason='regions_json', category='success', region_count=len(regions))
    return row


def result(client):
    return {'client': client, 'request_path': REQUEST_PATH, 'logical_gets': 0, 'stop_comparison': False}


async def close_context(context, row):
    try:
        await asyncio.wait_for(context.close(), 5)
    except Exception:
        row['cleanup_status'] = 'failed'


async def node_probe(browser):
    row, started = result('playwright_api'), time.monotonic()
    context = await browser.new_context(locale='ru-RU', java_script_enabled=False, ignore_https_errors=False)
    try:
        row['logical_gets'] = 1
        async with asyncio.timeout(TIMEOUT_SECONDS):
            response = await context.request.fetch(URL, method='GET', data=None, headers={},
                                                   timeout=TIMEOUT_SECONDS * 1000, max_retries=0,
                                                   max_redirects=0, fail_on_status_code=False)
            if http_stop(row, response.status):
                return row
            return inspect_body(row, response.status, await response.body())
    except Exception as exc:
        observed = node_observed_status(exc)
        if observed is not None and http_stop(row, observed):
            return row
        reason, kind = browser_cause(exc)
        return failure(row, reason, kind)
    finally:
        row['seconds'] = round(time.monotonic() - started, 3)
        await close_context(context, row)


def requests_probe():
    row, started = result('python_requests'), time.monotonic()
    def alarm(_signum, _frame):
        raise ProbeDeadline()
    previous = signal.signal(signal.SIGALRM, alarm)
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT_SECONDS)
    try:
        with requests.Session() as session:
            # Preflight rejects configured proxies; this also prevents .netrc auth.
            session.trust_env = False
            row['logical_gets'] = 1
            with session.get(URL, verify=True, allow_redirects=False, stream=True,
                             timeout=(8, 12)) as response:
                if http_stop(row, response.status_code):
                    return row
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    if len(raw) + len(chunk) > MAX_BYTES:
                        return failure(row, 'response_too_large', 'response_shape', stop=True)
                    raw.extend(chunk)
                return inspect_body(row, response.status_code, bytes(raw))
    except Exception as exc:
        reason, kind = python_cause(exc)
        return failure(row, reason, kind, stop=kind in ('tls_verification', 'unknown'))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        row['seconds'] = round(time.monotonic() - started, 3)


async def chromium_probe(browser):
    row, started = result('chromium_document'), time.monotonic()
    context = await browser.new_context(locale='ru-RU', java_script_enabled=False,
                                        service_workers='block', ignore_https_errors=False)
    page = await context.new_page()
    session = await context.new_cdp_session(page)
    observed, document_id, received, too_large = None, None, 0, False
    async def route_request(event):
        request = event['request']
        if (row['logical_gets'] == 0 and request['url'] == URL and request['method'] == 'GET'
                and event['resourceType'] == 'Document' and not event.get('redirectedRequestId')):
            row['logical_gets'] = 1
            method, params = 'Fetch.continueRequest', {'requestId': event['requestId']}
        else:
            method, params = 'Fetch.failRequest', {'requestId': event['requestId'], 'errorReason': 'Aborted'}
        try:
            await session.send(method, params)
        except BrowserError:
            row['interception_status'] = 'failed'
    def observe(event):
        nonlocal observed, document_id
        if event['response']['url'] == URL and event['type'] == 'Document':
            observed = int(event['response']['status'])
            document_id = event['requestId']
    def observe_redirect(event):
        nonlocal observed
        redirect = event.get('redirectResponse', {})
        if redirect.get('url') == URL:
            observed = int(redirect['status'])
    async def count_body(event):
        nonlocal received, too_large
        if event['requestId'] != document_id:
            return
        received += event['dataLength']
        if received > MAX_BYTES and not too_large:
            too_large = True
            try:
                await session.send('Page.stopLoading')
            except BrowserError:
                pass
    # Playwright's context.route auto-continues redirect requests. Direct CDP
    # request interception also blocks those, before a second GET is sent.
    session.on('Fetch.requestPaused', route_request)
    session.on('Network.responseReceived', observe)
    session.on('Network.requestWillBeSent', observe_redirect)
    session.on('Network.dataReceived', count_body)
    await session.send('Network.enable')
    await session.send('Fetch.enable', {'patterns': [{'urlPattern': '*', 'requestStage': 'Request'}]})
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            response = await page.goto(URL, wait_until='commit', timeout=TIMEOUT_SECONDS * 1000)
            if response is None:
                return failure(row, 'missing_http_response', 'unknown')
            if http_stop(row, response.status):
                return row
            length = response.headers.get('content-length', '')
            if length.isdigit() and int(length) > MAX_BYTES:
                return failure(row, 'response_too_large', 'response_shape', stop=True)
            # This is the original network response, never page/DOM content.
            raw = (await response.text()).encode('utf-8')
            if too_large:
                return failure(row, 'response_too_large', 'response_shape', stop=True)
            return inspect_body(row, response.status, raw)
    except Exception as exc:
        if too_large:
            return failure(row, 'response_too_large', 'response_shape', stop=True)
        if observed is not None and http_stop(row, observed):
            return row
        reason, kind = browser_cause(exc)
        return failure(row, reason, kind)
    finally:
        row['seconds'] = round(time.monotonic() - started, 3)
        await close_context(context, row)


async def compare(browser, report):
    node = await node_probe(browser)
    report['results'].append(node)
    # A received HTTP response, TLS verification error or unknown failure is not
    # permission to change clients. Only a known transport failure opens this check.
    if node.get('http_status') is not None or node.get('category') not in ('transport', 'timeout') or node['stop_comparison']:
        report['comparison'] = 'stopped_after_node'
        return
    python = requests_probe()
    report['results'].append(python)
    if python['stop_comparison']:
        report['comparison'] = 'stopped_after_requests'
        return
    report['results'].append(await chromium_probe(browser))
    report['comparison'] = 'three_stock_clients_checked'


async def run():
    report = {'source': 'gorod_public', 'request_path': REQUEST_PATH,
              'observed_at': datetime.now(timezone.utc).isoformat(),
              'tls_verification': True, 'javascript': False, 'stored_sessions': False,
              'custom_user_agent': False, 'max_logical_gets': 3,
              'client_timeout_seconds': TIMEOUT_SECONDS, 'accepted_body_limit_bytes': MAX_BYTES,
              'results': []}
    if any(os.getenv(name) for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')):
        report['comparison'] = 'not_run_ambient_proxy_configured'
        return report
    if os.getenv('NODE_TLS_REJECT_UNAUTHORIZED') == '0':
        report['comparison'] = 'not_run_tls_environment_unsafe'
        return report
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(timeout=TIMEOUT_SECONDS * 1000)
            try:
                await compare(browser, report)
            finally:
                await browser.close()
    except Exception as exc:
        reason, kind = browser_cause(exc)
        report.update(comparison='probe_incomplete', setup_error={'reason': reason, 'category': kind})
    report['logical_gets'] = sum(row['logical_gets'] for row in report['results'])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(run())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
