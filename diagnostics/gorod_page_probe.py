"""One temporary anonymous GET of Gorod's registered public HTML catalogue.

No retries, redirects, page navigation, JavaScript, alternate clients or saved
response bodies. Only bounded public structural metadata leaves memory.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error as BrowserError, TimeoutError as BrowserTimeout, async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'loyalty'))
from public_transport import check_response
from source_diagnostics import ReadError, api_request_reason
from mantera_markup_probe import redirect_metadata

URL = 'https://gorodtroika.ru/bonus-plus/coupons'
REQUEST_PATH = '/bonus-plus/coupons'
MAX_BYTES = 2_000_000
MAX_STORES = 24
MAX_SUMMARIES = 32
PUBLIC_NAME = re.compile(r'coupon|partner|region|catalog', re.I)
PRIVATE_NAME = re.compile(r'auth|account|user|session|token|secret|contact|phone|email|address|profile|personal|cookie|purchase|payment|checkout|redeem|activation|wallet|favorite|owned', re.I)
CONTAINERS = ('regions', 'regionsData', 'regionsList', 'partners', 'partnersData', 'partnersList',
              'coupons', 'couponsData', 'couponsList', 'partnerCouponsData', 'couponGroupsData',
              'catalog', 'catalogue', 'catalogData', 'catalogueData')


def inventory_counts(path, value):
    result = {'path': path}
    if isinstance(value, list):
        result['items_count'] = len(value)
    elif isinstance(value, dict):
        for key in ('elements', 'items'):
            if isinstance(value.get(key), list):
                result[key + '_count'] = len(value[key])
        if type(value.get('hasMore')) is bool:
            result['hasMore'] = value['hasMore']
        if type(value.get('total')) is int and 0 <= value['total'] <= 100000:
            result['total'] = value['total']
    return result if len(result) > 1 else None


def ssr_structure(raw):
    soup = BeautifulSoup(raw, 'html.parser')
    coupons, partners = set(), set()
    for anchor in soup.select('a[href]'):
        try:
            target = urlsplit(urljoin(URL, anchor['href']))
            if (target.scheme != 'https' or target.hostname != 'gorodtroika.ru'
                    or target.username or target.password or target.port not in (None, 443)
                    or any(PRIVATE_NAME.search(key) for key, _ in parse_qsl(target.query))):
                continue
            match = re.fullmatch(r'/(partners|bonus-plus/coupons)/(\d+)/?', target.path)
            if match:
                (partners if match[1] == 'partners' else coupons).add(match[2])
        except (ValueError, TypeError):
            continue
    scripts = soup.select('script#__NEXT_DATA__')
    summary = {'next_data_present': bool(scripts), 'next_data_count': len(scripts),
               'partner_link_count': len(partners), 'coupon_link_count': len(coupons),
               'public_store_keys': [], 'public_inventory_counts': [], 'inventory_counts_truncated': False}
    if len(scripts) != 1:
        summary['state'] = 'absent' if not scripts else 'ambiguous'
        return summary
    try:
        data = json.loads(scripts[0].get_text())
        stores = data['props']['pageProps']['initialStoreState']
    except (ValueError, KeyError, TypeError, RecursionError):
        summary['state'] = 'unrecognized_next_data'
        return summary
    if not isinstance(stores, dict):
        summary['state'] = 'unrecognized_initial_state'
        return summary
    summary['state'] = 'public_initial_state'
    keys = sorted(key for key in stores if isinstance(key, str)
                  and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', key)
                  and PUBLIC_NAME.search(key) and not PRIVATE_NAME.search(key))
    summary['public_store_keys'] = keys[:MAX_STORES]
    summary['store_keys_truncated'] = len(keys) > MAX_STORES
    for key in keys[:MAX_STORES]:
        store = stores[key]
        candidates = [(key, store)] if re.search(r'regions|partners|coupons|catalog|list', key, re.I) else []
        if isinstance(store, dict):
            candidates.extend((key + '/' + name, store[name]) for name in CONTAINERS if name in store)
        for path, value in candidates:
            counts = inventory_counts(path, value)
            if counts:
                if len(summary['public_inventory_counts']) < MAX_SUMMARIES:
                    summary['public_inventory_counts'].append(counts)
                else:
                    summary['inventory_counts_truncated'] = True
    return summary


def summarize(status, raw, *, location='', captcha=False):
    result = {'http_status': status, 'reason': 'http_response',
              'response_bytes': len(raw), 'response_sha256': hashlib.sha256(raw).hexdigest()}
    if 300 <= status < 400:
        redirect = redirect_metadata(URL, location)
        result['reason'] = 'redirect_not_followed'
        if redirect:
            result['redirect'] = {key: redirect[key] for key in ('origin', 'path', 'challenge')}
        return result
    if status in (401, 403, 407, 429, 451):
        result['reason'] = 'http_refusal'
        return result
    if len(raw) > MAX_BYTES:
        result['reason'] = 'response_too_large'
        return result
    if captcha:
        result['reason'] = 'access_challenge'
        return result
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        result['reason'] = 'response_not_utf8'
        return result
    try:
        check_response(200, text)
    except ReadError:
        result['reason'] = 'access_challenge'
        return result
    if status != 200:
        result['reason'] = 'http_error'
        return result
    if not text.lstrip('\ufeff \t\r\n').startswith('<'):
        result['reason'] = 'response_not_html'
        return result
    result['reason'] = 'html_structure_observed'
    result['ssr'] = ssr_structure(text)
    return result


def failure(exc):
    if isinstance(exc, (BrowserTimeout, TimeoutError)):
        reason = 'connection_timed_out'
    elif isinstance(exc, BrowserError):
        reason = api_request_reason(str(exc)) or 'unknown_error'
    else:
        reason = 'unknown_error'
    result = {'reason': reason}
    # A reset may follow response headers; retain only a dedicated status line.
    if str(exc).startswith('APIRequestContext.'):
        statuses = re.findall(r'^[ \t]*-[ \t]+←[ \t]+([1-5][0-9]{2})(?:[ \t].*)?$', str(exc), re.M)
        if statuses:
            result['http_status'] = int(statuses[-1])
    return result


async def run():
    result = {'source': 'gorod_public', 'request_path': REQUEST_PATH, 'logical_gets': 0,
              'observed_at': datetime.now(timezone.utc).isoformat(), 'reason': 'not_started'}
    if os.getenv('NODE_TLS_REJECT_UNAUTHORIZED') == '0':
        result['reason'] = 'unsafe_tls_environment'
        return result
    browser = context = response = None
    try:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(timeout=20000)
                # Match PublicSource's fresh context; no Page is created or executed.
                context = await browser.new_context(locale='ru-RU', ignore_https_errors=False)
                async with asyncio.timeout(20):
                    result['logical_gets'] = 1
                    response = await context.request.fetch(URL, method='GET', data=None, headers={},
                                                           timeout=20000, max_retries=0, max_redirects=0,
                                                           fail_on_status_code=False)
                    result['http_status'] = response.status
                    headers = response.headers
                    raw = await response.body()
                    result.update(summarize(response.status, raw, location=headers.get('location', ''),
                                            captcha=headers.get('x-yandex-captcha', '').casefold() == 'captcha'))
            except Exception as exc:
                result.update(failure(exc))
            finally:
                for resource, method in ((response, 'dispose'), (context, 'close'), (browser, 'close')):
                    if resource is not None:
                        try:
                            await asyncio.wait_for(getattr(resource, method)(), 5)
                        except Exception:
                            pass
    except Exception as exc:
        if result['reason'] == 'not_started':
            result.update(failure(exc))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(run())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
