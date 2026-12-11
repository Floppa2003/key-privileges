"""Owned Visa Tbilisi and Concierge rules, with the bank's contrary terms intact."""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone

from bs4 import BeautifulSoup

from expansion_common import compact, sha
from public_reward_projection import make_record, plain
from read_budget import within_source_budget
from source_diagnostics import ParseError, error_record, mark_read_failure, safe_exception_chain

SOURCE = 'solo_public_rules'
PROGRAM = 'SOLO Club — Bank of Georgia'
FAMILY = 'solo_visa_services_v1'
NATIVE_IDS = ('visa:fasttrack_tbilisi:signature', 'visa:fasttrack_tbilisi:platinum', 'visa:concierge')
VISA = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/'
PAGES = {'tbilisi': VISA + 'fast-track-georgia.html', 'concierge': VISA + 'concierge.html'}
TITLES = {'tbilisi': 'Make your journeys comfortable with the new Fast Track in Tbilisi',
          'concierge': 'Visa Concierge Service'}
BANK = 'https://bankofgeorgia.ge'
BANK_API = BANK + '/api/bog-b/offers-hub/get-offer-details?id='
BANK_IDS = {'tbilisi': 15369, 'concierge': 15372}
BANK_TITLES = {'tbilisi': 'VISA | Tbilisi Fast Track', 'concierge': 'VISA | Concierge'}
SOLO = 'https://www.solo.ge'
OVERVIEW = SOLO + '/ka/solo/fast-track'
TREE = SOLO + '/api/tree/getTree'
BOT = 'https://cngs.link/VisaConcierge.html'
FAQ = {
    'tbilisi': {
        'cards': ('For_which_cards_does_the_Fast_Track_service_work_', 'For which cards does the Fast Track service work?'),
        'limits': ('Are_there_limits_on_using_the_service_-copy', 'Are there limits on using the service?'),
        'arrival': ('Can_I_use_the_Fast_Track_service_after_arrival_-copy', 'Can I use the Fast Track service after arrival?'),
        'children': ('Can_I_bring_my_child_with_me_-copy', 'Can I bring my child with me?'),
        'benefit': ('What_are_the_benefits_of_the_Fast_Track_service_-copy', 'What are the benefits of the Fast Track service?'),
        'rolling': ('How_many_times_can_I_use_the_service_-copy', 'How many times can I use the service?'),
    },
    'concierge': {
        'hours': ('When_is_the_concierge_service_available_', 'When is the concierge service available?'),
        'where': ('Do_you_only_work_in_Georgia_', 'Do you only work in Georgia?'),
        'services': ('What_services_does_concierge_service_include_', 'What services does concierge service include?'),
        'cost': ('How_much_does_the_concierge_service_cost_', 'How much does the concierge service cost?'),
        'limitations': ('What_are_the_limitations_of_using_the_concierge_service_', 'What are the limitations of using the concierge service?'),
    },
}
BANK_FIELDS = ('campaignId', 'title', 'sourceChannel', 'soloCampaign', 'productCodes',
               'segmentTypes', 'startDate', 'endDate', 'generatedCampaignDesc', 'longDesc')
NOTICE = 'Публичные условия не подтверждают выпуск/активацию карты и личную доступность.'


def _fail(code, selector, matches=None):
    raise ParseError(code, selector=selector, matches=matches)


def _digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def _dict(value, selector):
    if not isinstance(value, dict):
        _fail('solo_visa_source_shape', selector)
    return value


def _text(value, selector):
    if not isinstance(value, str) or not value.strip() or len(value) > 20000:
        _fail('solo_visa_source_shape', selector)
    return plain(value)


def _one(items, code, selector):
    if len(items) != 1:
        _fail(code, selector, len(items))
    return items[0]


def _match(pattern, text, code, selector):
    match = re.fullmatch(pattern, compact(text), re.I)
    if not match:
        _fail(code, selector)
    return match


