// Anonymous public Gorod observations. Installed as a standalone Node module on Mac.
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import { mkdtemp, rename, rm, writeFile } from 'node:fs/promises';
import { request as httpsRequest } from 'node:https';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { StringDecoder } from 'node:string_decoder';
import { setTimeout as sleep } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';

export const HOST = 'https://gorodtroika.ru';
export const ROOT = HOST + '/bonus-plus/coupons';
const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const BODY_LIMIT = 6_000_000;
const SNAPSHOT_LIMIT = 12_000_000;
const API_PAUSE_MS = 1500;
const DETAIL_PAUSE_MS = 5000;
const fields = (...names) => Object.fromEntries(names.map(name => [name, true]));
const PRESENCE_TYPES = Symbol('bounded presence strings');
const items = {elements: [{id: true, name: true}], hasMore: true, total: true};
const rate = fields('percent', 'amount');
const partnerFields = {
  partnerData: {...fields('id', 'name', 'categoriesAsText', 'specialConditions'), presenceType: PRESENCE_TYPES,
    howTo: {items: [{name: true}]}, bubbles: [fields('type', 'label')], rulesFile: {url: true}},
  partnerBonusesEarn: {hold: {description: true}, rulesFile: {url: true}, bonusValueType: true,
    bonusByLevel: [{level: fields('id', 'number', 'name'), ...rate, conditions: {'*': rate}}],
    bonusConditions: [fields('id', 'name')]},
  partnerBonusesSpend: fields('title', 'body', 'description', 'footnote'),
  partnerCouponsData: items,
};
const couponFields = {couponData: {
  ...fields('id', 'name', 'available', 'terms', 'endAt', 'couponEndAt', 'countdown'),
  price: {new: true, old: true, currencies: [true]}, howToAsList: [true],
  cashback: fields('text', 'currency'), message: fields('title', 'body'), address: {details: true},
  partner: fields('id', 'name', 'subtitle', 'available'),
}};

export function failure(reason, http_status) {
  return Object.assign(new Error(reason), {reason, ...(http_status === undefined ? {} : {http_status})});
}
function object(value) { return value !== null && typeof value === 'object' && !Array.isArray(value); }
function positive(value) { return Number.isSafeInteger(value) && value > 0; }
function shapeError(value, expected_type, field_path) {
  return Object.assign(failure('invalid_public_shape'), {field_path, expected_type,
    actual_type: value === null ? 'null' : (Array.isArray(value) ? 'array' : typeof value)});
}
function scope(value, schema, path = 'catalogue') {
  if (value === null) return null;
  if (schema === PRESENCE_TYPES) {
    if (!Array.isArray(value) || value.length > 16 || value.some(item =>
        typeof item !== 'string' || item.length < 1 || item.length > 100)) throw shapeError(value, 'string_array', path);
    return [...value];
  }
  if (schema === true) {
    if (!['string', 'number', 'boolean'].includes(typeof value) ||
        (typeof value === 'number' && !Number.isFinite(value)) ||
        (typeof value === 'string' && value.length > 400_000)) throw shapeError(value, 'scalar', path);
    return value;
  }
  if (Array.isArray(schema)) {
    if (!Array.isArray(value) || value.length > 2500) throw shapeError(value, 'array', path);
    return value.map(item => scope(item, schema[0], path + '[]'));
  }
  if (!object(value)) throw shapeError(value, 'object', path);
  const result = {};
  if (schema['*']) {
    for (const [key, item] of Object.entries(value)) {
      if (!/^[1-9]\d{0,14}$/.test(key)) throw shapeError(value, 'numeric_key_map', path);
      result[key] = scope(item, schema['*'], path + '.*');
    }
  } else {
    for (const [key, child] of Object.entries(schema)) {
      if (Object.hasOwn(value, key)) result[key] = scope(value[key], child, path + '.' + key);
    }
  }
  return result;
}
function detailURL(value) {
  let url;
  try { url = new URL(value); } catch { throw failure('invalid_url'); }
  const match = url.pathname.match(/^\/(partners|bonus-plus\/coupons)\/([1-9]\d{0,14})$/);
  if (url.origin !== HOST || url.username || url.password || url.search || url.hash || !match) {
    throw failure('invalid_url');
  }
  return {url: url.href, id: Number(match[2]), kind: match[1] === 'partners' ? 'partner' : 'coupon'};
}
function sameDocument(actual, expected) {
  try {
    const url = new URL(actual), target = new URL(expected);
    return url.origin === target.origin && url.pathname === target.pathname && !url.username && !url.password;
  } catch { return false; }
}
function challenge(raw) {
  return /captcha|g-recaptcha|cf-chl-|challenge-form|cf-turnstile|verify (?:that )?you are human|подтвердите.{0,30}(?:не робот|человек)/i.test(raw);
}
function retryAfter(headers) {
  if (!object(headers)) return {};
  const entry = Object.entries(headers).find(([key]) => key.toLowerCase() === 'retry-after');
  if (!entry) return {};
  const value = typeof entry[1] === 'string' ? entry[1].trim() : '';
  if (/^\d{1,10}$/.test(value) && Number(value) <= 2147483647) return {retry_after_seconds: Number(value)};
  if (/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(value)) {
    const date = new Date(value);
    if (Number.isFinite(date.getTime()) && date.toUTCString() === value) return {retry_after_at: date.toISOString()};
  }
  return {retry_after_unreviewed: true};
}
function publisherRefusal(response, resourceType) {
  try {
    const url = new URL(response.url);
    if (url.origin === HOST && [401, 403, 429].includes(response.status)) {
      return Object.assign(failure('http_refusal', response.status), retryAfter(response.headers), {response_path: url.pathname.slice(0, 200),
        resource_type: ['Document', 'Stylesheet', 'Image', 'Media', 'Font', 'Script', 'TextTrack', 'XHR', 'Fetch',
          'Prefetch', 'EventSource', 'WebSocket', 'Manifest', 'SignedExchange', 'Ping', 'CSPViolationReport',
          'Preflight', 'Other'].includes(resourceType) ? resourceType : 'Other'});
    }
  } catch { /* An unrelated malformed URL is not publisher evidence. */ }
  return undefined;
}
export function detailReceipt(url, raw, observed_at = new Date().toISOString()) {
  const identity = detailURL(url);
  if (Buffer.byteLength(raw) > BODY_LIMIT) throw failure('response_size_limit');
  const scripts = [...raw.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)]
    .filter(match => /(?:^|\s)id\s*=\s*(?:"__NEXT_DATA__"|'__NEXT_DATA__'|__NEXT_DATA__(?=\s|$))/i.test(match[1]));
  if (scripts.length !== 1) throw failure(challenge(raw) ? 'challenge' : 'missing_public_state');
  let value;
  try { value = JSON.parse(scripts[0][2]); } catch { throw failure('invalid_json'); }
  const store = value?.props?.pageProps?.initialStoreState?.[identity.kind + 'ViewStore'];
  if (!object(store)) throw shapeError(store, 'object', identity.kind + 'ViewStore');
  const data = scope(store, identity.kind === 'partner' ? partnerFields : couponFields, identity.kind + 'ViewStore');
  const card = data[identity.kind + 'Data'];
  if (!object(card) || card.id !== identity.id || typeof card.name !== 'string' || !card.name.trim()) {
    throw failure('detail_identity');
  }
  return {kind: identity.kind, url: identity.url, observed_at, http_status: 200,
    response_sha256: createHash('sha256').update(raw).digest('hex'), data};
}

