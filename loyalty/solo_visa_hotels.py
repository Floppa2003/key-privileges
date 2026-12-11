"""Visa hotel privileges linked by the bank's otherwise summary-only offer."""
from __future__ import annotations

import json
import re
from datetime import datetime

from bs4 import BeautifulSoup

from expansion_common import compact, sha
from public_reward_projection import plain
from read_budget import within_source_budget
from source_diagnostics import ParseError, mark_read_failure, safe_exception_chain

CAMPAIGN = 15392
URL = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/visa-luxury-hotel-collection.html'
TITLE = 'Enhance your vacation with service at Visa Luxury Collection hotels'
PROVIDER = 'https://www.visaluxuryhotelcollection.com/benefits'


def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def fail(reason, selector=None):
    raise ParseError('solo_visa_hotels_' + reason, selector=selector)


def one(nodes, selector):
    if len(nodes) != 1:
        fail('owner', selector)
    return nodes[0]


def source_link(item):
    if (item.get('campaignId') != CAMPAIGN or item.get('title') != 'VISA | Luxury Hotels'
            or not {'SOLO', 'VISA_CARDS'} <= set((item.get('productCodes') or '').split(';'))
            or not re.search(r'\bSOLO Visa card\b', plain(item.get('longDesc') or ''))):
        fail('bank_identity', 'campaignId/title/productCodes/longDesc')
    links = [node for node in BeautifulSoup(item['longDesc'], 'html.parser').select('a[href]')
             if node.get('href') == URL]
    link = one(links, 'longDesc a[href=Visa Luxury Hotel Collection]')
    return {'url': URL, 'label': compact(plain(link))}


def capture_html(item, raw):
    link = source_link(item)
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 1_000_000:
        fail('html_bound', 'raw HTML')
    soup = BeautifulSoup(raw, 'html.parser')
    canonical = one(soup.select('link[rel=canonical]'), 'canonical')
    main = one(soup.select('main#skipTo'), 'main#skipTo')
    title = compact(one(main.select('h1'), 'main h1').get_text(' ', strip=True))
    if canonical.get('href') != URL or title != TITLE:
        fail('page_identity', 'canonical/h1')
    owner = one([node for node in main.select('.richtext.section .cmp-txt')
                 if plain(node).startswith('Premium Visa cardholders can enjoy')],
                'main richtext[Premium Visa cardholders]')
    provider = one([a for a in main.select('a[href]')
                    if compact(a.get_text(' ', strip=True)) == 'More details'], 'More details link')
    if provider.get('href') != PROVIDER:
        fail('provider_link', 'More details href')
    result = {'version': 1, 'campaign_id': CAMPAIGN, 'url': URL, 'canonical': canonical['href'],
              'title': title, 'anchor_label': link['label'], 'html': str(owner),
              'provider_url': provider['href']}
    result['owner_sha256'] = digest(result)
    source_fields(item, result)
    return result


