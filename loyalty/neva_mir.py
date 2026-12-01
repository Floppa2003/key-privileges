"""Verify retirement of the specific 2026 Mir campaign without advertising a current offer."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from normalized import make_offer
from read_budget import within_source_budget
from source_diagnostics import ParseError, ReadError, error_record

INDEX = 'https://neva.travel/ru/promotions/'
CAMPAIGN = INDEX + 'kesbek-10-pri-oplate-kartoi-mir/'
CAMPAIGN_ID = sha256(('mir_neva\n' + urlsplit(CAMPAIGN).path).encode()).hexdigest()
OPERATOR_NOTICE = 'https://nspk.ru/press-center/details/0395ba15-1633-4f4b-ab98-f52973799af0'
# Both the operator's dated notice and the merchant's original card specify this end.
END = '2026-09-30'
PATH = re.compile(r'/ru/promotions/[a-z0-9-]+/')
POSSIBLE_MIR = re.compile(r'\bмир\b|\bmir\b|нспк|сбп|привет[!\s]|vamprivet|к[еэ]шб[еэ]к|cashback|kesbek', re.I)
JSON_STRING = r'"(?:[^"\\]|\\.)*"'


def state_cards(script):
    # Nuxt serializes repeated field values as function arguments. Read literal
    # values as JSON without evaluating any publisher-supplied JavaScript.
    formals = re.search(r'window\.__NUXT__=\(function\(([^)]*)\)', script)
    args = re.search(r'\}\((.*)\)\);\s*$', script)
    inventory = re.search(r'data:\[\{promotions:\[(.+?)\],menu:\{', script)
    if not (formals and args and inventory):
        raise ParseError('neva_index_missing_state')
    try:
        bindings = dict(zip(formals[1].split(','), json.loads('['+args[1]+']'), strict=True))
    except (TypeError, ValueError):
        raise ParseError('neva_index_unknown_state') from None
    cards = []
    for obj in inventory[1].split('{id:')[1:]:
        summary = re.search(r',title:('+JSON_STRING+r'),is_active:\w+,url:('+JSON_STRING+r')', obj)
        teaser = re.search(r',end_date:(?:'+JSON_STRING+r'|\w+),text:('+JSON_STRING+r'|\w+),photo_src:', obj)
        if not (summary and teaser):
            raise ParseError('neva_index_unknown_state')
        token = teaser[1]
        value = json.loads(token) if token.startswith('"') else bindings.get(token)
        if not isinstance(value, str) or not value.strip():
            raise ParseError('neva_index_missing_teaser')
        cards.append((json.loads(summary[1]), json.loads(summary[2]), value))
    if not cards:
        raise ParseError('neva_index_missing_state')
    return cards


def listed_promotions(raw):
    """Require agreement between the rendered listing and its server-supplied inventory."""
    soup = BeautifulSoup(raw, 'html.parser')
    canonical = soup.select_one('meta[property="og:url"]')
    heading = soup.select_one('h1')
    listings = soup.select('section > .stocks')
    if (not canonical or canonical.get('content') != INDEX or not heading or
            heading.get_text(strip=True) != 'Акции и спецпредложения' or len(listings) != 1):
        raise ParseError('neva_index_identity')
    listing = listings[0]
    region = listing.parent
    if (not region.select_one(':scope > .archive') or soup.select_one('[rel~=next], .pagination, [aria-label*=агинац]') or
            any(re.search(r'показать\s+ещ[её]|следующ\w+\s+страниц', t.get_text(' ', strip=True), re.I)
                for t in soup.select('a,button')) or listing.find_next_sibling('button')):
        raise ParseError('neva_index_incomplete')
    scripts = [s.get_text() for s in soup.find_all('script') if 'window.__NUXT__=' in s.get_text()]
    if len(scripts) != 1:
        raise ParseError('neva_index_missing_state')
    expected = state_cards(scripts[0])
    visible = []
    for card in listing.find_all(recursive=False):
        titles = card.select('.stock-title-content > h3')
        links = card.select('.stock-title-content > a[href]')
        teasers = card.select('.stock-title-content > div')
        if (not {'stock', 'el'}.issubset(card.get('class', [])) or len(titles) != 1 or
                len(links) != 1 or len(teasers) != 1 or not PATH.fullmatch(links[0]['href'])):
            raise ParseError('neva_index_incomplete_card')
        title = titles[0].get_text(' ', strip=True)
        path = links[0]['href']
        visible.append((title, path, teasers[0].get_text(' ', strip=True)))
        if POSSIBLE_MIR.search(card.get_text(' ', strip=True)+' '+path):
            raise ParseError('neva_mir_possible_replacement')
    if visible != expected or len({path for _, path, _ in visible}) != len(visible):
        raise ParseError('neva_index_inventory_mismatch')
    return [path for _, path, _ in visible]


def archived_campaign(now):
    if datetime.fromisoformat(now).date().isoformat() <= END:
        raise ParseError('neva_mir_unverified_retirement')
    return make_offer(
        'mir_neva', urlsplit(CAMPAIGN).path, 'Мир → Нева Тревел', 'Нева Тревел',
        'Кешбэк 10% за билеты при оплате картой «Мир» в кассах причалов.',
        CAMPAIGN, now, title='Кешбэк 10% при оплате картой «Мир»',
        conditions='Требовалась регистрация карты в программе лояльности «Мир».',
        valid_until=END, source_status='archived', record_kind='source_observation',
        locator='Срок акции в карточке «Нева Тревел» и сообщении НСПК',
        details={'published_end_evidence_url': OPERATOR_NOTICE, 'merchant_campaign_url': CAMPAIGN,
                 'current_index_url': INDEX, 'historical_terms_reviewed_on': '2026-12-01',
                 'evidence_scope': 'historical_published_end_not_a_live_offer'},
    )


async def collect(client, cfg, now):
    if cfg['url'] != CAMPAIGN:
        raise ParseError('neva_mir_unverified_retirement')
    historical = archived_campaign(now)
    evidence = {'native_id': historical['native_id'], 'valid_until': END,
                'operator_notice': OPERATOR_NOTICE, 'index_url': INDEX}
    metrics = {'discovered': 1, 'coverage': 'expired_mir_campaign_current_offers_unverified',
               'current_offers': None, 'retired_campaign': evidence}
    phase, url = 'promotions_index', INDEX
    try:
        raw = await within_source_budget(client, lambda: client.read(INDEX))
        paths = listed_promotions(raw)
        evidence.update(index_sha256=sha256(raw.encode()).hexdigest(), checked_promotion_paths=paths)
        metrics['catalog_items_checked'] = len(paths)
        phase, url = 'campaign_detail', CAMPAIGN
        await within_source_budget(client, lambda: client.read(CAMPAIGN))
        # Even if the publisher reuses the URL, this dated historic campaign ended.
        # The newly returned content requires independent assessment of its terms.
        raise ParseError('neva_mir_original_detail_returned')
    except ReadError as exc:
        status = exc.diagnostic.get('http_status')
        if url == CAMPAIGN and status in (404, 410):
            evidence['detail_http_status'] = status
            metrics.update(current_offers=0, coverage='expired_mir_campaign_and_checked_neva_promotions_index')
        else:
            metrics['errors'] = [error_record(exc, phase, url)]
    except Exception as exc:
        # An unavailable index or a possible successor does not alter the operator's
        # published end date. Return the original row and report the unresolved scope.
        metrics['errors'] = [error_record(exc, phase, url)]
    return [historical], metrics
