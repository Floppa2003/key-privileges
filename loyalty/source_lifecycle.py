"""Reversible source holds, justified by a complete same-source inventory.

Last successful offer text/time stay intact. Failed reads never retire records.
Only sources with an explicit reviewed reconciliation policy can hold rows.
"""
from __future__ import annotations
import copy
import hashlib
import json
from datetime import date, datetime
from key_hotels import owned as key_hotel_binding

LIMITS = {'backit_public': 2000, 'club_avolta_public': 80}
from expansion_common import SOURCES as EXPANSION_SOURCES, EXCLUSIONS as EXPANSION_EXCLUSIONS
FRESHNESS_DAYS = {'backit_public': 7, 'club_avolta_public': 7, 'mantera_moments': 7,
                  **{sid:7 for sid in EXPANSION_SOURCES}}
HOLD_REASONS = {
    'source_disclosed_temporarily_disabled', 'financial_or_acquisition_ad',
    'dated_promotional_rate_requires_current_confirmation', 'promotional_period_expired',
    'promotional_period_not_started', 'no_positive_tariff',
    'detail_page_replaced_by_catalogue', 'source_conflict_lounge_admission_price',
    'no_concrete_partner_benefit', 'not_in_complete_inventory',
}

HOLD_REASONS.update(EXPANSION_EXCLUSIONS)

def _stamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('lifecycle_timestamp_without_timezone')
    return dt

def _url(sid, url):
    if sid == 'backit_public':
        from backit_source import card_url
        return card_url(url)
    if sid == 'club_avolta_public':
        from avolta_source import reviewed_url
        return reviewed_url(url)
    raise ValueError('unsupported_lifecycle_source')

def attach_inventory(report, urls, excluded, *, source_id=None):
    """Record the observed universe, not just successfully parsed rows."""
    sid = source_id or report.get('source_id')
    if sid not in LIMITS or not 1 <= len(urls) <= LIMITS[sid]:
        raise ValueError('inventory_source_or_bound')
    urls = [_url(sid, u) for u in urls]
    if len(set(urls)) != len(urls):
        raise ValueError('duplicate_inventory_identity')
    by_url = {}
    for item in excluded:
        u = _url(sid, item['url'])
        reason = item['reason']
        if u not in urls or u in by_url or reason not in HOLD_REASONS:
            raise ValueError('invalid_inventory_exclusion')
        by_url[u] = reason
    report['inventory_v1'] = {'source_id': sid, 'urls': sorted(urls), 'excluded': by_url}

def validate_inventories(bundle):
    """Only complete successful reads authorize reconciliation; fail on drift."""
    result = {}
    for report in bundle['sources']:
        if report['source_id']=='mir' and 'mac_mir_snapshot' in report:
            from mac_mir_snapshot import validate_report
            validate_report(report,[record for record in bundle['records'] if record['source_id']=='mir'])
            continue
        if report['source_id'] in EXPANSION_SOURCES:
            from expansion_common import snapshot
            sid=report['source_id']
            current=snapshot(report,[r for r in bundle['records'] if r['source_id']==sid],bundle['observed_at'])
            if current is not None:result[sid]=current
            continue
        if report['source_id'] == 'mantera_moments':
            # Named hotels share one source URL, so use their validated IDs.
            from mantera_lifecycle import snapshot
            records = [r for r in bundle['records'] if r['source_id'] == 'mantera_moments']
            current = snapshot(report, records, bundle['observed_at'])
            if current is not None:
                result['mantera_moments'] = current
            continue
        if report['source_id'] == 'key':
            from key_hotel_lifecycle import snapshot
            current = snapshot(report, [r for r in bundle['records'] if r['source_id']=='key'], bundle['observed_at'])
            if current is not None:
                result['key'] = current
            continue
        snap = report.get('inventory_v1')
        if snap is None:
            continue
        sid = report['source_id']
        check = {}
        attach_inventory(check, snap['urls'],
                         [{'url': u, 'reason': r} for u, r in snap['excluded'].items()],
                         source_id=sid)
        if check['inventory_v1'] != snap:
            raise ValueError('inventory_identity_mismatch')
        if report['status'] not in ('ok', 'no_normalized_records') or report['errors']:
            continue
        if report['observed_at'] != bundle['observed_at']:
            raise ValueError('inventory_observation_mismatch')
        accepted = [r['source_url'] for r in bundle['records'] if r['source_id'] == sid]
        urls, excluded = set(snap['urls']), set(snap['excluded'])
        if (len(accepted) != report['normalized'] or len(set(accepted)) != len(accepted)
                or set(accepted) & excluded or set(accepted) | excluded != urls):
            raise ValueError('inventory_not_fully_accounted')
        result[sid] = snap
    return result

