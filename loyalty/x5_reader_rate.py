"""Display an unambiguous current exchange sentence from X5's own Aeroflot offer."""
import re

from expansion_common import compact,sha


PARTNER_OFFER_ID=sha('x5_partners_public\n202')


def partner_exchange_headline(record):
    if record.get('id')!=PARTNER_OFFER_ID:
        return None
    details=record['raw'].get('details',{})
    offer=details.get('public_reward_evidence',{})
    if (details.get('public_reward_source')!='x5_partners_public' or offer.get('projection_version')!=2
            or offer.get('native')!='202' or offer.get('card',{}).get('mechanicType')!='scores_exchange'):
        return None
    clauses={term['evidence']['text'] for term in record['benefits']
             if term['kind']=='earn_miles' and term['unit']=='miles' and term['basis_unit']=='points'
             and term['evidence']['path']=='/benefit'
             and term['scope'].get('basis_reward_unit')=='X5_Club_points_not_cash'
             and term['scope'].get('reward_program')=='Аэрофлот Бонус'}
    if len(clauses)!=1:
        return None
    clause=clauses.pop()
    # A match inside "50 миль вместо 20 миль за каждые 500 баллов" would point
    # to the displaced rate. Require the complete evidence sentence on its own.
    if re.search(r'\b(?:вместо|ранее|раньше|прежде)\b',offer.get('activation','')+'\n'+offer.get('exchange_terms',''),re.I):
        return None
    sentences=re.split(r'(?<=[.!?])\s+|\n+',offer.get('exchange_terms',''))
    if clause in {compact(sentence).rstrip('.') for sentence in sentences}:
        return clause
    return None


RULES_ID = sha('af_x5_rules\nrules:page')
RULES_URL = 'https://x5club.ru/partners/202?redirectedFrom=landing'
MANUAL_ID = 'aaa22a224511206aeefa4fdf949b4e7fc867431a0ac56d54fa0e1561d1655296'
AIRLINE_ID = 'f13f7e3fbfaf80f36a56f80314d1ff79da3fa9cc861ef16bd39d508a5ca665e7'
AIRLINE_URL = 'https://www.aeroflot.ru/partners/ws/v.0.0.3/json/partner/get?id=525552&lang=ru'
FORMAL_RATE = re.compile(r'(\d+) (мил(?:я|и|ь)) за каждые (\d+) балл(?:ов|а)?')
REPLACEMENT = re.compile(r'\b(\d+) мил(?:я|и|ь) вместо (\d+) за (\d+) балл(?:ов|а)?\b', re.I)


def rules_exchange_headline(record, as_of):
    if record.get('id') != RULES_ID:
        return None
    raw = record['raw']
    observed = (raw.get('observed_at') or '')[:10]
    if (raw.get('origin') != 'parser_offers' or raw.get('source_url') != RULES_URL
            or not observed or observed > as_of):
        return None
    exchange = raw['details'].get('exchange_rule', {})
    clause = compact(exchange.get('evidence', ''))
    match = FORMAL_RATE.fullmatch(clause)
    if (match and clause in compact(raw['conditions']) and exchange.get('basis_unit') == 'X5_points'
            and (match[1], match[3]) == (exchange.get('miles'), exchange.get('basis_amount'))):
        return clause
    return None


def reconcile_exchange(rows, records, removed, as_of):
    """Reconcile these three owners only when X5 explicitly publishes a dated replacement."""
    owner = next((n for n in records if n['id'] == RULES_ID), None)
    if owner is None:
        return rows
    clause = rules_exchange_headline(owner, as_of)
    raw = owner['raw']
    observed = (raw.get('observed_at') or '')[:10]
    until = owner['validity'].get('until')
    period = raw['details'].get('validity_evidence')
    if (not clause or not observed or not until or not observed <= as_of <= until
            or until != raw.get('valid_until') or owner['validity']['status'] != 'within_stated_period'
            or not period or period not in compact(raw['conditions'])):
        return rows
    replacements = set(REPLACEMENT.findall(compact(raw['conditions'])))
    if len(replacements) != 1:
        return rows
    miles, previous, points = replacements.pop()
    rate = raw['details']['exchange_rule']
    if miles == previous or (miles, points) != (rate['miles'], rate['basis_amount']):
        return rows
    relevant = {RULES_ID, PARTNER_OFFER_ID, MANUAL_ID, AIRLINE_ID}
    visible = {r[13]: r for r in rows if r[13] in relevant}
    suppressed = set()
    if RULES_ID not in visible:
        return rows
    authority = RULES_ID
    canonical = visible.get(PARTNER_OFFER_ID)
    if canonical:
        partner = next(n for n in records if n['id'] == PARTNER_OFFER_ID)
        partner_clause = partner_exchange_headline(partner)
        if partner_clause and (partner_clause != clause or partner['validity'].get('until') != until):
            return rows
        if canonical[2] == clause and partner_clause == clause:
            authority = PARTNER_OFFER_ID
            removed.append(dict(id=RULES_ID, reason='условия акции на карточке X5', same_as=authority))
            suppressed.add(RULES_ID)
            canonical[10] = '\n'.join(filter(None, (canonical[10], 'Условия опубликованы X5. ' + RULES_URL)))
    manual = visible.get(MANUAL_ID)
    if (manual and manual[14] == 'loyalty_partner_benefits' and manual[9] == RULES_URL
            and manual[8] and manual[8][:10] < observed
            and re.fullmatch(rf'{points} баллов X5 Клуб = {previous} мил(?:я|и|ь) «Аэрофлот Бонус»', manual[2])):
        removed.append(dict(id=MANUAL_ID, reason='ручная запись заменена опубликованным курсом X5', same_as=authority))
        suppressed.add(MANUAL_ID)
    airline = visible.get(AIRLINE_ID)
    if (airline and airline[14] == 'parser_offers' and airline[9] == AIRLINE_URL
            and re.fullmatch(rf'{previous} мил(?:я|и|ь) за каждые {points} баллов', airline[2])):
        base = airline[2]
        airline[2] = 'Сведения Аэрофлота о базовом курсе обмена. В период акции действует курс X5.'
        airline[6] = 'Акция X5 до ' + until
        airline[11] = 'Справка о базовом курсе'
        airline[12] = 'Срок акции X5'
        note = f'Аэрофлот указывает {base}. По акции X5 — {clause} до {until}. {RULES_URL}'
        airline[10] = '\n'.join(filter(None, (airline[10], note)))
    return [row for row in rows if row[13] not in suppressed]