function jsonURL(value) {
  let url;
  try { url = new URL(value); } catch { throw failure('invalid_url'); }
  if (url.origin !== HOST || url.username || url.password || url.hash) throw failure('invalid_url');
  const query = Object.fromEntries(url.searchParams), keys = [...url.searchParams.keys()];
  if (new Set(keys).size !== keys.length) throw failure('invalid_url');
  if (url.pathname === '/api/system/regions') {
    if (keys.length !== 1 || query.region_id !== '1') throw failure('invalid_url');
    return url;
  }
  const partner = url.pathname === '/api/bonus_plus/partners';
  if (!partner && url.pathname !== '/api/bonus_plus/coupons/partners') throw failure('invalid_url');
  const allowed = new Set(['limit', 'region_id', 'element_id', ...(partner ? ['spend_bonuses', 'search_id'] : [])]);
  if (keys.some(key => !allowed.has(key)) || query.limit !== (partner ? '30' : '10') ||
      !/^[1-9]\d{0,14}$/.test(query.region_id || '') || (partner && query.spend_bonuses !== '0') ||
      (query.element_id !== undefined && !/^[1-9]\d{0,14}$/.test(query.element_id)) ||
      (query.search_id !== undefined && (!query.element_id || !query.search_id || query.search_id.length > 1000 ||
        /[\x00-\x20\x7f]/.test(query.search_id)))) throw failure('invalid_url');
  return url;
}
function catalogueItems(value) {
  if (!Array.isArray(value) || value.length > 2500 || value.some(item =>
      !object(item) || !positive(item.id) || typeof item.name !== 'string' || !item.name.trim())) {
    throw failure('invalid_public_shape');
  }
  return value;
}
function couponInventory(value) {
  if (!object(value)) throw failure('invalid_public_shape');
  catalogueItems(value.elements);
  if (new Set(value.elements.map(item => item.id)).size !== value.elements.length ||
      typeof value.hasMore !== 'boolean' || (value.total !== undefined &&
      (!Number.isSafeInteger(value.total) || value.total < value.elements.length ||
       (!value.hasMore && value.total !== value.elements.length)))) throw failure('invalid_public_shape');
  return value;
}
export function jsonReceipt(url, raw, observed_at = new Date().toISOString()) {
  const target = jsonURL(url);
  if (Buffer.byteLength(raw) > BODY_LIMIT) throw failure('response_size_limit');
  let original;
  try { original = JSON.parse(raw); } catch { throw failure(challenge(raw) ? 'challenge' : 'invalid_json'); }
  const regions = target.pathname === '/api/system/regions';
  const groups = target.pathname.endsWith('/coupons/partners');
  const data = scope(original, regions ? {elements: [fields('id', 'name')]} : groups ?
    {elements: [{id: true, coupons: items}], hasMore: true} :
    {elements: [fields('id', 'name')], hasMore: true, searchId: true});
  if (!object(data) || !Array.isArray(data.elements) || data.elements.length > 2500) throw failure('invalid_public_shape');
  if (!regions && (typeof data.hasMore !== 'boolean' || (data.hasMore && !data.elements.length))) {
    throw failure('invalid_public_shape');
  }
  if (groups) {
    for (const group of data.elements) {
      if (!object(group) || (group.id !== undefined && !positive(group.id))) throw failure('invalid_public_shape');
      couponInventory(group.coupons);
    }
  } else catalogueItems(data.elements);
  if (data.searchId != null && (typeof data.searchId !== 'string' || data.searchId.length > 1000 ||
      /[\x00-\x20\x7f]/.test(data.searchId))) throw failure('invalid_public_shape');
  return {kind: 'json', url: target.href, observed_at, http_status: 200,
    response_sha256: createHash('sha256').update(raw).digest('hex'), data};
}
function transportReason(error) {
  return ({ECONNRESET: 'connection_reset', ECONNREFUSED: 'connection_refused', ENOTFOUND: 'dns_failure',
    EAI_AGAIN: 'dns_failure', ETIMEDOUT: 'request_timeout', ABORT_ERR: 'capture_cancelled',
    CERT_HAS_EXPIRED: 'tls_certificate', UNABLE_TO_VERIFY_LEAF_SIGNATURE: 'tls_certificate',
    DEPTH_ZERO_SELF_SIGNED_CERT: 'tls_certificate', ERR_TLS_CERT_ALTNAME_INVALID: 'tls_certificate',
    EPROTO: 'tls_failure'}[error?.code]) || 'transport_error';
}
export async function publicJSON(url, {timeout = 20000, signal, request = httpsRequest} = {}) {
  const target = jsonURL(url);
  if (signal?.aborted) throw failure('capture_cancelled');
  return new Promise((resolve, reject) => {
    let done = false, req;
    const timer = setTimeout(() => finish(failure('request_timeout')), timeout);
    function finish(error, receipt) {
      if (done) return;
      done = true; clearTimeout(timer);
      if (error) { req?.destroy(); reject(error); } else resolve(receipt);
    }
    // Stock HTTPS identity/TLS; no cookies, credentials, proxy, redirects or retry.
    req = request(target, {method: 'GET', signal}, response => {
      const status = response.statusCode;
      if (status !== 200) {
        response.destroy();
        finish(Object.assign(failure([401, 403, 429].includes(status) ? 'http_refusal' :
          (status >= 300 && status < 400 ? 'http_redirect' : 'http_error'), status), retryAfter(response.headers),
          {response_path: target.pathname, resource_type: 'Fetch'}));
        return;
      }
      const chunks = []; let bytes = 0;
      response.on('data', chunk => {
        if (done) return;
        bytes += chunk.length;
        if (bytes > BODY_LIMIT) { response.destroy(); finish(failure('response_size_limit')); return; }
        chunks.push(chunk);
      });
      response.once('aborted', () => finish(failure('connection_reset')));
      response.once('error', error => finish(failure(transportReason(error))));
      response.once('end', () => {
        if (done) return;
        try {
          const raw = new TextDecoder('utf-8', {fatal: true}).decode(Buffer.concat(chunks));
          finish(null, jsonReceipt(url, raw));
        } catch (error) { finish(error.reason ? error : failure('invalid_json')); }
      });
    });
    req.once('error', error => finish(failure(transportReason(error))));
    req.end();
  });
}
const compact = value => String(value || '').replace(/\s+/gu, ' ').trim();
function excludedCoupon(name) {
  // Keep the source's pre-read exclusions in sync with expansion_common.exclusion.
  // JavaScript \w/\b is ASCII; the explicit Unicode word set preserves Python's boundaries.
  const word = '[\\p{L}\\p{N}_]';
  return /лотере|лотерейн|казино|букмекер/iu.test(name) || new RegExp(
    'Деньги на любые цели|банковск' + word + '*\\s+карт|микрозайм|(?<!' + word + ')(?:займ|кредит|НПФ)(?!' + word + ')|' +
    'кредитн' + word + '*\\s+карт|оформ' + word + '*.{0,30}(?:кредит|карт)|образовательн' + word + '*\\s+кредит|' +
    'потребительск' + word + '*\\s+кредит|долгосрочн' + word + '*\\s+сбереж|СберКарт|детск' + word + '*\\s+карт', 'iu').test(name);
}
function fatal(error) {
  return error.stopCapture === true || ['http_refusal', 'challenge', 'capture_cancelled', 'capture_timeout', 'snapshot_size_limit',
    'browser_disconnected', 'browser_command_failed'].includes(error.reason);
}

