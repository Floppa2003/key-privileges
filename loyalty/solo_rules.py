"""Anonymous SOLO Club rules from owned bank blocks and official Visa sources.

The CMS contains old modal copy and unrelated products. Only the exact blocks
rendered by the reviewed page components are used. Independent external groups
preserve card-specific airport and concierge rules from current HTML and PDFs.
"""
from __future__ import annotations

import copy
import json
import re
from decimal import Decimal

from expansion_common import compact, identity, reported, sha
from public_reward_projection import make_record, plain
from read_budget import within_source_budget
from source_diagnostics import ParseError, error_record

SOURCE = 'solo_public_rules'
PROGRAM = 'SOLO Club — Bank of Georgia'
ROOT = 'https://www.solo.ge/en/solo/become-solo'
ORIGIN = 'https://www.solo.ge'
PAGES = {
    'packages': (ROOT, ORIGIN + '/api/new-become-solo/pages/637354f4c84fb1f774d16bae'),
    'debit': (ORIGIN + '/en/solo/banking/cards/debit-cards', ORIGIN + '/api/debit-cards/pages/641db04d62f905f77cca2b97'),
    'credit': (ORIGIN + '/en/solo/banking/cards/credit-cards', ORIGIN + '/api/pages/pages/641dcadbc84fb1f774d18501'),
    'insurance': (ORIGIN + '/en/solo/products/travel-insurance', ORIGIN + '/api/pages/pages/65f0138ef050c50008543908'),
    'travel': (ORIGIN + '/en/solo/lifestyle/travels-hub?tab=season', ORIGIN + '/api/pages/pages/6866321686a0570007b37142'),
}
TABLE = 'data.packageStep.packagesSection'
# Card names are identities, not quantities or terms. Those remain source text.
TABLE_RULES = {
    'card:visa-signature': ('Visa Signature', r'Visa Signature \d+ physical or digital cards? for free'),
    'card:mastercard-world-elite': ('Mastercard World Elite', r'Mastercard World Elite \d+ physical or digital cards? for free'),
    'card:visa-platinum': ('Visa Platinum', r'Visa Platinum \d+ physical or digital cards? for free'),
    'card:amex-platinum': ('AmEx Platinum', r'AmEx Platinum'),
    'concierge:visa': ('SOLO Visa Concierge', r'SOLO Visa Concierge'),
}
INSURED_CARDS = {
    'SOLO CLUB Visa Signature': 'insurance:visa-signature',
    'SOLO Premium Visa Platinum': 'insurance:visa-platinum',
    'AmEx Platinum': 'insurance:amex-platinum',
}
BASE_NATIVE_IDS = frozenset(TABLE_RULES) | frozenset(INSURED_CARDS.values()) | {
    'concierge:personal', 'points:plus', 'points:mr',
}
NUMBER = r'([0-9]+(?:[.,][0-9]+)?)'


def _fail(code, selector, matches=None):
    raise ParseError(code, selector=selector, matches=matches)


def _dict(value, selector):
    if not isinstance(value, dict):
        _fail('solo_rule_source_shape', selector)
    return value


def _list(value, selector):
    if not isinstance(value, list) or not 1 <= len(value) <= 200 or any(not isinstance(x, dict) for x in value):
        _fail('solo_rule_source_shape', selector)
    return value


def _at(value, path):
    current = value
    traversed = []
    for key in path.split('.'):
        traversed.append(key)
        if not isinstance(current, dict) or key not in current:
            _fail('solo_rule_source_shape', '.'.join(traversed))
        current = current[key]
    return current


def _text(value, selector, *, empty=False):
    if not isinstance(value, str) or len(value) > 16000:
        _fail('solo_rule_source_shape', selector)
    result = plain(value).strip()
    if not result and not empty:
        _fail('solo_rule_source_shape', selector)
    return result


def _one(items, predicate, selector):
    matches = [item for item in _list(items, selector) if predicate(item)]
    if len(matches) != 1:
        _fail('solo_rule_owner_not_unique', selector, len(matches))
    return matches[0]


