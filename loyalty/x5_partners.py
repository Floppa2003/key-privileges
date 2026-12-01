"""X5's anonymous route loader inventory and source-owned offer details."""
from __future__ import annotations
import json,math,re
from pathlib import Path
from urllib.parse import urlencode
from bs4 import BeautifulSoup
from normalized import number,NUMERIC_TOKEN,literal_number,number_starts_here,normalize_rates
from public_reward_projection import plain,one,make_record
from expansion_common import compact,sha,identity,iso,check_period,exclusion,ExcludedOffer,reported,add_error,PROGRAMS

SOURCE='x5_partners_public';ROOT='https://x5club.ru/partners'
ROUTE='routes/_unauth.partners._index'

def decode_loader(raw):
    lines=raw.splitlines()
    values=json.loads(lines[0])
    if not isinstance(values,list) or not 1<=len(values)<=30000:raise ValueError('x5_loader_bound')
    cache={}
    def read(i,trail=()):
        if type(i) is not int:raise ValueError('x5_loader_reference')
        if i in (-1,-5,-7):return None
        if i<0 or i>=len(values) or i in trail:raise ValueError('x5_loader_cycle_or_index')
        if i in cache:return cache[i]
        v=values[i];path=trail+(i,)
        if isinstance(v,dict):
            if any(not re.fullmatch(r'_\d+',k) for k in v):raise ValueError('x5_loader_key')
            out={read(int(k[1:]),path):read(ref,path) for k,ref in v.items()}
        elif isinstance(v,list):
            if v and isinstance(v[0],str):
                if v[0]!='P':raise ValueError('x5_unreviewed_loader_tag')
                out=tuple(v)
            else:out=[read(ref,path) for ref in v]
        else:out=v
        cache[i]=out;return out
    result=read(0)
    if not isinstance(result,dict) or set(result)!={ROUTE}:raise ValueError('x5_loader_route')
    d=result[ROUTE]['data']
    if 'offersPromise' in d:
        promise=d['offersPromise']
        if (not isinstance(promise,tuple) or len(promise)!=2 or type(promise[1]) is not int
                or len(lines)<2 or not lines[1].startswith(f'P{promise[1]}:')):
            raise ValueError('x5_catalogue_promise_unresolved')
        # Reference offsets continue from the first frame. Follow only the
        # declared catalogue promise, never account or game promises.
        frame=json.loads(lines[1].split(':',1)[1]);offset=len(values)
        if not isinstance(frame,list) or not frame or len(frame)+offset>30000:
            raise ValueError('x5_loader_bound')
        values.extend(frame)
        d=read(offset)
        if not isinstance(d,dict) or 'offers' not in d:
            raise ValueError('x5_catalogue_promise_shape')
    if d.get('partnerOffersError'):raise ValueError('x5_loader_reported_error')
    return d

def page_data(raw,index):
    d=decode_loader(raw);p=d.get('partnerOffers')
    if not isinstance(p,dict):raise ValueError('x5_catalogue_shape')
    if p['page']!=index or type(p['pageTotal']) is not int or not 1<=p['pageTotal']<=40 or not isinstance(p['partnerOffers'],list):
        raise ValueError('x5_pagination_contract')
    return d


X5_POINTS='X5_Club_points_not_cash'


