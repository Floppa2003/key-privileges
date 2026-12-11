"""Source-owned projection for the three explicitly approved public programmes.

No generic marketing-rate inference, account access or cross-programme merging.
"""
from __future__ import annotations
import copy
import re
from urllib.parse import urlsplit
from bs4 import BeautifulSoup, Comment

SOURCES = {'backit_public', 'club_avolta_public', 'mantera_moments',
           'x5_partners_public', 'magnit_partners_public', 'gorod_public', 'tsvetnoy_public', 'flystation_public',
           'solo_public_offers', 'solo_public_rules'}
WARNINGS = ['public_terms_not_personal_eligibility', 'account_activation_not_performed',
            'source_dates_not_inferred', 'linked_external_terms_not_exhaustively_read']
DOCUMENT_KEYS = frozenset(('document_sha256', 'public_aliases', 'discovery_label', 'extraction_method'))
DOCUMENT_DETAIL_KEYS = DOCUMENT_KEYS | {'additional_documents'}


def plain(node):
    soup = BeautifulSoup(str(node), 'html.parser')
    for n in soup.select('script,style,noscript,svg,iframe,input,textarea,form'):
        if n.parent is not None: n.decompose()
    for n in soup.find_all(string=lambda x: isinstance(x, Comment)): n.extract()
    for n in soup.select('br'): n.replace_with('\n')
    for n in soup.select('p,li,h1,h2,h3,h4'): n.append('\n')
    return '\n'.join(re.sub(r'\s+', ' ', x).strip() for x in soup.get_text('', strip=False).splitlines() if x.strip())


def one(soup, selector):
    nodes = soup.select(selector)
    if len(nodes) != 1: raise ValueError('public_rewards_missing_or_duplicate_section:' + selector)
    return nodes[0]


def fields(source, evidence):
    if source == 'backit_public':
        from backit_source import source_fields
    elif source == 'club_avolta_public':
        from avolta_source import source_fields
    elif source == 'mantera_moments':
        from mantera_source import source_fields
    elif source == 'x5_partners_public':
        from x5_partners import source_fields
    elif source == 'magnit_partners_public':
        from magnit_partners import source_fields
    elif source == 'gorod_public':
        from gorod_source import source_fields
    elif source == 'tsvetnoy_public':
        from tsvetnoy_source import source_fields
    elif source == 'flystation_public':
        from flystation_source import source_fields
    elif source == 'solo_public_offers':
        from solo_catalog import source_fields
    elif source == 'solo_public_rules':
        from solo_rules import source_fields
    else: raise ValueError('unknown_public_reward_source')
    return source_fields(evidence)


def document_details(f):
    """Only a parser's explicitly bound document can supply the reader PDF link.

    Older adapters have their own document contracts. An explicit empty mapping
    is the newer HTML-only contract and forbids an injected document on replay.
    """
    value = f.get('document_details', {})
    if (not isinstance(value, dict) or
            (value and not DOCUMENT_KEYS <= set(value) <= DOCUMENT_DETAIL_KEYS)):
        raise ValueError('public_rewards_document_metadata_shape')
    if value:
        extra = value.get('additional_documents', [])
        if (not isinstance(extra, list) or len(extra) > 4
                or any(not isinstance(item, dict) or set(item) != DOCUMENT_KEYS for item in extra)):
            raise ValueError('public_rewards_document_metadata_shape')
        documents = [value] + extra
        for item in documents:
            aliases = item['public_aliases']
            if (not isinstance(item['document_sha256'], str)
                or not re.fullmatch('[a-f0-9]{64}', item['document_sha256'])
                or not isinstance(aliases, list) or not 1 <= len(aliases) <= 8
                or any(not isinstance(url, str) or not 1 <= len(url) <= 1500 for url in aliases)
                or len(set(aliases)) != len(aliases)
                or any(urlsplit(url).scheme != 'https' or not urlsplit(url).hostname
                       or urlsplit(url).username or urlsplit(url).password for url in aliases)
                or any(not isinstance(item[key], str) or not 1 <= len(item[key]) <= 500
                       for key in ('discovery_label', 'extraction_method'))):
                raise ValueError('public_rewards_document_metadata_shape')
        if len({item['document_sha256'] for item in documents}) != len(documents):
            raise ValueError('public_rewards_document_metadata_shape')
    return copy.deepcopy(value)


def validate_document_details(details, f):
    if 'document_details' in f:
        expected = document_details(f)
        actual = {key: details[key] for key in DOCUMENT_DETAIL_KEYS if key in details}
        if actual != expected:
            raise ValueError('public_rewards_document_evidence_mismatch')


def make_record(source, evidence, observed_at):
    from normalized import make_offer
    f = fields(source, evidence)
    if evidence.get('promotion_context') and evidence['promotion_context']['observed_on'] != observed_at[:10]:
        raise ValueError('promotion_observation_mismatch')
    return make_offer(source, f['native'], f['program'], f['partner'], f['benefit'], f['url'], observed_at,
        title=f['title'], conditions=f['conditions'], redemption=f['activation'], category=f['category'],
        record_kind=f.get('kind', 'partner_offer'), link_kind=f.get('link_kind', 'detail_page'),
        source_status=f.get('source_status', 'published'),
        locator=f['locator'], valid_from=f.get('valid_from'), valid_until=f.get('valid_until'), details={'public_reward_evidence': evidence, 'public_reward_source': source,
            'retrieval_method': 'source_owned_public_rewards_v1', 'account_used': False,
            **document_details(f)},
        warnings=record_warnings(f) + f.get('warnings', []))