def _digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def _evidence(key, native, owner, locator, response):
    bounded = dict(source_key=key, native=native, owner=copy.deepcopy(owner), locator=locator)
    return {**bounded, 'projection_version': 1, 'url': PAGES[key][0], 'api_url': PAGES[key][1],
            'page_sha256': _digest(response), 'page_hash_method': 'canonical_json_sha256',
            'owner_sha256': _digest(bounded)}


def _table_owner(section, native):
    card, pattern = TABLE_RULES[native]
    candidates = []
    for si, group in enumerate(_list(section.get('features'), TABLE + '.features')):
        for ri, label in enumerate(_list(group.get('items'), TABLE + '.features.items')):
            if re.fullmatch(pattern, compact(label.get('title')), re.I):
                candidates.append((si, ri, label))
    if len(candidates) != 1:
        _fail('solo_rule_owner_not_unique', TABLE + '.features.items[title=' + card + ']', len(candidates))
    si, ri, label = candidates[0]
    owner = {'label': label, 'row': [si, ri], 'branches': {}}
    for branch in ('packages', 'nonResidentPackages'):
        path = TABLE + '.' + branch + '[packageName=SoloC]'
        package = _one(section.get(branch), lambda x: x.get('packageName') == 'SoloC', path)
        if compact(package.get('title')).casefold() != 'solo club':
            _fail('solo_rule_table_cell_identity', path + '.title')
        groups = _list(package.get('features'), path + '.features')
        if si >= len(groups):
            _fail('solo_rule_source_shape', path + '.features')
        items = _list(groups[si].get('items'), path + '.features.items')
        if ri >= len(items):
            _fail('solo_rule_source_shape', path + '.features.items')
        owner['branches'][branch] = {'packageName': package['packageName'], 'title': package['title'], 'cell': items[ri]}
    return owner


def _table_fields(native, owner):
    card, pattern = TABLE_RULES[native]
    label = _dict(owner.get('label'), TABLE + '.label')
    title = _text(label.get('title'), TABLE + '.label.title')
    if not re.fullmatch(pattern, compact(title), re.I):
        _fail('solo_rule_table_cell_identity', TABLE + '.label.title')
    branches = _dict(owner.get('branches'), TABLE + '.branches')
    checks = []
    for branch in ('packages', 'nonResidentPackages'):
        context = _dict(branches.get(branch), TABLE + '.' + branch)
        cell = _dict(context.get('cell'), TABLE + '.' + branch + '.cell')
        if context.get('packageName') != 'SoloC' or compact(context.get('title')).casefold() != 'solo club':
            _fail('solo_rule_table_cell_identity', TABLE + '.' + branch)
        name = compact(cell.get('name'))
        if native in ('card:amex-platinum', 'concierge:visa'):
            valid_name = name.casefold() == card.casefold()
        else:
            quantity = re.search(r'\b(\d+) physical or digital', title)
            cell_quantity = re.fullmatch(r'(\d+) ' + re.escape(card) + r' cards? for free', name, re.I)
            valid_name = bool(quantity and cell_quantity and quantity[1] == cell_quantity[1])
        # drawCell renders title before icon: an old check cannot override new text.
        if not valid_name or compact(cell.get('title')):
            _fail('solo_rule_table_cell_identity', TABLE + '.' + branch + '.cell')
        checks.append(cell.get('icon') == 'bd:check')
    if checks[0] != checks[1]:
        _fail('solo_rule_residency_conflict', TABLE + '.branches')
    if not all(checks):
        _fail('solo_rule_feature_not_confirmed', TABLE + '.branches')
    description = _text(label.get('description', ''), TABLE + '.label.description', empty=True)
    benefit = 'SOLO CLUB: ' + title
    warnings = ['both_public_citizenship_branches_checked', 'card_issuance_and_personal_activation_not_verified']
    if native == 'card:amex-platinum':
        benefit = 'Доступ к карте AmEx Platinum предоставляется в пакете SOLO CLUB'
        warnings += ['amex_availability_does_not_confirm_free_issuance',
                     'source_additional_card_fee_wording_not_reconciled']
    elif native == 'concierge:visa':
        benefit = 'Доступ к консьержу предоставляется в пакете SOLO CLUB: ' + title
    return benefit, '\n'.join(x for x in (title, description) if x), warnings


