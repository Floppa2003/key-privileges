"""Reversible KEY holds scoped to an exact checked catalogue or public property."""
from collections import Counter
from datetime import timezone
import json
from key_hotels import (EDITION, SCOPE, SHA, UUID, day, fields, inventory_digest,
                        matches, native_id, offer_availability, owned, require, stable_id, stamp, validate_binding)


def snapshot(report, records, observed_at):
    manifest = report.get('key_hotel_inventory')
    bindings = [(r, owned(r['details'])) for r in records]
    current = [(r,d) for r,d in bindings if d is not None]
    if manifest is None:
        require(not current, 'missing inventory for property rows')
        return None
    if (report['status'] not in ('ok','partial') or any(error.get('reason') not in
            {'remote_unavailable_base_catalog_only','key_hotel_public_offers_partial'} for error in report['errors'])
            or report.get('collection_state','finished') != 'finished'):
        return None
    index = manifest['hotel_index']; offers = manifest['public_offers']
    checked = manifest['completed_at']
    fetched = stamp(manifest['fetched_at'])
    receipts = manifest['succeeded_receipts']
    coherent = (report['observed_at'] == observed_at and stamp(observed_at) <= fetched <= stamp(checked)
        and report['coverage'] == json.dumps({k:v for k,v in manifest.items()
            if k not in ('succeeded_receipts','record_ids_sha256')}, ensure_ascii=False, sort_keys=True, separators=(',',':'))
        and index['complete'] is True and index['hotels'] > 0 and manifest['private_content_collected'] is False
        and matches(manifest['catalog_sha256'], SHA) and matches(manifest['edition'], EDITION) and day(manifest['as_of'])
        and offers['scope'] == SCOPE and offers['as_of_date'] == fetched.astimezone(timezone.utc).date().isoformat()
        and len(receipts) == offers['succeeded'] and all(matches(k,UUID) and matches(v,SHA) for k,v in receipts.items())
        and offers['planned'] == offers['succeeded'] + offers['failed'] + offers['not_attempted']
        and offers['complete'] is (offers['planned'] == offers['succeeded']))
    require(coherent, 'invalid inventory manifest')
    counts = Counter(d['scope'] for _,d in current)
    require(counts == Counter(programme=index['unique_hotel_programmes'], directory=index['hotels_without_programmes'],
              public_offer=offers['active_offer_count']) and counts['programme'] + counts['directory'] >= index['hotels']
        and len(records)-len(current) == manifest['legacy_records'] and len(records) == report['normalized']
        and inventory_digest(r['id'] for r,_ in current) == manifest['record_ids_sha256'], 'inventory not fully accounted')
    for r,d in current:
        require(r['observed_at'] == checked and d['edition'] == manifest['edition'] and d['as_of'] == manifest['as_of']
                and d['catalog_sha256'] == manifest['catalog_sha256'], 'mixed catalogue inventory')
        if d['scope'] == 'public_offer':
            require(d['receipt_sha256'] == receipts.get(d['hotel_id'])
                    and d['scope_day'] == offers['as_of_date'], 'mixed receipt inventory')
    # The receipt scope is frozen at the UTC day used by the source gate.
    checked_day = stamp(checked).astimezone(timezone.utc).date().isoformat()
    offer_properties = set(receipts) if offers['complete'] and checked_day == offers['as_of_date'] else set()
    return {'checked_at':checked, 'checked_day':checked_day, 'record_ids':{r['id'] for r,_ in current},
            'offer_properties':offer_properties}


def hold_reason(row, details, current):
    binding = owned(details)
    if binding is None:
        return None
    validate_binding(binding)
    native = native_id(binding)
    title, benefit, conditions, url, locator, start, end = fields(binding)
    require(row[0] == stable_id(native) and details['_source'] == {'source_id':'key','native_id':native}
            and (row[1],row[2],row[3],row[7],row[8],row[12],row[13],row[16],row[17],row[19]) ==
            ('KEY',binding['hotel_name'],title,benefit,conditions,start or '',end or '',url,url,locator),
            'stored inventory row disagrees with source')
    if binding['scope'] == 'public_offer':
        # Active-only snapshots omit campaigns during their own booking blackouts.
        if (binding['hotel_id'] not in current['offer_properties'] or
                offer_availability(binding,current['checked_day']) != 'within_stated_period'):
            return None
    return None if row[0] in current['record_ids'] else 'not_in_complete_inventory'