export async function collectSnapshot(transport, {limit = 500, now = () => new Date().toISOString(),
  onCheckpoint = async () => {}, onDiagnostic = () => {}, signal} = {}) {
  if (!Number.isInteger(limit) || limit < 1 || limit > 2500) throw failure('invalid_limit');
  const snapshot = {schema_version: 1, source_url: ROOT, started_at: now(), completed_at: null,
    status: 'failed', responses: [], errors: []};
  const partners = new Map(), coupons = new Map(), pending = new Set(), received = new Set();
  let currentURL = ROOT, operation = 'capture';
  const checkpoint = async () => { snapshot.completed_at = now(); await onCheckpoint(snapshot); };
  const check = () => { if (signal?.aborted) throw failure('capture_cancelled'); };
  const recordError = (error, kind = operation, url = currentURL) => {
    snapshot.errors.push(safeError(error, kind, url, now()));
    onDiagnostic(error, kind, url);
  };
  async function read(kind, url) {
    currentURL = url; operation = kind; check();
    if (received.has(url) || snapshot.responses.length >= 6501) throw failure('receipt_limit');
    const receipt = await transport[kind === 'json' ? 'json' : 'detail'](url);
    if (receipt.kind !== kind || receipt.url !== url || receipt.http_status !== 200 ||
        !/^[a-f0-9]{64}$/.test(receipt.response_sha256)) throw failure('response_identity');
    if (Buffer.byteLength(JSON.stringify(snapshot)) + Buffer.byteLength(JSON.stringify(receipt)) > SNAPSHOT_LIMIT - 4000) {
      throw failure('snapshot_size_limit');
    }
    received.add(url); snapshot.responses.push(receipt); snapshot.status = 'partial';
    await checkpoint();
    check();
    return receipt.data;
  }
  const get = (path, params) => read('json', HOST + path + '?' + new URLSearchParams(params));
  function addCoupon(card, partnerID) {
    const previous = coupons.get(card.id);
    if (previous && compact(previous.name) !== compact(card.name)) throw failure('coupon_name_conflict');
    if (previous?.partner_id != null && partnerID != null && previous.partner_id !== partnerID) {
      throw failure('coupon_partner_conflict');
    }
    coupons.set(card.id, {id: card.id, name: card.name, partner_id: partnerID ?? previous?.partner_id});
  }
  let stopped = false;
  try {
    const regions = (await get('/api/system/regions', {region_id: 1})).elements;
    if (regions.length < 1 || regions.length > 30 || new Set(regions.map(r => r.id)).size !== regions.length) {
      throw failure('regions_inventory');
    }
    for (const region of regions) {
      let params = {limit: 30, spend_bonuses: 0, region_id: region.id}, finished = false;
      const seen = new Set();
      for (let page = 0; page < 100; page++) {
        const data = await get('/api/bonus_plus/partners', params);
        for (const item of data.elements) {
          if (seen.has(item.id)) throw failure('repeated_partner_page');
          seen.add(item.id);
          const previous = partners.get(item.id);
          if (previous && compact(previous.name) !== compact(item.name)) throw failure('region_name_conflict');
          if (!previous) partners.set(item.id, item);
        }
        if (!data.hasMore) { finished = true; break; }
        params = {...params, element_id: data.elements.at(-1).id};
        if (data.searchId) params.search_id = data.searchId;
      }
      if (!finished) throw failure('partner_page_bound');
    }
    if (!partners.size || partners.size > limit) throw failure('partner_limit');
    for (const region of regions) {
      let params = {limit: 10, region_id: region.id}, finished = false;
      const seen = new Set();
      for (let page = 0; page < 100; page++) {
        const data = await get('/api/bonus_plus/coupons/partners', params), ids = [];
        for (const group of data.elements) {
          if (group.id !== undefined) {
            if (seen.has(group.id)) throw failure('duplicate_coupon_group');
            seen.add(group.id); ids.push(group.id);
          }
          for (const card of group.coupons.elements) addCoupon(card, group.id);
          if (group.coupons.hasMore) pending.add(group.id);
        }
        if (!data.hasMore) { finished = true; break; }
        if (!ids.length) throw failure('group_cursor_missing');
        params = {...params, element_id: ids.at(-1)};
      }
      if (!finished) throw failure('coupon_group_bound');
    }
    for (const id of pending) {
      if (!positive(id)) throw failure('inner_inventory_without_partner');
      if (!partners.has(id)) partners.set(id, {id, name: null});
    }
    for (const [id, partner] of partners) {
      try {
        const store = await read('partner', HOST + '/partners/' + id);
        if (store.partnerData.id !== id || (partner.name && compact(partner.name) !== compact(store.partnerData.name))) {
          throw failure('partner_detail_drift');
        }
        const inner = store.partnerCouponsData;
        if (inner != null) {
          couponInventory(inner);
          if (inner.hasMore || (inner.total ?? inner.elements.length) !== inner.elements.length) {
            throw failure('inner_coupon_pagination_unresolved');
          }
          for (const card of inner.elements) {
            // The partner detail can expand/rename the short catalogue label.
            if (coupons.get(card.id)?.partner_id != null && coupons.get(card.id).partner_id !== id) {
              throw failure('coupon_partner_conflict');
            }
            coupons.set(card.id, {id: card.id, name: card.name, partner_id: id});
          }
        }
      } catch (error) {
        recordError(error);
        await checkpoint();
        if (fatal(error)) { stopped = true; break; }
      }
    }
    if (!stopped && coupons.size + partners.size > Math.min(limit, 2500)) throw failure('total_detail_limit');
    for (const [id, card] of coupons) {
      if (stopped) break;
      if (excludedCoupon(card.name)) continue;
      try {
        const {couponData} = await read('coupon', HOST + '/bonus-plus/coupons/' + id);
        if (couponData.id !== id || (card.partner_id != null && card.partner_id !== couponData.partner?.id)) {
          throw failure('coupon_detail_drift');
        }
      } catch (error) {
        recordError(error);
        await checkpoint();
        if (fatal(error)) { stopped = true; break; }
      }
    }
    check();
    if (!snapshot.errors.length) snapshot.status = 'complete';
  } catch (error) {
    recordError(error);
  }
  if (snapshot.errors.length) snapshot.status = snapshot.responses.length ? 'partial' : 'failed';
  await checkpoint();
  if (signal?.aborted && !snapshot.errors.some(error => error.reason === 'capture_cancelled')) {
    recordError(failure('capture_cancelled'), 'capture', ROOT);
    snapshot.status = snapshot.responses.length ? 'partial' : 'failed';
    await checkpoint();
  }
  return snapshot;
}

