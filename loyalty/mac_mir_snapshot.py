"""Reconcile public Mac browser observations with the normal Mir offer model."""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from adapters import mir_detail
from mir_ui import LISTING_REGIONS, public_detail_envelope
from normalized import content_hash, validate_offer


MAX_BYTES = 12_000_000
BASE = 'https://vamprivet.ru'
ROOT = BASE + '/promo/'
MOSCOW = ZoneInfo('Europe/Moscow')
REGION_KEYS = {value['label']:key for key,value in LISTING_REGIONS.items()}
SCOPES = {(region,payment) for region in REGION_KEYS for payment in ('mir','sbp')}


def digest(value):
    encoded = json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timedelta(0):
        raise ValueError('mac_mir_timestamp_requires_utc')
    return parsed


def observed_time(value,started,completed,checked):
    observed = stamp(value)
    if (not started <= observed <= completed <= checked
            or observed.astimezone(MOSCOW).date() != checked.astimezone(MOSCOW).date()):
        raise ValueError('mac_mir_observation_outside_current_day_or_interval')
    return observed


def card_url(value, *, absolute=False):
    if not isinstance(value,str):
        raise ValueError('mac_mir_card_url')
    parts = urlsplit(value)
    if (parts.query or parts.fragment or not re.fullmatch(r'/promo/[a-z0-9_-]+/[a-z0-9_-]+/',parts.path)
            or (absolute and (parts.scheme != 'https' or parts.netloc != 'vamprivet.ru'))
            or (not absolute and (parts.scheme or parts.netloc))):
        raise ValueError('mac_mir_card_url')
    return BASE + parts.path


def native_id(value):
    if not isinstance(value,str) or not value.strip() or len(value)>1000:
        raise ValueError('mac_mir_native_identity')
    return value


def read_catalogs(snapshot,started,completed,checked,errors):
    scopes = snapshot['scopes']
    if not isinstance(scopes,list) or len(scopes)>4:
        raise ValueError('mac_mir_catalog_scopes')
    profiles = {}; memberships = {}; known_ids = {}
    for scope in scopes:
        identity = (scope['region'],scope['payment'])
        if identity not in SCOPES or identity in profiles:
            raise ValueError('mac_mir_duplicate_or_unknown_scope')
        region = REGION_KEYS[scope['region']]
        if scope['source_path'] != LISTING_REGIONS[region]['response_path']:
            raise ValueError('mac_mir_region_path_mismatch')
        observed_time(scope['observed_at'],started,completed,checked)
        total, pages, items = scope['total'],scope['pages'],scope['items']
        if (type(total) is not int or not 0<=total<=10000
                or type(pages) is not int or not 0<=pages<=100
                or not isinstance(items,list) or len(items)>10000
                or not isinstance(scope['title'],str) or len(scope['title'])>2000):
            raise ValueError('mac_mir_catalog_bounds')
        seen = set()
        for item in items:
            url = card_url(item['url'])
            if url in seen:
                raise ValueError('mac_mir_duplicate_catalog_url')
            seen.add(url)
            key = (region,url)
            membership = memberships.setdefault(key,{'payment_types':[], 'page_titles':[]})
            membership['payment_types'].append(scope['payment'])
            membership['page_titles'].append(scope['title'])
            identity_value = item.get('xml_id')
            if identity_value is not None:
                identity_value = native_id(identity_value)
                if key in known_ids and identity_value!=known_ids[key]:
                    raise ValueError('mac_mir_catalog_native_identity_conflict')
                known_ids[key] = identity_value
        coherent = len(items)==total and pages>=1
        if not coherent:
            errors.append({'phase':'catalog','reason':'count_not_reconciled',
                           'region':region,'payment_type':scope['payment'],
                           'expected':total,'observed':len(items)})
        profiles[identity] = {'region_key':region,'region':scope['region'],
                              'payment_type':scope['payment'],'expected':total,'observed':len(items),
                              'pages_visited':pages,'page_title':scope['title'],
                              'source_path':scope['source_path'],'observed_at':scope['observed_at'],
                              'complete':coherent}
    complete = set(profiles)==SCOPES and all(p['complete'] for p in profiles.values())
    if set(profiles)!=SCOPES:
        errors.append({'phase':'catalog','reason':'mac_mir_missing_catalog_scopes'})
    if snapshot['catalog_complete'] is not True:
        errors.append({'phase':'catalog','reason':'mac_mir_capture_catalog_incomplete'})
    return memberships,known_ids,list(profiles.values()),complete


