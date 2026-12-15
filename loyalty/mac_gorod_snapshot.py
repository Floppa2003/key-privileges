"""Replay anonymous Mac Gorod observations through the existing collector.

Only public catalogue fields and owned Next.js stores cross the Mac boundary.
The original response digest and the scoped payload digest remain distinct.
Import never reads a URL, and publication validation needs no browser SDK.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

SOURCE = 'gorod_public'
HOST = 'https://gorodtroika.ru'
ROOT = HOST+'/bonus-plus/coupons'
MAX_BYTES = 12_000_000
MOSCOW = ZoneInfo('Europe/Moscow')
FIELDS = {'schema_version','source_url','started_at','completed_at','status','responses','errors'}
RECEIPT_FIELDS = {'kind','url','observed_at','http_status','response_sha256','data'}


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,
                                    separators=(',',':'),allow_nan=False).encode()).hexdigest()


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset()!=timedelta(0):
        raise ValueError('mac_gorod_timestamp_requires_utc')
    return parsed


def observed_time(value,started,completed,checked):
    observed = stamp(value)
    if (not started<=observed<=completed<=checked
            or observed.astimezone(MOSCOW).date()!=checked.astimezone(MOSCOW).date()):
        raise ValueError('mac_gorod_observation_outside_current_day_or_interval')
    return observed


def request_key(kind,url):
    """Normalize query order without broadening the collector's public routes."""
    if not isinstance(url,str) or len(url)>2500:
        raise ValueError('mac_gorod_request_url')
    parts = urlsplit(url)
    if (parts.scheme!='https' or parts.netloc!='gorodtroika.ru' or parts.fragment
            or re.search(r'[\x00-\x20\x7f]',url)):
        raise ValueError('mac_gorod_request_url')
    pairs = parse_qsl(parts.query,keep_blank_values=True,strict_parsing=True)
    query = dict(pairs)
    if len(query)!=len(pairs):
        raise ValueError('mac_gorod_duplicate_query')
    if kind=='json':
        if parts.path=='/api/system/regions':
            valid = query=={'region_id':'1'}
        elif parts.path in ('/api/bonus_plus/partners','/api/bonus_plus/coupons/partners'):
            partner = parts.path.endswith('/bonus_plus/partners')
            required = {'limit','region_id','spend_bonuses'} if partner else {'limit','region_id'}
            optional = {'element_id','search_id'} if partner else {'element_id'}
            valid = (required<=set(query)<=required|optional
                     and query.get('limit')==('30' if partner else '10')
                     and re.fullmatch(r'[1-9][0-9]*',query.get('region_id',''))
                     and (not partner or query.get('spend_bonuses')=='0')
                     and ('element_id' not in query or re.fullmatch(r'[1-9][0-9]*',query['element_id']))
                     and ('search_id' not in query or ('element_id' in query
                          and 0<len(query['search_id'])<=1000
                          and not re.search(r'[\x00-\x20\x7f]',query['search_id']))))
        else:
            valid = False
    else:
        pattern = {'partner':r'/partners/[1-9][0-9]*',
                   'coupon':r'/bonus-plus/coupons/[1-9][0-9]*'}.get(kind)
        valid = pattern and not query and re.fullmatch(pattern,parts.path)
    if not valid:
        raise ValueError('mac_gorod_request_scope')
    return kind,parts.path,tuple(sorted(pairs))


def obj(value,allowed,required=()):
    if not isinstance(value,dict) or not set(required)<=set(value)<=set(allowed):
        raise ValueError('mac_gorod_public_payload_fields')
    return value


def items(value):
    if not isinstance(value,list) or len(value)>2500:
        raise ValueError('mac_gorod_public_payload_list')
    return value


def native_items(value):
    for row in items(value):
        obj(row,{'id','name'},{'id','name'})
        if type(row['id']) is not int or not 0<row['id']<10**15 or not isinstance(row['name'],str) or not row['name'].strip():
            raise ValueError('mac_gorod_native_identity')


def scalar_fields(value,containers=()):
    for key,field in value.items():
        if key not in containers and (isinstance(field,(dict,list))
                or isinstance(field,str) and len(field)>400_000):
            raise ValueError('mac_gorod_nested_private_state')


def optional_object(value,allowed):
    if value is not None:
        obj(value,allowed)
        scalar_fields(value)