// The pipe/temporary-profile lifecycle matches the existing Wings/Mir collectors.
export class Browser {
  constructor(child) {
    this.child = child; this.sequence = 0; this.pending = new Map(); this.onEvent = () => {};
    let buffer = '';
    const decoder = new StringDecoder('utf8');
    child.stdio[4].on('data', chunk => {
      buffer += decoder.write(chunk);
      if (buffer.length > BODY_LIMIT * 3) { this.disconnect(); return; }
      let end;
      while ((end = buffer.indexOf('\0')) >= 0) {
        let message;
        try { message = JSON.parse(buffer.slice(0, end)); } catch { this.disconnect(); return; }
        buffer = buffer.slice(end + 1);
        if (message.id !== undefined) {
          this.pending.get(message.id)?.(message); this.pending.delete(message.id);
        } else {
          if (message.method === 'Network.responseReceived') this.denied ||= publisherRefusal(message.params.response, message.params.type);
          this.onEvent(message);
        }
      }
    });
    child.stdio[3].on('error', () => this.disconnect());
    child.once('error', () => this.disconnect());
    child.once('exit', () => this.disconnect());
  }
  disconnect() {
    this.closed = true;
    for (const callback of this.pending.values()) callback({error: true});
    this.pending.clear();
  }
  call(method, params = {}, sessionId = this.session) {
    if (this.closed || this.child.stdio[3].destroyed) return Promise.reject(Object.assign(failure('browser_disconnected'), {method}));
    if (this.denied && method === 'Page.navigate') return Promise.reject(this.denied);
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id); reject(Object.assign(failure('browser_timeout'), {method}));
      }, 12000);
      this.pending.set(id, message => {
        clearTimeout(timer);
        if (message.error) reject(Object.assign(failure('browser_command_failed'), {
          method, cdp_code: message.error.code, cdp_message: message.error.message,
        })); else resolve(message.result);
      });
      this.child.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
    });
  }
}

