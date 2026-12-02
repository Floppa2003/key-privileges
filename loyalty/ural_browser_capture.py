"""Prepare canonical offer rows from an ordinary browser's public Ural page.

This offline one-off input writes neither Google Sheets nor collector health.
The caller supplies the original .uan-styled-text article or individual
rendered partner list items, the source URL, and the real time of capture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from adapters import extract, node_text, ural_catalog
from normalized import content_hash, validate_offer
from practical_scope import publication_rows
from sheets_normalized import prepare
from tier_sources import URAL_URL, ural_tiers
from ural_ui import ROOT


def read_scope(html, selector):
    soup = BeautifulSoup(html, 'html.parser')
    roots = [node for node in soup.contents if isinstance(node, Tag)]
    matching = soup.select(selector)
    if len(roots) != 1 or len(matching) != 1 or matching[0] is not roots[0]:
        raise ValueError('unexpected_ural_browser_scope')
    if soup.select_one('form, input, select, textarea, script, iframe'):
        raise ValueError('unexpected_non_offer_nodes_in_ural_capture')
    return roots[0]


def record_observation(record, html, timestamp, precision, **scope):
    data = html.encode('utf-8')
    record['details']['browser_observation'] = {
        'mode': 'manual_public_browser',
        **scope,
        'sha256': hashlib.sha256(data).hexdigest(),
        'bytes': len(data),
        'observed_at_utc': timestamp,
        'time_precision': precision,
    }
    record['content_sha256'] = content_hash(record)
    validate_offer(record)


def partner_rows(capture, timestamp, precision, previous):
    cards = capture['cards']
    notes = capture['category_notes']
    if not isinstance(cards, list) or not 1 <= len(cards) <= 1000:
        raise ValueError('empty_or_oversized_ural_partner_capture')
    records = {}
    for card in cards:
        native = card['id']
        if not isinstance(native, str) or not re.fullmatch(r'partner_\d+', native):
            raise ValueError('invalid_ural_partner_identity')
        html = card['html']
        root = read_scope(html, 'li[id^="partner_"]')
        if root.get('id') != native:
            raise ValueError('ural_partner_identity_mismatch')
        terms = root.select_one('.uk-accordion-content')
        if terms is None or not terms.get_text(' ', strip=True):
            raise ValueError('ural_partner_missing_terms')
        category = card['category']
        if not isinstance(category, str) or not category.strip():
            raise ValueError('missing_ural_partner_category')
        category_text = card['category_text']
        if not isinstance(category_text, str) or notes.get(category) != category_text:
            raise ValueError('ural_partner_category_evidence_mismatch')
        title = node_text(root.select_one('.uk-accordion-title'))
        detail = terms.select_one('.uan-styled-text')
        preview = terms.select_one('.margin-top--20px')
        if not title or detail is None:
            raise ValueError('incomplete_ural_partner_detail')
        # The native JSON reader and the rendered UI expose the same named
        # fields. Reuse the normal parser for rates, category terms and tables.
        payload = {
            'partners': [{'id': native.removeprefix('partner_'), 'name': title, 'category': category,
                          'text': {'detail': detail.decode_contents(),
                                   'preview': preview.decode_contents() if preview else ''}}],
            'category': [{'id': category, 'name': category, 'text': category_text}],
        }
        parsed = ural_catalog(payload, ROOT, timestamp)
        if not parsed and not node_text(detail):
            parsed = extract('ural', html, ROOT, timestamp)
        if len(parsed) != 1 or parsed[0]['native_id'] != native:
            raise ValueError('ural_partner_extraction_mismatch')
        record = parsed[0]
        if native in records:
            raise ValueError('duplicate_ural_partner_capture')
        record['category'] = category
        record['details'].pop('city_ids', None)
        record['details']['preview'] = node_text(preview)
        record['details']['retrieval_method'] = 'public_browser_expanded_partner_card'
        prior = previous.get(record['id'])
        if prior:
            old = json.loads(prior[20])
            cities = old.get('city_ids')
            if cities:
                record['details']['previous_source_city_ids'] = {
                    'city_ids': cities, 'observed_at': prior[22],
                    'scope': 'previous_publisher_data_not_reobserved_in_card',
                }
            elif 'previous_source_city_ids' in old:
                record['details']['previous_source_city_ids'] = old['previous_source_city_ids']
        record_observation(record, html, timestamp, precision,
                           scope='single_rendered_partner_card',
                           selector='li#' + native, selected_category=category,
                           category_text_sha256=hashlib.sha256(category_text.encode('utf-8')).hexdigest())
        records[native] = record
    return list(records.values())


def prepare_observation(capture, previous=None):
    url, timestamp = capture['source_url'], capture['observed_at']
    date = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    if date.utcoffset() is None or date.utcoffset().total_seconds() != 0:
        raise ValueError('ural_browser_capture_requires_utc')
    precision = capture.get('time_precision', 'millisecond' if date.microsecond else 'second')
    if precision not in ('millisecond', 'second', 'minute') or (precision == 'minute' and (date.second or date.microsecond)) or (precision == 'millisecond' and date.microsecond % 1000):
        raise ValueError('invalid_ural_observation_precision')
    if url == URAL_URL:
        html = capture['article_html']
        read_scope(html, '.uan-styled-text')
        records = ural_tiers(html, timestamp)
        for record in records:
            record_observation(record, html, timestamp, precision,
                               scope='complete_rendered_rules_article', selector='.uan-styled-text')
        source, scope = 'ural_tiers', 'complete_rendered_rules_article'
    elif url == ROOT:
        records = partner_rows(capture, timestamp, precision, previous or {})
        source, scope = 'ural', 'captured_rendered_cards_only'
    else:
        raise ValueError('unsupported_ural_browser_source')
    # The ordinary collection's run/coverage rows remain separate.
    size = len(records)
    report = {
        'source_id': source, 'name': records[0]['program'], 'root': url,
        'status': 'manual_browser_verified', 'discovered': size, 'normalized': size,
        'failed': 0, 'coverage': scope + '; manual_public_browser; scheduled_collector_independently_reported',
        'region': None, 'errors': [], 'observed_at': timestamp,
    }
    short_time = date.strftime('%Y%m%dT%H%MZ' if precision == 'minute' else '%Y%m%dT%H%M%SZ')
    run_id = f'public-browser-{short_time}-{source.replace("_","-")}'
    bundle = {'schema_version': 2, 'run_id': run_id, 'observed_at': timestamp,
              'sources': [report], 'records': records}
    cells = publication_rows(prepare(bundle), {r['id']: source for r in records})
    return cells['parser_offers']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--previous-parser-rows', type=Path,
                        help='private input of previously observed canonical IDs and city metadata')
    args = parser.parse_args()
    if args.capture.stat().st_size > 12_000_000:
        raise ValueError('oversized_ural_browser_capture')
    capture = json.loads(args.capture.read_text(encoding='utf-8'))
    previous = {}
    if args.previous_parser_rows:
        old = json.loads(args.previous_parser_rows.read_text(encoding='utf-8'))
        previous = {item['row'][0]: item['row'] for item in old}
        if len(previous) != len(old):
            raise ValueError('duplicate_previous_ural_partner_id')
    rows = prepare_observation(capture, previous)
    args.output.write_text(json.dumps(rows, ensure_ascii=False), encoding='utf-8')
    print(f'{len(rows)} validated parser_offers rows')


if __name__ == '__main__':
    main()