def read_details(snapshot,memberships,known_ids,started,completed,checked,errors):
    from mir_regions import record_semantics
    details = snapshot['details']
    if not isinstance(details,list) or len(details)>40000:
        raise ValueError('mac_mir_detail_bounds')
    catalogs = {key:{} for key in LISTING_REGIONS}
    receipts = {}; seen = set()
    for detail in details:
        region = detail.get('region_key')
        url = card_url(detail['source_url'],absolute=True)
        key = (region,url)
        if key not in memberships or key in seen:
            raise ValueError('mac_mir_duplicate_or_foreign_detail')
        seen.add(key)
        try:
            if detail['ui_region'] != LISTING_REGIONS[region]['label']:
                raise ValueError('mac_mir_detail_region_mismatch')
            timestamp = detail['observed_at']
            observed_time(timestamp,started,completed,checked)
            payload = {'data':detail['data']}
            public = public_detail_envelope(payload)
            if public is None or public!=payload:
                raise ValueError('mac_mir_detail_fields_or_shape')
            obj = payload['data']['content']['promoDetail']['promo']['promoAction']
            identity = native_id(obj['xml_id'])
            canonical = card_url(urljoin(BASE,obj['url']),absolute=True)
            if key in known_ids and known_ids[key]!=identity:
                raise ValueError('mac_mir_detail_identity_mismatch')
            browser_url = detail.get('browser_url')
            if browser_url is not None and card_url(browser_url,absolute=True) not in (url,canonical):
                raise ValueError('mac_mir_browser_url_mismatch')
            if 'canonical_url' in detail and detail['canonical_url']!=canonical:
                raise ValueError('mac_mir_canonical_url_mismatch')
            if canonical!=url and (known_ids.get(key)!=identity or browser_url not in (url,canonical)
                                   or detail.get('canonical_url')!=canonical):
                raise ValueError('mac_mir_alias_receipt_missing')
            rows = mir_detail(payload,canonical,timestamp)
            if len(rows)!=1:
                raise ValueError('mac_mir_detail_record_count')
            record = rows[0]
            member = memberships[key]
            record['details'].update(catalog_profiles=member['payment_types'],
                                     catalog_region='; '.join(member['page_titles']))
            record['content_sha256'] = content_hash(record)
            validate_offer(record)
            prior = catalogs[region].get(identity)
            if prior:
                if record_semantics(prior)!=record_semantics(record):
                    raise ValueError('mac_mir_alias_terms_conflict')
                prior['details']['catalog_profiles'] = list(dict.fromkeys(
                    prior['details']['catalog_profiles']+record['details']['catalog_profiles']))
                prior['details']['catalog_region'] = '; '.join(dict.fromkeys((
                    prior['details']['catalog_region'],record['details']['catalog_region'])))
                prior['observed_at'] = min(prior['observed_at'],timestamp,key=stamp)
                prior['content_sha256'] = content_hash(prior)
            else:
                catalogs[region][identity] = record
        except (ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
            errors.append({'phase':'detail','reason':'mac_mir_detail_invalid',
                           'region':region,'path':urlsplit(url).path,'type':type(exc).__name__})
            continue
        receipts[key] = {'region_key':region,'source_url':url,'canonical_url':canonical,
                         'browser_url':browser_url,'native_id':identity,
                         'payment_types':list(member['payment_types']),
                         'observed_at':timestamp,'detail_sha256':digest(payload)}
    missing = set(memberships)-set(receipts)
    if missing:
        errors.append({'phase':'detail','reason':'mac_mir_missing_regional_details','remaining':len(missing)})
    return {key:list(rows.values()) for key,rows in catalogs.items()},receipts


def read_snapshot(path,checked_at,limit,expected_blob=''):
    path = Path(path)
    if path.stat().st_size>MAX_BYTES:
        raise ValueError('mac_mir_snapshot_size')
    raw = path.read_bytes()
    blob = hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
    if expected_blob and expected_blob!=blob:
        raise ValueError('mac_mir_blob_mismatch')
    data = json.loads(raw)
    fields = {'schema_version','started_at','completed_at','status','catalog_complete','scopes','details','errors'}
    if (set(data)!=fields or type(data['schema_version']) is not int or data['schema_version']!=1
            or data['status'] not in ('complete','partial','failed')
            or type(data['catalog_complete']) is not bool
            or not isinstance(data['errors'],list) or len(data['errors'])>40000):
        raise ValueError('mac_mir_snapshot_schema_or_unfinished')
    started,completed,checked = stamp(data['started_at']),stamp(data['completed_at']),stamp(checked_at)
    observed_time(data['started_at'],started,completed,checked)
    errors = []
    if data['status']!='complete' or data['errors']:
        errors.append({'phase':'mac_capture','reason':'mac_mir_capture_incomplete',
                       'reported_errors':len(data['errors'])})
    members,known_ids,profiles,catalog_complete = read_catalogs(data,started,completed,checked,errors)
    catalogs,receipts = read_details(data,members,known_ids,started,completed,checked,errors)
    # This production merger compares full terms independently observed in
    # each region. Capture timestamps/provenance are attached after that check.
    from mir_regions import merge_regions
    records,merge = merge_regions(list(catalogs.items()))
    errors.extend(merge['errors'])
    if len(records)>limit:
        errors.append({'phase':'regional_union','reason':'detail_limit_reached','limit':limit})
    bindings = {}
    observations_by_identity = {}
    for receipt in receipts.values():
        observations_by_identity.setdefault((receipt['region_key'],receipt['native_id']),[]).append(receipt)
    for record in records[:limit]:
        observations = [receipt for listing in record['details']['catalog_listings']
                        for receipt in observations_by_identity[(listing['region_key'],record['native_id'])]]
        timestamp = min(observations,key=lambda item:stamp(item['observed_at']))['observed_at']
        binding = {'native_id':record['native_id'],'observed_at':timestamp,'receipts':observations}
        record['observed_at'] = timestamp
        record['details']['mac_mir_observation'] = {'blob':blob,**binding}
        record['content_sha256'] = content_hash(record)
        validate_offer(record)
        bindings[record['id']] = binding
    metadata = {'blob':blob,'started_at':data['started_at'],'completed_at':data['completed_at'],
                'complete':catalog_complete and not errors,
                'records':bindings,'records_sha256':digest(bindings)}
    coverage = {'method':'Mac Chrome; independently observed regional details',
                'catalogs':profiles,'unique_discovered':len({url for _,url in members}),
                'regional_details_expected':len(members),'regional_details_validated':len(receipts),
                'record_count':len(records[:limit]),'started_at':data['started_at'],
                'completed_at':data['completed_at'],'blob':blob}
    report = {'discovered':coverage['unique_discovered'],'errors':errors,
              'mac_mir_snapshot':metadata,'coverage':json.dumps(coverage,ensure_ascii=False),
              'region':'; '.join(REGION_KEYS)}
    return records[:limit],report


def observation_time(report,record=None):
    metadata = report['mac_mir_snapshot']
    started,completed,checked = stamp(metadata['started_at']),stamp(metadata['completed_at']),stamp(report['observed_at'])
    value = metadata['completed_at'] if record is None else metadata['records'][record['id']]['observed_at']
    observed_time(value,started,completed,checked)
    return value


def profile_urls(records):
    """Reconcile each regional payment inventory before projecting merged IDs."""
    inventories = {(region, payment): set() for region in LISTING_REGIONS for payment in ('mir', 'sbp')}
    for record in records:
        receipts = record['details']['mac_mir_observation']['receipts']
        listings = record['details']['catalog_listings']
        if len(listings) != len({item['region_key'] for item in listings}):
            raise ValueError('mac_mir_duplicate_regional_membership')
        for listing in listings:
            region = listing['region_key']
            declared = listing['payment_types']
            if (region not in LISTING_REGIONS or listing['region'] != LISTING_REGIONS[region]['label']
                    or listing['detail_checked'] is not True or not isinstance(declared, list)
                    or not declared or len(declared) != len(set(declared))
                    or not set(declared) <= {'mir', 'sbp'}):
                raise ValueError('mac_mir_regional_payment_membership')
            aliases = [receipt for receipt in receipts if receipt['region_key'] == region]
            observed = set()
            for receipt in aliases:
                if 'payment_types' not in receipt and len(aliases) > 1 and len(declared) > 1:
                    raise ValueError('mac_mir_alias_profile_binding_missing')
                payments = receipt.get('payment_types', declared)
                if (not isinstance(payments, list) or not payments
                        or len(payments) != len(set(payments)) or not set(payments) <= {'mir', 'sbp'}):
                    raise ValueError('mac_mir_receipt_payment_profiles')
                observed.update(payments)
                for payment in payments:
                    inventories[region, payment].add(receipt['source_url'])
            if observed != set(declared):
                raise ValueError('mac_mir_receipt_membership_mismatch')
    return inventories


def validate_report(report,records):
    metadata = report['mac_mir_snapshot']
    bindings = metadata['records']
    if (report['source_id']!='mir' or type(metadata['complete']) is not bool
            or not re.fullmatch(r'[0-9a-f]{40}',metadata['blob'])
            or len(bindings)!=len(records)
            or set(bindings)!={record['id'] for record in records}
            or metadata['records_sha256']!=digest(bindings)
            or metadata['complete']!=(not bool(report['errors']))):
        raise ValueError('mac_mir_report_binding')
    observation_time(report)
    for record in records:
        validate_offer(record)
        binding = bindings[record['id']]
        if (binding['native_id']!=record['native_id']
                or record['observed_at']!=observation_time(report,record)
                or record['details']['mac_mir_observation']!={'blob':metadata['blob'],**binding}):
            raise ValueError('mac_mir_record_observation')
        receipts = binding['receipts']
        regions = [receipt['region_key'] for receipt in receipts]
        if (not receipts or len(receipts)!=len({(r['region_key'],r['source_url']) for r in receipts})
                or set(regions)!={item['region_key'] for item in record['details']['catalog_listings']}
                or binding['observed_at']!=min(receipts,key=lambda item:stamp(item['observed_at']))['observed_at']):
            raise ValueError('mac_mir_regional_receipts')
        for receipt in receipts:
            if (receipt['region_key'] not in LISTING_REGIONS or receipt['canonical_url']!=record['source_url']
                    or receipt['native_id']!=record['native_id']
                    or not re.fullmatch(r'[0-9a-f]{64}',receipt['detail_sha256'])):
                raise ValueError('mac_mir_detail_receipt')
            original = card_url(receipt['source_url'],absolute=True)
            if receipt['browser_url'] is not None:
                browser = card_url(receipt['browser_url'],absolute=True)
                if browser not in (original,receipt['canonical_url']):
                    raise ValueError('mac_mir_detail_browser_receipt')
            if original!=receipt['canonical_url'] and receipt['browser_url'] is None:
                raise ValueError('mac_mir_alias_browser_receipt_missing')
            observed_time(receipt['observed_at'],stamp(metadata['started_at']),
                          stamp(metadata['completed_at']),stamp(report['observed_at']))
    return profile_urls(records)