def source_fields(item, evidence):
    link = source_link(item)
    keys = {'version', 'campaign_id', 'url', 'canonical', 'title', 'anchor_label',
            'html', 'provider_url', 'owner_sha256'}
    if (not isinstance(evidence, dict) or set(evidence) != keys or evidence.get('version') != 1
            or evidence.get('campaign_id') != CAMPAIGN or evidence.get('url') != URL
            or evidence.get('canonical') != URL or evidence.get('title') != TITLE
            or evidence.get('anchor_label') != link['label'] or evidence.get('provider_url') != PROVIDER
            or evidence.get('owner_sha256') != digest({k: v for k, v in evidence.items() if k != 'owner_sha256'})):
        fail('evidence_binding')
    html = evidence['html']
    if not isinstance(html, str) or not html.strip() or len(html) > 20_000:
        fail('html_bound', 'owned HTML')
    soup = BeautifulSoup(html, 'html.parser')
    owner = one(soup.select('div.cmp-txt'), 'owned div.cmp-txt')
    paragraphs = [compact(p.get_text(' ', strip=True)) for p in owner.find_all('p', recursive=False)]
    lists = owner.find_all('ul', recursive=False)
    if (len(paragraphs) != 4 or len(lists) != 2
            or not paragraphs[0].startswith('Premium Visa cardholders can enjoy')
            or paragraphs[2] != 'Terms and conditions of the offer:'):
        fail('clause_inventory', 'owned paragraphs and two lists')
    benefits = [compact(li.get_text(' ', strip=True)) for li in lists[0].find_all('li', recursive=False)]
    conditions = [compact(li.get_text(' ', strip=True)) for li in lists[1].find_all('li', recursive=False)]
    patterns = (
        r'Availability permitting, your room category will be upgraded upon check-in for the duration of your stay at the hotel;?',
        r'Complimentary in-room Wi-Fi \(if available\);?',
        r'Complimentary breakfast for (?:two|\d+);?',
        r'\$\d+(?:[.]\d{1,2})? food or beverage voucher;?',
        r'VIP guest status;?',
        r'Late check-out upon request \(if available\)[.;]?',
    )
    if (len(benefits) != len(patterns) or len(conditions) != 5
            or any(not re.fullmatch(pattern, clause) for pattern, clause in zip(patterns, benefits))):
        fail('privilege_shape', 'owned privilege list')
    notice = re.fullmatch(r'Reservations must be made at least (\d{1,4}) hours prior to the start of the journey[.]', conditions[0])
    if (not notice or int(notice[1]) < 1
            or conditions[1] != 'The discount cannot be combined with other offers, promotions, or discounts.'
            or not conditions[2].startswith('If required by law, the offer may be void, taxed, or limited.')
            or not conditions[3].startswith('The exclusive responsibility for the fulfillment of the offer')
            or not conditions[4].startswith('The program provider reserves the right to change or cancel')
            or paragraphs[1] != 'To avail of these privileges, simply identify yourself as a premium Visa cardholder and use this card for payment when making your reservation.'):
        fail('conditions_shape', 'booking, payment and offer conditions')
    expiry = re.fullmatch(r'The offer is valid for Visa Platinum, Visa Signature, and Visa Infinite premium cardholders until ([A-Z][a-z]+ \d{1,2}, \d{4})[.]', paragraphs[3])
    if not expiry:
        fail('card_period', 'eligible cards and expiry')
    try:
        valid_until = datetime.strptime(expiry[1], '%B %d, %Y').date().isoformat()
    except ValueError:
        fail('card_period', 'expiry')
    full = ('Условия Visa Luxury Hotel Collection: ' + URL + '\n' + plain(owner)
            + '\nДополнительные условия программы: ' + PROVIDER)
    return {'benefit': '\n'.join(benefits), 'conditions': full,
            'activation': paragraphs[1] + '\n' + conditions[0] + '\n' + conditions[1] + '\n' + PROVIDER,
            'scope': {'eligible_cards': ['Visa Platinum', 'Visa Signature', 'Visa Infinite'],
                      'booking_notice_hours': int(notice[1]), 'visa_valid_until': valid_until,
                      'personal_card_eligibility_verified': False},
            'valid_until': valid_until,
            'warnings': ['linked_visa_hotels_html_read', 'other_linked_terms_not_fetched']}


async def collect(client, item):
    # Keep browser dependencies outside saved-evidence replay in the publisher.
    from public_transport import PublicSource

    source_link(item)
    child = PublicSource(client.browser, URL)
    child.deadline = getattr(client, 'deadline', float('inf'))
    try:
        await within_source_budget(client, child.__aenter__)
    except BaseException as exc:
        mark_read_failure(exc, 'context_open')
        raise
    primary = None
    try:
        raw = await within_source_budget(child, lambda: child.read(URL))
    except BaseException as exc:
        primary = exc
        mark_read_failure(exc, 'public_read')
        raise
    finally:
        try:
            await child.__aexit__(type(primary) if primary is not None else None,
                                  primary, primary.__traceback__ if primary is not None else None)
        except BaseException as cleanup:
            if primary is None or not isinstance(cleanup, Exception):
                mark_read_failure(cleanup, 'context_close')
                raise
            primary.diagnostic['cleanup_exception_chain'] = safe_exception_chain(cleanup)
    return capture_html(item, raw), sha(raw)