def _capture_html(raw, group):
    soup = BeautifulSoup(raw, 'html.parser')
    canonical = _one(soup.select('link[rel=canonical]'), 'solo_visa_html_identity', 'link[rel=canonical]')
    main = _one(soup.select('main#skipTo'), 'solo_visa_html_identity', 'main#skipTo')
    h1 = _one(main.select('h1'), 'solo_visa_html_identity', 'main#skipTo h1')
    if canonical.get('href') != PAGES[group] or compact(h1.get_text(' ', strip=True)) != TITLES[group]:
        _fail('solo_visa_html_identity', 'canonical/h1')
    answers, body_ids = {}, set()
    for key, (button_id, question) in FAQ[group].items():
        button = _one(main.select('button#' + button_id), 'solo_visa_faq_owner', 'button#' + button_id)
        if compact(button.get_text(' ', strip=True)) != question:
            _fail('solo_visa_faq_owner', 'button#' + button_id)
        body_id = button.get('aria-controls')
        if not isinstance(body_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,180}', body_id):
            _fail('solo_visa_faq_owner', 'button[aria-controls]')
        body = _one(main.select('#' + body_id), 'solo_visa_faq_owner', 'button[aria-controls] body')
        _text(str(body), 'faq.' + key)
        answers[key] = {'button_id': button_id, 'question': question, 'body_id': body_id, 'html': str(body)}
        body_ids.add(body_id)
    blocks = []
    if group == 'tbilisi':
        blocks = [str(n) for n in main.select('.richtext.section .cmp-txt')
                  if not any(p.get('id') in body_ids for p in n.parents)]
    cta = sorted(set(a.get('href') for a in main.select('a[href]') if a.get('href') == BOT))
    return {'url': PAGES[group], 'canonical': canonical['href'], 'title': compact(h1.get_text(' ', strip=True)),
            'faq': answers, 'blocks': blocks, 'cta': cta}


def _validate_html(owner, group):
    item = _dict(owner, 'visa')
    if (item.get('url') != PAGES[group] or item.get('canonical') != PAGES[group]
            or item.get('title') != TITLES[group]):
        _fail('solo_visa_html_identity', 'visa.canonical/title')
    answers = _dict(item.get('faq'), 'visa.faq')
    if set(answers) != set(FAQ[group]):
        _fail('solo_visa_faq_owner', 'visa.faq')
    bodies = []
    for key, (button_id, question) in FAQ[group].items():
        answer = _dict(answers[key], 'visa.faq.' + key)
        if answer.get('button_id') != button_id or answer.get('question') != question:
            _fail('solo_visa_faq_owner', 'visa.faq.' + key)
        html = _text(answer.get('html'), 'visa.faq.' + key + '.html')
        root = BeautifulSoup(answer['html'], 'html.parser')
        matches = root.find_all(id=answer.get('body_id')) if isinstance(answer.get('body_id'), str) else []
        _one(matches, 'solo_visa_faq_owner', 'visa.faq.' + key + '.body_id')
        bodies.append(question + '\n' + html)
    blocks = item.get('blocks')
    if not isinstance(blocks, list) or len(blocks) > 20 or (group == 'tbilisi' and not blocks):
        _fail('solo_visa_source_shape', 'visa.blocks')
    for block in blocks:
        _text(block, 'visa.blocks[]')
    if item.get('cta') != ([BOT] if group == 'concierge' else []):
        _fail('solo_visa_concierge_contact', 'visa.cta')
    return '\n'.join([plain(x) for x in blocks] + bodies)


def _capture_bank(response, group):
    data = _dict(_dict(response, 'bank.response').get('data'), 'bank.data')
    detail = _dict(data.get('offerDetails'), 'bank.data.offerDetails')
    fields = {key: copy.deepcopy(detail.get(key)) for key in BANK_FIELDS}
    for key in ('productCodes', 'segmentTypes'):
        if isinstance(fields[key], str):
            fields[key] = ';'.join(sorted(fields[key].split(';')))
    owner = {'url': BANK_API + str(BANK_IDS[group]), 'language': 'en',
             'page_url': BANK + '/en/offers-hub/details/' + str(BANK_IDS[group]), 'fields': fields}
    _validate_bank(owner, group)
    return owner


def _source_date(value):
    if type(value) is not int or not 946684800000 <= value <= 7258118400000 or value % 86400000:
        _fail('solo_visa_bank_date', 'bank.startDate/endDate')
    return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()


