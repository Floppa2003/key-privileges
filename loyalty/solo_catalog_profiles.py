"""Reviewed anonymous card catalogues; pure helpers also used by the publisher."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from source_diagnostics import ParseError

HOST = 'https://bankofgeorgia.ge'
API = HOST + '/api/bog-b/offers-hub/get-offers'
PAGE_SIZE = 20
PROFILE_FILTERS = {
    'solo_card_products': {'productId': '3;10;8;9'},
    'solo_cards_combined': {'soloCampaign': 'true', 'productId': '3;10;8;9'},
    # Saved v3 evidence binds these exact historical names and filters.
    'solo': {'productId': '3'},
    'visa_travel': {
        'productId': '3;13', 'categoryId': '12',
        'brandId': '133882;134068;134149;134125;133723;134171;134074;133986;134204',
    },
    'mastercard_travel': {
        'productId': '3;10', 'categoryId': '12',
        'brandId': '134167;133800;134072;133802;123028;134070;134189;134169;134147;133995',
    },
    'visa_platinum_shopping': {'productId': '8', 'categoryId': '109'},
    'mastercard_shopping': {'productId': '10', 'categoryId': '109'},
    'visa_signature_shopping': {'productId': '9', 'categoryId': '109'},
}
PRODUCT_CODES = {
    '3': 'SOLO', '8': 'VISA_CREDIT_PLATINUM', '9': 'VISA_CREDIT_SIGNATURE',
    '10': 'MASTERCARD_WORLD_ELITE', '13': 'VISA_CARDS',
}


def profile_filters(profile):
    if not isinstance(profile, str) or profile not in PROFILE_FILTERS:
        raise ParseError('solo_catalogue_profile_unknown')
    return dict(PROFILE_FILTERS[profile])


def selected_profiles(cfg):
    profiles = cfg.get('catalogue_profiles', ['solo'])
    if (not isinstance(profiles, list) or not profiles
            or any(not isinstance(value, str) or value not in PROFILE_FILTERS for value in profiles)
            or len(profiles) != len(set(profiles))):
        raise ParseError('solo_catalogue_profiles_invalid')
    return profiles


def page_url(profile, page):
    if type(page) is not int or not 0 <= page < 2500:
        raise ParseError('solo_catalogue_page_invalid')
    return API + '?' + urlencode({**profile_filters(profile), 'pageInfo': 'true',
                                  'pageNumber': page, 'pageSize': PAGE_SIZE})


def catalogue_url(profile):
    return HOST + '/en/offers-hub/catalog?' + urlencode(profile_filters(profile))


def catalog_post_allowed(url, data):
    """Permit only the observed filters, bounded paging and an empty read body."""
    u = urlsplit(url)
    if (u.scheme != 'https' or u.netloc != 'bankofgeorgia.ge'
            or u.path != '/api/bog-b/offers-hub/get-offers' or u.fragment
            or type(data) is not dict or data):
        return False
    pairs = parse_qsl(u.query, keep_blank_values=True)
    query = dict(pairs)
    if len(pairs) != len(query):
        return False
    page = query.pop('pageNumber', '')
    if (query.pop('pageInfo', None) != 'true' or query.pop('pageSize', None) != '20'
            or not re.fullmatch(r'0|[1-9][0-9]{0,3}', page) or int(page) >= 2500):
        return False
    return any(query == expected for expected in PROFILE_FILTERS.values())


def validate_profile_item(data, profile):
    filters = profile_filters(profile)
    if filters.get('soloCampaign') == 'true' and data.get('soloCampaign') is not True:
        raise ParseError('solo_campaign_filter_drift', selector='soloCampaign')
    allowed = {PRODUCT_CODES[value] for value in filters['productId'].split(';')}
    codes = data.get('productCodes')
    if not isinstance(codes, str) or not allowed.intersection(codes.split(';')):
        raise ParseError('solo_product_filter_drift', selector='productCodes')
    if 'categoryId' in filters and data.get('categoryId') != int(filters['categoryId']):
        raise ParseError('solo_category_filter_drift', selector='categoryId')
    if 'brandId' in filters:
        brands = data.get('brandIds')
        if (not isinstance(brands, str) or not re.fullmatch(r'[1-9][0-9]*(?:;[1-9][0-9]*)*', brands)
                or not set(brands.split(';')).intersection(filters['brandId'].split(';'))):
            raise ParseError('solo_brand_filter_drift', selector='brandIds')