def coupon_list(value):
    obj(value,{'elements','hasMore','total'},{'elements','hasMore'})
    native_items(value['elements'])
    if (len({item['id'] for item in value['elements']})!=len(value['elements'])
            or type(value['hasMore']) is not bool or ('total' in value
            and (type(value['total']) is not int or value['total']<len(value['elements'])
                 or not value['hasMore'] and value['total']!=len(value['elements'])))):
        raise ValueError('mac_gorod_coupon_inventory_shape')


def public_payload(kind,url,data):
    """Reject unrelated state recursively instead of silently publishing it."""
    path = urlsplit(url).path
    if kind=='json':
        if path=='/api/system/regions':
            obj(data,{'elements'},{'elements'})
            native_items(data['elements'])
        else:
            group = path.endswith('/coupons/partners')
            obj(data,{'elements','hasMore'} if group else {'elements','hasMore','searchId'},
                {'elements','hasMore'})
            if type(data['hasMore']) is not bool:
                raise ValueError('mac_gorod_catalogue_page_shape')
            if group:
                for row in items(data['elements']):
                    obj(row,{'id','coupons'},{'coupons'})
                    if 'id' in row and (type(row['id']) is not int or row['id']<=0):
                        raise ValueError('mac_gorod_coupon_group_identity')
                    coupon_list(row['coupons'])
            else:
                native_items(data['elements'])
                if data.get('searchId') is not None and (not isinstance(data['searchId'],str)
                        or len(data['searchId'])>1000):
                    raise ValueError('mac_gorod_search_cursor')
        return
    if kind=='coupon':
        obj(data,{'couponData'},{'couponData'})
        coupon = obj(data['couponData'],{'id','name','available','price','terms','endAt','couponEndAt',
                    'countdown','howToAsList','cashback','message','address','partner'},
                    {'id','name','available','price','partner'})
        scalar_fields(coupon,{'price','howToAsList','cashback','message','address','partner'})
        optional_object(coupon['partner'],{'id','name','subtitle','available'})
        obj(coupon['price'],{'new','old','currencies'},{'new','currencies'})
        scalar_fields(coupon['price'],{'currencies'})
        if not isinstance(coupon['price']['currencies'],list) or any(not isinstance(v,str) for v in coupon['price']['currencies']):
            raise ValueError('mac_gorod_coupon_currencies')
        for field,allowed in (('cashback',{'text','currency'}),('message',{'title','body'}),('address',{'details'})):
            optional_object(coupon.get(field),allowed)
        if coupon.get('howToAsList') is not None and any(not isinstance(v,str) for v in items(coupon['howToAsList'])):
            raise ValueError('mac_gorod_coupon_activation')
        return
    obj(data,{'partnerData','partnerBonusesEarn','partnerBonusesSpend','partnerCouponsData'},
        {'partnerData'})
    partner = obj(data['partnerData'],{'id','name','categoriesAsText','specialConditions','howTo',
                  'presenceType','bubbles','rulesFile'},{'id','name'})
    scalar_fields(partner,{'howTo','bubbles','rulesFile','presenceType'})
    presence = partner.get('presenceType')
    if presence is not None and (not isinstance(presence,list) or len(presence)>16
            or any(not isinstance(value,str) or not 1<=len(value)<=100 for value in presence)):
        raise ValueError('mac_gorod_partner_presence_type')
    if partner.get('howTo') is not None:
        obj(partner['howTo'],{'items'})
        for row in items(partner['howTo'].get('items',[])):
            optional_object(row,{'name'})
    for row in items(partner.get('bubbles') or []):
        optional_object(row,{'type','label'})
    optional_object(partner.get('rulesFile'),{'url'})
    earn = data.get('partnerBonusesEarn')
    if earn is not None:
        obj(earn,{'hold','rulesFile','bonusValueType','bonusByLevel','bonusConditions'})
        scalar_fields(earn,{'hold','rulesFile','bonusByLevel','bonusConditions'})
        optional_object(earn.get('hold'),{'description'})
        optional_object(earn.get('rulesFile'),{'url'})
        for row in items(earn.get('bonusConditions') or []):
            optional_object(row,{'id','name'})
        for row in items(earn.get('bonusByLevel') or []):
            obj(row,{'level','percent','amount','conditions'},{'level'})
            scalar_fields(row,{'level','conditions'})
            optional_object(row['level'],{'id','number','name'})
            if row.get('conditions') is not None:
                if not isinstance(row['conditions'],dict) or len(row['conditions'])>100:
                    raise ValueError('mac_gorod_customer_conditions')
                for key,value in row['conditions'].items():
                    if not re.fullmatch(r'[1-9][0-9]{0,14}',key):
                        raise ValueError('mac_gorod_customer_condition_id')
                    optional_object(value,{'percent','amount'})
    optional_object(data.get('partnerBonusesSpend'),{'title','body','description','footnote'})
    if data.get('partnerCouponsData') is not None:
        coupon_list(data['partnerCouponsData'])


