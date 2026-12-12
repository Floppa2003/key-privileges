"""Kutaisi's bank-linked Visa offer and its owned operational PDF."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, urlsplit

from bs4 import BeautifulSoup

from expansion_common import compact, sha
from known_pdf import pdf_pages
from normalized import text as normalized_text
from public_reward_projection import plain
from read_budget import within_source_budget
from source_diagnostics import ParseError, mark_read_failure, safe_exception_chain

CAMPAIGN = 17817
VISA_OFFER = '177748'
VISA_URL = 'https://www.visa.com.ge/en_ge/visa-offers-and-perks/kutaisi-business-lounge-powered-by-visa/177748'
API_URL = 'https://www.visa.com.ge/offers/api/offer/177748?locale=en_ge&siteId=www.visa.com.ge'
PDF_URL = 'https://www.visa.com.ge/content/dam/VCOM/regional/cemea/georgia/pay-with-visa/promotions/lunge-operational-checklist.pdf'
PDF_LABEL = 'Operational Information Checklist'
VISA_TITLE = 'Access the Premium Servises (Business Lounge and Fast Track) at Kutaisi International Airport with Visa Premium cards'
VISA_FIELDS = ('offerId', 'offerTitle', 'merchantList', 'seoHrefUrls', 'offerCopy',
               'merchantTerms', 'validityFromDate', 'validityToDate',
               'promotionFromDateTime', 'promotionToDateTime')
BANK_FIELDS = ('campaignId', 'title', 'sourceChannel', 'productCodes', 'segmentTypes',
               'startDate', 'endDate', 'generatedCampaignDesc', 'longDesc')


def fail(reason, selector=None):
    raise ParseError('solo_visa_kutaisi_' + reason, selector=selector)


def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def one(values, selector):
    if len(values) != 1:
        fail('owner', selector)
    return values[0]


def match(pattern, value, selector):
    found = re.fullmatch(pattern, compact(value))
    if not found:
        fail('clause_shape', selector)
    return found


def source_link(item):
    if (item.get('campaignId') != CAMPAIGN or item.get('title') != 'Kutaisi International Airport'
            or not {'SOLO', 'VISA_CARDS'} <= set((item.get('productCodes') or '').split(';'))
            or not plain(item.get('longDesc') or '').startswith('SOLO Visa cardholders can enjoy access')):
        fail('bank_identity', 'campaignId/title/productCodes/longDesc')
    links = BeautifulSoup(item['longDesc'], 'html.parser').select('a[href]')
    node = one(links, 'bank longDesc a[href]')
    value = node.get('href')
    parsed = urlsplit(value)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    if (parsed._replace(query='').geturl() != VISA_URL
            or query not in ([], [('sortKey', 'isFeaturedOffer'), ('reverse', 'false')])):
        fail('bank_link', 'bank longDesc Visa offer link')
    return {'url': value, 'canonical': VISA_URL, 'label': compact(plain(node))}


def _periods(item, offer):
    bank = {}
    for key, field in (('from', 'startDate'), ('until', 'endDate')):
        value = item.get(field)
        if type(value) is not int or not 946684800000 <= value <= 7258118400000 or value % 86400000:
            fail('bank_period', field)
        bank[key] = datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
    visa = {}
    for key, field, full in (('from', 'validityFromDate', 'promotionFromDateTime'),
                             ('until', 'validityToDate', 'promotionToDateTime')):
        value = offer.get(field)
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            fail('visa_period', field)
        try:
            visa[key] = date.fromisoformat(value).isoformat()
            literal = datetime.strptime(offer[full], '%b %d, %Y %H:%M GMT').date().isoformat()
        except (ValueError, KeyError, TypeError):
            fail('visa_period', full)
        if literal != visa[key]:
            fail('visa_period', full)
    if bank['from'] > bank['until'] or visa['from'] > visa['until']:
        fail('period_order')
    return bank, visa


def _visa(offer):
    if (not isinstance(offer, dict) or set(offer) != set(VISA_FIELDS)
            or offer.get('offerId') != VISA_OFFER or offer.get('offerTitle') != VISA_TITLE
            or offer.get('seoHrefUrls') != [{'pageUrl': VISA_URL, 'locale': 'en_ge'}]):
        fail('visa_identity', 'offerId/title/seoHrefUrls')
    merchant = one(offer.get('merchantList') or [], 'merchantList')
    if merchant.get('merchant') != 'Kutaisi Business Lounge powered by Visa':
        fail('visa_identity', 'merchantList.merchant')
    for field in ('offerCopy', 'merchantTerms'):
        value = offer.get(field)
        if (not isinstance(value, dict) or not isinstance(value.get('richText'), str)
                or not 20 <= len(value['richText']) <= 20_000):
            fail('visa_copy', field)
    terms = offer['merchantTerms']['richText'].replace('\\"', '"')
    node = one(BeautifulSoup(terms, 'html.parser').select('a[href]'), 'merchantTerms owned PDF')
    if node.get('href') != PDF_URL or compact(plain(node)) != PDF_LABEL:
        fail('pdf_link', 'merchantTerms Operational Information Checklist')
    text = plain(offer['offerCopy']['richText'])
    legal = plain(terms)
    if ('Bank of Georgia' not in legal or 'Visa Platinum, Visa Signature, and Visa Infinite' not in legal
            or 'issued in Georgia' not in legal or 'Kutaisi International Airport' not in legal):
        fail('visa_card_scope', 'merchantTerms Georgia issuers')
    quotas = {}
    for card, clause in (
            ('Visa Platinum', r' cardholders can visit up to (\d{1,3}) times per year, in total, combined for both business lounge and Fast Track[.]'),
            ('Visa Signature', r' cardholders - up to (\d{1,3}) times, in total, combined for business lounge and Fast Track[.]')):
        regex = re.escape(card) + clause
        found = re.search(regex, compact(text))
        if not found or int(found[1]) < 1:
            fail('visa_quota', card)
        quotas[card] = int(found[1])
    daily = re.search(r'All cards are limited to (\d{1,2}) entries per day', text)
    if not daily or int(daily[1]) < 1:
        fail('visa_quota', 'daily combined usage')
    if not all(value in text for value in ('POS', 'physical card or digital wallet', 'Apple Pay', 'Google Pay')):
        fail('visa_activation', 'offerCopy POS/card/wallet')
    return text, legal, quotas, int(daily[1])


def _operations(pages):
    if not isinstance(pages, list) or not 1 <= len(pages) <= 8:
        fail('pdf_page_bound')
    for number, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or set(page) != {'number', 'text', 'sha256'}
                or page['number'] != number or not isinstance(page['text'], str)
                or not page['text'].strip() or page['sha256'] != sha(page['text'])):
            fail('pdf_page_binding')
    full = '\n'.join(page['text'] for page in pages)
    if (len(full) > 24_000 or not compact(full).startswith('Business Lounge Powered by Visa ' + PDF_LABEL)
            or re.findall(r'(?m)^\s*(\d{1,2})[.]\s+', full) != [str(i) for i in range(1, 11)]):
        fail('pdf_inventory', 'title and ten numbered sections')
    blocks = [compact(re.split(r'(?m)^\s*\d{1,2}[.]\s+', block, maxsplit=1)[0])
              for block in re.split(r'•\s*', full)[1:]]

    def answer(question):
        block = one([block for block in blocks if block.startswith(question)], question)
        return compact(block.rsplit('?', 1)[-1])

    if answer('Is the lounge operating 24/7?') != 'კი / Yes':
        fail('operating_hours', '24/7 answer')
    price = match(r'Yes, (\d{1,3})\$ / კი, (\d{1,3})\$',
                  answer('Can passengers purchase lounge access at the entrance?'), 'retail entry')
    children = match(r'Children under (\d{1,2}) year old/(\d{1,2}) წლამდე ბავშვები დაიშვებიან უფასოდ ზრდასრულ პირთან ერთად[.]',
                     answer('Children under which age are admitted free of charge?'), 'children age')
    if price[1] != price[2] or children[1] != children[2]:
        fail('bilingual_value_conflict', 'retail price/child age')
    entry = match(r'გაფრენამდე (\d{1,2}) საათით ადრე',
                  answer('How many hours before departure can passengers enter the lounge?'), 'entry hours')
    stay = match(r'(\d{1,2}) საათი', answer('What is the maximum stay duration?'), 'stay hours')
    boarding = answer('What documents must passengers present (boarding pass, Visa Premium Card)?')
    if boarding != 'Boarding Pass, ფიზიკური ან ვოლეთი / ჩასხდომის ბარათი,':
        fail('boarding_documents', 'boarding pass/card/wallet')
    if (answer('Is there a maximum number of children per adult guest?') != 'No / არა'
            or answer('What is the procedure when the lounge reaches full capacity?') != 'მომლოდინეთა სია'
            or answer('Is there a priority access hierarchy (business class, VIP , Visa Premium cardholders)?') != 'No / არა'
            or answer('Are there queue or waiting procedures for passengers?') != 'Yes / კი'):
        fail('access_policy', 'children/capacity/priority/queue')
    delayed = answer('What is the policy if flights are delayed or rescheduled?')
    if not all(value in delayed for value in ('უნდა დატოვოს ლაუნჯის ტერიტორია',
                                             'გადაიხადოს შესვლის საფასური', 'გაატაროს ლიმიტი')):
        fail('delay_policy', 'leave/pay/redeem another visit')
    return {'hours': '24/7', 'retail_entry_usd': int(price[1]),
            'children_free_under_age': int(children[1]), 'children_require_adult': True,
            'children_per_adult_limit': None, 'entry_before_departure_hours': int(entry[1]),
            'maximum_stay_hours': int(stay[1]), 'boarding_pass_required': True,
            'physical_card_or_wallet': True, 'capacity_waitlist': True,
            'priority_access': False, 'delayed_flight_policy_source': delayed}, full, boarding


def parse_document(item, response, data):
    link = source_link(item)
    if not isinstance(response, dict):
        fail('visa_identity', 'offer response')
    offer = {key: copy.deepcopy(response.get(key)) for key in VISA_FIELDS}
    _visa(offer)
    from pdf_archive import capture_if_enabled, validated_sha
    capture_if_enabled(data)
    document_sha = validated_sha(data)
    pages = [{'number': i, 'text': text.strip(), 'sha256': sha(text.strip())}
             for i, text in enumerate(pdf_pages(data), 1)]
    result = {'version': 1, 'campaign_id': CAMPAIGN, 'visa_offer_id': VISA_OFFER,
              'bank_link': link, 'bank_sha256': digest({k: item.get(k) for k in BANK_FIELDS}),
              'visa_url': VISA_URL, 'visa_api_url': API_URL, 'url': PDF_URL,
              'anchor_label': PDF_LABEL, 'api': offer, 'api_sha256': digest(offer),
              'document_sha256': document_sha, 'pages': pages}
    result['binding_sha256'] = digest(result)
    source_fields(item, result)
    return result


def source_fields(item, evidence):
    link = source_link(item)
    keys = {'version', 'campaign_id', 'visa_offer_id', 'bank_link', 'bank_sha256',
            'visa_url', 'visa_api_url', 'url', 'anchor_label', 'api', 'api_sha256',
            'document_sha256', 'pages', 'binding_sha256'}
    if (not isinstance(evidence, dict) or set(evidence) != keys or evidence.get('version') != 1
            or evidence.get('campaign_id') != CAMPAIGN or evidence.get('visa_offer_id') != VISA_OFFER
            or evidence.get('bank_link') != link or evidence.get('url') != PDF_URL
            or evidence.get('visa_url') != VISA_URL or evidence.get('visa_api_url') != API_URL
            or evidence.get('anchor_label') != PDF_LABEL
            or evidence.get('bank_sha256') != digest({k: item.get(k) for k in BANK_FIELDS})
            or evidence.get('api_sha256') != digest(evidence.get('api'))
            or not isinstance(evidence.get('document_sha256'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', evidence['document_sha256'])
            or evidence.get('binding_sha256') != digest({k: v for k, v in evidence.items() if k != 'binding_sha256'})):
        fail('evidence_binding')
    text, legal, visa_quotas, visa_daily = _visa(evidence['api'])
    operations, full_pdf, boarding = _operations(evidence['pages'])
    bank_period, visa_period = _periods(item, evidence['api'])
    body = plain(item['longDesc'])
    bank_quotas = {}
    for card in ('Visa Platinum', 'Visa Signature'):
        found = re.search(r'SOLO ' + card + r' [–-] (\d{1,3}) uses per year across both services combined', body)
        if not found or int(found[1]) < 1:
            fail('bank_quota', card)
        bank_quotas[card] = int(found[1])
    daily = re.search(r'a maximum of (\d{1,2}) times per day in total', body)
    if (not daily or int(daily[1]) < 1
            or 'does not require any specific spending on your card' not in body):
        fail('bank_usage', 'combined daily limit/no spending')
    bank_label = item['generatedCampaignDesc']
    visa_label = 'Visa offer period: ' + visa_period['from'] + ' — ' + visa_period['until']
    period_conflict = bank_period != visa_period
    quota_conflict = bank_quotas != visa_quotas or int(daily[1]) != visa_daily
    summary = ('Лаунж работает 24/7. Вход за ' + str(operations['entry_before_departure_hours'])
               + ' часа до вылета; максимальное пребывание — ' + str(operations['maximum_stay_hours'])
               + ' часа. Дети младше ' + str(operations['children_free_under_age'])
               + ' лет бесплатно со взрослым. Обычный платный вход — '
               + str(operations['retail_entry_usd']) + ' USD. Посадочный и физическая карта либо мобильный кошелёк обязательны. '
                 'При заполнении зала — очередь, без приоритетного входа. При задержке рейса после разрешённого времени '
                 'нужно выйти, оплатить следующий вход либо использовать ещё один доступный проход.')
    conditions = ('Связанные условия Visa для Кутаиси: ' + VISA_URL + '\n' + text + '\n' + legal
                  + '\n' + bank_label + '\n' + visa_label + '\n' + summary
                  + '\nОфициальный operational PDF: ' + PDF_URL + '\n' + full_pdf)
    if period_conflict:
        conditions += '\nСрок требует уточнения: периоды банка и Visa различаются; дата окончания банковской записи сохранена.'
    if quota_conflict:
        conditions += '\nЛимиты в карточке банка и условиях Visa различаются; обе версии приведены в своих источниках.'
    # Keep raw page text and document hashes intact; display text must match
    # make_offer's whitespace contract so evidence replay remains exact.
    return {'conditions': normalized_text(conditions, markup=False), 'activation': summary + '\n' + boarding,
            'scope': {'bank_period': bank_period, 'visa_period': visa_period,
                      'bank_shared_annual_uses': bank_quotas, 'visa_shared_annual_uses': visa_quotas,
                      'daily_combined_uses': int(daily[1]), 'visa_daily_combined_uses': visa_daily,
                      'spending_required': False, 'operations': operations,
                      'quota_conflict': quota_conflict, 'personal_card_eligibility_verified': False},
            'date_conflict_evidence': [bank_label, visa_label] if period_conflict else [],
            'warnings': ['linked_visa_kutaisi_pdf_read'] + (['source_date_conflict'] if period_conflict else [])
                        + (['source_conditions_conflict'] if quota_conflict else []),
            'document_details': {'document_sha256': evidence['document_sha256'],
                                 'public_aliases': [PDF_URL], 'discovery_label': PDF_LABEL,
                                 'extraction_method': 'solo_source_owned_pdf_v1'}}


async def collect(client, item):
    # Saved-evidence replay in the publisher does not need browser dependencies.
    from public_transport import PublicSource

    source_link(item)
    child = PublicSource(client.browser, VISA_URL)
    child.deadline = getattr(client, 'deadline', float('inf'))
    try:
        await within_source_budget(client, child.__aenter__)
    except BaseException as exc:
        exc.source_url = VISA_URL
        mark_read_failure(exc, 'context_open')
        raise
    primary = None
    url, phase = API_URL, 'visa_offer_json'
    try:
        response = await within_source_budget(child, lambda: child.json(API_URL))
        if not isinstance(response, dict):
            fail('visa_identity', 'offer response')
        _visa({key: response.get(key) for key in VISA_FIELDS})
        url, phase = PDF_URL, 'visa_operational_pdf'
        data = await within_source_budget(child, lambda: child.read_pdf(PDF_URL))
        phase = 'visa_operational_pdf_parse'
        return await within_source_budget(child, lambda: asyncio.to_thread(parse_document, item, response, data))
    except BaseException as exc:
        primary = exc
        exc.source_url = url
        mark_read_failure(exc, 'public_read')
        exc.diagnostic['source_step'] = phase
        raise
    finally:
        try:
            await child.__aexit__(type(primary) if primary is not None else None,
                                  primary, primary.__traceback__ if primary is not None else None)
        except BaseException as cleanup:
            if primary is None or not isinstance(cleanup, Exception):
                cleanup.source_url = url
                mark_read_failure(cleanup, 'context_close')
                raise
            primary.diagnostic['cleanup_exception_chain'] = safe_exception_chain(cleanup)
