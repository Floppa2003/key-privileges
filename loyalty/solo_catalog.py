"""Anonymous SOLO product catalogue with the bank's complete owned conditions."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from expansion_common import ExcludedOffer, check_period, compact, reported, sha
from normalized import number
from public_reward_projection import make_record, plain
from read_budget import stops_catalog, within_source_budget
from source_diagnostics import ParseError, error_record
from solo_catalog_profiles import (catalogue_url, page_url as profile_page_url,
                                   profile_filters, selected_profiles, validate_profile_item)

SOURCE = 'solo_public_offers'
PROGRAM = 'SOLO Club — Bank of Georgia'
HOST = 'https://bankofgeorgia.ge'
ROOT = HOST + '/en/offers-hub/catalog/solo?segment=SOLO'
FILTERED_ROOT = HOST + '/en/offers-hub/catalog/solo?productId=3'
COMBINED_ROOT = catalogue_url('solo_cards_combined')
CARD_PRODUCTS_ROOT = catalogue_url('solo_card_products')
API = HOST + '/api/bog-b/offers-hub/get-offers'
PAGE_SIZE = 20
MAX_ITEMS = 2500
OWNED_FIELDS = (
    'campaignId', 'startDate', 'endDate', 'sourceChannel', 'soloCampaign',
    'activatingCampaign', 'activationPeriodInDays', 'categoryId', 'categoryDesc',
    'productCodes', 'sectionTypes', 'benefitName', 'benefitValue', 'benefitBadge',
    'benefText', 'cityIds', 'cityNames', 'brandIds', 'brandNames', 'brandDesc',
    'address', 'phoneNumber', 'instagram', 'facebook', 'website',
    'generatedCampaignDesc', 'title', 'shortDesc', 'longDesc', 'segmentTypes',
)


def digest(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def page_url(page, profile='solo'):
    return profile_page_url(profile, page)


def tokens(value):
    return [part.strip() for part in (value or '').split(';') if part.strip()]


def owned_item(item):
    data = {key: item.get(key) for key in OWNED_FIELDS}
    # These are unordered native audience sets, unlike paired city/brand lists.
    # Sort without trimming or deduplicating: malformed syntax still fails below.
    # The unmodified response fingerprint is kept separately in run coverage.
    for key in ('productCodes', 'segmentTypes'):
        if isinstance(data[key], str):
            data[key] = ';'.join(sorted(data[key].split(';')))
    return data


def source_date(value):
    if type(value) is not int or not 946684800000 <= value <= 7258118400000 or value % 86400000:
        raise ParseError('solo_source_date_invalid', selector='startDate/endDate')
    return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()


def validate_item(data, language='en', profile='solo'):
    if not isinstance(data, dict) or set(data) != set(OWNED_FIELDS):
        raise ParseError('solo_owned_fields_shape')
    if type(data['campaignId']) is not int or not 1 <= data['campaignId'] <= 2147483647:
        raise ParseError('solo_campaign_identity')
    if not isinstance(data['title'], str) or not compact(data['title']):
        raise ParseError('solo_title_missing')
    # Two public catalogue offers are authored in the bank's ADS_MANAGER.
    # This field is the content origin, not an authenticated customer channel.
    if data['sourceChannel'] not in ('OFFERS_HUB', 'ADS_MANAGER'):
        raise ParseError('solo_source_channel_changed')
    for field in ('productCodes', 'segmentTypes'):
        value = data[field]
        if (not isinstance(value, str) or not re.fullmatch(r'[A-Z0-9_]+(?:;[A-Z0-9_]+)*', value)
                or len(tokens(value)) != len(set(tokens(value)))):
            raise ParseError('solo_audience_fields_invalid', selector=field)
    validate_profile_item(data, profile)
    if type(data['soloCampaign']) is not bool or type(data['activatingCampaign']) is not bool:
        raise ParseError('solo_campaign_flags_invalid')
    if data['benefitName'] not in ('DISCOUNT', 'CASHBACK', 'OTHER'):
        raise ParseError('solo_benefit_type_changed')
    value = data['benefitValue']
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
        raise ParseError('solo_benefit_value_invalid')
    for field in ('longDesc', 'shortDesc', 'generatedCampaignDesc'):
        if data[field] is not None and (not isinstance(data[field], str) or len(data[field]) > 80000):
            raise ParseError('solo_text_field_invalid', selector=field)
    start, end = source_date(data['startDate']), source_date(data['endDate'])
    if start > end:
        raise ParseError('solo_source_period_reversed')
    if language == 'en':
        period = 'Promotion period: ' + '.'.join(reversed(start.split('-'))) + '-' + '.'.join(reversed(end.split('-')))
        if data['generatedCampaignDesc'] != period:
            raise ParseError('solo_source_period_disagreement')


def validate_evidence(evidence):
    if (not isinstance(evidence, dict) or type(evidence.get('projection_version')) is not int
            or evidence['projection_version'] not in (1, 2, 3, 4) or evidence.get('source_language') != 'en'):
        raise ParseError('solo_evidence_version')
    version = evidence['projection_version']
    profile = evidence.get('catalogue_profile') if version >= 3 else 'solo'
    profile_filters(profile)
    data = evidence.get('data')
    validate_item(data, profile=profile)
    if version == 2 or version == 3 and data['campaignId'] in (14806, 14810):
        from solo_mastercard_rules import CAMPAIGNS, source_fields as pdf_fields
        if data['campaignId'] not in CAMPAIGNS or not isinstance(evidence.get('mastercard_pdf'), dict):
            raise ParseError('solo_linked_pdf_version_scope')
        pdf_fields(data, evidence['mastercard_pdf'])
    elif 'mastercard_pdf' in evidence:
        raise ParseError('solo_linked_pdf_version_scope')
    visa_attachments = {'visa_hotels', 'visa_kutaisi'} & set(evidence)
    if version == 4:
        from solo_visa_hotels import CAMPAIGN as HOTEL_CAMPAIGN, source_fields as hotel_fields
        from solo_visa_kutaisi import CAMPAIGN as KUTAISI_CAMPAIGN, source_fields as kutaisi_fields
        adapters = {HOTEL_CAMPAIGN: ('visa_hotels', hotel_fields),
                    KUTAISI_CAMPAIGN: ('visa_kutaisi', kutaisi_fields)}
        binding = adapters.get(data['campaignId'])
        if (binding is None or visa_attachments != {binding[0]}
                or not isinstance(evidence.get(binding[0]), dict)):
            raise ParseError('solo_linked_visa_version_scope')
        binding[1](data, evidence[binding[0]])
    elif visa_attachments:
        raise ParseError('solo_linked_visa_version_scope')
    native = 'campaign:' + str(data['campaignId'])
    locale = 'ka' if evidence.get('terms_fallback') is not None else 'en'
    if (evidence.get('native') != native
            or evidence.get('url') != HOST + '/' + locale + '/offers-hub/details/' + str(data['campaignId'])
            or evidence.get('offer_sha256') != digest(data)):
        raise ParseError('solo_offer_evidence_identity')
    page = evidence.get('page')
    if (not isinstance(page, dict)
            or version >= 3 and page.get('profile') != profile):
        raise ParseError('solo_page_evidence_identity')
    number, size, total, count, pages = (page.get(key) for key in
        ('page_number', 'page_size', 'total_items', 'item_count', 'total_pages'))
    if (any(type(value) is not int for value in (number, size, total, count, pages))
            or not 1 <= total <= MAX_ITEMS or size != PAGE_SIZE
            or pages != math.ceil(total / size) or not 0 <= number < pages
            or count != min(size, total - number * size)
            or page.get('url') != page_url(number, profile) or evidence.get('page_sha256') != digest(page)):
        raise ParseError('solo_page_evidence_identity')
    members = page.get('offers')
    if (not isinstance(members, list) or len(members) != count
            or any(not isinstance(member, dict) or set(member) != {'campaign_id', 'sha256'}
                   or type(member['campaign_id']) is not int or member['campaign_id'] <= 0
                   or not isinstance(member['sha256'], str)
                   or not re.fullmatch(r'[a-f0-9]{64}', member['sha256']) for member in members)
            or len({member['campaign_id'] for member in members}) != count
            or {'campaign_id': data['campaignId'], 'sha256': evidence['offer_sha256']} not in members):
        raise ParseError('solo_page_membership_mismatch')
    fallback = evidence.get('terms_fallback')
    if fallback is not None:
        if (not isinstance(fallback, dict) or fallback.get('source_language') != 'ka'
                or fallback.get('url') != HOST + '/api/bog-b/offers-hub/get-offer-details?id=' + str(data['campaignId'])
                or plain(data['longDesc'] or '')):
            raise ParseError('solo_fallback_identity_mismatch')
        original = fallback.get('data')
        validate_item(original, 'ka', profile=profile)
        binding = ('campaignId', 'startDate', 'endDate', 'sourceChannel', 'soloCampaign',
                   'activatingCampaign', 'activationPeriodInDays', 'categoryId', 'brandIds',
                   'productCodes', 'benefitName', 'benefitValue')
        if (any(original[key] != data[key] for key in binding)
                or fallback.get('offer_sha256') != digest(original)):
            raise ParseError('solo_fallback_identity_mismatch')


def owned_rate_claims(body, kind):
    """Bind a percentage to its own affirmative discount/cashback clause."""
    claims = []
    for clause in re.split(r'(?<=[.!?;])\s+|\n+', body):
        for match in re.finditer(r'(?<![\d.,])(\d+(?:[.,]\d+)?)\s*%', clause):
            before, after = clause[:match.start()], clause[match.end():]
            if re.search(r'\b(?:no|not|without|doesn\x27t)\b', before[-120:], re.I):
                continue
            qualifier = ('up_to' if re.search(r'\bup\s+to\s*$', before, re.I) else
                         'at_least' if re.search(r'\bat\s+least\s*$', before, re.I) else 'exact')
            if qualifier == 'exact' and re.search(r'(?:\d\s*%?\s*[-–—]|\bto|\bbetween\s+\d+)\s*$', before, re.I):
                continue  # An unreviewed range must not donate its upper endpoint.
            if kind == 'discount':
                owned = (re.match(r'\s*(?:discount|off)\b', after, re.I)
                         or re.search(r'\bdiscount(?:\s+of)?\s*(?:(?:up\s+to|at\s+least)\s*)?$', before, re.I))
            else:
                owned = (re.match(r'\s*(?:cashback\b|(?:-\s*იანი\s+)?ქეშბექ)', after, re.I)
                         or re.search(r'\b(?:cashback(?:\s+of)?|(?:get|receive)\s+back)\s*(?:(?:up\s+to|at\s+least)\s*)?$', before, re.I)
                         or re.match(r'\s+of\s+(?:(?:the|your)\s+)?(?:amount|payment|paid\s+amount)(?:\s+(?:spent|paid))?\s+back\b', after, re.I))
            if owned and 0 <= float(match[1].replace(',', '.')) <= 100:
                claims.append({'value': number(match[1]), 'qualifier': qualifier, 'fragment': clause})
    return claims


def until_date_conflict(body, end, period, *, include_embedded=False):
    """Compare offer-owned expiry claims; retain legacy projections unchanged."""
    months = {name.lower(): index for index, name in enumerate(
        ('January', 'February', 'March', 'April', 'May', 'June',
         'July', 'August', 'September', 'October', 'November', 'December'), 1)}
    names = '|'.join(months)
    date_pattern = (rf'(?:(?P<m1>{names})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?'
                    rf'|(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m2>{names}))'
                    r'(?:,?\s+(?P<year>\d{4}))?\b')
    leading = re.match(r'Until\s+' + date_pattern, body, re.I)
    matches = [leading] if leading else []
    if include_embedded:
        # A booking/travel subperiod or an arbitrary date is not the offer's
        # expiry. Require an affirmative offer/promotion subject at a sentence
        # or paragraph boundary, keeping the actual source phrase as evidence.
        owner = (r'(?:^|(?<=[.!?])\s+)(?:(?:the|this)\s+)?(?:offer|promotion)\s+'
                 r'(?:is\s+valid\s+until|ends(?:\s+on)?)\s+')
        matches.extend(re.finditer(owner + date_pattern, body, re.I | re.M))
    for match in matches:
        month = months[(match['m1'] or match['m2']).lower()]
        day = int(match['d1'] or match['d2'])
        if match is not leading:
            try:
                # Leap year is only a calendar-shape check when no year was
                # stated; it is never attached to the claim or compared.
                datetime(int(match['year']) if match['year'] else 2000, month, day)
            except ValueError:
                continue
        if ((month, day) != (int(end[5:7]), int(end[8:10]))
                or match['year'] and match['year'] != end[:4]):
            return [match[0].strip(), period]
    return []


def concrete_other(body):
    """Keep disclosed monetary/access perks, not a tour ad or 'exclusive offers'."""
    if owned_rate_claims(body, 'discount') or owned_rate_claims(body, 'cashback'):
        return True
    if (re.search(r'\bdiscount\b', body, re.I)
            and re.search(r'\d\s*%|\bGEL\s*[\d,]+|[\d,]+\s*GEL\b', body, re.I)):
        return True  # Owned discount tables/prices; no rate is inferred from them.
    if re.search(r'\bspecial\s+rate\b.{0,80}\bSOLO\b', body, re.I):
        return True
    if re.search(r'\b(?:Fast\s*Track|LoungeKey|DragonPass|Business\s+Lounge)\b', body, re.I):
        return True  # Named airport access, with all card/quota conditions retained.
    if (re.search(r'\bConcierge\s+service\b', body, re.I)
            and re.search(r'\b(?:activate|contact)\b', body, re.I)):
        return True
    if re.search(r'\breceive\s+travel\s+insurance\b', body, re.I):
        return True
    if re.search(r'\bpay\s+for\s+\d+\s+nights?\s+instead\s+of\s+\d+\s+nights?\b', body, re.I):
        return True
    return any(re.search(r'\b(?:receive|enjoy|use|get)\b.{0,100}\b(?:free|complimentary)\b', line, re.I)
               and not re.search(r'\b(?:not|no)\b', line, re.I) for line in body.splitlines())


def source_fields(evidence):
    validate_evidence(evidence)
    data = evidence['data']
    terms_data = (evidence.get('terms_fallback') or {}).get('data', data)
    body = plain(terms_data['longDesc'] or '')
    if not body:
        raise ParseError('solo_full_conditions_missing', selector='result.offers[].longDesc')
    hotel = None
    if 'visa_hotels' in evidence:
        from solo_visa_hotels import source_fields as hotel_fields
        hotel = hotel_fields(data, evidence['visa_hotels'])
    if data['benefitName'] == 'OTHER' and not concrete_other(body) and hotel is None:
        raise ExcludedOffer('no_concrete_partner_benefit')
    summary = plain(data.get('shortDesc') or '')
    first = body.splitlines()[0]
    benefit = first if not summary or summary.casefold() in ('special offer', 'special offers') else summary + '\n' + first
    if not summary or summary.casefold() in ('special offer', 'special offers'):
        club = [line for line in body.splitlines() if re.match(r'^[•*\-]?\s*SOLO\s+Club\s*[-–—]', line, re.I)]
        if club:
            benefit = '\n'.join(club)
        elif re.search(r'\bdiscount\s+on\s+the\s+following\s+services\s*:$', first, re.I):
            block = [first]
            for line in body.splitlines()[1:]:
                if not re.match(r'^\d+(?:[.,]\d+)?%\s*[−–—-]', line):
                    break
                block.append(line)
            benefit = '\n'.join(block)
    terms = [dict(kind='partner_privilege', fragment=benefit)]
    warnings = []
    unspecified_special_rate = (re.search(r'\bspecial\s+rate\b', body, re.I)
                                and not owned_rate_claims(body, 'discount')
                                and not re.search(r'(?:\b(?:GEL|USD|EUR)\s*\d|\d\s*(?:GEL|USD|EUR)\b|[€$]\s*\d)', body, re.I))
    if unspecified_special_rate:
        benefit += '\nРазмер специального тарифа в полных условиях не указан.'
        terms = [dict(kind='partner_privilege', fragment=benefit)]
        warnings.append('source_special_rate_amount_not_stated')
    headline = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*%\s*(discount|cashback)(?:\s*,.*)?', summary, re.I)
    if headline and 0 <= float(headline[1].replace(',', '.')) <= 100:
        value, kind = number(headline[1]), headline[2].lower()
        claims = owned_rate_claims(body, kind)
        matching = [claim for claim in claims if claim['value'] == value]
        conflict = (data['benefitName'] != 'OTHER' and
                    (data['benefitName'].lower() != kind or data['benefitValue'] is None
                     or number(str(data['benefitValue'])) != value))
        if conflict or (claims and not matching):
            # Keep both source versions in conditions/evidence. Neither the
            # headline nor a different body percentage becomes an agreed rate.
            warnings.append('source_summary_rate_conflict')
            label = 'Скидка' if kind == 'discount' else 'Кешбэк'
            benefit = (label + ' требует уточнения: краткое описание — ' + summary
                       + '; полные условия — ' + (claims[0]['fragment'] if claims else first))
            terms = [dict(kind='partner_privilege', fragment=benefit)]
        elif matching and len({claim['qualifier'] for claim in matching}) == 1:
            qualifier = matching[0]['qualifier']
            fragment = summary
            if qualifier != 'exact':
                benefit = fragment = matching[0]['fragment']
            terms = [dict(kind=kind, value=value, unit='percent', qualifier=qualifier, fragment=fragment)]
        else:
            warnings.append('source_numeric_body_unconfirmed')
    references = []
    for link in BeautifulSoup(terms_data['longDesc'], 'html.parser').select('a[href]'):
        href = link['href'].strip()
        if href and not re.match(r'(?i)^(javascript|data):', href):
            references.append(plain(link) + ' — ' + href)
    conditions = body
    if summary:
        conditions += '\nSource summary: ' + summary
    if data.get('generatedCampaignDesc'):
        conditions += '\n' + plain(data['generatedCampaignDesc'])
    conditions += '\nSource product codes: ' + data['productCodes']
    if data.get('cityNames'):
        conditions += '\nSource cities: ' + data['cityNames']
    if references:
        conditions += '\nSource links:\n' + '\n'.join(dict.fromkeys(references))
    if evidence.get('terms_fallback'):
        conditions += '\nПолные условия опубликованы на грузинском языке: ' + evidence['url']
    if unspecified_special_rate:
        conditions += '\nРазмер специального тарифа в полных условиях не указан.'
    date_conflicts = until_date_conflict(body, source_date(data['endDate']), data['generatedCampaignDesc'],
                                       include_embedded=evidence['projection_version'] >= 3)
    if date_conflicts:
        warnings.append('source_date_conflict')
        conditions += '\nСрок требует уточнения: в условиях — ' + date_conflicts[0] + '; в каталоге — ' + date_conflicts[1]
    action = '\n'.join(line for line in body.splitlines() if re.search(
        r'\b(pay|payment|register|book|activate|download|present|purchase|SOLO|cardholders)\b', line, re.I))
    catalogue_filter = (urlencode(profile_filters(evidence['catalogue_profile']))
                        if evidence['projection_version'] >= 3 else 'productId=3')
    scope = {'source_product_codes': tokens(data['productCodes']),
             'source_segment_types': tokens(data.get('segmentTypes')),
             'source_benefit_type': data['benefitName'],
             'solo_catalogue_filter': catalogue_filter,
             'personal_card_eligibility_verified': False,
             'published_eligibility_clauses': [line for line in body.splitlines()
                 if re.search(r'\b(SOLO|Visa|Mastercard|Club|cardholders)\b', line, re.I)]}
    result = dict(native=evidence['native'], program=PROGRAM, partner=compact(data['title']),
                title=compact(data['title']), benefit=benefit, conditions=conditions,
                activation=action, url=evidence['url'], category=compact(data['categoryDesc']),
                valid_from=source_date(data['startDate']), valid_until=source_date(data['endDate']),
                locator='offers-hub/get-offers; ' + catalogue_filter + '; campaignId=' + str(data['campaignId']) + '; longDesc',
                terms=terms, scope=scope,
                date_conflict_evidence=date_conflicts, document_details={},
                warnings=['source_product_is_not_personal_card_entitlement',
                          'source_language_en_preserved', 'linked_terms_not_fetched'] +
                         (['source_conditions_language_ka_fallback'] if evidence.get('terms_fallback') else []) + warnings)
    if evidence['projection_version'] >= 2 and 'mastercard_pdf' in evidence:
        from solo_mastercard_rules import source_fields as pdf_fields
        attachment = pdf_fields(data, evidence['mastercard_pdf'])
        result['conditions'] += '\n\n' + attachment['conditions']
        result['activation'] += '\n\n' + attachment['activation']
        result['scope']['mastercard_pdf'] = attachment['scope']
        result['warnings'] = [warning for warning in result['warnings'] if warning != 'linked_terms_not_fetched']
        result['warnings'].extend(attachment['warnings'] + ['other_linked_terms_not_fetched'])
        result['document_details'] = attachment['document_details']
        result['locator'] += '; owned FAQ a[href]; PDF numbered questions'
    if hotel is not None:
        result['benefit'] = hotel['benefit']
        result['terms'] = [dict(kind='partner_privilege', fragment=hotel['benefit'])]
        result['conditions'] += '\n\n' + hotel['conditions']
        result['activation'] += '\n\n' + hotel['activation']
        result['scope']['visa_hotels'] = hotel['scope']
        result['warnings'] = [warning for warning in result['warnings'] if warning != 'linked_terms_not_fetched']
        result['warnings'].extend(hotel['warnings'])
        if hotel['valid_until'] != result['valid_until']:
            conflict = ['Visa: ' + hotel['valid_until'], 'Bank of Georgia: ' + result['valid_until']]
            result['date_conflict_evidence'].extend(conflict)
            result['warnings'].append('source_date_conflict')
            result['conditions'] += '\nСрок требует уточнения: ' + '; '.join(conflict)
            result['valid_until'] = min(hotel['valid_until'], result['valid_until'])
        result['locator'] += '; bank-owned Visa href; main richtext privilege and conditions lists'
    if 'visa_kutaisi' in evidence:
        from solo_visa_kutaisi import source_fields as kutaisi_fields
        attachment = kutaisi_fields(data, evidence['visa_kutaisi'])
        result['conditions'] += '\n\n' + attachment['conditions']
        result['activation'] += '\n\n' + attachment['activation']
        result['scope']['visa_kutaisi'] = attachment['scope']
        result['warnings'] = [warning for warning in result['warnings'] if warning != 'linked_terms_not_fetched']
        result['warnings'].extend(attachment['warnings'])
        result['date_conflict_evidence'].extend(attachment['date_conflict_evidence'])
        result['document_details'] = attachment['document_details']
        result['locator'] += '; bank-owned Visa offer; owned Operational Information Checklist PDF'
    return result


def page_items(response, page_number, expected, seen, *, allow_empty=False):
    if not isinstance(response, dict) or type(response.get('code')) is not int:
        raise ParseError('solo_api_response_shape', selector='code/result')
    if response['code'] != 0:
        raise ParseError('solo_api_code_nonzero', selector='code')
    result = response.get('result')
    if not isinstance(result, dict) or not isinstance(result.get('offers'), list):
        raise ParseError('solo_api_response_shape', selector='result.offers')
    total, pages, count = (result.get(key) for key in
        ('totalItemCount', 'totalPageCount', 'currentItemCount'))
    if any(type(value) is not int for value in (total, pages, count)) or not 0 <= total <= MAX_ITEMS:
        raise ParseError('solo_catalogue_count_invalid')
    if expected is not None and (total, pages) != expected:
        raise ParseError('solo_pagination_changed')
    if total == 0:
        if (not allow_empty or page_number != 0 or pages != 0 or count != 0
                or result['offers'] or response.get('error') is not None):
            raise ParseError('solo_catalogue_count_invalid')
        return [], (0, 0)
    if (pages != math.ceil(total / PAGE_SIZE) or not 0 <= page_number < pages
            or count != len(result['offers']) or count != min(PAGE_SIZE, total - page_number * PAGE_SIZE)):
        raise ParseError('solo_page_count_mismatch')
    if any(not isinstance(item, dict) or type(item.get('campaignId')) is not int
           or not 1 <= item['campaignId'] <= 2147483647 for item in result['offers']):
        raise ParseError('solo_campaign_identity')
    ids = [item['campaignId'] for item in result['offers']]
    if len(set(ids)) != len(ids) or set(ids) & seen:
        raise ParseError('solo_duplicate_campaign')
    items = [owned_item(item) for item in result['offers']]
    return items, (total, pages)


def append_error(report, exc, phase, native, url, page_number, profile=None):
    report['errors'].append({**error_record(exc, phase, url), 'native': native,
                             'page_number': page_number, 'request_url': url,
                             **({'catalogue_profile': profile} if profile is not None else {})})


async def catalogue_union(client, profiles, report):
    """Account for every required query before publishing any overlapping ID."""
    offers, memberships, inventory, blocked = {}, {}, set(), set()
    pages, coverage = [], []
    union_limit = False
    for profile in profiles:
        expected, seen, page_number = None, set(), 0
        initial_errors = len(report['errors'])
        while not union_limit:
            url = page_url(page_number, profile)
            try:
                response = await within_source_budget(client, lambda: client.json(
                    url, method='POST', data={}, content_type='application/json', language='en'))
                items, expected = page_items(response, page_number, expected, seen,
                                             allow_empty=profile not in ('solo', 'solo_cards_combined',
                                                                         'solo_card_products'))
            except Exception as exc:
                append_error(report, exc, 'catalog', 'page:' + str(page_number),
                             url, page_number, profile)
                break
            seen.update(item['campaignId'] for item in items)
            page = {'profile': profile, 'url': url, 'page_number': page_number,
                    'page_size': PAGE_SIZE, 'total_items': expected[0],
                    'total_pages': expected[1], 'item_count': len(items),
                    'offers': [{'campaign_id': item['campaignId'], 'sha256': digest(item)}
                               for item in items]}
            page_hash = digest(page)
            pages.append({'profile': profile, 'page_number': page_number, 'url': url,
                          'page_sha256': page_hash, 'response_json_sha256': digest(response),
                          'count': len(items)})
            for item in items:
                native = 'campaign:' + str(item['campaignId'])
                if native not in inventory and len(inventory) >= MAX_ITEMS:
                    append_error(report, ParseError('solo_catalogue_union_limit'), 'catalog',
                                 native, url, page_number, profile)
                    union_limit = True
                    break
                inventory.add(native)
                memberships.setdefault(native, []).append(profile)
                try:
                    validate_item(item, profile=profile)
                    if native in offers and offers[native]['data'] != item:
                        raise ParseError('solo_cross_catalogue_terms_conflict')
                    offers.setdefault(native, {
                        'projection_version': 3, 'source_language': 'en',
                        'catalogue_profile': profile, 'native': native,
                        'url': HOST + '/en/offers-hub/details/' + str(item['campaignId']),
                        'data': item, 'offer_sha256': digest(item),
                        'page': page, 'page_sha256': page_hash,
                    })
                except Exception as exc:
                    blocked.add(native)
                    append_error(report, exc, 'catalog_item', native, url, page_number, profile)
            page_number += 1
            if union_limit or page_number >= expected[1]:
                break
        coverage.append({
            'profile': profile, 'filters': profile_filters(profile),
            'catalogue_url': catalogue_url(profile),
            'expected_total': expected[0] if expected else None,
            'observed_count': len(seen), 'ids': sorted('campaign:' + str(value) for value in seen),
            'complete': (expected is not None and len(seen) == expected[0]
                         and len(report['errors']) == initial_errors),
        })
    return offers, sorted(inventory), blocked, pages, coverage, memberships


async def collect(client, cfg, report, now, limit):
    if cfg.get('id') != SOURCE or cfg.get('url') not in (ROOT, FILTERED_ROOT, COMBINED_ROOT, CARD_PRODUCTS_ROOT):
        raise ParseError('solo_config_identity')
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ParseError('solo_detail_limit_invalid')
    profiles = selected_profiles(cfg)
    offers, inventory, blocked, pages, profile_coverage, memberships = await catalogue_union(
        client, profiles, report)
    rows, excluded, fallback_reads, pdf_reads, html_reads = [], {}, [], [], []
    processed = 0
    for native, evidence in offers.items():
        if native in blocked:
            continue
        profile = evidence['catalogue_profile']
        page_number = evidence['page']['page_number']
        active_request_url = evidence['page']['url']
        if processed >= limit:
            append_error(report, ParseError('solo_detail_limit_reached'), 'catalog', native,
                         active_request_url, page_number, profile)
            break
        processed += 1
        item = evidence['data']
        phase = 'detail'
        try:
            check_period(source_date(item['startDate']), source_date(item['endDate']), now)
            if not plain(item.get('longDesc') or ''):
                detail_url = HOST + '/api/bog-b/offers-hub/get-offer-details?id=' + str(item['campaignId'])
                active_request_url = detail_url
                detail = await within_source_budget(client, lambda: client.json(detail_url, language='ka'))
                fallback_reads.append({'native': native, 'url': detail_url, 'source_language': 'ka',
                                       'response_json_sha256': digest(detail)})
                if (not isinstance(detail, dict) or not isinstance(detail.get('data'), dict)
                        or not isinstance(detail['data'].get('offerDetails'), dict)):
                    raise ParseError('solo_detail_response_shape', selector='data.offerDetails')
                original = detail['data']['offerDetails']
                if not plain(original.get('longDesc') or ''):
                    raise ParseError('solo_full_conditions_missing', selector='data.offerDetails.longDesc')
                original = owned_item(original)
                evidence['terms_fallback'] = {'url': detail_url, 'source_language': 'ka',
                                              'data': original, 'offer_sha256': digest(original)}
                evidence['url'] = HOST + '/ka/offers-hub/details/' + str(item['campaignId'])
            from solo_mastercard_rules import CAMPAIGNS, collect as collect_pdf, document_link
            if item['campaignId'] in CAMPAIGNS:
                phase = 'linked_pdf'
                active_request_url = document_link(item)['url']
                attachment = await collect_pdf(client, item)
                evidence['mastercard_pdf'] = attachment
                pdf_reads.append({'native': native, 'url': attachment['url'],
                                  'final_url': attachment['final_url'],
                                  'document_sha256': attachment['document_sha256'],
                                  'pages': len(attachment['pages'])})
            from solo_visa_hotels import CAMPAIGN as HOTEL_CAMPAIGN, URL as HOTEL_URL, collect as collect_hotels
            if item['campaignId'] == HOTEL_CAMPAIGN:
                phase, active_request_url = 'linked_html', HOTEL_URL
                attachment, response_sha = await collect_hotels(client, item)
                evidence['projection_version'] = 4
                evidence['visa_hotels'] = attachment
                html_reads.append({'native': native, 'url': HOTEL_URL, 'response_html_sha256': response_sha,
                                   'owner_sha256': attachment['owner_sha256']})
            from solo_visa_kutaisi import CAMPAIGN as KUTAISI_CAMPAIGN, API_URL as KUTAISI_API, collect as collect_kutaisi
            if item['campaignId'] == KUTAISI_CAMPAIGN:
                phase, active_request_url = 'linked_pdf', KUTAISI_API
                attachment = await collect_kutaisi(client, item)
                evidence['projection_version'] = 4
                evidence['visa_kutaisi'] = attachment
                pdf_reads.append({'native': native, 'url': attachment['url'],
                                  'visa_url': attachment['visa_url'],
                                  'visa_api_url': attachment['visa_api_url'],
                                  'api_sha256': attachment['api_sha256'],
                                  'document_sha256': attachment['document_sha256'],
                                  'pages': len(attachment['pages'])})
            rows.append(make_record(SOURCE, evidence, now))
        except ExcludedOffer as exc:
            excluded[native] = str(exc)
        except Exception as exc:
            append_error(report, exc, phase, native, getattr(exc, 'source_url', active_request_url),
                         page_number, profile)
            if stops_catalog(exc):
                break
    coverage = dict(pages=pages, fallback_reads=fallback_reads, linked_pdf_reads=pdf_reads,
                    linked_html_reads=html_reads,
                    scope='public_SOLO_and_reviewed_card_catalogues_not_personal_entitlement',
                    source_language='en', profiles=profile_coverage, memberships=memberships,
                    expected_total=len(inventory) if all(p['complete'] for p in profile_coverage) else None)
    if inventory:
        reported(report, rows, inventory, excluded, **coverage)
    else:
        report['discovered'] = 0
        report['coverage'] = json.dumps({'listed': 0, 'accepted': 0, 'excluded': {}, **coverage})
    return rows