def record_warnings(f):
    return [w if w != 'source_dates_not_inferred' or not f.get('period_year_inferred')
            else 'promotion_year_inferred_from_current_page_month' for w in WARNINGS]


def validate_record(row):
    source = row['source_id']; d = row.get('details', {})
    if d.get('public_reward_source') != source or d.get('account_used') is not False:
        raise ValueError('public_rewards_identity_changed')
    evidence = d.get('public_reward_evidence', {})
    if evidence.get('promotion_context') and evidence['promotion_context']['observed_on'] != row['observed_at'][:10]:
        raise ValueError('promotion_observation_mismatch')
    f = fields(source, evidence)
    validate_document_details(d, f)
    checks = {'native_id': f['native'], 'program': f['program'], 'partner_name': f['partner'],
              'title': f['title'], 'source_url': f['url'], 'benefit_text': f['benefit'],
              'conditions_text': f['conditions'], 'redemption_text': f['activation'],
              'category': f['category'], 'record_kind': f.get('kind', 'partner_offer'),
              'link_kind': f.get('link_kind', 'detail_page'), 'locator': f['locator'],
              'source_status': f.get('source_status', 'published'), 'valid_from': f.get('valid_from'), 'valid_until': f.get('valid_until')}
    if any(row.get(k) != v for k, v in checks.items()) or not set(record_warnings(f) + f.get('warnings', [])).issubset(row.get('warnings', [])):
        raise ValueError('public_rewards_record_evidence_mismatch')


def project_common(raw, n, benefit, condition, code):
    from unified_normalization import digest, validate_normalized
    d = raw['details']; source = d['public_reward_source']
    f = fields(source, d['public_reward_evidence'])
    validate_document_details(d, f)
    checks = {'program': f['program'], 'partner': f['partner'], 'title': f['title'],
              'source_url': f['url'], 'benefit': f['benefit'], 'conditions': f['conditions'],
              'activation': f['activation'], 'kind': f.get('kind', 'partner_offer')}
    if any(raw.get(k) != v for k, v in checks.items()): raise ValueError('public_rewards_common_evidence_mismatch')
    for key in ('valid_from', 'valid_until'):
        if raw.get(key) != f.get(key):
            if (source != 'magnit_partners_public' or raw.get(key)
                    or n['validity'][{'valid_from': 'from', 'valid_until': 'until'}[key]] != f.get(key)):
                raise ValueError('public_rewards_common_evidence_mismatch')
    if source == 'magnit_partners_public' and f.get('source_status') == 'finished':
        n['availability'].update(source_enabled=False, source_completion_evidence=f['completion_evidence'])
    if f.get('date_conflict_evidence'):
        if any(literal not in raw['conditions'] for literal in f['date_conflict_evidence']):
            raise ValueError('public_rewards_date_conflict_evidence')
        n['validity']['status'] = 'source_date_conflict'
        n['quality']['issues'].append('source_dates_conflict_with_owned_conditions')
    scope = f.get('scope', {})
    conditions = []
    if f['conditions']: conditions.append(condition('owned_programme_rules', '/conditions', scope=scope)['id'])
    if f['activation']: conditions.append(condition('activation_step', '/activation', scope=scope)['id'])
    allowed_paths = ('/benefit', '/conditions', '/activation')
    scoped_conditions = []
    for term in f.get('condition_terms', []):
        term = dict(term); own = term.pop('scope', {})
        path = term.pop('path', '/conditions'); fragment = term.pop('fragment')
        if path not in allowed_paths: raise ValueError('public_rewards_term_path')
        obj = condition(term.pop('kind'), path, scope={**scope, **own}, fragment=fragment, **term)
        scoped_conditions.append((own, obj['id']))
    for term in f['terms']:
        term = dict(term); local = {**scope, **term.pop('scope', {})}; fragment = term.pop('fragment')
        path = term.pop('path', '/benefit')
        if path not in allowed_paths: raise ValueError('public_rewards_term_path')
        dependent = 'standalone_offer' in term
        if dependent and term.pop('standalone_offer') is not False:
            raise ValueError('public_rewards_standalone_override')
        obj = benefit(term.pop('kind'), path, scope=local, fragment=fragment, **term)
        if dependent: obj['standalone_offer'] = False
        linked = conditions + [ident for own, ident in scoped_conditions
                               if all(local.get(key) == value for key, value in own.items())]
        obj.update(condition_ids=linked, condition_linkage='full_owned_record_rules', remaining_record_rules_require_review=True)
    for i, value in enumerate(raw['codes']): code(value, '/codes/' + str(i), scope)
    n['quality']['level'] = 'structured_with_review'
    n['quality']['issues'].append('source_owned_reward_currency_and_audience_preserved')
    n['content_sha256'] = digest({k: v for k, v in n.items() if k != 'content_sha256'})
    validate_normalized(n)
    return n