def _validate_bank(owner, group):
    item = _dict(owner, 'bank')
    expected_id = BANK_IDS[group]
    if (item.get('url') != BANK_API + str(expected_id) or item.get('language') != 'en'
            or item.get('page_url') != BANK + '/en/offers-hub/details/' + str(expected_id)):
        _fail('solo_visa_bank_identity', 'bank.url/language')
    data = _dict(item.get('fields'), 'bank.fields')
    if (set(data) != set(BANK_FIELDS) or data.get('campaignId') != expected_id
            or data.get('title') != BANK_TITLES[group] or data.get('sourceChannel') != 'OFFERS_HUB'
            or data.get('soloCampaign') is not True):
        _fail('solo_visa_bank_identity', 'bank.fields.campaignId/title/sourceChannel')
    for key in ('productCodes', 'segmentTypes'):
        value = data[key]
        if (not isinstance(value, str) or not re.fullmatch(r'[A-Z0-9_]+(?:;[A-Z0-9_]+)*', value)
                or value.split(';') != sorted(set(value.split(';'))) or 'SOLO' not in value.split(';')):
            _fail('solo_visa_bank_identity', 'bank.fields.' + key)
    if not {'VISA_CARDS', 'VISA_CREDIT_SIGNATURE', 'VISA_CREDIT_PLATINUM'} <= set(data['productCodes'].split(';')):
        _fail('solo_visa_bank_identity', 'bank.fields.productCodes')
    body = _text(data['longDesc'], 'bank.fields.longDesc')
    _text(data['generatedCampaignDesc'], 'bank.fields.generatedCampaignDesc')
    period = {'from': _source_date(data['startDate']), 'until': _source_date(data['endDate'])}
    if period['from'] > period['until']:
        _fail('solo_visa_bank_date', 'bank.startDate/endDate')
    if group == 'concierge':
        links = [a['href'] for a in BeautifulSoup(data['longDesc'], 'html.parser').select('a[href]')]
        if PAGES[group] not in links or 'contact your Private Banker' not in body:
            _fail('solo_visa_bank_identity', 'bank.fields.longDesc.concierge_link')
    return body, period


def _tree_binding(tree):
    found = []

    def walk(node, route):
        if not isinstance(node, dict):
            _fail('solo_visa_overview_route', 'tree.childs')
        part = node.get('endPoint')
        current = route + ([part] if part and part != 'root' else [])
        if current == ['solo', 'fast-track']:
            content = _dict(_dict(node.get('ka'), 'tree.ka').get('content'), 'tree.ka.content')
            found.append({'route': current, 'content_type': node.get('contentType'),
                          'language': 'ka', 'ref': content.get('$ref'), 'id': content.get('$id')})
        children = node.get('childs', [])
        if not isinstance(children, list):
            _fail('solo_visa_overview_route', 'tree.childs')
        for child in children:
            walk(child, current)
    walk(tree, [])
    binding = _one(found, 'solo_visa_overview_route', 'tree[route=solo/fast-track]')
    _validate_binding(binding)
    return binding


def _validate_binding(binding):
    b = _dict(binding, 'overview.tree_binding')
    if (b.get('route') != ['solo', 'fast-track'] or b.get('content_type') != 'App.Page.cmsBuilder'
            or b.get('language') != 'ka' or b.get('ref') != 'pages'
            or not isinstance(b.get('id'), str) or not re.fullmatch(r'[a-f0-9]{24}', b['id'])):
        _fail('solo_visa_overview_route', 'overview.tree_binding')
    return SOLO + '/api/pages/pages/' + b['id']


def _capture_overview(binding, response):
    data = _dict(_dict(response, 'overview.response').get('data'), 'overview.data')
    sections = data.get('sections')
    if data.get('name') != 'Fast Track' or not isinstance(sections, list):
        _fail('solo_visa_tbilisi_overview_owner', 'overview.data.name/sections')
    candidates = [s.get('section') for s in sections if isinstance(s, dict)
                  and isinstance(s.get('section'), dict) and s['section'].get('title') == 'Fast track: SOLO Visa']
    section = _one(candidates, 'solo_visa_tbilisi_overview_owner', 'overview.sections[title=Fast track: SOLO Visa]')
    return {'url': OVERVIEW, 'api_url': _validate_binding(binding), 'tree_binding': binding,
            'name': data['name'], 'title': section['title'], 'html': section.get('customDescription')}