def _card_text(card, selector):
    values = [_text(card.get('title'), selector + '.title')]
    description = _text(card.get('description', ''), selector + '.description', empty=True)
    if description:
        values.append(description)
    for item in _list(card.get('content'), selector + '.content'):
        for key in ('title', 'tooltipInfo', 'additionalText'):
            value = _text(item.get(key, ''), selector + '.content.' + key, empty=True)
            if value:
                values.append(value)
    return '\n'.join(dict.fromkeys(values))


def _visible_card(card, selector):
    """The card component's title/description/content, without old drawers."""
    return {'title': card.get('title'), 'description': card.get('description', ''),
            'content': [{key: item.get(key, '') for key in ('title', 'iconName', 'tooltipInfo', 'additionalText')}
                        for item in _list(card.get('content'), selector + '.content')]}


def _rate(card, native, selector):
    pattern = (r'Earn ' + NUMBER + r' PLUS Points for every GEL ' + NUMBER + r' paid(?:,.*)?'
               if native == 'points:plus' else NUMBER + r' GEL\s*=\s*' + NUMBER + r' MR points')
    matches = []
    for item in _list(card.get('content'), selector + '.content'):
        title = _text(item.get('title', ''), selector + '.content.title', empty=True)
        match = re.fullmatch(pattern, compact(title), re.I)
        if match:
            if item.get('iconName') != 'bd:check':
                _fail('solo_rule_rate_not_confirmed', selector + '.content.iconName')
            matches.append((title, match))
    if len(matches) != 1:
        _fail('solo_rule_rate_not_unique', selector + '.content[visible title reward]', len(matches))
    title, match = matches[0]
    value, basis = (match[1], match[2]) if native == 'points:plus' else (match[2], match[1])
    value, basis = (format(Decimal(x.replace(',', '.')).normalize(), 'f') for x in (value, basis))
    if Decimal(value) <= 0 or Decimal(basis) <= 0:
        _fail('solo_rule_rate_invalid', selector + '.content.title')
    return title, dict(kind='earn_points', value=value, unit='points', basis_value=basis,
                       basis_unit='GEL', qualifier='exact', reward_unit='PLUS' if native == 'points:plus' else 'MR',
                       fragment=title)


def _insurance_cards(card):
    selector = 'data.actionCards[title=within the SOLO CLUB package]'
    if compact(card.get('title')).casefold() != 'within the solo club package':
        _fail('solo_rule_insurance_owner', selector + '.title')
    text = _text(card.get('description'), selector + '.description')
    match = re.fullmatch(r'Within the scope of the SOLO CLUB package, a complete package of insurance for (.+) cards', compact(text))
    if not match:
        _fail('solo_rule_insurance_card_binding', selector + '.description')
    cards = re.split(r',\s*|\s+and\s+', match[1])
    if len(cards) != len(set(cards)) or not cards or any(c not in INSURED_CARDS for c in cards):
        _fail('solo_rule_insurance_card_binding', selector + '.description')
    return cards


