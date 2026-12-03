"""Validate the two public Ural observations produced by the owner's Mac."""
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from adapters import extract, ural_catalog
from normalized import content_hash, text, validate_offer
from tier_sources import URAL_URL, ural_tiers
from ural_browser_capture import read_scope
from ural_ui import ROOT, reconcile_partners


MAX_BYTES = 12_000_000
SOURCES = {'ural': ('partners', ROOT), 'ural_tiers': ('rules', URAL_URL)}
MOSCOW = ZoneInfo('Europe/Moscow')


def validate_time(value, checked_at):
    seen = datetime.fromisoformat(value)
    checked = datetime.fromisoformat(checked_at)
    if (seen.utcoffset() != timedelta(0) or checked.tzinfo is None
            or seen > checked or seen.astimezone(MOSCOW).date() != checked.astimezone(MOSCOW).date()):
        raise ValueError('mac_ural_snapshot_outside_current_moscow_day')
    return value


def _partners(section, timestamp):
    catalog, cards = section['catalog'], section['cards']
    native, cats = catalog['partners'], catalog['category']
    if (not isinstance(cards, list) or not isinstance(native, list) or not isinstance(cats, list)
            or not 1 <= len(cats) <= 1000 or not 1 <= len(native) == len(cards) <= 1000):
        raise ValueError('mac_ural_catalog_count')
    expected = {'partner_' + str(item['id']) for item in native}
    categories = {cat['id'] for cat in cats if cat['name'].strip()}
    if (len(expected) != len(native) or len(categories) != len(cats)
            or any(p['category'] not in categories for p in native)):
        raise ValueError('mac_ural_catalog_identity')
    seen = set()
    fragments = []
    for card in cards:
        key, html = card['id'], card['html']
        if key in seen or key not in expected or not re.fullmatch(r'partner_\d+', key):
            raise ValueError('mac_ural_card_identity')
        node = read_scope(html, 'li[id^="partner_"]')
        content = node.select_one('.uk-accordion-content')
        if node.get('id') != key or content is None or not content.get_text(' ',strip=True):
            raise ValueError('mac_ural_card_scope')
        seen.add(key)
        fragments.append(html)
    native_records = ural_catalog(catalog, ROOT, timestamp)
    html_records = extract('ural', ''.join(fragments), ROOT, timestamp)
    by_id = {'partner_' + str(item['id']):item for item in native}
    by_category = {item['id']:item for item in cats}
    # HTML supplies some partners' actual terms when their JSON detail is
    # empty. Their own category restrictions and city IDs still apply.
    for row in html_records:
        original = by_id[row['native_id']]
        category = by_category[original['category']]
        row['category'] = text(category['name'])
        row['conditions_text'] += '\n' + text(category.get('text',''))
        row['details'].update(city_ids=original.get('city',[]),
                              preview=text(original.get('text',{}).get('preview','')))
        row['content_sha256'] = content_hash(row)
    rows, errors = reconcile_partners(native, native_records, html_records)
    if errors or not rows or {r['native_id'] for r in rows} != expected:
        raise ValueError('mac_ural_partner_terms_incomplete')
    return rows


def read_snapshot(path, source, checked_at, limit, expected_blob=''):
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError('mac_ural_snapshot_size')
    data = path.read_bytes()
    blob = hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()
    if expected_blob and expected_blob != blob:
        raise ValueError('mac_ural_blob_mismatch')
    snapshot = json.loads(data)
    if set(snapshot) != {'schema_version', 'partners', 'rules'} or type(snapshot['schema_version']) is not int or snapshot['schema_version'] != 1:
        raise ValueError('mac_ural_snapshot_schema')
    key, url = SOURCES[source]
    section = snapshot[key]
    if section['source_url'] != url:
        raise ValueError('mac_ural_source_url')
    timestamp = validate_time(section['observed_at'], checked_at)
    if source == 'ural':
        records = _partners(section, timestamp)
        scope = 'all publisher partner IDs reconciled with rendered cards'
    else:
        article = section['article_html']
        read_scope(article, '.uan-styled-text')
        records = ural_tiers(article, timestamp)
        scope = 'complete rendered tier article'
    for record in records:
        validate_offer(record)
    fields = {'discovered':len(records), 'mac_ural_observation':{'observed_at':timestamp, 'blob':blob},
              'coverage':f'Mac Chrome; {scope}; observed {timestamp}; git blob {blob}'}
    if len(records) > limit:
        fields['errors'] = [{'phase':'detail','reason':'detail_limit_reached','limit':limit}]
    return records[:limit], fields