def _overview_limits(owner, card):
    item = _dict(owner, 'overview')
    if (item.get('url') != OVERVIEW or item.get('api_url') != _validate_binding(item.get('tree_binding'))
            or item.get('name') != 'Fast Track' or item.get('title') != 'Fast track: SOLO Visa'):
        _fail('solo_visa_tbilisi_overview_owner', 'overview.url/name/title')
    _text(item.get('html'), 'overview.html')
    soup = BeautifulSoup(item['html'], 'html.parser')
    links = {a['href'] for a in soup.select('a[href]')}
    if not {BANK + '/ka/offers-hub/details/15369', BANK + '/ka/offers-hub/details/15388'} <= links:
        _fail('solo_visa_tbilisi_overview_owner', 'overview.linked_bank_campaigns')
    heading = _one([p for p in soup.find_all('p') if compact(p.get_text(' ', strip=True)) == 'თბილისის Fast Track:'],
                   'solo_visa_tbilisi_overview_owner', 'overview.p[Tbilisi Fast Track]')
    block = heading.find_next_sibling()
    if block is None or block.name != 'ul':
        _fail('solo_visa_tbilisi_overview_owner', 'overview.Tbilisi + ul')
    prefix = 'Visa ' + card + ' და Visa ' + card + ' Business ბარათით'
    clause = _one([compact(li.get_text(' ', strip=True)) for li in block.select('li')
                   if compact(li.get_text(' ', strip=True)).startswith(prefix)],
                  'solo_visa_tbilisi_overview_owner', 'overview.Tbilisi.li[card]')
    match = _match(re.escape(prefix) + r'\s*[—–-]\s*წელიწადში\s*(\d+)-ჯერ\s*\(დღეში\s*(\d+)\s*ვიზიტი\)',
                   clause, 'solo_visa_tbilisi_overview_owner', 'overview.Tbilisi.li[card]')
    return {'annual': int(match[1]), 'daily': int(match[2])}


def _visa_limits(owner, card):
    faq = owner['faq']
    limits = BeautifulSoup(faq['limits']['html'], 'html.parser')
    prefix = 'Visa ' + card + ' and Visa ' + card + ' Business'
    clause = _one([compact(li.get_text(' ', strip=True)) for li in limits.select('li')
                   if compact(li.get_text(' ', strip=True)).startswith(prefix)],
                  'solo_visa_tbilisi_limits', 'visa.faq.limits.li[card]')
    annual = _match(re.escape(prefix) + r'\s*[—–-]\s*(\d+) times? a year;?', clause,
                    'solo_visa_tbilisi_limits', 'visa.faq.limits.li[card]')
    rolling = compact(plain(faq['rolling']['html']))
    period = re.search(r'use the service (\d+) times? within (\d+) hours from the time of the previous use', rolling)
    repeated = re.search(re.escape(prefix) + r'(?:\s*[—–-]\s*| premium cards can use the service )(\d+) times', rolling)
    main_clauses = [compact(li.get_text(' ', strip=True)) for html in owner['blocks']
                    for li in BeautifulSoup(html, 'html.parser').select('li')]
    main_limit = _one([line for line in main_clauses if re.fullmatch('Visa ' + card + r' \d+ times? per year', line)],
                      'solo_visa_tbilisi_limits', 'visa.main.li[card]')
    main_value = int(re.search(r' (\d+) times?', main_limit)[1])
    if not period or not repeated or len({int(annual[1]), int(repeated[1]), main_value}) != 1:
        _fail('solo_visa_limits_internal_conflict', 'visa.limits/main/rolling')
    if 'These limits are combined, for both, arrival and departure.' not in rolling:
        _fail('solo_visa_tbilisi_limits', 'visa.faq.rolling.combined_scope')
    return {'annual': int(annual[1]), 'uses': int(period[1]), 'hours': int(period[2])}