class ReplayClient:
    def __init__(self,responses):
        self.responses = {request_key(r['kind'],r['url']):r for r in responses}
        if len(self.responses)!=len(responses):
            raise ValueError('mac_gorod_duplicate_response')
        self.used = set()

    def take(self,kind,url):
        key = request_key(kind,url)
        if key in self.used:
            raise ValueError('mac_gorod_repeated_request')
        self.used.add(key)
        if key not in self.responses:
            raise RuntimeError('mac_gorod_missing_response')
        return deepcopy(self.responses[key]['data'])

    async def json(self,url):
        return self.take('json',url)

    async def read(self,url):
        kind = 'partner' if urlsplit(url).path.startswith('/partners/') else 'coupon'
        store = 'partnerViewStore' if kind=='partner' else 'couponViewStore'
        state = {'props':{'pageProps':{'initialStoreState':{store:self.take(kind,url)}}}}
        # This wrapper is for the existing parser only, never page evidence.
        body = json.dumps(state,ensure_ascii=False).replace('<','\\u003c')
        return '<script id="__NEXT_DATA__" type="application/json">'+body+'</script>'


def accounted_exclusion(receipt,client,inventory):
    """An optional extra read of an already excluded coupon is not a foreign ID."""
    from expansion_common import exclusion

    if receipt['kind']!='coupon' or not inventory:
        return False
    native = 'coupon:'+urlsplit(receipt['url']).path.rsplit('/',1)[1]
    reason = inventory['excluded'].get(native)
    card = receipt['data']['couponData']
    if (reason not in ('financial_or_acquisition_ad','gambling_or_lottery')
            or native!='coupon:'+str(card['id']) or exclusion(card['name'])!=reason):
        return False
    owners = set()
    for key in client.used & set(client.responses):
        source = client.responses[key]
        if source['kind']=='json' and urlsplit(source['url']).path=='/api/bonus_plus/coupons/partners':
            owners.update(group['id'] for group in source['data']['elements'] if group.get('id') is not None
                          and any(c['id']==card['id'] for c in group['coupons']['elements']))
        elif source['kind']=='partner':
            store = source['data']
            if any(c['id']==card['id'] for c in (store.get('partnerCouponsData') or {}).get('elements',[])):
                owners.add(store['partnerData']['id'])
    return owners=={card['partner']['id']}