def _entries(key, response):
    data = _dict(_at(response, 'data'), 'data')
    if key == 'packages':
        section = _dict(_at(response, TABLE), TABLE)
        return [_evidence(key, native, _table_owner(section, native),
                          TABLE + '.features / SoloC / ' + TABLE_RULES[native][0], response)
                for native in TABLE_RULES]
    if key == 'debit':
        path = 'data.packages.tabs[hash=#solo-club]'
        tab = _one(_at(response, 'data.packages.tabs'), lambda x: x.get('hash') == '#solo-club', path)
        if compact(tab.get('title')).casefold() != 'solo club':
            _fail('solo_rule_card_owner', path + '.title')
        card = _one(tab.get('items'), lambda x: compact(x.get('title')).casefold() == 'solo club mastercard', path + '.items')
        owner = {'tab_title': tab['title'], 'tab_hash': tab['hash'], 'card': _visible_card(card, path + '.items')}
        return [_evidence(key, 'points:plus', owner, path + '.items[title=SOLO Club Mastercard]', response)]
    if key == 'credit':
        path = 'data.creditCards.items[title=American Express Platinum]'
        card = _one(_at(response, 'data.creditCards.items'), lambda x: x.get('title') == 'American Express Platinum', path)
        return [_evidence(key, 'points:mr', {'card': _visible_card(card, path)}, path, response)]
    if key == 'insurance':
        path = 'data.actionCards[title=within the SOLO CLUB package]'
        card = _one(data.get('actionCards'), lambda x: compact(x.get('title')).casefold() == 'within the solo club package', path)
        owner = {'card': card, 'heading': _text(data.get('actionCardTitle'), 'data.actionCardTitle'),
                 'intro': _text(data.get('actionCardDescription'), 'data.actionCardDescription')}
        return [_evidence(key, INSURED_CARDS[name], {**owner, 'eligible_card': name}, path, response)
                for name in _insurance_cards(card)]
    if key == 'travel':
        block = _dict(data.get('concierge'), 'data.concierge')
        card = _one(block.get('cards'), lambda x: x.get('title') == 'Personal concierge for SOLO CLUB members',
                    'data.concierge.cards[title=Personal concierge for SOLO CLUB members]')
        faq = _one(_at(response, 'data.faq.faq'), lambda x: x.get('title') == 'How can I contact my personal concierge?',
                   'data.faq.faq[title=How can I contact my personal concierge?]')
        owner = {'heading': block.get('title'), 'description': block.get('description'), 'card': card, 'faq': faq}
        return [_evidence(key, 'concierge:personal', owner, 'data.concierge + personal concierge FAQ', response)]
    _fail('solo_rule_source_identity', 'source_key')


