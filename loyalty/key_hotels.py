"""Literal hotel, programme and public campaign records from the KEY v2 snapshot."""
from collections import Counter
from datetime import date, datetime, timezone
import hashlib
import json
import re

BASE = 'https://traveltg-bot.netlify.app'
CATALOG = BASE + '/assets/collection/catalog.json'
ENDPOINT = BASE + '/.netlify/functions/hotel-collection-offers'
HOTEL = BASE + '/partners?hotel='
OFFER = BASE + '/partners?offer='
SCOPE = 'public-property'
RECORD_LIMIT = 25_000
PARSER_ROW_LIMIT = 30_000
NAMESPACES = {'programme': 'hotel-program:v2:', 'directory': 'hotel-directory:v2:',
              'public_offer': 'hotel-public-offer:v2:'}
KINDS = {'programme': 'partner_offer', 'directory': 'source_observation', 'public_offer': 'campaign'}
UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
NATIVE_URL = rf'{re.escape(BASE)}/partners\?(?:hotel|offer)={UUID}'
NATIVE_LOCATOR = rf'(?:hotels/{UUID}(?:/programs/[\s\S]+)?|public-property:{UUID}/offers/{UUID})'
REF = rf'(?:{UUID}/)?[0-9a-f]{{16}}'
PLACE = r'[a-z0-9][a-z0-9-]*'
EDITION = r'[0-9a-f]{24}'
SHA = r'[0-9a-f]{64}'


def require(condition, reason):
    if not condition:
        raise ValueError('KEY hotel ' + reason)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def literal(value):
    return isinstance(value, str) and bool(value.strip())


def stamp(value):
    result = datetime.fromisoformat(value)
    require(result.tzinfo is not None, 'timestamp needs timezone')
    return result


def day(value):
    return matches(value, r'\d{4}-\d{2}-\d{2}') and date.fromisoformat(value).isoformat() == value


def interval(value, *, open_start=False, open_end=False):
    require(isinstance(value, list) and len(value) == 2, 'invalid range')
    start, end = value
    require((day(start) or open_start and start in ('', None)) and
            (day(end) or open_end and end in ('', None)) and
            (not start or not end or start <= end), 'invalid range')


def offer_availability(offer, as_of):
    start, end = offer['book']
    if end < as_of or (offer['stay'][1] and offer['stay'][1] < as_of):
        return 'expired'
    if start and start > as_of:
        return 'not_started'
    if any(a <= as_of <= b for a,b in offer['bookBlackouts']):
        return 'booking_blackout'
    return 'within_stated_period'


def validate_dates(offer):
    interval(offer['book'], open_start=True)
    interval(offer['stay'], open_start=True, open_end=True)
    for key in ('bookBlackouts', 'stayBlackouts'):
        require(isinstance(offer.get(key), list), 'absent blackout list')
        for span in offer[key]:
            interval(span)


def native_id(binding):
    scope = binding['scope']
    if scope == 'public_offer':
        return NAMESPACES[scope] + binding['offer_id']
    if scope == 'directory':
        return NAMESPACES[scope] + binding['hotel_id']
    return NAMESPACES[scope] + binding['hotel_id'] + ':' + binding['programme']


def stable_id(native):
    return hashlib.sha256(('key\n' + native).encode()).hexdigest()


def reserved(native):
    return isinstance(native, str) and native.startswith(tuple(NAMESPACES.values()))


def fields(binding):
    scope = binding['scope']
    hotel = binding['hotel_name']
    clauses = '\n'.join(binding['clauses'])
    if scope == 'public_offer':
        url = OFFER + binding['offer_id']
        return (binding['offer_title'], binding['offer_title'], clauses, url,
                'public-property:' + binding['hotel_id'] + '/offers/' + binding['offer_id'],
                binding['book'][0] or None, binding['book'][1])
    url = HOTEL + binding['hotel_id']
    locator = 'hotels/' + binding['hotel_id']
    if scope == 'programme':
        return (hotel + ' — ' + binding['programme'], clauses, '', url,
                locator + '/programs/' + binding['programme'], None, None)
    return (hotel, '', '', url, locator, None, None)