async function navigateDetail(browser, url, {timeout = 40000, signal} = {}) {
  detailURL(url);
  if (signal?.aborted) throw failure('capture_cancelled');
  if (browser.denied) throw browser.denied;
  const {frameTree} = await browser.call('Page.getFrameTree');
  const frame = frameTree.frame.id, responses = new Map(), ready = [];
  let denied, documents = 0, observedFailure;
  browser.onEvent = ({sessionId, method, params}) => {
    if (sessionId !== browser.session) return;
    if (method === 'Network.responseReceived') {
      browser.denied ||= publisherRefusal(params.response, params.type);
      denied ||= browser.denied;
    }
    if (method === 'Network.requestWillBeSent' && params.type === 'Document' && params.frameId === frame) {
      documents++;
      if (documents > 5) denied ||= failure('navigation_limit');
      if (!sameDocument(params.request.url, url)) denied ||= failure('unexpected_navigation');
      responses.set(params.requestId, null);
    }
    if (method === 'Network.responseReceived' && responses.has(params.requestId)) {
      const response = params.response;
      if (!sameDocument(response.url, url)) denied ||= failure('unexpected_navigation');
      if (response.status !== 200) denied ||= failure('http_error', response.status);
      responses.set(params.requestId, response);
    }
    if (method === 'Network.loadingFinished' && responses.get(params.requestId)) {
      if (params.encodedDataLength > BODY_LIMIT) denied ||= failure('response_size_limit');
      ready.push(params.requestId);
    }
    if (method === 'Network.loadingFailed' && responses.has(params.requestId) && !params.canceled) {
      denied ||= failure('browser_network_error');
    }
  };
  try {
    await browser.call('Network.enable', {maxResourceBufferSize: BODY_LIMIT, maxTotalBufferSize: BODY_LIMIT * 2});
    if (signal?.aborted) throw failure('capture_cancelled');
    const result = await browser.call('Page.navigate', {url});
    if (result.errorText) throw failure('browser_network_error');
    const until = Date.now() + timeout;
    while (Date.now() < until) {
      if (denied) throw denied;
      if (signal?.aborted) throw failure('capture_cancelled');
      while (ready.length) {
        const requestId = ready.shift();
        let body;
        try { body = await browser.call('Network.getResponseBody', {requestId}); }
        catch (error) {
          // A normal publisher cookie redirect can evict its intermediate body.
          // Wait for a later document within the same navigation/time bounds;
          // never re-request, fabricate the body or suppress other CDP errors.
          if (error.method === 'Network.getResponseBody' && error.cdp_code === -32000 &&
              error.cdp_message === 'No resource with given identifier found') continue;
          throw error;
        }
        const raw = body.base64Encoded ? Buffer.from(body.body, 'base64').toString('utf8') : body.body;
        if (denied) throw denied;
        let receipt;
        try { receipt = detailReceipt(url, raw); }
        catch (error) {
          if (error.reason === 'missing_public_state') continue;
          throw error;
        }
        const page = await browser.call('Page.getFrameTree');
        if (denied || browser.denied) throw denied || browser.denied;
        if (signal?.aborted) throw failure('capture_cancelled');
        if (!sameDocument(page.frameTree.frame.url, url)) throw failure('unexpected_navigation');
        return {receipt, frame: page.frameTree.frame};
      }
      await sleep(100);
    }
    throw failure('detail_timeout');
  } catch (error) {
    observedFailure = error;
    throw error;
  } finally {
    browser.onEvent = () => {};
    await browser.call('Page.stopLoading').catch(() => {});
    if (!observedFailure) {
      if (browser.denied) throw browser.denied;
      if (signal?.aborted) throw failure('capture_cancelled');
    }
  }
}