def _tbilisi_fields(owner, native):
    card = 'Signature' if native == NATIVE_IDS[0] else 'Platinum'
    visa = _dict(owner.get('visa'), 'visa')
    visa_text = _validate_html(visa, 'tbilisi')
    bank_text, bank_period = _validate_bank(owner.get('bank'), 'tbilisi')
    overview = _overview_limits(owner.get('overview'), card)
    visa_limits = _visa_limits(visa, card)
    bank_match = re.search(r'^With Visa ' + card + r' card - (\d+) times? a year \((\d+) visits? per day\)$', bank_text, re.M)
    if not bank_match or 'The Limits apply jointly to both, Arrival and Departure Fast track' not in bank_text:
        _fail('solo_visa_tbilisi_limits', 'bank.longDesc.card_limits')
    bank_limits = {'annual': int(bank_match[1]), 'daily': int(bank_match[2])}
    if not all(value > 0 for row in (visa_limits, bank_limits, overview) for value in row.values()):
        _fail('solo_visa_tbilisi_limits', 'source_limits.positive')
    available = _one([compact(p.get_text(' ', strip=True)) for html in visa['blocks']
                      for p in BeautifulSoup(html, 'html.parser').select('p')
                      if compact(p.get_text(' ', strip=True)).startswith('The service is available to Visa Platinum')],
                     'solo_visa_tbilisi_scope', 'visa.availability')
    date_match = re.search(r'cardholders issued by Georgian banks until ([A-Za-z]+ \d{1,2}, \d{4})\.$', available)
    if not date_match:
        _fail('solo_visa_tbilisi_scope', 'visa.availability.country/expiry')
    try:
        until = datetime.strptime(date_match[1], '%B %d, %Y').date().isoformat()
    except ValueError:
        _fail('solo_visa_tbilisi_scope', 'visa.availability.expiry')
    for marker in ('physical or already added in Wallet', 'Apple Pay', 'Google Pay',
                   'POS-terminal', 'second floor', 'arrival area'):
        if marker not in visa_text:
            _fail('solo_visa_tbilisi_scope', 'visa.redemption')
    source_limits = {'visa': visa_limits, 'bank': bank_limits, 'solo_overview': overview}
    # Calendar days and rolling hours are distinct even if their integers agree.
    summary = (f"Visa — {visa_limits['annual']}/год, {visa_limits['uses']} проход за {visa_limits['hours']} ч от предыдущего; "
               f"банк — {bank_limits['annual']}/год, {bank_limits['daily']}/день; "
               f"обзор SOLO — {overview['annual']}/год, {overview['daily']}/день")
    conflict = (len({visa_limits['annual'], bank_limits['annual'], overview['annual']}) > 1
                or bank_limits['daily'] != overview['daily'] or 'hours' in visa_limits)
    benefit = 'Доступ к Fast Track в аэропорту Тбилиси по Visa ' + card
    benefit += '; условия требуют уточнения: ' + summary if conflict else ': ' + summary
    activation = ('Приложите физическую карту или карту в Apple Pay / Google Pay к POS у Fast Track. '
                  'Вылет — второй этаж зоны отправления; прилёт — зона прибытия и паспортного контроля.')
    conditions = ('Условия по источникам: ' + summary + '.\n'
                  'Лимит прилёта и вылета общий. Перед использованием уточните действующий лимит по карте.\n'
                  'Visa — ' + PAGES['tbilisi'] + '\n' + visa_text + '\n'
                  'Банковская карточка — ' + owner['bank']['page_url'] + '\n' + bank_text + '\n'
                  + owner['bank']['fields']['generatedCampaignDesc'] + '\n'
                  'Обзор SOLO — ' + OVERVIEW + '\n' + plain(owner['overview']['html']) + '\n' + NOTICE)
    warnings = ['source_conditions_conflict'] if conflict else []
    result = {'benefit': benefit, 'conditions': conditions, 'activation': activation, 'category': 'Путешествия',
              'valid_until': until, 'warnings': warnings,
              'scope': {'eligible_card': 'Visa ' + card, 'issuer_country': 'Georgia',
                        'airport': 'Tbilisi International Airport', 'source_limits': source_limits,
                        'bank_campaign_period': bank_period}}
    if until != bank_period['until']:
        result['warnings'].append('source_dates_conflict_with_owned_conditions')
        result['date_conflict_evidence'] = [available, owner['bank']['fields']['generatedCampaignDesc']]
    return result