def owned_reward_terms(e,title,benefit,access):
    """Read the owned headline and explicit exchange units, not spending as an award."""
    terms=[dict(kind='partner_privilege',fragment=benefit)]
    conditions=[];card=e['card']
    if card['type']=='purchased':
        conditions.append(dict(kind='redemption_cost',value=number(str(card['cost'])),unit='points',
            qualifier='exact',reward_unit=X5_POINTS,fragment=access))
    for rate in normalize_rates(title):
        if rate['kind']=='discount':
            terms.append(dict(kind='discount',value=rate['value'],unit=rate['unit'],
                qualifier=rate['qualifier'],fragment=title,scope={'source_clause':title}))
    targets={
        '«Вкусно — и точка»':(r'бонусов во «Вкусно — и точка»','Vkusno_i_tochka_bonus_not_cash'),
        'Юрент':(r'бонусов «МТС Юрент»','MTS_Urent_bonus_not_cash'),
        'Яндекс Плюс':(r'баллов Яндекс Плюс','Yandex_Plus_points_not_cash'),
    }
    if e.get('projection_version')==2:
        targets['Вкусно - и точка']=(r'бонусов во «Вкусно - и точка»','Vkusno_i_tochka_bonus_not_cash')
    target=targets.get(compact(e['partner']))
    if target and card['type']=='purchased':
        award=re.search(r'(?<!\S)('+NUMERIC_TOKEN+r')\s+'+target[0]
                        +r'\s+за\s+('+NUMERIC_TOKEN+r')\s+баллов\b',title)
        if (award and literal_number(award[1]) is not None
                and literal_number(award[2])==number(str(card['cost']))):
            terms.append(dict(kind='earn_points',value=number(award[1]),unit='points',
                qualifier='exact',reward_unit=target[1],fragment=award[0],
                scope={'reward_program':compact(e['partner']),'source_clause':award[0]}))
    if card['type']=='exchange' and compact(e['partner'])=='Аэрофлот Бонус':
        for match in re.finditer(r'('+NUMERIC_TOKEN+r')\s+мил[ьяи]\s+за каждые\s+('
                                 +NUMERIC_TOKEN+r')\s+балл(?:ов|а)?\b',e.get('exchange_terms','')):
            if all(literal_number(match[i]) is not None for i in (1,2)):
                terms.append(dict(kind='earn_miles',value=number(match[1]),unit='miles',
                    qualifier='exact',basis_value=number(match[2]),basis_unit='points',reward_unit='miles',
                    fragment=match[0],scope={'reward_program':'Аэрофлот Бонус','basis_reward_unit':X5_POINTS}))
    uplift=re.fullmatch(r'\+('+NUMERIC_TOKEN+r')% к кешбэку за перенос номера в Билайн',title)
    cap=re.search(r'(?m)^Лимит начисления — ('+NUMERIC_TOKEN+r') баллов «Х5 Клуба» в месяц\.$',e['conditions'])
    if card['type']=='quest' and compact(e['partner'])=='Билайн' and uplift and cap:
        terms.append(dict(kind='earn_points',value=number(uplift[1]),unit='percent',qualifier='exact',
            reward_unit=X5_POINTS,fragment=title,scope={'additional_cashback':True,'source_clause':title}))
        conditions.append(dict(kind='benefit_cap',value=number(cap[1]),unit='points',qualifier='up_to',
            basis_value='1',basis_unit='month',reward_unit=X5_POINTS,fragment=cap[0]))
    return terms,conditions


def action_end_conflicts(body,end):
    """A complete campaign-end sentence can disagree with the native card dates."""
    from owned_offer_dates import FULL_DATE,calendar_date
    pattern=(r'(?:^|(?<=[.!?])\s*|\n)(Акция действует (?:до|по) ('+FULL_DATE
             +r')(?:\s+(?:года|г\.))?(?:\s+включительно)?[.]?)(?=\n|$)')
    return [m[1] for m in re.finditer(pattern,body) if calendar_date(m[2])!=end]