def source_fields(evidence):
    e = _dict(evidence, 'public_reward_evidence')
    family = e.get('projection_family')
    if family == 'solo_visa_travel_v1':
        from solo_visa_travel import source_fields as external_fields
        return external_fields(e)
    if family == 'solo_visa_services_v1':
        from solo_visa_services import source_fields as external_fields
        return external_fields(e)
    if family is not None:
        _fail('solo_rule_evidence_family', 'projection_family')
    try:
        identity(e, SOURCE)
    except ValueError:
        _fail('solo_rule_evidence_identity', 'public_reward_evidence')
    native = e['native']
    key = e.get('source_key')
    bounded = {name: e.get(name) for name in ('source_key', 'native', 'owner', 'locator')}
    if (e.get('projection_version') != 1 or key not in PAGES or e.get('url') != PAGES[key][0]
            or e.get('api_url') != PAGES[key][1] or e.get('owner_sha256') != _digest(bounded)):
        _fail('solo_rule_evidence_identity', 'public_reward_evidence')
    owner = _dict(e.get('owner'), 'owner')
    locator = _text(e.get('locator'), 'locator')
    warnings = ['public_package_terms_not_personal_entitlement']
    scope = {'member_tier': 'SOLO CLUB', 'personal_eligibility_verified': False}
    activation = ''
    terms = None
    if native in TABLE_RULES and key == 'packages':
        benefit, conditions, local_warnings = _table_fields(native, owner)
        warnings += local_warnings
        category = 'Консьерж' if native.startswith('concierge:') else 'Банковские привилегии'
        scope['citizenship_scope'] = 'both_public_table_branches'
        if native.startswith('card:'):
            scope['eligible_card'] = TABLE_RULES[native][0]
    elif native in ('points:plus', 'points:mr') and key == ('debit' if native == 'points:plus' else 'credit'):
        card = _dict(owner.get('card'), locator)
        expected = 'SOLO Club Mastercard' if native == 'points:plus' else 'American Express Platinum'
        if compact(card.get('title')).casefold() != expected.casefold():
            _fail('solo_rule_card_owner', locator + '.title')
        if native == 'points:plus':
            if owner.get('tab_hash') != '#solo-club' or compact(owner.get('tab_title')).casefold() != 'solo club':
                _fail('solo_rule_card_owner', 'data.packages.tabs[hash=#solo-club]')
        elif compact(card.get('description')).casefold() != 'exclusively for solo club customers':
            _fail('solo_rule_card_owner', locator + '.description')
        benefit, term = _rate(card, native, locator)
        benefit = 'Начисление баллов ' + term['reward_unit'] + ': ' + benefit
        conditions = _card_text(card, locator)
        scope['eligible_card'] = expected
        category = 'Бонусы'
        terms = [term]
        warnings += ['points_are_not_cashback_or_roubles', 'GEL_basis_preserved']
    elif native in INSURED_CARDS.values() and key == 'insurance':
        card = _dict(owner.get('card'), locator)
        names = _insurance_cards(card)
        name = owner.get('eligible_card')
        if name not in names or INSURED_CARDS.get(name) != native:
            _fail('solo_rule_insurance_card_binding', locator)
        heading = _text(owner.get('heading'), 'data.actionCardTitle')
        intro = _text(owner.get('intro'), 'data.actionCardDescription')
        if heading != 'Free insurance for SOLO customers':
            _fail('solo_rule_insurance_owner', 'data.actionCardTitle')
        benefit = heading + ' — ' + name
        conditions = '\n'.join((heading, intro, _text(card['title'], locator + '.title'),
                                _text(card['description'], locator + '.description')))
        activation = intro
        category = 'Страхование'
        scope['eligible_card'] = name
        warnings += ['included_policy_limits_not_inferred_from_paid_insurance', 'policy_activation_not_verified']
        if name == 'SOLO Premium Visa Platinum':
            warnings.append('premium_card_name_preserved_within_club_package_source')
    elif native == 'concierge:personal' and key == 'travel':
        card = _dict(owner.get('card'), 'data.concierge.cards')
        faq = _dict(owner.get('faq'), 'data.faq.faq')
        heading = _text(owner.get('heading'), 'data.concierge.title')
        description = _text(owner.get('description'), 'data.concierge.description')
        if (heading != 'Personal Concierge' or card.get('title') != 'Personal concierge for SOLO CLUB members'
                or not re.search(r'exclusively for SOLO Club and WM members', description)
                or faq.get('title') != 'How can I contact my personal concierge?'):
            _fail('solo_rule_concierge_owner', locator)
        body = _text(card.get('description'), 'data.concierge.cards.description')
        # Rich FAQ answers replace the legacy plain text in this CMS component.
        activation = _text(faq.get('htmlText') or faq.get('text'), 'data.faq.faq.htmlText/text')
        if 'contact your banker' not in activation or 'SOLO Club and WM' not in activation:
            _fail('solo_rule_concierge_contact', 'data.faq.faq.text')
        benefit = 'Доступ к персональному консьержу предоставляется участникам SOLO Club: ' + body
        conditions = '\n'.join((heading, description, card['title'], body, faq['title'], activation))
        category = 'Консьерж'
        warnings.append('concierge_assistance_does_not_include_free_travel_purchases')
    else:
        _fail('solo_rule_source_identity', 'native/source_key')
    # These are reader-facing limits of the public evidence, not extra bank
    # promises. Keep them visible when a hand-maintained summary is replaced.
    notes = ['Публичные условия не подтверждают выпуск/активацию карты и личную доступность.']
    if native in ('card:visa-signature', 'card:mastercard-world-elite', 'card:visa-platinum'):
        quantity = re.search(r'\b(\d+) physical or digital', owner['label']['title'])[1]
        notes += [f'Бесплатных карт по этому условию: {quantity}.',
                  'Условия выпуска и стоимость дополнительных карт уточните у банка.']
    elif native == 'card:amex-platinum':
        notes += ['Доступность карты в пакете не подтверждает бесплатную выдачу или одобрение банка.',
                  'Стоимость дополнительной карты уточните у банка.']
    elif native.startswith('points:'):
        notes.append('Баллы — не денежный кешбэк. Курс и условия использования определяются правилами программы.')
        if native == 'points:mr':
            notes.append('Доступность по пакету не означает одобрение выпуска кредитной карты; выдачу и лимит уточните у банка.')
    elif native.startswith('insurance:'):
        notes.append('Личные лимиты, территорию и сроки действия, исключения, покрытие родственников и необходимость активации уточните у банка по полису до поездки.')
    elif native == 'concierge:personal':
        notes.append('Стоимость заказанных товаров и услуг согласуйте отдельно.')
    conditions += '\n' + '\n'.join(notes)
    return dict(native=native, program=PROGRAM, partner='SOLO Club / Bank of Georgia',
                title=benefit, benefit=benefit, conditions=conditions, activation=activation,
                url=e['url'], category=category, kind='tier_benefit', link_kind='page_block',
                locator=locator, terms=terms or [dict(kind='partner_privilege', fragment=benefit)],
                scope=scope, warnings=warnings, document_details={})


