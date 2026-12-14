"""Temporary, read-only Mantera markup diagnostics; no HTML or session capture.

Each registered URL receives exactly one anonymous Playwright API GET, using a
fresh Chromium context as in collection. Redirects and retries are disabled;
in particular, a CAPTCHA redirect is observed without following or solving it.
Only bounded public text, hashes, node counts, fixed boolean markers and a
sanitized redirect destination leave memory. Remove this temporary probe before
merging the recovery branch.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment
from playwright.async_api import async_playwright

SOURCES = {
    'faq': 'https://lk.manteratravel.ru/faq',
    'roster': 'https://sochiparkhotel.ru/about/programma-loyalnosti/',
}
CAPTCHA_SELECTORS = {
    'checkbox_captcha_form': 'form#checkbox-captcha-form',
    'captcha_form': 'form#captcha-form, form[name="captcha"]',
    'yandex_captcha_action': 'form[action*="checkcaptcha"], form[action*="showcaptcha"]',
    'smartcaptcha_container': '.smart-captcha, .SmartCaptcha',
    'recaptcha_container': '.g-recaptcha',
    'hcaptcha_container': '.h-captcha',
    'turnstile_container': '.cf-turnstile',
    'challenge_form': 'form#challenge-form',
    'known_captcha_response_input': 'input[name="smart-token"], input[name="g-recaptcha-response"], input[name="h-captcha-response"]',
}
MAX_PARSE_BYTES = 6_000_000
REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def opaque_segment(value):
    return (len(value) > 48 or re.fullmatch(r'[a-fA-F0-9]{16,}|\d{10,}', value) is not None
            or re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', value) is not None
            or re.fullmatch(r'[A-Za-z0-9_+-]{24,}', value) is not None
            or re.fullmatch(r'[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?', value) is not None
            or (len(value) >= 20 and re.fullmatch(r'[A-Za-z0-9_+-]+', value) is not None
                and re.search(r'[A-Z]', value) is not None
                and re.search(r'[a-z0-9]', value) is not None))


def redirect_metadata(request_url, location):
    """A Location projection: no userinfo, values, fragments or opaque IDs."""
    if not location or not location.strip():
        return None
    result = {'origin': '[invalid]', 'path': '', 'query_keys': [], 'challenge': 'none'}
    if len(location) > 8192:
        return result
    try:
        target = urlsplit(urljoin(request_url, location))
        if target.scheme not in ('http', 'https') or not target.hostname:
            return result
        host = target.hostname
        if ':' in host:
            host = '[' + host + ']'
        else:
            host = '.'.join('[REDACTED]' if opaque_segment(label) else label for label in host.split('.'))
        result['origin'] = target.scheme + '://' + host + (':' + str(target.port) if target.port else '')
        segments = []
        for segment in target.path.split('/'):
            decoded = unquote(segment)
            unsafe = (opaque_segment(decoded) or re.search(r'[?&#=@\s\x00-\x1f]', decoded) is not None
                      or '/' in decoded or '\\' in decoded)
            segments.append('[REDACTED]' if unsafe else decoded)
        result['path'] = '/'.join(segments)[:300]
        keys = []
        for part in target.query.split('&')[:20]:
            key = unquote_plus(part.partition('=')[0])
            if not key:
                continue
            safe = key if (re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]{0,39}', key)
                           and not opaque_segment(key)) else '[REDACTED]'
            if safe not in keys:
                keys.append(safe)
        result['query_keys'] = keys
        path = target.path.casefold()
        if re.search(r'(?:^|/)showcaptcha(?:/|$)', path):
            result['challenge'] = 'showcaptcha_path'
        elif '/cdn-cgi/challenge-platform/' in path:
            result['challenge'] = 'cloudflare_challenge_path'
        elif re.search(r'(?:^|/)captcha(?:/|$)', path):
            result['challenge'] = 'captcha_path'
    except (ValueError, TypeError):
        return {'origin': '[invalid]', 'path': '', 'query_keys': [], 'challenge': 'none'}
    return result


def public_text(value, limit):
    """Never include displayed URLs/query strings or token-shaped identifiers."""
    value = re.sub(r'[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]', ' ', value)
    value = re.sub(r'https?://\S+', '[URL]', value, flags=re.I)
    value = re.sub(r'(?:[?&][\w.-]+=[^\s&#]*)+', '[QUERY]', value)
    value = re.sub(r'\b(?:token|secret|session(?:id)?|nonce|request[_ -]?id)\s*[:=]\s*\S+',
                   '[IDENTIFIER]', value, flags=re.I)
    value = re.sub(r'\b[A-Z0-9_+/-]{24,}={0,2}\b', '[IDENTIFIER]', value, flags=re.I)
    value = re.sub(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', '[IP]', value)
    return ' '.join(value.split())[:limit]


def empty_result(url):
    return {'status': None, 'request_path': urlsplit(url).path,
            'body_sha256': None, 'body_bytes': None, 'title': '',
            'visible_text_prefix': '', 'faq_nodes': {'mui_accordion': 0, 'sochi_accordion': 0},
            'redirect': None,
            'markers': {**{key: False for key in CAPTCHA_SELECTORS},
                        'smartcaptcha_script': False, 'yandex_captcha_header': False,
                        'redirect_to_captcha': False}}


def summarize(url, status, raw, *, captcha_header=False, redirect_to_captcha=False):
    result = empty_result(url)
    result.update(status=status, body_sha256=hashlib.sha256(raw).hexdigest(), body_bytes=len(raw))
    result['markers'].update(yandex_captcha_header=captcha_header, redirect_to_captcha=redirect_to_captcha)
    if len(raw) > MAX_PARSE_BYTES:
        return result
    soup = BeautifulSoup(raw.decode('utf-8', errors='replace'), 'html.parser')
    result['title'] = public_text(soup.title.get_text(' ', strip=True), 160) if soup.title else ''
    result['faq_nodes'] = {'mui_accordion': len(soup.select('.MuiAccordion-root')),
                           'sochi_accordion': len(soup.select('.accordion__item'))}
    result['markers'].update({key: soup.select_one(selector) is not None
                              for key, selector in CAPTCHA_SELECTORS.items()})
    result['markers']['smartcaptcha_script'] = any(
        urlsplit(urljoin(url, node.get('src', ''))).hostname == 'smartcaptcha.yandexcloud.net'
        for node in soup.select('script[src]'))
    # This is static HTML text, not a rendered/JavaScript-hydrated page.
    # Entire forms are removed so input values and hidden challenge state cannot
    # become text. Fixed form-presence booleans above are the only form evidence.
    for node in soup.select('head,script,style,noscript,svg,iframe,form,input,textarea,select,template,[hidden],[aria-hidden="true"]'):
        if node.parent is not None:
            node.decompose()
    for node in soup.select('[style]'):
        if node.parent is not None and re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', node.get('style', ''), re.I):
            node.decompose()
    for node in soup.find_all(string=lambda value: isinstance(value, Comment)):
        node.extract()
    result['visible_text_prefix'] = public_text(soup.get_text(' ', strip=True), 300)
    return result


async def probe(browser, url):
    result, context, response = empty_result(url), None, None
    try:
        context = await browser.new_context(locale='ru-RU', ignore_https_errors=False)
        await context.new_page()  # Match collection's anonymous context setup.
        response = await context.request.fetch(url, method='GET', timeout=20000,
                                               max_redirects=0, max_retries=0,
                                               fail_on_status_code=False)
        result['status'] = response.status
        # Inspect only two header values in memory. Keep a sanitized Location
        # origin/path and key names, never a raw Location, query values or cookies.
        headers = response.headers
        captcha_header = headers.get('x-yandex-captcha', '').casefold() == 'captcha'
        redirect = redirect_metadata(url, headers.get('location', '')) if response.status in REDIRECT_STATUSES else None
        redirect_to_captcha = bool(redirect and redirect['challenge'] != 'none')
        result['redirect'] = redirect
        result['markers'].update(yandex_captcha_header=captcha_header,
                                 redirect_to_captcha=redirect_to_captcha)
        raw = await response.body()
        result.update(body_sha256=hashlib.sha256(raw).hexdigest(), body_bytes=len(raw))
        result = summarize(url, response.status, raw, captcha_header=captcha_header,
                           redirect_to_captcha=redirect_to_captcha)
        result['redirect'] = redirect
    except Exception:
        # SDK exception messages can contain headers/URLs; preserve only the
        # already acquired status and bounded metadata, never the message.
        pass
    finally:
        if response is not None:
            try:
                await response.dispose()
            except Exception:
                pass
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
    return result


async def collect():
    results = {name: empty_result(url) for name, url in SOURCES.items()}
    async with async_playwright() as driver:
        browser = await driver.chromium.launch()
        try:
            for name, url in SOURCES.items():
                results[name] = await probe(browser, url)
        finally:
            await browser.close()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default='recovery-probe/mantera.json')
    args = parser.parse_args()
    try:
        result = asyncio.run(collect())
    except Exception:
        result = {name: empty_result(url) for name, url in SOURCES.items()}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0 if all(value['body_sha256'] is not None for value in result.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