def source_fields(e):
    identity(e,SOURCE)
    if e.get('projection_version')==2:
        return current_fields(e)
    if not re.fullmatch(r'\d+',e['native']) or e['url']!=ROOT+'/'+e['native']:raise ValueError('x5_offer_url')
    card=e['card'];title=compact(e['heading'])
    if card['idOffer']!=int(e['native']) or title!=compact(card['nameOffer']):raise ValueError('x5_detail_heading_drift')
    partner=compact(e['partner']);expected=compact(card.get('namePartnerOffer') or card.get('namePartner'))
    if not partner or (expected and partner!=expected):raise ValueError('x5_partner_identity')
    if not e['activation'] or not e['conditions']:raise ValueError('x5_missing_detail_terms')
    start,end=iso(card.get('startDate')),iso(card.get('endDate'))
    period=re.fullmatch(r'Действует\s+(\d{2}\.\d{2}\.\d{4})\s*[-–]\s*(\d{2}\.\d{2}\.\d{4})',compact(e['period']))
    months={'янв':1,'февр':2,'мар':3,'апр':4,'мая':5,'июн':6,'июл':7,'авг':8,'сент':9,'окт':10,'нояб':11,'дек':12}
    expiry=re.fullmatch(r'Доступно до (\d{1,2}) ([а-я]+)\.? (\d{4}) г\.',compact(e['period']))
    if period:
        coherent=(iso(period[1]),iso(period[2]))==(start,end)
    elif expiry and expiry[2] in months and card.get('type')=='exchange':
        coherent=iso(f'{int(expiry[1]):02}.{months[expiry[2]]:02}.{expiry[3]}')==end
    else:coherent=False
    if not coherent:raise ValueError('x5_catalogue_detail_period_drift')
    cost=card.get('cost'); typ=card.get('type')
    if typ=='quest' and cost is None:
        access='Задание или предложение партнёра; денежная оплата, требования и возможное автопродление указаны ниже. Цена получения в баллах X5 не указана.'
    elif type(cost) in (int,float) and cost>=0 and typ in ('purchased','exchange'):
        if type(cost) is float and not math.isfinite(cost):raise ValueError('x5_cost_type')
        access=(f'Получение: {number(str(cost))} баллов X5 Клуба.' if typ=='purchased' else 'Обмен баллов X5; курс и единицы обмена определяются условиями ниже.')
    else:raise ValueError('x5_cost_type')
    benefit=title+('\n'+e['exchange_terms'] if typ=='exchange' and e.get('exchange_terms') else '')
    terms,condition_terms=owned_reward_terms(e,title,benefit,access)
    return dict(native=e['native'],program=PROGRAMS[SOURCE],partner=partner,title=title,benefit=benefit,
        url=e['url'],conditions='\n'.join([access,e['period'],e['conditions']]),activation=e['activation'],
        valid_from=start,valid_until=end,category=e.get('category') or 'Партнёры',locator='main; own heading, dates, redemption and conditions',
        terms=terms,condition_terms=condition_terms,date_conflict_evidence=action_end_conflicts(e['conditions'],end),
        scope={'X5_membership_required':True,'individual_code_not_issued':True},
        warnings=['X5_points_cost_not_cash_discount'])

def exchange_line(value):
    pattern=rf'({NUMERIC_TOKEN})\s+мил[ьяи]\s+за каждые\s+({NUMERIC_TOKEN})\s+балл(?:ов|а)?\b|по курсу\s+({NUMERIC_TOKEN})(?![\d.,])'
    for match in re.finditer(pattern,value,re.I):
        groups=[i for i in range(1,4) if match[i] is not None]
        if all(literal_number(match[i]) is not None
               and number_starts_here(value,match.start(i))
               and not re.search(r'(?:[+−–—-]\s*|\d\s*[–—-]\s*)$',value[:match.start(i)]) for i in groups):
            return True
    return False


def detail(raw,card,category,now):
    soup=BeautifulSoup(raw,'html.parser');root=one(soup,'main');h=root.select('h2')
    if not h:raise ValueError('x5_detail_missing_heading')
    def section(label):
        nodes=[n for n in h if compact(plain(n))==label]
        if len(nodes)!=1:raise ValueError('x5_owned_section_missing:'+label)
        children=[n for n in nodes[0].parent.find_all(recursive=False) if n!=nodes[0]]
        return '\n'.join(plain(n) for n in children).strip()
    container=h[0].parent
    e=dict(native=str(card['idOffer']),url=ROOT+'/'+str(card['idOffer']),card={k:card.get(k) for k in
        ('idOffer','nameOffer','cost','startDate','endDate','type','namePartnerOffer','namePartner')},
        heading=plain(h[0]),partner=plain(one(container,'h3')),period=plain(one(container,'p')),
        activation=section('Как воспользоваться?'),conditions=section('Условия предложения'),category=category,page_sha256=sha(raw))
    if card.get('type')=='exchange':
        # Keep a stated conversion ratio, not the surrounding social-network or airline advertising.
        about=section('О партнёре')
        e['exchange_terms']='\n'.join(line for line in (about+'\n'+e['activation']).splitlines()
            if exchange_line(line))
    check_period(iso(card.get('startDate')),iso(card.get('endDate')),now)
    return make_record(SOURCE,e,now)

UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# Historical row keys survive the publisher's switch to UUID paths. Each
# pair was corroborated by both published offers' own route state.
LEGACY_PAIRS = json.loads(Path(__file__).with_name('x5_legacy_ids.json').read_text())['pairs']
LEGACY_IDS = {p['uuid']:p['legacy'] for p in LEGACY_PAIRS}
PUBLISHED_UUID_HASHES = {p['uuid']:p['published_uuid_text_sha256'] for p in LEGACY_PAIRS
                         if 'published_uuid_text_sha256' in p}


def stable_native(uuid):
    return LEGACY_IDS.get(uuid,uuid)


def migration_holds(bundle, existing_by_id, complete):
    """Coordinate a stored UUID and its canonical numeric ID across partial/replayed runs."""
    records=[r for r in bundle['records'] if r['source_id']==SOURCE]
    if not records:return set()
    from source_lifecycle import reader_hold
    as_of=bundle['observed_at'][:10]

    def visible(row):
        details=json.loads(row[20] or '{}')
        # Later observations can be present when an older bundle is replayed.
        day=max(as_of,row[22][:10])
        return not (row[13] and row[13]<day) and not reader_hold(
            {'details':details,'observed_at':row[22]},day)

    held=set()
    for r in records:
        evidence=r['details']['public_reward_evidence']
        uuid=evidence.get('card',{}).get('id')
        if uuid not in PUBLISHED_UUID_HASHES:continue
        canonical_id=sha(SOURCE+'\n'+stable_native(uuid))
        former_id=sha(SOURCE+'\n'+uuid)
        canonical=existing_by_id.get(canonical_id)
        former=existing_by_id.get(former_id)
        if r['id']==former_id and canonical and canonical[17]==ROOT+'/'+uuid:
            # A post-migration canonical row must survive a historical UUID bundle,
            # including a repeat at the same timestamp.
            held.update((canonical_id,former_id))
        elif not complete and r['id']==canonical_id and former and visible(former):
            held.add(canonical_id)
    if complete:return held

    candidates={r['id'] for r in records if UUID.fullmatch(r['native_id']) and r['id'] not in existing_by_id}
    if candidates:
        for row in existing_by_id.values():
            if len(row)<23 or not row[17].startswith(ROOT+'/'):continue
            native=row[17][len(ROOT)+1:]
            if not native.isdecimal() or native in LEGACY_IDS.values():continue
            if json.loads(row[20] or '{}').get('public_reward_source')==SOURCE and visible(row):
                held.update(candidates)
                break
    return held


MECHANICS = {'promocode':'purchased', 'scores_exchange':'exchange',
             'partner_mechanic_info':'quest', 'reward_for_partner_target_action':'quest'}


def current_cards(data, limit):
    offers=data.get('offers');carousel=data.get('carousel')
    if not isinstance(offers,list) or not 1<=len(offers)<=limit or not isinstance(carousel,list):
        raise ValueError('x5_catalogue_inventory')
    if any('pag' in k.lower() or 'cursor' in k.lower() for k in data):
        raise ValueError('x5_unreviewed_pagination')
    cards={}
    for card in offers:
        native=card['id']
        if (not UUID.fullmatch(native) or card['link']!='/partners/'+native or native in cards
                or not compact(card['partnerName']) or not compact(card['title'])):
            raise ValueError('x5_catalogue_card_identity')
        cards[native]=card
    for promoted in carousel:
        if not promoted['link'].startswith('/partners/'):
            continue
        card=cards.get(promoted['id'])
        if not card or any(card.get(k)!=promoted.get(k) for k in ('link','title','points','discountPoints','desc')):
            raise ValueError('x5_promoted_card_drift')
    return cards