async def read_snapshot(path,checked_at,limit,expected_blob=''):
    from gorod_source import collect
    from normalized import content_hash,validate_offer
    from public_reward_projection import make_record
    from source_diagnostics import category,error_record

    path = Path(path)
    if path.stat().st_size>MAX_BYTES:
        raise ValueError('mac_gorod_snapshot_size')
    raw = path.read_bytes()
    blob = hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()
    if expected_blob and expected_blob!=blob:
        raise ValueError('mac_gorod_blob_mismatch')
    data = json.loads(raw)
    if (not isinstance(data,dict) or set(data)!=FIELDS or type(data['schema_version']) is not int
            or data['schema_version']!=1 or data['source_url']!=ROOT
            or data['status'] not in ('complete','partial','failed')
            or not isinstance(data['responses'],list) or len(data['responses'])>10000
            or not isinstance(data['errors'],list) or len(data['errors'])>2500
            or type(limit) is not int or not 1<=limit<=500):
        raise ValueError('mac_gorod_snapshot_schema_or_unfinished')
    started,completed,checked = stamp(data['started_at']),stamp(data['completed_at']),stamp(checked_at)
    observed_time(data['started_at'],started,completed,checked)
    for receipt in data['responses']:
        obj(receipt,RECEIPT_FIELDS,RECEIPT_FIELDS)
        request_key(receipt['kind'],receipt['url'])
        if type(receipt['http_status']) is not int or receipt['http_status']!=200 or not re.fullmatch(r'[a-f0-9]{64}',receipt['response_sha256']):
            raise ValueError('mac_gorod_response_receipt')
        observed_time(receipt['observed_at'],started,completed,checked)
        public_payload(receipt['kind'],receipt['url'],receipt['data'])
        digest(receipt['data'])  # Reject non-finite numeric data before replay.
    errors = []
    for error in data['errors']:
        obj(error,{'operation','request_path','reason','http_status','observed_at'},
            {'operation','request_path','reason','observed_at'})
        if (error['operation'] not in ('json','partner','coupon','capture')
                or not re.fullmatch(r'[a-z][a-z0-9_]{0,100}',error['reason'])
                or not isinstance(error['request_path'],str)
                or not re.fullmatch(r'/[A-Za-z0-9_/-]{0,200}',error['request_path'])
                or ('http_status' in error and (type(error['http_status']) is not int
                    or not 100<=error['http_status']<=599))):
            raise ValueError('mac_gorod_error_scope')
        observed_time(error['observed_at'],started,completed,checked)
        diagnostic = {'phase':'mac_capture',**error}
        if error.get('http_status')==429:
            diagnostic['category'] = category('http_429')
        errors.append(diagnostic)
    if data['status']!='complete' and not errors:
        errors.append({'phase':'mac_capture','reason':'mac_gorod_capture_incomplete'})
    report = {'source_id':SOURCE,'discovered':0,'errors':errors,'coverage':'not_collected','region':None}
    client = ReplayClient(data['responses'])
    try:
        # Replay the whole captured inventory before applying a lower output
        # limit. Truncation must never imply a smaller complete inventory.
        records = await collect(client,{'id':SOURCE,'url':ROOT},report,data['completed_at'],2500)
    except (ValueError,TypeError,KeyError,AttributeError,IndexError,RuntimeError) as exc:
        report['errors'].append(error_record(exc,'mac_replay',ROOT))
        records = []
    # A stopped capture can leave hundreds of expected details unread. These
    # are absent receipts, not hundreds of distinct transport failures. Keep
    # their exact count and examples without repeating one stack per card in
    # the bounded parser_coverage errors cell; real capture failures stay intact.
    missing = [e for e in report['errors'] if e.get('phase')=='detail'
               and e.get('reason')=='mac_gorod_missing_response']
    if len(missing)>1:
        report['errors'] = [e for e in report['errors'] if not (e.get('phase')=='detail'
                            and e.get('reason')=='mac_gorod_missing_response')]
        report['errors'].append({'phase':'detail','reason':'mac_gorod_missing_response',
            'category':'extraction','remaining':len(missing),
            'native_examples':sorted(e['native'] for e in missing)[:10]})
    inventory = report.get('native_inventory_v1')
    if any(not accounted_exclusion(client.responses[key],client,inventory)
           for key in set(client.responses)-client.used):
        raise ValueError('mac_gorod_unused_response')
    if report['discovered']>limit:
        report['errors'].append({'phase':'detail','reason':'detail_limit_reached','limit':limit})
    if inventory is not None and report['errors']:
        inventory['complete'] = False
    bindings = {}
    output = []
    for record in records[:limit]:
        evidence = deepcopy(record['details']['public_reward_evidence'])
        kind = evidence['kind']
        receipt = client.responses[request_key(kind,record['source_url'])]
        payload_sha = digest(receipt['data'])
        evidence['page_sha256'] = receipt['response_sha256']
        evidence['capture_provenance'] = {'method':'mac_public_scoped_next_store_v1',
            'response_sha256':receipt['response_sha256'],'scoped_payload_sha256':payload_sha}
        record = make_record(SOURCE,evidence,receipt['observed_at'])
        binding = {'native_id':record['native_id'],'source_url':record['source_url'],
                   'observed_at':receipt['observed_at'],'response_sha256':receipt['response_sha256'],
                   'scoped_payload_sha256':payload_sha,'evidence_sha256':digest(evidence)}
        record['details']['mac_gorod_observation'] = {'blob':blob,**binding}
        record['content_sha256'] = content_hash(record)
        validate_offer(record)
        output.append(record)
        bindings[record['id']] = binding
    catalog_receipts = [{'url':r['url'],'observed_at':r['observed_at'],
                         'response_sha256':r['response_sha256'],'scoped_payload_sha256':digest(r['data'])}
                        for r in data['responses'] if r['kind']=='json']
    report['mac_gorod_snapshot'] = {'blob':blob,'started_at':data['started_at'],
        'completed_at':data['completed_at'],'complete':bool(inventory and inventory['complete'] and not report['errors']),
        'catalog_receipts':catalog_receipts,'catalog_sha256':digest(catalog_receipts),
        'records':bindings,'records_sha256':digest(bindings),'inventory_sha256':digest(inventory)}
    coverage = json.loads(report['coverage']) if inventory else {'listed':0,'accepted':0}
    coverage.update(method='Mac Chrome; public catalogue replay and scoped Next.js stores',
        accepted=len(output),response_count=len(data['responses']),started_at=data['started_at'],
        completed_at=data['completed_at'],blob=blob)
    report['coverage'] = json.dumps(coverage,ensure_ascii=False)
    return output,report


