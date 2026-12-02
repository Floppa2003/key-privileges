"""Practical, dated Loyals evidence that the issuer explicitly accepts at checkout."""
from hashlib import sha256
import re


# Fingerprint of the complete caption at https://t.me/loyalsrussia/2336.
# Ignore presentation, never words, numbers or percentages. An edited caption
# needs a fresh review before these extracted terms can be shown again.
CAPTION_SHA256 = '35f17590b7f49a0bf17140565e36ed1c9eac61ac0a972ddd6fef07972df80ab9'
POST = 'loyalsrussia/2336'
URL = 'https://t.me/' + POST


def caption_fingerprint(body):
    tokens = re.findall(r'[\w%]+', body.casefold())
    return sha256(' '.join(tokens).encode()).hexdigest()


def redeemable_post(raw, as_of):
    if (raw.get('origin') != 'parser_offers' or raw.get('source_id') != 'loyals_announcements'
            or raw.get('kind') != 'announcement' or raw.get('link_kind') != 'source_post'
            or raw.get('source_status') != 'announced_unverified' or raw.get('source_url') != URL):
        return None
    d = raw['details']
    # November's original post explicitly states "до 15 декабря"; its date
    # anchors the year. The publication date is not a claimed campaign start.
    published = (d.get('published_at') or '')[:10]
    if published != '2026-11-19' or not published <= as_of <= '2026-12-15':
        return None
    parts = d.get('message_parts') or []
    if len(parts) != 1 or parts[0].get('native_id') != POST:
        return None
    if caption_fingerprint(parts[0].get('text') or '') != CAPTION_SHA256:
        return None
    return [
        'Ботаника', 'Loyals', 'Скидка 15%', '',
        'Предъявить карту Loyals или показать пост.',
        'Москва, Большая Грузинская, 61, стр. 1.', 'до 2026-12-15', 'Рестораны',
        raw.get('observed_at') or '', URL, 'Год указан по дате публикации 19 ноября 2026 года.',
        'Предложение по публикации', 'Срок указан в публикации', raw['id'],
        raw['origin'], str(raw['source_row']), 'Ботаника — предложение Loyals', '',
    ]


def historical_spring_card(raw, as_of):
    # This unchanged spring 2023 card was present in the 4 October 2026 source snapshot.
    if (as_of < '2026-10-04' or raw.get('source_id') != 'loyals'
            or raw.get('source_status') != 'public_http_unverified'):
        return False
    post = raw.get('details', {}).get('public_post') or {}
    return (post.get('id') == 5763 and post.get('link') == 'https://loyals.ru/botanika-2/'
            and post.get('modified_gmt') == '2023-04-24T13:03:33'
            and 'С 24 апреля по 24 июня' in (raw.get('benefit') or ''))
