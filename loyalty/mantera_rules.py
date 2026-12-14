"""Independent programme tiers from a source-linked public Mantera rules PDF.

The document does not refresh FAQ observations or establish any partner roster.
Only the numbered tier clauses supply rates; partner exceptions remain explicit.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
from datetime import date, datetime
from decimal import Decimal

from normalized import number
from public_reward_projection import make_record

PDF_LINKS = {
    'https://krasnayapolyanaresort.ru/loyalty':
        'https://directus.krasnayapolyanaresort.ru/assets/d9c13b93-6c44-443e-8ae0-0f20f5511417',
    'https://manteracongress.ru/loyalty-program':
        'https://directus.manteratravel.ru/assets/667196cc-e7ba-4d02-b83f-b7138f0f4e67',
}
TITLE = 'Положение о Единой программе лояльности «Мантера Моменты»'
TIER_CLAUSES = tuple('4.' + str(i) for i in range(1, 6))
CONDITION_CLAUSES = ('1.5', '2.1', '3.2', '3.3', '4.6', '4.7', '5.4', '5.5',
                     '6.1', '6.2', '6.3', '7.2', '7.3', '7.4', '7.5', '7.6',
                     '7.7', '7.8', '7.9', '7.11', '8.2', '8.3')
MONTHS = dict(zip(('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
                   'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'),
                  range(1, 13)))
PERCENT = r'(?:0|[1-9]\d*)(?:[.,]\d+)?'
AMOUNT = r'(?:0|[1-9]\d*(?: \d{3})*)(?:[.,]\d+)?'
WINDOW = r'рублей за \d+ дней \(\d+ месяцев\)'
GUEST = (
    r'(?P<tier>[А-ЯЁ][а-яё]+) [–—-] стартовый Статус, присваиваемый Участнику '
    r'Программы после .+?\. Размер бонусного вознаграждения [–—] '
    r'(?P<earn>' + PERCENT + r')\s*%\. Максимальная доля оплаты Бонусами [–—] '
    r'(?P<redeem>' + PERCENT + r')\s*%\. Порог для Статуса [«"](?P<again>[А-ЯЁ][а-яё]+)'
    r'[»"] [–—] сумма покупок (?P<qualification>до ' + AMOUNT + r' ' + WINDOW + r')\.'
)
HIGHER = (
    r'(?P<tier>[А-ЯЁ][а-яё]+) [–—-] Статус с размером бонусного вознаграждения '
    r'(?P<earn>' + PERCENT + r')\s*%, автоматически присваиваемый при общей сумме '
    r'покупок у Партнёров и Организатора Программы (?P<qualification>от ' + AMOUNT
    + r'(?: до ' + AMOUNT + r')? ' + WINDOW + r')\. Статус сохраняется на следующие '
    r'\d+ дней \(\d+ месяцев\)\. Максимальная доля оплаты Бонусами [–—] '
    r'(?P<redeem>' + PERCENT + r')\s*%\.'
)


def compact(value):
    return re.sub(r'\s+', ' ', value).strip()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def origin(url, parent_url, parent_sha256):
    if (not isinstance(url, str) or not isinstance(parent_url, str)
            or PDF_LINKS.get(parent_url) != url or not isinstance(parent_sha256, str)
            or not re.fullmatch('[a-f0-9]{64}', parent_sha256)):
        raise ValueError('mantera_rules_source_link')


def pdf_pages(data):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 16:
        raise ValueError('mantera_rules_pdf_pages')
    pages = []
    for index, page in enumerate(reader.pages, 1):
        stream = page.get_contents()
        if stream is not None and len(stream.get_data()) > 4_000_000:
            raise ValueError('mantera_rules_pdf_stream_bound')
        text = (page.extract_text() or '').strip()
        if not text or len(text) > 30_000:
            raise ValueError('mantera_rules_pdf_text_bound')
        pages.append({'number': index, 'text': text,
                      'sha256': hashlib.sha256(text.encode()).hexdigest()})
    return pages


def document(pages):
    if not isinstance(pages, list) or not 1 <= len(pages) <= 16:
        raise ValueError('mantera_rules_page_evidence')
    parts = []
    for index, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or set(page) != {'number', 'text', 'sha256'}
                or type(page['number']) is not int or page['number'] != index
                or not isinstance(page['text'], str) or not 1 <= len(page['text']) <= 30_000
                or page['sha256'] != hashlib.sha256(page['text'].encode()).hexdigest()):
            raise ValueError('mantera_rules_page_evidence')
        # Remove only this page's leading page number, never a numbered clause.
        parts.append(re.sub(r'\A\s*' + str(index) + r'[ \t]*\n', '', page['text'], count=1))
    text = '\n'.join(parts)
    if len(text) > 250_000 or not compact(text).startswith(TITLE):
        raise ValueError('mantera_rules_document_identity')
    marks = list(re.finditer(r'(?m)^[ \t]*(\d{1,2}(?:\.\d{1,2})?)\.[ \t]+', text))
    clauses = {}
    for index, mark in enumerate(marks):
        if '.' not in mark[1]:
            continue
        if mark[1] in clauses:
            raise ValueError('mantera_rules_duplicate_clause')
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        clauses[mark[1]] = compact(text[mark.end():end])
    required = set(CONDITION_CLAUSES) | set(TIER_CLAUSES) | {'2.5', '7.1', '8.2'}
    if not required <= clauses.keys() or any(not clauses[key] for key in required):
        raise ValueError('mantera_rules_required_clauses')
    if not re.match(r'Организатор [–—-] Общество с ограниченной ответственностью '
                    r'«Мантера Трэвел»', clauses['2.5']):
        raise ValueError('mantera_rules_organizer')
    if ('Бонусы не являются денежными средствами и не подлежат обмену на наличные деньги.'
            not in clauses['2.1']):
        raise ValueError('mantera_rules_reward_currency')
    if (not clauses['4.6'].startswith('Ограничение на оплату бонусами действует при каждой покупке.')
            or 'могут быть товары и услуги, на которые расчеты бонусами не распространяются.'
            not in clauses['4.6']):
        raise ValueError('mantera_rules_redemption_scope')
    if (not re.match(r'Каждый Партн[её]р может через Организатора устанавливать собственные '
                     r'правила начисления Бонусов\.', clauses['7.7'])
            or not re.search(r'Правила начисления Бонусов у каждого Партн[её]ра могут отличаться',
                             clauses['7.7'])):
        raise ValueError('mantera_rules_partner_exceptions')
    revision = re.fullmatch(r'Настоящая редакция Положения применяется с (\d{1,2}) '
                            r'([а-яё]+) (\d{4}) года\.', clauses['8.2'])
    if not revision or revision[2] not in MONTHS:
        raise ValueError('mantera_rules_revision')
    effective = date(int(revision[3]), MONTHS[revision[2]], int(revision[1])).isoformat()
    tiers = []
    for key in TIER_CLAUSES:
        match = re.fullmatch(GUEST if key == '4.1' else HIGHER, clauses[key])
        if not match or (key == '4.1' and match['again'] != match['tier']):
            raise ValueError('mantera_rules_tier_clause')
        earn, redeem = (number(match[name]) for name in ('earn', 'redeem'))
        if not all(0 < Decimal(value) <= 100 for value in (earn, redeem)):
            raise ValueError('mantera_rules_rate_value')
        tiers.append({'tier': match['tier'], 'clause': key, 'earn': earn, 'redeem': redeem,
                      'qualification': match['qualification']})
    if len({tier['tier'] for tier in tiers}) != len(tiers):
        raise ValueError('mantera_rules_duplicate_tier')
    return clauses, tiers, effective


def source_fields(e):
    expected = {'kind', 'projection_version', 'url', 'parent_url', 'parent_sha256',
                'document_sha256', 'pages', 'tier', 'binding_sha256'}
    if (not isinstance(e, dict) or set(e) != expected or e['kind'] != 'rules_tier'
            or type(e['projection_version']) is not int or e['projection_version'] != 1
            or not isinstance(e['document_sha256'], str)
            or not re.fullmatch('[a-f0-9]{64}', e['document_sha256'])
            or e['binding_sha256'] != digest({k: v for k, v in e.items() if k != 'binding_sha256'})):
        raise ValueError('mantera_rules_document_binding')
    origin(e['url'], e['parent_url'], e['parent_sha256'])
    clauses, tiers, effective = document(e['pages'])
    selected = [tier for tier in tiers if tier['tier'] == e['tier']]
    if len(selected) != 1:
        raise ValueError('mantera_rules_tier_identity')
    tier = selected[0]
    from mantera_source import PROGRAM
    earning = 'Базовое начисление: ' + tier['earn'] + '% бонусами.'
    spending = 'Общий предел оплаты накопленными бонусами: до ' + tier['redeem'] + '%.'
    scope = {'member_tier': tier['tier'], 'programme_default_rates': True,
             'partner_specific_terms_verified': False, 'partner_membership_not_established': True,
             'eligibility_not_verified': True, 'rules_clause': tier['clause'],
             'qualifying_spend_clause': tier['qualification'], 'rules_effective_from': effective}
    conditions = [
        'Общие условия уровня по Положению программы; участие конкретного партнёра '
        'и возможность списания у него этим документом не подтверждаются.',
        'Пункт ' + tier['clause'] + '. ' + clauses[tier['clause']],
        *['Пункт ' + key + '. ' + clauses[key] for key in CONDITION_CLAUSES],
    ]
    return dict(native='rules-tier:' + tier['tier'], program=PROGRAM, partner=PROGRAM,
        title=PROGRAM + ' — ' + tier['tier'] + ' (Положение)',
        benefit=earning + '\n' + spending, conditions='\n'.join(conditions),
        activation='Пункт 3.3. ' + clauses['3.3'] + '\nПункт 7.1. ' + clauses['7.1'],
        url=e['url'], category='Бонусы / правила программы', kind='tier_benefit',
        locator='Положение; пункт ' + tier['clause'] + '; ограничения 4.6 и 7.7; редакция ' + effective,
        valid_from=effective, terms=[
            dict(kind='earn_points', value=tier['earn'], unit='percent', qualifier='exact',
                 reward_unit='Mantera_bonus_not_cash', fragment=earning),
            dict(kind='redeem_points', value=tier['redeem'], unit='percent', qualifier='up_to',
                 reward_unit='Mantera_bonus_not_cash', fragment=spending),
        ], scope=scope,
        warnings=['programme_default_rates_not_partner_confirmation',
                  'bonus_not_cash', 'bonus_redemption_cap_not_discount',
                  'independent_rules_pdf_not_faq_observation'],
        document_details={'document_sha256': e['document_sha256'], 'public_aliases': [e['url']],
                          'discovery_label': TITLE, 'extraction_method': 'mantera_source_owned_rules_pdf_v1'})


def parse(data: bytes, observed_at, *, url, parent_url, parent_sha256):
    origin(url, parent_url, parent_sha256)
    if not isinstance(data, bytes) or len(data) > 6_000_000:
        raise ValueError('mantera_rules_pdf_byte_bound')
    from pdf_archive import capture_if_enabled, validated_sha
    document_sha = validated_sha(data)
    capture_if_enabled(data)
    pages = pdf_pages(data)
    _, tiers, effective = document(pages)
    observed = datetime.fromisoformat(observed_at.replace('Z', '+00:00'))
    if observed.tzinfo is None or effective > observed.date().isoformat():
        raise ValueError('mantera_rules_revision_not_effective')
    base = dict(kind='rules_tier', projection_version=1, url=url, parent_url=parent_url,
                parent_sha256=parent_sha256, document_sha256=document_sha, pages=pages)
    rows = []
    for tier in tiers:
        evidence = copy.deepcopy(dict(base, tier=tier['tier']))
        evidence['binding_sha256'] = digest(evidence)
        rows.append(make_record('mantera_moments', evidence, observed_at))
    return rows