def current_fields(e):
    card=e['card'];native=e['native'];title=compact(e['heading']);partner=compact(e['partner'])
    uuid=card['id']
    published_uuid=(native==uuid and uuid in PUBLISHED_UUID_HASHES
                    and e['page_sha256']==PUBLISHED_UUID_HASHES[uuid])
    if not UUID.fullmatch(uuid) or (stable_native(uuid)!=native and not published_uuid) or card['link']!='/partners/'+uuid or e['url']!=ROOT+'/'+uuid:
        raise ValueError('x5_offer_url')
    if title!=compact(card['title']) or not title:raise ValueError('x5_detail_heading_drift')
    if partner!=compact(card['partnerName']) or not partner:raise ValueError('x5_partner_identity')
    if e['route']['id']!=uuid or compact(e['route']['title'])!=title:raise ValueError('x5_detail_route_identity')
    period=compact(e['period'])
    match=re.fullmatch(r'Доступно до (\d{2}\.\d{2}\.\d{4})',period)
    if not match or period!=compact(card['desc']):raise ValueError('x5_catalogue_detail_period_drift')
    end=iso(match[1]);typ=MECHANICS.get(card['mechanicType']);cost=card['points']
    if card['discountPoints'] is not None or card['limitsReached'] is not False:
        raise ValueError('x5_unreviewed_discount_or_limit')
    if typ=='quest' and cost is None:
        access='Предложение партнёра. Стоимость получения в баллах X5 не указана.'
    elif typ in ('exchange','purchased') and type(cost) is int and cost>=0:
        access=(f'Получение: {cost} баллов X5 Клуба.' if typ=='purchased'
                else 'Обмен баллов X5; курс и единицы обмена определяются условиями ниже.')
    else:raise ValueError('x5_cost_type')
    if not e['activation'] or not e['conditions']:raise ValueError('x5_missing_detail_terms')
    benefit=title+('\n'+e['exchange_terms'] if typ=='exchange' and e.get('exchange_terms') else '')
    terms,condition_terms=owned_reward_terms({**e,'card':{'type':typ,'cost':cost}},title,benefit,access)
    return dict(native=native,program=PROGRAMS[SOURCE],partner=partner,title=title,benefit=benefit,
        url=e['url'],conditions='\n'.join([access,period,e['conditions']]),activation=e['activation'],
        valid_from=None,valid_until=end,category=compact(card['category'].get('text')) or 'Партнёры',
        locator='main; own title and deadline, partner heading and offer sections',
        terms=terms,condition_terms=condition_terms,date_conflict_evidence=action_end_conflicts(e['conditions'],end),
        scope={'X5_membership_required':True,'individual_code_not_issued':True},
        warnings=['X5_points_cost_not_cash_discount'])


def detail_route(soup):
    """Follow only the published partner detail's own SSR state references."""
    prefix='window.__reactRouterContext.streamController.enqueue('
    for script in soup.find_all('script'):
        text=str(script.string or '').strip()
        if not text.startswith(prefix) or not text.endswith(');'):continue
        frame=json.loads(text[len(prefix):-2])
        if not isinstance(frame,str) or not frame.startswith('['):continue
        values=json.loads(frame)
        if not isinstance(values,list) or not 1<=len(values)<=30000:raise ValueError('x5_loader_bound')
        def deref(ref):
            if type(ref) is not int or not 0<=ref<len(values):raise ValueError('x5_detail_route_reference')
            return values[ref]
        def field(obj,key):
            if not isinstance(obj,dict):raise ValueError('x5_detail_route_shape')
            refs=[ref for name,ref in obj.items() if re.fullmatch(r'_\d+',name) and deref(int(name[1:]))==key]
            if len(refs)!=1:raise ValueError('x5_detail_route_shape')
            return deref(refs[0])
        route=field(field(values[0],'loaderData'),'routes/_unauth.partners.$partnerId')
        if field(route,'status')!=200:raise ValueError('x5_detail_route_status')
        offer=field(route,'offer')
        return {'id':field(offer,'idOffer'),'title':field(offer,'nameOffer')}
    raise ValueError('x5_detail_route_missing')


