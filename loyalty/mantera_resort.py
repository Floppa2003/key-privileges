"""Independent named participation from the resort's own public programme page.

This is not the Sochi Park roster or a complete programme inventory. Only hotels
explicitly named in the resort's spending clause receive numerical redemption
terms; a participant card alone cannot prove its individual rates or spending.
"""
from __future__ import annotations

import re
from datetime import datetime
from bs4 import BeautifulSoup
from mantera_partners import (RESORT_URL as URL, REDEMPTION_ALIASES, compact,
                             native_id as partner_native, parse_resort, read_table, valid_names)
from public_reward_projection import make_record, one, plain

HEADING = 'Партнёры программы лояльности'
CONGRESS_NAMES = ('Mantera Resort & Congress 5*', 'Мантера Resort & Congress 5*')


def native_id(name):
    return 'resort-partner:' + partner_native(name).split(':', 1)[1]


def owned_block(soup, heading, selector):
    nodes = [node for node in soup.select(selector)
             if any(compact(plain(h)) == heading for h in node.select('h2'))]
    if len(nodes) != 1:
        raise ValueError('mantera_resort_owned_block')
    return nodes[0]


def validate_cards(cards):
    if not isinstance(cards, list):
        raise ValueError('mantera_resort_cards')
    names = valid_names([card.get('name') for card in cards if isinstance(card, dict)])
    if len(names) != len(cards):
        raise ValueError('mantera_resort_cards')
    for card in cards:
        if set(card) != {'name', 'participation', 'description'}:
            raise ValueError('mantera_resort_card_shape')
        match = re.fullmatch(r'участник с (\d{2}\.\d{2}\.\d{4})', card.get('participation', ''))
        if not match or not isinstance(card['description'], str) or not 1 <= len(card['description']) <= 2000:
            raise ValueError('mantera_resort_participation')
        datetime.strptime(match[1], '%d.%m.%Y')
    return names


def redemption_names(names, clause):
    match = re.search(r'в отелях (.+?) бонусы можно и копить, и тратить[.!]', clause, re.I)
    aliases = re.split(r',\s*|\s+и\s+', match[1]) if match else []
    if len(aliases) != len(set(aliases)):
        raise ValueError('mantera_resort_duplicate_name')
    resolved, unresolved = set(), []
    for alias in aliases:
        exact = [name for name in names if partner_native(name) == partner_native(alias)]
        mapped = REDEMPTION_ALIASES.get(alias)
        if len(exact) == 1:
            resolved.add(exact[0])
        elif mapped in names:
            resolved.add(mapped)
        else:
            unresolved.append(alias)
    return resolved, unresolved