def reconcile_rows(bundle, existing, incoming):
    """Return upserts with reversible metadata; never clear, delete or shift rows."""
    snapshots = validate_inventories(bundle)
    now = _stamp(bundle['observed_at'])
    existing_by_id = {r[0]: r for r in existing[1:] if r and r[0]}
    from neva_mir import CAMPAIGN_ID as neva_mir_id
    from x5_partners import migration_holds
    protected_ids = migration_holds(bundle, existing_by_id, 'x5_partners_public' in snapshots)
    chronological_ids = {record['id'] for record in bundle['records'] if record['source_id'] in ('ural','ural_tiers','mir')}
    gorod_ids = {record['id'] for record in bundle['records'] if record['source_id']=='gorod_public'}
    output, accepted = [], set()
    for row in incoming:
        prev = existing_by_id.get(row[0])
        if row[0] in protected_ids:
            continue
        if prev:
            if row[0] in chronological_ids and _stamp(prev[22]) > _stamp(row[22]):
                continue
            if row[0] == neva_mir_id:
                stored, incoming_time = _stamp(prev[22]), _stamp(row[22])
                if stored > incoming_time or (stored == incoming_time and prev[15] == 'archived'
                                               and row[15] != 'archived'):
                    continue
            d = json.loads(prev[20] or '{}')
            if d.get('public_reward_source') in FRESHNESS_DAYS:
                last = max(_stamp(prev[22]), _stamp(d.get('_lifecycle', {}).get('checked_at', prev[22])))
                if last > (_stamp(row[22]) if row[0] in gorod_ids else now):
                    continue
            if key_hotel_binding(d) is not None:
                last = max(_stamp(prev[22]), _stamp(d.get('_lifecycle', {}).get('checked_at', prev[22])))
                if last > _stamp(row[22]):
                    continue
        output.append(row)
        accepted.add(row[0])
    for original in existing[1:]:
        if not original or not original[0] or original[0] in accepted or original[0] in protected_ids:
            continue
        row = (original[:25] + [''] * 25)[:25]
        d = json.loads(row[20] or '{}')
        sid = 'key' if key_hotel_binding(d) is not None else d.get('public_reward_source')
        if sid not in snapshots:
            continue
        snap = snapshots[sid]
        checked_at = snap['checked_at'] if sid == 'key' or (sid=='gorod_public' and 'checked_at' in snap) else bundle['observed_at']
        if sid in EXPANSION_SOURCES:
            from expansion_common import hold_reason
            reason = hold_reason(row, d, snap)
        elif sid == 'mantera_moments':
            from mantera_lifecycle import hold_reason
            reason = hold_reason(row, d, snap)
        elif sid == 'key':
            from key_hotel_lifecycle import hold_reason
            reason = hold_reason(row, d, snap)
        else:
            u = _url(sid, row[17])
            native = u.rsplit('/', 1)[-1] if sid == 'backit_public' else u.split('/nashi-partnery/', 1)[1]
            if row[0] != hashlib.sha256((sid + '\n' + native).encode()).hexdigest():
                raise ValueError('lifecycle_stored_identity_mismatch')
            if d.get('public_reward_evidence', {}).get('url') != u:
                raise ValueError('lifecycle_stored_url_mismatch')
            reason = snap['excluded'].get(u)
            if u not in snap['urls']:
                reason = 'not_in_complete_inventory'
        last = max(_stamp(row[22]), _stamp(d.get('_lifecycle', {}).get('checked_at', row[22])))
        if last > _stamp(checked_at):
            continue
        if reason is None:
            continue
        d = copy.deepcopy(d)
        d['_lifecycle'] = {'version': 1, 'state': 'withheld', 'source_id': sid,
                           'reason': reason, 'checked_at': checked_at,
                           'run_id': bundle['run_id'], 'last_offer_observed_at': row[22]}
        row[20] = json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        output.append(row)
    return output

def reader_hold(raw, as_of):
    d = raw.get('details', {})
    sid = 'key' if key_hotel_binding(d) is not None else d.get('public_reward_source')
    if sid not in FRESHNESS_DAYS and sid != 'key':
        return None
    state = d.get('_lifecycle')
    if state:
        if (state.get('version') != 1 or state.get('source_id') != sid
                or state.get('state') != 'withheld' or state.get('reason') not in HOLD_REASONS
                or _stamp(state['checked_at']) < _stamp(raw['observed_at'])):
            raise ValueError('invalid_stored_lifecycle_metadata')
        return 'источник отключил или не подтвердил предложение'
    if sid == 'key':
        return None
    observed = _stamp(raw['observed_at']).date()
    age = (date.fromisoformat(as_of) - observed).days
    if age < 0:
        return 'дата наблюдения в будущем'
    if age > FRESHNESS_DAYS[sid]:
        return 'наблюдение старше 7 дней'
    return None