async def collect(client, cfg, report, now, limit):
    if cfg.get('id') != SOURCE or cfg.get('url') != ROOT:
        _fail('solo_rules_config_identity', 'source_config')
    if type(limit) is not int or not 1 <= limit <= 2500:
        _fail('solo_rules_record_limit', 'native_inventory')
    from solo_visa_travel import collect as travel_collect, NATIVE_IDS as TRAVEL_IDS
    from solo_visa_services import collect as services_collect, NATIVE_IDS as SERVICES_IDS
    inventory = sorted(BASE_NATIVE_IDS | set(TRAVEL_IDS) | set(SERVICES_IDS))
    entries = []
    rows = []
    api_url = ROOT
    report['transport'] = 'reviewed_public_json_html_pdf'
    groups = {'base': {'complete': False, 'public_pages': len(PAGES)}}
    try:
        for key, (_, api_url) in PAGES.items():
            payload = await within_source_budget(client, lambda: client.json(api_url, language='en'))
            entries.extend(_entries(key, payload))
        if len(entries) > limit:
            _fail('solo_rules_record_limit', 'native_inventory', len(entries))
        base_rows = []
        for entry in entries:
            api_url = entry['api_url']
            base_rows.append(make_record(SOURCE, entry, now))
        if {row['native_id'] for row in base_rows} != BASE_NATIVE_IDS:
            _fail('solo_rules_base_inventory', 'native_inventory')
        rows.extend(base_rows)
        groups['base']['complete'] = True
    except Exception as exc:
        # No successful inventory can retire old rules after a missing page,
        # changed owner, unsupported rate or truncated run.
        report['errors'].append(error_record(exc, 'base_rules', api_url))
        groups['base']['validated_blocks'] = len(entries)
    for name, collector, expected in (('visa_travel', travel_collect, set(TRAVEL_IDS)),
                                      ('visa_services', services_collect, set(SERVICES_IDS))):
        try:
            previous_errors = len(report['errors'])
            external_rows, coverage = await collector(client, report, now)
            natives = [row['native_id'] for row in external_rows]
            if len(natives) != len(set(natives)) or not set(natives) <= expected:
                _fail('solo_rules_external_inventory_invalid', name)
            rows.extend(external_rows)
            groups[name] = coverage
            if set(natives) != expected and len(report['errors']) == previous_errors:
                _fail('solo_rules_external_inventory_incomplete', name)
        except Exception as exc:
            # Profile collectors isolate their own subgroups; this guard keeps
            # a programming/schema failure from discarding already read rules.
            report['errors'].append(error_record(exc, name, ROOT))
            groups[name] = {'complete': False}
    if len(rows) > limit:
        report['errors'].append(error_record(ParseError('solo_rules_record_limit',
            selector='native_inventory', matches=len(rows)), 'rules', ROOT))
        rows = rows[:limit]
    reported(report, rows, inventory, {}, scope='reviewed_club_package_card_and_external_rules',
             groups=groups, airport_limits_included=True, hotel_status_included=False)
    return rows