def source_fields(e):
    from mantera_source import PROGRAM
    if e.get('kind') != 'resort_partner' or e.get('projection_version') != 1 or e.get('url') != URL:
        raise ValueError('mantera_resort_evidence_identity')
    source = e['resort']
    if source.get('url') != URL or not re.fullmatch('[a-f0-9]{64}', source.get('page_sha256', '')):
        raise ValueError('mantera_resort_source_identity')
    names = validate_cards(source['cards'])
    tiers = read_table(source['table'])
    if (not isinstance(source.get('rules'), list) or not 1 <= len(source['rules']) <= 20
            or any(not isinstance(rule, str) or not 1 <= len(rule) <= 2000 for rule in source['rules'])
            or not isinstance(source.get('registration'), str) or not 1 <= len(source['registration']) <= 3000
            or not isinstance(source.get('clause'), str) or 'Уже сейчас в отелях' not in source['clause']):
        raise ValueError('mantera_resort_rules_missing')
    if e.get('name') not in names:
        raise ValueError('mantera_resort_partner_not_listed')
    name = e['name']
    card = next(card for card in source['cards'] if card['name'] == name)
    confirmed, unresolved = redemption_names(names, source['clause'])
    can_redeem = name in confirmed
    benefit = 'Начисление бонусов «Мантера Моменты» по условиям программы и конкретного партнёра.'
    terms = [dict(kind='partner_privilege', fragment=benefit)]
    qualification = []
    if can_redeem:
        earning, spending, terms = [], [], []
        for tier, threshold, earn, spend in tiers:
            scope = {'member_tier': tier, 'annual_spend_clause': threshold, 'partner': name}
            earning.append(tier + ' — ' + earn + '%')
            spending.append(tier + ' — до ' + spend + '%')
            terms.extend([
                dict(kind='earn_points', value=earn, unit='percent', qualifier='exact',
                     reward_unit='Mantera_bonus_not_cash', fragment=earning[-1], scope=scope),
                dict(kind='redeem_points', value=spend, unit='percent', qualifier='up_to',
                     reward_unit='Mantera_bonus_not_cash', fragment=spending[-1], scope=scope),
            ])
            qualification.append(tier + ': сумма покупок за год ' + threshold + '.')
        benefit = ('Начисление бонусов по статусу: ' + '; '.join(earning) + '.\n'
                   'Оплата накопленными бонусами: ' + '; '.join(spending) + '.')
    conditions = [name + ' — ' + card['participation'] + '.', card['description'], *qualification,
                  'Общие правила опубликованной страницы: ' + ' '.join(source['rules']), source['clause'],
                  'Участие подтверждено именованной карточкой на сайте Курорта Красная Поляна. '
                  'Это самостоятельный публичный источник, не полный список участников всей программы.',
                  'Бонусы не являются денежным кешбэком; лимит оплаты бонусами не является скидкой. '
                  'Личный доступ и конкретная покупка не проверялись.']
    warnings = ['independent_resort_named_participation_not_complete_inventory', 'bonus_not_cash',
                'bonus_redemption_cap_not_discount']
    if not can_redeem:
        conditions.append('Индивидуальные ставки начисления и возможность списания у этого партнёра '
                          'отдельно не подтверждены. Общая таблица программы не гарантирует их для каждой покупки.')
        warnings += ['partner_specific_rates_not_confirmed', 'partner_redemption_not_confirmed']
    if unresolved:
        warnings.append('unresolved_redemption_names_preserved_in_source_clause')
    return dict(native=native_id(name), program=PROGRAM, partner=name, title=PROGRAM + ' → ' + name,
                benefit=benefit, conditions='\n'.join(conditions), activation=source['registration'],
                valid_from=datetime.strptime(card['participation'][-10:], '%d.%m.%Y').date().isoformat(),
                url=URL, category='Партнёры / бонусы', link_kind='page_block', locator=HEADING + '; ' + name,
                terms=terms, scope={'partner': name, 'eligibility_not_verified': True,
                                    'redemption_publicly_supported': can_redeem}, warnings=warnings,
                document_details={})


def parse(raw, observed_at, *, exclude_congress=False):
    source = parse_resort(raw)
    soup = BeautifulSoup(raw, 'html.parser')
    block = owned_block(soup, HEADING, '.filter-cards-carousel')
    cards = []
    for card in block.select('.filter-card'):
        cards.append({'name': compact(plain(one(card, 'h4'))),
                      'participation': compact(plain(one(card, '.filter-card-about span'))),
                      'description': compact(plain(one(card, '.filter-card-description')))})
    names = validate_cards(cards)
    rules = owned_block(soup, 'Основные правила', '.content-features')
    source['rules'] = [compact(plain(one(node, 'h5'))) + ': ' + compact(plain(one(node, '.markdown')))
                       for node in rules.select('.block-pc .content-features1')]
    registration = owned_block(soup, 'Как стать участником', '.cta1-content')
    source.update(cards=cards, registration=compact(plain(one(registration, '.markdown'))))
    excluded = {partner_native(name) for name in CONGRESS_NAMES} if exclude_congress else set()
    return [make_record('mantera_moments', {'projection_version': 1, 'kind': 'resort_partner',
                        'url': URL, 'name': name, 'resort': source}, observed_at)
            for name in names if partner_native(name) not in excluded]
