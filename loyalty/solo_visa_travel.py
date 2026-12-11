"""Source-owned Visa travel terms and Bank of Georgia's separately scoped offer.

Consumer card quotas are read from their own HTML/PDF clauses. Business and
Wealth wording is retained as context, never promoted to a SOLO card entitlement.
Each two-card family is atomic: a missing mandatory document keeps both old rows.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from expansion_common import compact, identity, sha
from known_pdf import pdf_pages
from public_reward_projection import make_record
from read_budget import within_source_budget
from solo_pdf_transport import checked_pair, checked_url, read_pdf as read_bound_pdf
from source_diagnostics import ParseError, ReadError, error_record

SOURCE = 'solo_public_rules'
PROGRAM = 'SOLO Club — Bank of Georgia'
FAMILY = 'solo_visa_travel_v1'
ORIGIN = 'https://www.visa.com.ge'
BANK_ORIGIN = 'https://bankofgeorgia.ge'
BANK_API = BANK_ORIGIN + '/api/bog-b/offers-hub/get-offer-details?id='
NATIVE_IDS = (
    'visa:dragonpass:signature', 'visa:dragonpass:platinum',
    'visa:fasttrack_international:signature', 'visa:fasttrack_international:platinum',
)
GROUPS = {
    'dragonpass': {
        'url': ORIGIN + '/en_GE/pay-with-visa/promotions/airport-lounge-access.html',
        'title': 'DragonPass is a new provider of business lounges for Visa premium cardholders',
        'heading': 'Free access to business lounges under the DragonPass program with Visa Platinum, Visa Signature and Visa Infinite premium cards!*',
        'activation': 'How to use the offer?',
        'label': 'Rules of the Promo',
        'pdf_dir': '/content/dam/VCOM/regional/cemea/genericcis/paywithvisa/promotions/airport-lounge-access/',
        'pdf_title': 'Rules of the Promo “Airport Lounges”',
        'bank_id': 15373, 'bank_title': 'VISA | Dragonpass',
    },
    'fasttrack_international': {
        'url': ORIGIN + '/en_GE/pay-with-visa/promotions/fast_track_international.html',
        'title': 'Fast Track International with premium Visa cards',
        'heading': 'Number of services available throughout the year:',
        'activation': 'How to use the Fast Track service from Visa:',
        'countries': 'Countries and airports where the Fast Track service is available',
        'label': 'Promotion rules',
        'pdf_dir': '/content/dam/VCOM/regional/cemea/genericcis/paywithvisa/promotions/fast_track_international/',
        'pdf_title': 'Rules of the Campaign “FastTrack International”',
        'bank_id': 15388, 'bank_title': 'VISA | Fast Track International',
    },
}
FAQ_REQUIRED = {
    'dragonpass': (
        'Cards available to participate in the program',
        'Can I bring my guests to the lounge? Do we need to travel together?',
        'Why was I denied access to the lounge?',
        'How to get to the lounges?', 'Can I use a physical card to enter the lounge?',
        'How long can I use the free visits program?',
    ),
    'fasttrack_international': (
        'In which airports is the Fast Track service available?',
        'For which cards is the Fast Track service available?',
        'Are there any limits on the use of the service?',
        'Can I use the Fast Track service upon arrival?',
        'When should I activate the Fast Track service?',
        'Does the Fast Track service apply to family members?',
        'Which transactions are taken into account for spending limit, and which are not?',
        'Are transactions from a mobile phone (token) taken into account?',
        'How is a month calculated?', 'Is the number of trades taken into account?',
        'What happens if funds are returned to the account (for example, an item is returned)?',
        'If the card was issued only a few days ago and there hasn’t been an opportunity to spend the required amount, is it still possible to use airport services?',
        'Are there any additional requirements that the card must meet?',
        'How is the calculation period for free use of airport services determined?',
        'Are free visits carried over to the next period (year)?',
    ),
}
MONTHS = {name: index for index, name in enumerate(
    ('January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
     'September', 'October', 'November', 'December'), 1)}
HASH = re.compile(r'[a-f0-9]{64}')
NUMBER = r'([1-9][0-9]*(?:[.,][0-9]+)?)'


def _fail(code, selector, matches=None):
    raise ParseError(code, selector=selector, matches=matches)


def _digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def _text(value, selector, maximum=40000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        _fail('solo_visa_source_shape', selector)
    return compact(value)


def _one(items, selector):
    if len(items) != 1:
        _fail('solo_visa_owner_not_unique', selector, len(items))
    return items[0]


def _match(pattern, value, selector, flags=0):
    matches = list(re.finditer(pattern, value, flags))
    return _one(matches, selector)


def _bound(main, title):
    h = _one([h for h in main.find_all('h2') if compact(h.get_text(' ', strip=True)) == title], 'h2=' + title)
    parent = h.find_parent('div', class_='h2-title')
    if parent is None or 'section' not in parent.get('class', []):
        _fail('solo_visa_heading_owner', 'div.h2-title.section')
    result = []
    for sibling in parent.next_siblings:
        if not getattr(sibling, 'name', None):
            continue
        if 'h2-title' in sibling.get('class', []):
            break
        result.append(sibling)
    if not result:
        _fail('solo_visa_empty_section', 'h2=' + title)
    return result


def _nodes_text(nodes):
    return '\n'.join(compact(n.get_text(' ', strip=True)) for n in nodes if n.get_text(' ', strip=True))


def _pdf_url(group, value):
    cfg = GROUPS[group]
    try:
        u = urlsplit(value)
        valid = (u.scheme == 'https' and u.netloc == 'www.visa.com.ge' and not u.query and not u.fragment
                 and not u.username and not u.password and u.port is None
                 and u.path.startswith(cfg['pdf_dir']) and re.fullmatch(r'[A-Za-z0-9_-]+[.]pdf', u.path[len(cfg['pdf_dir']):]))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        _fail('solo_visa_pdf_url_scope', 'main rules PDF href')
    return value


def _html_owner(group, raw):
    cfg = GROUPS[group]
    if not isinstance(raw, str) or not 100 < len(raw) < 2000000:
        _fail('solo_visa_html_shape', 'html')
    soup = BeautifulSoup(raw, 'html.parser')
    main = _one(soup.select('main#skipTo'), 'main#skipTo')
    canonical = _one(soup.select('link[rel=canonical]'), 'link[rel=canonical]').get('href')
    if canonical != cfg['url']:
        _fail('solo_visa_page_identity', 'link[rel=canonical]')
    title = _one([h for h in main.find_all(['h1', 'h2'])
                  if compact(h.get_text(' ', strip=True)) == cfg['title']], 'main page title')
    qa = []
    for panel in main.select('div.panel.section'):
        headings = panel.select('dt h3')
        if not headings:
            continue
        question = compact(_one(headings, 'FAQ dt h3').get_text(' ', strip=True))
        answer = compact(_one(panel.select('dd'), 'FAQ dd').get_text(' ', strip=True))
        if not question or not answer or question in [q['question'] for q in qa]:
            _fail('solo_visa_faq_owner', 'main div.panel.section')
        qa.append({'question': question, 'answer': answer})
    if not 1 <= len(qa) <= 80 or not set(FAQ_REQUIRED[group]) <= {q['question'] for q in qa}:
        _fail('solo_visa_missing_faq', 'main div.panel.section')
    link = _one([a for a in main.select('a[href]')
                 if compact(a.get_text(' ', strip=True)) == cfg['label']], 'a label=' + cfg['label'])
    pdf_url = _pdf_url(group, urljoin(cfg['url'], link['href']))
    limit_nodes = _bound(main, cfg['heading'])
    activation_nodes = _bound(main, cfg['activation'])
    owner = {'canonical': canonical, 'page_title': compact(title.get_text(' ', strip=True)),
             'limit_heading': cfg['heading'], 'activation_heading': cfg['activation'],
             'faq': qa, 'pdf_url': pdf_url, 'pdf_label': cfg['label']}
    if group == 'dragonpass':
        rich = [n for n in limit_nodes if 'richtext' in n.get('class', [])]
        if len(rich) != 2:
            _fail('solo_visa_lounge_limit_owner', 'lounge limits div.richtext.section', len(rich))
        owner['limits'] = [compact(n.get_text(' ', strip=True)) for n in rich]
        tabs = _one([n for n in activation_nodes if 'tabs-container' in n.get('class', [])], 'lounge activation div.tabs-container')
        owner['activation'] = compact(tabs.get_text(' ', strip=True))
    else:
        stacks = [n for n in limit_nodes if 'cardStack' in n.get('class', [])]
        consumer = []
        for stack in stacks:
            items = [[compact(h.get_text(' ', strip=True)) for h in n.select('h3')] for n in stack.select('.item')]
            if {n[0] for n in items if len(n) == 2} == {'Visa Platinum', 'Visa Signature', 'Visa Infinite'}:
                consumer.append(items)
        owner['limits'] = _one(consumer, 'consumer cardStack .item h3 pair')
        owner['activation'] = _nodes_text([n for n in activation_nodes if 'richtext' in n.get('class', [])])
        country_nodes = _bound(main, cfg['countries'])
        drawer = _one([n for n in country_nodes if 'drawercomponent' in n.get('class', [])], 'country div.drawercomponent.section')
        owner['country_heading'] = cfg['countries']
        owner['country_intro'] = _nodes_text([n for n in country_nodes if 'richtext' in n.get('class', [])])
        owner['issuer_scope'] = _nodes_text([n for n in country_nodes if 'cardStack' in n.get('class', [])])
        # All detailed country instructions stay in the original HTML. Preserve
        # the material named window/name/route caveats and all airport headings.
        owner['airport_headings'] = [compact(h.get_text(' ', strip=True))
                                     for h in drawer.select('h3, h4, button.vs-accordion-button')]
        owner['airport_caveats'] = [compact(n.get_text(' ', strip=True)) for n in drawer.find_all(['p', 'li'])
                                   if any(t in n.get_text(' ', strip=True) for t in
                                          ('IMPORTANT', '20-minute', 'Schengen', 'Check-In Lounge', 'priority security lane'))]
    return owner


def _faq(owner, question):
    return _one([q['answer'] for q in owner['faq'] if q['question'] == question], 'FAQ=' + question)


def _validate_html(group, owner):
    cfg = GROUPS[group]
    if (not isinstance(owner, dict) or owner.get('canonical') != cfg['url']
            or owner.get('page_title') != cfg['title'] or owner.get('limit_heading') != cfg['heading']
            or owner.get('activation_heading') != cfg['activation'] or owner.get('pdf_label') != cfg['label']):
        _fail('solo_visa_html_owner_identity', 'owner.html')
    _pdf_url(group, owner.get('pdf_url'))
    qa = owner.get('faq')
    if (not isinstance(qa, list) or not 1 <= len(qa) <= 80
            or any(not isinstance(q, dict) or set(q) != {'question', 'answer'} for q in qa)):
        _fail('solo_visa_faq_owner', 'owner.html.faq')
    questions = [_text(q['question'], 'FAQ question', 1000) for q in qa]
    if len(questions) != len(set(questions)) or not set(FAQ_REQUIRED[group]) <= set(questions):
        _fail('solo_visa_faq_owner', 'owner.html.faq')
    for q in qa:
        _text(q['answer'], 'FAQ answer', 9000)
    _text(owner.get('activation'), 'owner.html.activation', 4000)
    if group == 'dragonpass':
        if not isinstance(owner.get('limits'), list) or len(owner['limits']) != 2:
            _fail('solo_visa_lounge_limit_owner', 'owner.html.limits')
        for value in owner['limits']:
            _text(value, 'owner.html.limits', 4000)
    else:
        items = owner.get('limits')
        if (not isinstance(items, list) or len(items) != 3 or any(not isinstance(i, list) or len(i) != 2 for i in items)
                or {i[0] for i in items} != {'Visa Platinum', 'Visa Signature', 'Visa Infinite'}
                or owner.get('country_heading') != cfg['countries']):
            _fail('solo_visa_cardstack_owner', 'owner.html.consumer cardStack')
        for key in ('country_intro', 'issuer_scope'):
            _text(owner.get(key), 'owner.html.' + key, 4000)
        for key in ('airport_headings', 'airport_caveats'):
            if not isinstance(owner.get(key), list) or not 1 <= len(owner[key]) <= 150:
                _fail('solo_visa_airport_owner', 'owner.html.' + key)
            for value in owner[key]:
                _text(value, 'owner.html.' + key, 2000)


def _pdf_owner(data, url, label, final_url=None):
    try:
        pages = [compact(p) for p in pdf_pages(data)]
    except (ValueError, TypeError) as exc:
        _fail('solo_visa_pdf_native_text', 'PDF native text')
    if not pages or any(not p for p in pages) or sum(map(len, pages)) > 24000:
        _fail('solo_visa_pdf_text_bound', 'PDF pages')
    return {'url': url, 'final_url': final_url or url, 'label': label, 'document_sha256': sha(data),
            'pages': pages, 'text_sha256': _digest(pages)}


def _validate_pdf(owner, *, group=None, bank_faq=False):
    if (not isinstance(owner, dict) or set(owner) != {'url', 'final_url', 'label', 'document_sha256', 'pages', 'text_sha256'}
            or not isinstance(owner.get('document_sha256'), str) or not HASH.fullmatch(owner['document_sha256'])
            or not isinstance(owner.get('pages'), list) or not 1 <= len(owner['pages']) <= 10
            or any(not isinstance(p, str) or not p or len(p) > 16000 for p in owner['pages'])
            or sum(map(len, owner['pages'])) > 24000 or owner.get('text_sha256') != _digest(owner['pages'])):
        _fail('solo_visa_pdf_evidence_identity', 'owner.pdf')
    full = ' '.join(owner['pages'])
    if bank_faq:
        checked_pair(owner['url'], owner['final_url'])
        if owner['label'] != 'Bank of Georgia DragonPass FAQ':
            _fail('solo_visa_bank_faq_identity', 'bank FAQ discovery label')
        for heading in ('Can I bring guests with me to the lounge?', 'For what period are the free visits counted?',
                        'In what case can I be charged a fee after visiting the lounge?'):
            _match(re.escape(heading), full, 'bank FAQ=' + heading)
        _match(r'calendar year', full, 'bank FAQ calendar period')
    else:
        _pdf_url(group, owner['url'])
        if owner['final_url'] != owner['url'] or owner['label'] != GROUPS[group]['label']:
            _fail('solo_visa_pdf_evidence_identity', 'PDF discovery identity')
        _match(re.escape(GROUPS[group]['pdf_title']), full, 'PDF title')
        _match(r'Bank\s+[–—]|Bank shall mean', full, 'PDF Bank definition')
        if 'Georgia' not in full or 'Visa Platinum' not in full or 'Visa Signature' not in full:
            _fail('solo_visa_pdf_card_scope', 'PDF Definitions')
    return full


def _clause(full, start, end):
    begin = _match(r'(?<![\d.])' + re.escape(start) + r'\.\s+', full, 'PDF clause ' + start)
    finish = _match(r'(?<![\d.])' + re.escape(end) + r'\.\s+', full, 'PDF clause ' + end)
    if finish.start() <= begin.start():
        _fail('solo_visa_pdf_clause_order', 'PDF clause ' + start)
    return full[begin.start():finish.start()].strip()


def _bank_owner(group, response):
    if not isinstance(response, dict) or not isinstance(response.get('data'), dict):
        _fail('solo_visa_bank_shape', 'data.offerDetails')
    detail = response['data'].get('offerDetails')
    if not isinstance(detail, dict):
        _fail('solo_visa_bank_shape', 'data.offerDetails')
    detail = copy.deepcopy(detail)
    # These anonymous response attributes change without changing public rules.
    detail.pop('daysLeft', None)
    detail.pop('isOfferActivated', None)
    for key in ('productCodes', 'segmentTypes'):
        value = detail.get(key)
        if not isinstance(value, str):
            _fail('solo_visa_bank_shape', 'data.offerDetails.' + key)
        detail[key] = ';'.join(sorted(set(value.split(';'))))
    return {'api_url': BANK_API + str(GROUPS[group]['bank_id']),
            'url': BANK_ORIGIN + '/en/offers-hub/details/' + str(GROUPS[group]['bank_id']),
            'owned_sha256': _digest(detail), 'offerDetails': detail}


def _validate_bank(group, owner):
    cfg = GROUPS[group]
    if (not isinstance(owner, dict) or owner.get('api_url') != BANK_API + str(cfg['bank_id'])
            or owner.get('url') != BANK_ORIGIN + '/en/offers-hub/details/' + str(cfg['bank_id'])
            or not isinstance(owner.get('owned_sha256'), str) or not HASH.fullmatch(owner['owned_sha256'])):
        _fail('solo_visa_bank_identity', 'owner.bank')
    d = owner.get('offerDetails')
    if (not isinstance(d, dict) or owner['owned_sha256'] != _digest(d)
            or type(d.get('campaignId')) is not int or d['campaignId'] != cfg['bank_id']
            or compact(d.get('title')) != cfg['bank_title'] or d.get('sourceChannel') != 'OFFERS_HUB'
            or d.get('soloCampaign') is not True or not isinstance(d.get('productCodes'), str)
            or not {'SOLO', 'VISA_CARDS'} <= set(d['productCodes'].split(';'))
            or not isinstance(d.get('segmentTypes'), str) or 'SOLO' not in d['segmentTypes'].split(';')):
        _fail('solo_visa_bank_identity', 'data.offerDetails campaign/title/product/segment')
    body = _text(d.get('longDesc'), 'data.offerDetails.longDesc', 16000)
    soup = BeautifulSoup(body, 'html.parser')
    if len([a for a in soup.select('a[href]') if a['href'] == cfg['url']]) != 1:
        _fail('solo_visa_bank_visa_binding', 'data.offerDetails.longDesc Visa href')
    dates = []
    for key in ('startDate', 'endDate'):
        value = d.get(key)
        if type(value) is not int or not 946684800000 <= value <= 4102444800000:
            _fail('solo_visa_bank_date', 'data.offerDetails.' + key)
        dates.append(datetime.fromtimestamp(value / 1000, tz=timezone.utc).date().isoformat())
    literal = _text(d.get('generatedCampaignDesc'), 'data.offerDetails.generatedCampaignDesc', 1000)
    printed = _match(r'Promotion period: (\d{2}\.\d{2}\.\d{4})-(\d{2}\.\d{2}\.\d{4})', literal, 'bank promotion period')
    if dates != [datetime.strptime(v, '%d.%m.%Y').date().isoformat() for v in printed.groups()] or dates[0] > dates[1]:
        _fail('solo_visa_bank_date_conflict', 'data.offerDetails dates/generatedCampaignDesc')
    return d, compact(soup.get_text(' ', strip=True)), dates


def _bank_faq_href(bank):
    soup = BeautifulSoup(bank['offerDetails']['longDesc'], 'html.parser')
    candidates = [a['href'] for a in soup.select('a[href]')
                  if a.find_parent('p') and 'frequently asked question' in a.find_parent('p').get_text(' ', strip=True).casefold()]
    url = _one(candidates, 'bank longDesc FAQ link')
    checked_url(url)
    return url


def _period(full, group):
    if group == 'dragonpass':
        pattern = r'Promotion Period [–—] period from \d{2}:\d{2}:\d{2} of (\d{2}\.\d{2}\.\d{4}) to \d{2}:\d{2}:\d{2} of (\d{2}\.\d{2}\.\d{4})'
    else:
        pattern = r'Terms of Validity shall mean the period from \d{2}:\d{2}:\d{2} of (\d{2}\.\d{2}\.\d{4}) to \d{2}:\d{2}:\d{2} of (\d{2}\.\d{2}\.\d{4})'
    match = _match(pattern, full, 'PDF program interval')
    dates = [datetime.strptime(v, '%d.%m.%Y').date().isoformat() for v in match.groups()]
    if dates[0] > dates[1]:
        _fail('solo_visa_period_order', 'PDF program interval')
    return dates


def _html_date(value, selector):
    match = _match(r'(' + '|'.join(MONTHS) + r') (\d{1,2}), (\d{4})', value, selector)
    try:
        return datetime(int(match[3]), MONTHS[match[1]], int(match[2])).date().isoformat()
    except ValueError:
        _fail('solo_visa_date_shape', selector)


def _document(owner):
    return {'document_sha256': owner['document_sha256'],
            'public_aliases': list(dict.fromkeys([owner['url'], owner['final_url']])),
            'discovery_label': owner['label'], 'extraction_method': 'native_pdf_text_with_reviewed_clause_parser'}


def _entry(group, card, html, pdf, bank, bank_faq, raw):
    owner = {'html': html, 'pdf': pdf, 'bank': bank}
    if bank_faq is not None:
        owner['bank_faq'] = bank_faq
    bounded = {'source_key': group, 'native': 'visa:' + group + ':' + card,
               'owner': copy.deepcopy(owner), 'locator': 'Visa ' + group + ' / ' + card + ' / Bank of Georgia campaign ' + str(GROUPS[group]['bank_id'])}
    return {**bounded, 'projection_version': 2, 'projection_family': FAMILY, 'url': GROUPS[group]['url'],
            'page_sha256': _digest(html), 'page_hash_method': 'canonical_owned_html_sha256', 'owner_sha256': _digest(bounded)}


def source_fields(evidence):
    e = evidence
    if not isinstance(e, dict):
        _fail('solo_visa_evidence_identity', 'public_reward_evidence')
    try:
        identity(e, SOURCE)
    except ValueError:
        _fail('solo_visa_evidence_identity', 'public_reward_evidence')
    group = e.get('source_key')
    bounded = {key: e.get(key) for key in ('source_key', 'native', 'owner', 'locator')}
    if (e.get('projection_version') != 2 or e.get('projection_family') != FAMILY or group not in GROUPS
            or e.get('native') not in NATIVE_IDS or e['native'].split(':')[1] != group
            or e.get('url') != GROUPS[group]['url'] or e.get('page_hash_method') != 'canonical_owned_html_sha256'
            or e.get('owner_sha256') != _digest(bounded) or not isinstance(e.get('owner'), dict)):
        _fail('solo_visa_evidence_identity', 'public_reward_evidence')
    card = e['native'].split(':')[2]
    card_name = 'Visa ' + card.title()
    owner = e['owner']
    if set(owner) != {'html', 'pdf', 'bank'} | ({'bank_faq'} if group == 'dragonpass' else set()):
        _fail('solo_visa_evidence_shape', 'owner document set')
    html = owner['html']
    _validate_html(group, html)
    if e['page_sha256'] != _digest(html):
        _fail('solo_visa_evidence_identity', 'owned HTML digest')
    full = _validate_pdf(owner['pdf'], group=group)
    if owner['pdf']['url'] != html['pdf_url']:
        _fail('solo_visa_document_binding', 'HTML/PDF href')
    bank, bank_text, bank_dates = _validate_bank(group, owner['bank'])
    program_dates = _period(full, group)
    warnings = ['public_package_terms_not_personal_entitlement']
    notes = ['Публичные условия не подтверждают выпуск/активацию карты и личную доступность.',
             'Срок банковской акции и срок общей программы Visa относятся к разным областям; окончание общей программы не продлевает банковскую акцию.']
    document = _document(owner['pdf'])
    selected_pdf = full
    if group == 'dragonpass':
        baseline = _match(r'at least ' + NUMBER + r' GEL payment transactions with their card throughout (\d+) days before the visit', html['limits'][0], 'lounge baseline spend')
        quotas = _match(r'Visa Platinum cardholders can visit up to (\d+) times per year, Visa Signature cardholders - up to (\d+) times', html['limits'][0], 'lounge consumer annual quotas')
        unlimited = _match(r'Visa Platinum and Visa Signature cardholder has made a transaction of ' + NUMBER + r' GEL (\d+) days prior to the visit to the lounge, the cardholder will enjoy unlimited number of visits', html['limits'][1], 'lounge consumer unlimited clause')
        count = quotas[1 if card == 'platinum' else 2]
        benefit = f'DragonPass для {card_name}: до {count} посещений в год при оплатах от {baseline[1]} GEL за {baseline[2]} дней по условиям Visa.'
        for a, b in [('1.1.1', '1.2'), ('2.1', '2.2'), ('2.4', '2.5'), ('2.5', '3'), ('5.5', '5.6')]:
            _clause(full, a, b)
        _match(r'valid for (\d+) hours', _clause(full, '2.1', '2.2'), 'lounge QR validity')
        _match(r'Turnover limit is established by each Bank separately', _clause(full, '2.5', '3'), 'lounge issuing bank turnover')
        html_end = _html_date(_faq(html, 'How long can I use the free visits program?'), 'lounge Georgia end')
        faq_pdf = owner['bank_faq']
        if faq_pdf['url'] != _bank_faq_href(owner['bank']):
            _fail('solo_visa_bank_faq_binding', 'bank FAQ href')
        bank_faq_text = _validate_pdf(faq_pdf, bank_faq=True)
        document['additional_documents'] = [_document(faq_pdf)]
        notes += [f'Отдельное условие безлимита: {unlimited[1]} GEL и {unlimited[2]} дней; источник использует «a transaction», поэтому способ суммирования уточните у банка.',
                  'PDF передаёт определение порога расходов банку; доступный остаток и применимость проверьте в Visa Airport Companion.',
                  'Гости должны лететь тем же рейсом. Бесплатные гостевые посещения не подтверждены; банковский FAQ описывает как гостевые исключения, так и возможную плату.',
                  f'Грузинская страница Visa: до {html_end}; общий PDF Visa: до {program_dates[1]}. Продление грузинского предложения из общего PDF не следует.']
        if 'SOLO' in bank_text and 'Wealth' in bank_text:
            notes.append('Банковская страница смешивает SOLO и Wealth: обещание безлимита и банковское исключение последних дней сохраняются в её отдельной области и не заменяют квоту выбранной карты Visa.')
            warnings.append('source_conditions_conflict')
        if 'VisaUkraine.html' in full:
            notes.append('Общий PDF указывает украинский маршрут чатбота; для регистрации используется текущая инструкция грузинской страницы Visa и приложение.')
            warnings.append('source_conditions_conflict')
        html_terms = '\n'.join(html['limits'])
        extra_conditions = '\nBank of Georgia DragonPass FAQ: ' + faq_pdf['url'] + '\n' + bank_faq_text
    else:
        item = _one([i for i in html['limits'] if i[0] == card_name], 'consumer cardStack=' + card_name)
        quantity = _match(r'x(\d+)', item[1], 'consumer cardStack quantity')
        quota_faq = _faq(html, 'Are there any limits on the use of the service?')
        annual = _match(re.escape(card_name) + r' [–—-] (\d+) vouchers per year', quota_faq, 'Fast Track annual FAQ=' + card_name)
        if quantity[1] != annual[1]:
            _fail('solo_visa_cardstack_faq_conflict', 'consumer quota cardStack/FAQ')
        clauses = {i: _clause(full, i, j) for i, j in
                   [('2.2.1', '2.2.2'), ('2.2.2', '2.2.3'), ('2.2.3', '2.2.4'), ('2.2.4', '2.3')]}
        own = clauses['2.2.1' if card == 'platinum' else '2.2.2']
        _match(re.escape(card_name) + r' Cardholders', own, 'PDF own card clause')
        cap = _match(r'not more than (\d+) \([^)]*\) QR codes', own, 'PDF own campaign quota')
        day = _match(r'(?:no|not) more than (\d+) \([^)]*\) QR code per day', own, 'PDF own daily quota')
        month = _match(r'(?:no|not) more than (\d+) \([^)]*\) QR code per month', own, 'PDF own monthly quota')
        if 'within the Term of Validity of the Campaign' not in own:
            _fail('solo_visa_pdf_quota_period', 'PDF own quota period')
        benefit = f'Fast Track International для {card_name}: до {cap[1]} QR за срок кампании по PDF; HTML — {annual[1]} в год. Не более {day[1]} в день и {month[1]} в месяц.'
        selected_pdf = full
        removed = ['2.2.2', '2.2.3', '2.2.4'] if card == 'platinum' else ['2.2.1', '2.2.3']
        for key in removed:
            selected_pdf = selected_pdf.replace(clauses[key], '')
        selected_pdf = compact(selected_pdf)
        if card == 'signature':
            special = clauses['2.2.4']
            _match(r'holding Visa Signature,', special, 'PDF special airport card set')
            special_cap = _match(r'no more than (\d+) \([^)]*\) QR codes per calendar year', special, 'PDF special airport quota')
            airports = re.findall(r'\(([A-Z]{3})\)', special)
            if not airports or len(airports) != len(set(airports)):
                _fail('solo_visa_pdf_airport_group', 'PDF 2.2.4 airports')
            notes.append(f'Для группы аэропортов {", ".join(airports)} в PDF указан отдельный предел {special_cap[1]} за календарный год; это не подтверждает отдельную квоту в каждом аэропорту.')
        for a, b in [('1.1.1', '1.2'), ('1.6', '2'), ('2.1', '2.2'), ('2.3', '2.4'), ('2.5', '2.6'), ('2.7', '3'), ('5.5', '5.6')]:
            _clause(full, a, b)
        _match(r'5\.7\. These Rules, as amended, shall enter into legal force on (\d{2}\.\d{2}\.\d{4})', full, 'PDF edition')
        _match(r'issued by banks of Georgia', html['issuer_scope'], 'HTML Georgia card issue scope')
        html_end = _html_date(html['issuer_scope'], 'HTML Fast Track end')
        lookback = _faq(html, 'How is a month calculated?')
        _match(r'last (\d+) days before the current date.*last (\d+) days', lookback, 'Fast Track spending lookback')
        inventory = _faq(html, 'In which airports is the Fast Track service available?')
        listed = re.findall(r'\(([A-Z]{3})\)', inventory)
        if not listed or len(listed) != len(set(listed)):
            _fail('solo_visa_airport_inventory', 'Fast Track airport FAQ')
        extra = sorted(set(re.findall(r'\(([A-Z]{3})\)', ' '.join(html['airport_headings']))) - set(listed))
        notes += ['HTML считает посещения за год, а PDF ограничивает их сроком кампании. Доступный остаток и трактовку лимитов проверьте в Visa Concierge.',
                  'Интервалы получения QR сохранены в формулировке «no later than». HTML перечисляет отдельные аэропорты, PDF — страны; допустимое время уточните при выдаче ваучера.',
                  'Основное правило — один держатель карты. PDF допускает банковские исключения для сопровождающих; бесплатные проходы гостей не подтверждены.',
                  'В источниках различается состав аэропортов и направления обслуживания. Наличие и терминал проверьте в Visa Concierge перед получением QR.',
                  f'Грузинская страница Visa: до {html_end}; общий PDF Visa: до {program_dates[1]}.']
        if extra:
            notes.append('Подробные инструкции упоминают ' + ', '.join(extra) + ', которых нет в кратком списке аэропортов FAQ; их доступность не считается подтверждённой объединением списков.')
        warnings.append('source_conditions_conflict')
        html_terms = '\n'.join(('Consumer cards: ' + json.dumps(html['limits'], ensure_ascii=False), html['country_intro'],
                                html['issuer_scope'], '\n'.join(html['airport_headings']), '\n'.join(html['airport_caveats'])))
        extra_conditions = ''
    activation = html['activation']
    qa_text = '\n'.join(q['question'] + '\n' + q['answer'] for q in html['faq'])
    conditions = '\n'.join((html_terms, qa_text,
                             'Общие правила Visa — выбранная карта: ' + owner['pdf']['url'], selected_pdf,
                             'Отдельная банковская акция Bank of Georgia: ' + owner['bank']['url'],
                             bank['generatedCampaignDesc'], bank_text, extra_conditions, '\n'.join(notes)))
    if len(conditions) > 39000 or len(json.dumps(e, ensure_ascii=False)) > 45000:
        _fail('solo_visa_evidence_cell_bound', 'conditions/evidence JSON')
    # This bank/card privilege needs both the bank campaign and Visa program.
    # Their intersection is an availability bound, not a same-scope date clash.
    valid_from, valid_until = max(bank_dates[0], program_dates[0]), min(bank_dates[1], program_dates[1], html_end)
    if valid_from > valid_until:
        _fail('solo_visa_nonoverlapping_periods', 'bank/Georgia HTML/general PDF intervals')
    return {'native': e['native'], 'program': PROGRAM, 'partner': 'Visa / SOLO Club / Bank of Georgia',
            'title': benefit, 'benefit': benefit, 'conditions': conditions, 'activation': activation,
            'url': e['url'], 'category': 'Путешествия', 'kind': 'tier_benefit', 'link_kind': 'page_block',
            'locator': e['locator'], 'valid_from': valid_from, 'valid_until': valid_until,
            'terms': [{'kind': 'partner_privilege', 'fragment': benefit}],
            'scope': {'member_tier': 'SOLO CLUB', 'eligible_card': card_name, 'issuer_country': 'Georgia',
                      'bank_campaign_id': str(bank['campaignId']), 'personal_eligibility_verified': False},
            'warnings': sorted(set(warnings)), 'document_details': document}


async def _read(client, operation):
    try:
        return await within_source_budget(client, operation)
    except (ParseError, ReadError):
        raise
    except (RuntimeError, TimeoutError) as exc:
        reason = str(exc)
        if isinstance(exc, TimeoutError):
            reason = 'solo_visa_read_timeout'
        if not re.fullmatch(r'[a-z][a-z0-9_-]{0,159}', reason):
            reason = 'solo_visa_transport_failure'
        raise ReadError(reason, error_type=type(exc).__name__) from exc


async def collect(client, report, now):
    # The publisher validates saved HTML/PDF evidence without browser imports.
    from public_transport import PublicSource

    rows = []
    covered = {}
    for group, cfg in GROUPS.items():
        url, phase = cfg['url'], 'visa_html'
        natives = ['visa:' + group + ':' + card for card in ('signature', 'platinum')]
        try:
            source = PublicSource(client.browser, cfg['url'])
            source.deadline = getattr(client, 'deadline', float('inf'))
            await _read(client, source.__aenter__)
            try:
                raw = await _read(source, lambda: source.read(url))
                html = _html_owner(group, raw)
                url, phase = html['pdf_url'], 'visa_pdf'
                data = await _read(source, lambda: source.read_pdf(url))
                pdf = _pdf_owner(data, url, cfg['label'])
                _validate_pdf(pdf, group=group)
            finally:
                await source.__aexit__(None, None, None)
            url, phase = BANK_API + str(cfg['bank_id']), 'bank_binding'
            bank_source = PublicSource(client.browser, url)
            bank_source.deadline = getattr(client, 'deadline', float('inf'))
            await _read(client, bank_source.__aenter__)
            try:
                response = await _read(bank_source, lambda: bank_source.json(url, language='en'))
                bank = _bank_owner(group, response)
                _validate_bank(group, bank)
                bank_faq = None
                if group == 'dragonpass':
                    url, phase = _bank_faq_href(bank), 'bank_faq_pdf'
                    data, final = await _read(bank_source, lambda: read_bound_pdf(bank_source, url))
                    bank_faq = _pdf_owner(data, url, 'Bank of Georgia DragonPass FAQ', final)
                    _validate_pdf(bank_faq, bank_faq=True)
            finally:
                await bank_source.__aexit__(None, None, None)
            phase, url = 'visa_projection', cfg['url']
            entries = [_entry(group, card, html, pdf, bank, bank_faq, raw) for card in ('signature', 'platinum')]
            # Validate both cards before appending either row to the output.
            for entry in entries:
                source_fields(entry)
            group_rows = [make_record(SOURCE, entry, now) for entry in entries]
            rows.extend(group_rows)
            covered[group] = {'complete': True, 'accepted': natives,
                              'raw_html_sha256': sha(raw), 'full_bank_response_sha256': _digest(response),
                              'document_sha256': pdf['document_sha256'],
                              'additional_document_sha256': [bank_faq['document_sha256']] if bank_faq else []}
        except Exception as exc:
            # The two-card family is the failure boundary, including PDF parser
            # and projection errors. CancelledError remains a BaseException and
            # propagates, so enclosing task cancellation is never swallowed.
            report['errors'].append({**error_record(exc, phase, url), 'native': ','.join(natives), 'url': url})
            covered[group] = {'complete': False, 'accepted': []}
    return rows, {'complete': all(x['complete'] for x in covered.values()), 'groups': covered,
                  'expected': list(NATIVE_IDS), 'accepted': [r['native_id'] for r in rows]}