def observation_time(report,record=None):
    metadata = report['mac_gorod_snapshot']
    started,completed,checked = stamp(metadata['started_at']),stamp(metadata['completed_at']),stamp(report['observed_at'])
    value = metadata['completed_at'] if record is None else metadata['records'][record['id']]['observed_at']
    observed_time(value,started,completed,checked)
    return value


def inventory_time(report):
    # Do not let a long capture retire a row observed after its catalogue began.
    receipts = report['mac_gorod_snapshot']['catalog_receipts']
    return min(receipts,key=lambda r:stamp(r['observed_at']))['observed_at']


def validate_report(report,records):
    from normalized import validate_offer

    metadata = report['mac_gorod_snapshot']
    bindings = metadata['records']
    inventory = report.get('native_inventory_v1')
    if (report['source_id']!=SOURCE or type(metadata['complete']) is not bool
            or not re.fullmatch(r'[a-f0-9]{40}',metadata['blob'])
            or set(bindings)!={record['id'] for record in records} or len(records)!=len(bindings)
            or metadata['records_sha256']!=digest(bindings)
            or metadata['inventory_sha256']!=digest(inventory)
            or metadata['complete']!=bool(inventory and inventory['complete'] and not report['errors'])):
        raise ValueError('mac_gorod_report_binding')
    observation_time(report)
    started,completed,checked = stamp(metadata['started_at']),stamp(metadata['completed_at']),stamp(report['observed_at'])
    observed_time(metadata['started_at'],started,completed,checked)
    receipts = metadata['catalog_receipts']
    if (not isinstance(receipts,list) or len(receipts)>6001
            or metadata['catalog_sha256']!=digest(receipts)
            or len(receipts)!=len({request_key('json',r['url']) for r in receipts})
            or (metadata['complete'] and not receipts)):
        raise ValueError('mac_gorod_catalog_binding')
    for receipt in receipts:
        request_key('json',receipt['url'])
        observed_time(receipt['observed_at'],started,completed,checked)
        if not all(re.fullmatch(r'[a-f0-9]{64}',receipt[key])
                   for key in ('response_sha256','scoped_payload_sha256')):
            raise ValueError('mac_gorod_catalog_receipt')
    for record in records:
        validate_offer(record)
        binding = bindings[record['id']]
        evidence = record['details']['public_reward_evidence']
        if (record['source_id']!=SOURCE or binding['native_id']!=record['native_id']
                or binding['source_url']!=record['source_url']
                or record['observed_at']!=observation_time(report,record)
                or binding['evidence_sha256']!=digest(evidence)
                or binding['response_sha256']!=evidence['page_sha256']
                or evidence.get('capture_provenance')!={'method':'mac_public_scoped_next_store_v1',
                    'response_sha256':binding['response_sha256'],'scoped_payload_sha256':binding['scoped_payload_sha256']}
                or record['details'].get('mac_gorod_observation')!={'blob':metadata['blob'],**binding}
                or not all(re.fullmatch(r'[a-f0-9]{64}',binding[key])
                           for key in ('response_sha256','scoped_payload_sha256','evidence_sha256'))):
            raise ValueError('mac_gorod_record_observation')