// Executed in the publisher's ordinary disposable-browser context. It drains
// one bounded HTML response without executing that document's frontend. The
// returned value is control metadata only; evidence comes from CDP below.
async function fetchHTML({url, limit, timeout, token}) {
  if (location.origin !== new URL(url).origin) return {ok: false, reason: 'unexpected_navigation'};
  if (globalThis.__loyaltyGorodHTML) return {ok: false, reason: 'browser_network_error'};
  const controller = new AbortController();
  let stopped;
  const state = {token, cancel() { stopped = 'capture_cancelled'; controller.abort(); }};
  globalThis.__loyaltyGorodHTML = state;
  const timer = setTimeout(() => { stopped = 'request_timeout'; controller.abort(); }, timeout);
  try {
    const response = await fetch(url, {mode: 'same-origin', credentials: 'same-origin',
      redirect: 'error', cache: 'no-store', signal: controller.signal});
    if (response.redirected || response.url !== url) return {ok: false, reason: 'unexpected_navigation'};
    if (response.status !== 200) return {ok: false,
      reason: [401, 403, 429].includes(response.status) ? 'http_refusal' : 'http_error', http_status: response.status};
    const reader = response.body?.getReader();
    if (!reader) return {ok: false, reason: 'browser_network_error'};
    let bytes = 0;
    while (true) {
      const {done, value} = await reader.read();
      if (done) return {ok: true, bytes};
      bytes += value.byteLength;
      if (bytes > limit) { controller.abort(); return {ok: false, reason: 'response_size_limit'}; }
    }
  } catch {
    return {ok: false, reason: stopped || 'browser_network_error'};
  } finally {
    clearTimeout(timer);
    if (globalThis.__loyaltyGorodHTML === state) delete globalThis.__loyaltyGorodHTML;
  }
}

async function fetchDetail(browser, url, {timeout = 40000, signal} = {}) {
  const until = Date.now() + timeout, bootstrap = browser.detailDocument;
  let requestId, response, finished = false, denied, submitted = false, abortCall, observedFailure;
  const token = String(browser.htmlSequence = (browser.htmlSequence || 0) + 1);
  const guard = () => {
    if (browser.denied || denied) throw browser.denied || denied;
    if (signal?.aborted) throw failure('capture_cancelled');
  };
  const abort = () => {
    if (submitted && !abortCall) abortCall = browser.call('Runtime.evaluate', {
      expression: 'globalThis.__loyaltyGorodHTML?.token === ' + JSON.stringify(token) +
        ' && globalThis.__loyaltyGorodHTML.cancel()', returnByValue: true,
    }).catch(() => {});
    return abortCall;
  };
  guard();
  const {frameTree} = await browser.call('Page.getFrameTree');
  if (frameTree.frame.id !== bootstrap.id || !sameDocument(frameTree.frame.url, bootstrap.url)) {
    throw failure('unexpected_navigation');
  }
  browser.onEvent = ({sessionId, method, params}) => {
    if (sessionId !== browser.session) return;
    if (method === 'Network.responseReceived') browser.denied ||= publisherRefusal(params.response, params.type);
    if (method === 'Network.requestWillBeSent') {
      if (params.type === 'Document' && params.frameId === bootstrap.id) denied ||= failure('unexpected_navigation');
      if (requestId && params.requestId === requestId) denied ||= failure('http_redirect', params.redirectResponse?.status);
      else if (submitted && params.type === 'Fetch' && params.frameId === bootstrap.id &&
          params.request.url === url && params.request.method === 'GET') {
        if (requestId) denied ||= failure('response_identity');
        else requestId = params.requestId;
      }
    }
    if (requestId && params.requestId === requestId) {
      if (method === 'Network.responseReceived') {
        response = params.response;
        if (params.type !== 'Fetch' || response.url !== url) denied ||= failure('unexpected_navigation');
        if (response.status !== 200) denied ||= failure(response.status >= 300 && response.status < 400 ?
          'http_redirect' : 'http_error', response.status);
      }
      if (method === 'Network.loadingFinished') {
        if (params.encodedDataLength > BODY_LIMIT) denied ||= failure('response_size_limit');
        finished = true;
      }
      if (method === 'Network.loadingFailed' && !params.canceled) denied ||= failure('browser_network_error');
    }
    if (browser.denied || denied) abort();
  };
  signal?.addEventListener('abort', abort, {once: true});
  try {
    await browser.call('Network.enable', {maxResourceBufferSize: BODY_LIMIT, maxTotalBufferSize: BODY_LIMIT * 2});
    guard();
    if (Date.now() >= until) throw failure('detail_timeout');
    const params = {url, limit: BODY_LIMIT, timeout: Math.min(9000, until - Date.now()), token};
    // Nothing awaited between the final refusal/cancellation check and fetch.
    guard();
    submitted = true;
    const result = await browser.call('Runtime.evaluate', {
      expression: '(' + fetchHTML.toString() + ')(' + JSON.stringify(params) + ')',
      returnByValue: true, awaitPromise: true,
    });
    guard();
    const state = result.result?.value;
    if (result.exceptionDetails || !object(state) || typeof state.ok !== 'boolean') {
      throw Object.assign(failure('browser_command_failed'), {method: 'Runtime.evaluate'});
    }
    if (!state.ok) {
      const reasons = ['unexpected_navigation', 'browser_network_error', 'http_error', 'http_refusal',
        'capture_cancelled', 'request_timeout', 'response_size_limit'];
      throw failure(reasons.includes(state.reason) ? state.reason : 'browser_network_error',
        Number.isInteger(state.http_status) && state.http_status >= 100 && state.http_status <= 599 ? state.http_status : undefined);
    }
    if (!Number.isSafeInteger(state.bytes) || state.bytes < 0 || state.bytes > BODY_LIMIT) throw failure('response_size_limit');
    while (!finished && Date.now() < until) { guard(); await sleep(20); }
    guard();
    if (!requestId || !response || !finished) throw failure('detail_timeout');
    const body = await browser.call('Network.getResponseBody', {requestId});
    guard();
    const raw = body.base64Encoded ? Buffer.from(body.body, 'base64').toString('utf8') : body.body;
    const receipt = detailReceipt(url, raw);
    const page = await browser.call('Page.getFrameTree');
    guard();
    if (page.frameTree.frame.id !== bootstrap.id || !sameDocument(page.frameTree.frame.url, bootstrap.url)) {
      throw failure('unexpected_navigation');
    }
    return receipt;
  } catch (error) {
    observedFailure = browser.denied || denied || (signal?.aborted ? failure('capture_cancelled') : error);
    throw observedFailure;
  } finally {
    signal?.removeEventListener('abort', abort);
    if (observedFailure) await abort();
    browser.onEvent = () => {};
    await browser.call('Page.stopLoading').catch(() => {});
    if (!observedFailure) guard();
  }
}