def health_summary(bundle, *, expected_sources=None):
    """All routes are visible; inventory reconciliation remains a separate signal."""
    from collections import Counter
    from pathlib import Path
    from source_diagnostics import category
    from t2_source import is_closed_powerbank_report
    configs={c['id']:c for c in json.loads(Path(__file__).with_name('sources_normalized.json').read_text())}
    report_ids = [r['source_id'] for r in bundle['sources']]
    if len(report_ids) != len(set(report_ids)):
        raise ValueError('duplicate_source_health_report')
    snapshots = validate_inventories(bundle)
    counts=Counter(r['source_id'] for r in bundle['records'])
    health=[]
    for r in bundle['sources']:
        sid=r['source_id'];probe=configs.get(sid,{}).get('mode')=='probe'
        errors=r['errors'];count=r['normalized'];inventory=sid in FRESHNESS_DAYS
        complete=sid in snapshots if inventory else None
        mac_mir = sid=='mir' and 'mac_mir_snapshot' in r
        if mac_mir:complete=r['mac_mir_snapshot']['complete']
        categories=sorted({e.get('category') or category(e.get('reason','unknown')) for e in errors})
        retired = (configs.get(sid, {}).get('mode') == 'retired_campaign'
                   and is_closed_powerbank_report(r))
        if probe:state='not_implemented_in_this_route'
        elif counts[sid]!=count:state='record_count_mismatch'
        elif errors:state='partial' if count else 'failed'
        elif retired:state='publisher_confirmed_campaign_ended'
        elif r['status']=='ok' and count:state='complete_reported_scope'
        elif complete:state='complete_inventory_no_offers'
        else:state='not_established'
        healthy=(not probe and not errors and counts[sid]==count and
                 (complete if inventory else state=='complete_reported_scope'))
        # Optional probes and incomplete inventories are diagnostic, not a veto
        # on usable extracted records. Count mismatches still mean corrupt data.
        blocking=not probe and (counts[sid]!=count or (count==0 and not complete and not retired))
        if mac_mir and not healthy:blocking=True
        if sid=='gorod_public' and 'mac_gorod_snapshot' in r and not healthy:blocking=True
        if sid == 'mir_neva' and errors:
            # Its single archived row says nothing about the current inventory.
            blocking = True
        route_kind = 'ended_campaign' if retired else ('access_probe' if probe else 'collector')
        health.append({'blocking':bool(blocking),'source_id':sid,'healthy':bool(healthy),'status':r['status'],
                       'records':count,'errors':len(errors),'route_kind':route_kind,
                       'extraction_state':state,'inventory_complete':complete,'error_categories':categories})
    if expected_sources is not None:
        if not set(expected_sources)<=set(configs):raise ValueError('unsupported_expected_health_source')
        for sid in sorted(set(expected_sources)-set(report_ids)):
            health.append({'blocking':configs[sid]['mode']!='probe','source_id':sid,'healthy':False,'status':'missing_source_report',
                           'records':0,'errors':1,'route_kind':'access_probe' if configs[sid]['mode']=='probe' else 'collector',
                           'extraction_state':'not_established','inventory_complete':None,
                           'error_categories':['missing_report']})
    return health

def health_passes(execution, health):
    problems = set(execution.get('missing_sources', [])) | set(execution.get('unfinished_sources', [])) | set(execution.get('worker_exceptions', []))
    probes = {r['source_id'] for r in health if r['route_kind'] == 'access_probe'}
    # Preserve the raw execution status. Only known optional probe problems can
    # be nonblocking; corrupt counts, unknown states and real workers cannot.
    execution_ok = execution['healthy'] or (
        execution.get('integrity_valid', False) and bool(problems) and problems <= probes)
    return bool(execution_ok) and not any(r['blocking'] for r in health)


if __name__ == '__main__':
    import argparse
    from pathlib import Path
    p = argparse.ArgumentParser()
    p.add_argument('--input', default='loyalty-output/normalized.json')
    p.add_argument('--sources', default='', help='Same registered source selection as the collector')
    args = p.parse_args()
    from source_selection import select_sources
    configs = json.loads(Path(__file__).with_name('sources_normalized.json').read_text())
    selected = select_sources(configs, args.sources)
    expected = [c['id'] for c in selected]
    bundle = json.loads(Path(args.input).read_text())
    health = health_summary(bundle, expected_sources=expected)
    from collection_runtime import execution_health
    execution = execution_health(bundle, [c['id'] for c in selected])
    print(json.dumps({'collection_execution': execution, 'source_health': health}, ensure_ascii=False))
    import os
    if os.getenv('GITHUB_STEP_SUMMARY'):
        lines=['## Collection execution and all registered source routes', '',
               f"Execution complete: {execution['healthy']}; state: {execution['state']}; reports: {execution['reported_sources']}/{execution['expected_sources']}.", '', '| Source | Route | Healthy | Blocking | Records | Errors | Extraction |', '|---|---|---|---|---:|---:|---|']
        lines.extend(f"| {r['source_id']} | {r['route_kind']} | {r['healthy']} | {r['blocking']} | {r['records']} | {r['errors']} | {r['extraction_state']} |" for r in health)
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as f:
            f.write('\n'.join(lines)+'\n')
    raise SystemExit(0 if health_passes(execution, health) else 1)
