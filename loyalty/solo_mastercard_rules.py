"""Issuer-owned FAQs linked by the two current SOLO Mastercard campaigns."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re

from bs4 import BeautifulSoup

from expansion_common import compact
from public_reward_projection import plain
from read_budget import within_source_budget
from solo_pdf_transport import checked_pair, checked_url, read_pdf
from source_diagnostics import ParseError

CAMPAIGNS = {14810: ('Lounge Key', 'LoungeKey', 24),
             14806: ('Mastercard | Fast Track', 'FAST TRACK', 11)}
QUESTION_OWNERS = {
    14810: {1: 'How many times can a cardholder visit airport lounges',
            2: 'How can a user register for and use the LoungeKey app',
            3: 'How can a user use LoungeKey with a physical card',
            5: 'How long does it take for a card to be activated',
            6: 'What is the welcome period', 7: 'Is advance lounge registration required',
            8: 'When do the new terms take effect', 10: 'What is the validity period of free visits',
            11: 'In which cases will I be charged', 12: 'When can lounge entry be denied',
            13: 'Can I bring guests into the lounge', 14: 'Will I need to pay to bring a guest',
            15: 'How much does it cost to bring a guest', 17: 'How many times can I visit airport lounges',
            18: 'Which card transactions count toward turnover',
            19: 'What should users who already use the LoungeKey app',
            20: 'Can users access lounges using an MC World Elite card presented via',
            21: 'Can users access lounges using a digital MC World Elite card',
            22: 'If a third party has an additional MC World Elite card',
            23: 'Can I bring children for free', 24: 'How long can I stay in the lounge'},
    14806: {1: 'What benefits does the cardholder receive', 2: 'Is the Fast Track service available',
            3: 'How can a user use the Fast Track service', 4: 'Who should I contact if I cannot use Fast Track',
            5: 'Where can I see my total and remaining free Fast Track visits',
            6: 'Do free Fast Track passes depend on card turnover',
            7: 'Can a child use Fast Track for free', 8: 'If I am traveling with a child',
            9: 'Can I bring an accompanying person or guest', 10: 'What is the cost of using Fast Track for a guest',
            11: 'Who should I contact if I was charged incorrectly'},
}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def fail(code, selector=None):
    raise ParseError('solo_mastercard_' + code, selector=selector)


def document_link(item):
    campaign = item.get('campaignId')
    if campaign not in CAMPAIGNS or compact(item.get('title')) != CAMPAIGNS[campaign][0]:
        fail('campaign_identity')
    codes = (item.get('productCodes') or '').split(';')
    if (not {'MASTERCARD_WORLD_ELITE', 'SOLO'} <= set(codes)
            or not re.search(r'\bSOLO\s+Mastercard\s+World\s+Elite\s+cardholders\b',
                             plain(item.get('longDesc') or ''), re.I)):
        fail('bank_card_audience', 'productCodes and longDesc Mastercard World Elite cardholders')
    links = [node for node in BeautifulSoup(item.get('longDesc') or '', 'html.parser').select('a[href]')
             if re.search(r'Frequently\s+Asked\s+Questions', plain(node), re.I)]
    if len(links) != 1:
        fail('faq_link_owner', 'longDesc a[href]: Frequently Asked Questions')
    node = links[0]
    url = node['href'].strip()
    _, ident = checked_url(url)
    return {'url': url, 'label': compact(plain(node)), 'document_id': ident}


def questions(campaign, pages):
    if not isinstance(pages, list) or not 1 <= len(pages) <= 8:
        fail('pdf_page_bound')
    for number, page in enumerate(pages, 1):
        if (not isinstance(page, dict) or set(page) != {'number', 'text', 'sha256'}
                or page['number'] != number or not isinstance(page['text'], str)
                or not page['text'].strip()
                or page['sha256'] != hashlib.sha256(page['text'].encode()).hexdigest()):
            fail('pdf_page_binding')
    text = '\n'.join(page['text'] for page in pages)
    if len(text) > 24_000:
        fail('pdf_text_bound')
    heading = re.escape(CAMPAIGNS[campaign][1]) + r'\s+Frequently\s+Asked\s+Questions\s+'
    if not re.match(heading, text, re.I):
        fail('pdf_heading', CAMPAIGNS[campaign][1] + ' Frequently Asked Questions')
    if len(re.findall(r'(?m)^\s*CUSTOMER SERVICE\s*$', text)) != 1:
        fail('pdf_footer')
    text = re.split(r'(?m)^\s*CUSTOMER SERVICE\s*$', text)[0]
    marks = list(re.finditer(r'(?m)^\s*(\d{1,2})[.]\s+', text))
    if [int(mark[1]) for mark in marks] != list(range(1, CAMPAIGNS[campaign][2] + 1)):
        fail('faq_inventory')
    result = []
    for index, mark in enumerate(marks):
        block = compact(text[mark.end(): marks[index + 1].start() if index + 1 < len(marks) else len(text)])
        if '?' not in block:
            fail('faq_question_boundary', 'question:' + mark[1])
        question, answer = block.split('?', 1)
        question += '?'
        answer = compact(answer)
        expected = QUESTION_OWNERS[campaign].get(int(mark[1]))
        if not answer or (expected and not question.startswith(expected)):
            fail('faq_question_owner', 'question:' + mark[1])
        result.append({'number': int(mark[1]), 'question': question, 'answer': answer})
    return result


def parse_document(item, data, final_url):
    link = document_link(item)
    checked_pair(link['url'], final_url)
    from pdf_archive import capture_if_enabled, validated_sha
    if not isinstance(data, bytes) or len(data) > 6_000_000:
        fail('pdf_byte_bound')
    capture_if_enabled(data)  # Originals survive a subsequent parsing failure.
    document_sha = validated_sha(data)
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 8:
        fail('pdf_page_bound')
    pages = []
    for number, page in enumerate(reader.pages, 1):
        contents = page.get_contents()
        if contents is not None and len(contents.get_data()) > 4_000_000:
            fail('pdf_content_stream_bound')
        text = (page.extract_text() or '').strip()
        if len(text) > 24_000:
            fail('pdf_text_bound')
        pages.append({'number': number, 'text': text, 'sha256': hashlib.sha256(text.encode()).hexdigest()})
    result = {'version': 1, 'campaign_id': item['campaignId'], 'document_id': link['document_id'],
              'url': link['url'], 'final_url': final_url, 'anchor_label': link['label'],
              'document_sha256': document_sha, 'pages': pages,
              'questions': questions(item['campaignId'], pages)}
    result['binding_sha256'] = digest(result)
    return result


def _club(item, answers):
    clauses = [line for line in plain(item['longDesc']).splitlines()
               if re.match(r'^[•*\-]?\s*SOLO\s+Club\s*[-–—]', line, re.I)]
    if len(clauses) != 1:
        fail('bank_club_owner')
    match = re.search(r'\bSOLO\s+CLUB\s*[-–—]\s*(.*?)(?=\s*[•*\-]\s*SOLO\s+Premium\s*[-–—])', answers[1], re.I)
    if not match:
        fail('pdf_club_owner', 'question:1 SOLO CLUB')
    return clauses[0], 'SOLO CLUB - ' + compact(match[1]).rstrip('•*- ')


def _limits(clause):
    visit = re.search(r'(?:max(?:imum)?[.]?|up to)\s+(?:of\s+)?(\d{1,3})\s+guests\s+per\s+visit', clause, re.I)
    year = re.search(r'(?:max(?:imum)?[.]?|total)\s+(?:of\s+)?(\d{1,3})\s+guests(?:\s+in total)?\s+per\s+year', clause, re.I)
    if not visit or not year or not re.search(r'\bunlimited\b', clause, re.I):
        fail('club_entitlement_shape')
    return {'guests_per_visit': int(visit[1]), 'guests_per_year': int(year[1]), 'cardholder_visits': 'unlimited'}


def _conflicts(item, answers, bank_club, pdf_club):
    result = []
    body = plain(item['longDesc'])
    if item['campaignId'] == 14810:
        differences = []
        for tier in ('SOLO Premium', 'SOLO X'):
            bank = [line for line in body.splitlines() if re.match(r'^[•*\-]?\s*' + tier + r'\s*[-–—]', line)]
            pdf = re.search(re.escape(tier) + r'\s*[-–—]\s*(.*?)(?=\s*[•*\-]\s*SOLO\s+(?:Premium|X)\s*[-–—]|$)', answers[1])
            if len(bank) != 1 or not pdf:
                fail('other_tier_owner')
            bank_days = re.search(r'(?:previous|within)\s+(\d+)\s+(?:calendar\s+)?days', bank[0])
            pdf_days = re.search(r'within\s+(\d+)\s+calendar\s+days', pdf[1])
            if not bank_days or not pdf_days:
                fail('other_tier_window_shape')
            if bank_days[1] != pdf_days[1]:
                differences.append({'tier': tier, 'bank_clause': bank[0], 'pdf_clause': tier + ' - ' + pdf[1]})
        if differences:
            result.append({'kind': 'spending_window', 'member_tiers': [value['tier'] for value in differences],
                           'clauses': differences, 'applies_to_club': False})
        bank_welcome = [line for line in body.splitlines() if 'Welcome Period' in line and 'starting from' in line]
        if len(bank_welcome) != 1:
            fail('welcome_period_owner')
        bank_date = re.search(r'starting from\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})', bank_welcome[0])
        pdf_date = re.search(r'^From\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})', answers[8])
        if not bank_date or not pdf_date:
            fail('welcome_date_shape')
        if bank_date[1] != pdf_date[1]:
            result.append({'kind': 'welcome_start_date', 'scope': 'welcome_period_and_turnover_control',
                           'bank_clause': bank_welcome[0], 'pdf_clause': answers[8]})
        if 'card activation date' in bank_welcome[0] and 'after registering your card' in answers[6]:
            result.append({'kind': 'welcome_start_event', 'scope': 'welcome_period_and_turnover_control',
                           'bank_clause': bank_welcome[0], 'pdf_clause': answers[6]})
    if _limits(bank_club) != _limits(pdf_club):
        result.append({'kind': 'club_guest_limits', 'member_tiers': ['SOLO Club'],
                       'bank_clause': bank_club, 'pdf_clause': pdf_club})
    return result


def source_fields(item, evidence):
    link = document_link(item)
    expected_keys = {'version', 'campaign_id', 'document_id', 'url', 'final_url', 'anchor_label',
                     'document_sha256', 'pages', 'questions', 'binding_sha256'}
    if (not isinstance(evidence, dict) or set(evidence) != expected_keys
            or evidence['version'] != 1 or evidence['campaign_id'] != item['campaignId']
            or evidence['document_id'] != link['document_id'] or evidence['url'] != link['url']
            or evidence['anchor_label'] != link['label']
            or not isinstance(evidence['document_sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', evidence['document_sha256'])
            or evidence['binding_sha256'] != digest({key: value for key, value in evidence.items() if key != 'binding_sha256'})):
        fail('document_binding')
    checked_pair(link['url'], evidence['final_url'])
    parsed = questions(item['campaignId'], evidence['pages'])
    if evidence['questions'] != parsed:
        fail('faq_replay_mismatch')
    answers = {entry['number']: entry['answer'] for entry in parsed}
    bank_club, pdf_club = _club(item, answers)
    limits = _limits(pdf_club)
    if item['campaignId'] == 14810:
        spending = re.search(r'Regardless of spending', pdf_club, re.I)
        if not spending:
            fail('club_spending_scope')
        no_spend = 'No spending requirement: ' + spending[0] + '.'
        activation_numbers = {2, 3, 5, 7, 19, 20, 21}
    else:
        if not re.fullmatch(r'No, MTP does not require turnover control[.]', answers[6]):
            fail('club_spending_scope')
        no_spend = answers[6]
        activation_numbers = {3, 8, 9, 10, 11}
    conflicts = _conflicts(item, answers, bank_club, pdf_club)
    full_faq = '\n'.join(str(entry['number']) + '. ' + entry['question'] + '\n' + entry['answer'] for entry in parsed)
    conditions = ('Официальный FAQ Mastercard — Frequently Asked Questions: ' + evidence['url']
                  + '\nSOLO Club: ' + pdf_club + '\n' + no_spend
                  + '\nПолный FAQ источника. Условия Premium/X и Welcome Period приведены в своём контексте; '
                    'они не вводят требование оборота для доступа SOLO Club без ограничения числа посещений.\n' + full_faq)
    if conflicts:
        conditions += '\nРазличия между карточкой банка и её PDF:\n'
        labels = {'spending_window': 'Период учёта расходов для Premium/X; к SOLO Club не применяется',
                  'welcome_start_date': 'Начало действия Welcome Period',
                  'welcome_start_event': 'Событие, с которого отсчитывают Welcome Period',
                  'club_guest_limits': 'Лимиты гостей SOLO Club'}
        for conflict in conflicts:
            conditions += labels[conflict['kind']] + ': '
            clauses = conflict.get('clauses') or [conflict]
            conditions += '\n'.join('Карточка банка: ' + value['bank_clause'] + '\nPDF: ' + value['pdf_clause'] for value in clauses) + '\n'
    activation = '\n'.join(entry['question'] + '\n' + entry['answer'] for entry in parsed if entry['number'] in activation_numbers)
    return {'conditions': conditions.strip(), 'activation': activation,
            'scope': {'member_tier': 'SOLO Club', 'card_product': 'Mastercard World Elite',
                      'personal_card_eligibility_verified': False, 'pdf_club_clause': pdf_club,
                      'club_spending_requirement': no_spend, 'guest_limits': limits, 'conflicts': conflicts},
            'warnings': ['linked_mastercard_pdf_read'] + (['source_conditions_conflict'] if conflicts else []),
            'document_details': {'document_sha256': evidence['document_sha256'],
                                 'public_aliases': sorted({evidence['url'], evidence['final_url']}),
                                 'discovery_label': link['label'], 'extraction_method': 'solo_source_owned_pdf_v1'}}


async def collect(client, item):
    link = document_link(item)
    data, final_url = await read_pdf(client, link['url'])
    return await within_source_budget(client, lambda: asyncio.to_thread(parse_document, item, data, final_url))