def owned(details):
    source = details.get('_source')
    if not isinstance(source, dict):
        source = {}
    if 'key_hotel' not in details and not (source.get('source_id') == 'key' and reserved(source.get('native_id'))):
        return None
    binding = details.get('key_hotel')
    require(isinstance(binding, dict) and source.get('source_id') == 'key'
            and binding.get('scope') in KINDS, 'invalid stored source binding')
    return binding


def validate_binding(d):
    scope = d['scope']
    require(d.get('version') == 2 and matches(d.get('hotel_id'), UUID)
            and literal(d.get('hotel_name')) and matches(d.get('city_key'), PLACE)
            and literal(d.get('city')) and literal(d.get('city_en'))
            and all(isinstance(d.get(k), str) for k in ('brand', 'group'))
            and matches(d.get('edition'), EDITION) and day(d.get('as_of'))
            and matches(d.get('catalog_sha256'), SHA), 'invalid property metadata')
    require(isinstance(d.get('clauses'), list) and all(map(literal, d['clauses'])), 'invalid clause list')
    if scope == 'programme':
        ref = d.get('benefits_ref')
        require(literal(d.get('programme')) and (ref is None or matches(ref, REF)) and
                (not ref or '/' not in ref or ref.startswith(d['hotel_id']+'/'))
                and (not d['clauses'] or ref) and d.get('terms_status') ==
                ('published' if d['clauses'] else 'unknown'), 'invalid programme evidence')
    elif scope == 'public_offer':
        require(matches(d.get('offer_id'), UUID) and literal(d.get('offer_title')) and
                d.get('receipt_scope') == SCOPE and matches(d.get('receipt_sha256'), SHA) and
                day(d.get('scope_day')) and not {'programme', 'benefits_ref'} & d.keys() and
                d.get('terms_status') == ('published' if d['clauses'] else 'unknown'), 'invalid public offer evidence')
        validate_dates(d)
        require(offer_availability(d, d['scope_day']) == 'within_stated_period', 'offer was outside its observed booking period')
    else:
        require(not d['clauses'] and not {'programme', 'benefits_ref', 'offer_id'} & d.keys() and
                d.get('terms_status') == 'no_programmes', 'invalid directory evidence')
    require(d.get('evidence_url') == (ENDPOINT if scope == 'public_offer' else CATALOG), 'invalid evidence URL')


def check_record(r, *, stored=False):
    d = owned(r['details'])
    actual_locator = (r.get('original', {}).get('fields', {}).get('Локатор', {}).get('value')
                      if stored else r.get('locator'))
    if d is None:
        key_source = r.get('source_id') == 'key' or r.get('program') == 'KEY'
        native_url = any(matches(r.get(k), NATIVE_URL) for k in ('source_url','benefit_url'))
        native_locator = key_source and matches(actual_locator, NATIVE_LOCATOR)
        require(not (native_url or native_locator or (key_source and reserved(r.get('native_id')))), 'missing binding')
        return
    validate_binding(d)
    scope = d['scope']
    native = native_id(d)
    title, benefit, conditions, url, locator, start, end = fields(d)
    raw_fields = ('partner','kind','benefit','conditions','activation') if stored else (
        'partner_name','record_kind','benefit_text','conditions_text','redemption_text')
    require(r['source_id'] == 'key' and r['id'] == stable_id(native)
            and r['details']['_source'] == {'source_id':'key','native_id':native}
            and (stored or r['native_id'] == native)
            and (r['program'], r['title'], r['source_url'], r['benefit_url'], r['link_kind'],
                 r['source_status'], r['valid_from'], r['valid_until']) ==
                ('KEY', title, url, url, 'detail_page', 'published', start, end)
            and tuple(r[k] for k in raw_fields) == (d['hotel_name'], KINDS[scope], benefit, conditions, ''),
            'row disagrees with literal source binding')
    if stored:
        require(actual_locator == locator and r['codes'] == []
                and r['rates'] == [] and r['origin'] == 'parser_offers', 'invalid stored row evidence')
    else:
        require(actual_locator == locator and r['promo_codes'] == [] and r['rates'] == []
                and r['tables'] == [] and r['benefit_types'] == [], 'invalid normalized row evidence')