def _concierge_fields(owner):
    visa = _dict(owner.get('visa'), 'visa')
    visa_text = _validate_html(visa, 'concierge')
    bank_text, bank_period = _validate_bank(owner.get('bank'), 'concierge')
    cost = compact(plain(visa['faq']['cost']['html']))
    match = _match(r'This is a free service for (.+) cardholders\. You pay only for goods and services ordered through the service\. '
                   r'This service is not available for holders of other cards\.', cost,
                   'solo_visa_concierge_cost_scope', 'visa.faq.cost')
    cards = re.split(r',\s*|\s+and\s+', match[1])
    if len(cards) != len(set(cards)) or not {'Visa Platinum', 'Visa Signature'} <= set(cards) <= {'Visa Platinum', 'Visa Signature', 'Visa Infinite'}:
        _fail('solo_visa_concierge_cost_scope', 'visa.faq.cost.cards')
    hours = _match(r'We are available (\d+) hours a day, (\d+) days a week\.', plain(visa['faq']['hours']['html']),
                   'solo_visa_concierge_hours', 'visa.faq.hours')
    if not 1 <= int(hours[1]) <= 24 or not 1 <= int(hours[2]) <= 7:
        _fail('solo_visa_concierge_hours', 'visa.faq.hours')
    benefit = 'Бесплатный консьерж Visa ' + hours[1] + '/' + hours[2] + ' для ' + ', '.join(cards)
    activation = 'Официальный Visa Concierge: ' + BOT + '. Банковская активация: contact your Private Banker.'
    conditions = ('Услуги консьержа бесплатны; заказанные товары и услуги оплачиваются отдельно.\n'
                  'Visa — ' + PAGES['concierge'] + '\n' + visa_text + '\n'
                  'Официальный контакт: ' + BOT + '\n'
                  'Банковская карточка — ' + owner['bank']['page_url'] + '\n' + bank_text + '\n'
                  'Срок банковской карточки: ' + owner['bank']['fields']['generatedCampaignDesc'] + '\n'
                  'На странице услуги Visa срок окончания не указан.\n' + NOTICE)
    return {'benefit': benefit, 'conditions': conditions, 'activation': activation, 'category': 'Консьерж',
            'warnings': ['ordered_goods_and_services_paid_separately', 'visa_service_expiry_not_published'],
            'scope': {'eligible_cards': cards, 'service_hours_per_day': int(hours[1]),
                      'service_days_per_week': int(hours[2]), 'bank_campaign_period': bank_period}}


def _evidence(group, native, owner):
    binding = {'projection_family': FAMILY, 'projection_version': 1, 'native': native,
               'url': PAGES[group], 'owner': copy.deepcopy(owner)}
    return {**binding, 'page_sha256': _digest(owner), 'page_hash_method': 'canonical_owned_json_sha256',
            'evidence_sha256': _digest(binding)}


def source_fields(evidence):
    e = _dict(evidence, 'public_reward_evidence')
    native = e.get('native')
    group = 'tbilisi' if native in NATIVE_IDS[:2] else 'concierge'
    binding = {key: e.get(key) for key in ('projection_family', 'projection_version', 'native', 'url', 'owner')}
    if (native not in NATIVE_IDS or e.get('projection_family') != FAMILY or e.get('projection_version') != 1
            or e.get('url') != PAGES[group] or e.get('page_hash_method') != 'canonical_owned_json_sha256'
            or e.get('page_sha256') != _digest(e.get('owner')) or e.get('evidence_sha256') != _digest(binding)):
        _fail('solo_visa_evidence_identity', 'public_reward_evidence')
    owner = _dict(e['owner'], 'owner')
    if set(owner) != ({'visa', 'bank', 'overview'} if group == 'tbilisi' else {'visa', 'bank'}):
        _fail('solo_visa_evidence_identity', 'owner.source_set')
    result = _tbilisi_fields(owner, native) if group == 'tbilisi' else _concierge_fields(owner)
    result['scope'].update(member_tier='SOLO CLUB', personal_eligibility_verified=False)
    result['warnings'].append('public_package_terms_not_personal_entitlement')
    return dict(result, native=native, program=PROGRAM, partner='Visa / SOLO Club — Bank of Georgia',
                title=result['benefit'], url=e['url'], kind='tier_benefit', link_kind='page_block',
                locator='Visa owned FAQ + bank campaign' + (' + SOLO Tbilisi CMS block' if group == 'tbilisi' else ''),
                terms=[{'kind': 'partner_privilege', 'fragment': result['benefit']}], document_details={})