export async function readDetail(browser, url, options = {}) {
  detailURL(url);
  try {
    if (browser.detailDocument) return await fetchDetail(browser, url, options);
    const {receipt, frame} = await navigateDetail(browser, url, options);
    browser.detailDocument = {id: frame.id, url};
    return receipt;
  } catch (error) {
    // One bad card shape may leave useful neighbours. A transport/challenge
    // failure stops the traversal instead of repeating it for every next URL.
    if (!['invalid_public_shape', 'invalid_json', 'detail_identity'].includes(error.reason)) error.stopCapture = true;
    throw error;
  }
}

async function withBrowser(action) {
  const profile = await mkdtemp(join(tmpdir(), 'loyalty-gorod-'));
  const chrome = spawn(CHROME, ['--user-data-dir=' + profile, '--remote-debugging-pipe', '--no-first-run',
    '--no-default-browser-check', '--no-startup-window'], {stdio: ['ignore', 'ignore', 'pipe', 'pipe', 'pipe']});
  let chromeStderr = '';
  const decoder = new StringDecoder('utf8');
  chrome.stderr.on('data', chunk => { chromeStderr = (chromeStderr + decoder.write(chunk)).slice(-16000); });
  const exit = once(chrome, 'close').catch(() => {});
  const browser = new Browser(chrome);
  let observedFailure;
  try {
    const bootstrap = await browser.call('Target.createTarget', {url: 'about:blank',
      newWindow: true, windowState: 'minimized', background: true, focus: false});
    const {targetId} = await browser.call('Target.createTarget', {url: 'about:blank', hidden: true, background: true});
    const {sessionId} = await browser.call('Target.attachToTarget', {targetId, flatten: true});
    browser.session = sessionId;
    await browser.call('Target.closeTarget', {targetId: bootstrap.targetId});
    return await action(browser);
  } catch (error) {
    observedFailure = error;
    error.chrome_stderr_tail = chromeStderr;
    throw error;
  } finally {
    await browser.call('Browser.close').catch(() => {});
    if (chrome.exitCode === null) {
      const term = setTimeout(() => chrome.kill(), 3000), kill = setTimeout(() => chrome.kill('SIGKILL'), 6000);
      try { await exit; } finally { clearTimeout(term); clearTimeout(kill); }
    }
    await rm(profile, {recursive: true, force: true, maxRetries: 3});
    if (!observedFailure && browser.denied) throw browser.denied;
  }
}
async function writeJSON(path, value, {signal} = {}) {
  if (signal?.aborted) throw failure('capture_cancelled');
  const data = JSON.stringify(value);
  if (Buffer.byteLength(data) > SNAPSHOT_LIMIT) throw failure('snapshot_size_limit');
  const dir = await mkdtemp(join(dirname(resolve(path)), '.gorod-output-'));
  try {
    await writeFile(join(dir, 'snapshot.json'), data, {mode: 0o600});
    if (signal?.aborted) throw failure('capture_cancelled');
    await rename(join(dir, 'snapshot.json'), path);
  } finally { await rm(dir, {recursive: true, force: true}); }
}
export async function saveCapture(path, snapshot, {signal} = {}) {
  try {
    if (signal?.aborted) throw failure('capture_cancelled');
    await writeJSON(path + '.partial', snapshot);
    if (snapshot.status !== 'complete' || snapshot.errors.length) return false;
    await writeJSON(path, snapshot, {signal});
    return true;
  } catch (error) {
    if (error.reason !== 'capture_cancelled') throw error;
    snapshot.errors.push(safeError(error, 'capture', ROOT));
    snapshot.status = snapshot.responses.length ? 'partial' : 'failed';
    snapshot.completed_at = new Date().toISOString();
    await writeJSON(path + '.partial', snapshot);
    return false;
  }
}
export function errorDiagnostic(error) {
  return {reason: error.reason || 'capture_error',
    ...(Number.isInteger(error.http_status) ? {http_status: error.http_status} : {}),
    ...(typeof error.response_path === 'string' ? {response_path: error.response_path, resource_type: error.resource_type} : {}),
    ...(Number.isInteger(error.retry_after_seconds) ? {retry_after_seconds: error.retry_after_seconds} : {}),
    ...(typeof error.retry_after_at === 'string' ? {retry_after_at: error.retry_after_at} : {}),
    ...(error.retry_after_unreviewed === true ? {retry_after_unreviewed: true} : {}),
    ...(typeof error.field_path === 'string' ? {field_path: error.field_path.slice(0, 200),
      expected_type: error.expected_type, actual_type: error.actual_type} : {}),
    ...(typeof error.method === 'string' ? {method: error.method} : {}),
    ...(Number.isInteger(error.cdp_code) ? {cdp_code: error.cdp_code} : {}),
    ...(typeof error.cdp_message === 'string' ? {cdp_message: error.cdp_message.split(/[\r\n]/, 1)[0]
      .replace(/https?:\/\/[^\s"'<>]+/g, '[url]').slice(0, 300)} : {}),
    ...(typeof error.chrome_stderr_tail === 'string' && error.chrome_stderr_tail ? {
      chrome_stderr_tail: error.chrome_stderr_tail.replace(/https?:\/\/[^\s"'<>]+/g, '[url]')
        .replace(/\/Users\/[^/\s]+/g, '/Users/[user]').slice(-4000),
    } : {}),
  };
}
function safeError(error, operation, url, observed_at = new Date().toISOString()) {
  return {operation, request_path: new URL(url).pathname, reason: error.reason || 'capture_error',
    ...(Number.isInteger(error.http_status) ? {http_status: error.http_status} : {}), observed_at};
}
export async function smokeDetails(urls) {
  if (!Array.isArray(urls) || urls.length !== 2) throw failure('smoke_requires_two_details');
  urls.forEach(detailURL);
  const snapshot = {schema_version: 1, source_url: ROOT, started_at: new Date().toISOString(),
    completed_at: null, status: 'partial', responses: [], errors: []};
  await withBrowser(async browser => {
    for (const url of urls) {
      try { snapshot.responses.push(await readDetail(browser, url)); }
      catch (error) {
        console.error(JSON.stringify({event: 'browser_error', ...errorDiagnostic(error)}));
        snapshot.errors.push(safeError(error, detailURL(url).kind, url)); break;
      }
    }
  });
  snapshot.completed_at = new Date().toISOString();
  return snapshot;
}
async function capture(output) {
  const controller = new AbortController();
  const stop = () => controller.abort();
  const timer = setTimeout(stop, 3300_000);
  process.once('SIGINT', stop); process.once('SIGTERM', stop);
  let latest;
  try {
    const snapshot = await withBrowser(async browser => collectSnapshot({
      json: async url => { await sleep(API_PAUSE_MS); return publicJSON(url, {signal: controller.signal}); },
      detail: async url => { await sleep(DETAIL_PAUSE_MS); return readDetail(browser, url, {signal: controller.signal}); },
    }, {signal: controller.signal, onDiagnostic: (error, operation, url) => {
      console.error(JSON.stringify({event: 'capture_error', operation, request_path: new URL(url).pathname,
        ...errorDiagnostic(error)}));
    }, onCheckpoint: async snapshot => {
      latest = snapshot; await writeJSON(output + '.partial', snapshot);
    }}));
    if (!await saveCapture(output, snapshot, {signal: controller.signal})) process.exitCode = 1;
    console.log(JSON.stringify({status: snapshot.status, responses: snapshot.responses.length,
      errors: snapshot.errors, completed_at: snapshot.completed_at}));
  } catch (error) {
    console.error(JSON.stringify({event: 'capture_error', ...errorDiagnostic(error)}));
    const now = new Date().toISOString();
    latest ||= {schema_version: 1, source_url: ROOT, started_at: now,
      completed_at: now, status: 'failed', responses: [], errors: []};
    latest.errors.push(safeError(error, 'capture', ROOT));
    latest.completed_at = new Date().toISOString();
    latest.status = latest.responses.length ? 'partial' : 'failed';
    await writeJSON(output + '.partial', latest);
    process.exitCode = 1;
  } finally {
    clearTimeout(timer);
    process.removeListener('SIGINT', stop); process.removeListener('SIGTERM', stop);
  }
}
async function main(args) {
  if (args.length === 1 && !args[0].startsWith('--')) return capture(args[0]);
  if (args.length === 6 && args[0] === '--detail' && args[2] === '--detail' && args[4] === '--out') {
    const snapshot = await smokeDetails([args[1], args[3]]);
    await writeJSON(args[5], snapshot);
    console.log(JSON.stringify({mode: 'detail_smoke', responses: snapshot.responses.length, errors: snapshot.errors}));
    if (snapshot.errors.length) process.exitCode = 1;
    return;
  }
  throw failure('invalid_arguments');
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  main(process.argv.slice(2)).catch(error => {
    console.error(JSON.stringify({event: 'capture_error', ...errorDiagnostic(error)}));
    process.exitCode = 1;
  });
}