def _index(collection):
    cities, destinations = collection['cities'], collection['destinations']
    places = {}
    for place in cities + destinations:
        key = place['key']
        require(matches(key, PLACE) and key not in places and literal(place['name']) and literal(place['en']),
                'invalid or duplicate location')
        places[key] = place
    benefits = collection['benefits']
    for ref, clauses in benefits.items():
        require(matches(ref, REF) and isinstance(clauses, list) and all(map(literal, clauses)), 'invalid benefit entry')
    hotels, programmes = {}, {}
    stats = Counter()
    for hotel in collection['hotels']:
        hid = hotel['id']
        require(matches(hid, UUID) and hid not in hotels and hotel['city'] in places
                and literal(hotel['name']) and isinstance(hotel['programs'], list)
                and all(isinstance(hotel[k], str) for k in ('brand', 'group')), 'invalid or duplicate hotel')
        hotels[hid] = hotel
        pairs = programmes[hid] = {}
        if not hotel['programs']:
            stats['hotels_without_programmes'] += 1
        for programme in hotel['programs']:
            name, ref = programme['name'], programme.get('benefits')
            require(literal(name) and set(programme) <= {'name','benefits'} and
                    ('benefits' not in programme or (ref in benefits and
                     ('/' not in ref or ref.startswith(hid+'/')))), 'invalid programme reference')
            require(name not in pairs or pairs[name] == ref, 'conflicting exact hotel/programme pair')
            stats['programme_links_with_terms' if ref and benefits[ref] else 'programme_links_without_terms'] += 1
            stats['duplicate_programme_links'] += int(name in pairs)
            stats['programme_links'] += 1
            pairs[name] = ref
    expected = {key: stats[key] for key in ('hotels_without_programmes', 'programme_links',
        'programme_links_with_terms','programme_links_without_terms','duplicate_programme_links')}
    expected.update(complete=True, cities=len(cities), destinations=len(destinations), hotels=len(hotels),
                    unique_hotel_programmes=sum(map(len, programmes.values())))
    require(cities and hotels and collection['coverage']['hotel_index'] == expected, 'incomplete hotel index')
    return places, hotels, programmes


def _receipts(collection, hotels):
    coverage = collection['coverage']['public_offers']
    scope_day = coverage['as_of_date']
    provenance = collection['provenance']
    require(coverage['scope'] == SCOPE and day(scope_day) and
            stamp(provenance['fetched_at']).astimezone(timezone.utc).date().isoformat() == scope_day and
            0 <= coverage['receipt_bytes_charged'] <= coverage['receipt_budget_bytes'] <= 20_000_000,
            'invalid public offer scope')
    planned = set()
    for hid, spans in collection['offerWindows'].items():
        require(hid in hotels and isinstance(spans, list) and spans, 'invalid property offer windows')
        for span in spans:
            interval(span)
            if span[0] <= scope_day <= span[1]:
                planned.add(hid)
    succeeded = coverage['succeeded_ids']
    failed = [p['id'] for p in coverage['failed_properties']]
    skipped = [p['id'] for p in coverage['not_attempted_properties']]
    all_ids = succeeded + failed + skipped
    require(set(all_ids) == planned and len(all_ids) == len(planned) == coverage['planned'] and
            [len(succeeded),len(failed),len(skipped)] == [coverage[k] for k in ('succeeded','failed','not_attempted')]
            and coverage['complete'] is (not failed and not skipped), 'unaccounted property receipts')
    receipts = provenance['public_offer_receipt_sha256']
    require(set(receipts) == set(succeeded) and all(matches(v, SHA) for v in receipts.values()), 'unproved property receipts')
    offers = collection['public_offers']
    require(isinstance(offers, list) and len(offers) == coverage['active_offer_count'], 'incomplete active offer array')
    seen = set()
    for offer in offers:
        require(offer['hotel'] in receipts and matches(offer['id'], UUID) and offer['id'] not in seen,
                'foreign or duplicate public offer')
        seen.add(offer['id'])
    return receipts