def current_detail(raw,card,now):
    soup=BeautifulSoup(raw,'html.parser');root=one(soup,'main')
    headings=root.find_all('h2')
    if len(headings)<4:raise ValueError('x5_detail_missing_heading')
    def section(label):
        nodes=[n for n in headings if compact(plain(n)).rstrip(':')==label]
        if len(nodes)!=1:raise ValueError('x5_owned_section_missing:'+label)
        content=[]
        for sibling in nodes[0].find_next_siblings():
            if sibling.name in ('h1','h2','h3'):break
            content.append(plain(sibling))
        return nodes[0],'\n'.join(content).strip()
    activation_heading,activation=section('Как воспользоваться?')
    conditions_heading,conditions=section('Условия предложения')
    if activation_heading.parent is not conditions_heading.parent:
        raise ValueError('x5_owned_section_boundary')
    keys=('id','link','title','desc','partnerName','category','points','discountPoints','mechanicType','limitsReached')
    e=dict(projection_version=2,native=stable_native(card['id']),url=ROOT+'/'+card['id'],card={k:card[k] for k in keys},
           heading=plain(headings[0]),period=plain(one(headings[0].parent,'p')),partner=plain(headings[1]),route=detail_route(soup),
           activation=activation,conditions=conditions,page_sha256=sha(raw))
    if card['mechanicType']=='scores_exchange':
        preceding=list(reversed(activation_heading.find_previous_siblings()))
        lines=('\n'.join(plain(n) for n in preceding)+'\n'+activation).splitlines()
        e['exchange_terms']='\n'.join(line for line in lines if exchange_line(line))
    fields=current_fields(e)
    check_period(None,fields['valid_until'],now)
    return make_record(SOURCE,e,now)


async def collect(client,cfg,report,now,limit):
    from read_budget import within_source_budget,stops_catalog
    if cfg['id']!=SOURCE or cfg['url']!=ROOT:raise ValueError('x5_config')
    async def read(u):return await within_source_budget(client,lambda:client.read(u))
    page_zero=await read(ROOT+'.data?'+urlencode({'page':0,'_routes':ROUTE}))
    first=decode_loader(page_zero)
    if 'offers' in first:
        cards=current_cards(first,limit);rows=[];excluded={}
        for uuid,card in cards.items():
            native=stable_native(uuid)
            why=exclusion(card['title'])
            if why:excluded[native]=why;continue
            try:
                rows.append(current_detail(await read(ROOT+'/'+uuid),card,now))
            except ExcludedOffer as exc:excluded[native]=str(exc)
            except Exception as exc:
                add_error(report,exc,native)
                if stops_catalog(exc):break
        reported(report,rows,[stable_native(uuid) for uuid in cards],excluded,pages=[{'page':0,'sha256':sha(page_zero)}],
                 scope='anonymous_deferred_offers_and_linked_promoted_partners')
        return rows
    cards={};categories={};total=None;page_hashes=[]
    for page in range(41):
        u=ROOT+'.data?'+urlencode({'page':page,'_routes':ROUTE})
        raw=page_zero if page==0 else await read(u);d=page_data(raw,page);p=d['partnerOffers']
        if total is None:total=p['pageTotal']
        if p['pageTotal']!=total:raise ValueError('x5_page_total_changed')
        page_hashes.append({'page':page,'sha256':sha(raw)})
        if page==total:
            if p['partnerOffers']:raise ValueError('x5_terminal_page_not_empty')
            break
        if not p['partnerOffers']:raise ValueError('x5_empty_nonterminal_page')
        categories.update({str(x.get('idCategory',x.get('id'))):x.get('nameCategory',x.get('name')) for x in d.get('categories',[])})
        for c in p['partnerOffers']:
            native=str(c['idOffer'])
            if native in cards:raise ValueError('x5_duplicate_page_card')
            cards[native]=c
        if page==0:paid=d.get('paidOffers',[])
    else:raise ValueError('x5_page_bound')
    # The separately promoted block can contain offers outside page zero.
    for c in paid:
        native=str(c['idOffer'])
        if native not in cards:cards[native]=c
        elif any(c.get(k)!=cards[native].get(k) for k in ('nameOffer','cost','startDate','endDate','type')):
            raise ValueError('x5_promoted_card_drift')
    if not 1<=len(cards)<=limit:raise ValueError('x5_card_limit')
    rows=[];excluded={}
    for native,c in cards.items():
        why=exclusion(c['nameOffer'])
        if why:excluded[native]=why;continue
        try:
            category=' / '.join(filter(None,(categories.get(str(x)) for x in c.get('categoryOffers',[]))))
            rows.append(detail(await read(ROOT+'/'+native),c,category,now))
        except ExcludedOffer as exc:excluded[native]=str(exc)
        except Exception as exc:
            add_error(report,exc,native)
            if stops_catalog(exc):break
    reported(report,rows,list(cards),excluded,pages=page_hashes,scope='all_anonymous_partner_loader_pages_and_promoted_block')
    return rows