async def collect(client, report, now):
    # Saved source_fields replay is independent of the collector's browser SDK.
    from public_transport import PublicSource

    rows, groups, reads = [], {}, []
    for group, natives in (('tbilisi', NATIVE_IDS[:2]), ('concierge', NATIVE_IDS[2:])):
        active_url = PAGES[group]

        async def read_at(source_url, url, *, json_read=False, **kwargs):
            nonlocal active_url
            active_url = url
            child = PublicSource(client.browser, source_url)
            # Set the inherited absolute deadline before context/TLS setup.
            child.deadline = getattr(client, 'deadline', float('inf'))
            try:
                await within_source_budget(client, child.__aenter__)
            except BaseException as exc:
                mark_read_failure(exc, 'context_open')
                raise
            primary = None
            try:
                result = await within_source_budget(child, lambda: child.json(url, **kwargs) if json_read else child.read(url))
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
            reads.append({'url': url, 'sha256': _digest(result) if json_read else sha(result),
                          'hash_method': 'canonical_json_sha256' if json_read else 'raw_utf8_sha256'})
            return result

        try:
            raw = await read_at(PAGES[group], PAGES[group])
            owner = {'visa': _capture_html(raw, group)}
            bank_url = BANK_API + str(BANK_IDS[group])
            bank = await read_at(BANK + '/en/offers-hub/details/' + str(BANK_IDS[group]), bank_url,
                                 json_read=True, language='en')
            owner['bank'] = _capture_bank(bank, group)
            if group == 'tbilisi':
                tree = await read_at(OVERVIEW, TREE, json_read=True, method='POST',
                                     data={'checksum': None}, content_type='application/json', language='ka')
                binding = _tree_binding(tree)
                api_url = _validate_binding(binding)
                cms = await read_at(OVERVIEW, api_url, json_read=True, language='ka')
                owner['overview'] = _capture_overview(binding, cms)
            entries = [_evidence(group, native, owner) for native in natives]
            # Atomic per service: a partial Tbilisi pair cannot look complete.
            prepared = [make_record(SOURCE, entry, now) for entry in entries]
            rows.extend(prepared)
            groups[group] = {'complete': True, 'native_ids': list(natives), 'accepted': len(prepared)}
        except Exception as exc:
            # Projection validates several sources after all reads. Attribute
            # semantic errors to their owning source, not the last request.
            selector = getattr(exc, 'diagnostic', {}).get('selector', '')
            if isinstance(exc, ParseError) and selector.startswith('visa.'):
                active_url = PAGES[group]
            elif isinstance(exc, ParseError) and selector.startswith('bank.'):
                active_url = BANK_API + str(BANK_IDS[group])
            elif isinstance(exc, ParseError) and selector.startswith('overview.tree_binding'):
                active_url = TREE
            error = error_record(exc, 'visa_services_' + group, active_url)
            error.update(url=active_url, native=natives[0], affected_native_ids=list(natives))
            report['errors'].append(error)
            groups[group] = {'complete': False, 'native_ids': list(natives), 'accepted': 0}
    coverage = {'projection_family': FAMILY, 'complete': all(v['complete'] for v in groups.values()),
                'expected_native_ids': list(NATIVE_IDS), 'accepted': len(rows), 'groups': groups, 'reads': reads}
    return rows, coverage