def hotel_catalog(data, observed_at):
    from normalized import make_offer
    collection = data['hotel_collection']
    require(data['schema_version'] == collection['version'] == 2 and matches(collection['edition'], EDITION)
            and day(collection['asOf']) and collection['coverage']['private_content_collected'] is False,
            'invalid version or source boundary')
    expected_urls = dict(hotel_collection=CATALOG, hotel_detail_prefix=HOTEL,
                         hotel_offer_endpoint=ENDPOINT, hotel_offer_detail_prefix=OFFER)
    require(all(data['source_urls'].get(k) == v for k,v in expected_urls.items()), 'invalid source URLs')
    provenance = collection['provenance']
    require(provenance['fetched_at'] == data['fetched_at'] and matches(provenance['catalog_sha256'], SHA), 'invalid catalogue provenance')
    places, hotels, programmes = _index(collection)
    receipts = _receipts(collection, hotels)
    count = sum(max(1, len(pairs)) for pairs in programmes.values()) + len(collection['public_offers'])
    require(count <= RECORD_LIMIT, 'record bound exceeded')
    results = []

    def emit(hid, scope, clauses, **specific):
        hotel = hotels[hid]; place = places[hotel['city']]
        binding = dict(version=2, scope=scope, hotel_id=hid, hotel_name=hotel['name'], city_key=hotel['city'],
            city=place['name'], city_en=place['en'], brand=hotel['brand'], group=hotel['group'],
            website=hotel.get('website'), edition=collection['edition'], as_of=collection['asOf'],
            catalog_sha256=provenance['catalog_sha256'], evidence_url=ENDPOINT if scope=='public_offer' else CATALOG,
            clauses=clauses, terms_status='no_programmes' if scope=='directory' else 'published' if clauses else 'unknown',
            **specific)
        native = native_id(binding)
        title, benefit, conditions, url, locator, start, end = fields(binding)
        warnings = ['KEY_published_catalog_not_hotel_booking_eligibility_confirmation']
        if binding['terms_status'] != 'published':
            warnings.append('KEY_hotel_' + binding['terms_status'])
        results.append(make_offer('key', native, 'KEY', hotel['name'], benefit, url, observed_at,
            title=title, conditions=conditions, category='Отели', locator=locator, valid_from=start, valid_until=end,
            record_kind=KINDS[scope], warnings=warnings,
            details={'_source': {'source_id':'key','native_id':native}, 'key_hotel':binding}))

    for hid,pairs in programmes.items():
        if not pairs:
            emit(hid, 'directory', [], network_only=hotels[hid].get('networkOnly'))
        for programme,ref in pairs.items():
            emit(hid, 'programme', collection['benefits'][ref] if ref else [], programme=programme, benefits_ref=ref)
    for o in collection['public_offers']:
        require(not set(o) - {'id','hotel','title','terms','book','stay','bookBlackouts','stayBlackouts','campaign','photo'},
                'unexpected public offer fields')
        emit(o['hotel'], 'public_offer', o['terms'], offer_id=o['id'], offer_title=o['title'],
            receipt_scope=SCOPE, receipt_sha256=receipts[o['hotel']], scope_day=collection['coverage']['public_offers']['as_of_date'],
            **{key: o[key] for key in ('book','stay','bookBlackouts','stayBlackouts','campaign','photo') if key in o})
    return results


def report_snapshot(data, records, report):
    collection = data['hotel_collection']
    coverage = collection['coverage']
    offers = coverage['public_offers']
    provenance = collection['provenance']
    completed_at = data['completed_at']
    require(stamp(report['observed_at']) <= stamp(provenance['fetched_at']) <= stamp(completed_at), 'observation timestamp mismatch')
    static_count = coverage['hotel_index']['unique_hotel_programmes'] + coverage['hotel_index']['hotels_without_programmes']
    legacy_count = len(data['partners']) + len(set(data['special_offers']['ru']))
    require(len(records) == static_count + offers['active_offer_count'] + legacy_count, 'source row counts disagree')
    summary = {
        'hotel_index': coverage['hotel_index'],
        'public_offers': {k:v for k,v in offers.items() if not isinstance(v, list)},
        'private_content_collected': False, 'edition': collection['edition'], 'as_of': collection['asOf'],
        'fetched_at': provenance['fetched_at'], 'completed_at': completed_at,
        'catalog_sha256': provenance['catalog_sha256'], 'legacy_records': legacy_count,
        'legacy_overrides_available': data['remote_ok'],
        'partial_causes': dict(Counter(x['cause'] for x in offers['failed_properties'] + offers['not_attempted_properties'])),
    }
    identifiers = sorted(r['id'] for r in records if 'key_hotel' in r['details'])
    report['key_hotel_inventory'] = {**summary, 'succeeded_receipts': provenance['public_offer_receipt_sha256'],
                                    'record_ids_sha256': inventory_digest(identifiers)}
    report['coverage'] = json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(',',':'))
    if not offers['complete']:
        report['errors'].append({'phase':'key_hotel_public_offers','reason':'key_hotel_public_offers_partial'})
    if not data['remote_ok']:
        report['errors'].append({'phase':'remote_overrides','reason':'remote_unavailable_base_catalog_only'})


def inventory_digest(ids):
    return hashlib.sha256('\n'.join(sorted(ids)).encode()).hexdigest()


def observation_time(report,record=None):
    if report['source_id'] == 'key' and 'key_hotel_inventory' in report:
        return report['key_hotel_inventory']['completed_at']
    if report['source_id'] in ('ural','ural_tiers') and 'mac_ural_observation' in report:
        from mac_ural_snapshot import validate_time
        return validate_time(report['mac_ural_observation']['observed_at'], report['observed_at'])
    if report['source_id']=='mir' and 'mac_mir_snapshot' in report:
        from mac_mir_snapshot import observation_time as mir_observation
        return mir_observation(report,record)
    if report['source_id']=='gorod_public' and 'mac_gorod_snapshot' in report:
        from mac_gorod_snapshot import observation_time as gorod_observation
        return gorod_observation(report,record)
    return report['observed_at']


def display(raw, binding):
    hotel = binding['hotel_name']; scope = binding['scope']; city = binding['city']
    if binding['city_en'] != city:
        city += f" ({binding['city_en']})"
    terms = [f'Город: {city}', 'Бренд: ' + (binding['brand'] or 'не указан')]
    period = ''
    status = 'Срок не указан'
    headline = raw['benefit']
    if scope == 'programme':
        terms.append('Отельная программа: ' + binding['programme'])
        role = 'Отельная программа'
        if binding['terms_status'] == 'unknown':
            headline = status = 'Условия программы не опубликованы'
    elif scope == 'directory':
        role = 'Отель в каталоге'
        headline = status = 'Программы не указаны в каталоге KEY'
    else:
        role = 'Публичная акция отеля'
        status = 'В пределах срока бронирования'
        period = _period(binding['book'])
        terms.extend(('Бронирование: ' + period, 'Проживание: ' + _period(binding['stay'])))
        for field,label in (('bookBlackouts','Исключения для бронирования'),('stayBlackouts','Исключения для проживания')):
            if binding[field]:
                terms.append(label + ': ' + ', '.join(map(_period, binding[field])))
        terms.append(raw['conditions'] or 'Дополнительные условия акции не опубликованы')
    if binding['group'] and binding['group'] != binding['brand']:
        terms.insert(3 if scope=='programme' else 2, 'Группа: ' + binding['group'])
    comment = raw['original']['fields'].get('Ручной комментарий', {}).get('value', '')
    return [hotel, 'KEY', headline, '', '', '\n'.join(terms), period, raw['category'] or '', raw['observed_at'],
            raw['source_url'], '' if comment is None else str(comment), role, status,
            raw['id'], raw['origin'], str(raw['source_row']), raw['title'], '']


def _period(bounds):
    start,end = bounds
    if start and end:
        return f'{start} — {end}'
    if start:
        return 'с ' + start
    if end:
        return 'до ' + end
    return 'не указано'
