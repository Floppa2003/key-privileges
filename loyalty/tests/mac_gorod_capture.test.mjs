import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { test } from 'node:test';
import { createContext, runInContext } from 'node:vm';

const script = new URL('../mac_gorod_capture.mjs', import.meta.url);
assert.ok(existsSync(script), 'standalone Gorod capture is not implemented');
const { detailReceipt, readDetail, collectSnapshot, jsonReceipt, Browser, errorDiagnostic,
  publicJSON, saveCapture } = await import(script);
const HOST = 'https://gorodtroika.ru';
const DETAIL_URL = HOST + '/partners/256';
const partner = {
  partnerData: {id: 256, name: 'Партнёр', howTo: {items: [{name: 'Открыть сайт', token: 'secret'}], session: 'secret'},
    rulesFile: {url: 'https://example.test/rules.pdf', token: 'secret'},
    bubbles: [{type: 'spend_bonuses', label: 'Списание: до 10%', private: 'secret'}], contact: 'secret'},
  partnerBonusesEarn: {bonusByLevel: [{level: {id: 1, number: 1, name: 'Первый', account: 'secret'},
    conditions: {'4': {percent: 5, personal: 'secret'}}, token: 'secret'}],
    bonusConditions: [{id: 4, name: 'Онлайн', profile: 'secret'}], session: 'secret'},
  partnerBonusesSpend: {title: 'Условия', body: 'Публичные условия', session: 'secret'},
  partnerCouponsData: {elements: [{id: 101, name: 'Купон', redemptionCode: 'secret'}], hasMore: false, total: 1,
    session: 'secret'},
  session: {token: 'secret'},
};
function html(store, key = 'partnerViewStore') {
  return '<html><script id="__NEXT_DATA__" type="application/json">' + JSON.stringify({
    props: {pageProps: {initialStoreState: {[key]: store, authStore: {token: 'secret'}}}},
  }) + '</script></html>';
}

test('detail receipt preserves original body hash but strips private nested state', () => {
  const raw = html(partner);
  const row = detailReceipt(DETAIL_URL, raw, '2026-12-15T08:00:01.000Z');
  assert.equal(row.response_sha256, createHash('sha256').update(raw).digest('hex'));
  assert.equal(row.url, DETAIL_URL);
  assert.equal(row.kind, 'partner');
  assert.equal(row.observed_at, '2026-12-15T08:00:01.000Z');
  assert.deepEqual(row.data.partnerData.howTo, {items: [{name: 'Открыть сайт'}]});
  assert.deepEqual(row.data.partnerBonusesEarn.bonusByLevel, [{
    level: {id: 1, number: 1, name: 'Первый'}, conditions: {'4': {percent: 5}},
  }]);
  assert.deepEqual(row.data.partnerCouponsData,
    {elements: [{id: 101, name: 'Купон'}], hasMore: false, total: 1});
  assert.equal(JSON.stringify(row).includes('secret'), false);
});

test('detail receipt rejects a different card identity and a challenge document', () => {
  assert.throws(() => detailReceipt(HOST + '/partners/257', html(partner)), {reason: 'detail_identity'});
  assert.throws(() => detailReceipt(DETAIL_URL, '<h1>Проверка CAPTCHA</h1>'), {reason: 'challenge'});
  assert.throws(() => detailReceipt('https://other.test/partners/256', html(partner)), {reason: 'invalid_url'});
});

test('unexpected public field type reports its known schema path without values or private keys', () => {
  const data = structuredClone(partner);
  data.partnerData.presenceType = {privateSecret: 'never print this'};
  assert.throws(() => detailReceipt(DETAIL_URL, html(data)), error => {
    const diagnostic = errorDiagnostic(error);
    assert.equal(diagnostic.field_path, 'partnerViewStore.partnerData.presenceType');
    assert.equal(diagnostic.expected_type, 'string_array');
    assert.equal(diagnostic.actual_type, 'object');
    assert.equal(JSON.stringify(diagnostic).includes('privateSecret'), false);
    assert.equal(JSON.stringify(diagnostic).includes('never print this'), false);
    return true;
  });
});

test('observed offline and online presence arrays survive while nested private state remains excluded', async () => {
  for (const [file, native, expected] of [
    ['./fixtures/reconciled/gorod_coupon_discounts_20261114.json', 'partner:3240', ['online']],
    ['./fixtures_live/observed-owned-bonus-followup-20261114.json', 'partner:256', ['offline']],
  ]) {
    const path = file.includes('fixtures_live') ? new URL('../tests/fixtures_live/' + file.split('/').at(-1), import.meta.url) : new URL(file, import.meta.url);
    const fixture = JSON.parse(await readFile(path));
    const evidence = fixture.records.find(row => row.evidence?.native === native).evidence;
    const store = {partnerData: evidence.data.partner, partnerBonusesEarn: evidence.data.earn,
      partnerBonusesSpend: evidence.data.spend};
    const receipt = detailReceipt(evidence.url, html(store));
    assert.deepEqual(receipt.data.partnerData.presenceType, expected);
    assert.ok(!('openerBtn' in (receipt.data.partnerData.howTo || {})));
  }
  for (const value of [[{token: 'secret'}], [true], [1], [null], [''], ['a'.repeat(101)], Array(17).fill('online')]) {
    const store = structuredClone(partner); store.partnerData.presenceType = value;
    assert.throws(() => detailReceipt(DETAIL_URL, html(store)), {reason: 'invalid_public_shape'});
  }
});

class Page {
  constructor(documents) { this.documents = documents; this.bodies = new Map(); this.onEvent = () => {}; this.session = 'page'; }
  event(method, params) { this.onEvent({sessionId: this.session, method, params}); }
  async call(method, params = {}) {
    if (method === 'Page.getFrameTree') return {frameTree: {frame: {id: 'main', url: this.current || 'about:blank'}}};
    if (method === 'Network.enable' || method === 'Page.enable' || method === 'Page.stopLoading') return {};
    if (method === 'Network.getResponseBody') return {body: this.bodies.get(params.requestId), base64Encoded: false};
    assert.equal(method, 'Page.navigate');
    for (const [i, doc] of this.documents.entries()) {
      const requestId = 'doc-' + i;
      this.current = doc.url || params.url;
      this.bodies.set(requestId, doc.body);
      this.event('Network.requestWillBeSent', {requestId, frameId: 'main', type: 'Document',
        request: {url: this.current, method: 'GET'}});
      this.event('Network.responseReceived', {requestId, frameId: 'main', type: 'Document',
        response: {url: this.current, status: doc.status || 200}});
      this.event('Network.loadingFinished', {requestId, encodedDataLength: Buffer.byteLength(doc.body || '')});
    }
    return {frameId: 'main'};
  }
}

test('ordinary browser navigation accepts final same-path document after publisher cookie redirect', async () => {
  const raw = html(partner);
  const page = new Page([
    {body: '<script>document.cookie="consent_waf=1"; document.location.search="consent=1"</script>'},
    {url: DETAIL_URL + '?consent=1', body: raw},
  ]);
  const row = await readDetail(page, DETAIL_URL, {timeout: 100});
  assert.equal(row.url, DETAIL_URL);
  assert.equal(row.response_sha256, createHash('sha256').update(raw).digest('hex'));
  assert.equal(JSON.stringify(row).includes('consent'), false);
});

test('an evicted intermediate cookie document cannot hide the final original response', async () => {
  class EvictedPage extends Page {
    async call(method, params = {}) {
      if (method === 'Network.getResponseBody' && params.requestId === 'doc-0') throw Object.assign(new Error('browser_command_failed'), {
        reason: 'browser_command_failed', method, cdp_code: -32000, cdp_message: 'No resource with given identifier found',
      });
      return super.call(method, params);
    }
  }
  const raw = html(partner);
  const page = new EvictedPage([
    {body: '<script>document.location.search="consent=1"</script>'}, {url: DETAIL_URL + '?consent=1', body: raw},
  ]);
  const row = await readDetail(page, DETAIL_URL, {timeout: 100});
  assert.equal(row.response_sha256, createHash('sha256').update(raw).digest('hex'));
  assert.equal(row.url, DETAIL_URL);
  const missingFinal = new EvictedPage([{body: '<script>document.location.search="consent=1"</script>'}]);
  await assert.rejects(readDetail(missingFinal, DETAIL_URL, {timeout: 20}), {reason: 'detail_timeout'});
});

test('unrelated CDP failure is never swallowed as an evicted response', async () => {
  const page = new Page([{body: html(partner)}]), original = page.call.bind(page);
  page.call = async (method, params) => {
    if (method === 'Network.getResponseBody') throw Object.assign(new Error('browser_command_failed'), {
      reason: 'browser_command_failed', method, cdp_code: -32000, cdp_message: 'Session unavailable',
    });
    return original(method, params);
  };
  await assert.rejects(readDetail(page, DETAIL_URL, {timeout: 100}), {reason: 'browser_command_failed'});
});

test('known HTTP refusal stops before accepting a later success', async () => {
  for (const status of [403, 429]) {
    const page = new Page([{status, body: 'Denied'}, {body: html(partner)}]);
    await assert.rejects(readDetail(page, DETAIL_URL, {timeout: 100}), {reason: 'http_refusal', http_status: status});
  }
});

test('a late publisher refusal observed while checking the final frame invalidates its receipt', async () => {
  const page = new Page([{body: html(partner)}]), original = page.call.bind(page);
  let frameChecks = 0;
  page.call = async (method, params) => {
    if (method === 'Page.getFrameTree' && ++frameChecks === 2) page.event('Network.responseReceived', {
      requestId: 'publisher-api', type: 'Fetch', response: {url: HOST + '/api/public', status: 403},
    });
    return original(method, params);
  };
  await assert.rejects(readDetail(page, DETAIL_URL, {timeout: 100}), {reason: 'http_refusal', http_status: 403});
});

test('CDP failures keep method and bounded redacted diagnostics outside public receipt', async () => {
  const child = new EventEmitter();
  child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const browser = new Browser(child);
  child.stdio[3].once('data', data => {
    const request = JSON.parse(data.toString().slice(0, -1));
    child.stdio[4].write(JSON.stringify({id: request.id, error: {code: -32000,
      message: 'No resource with given identifier found https://private.test/?token=secret\nCall log: secret'}}) + '\0');
  });
  await assert.rejects(browser.call('Network.getResponseBody', {requestId: 'old'}), error => {
    const diagnostic = errorDiagnostic(error);
    assert.equal(diagnostic.method, 'Network.getResponseBody');
    assert.equal(diagnostic.cdp_code, -32000);
    assert.equal(diagnostic.cdp_message, 'No resource with given identifier found [url]');
    assert.equal(JSON.stringify(diagnostic).includes('secret'), false);
    return true;
  });
});

test('a timed-out browser command retains the exact failed method for private diagnostics', async t => {
  const child = new EventEmitter();
  child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const browser = new Browser(child);
  t.mock.method(globalThis, 'setTimeout', callback => { queueMicrotask(callback); return 0; });
  await assert.rejects(browser.call('Target.createTarget', {url: 'about:blank'}), error => {
    assert.equal(error.reason, 'browser_timeout');
    assert.equal(errorDiagnostic(error).method, 'Target.createTarget');
    return true;
  });
});

test('private Chrome diagnostics are bounded and redact URLs and local user names', () => {
  const diagnostic = errorDiagnostic({reason: 'browser_timeout', method: 'Target.createTarget',
    chrome_stderr_tail: 'x'.repeat(20000) + '\nChrome /Users/privateuser/profile failed https://example.test/?token=secret'});
  assert.ok(diagnostic.chrome_stderr_tail.length <= 4000);
  assert.ok(diagnostic.chrome_stderr_tail.includes('/Users/[user]/profile'));
  assert.equal(diagnostic.chrome_stderr_tail.includes('privateuser'), false);
  assert.equal(diagnostic.chrome_stderr_tail.includes('secret'), false);
});

test('publisher refusal remains effective between details before another navigation', async () => {
  const child = new EventEmitter();
  child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const browser = new Browser(child);
  child.stdio[3].on('data', data => {
    const request = JSON.parse(data.toString().slice(0, -1));
    child.stdio[4].write(JSON.stringify({id: request.id, result: {}}) + '\0');
  });
  child.stdio[4].write(JSON.stringify({sessionId: 'page', method: 'Network.responseReceived', params: {
    requestId: 'late-api', response: {url: HOST + '/api/public', status: 429},
  }}) + '\0');
  await assert.rejects(browser.call('Page.navigate', {url: DETAIL_URL}), {reason: 'http_refusal', http_status: 429});
});

test('a publisher refusal during page cleanup invalidates the otherwise successful detail', async () => {
  const child = new EventEmitter();
  child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const browser = new Browser(child); browser.session = 'page';
  const emit = (method, params) => child.stdio[4].write(JSON.stringify({sessionId: 'page', method, params}) + '\0');
  let current = 'about:blank';
  child.stdio[3].on('data', data => {
    const request = JSON.parse(data.toString().slice(0, -1));
    queueMicrotask(() => {
      let result = {};
      if (request.method === 'Page.getFrameTree') result = {frameTree: {frame: {id: 'main', url: current}}};
      if (request.method === 'Network.getResponseBody') result = {body: html(partner), base64Encoded: false};
      if (request.method === 'Page.navigate') {
        current = request.params.url;
        emit('Network.requestWillBeSent', {requestId: 'document', frameId: 'main', type: 'Document', request: {url: current, method: 'GET'}});
        emit('Network.responseReceived', {requestId: 'document', frameId: 'main', type: 'Document', response: {url: current, status: 200}});
        emit('Network.loadingFinished', {requestId: 'document', encodedDataLength: 1000});
      }
      if (request.method === 'Page.stopLoading') emit('Network.responseReceived', {
        requestId: 'late-api', type: 'Fetch', response: {url: HOST + '/api/public?secret=hidden', status: 429,
          headers: {'Retry-After': '120', 'Set-Cookie': 'secret'}},
      });
      child.stdio[4].write(JSON.stringify({id: request.id, result}) + '\0');
    });
  });
  await assert.rejects(readDetail(browser, DETAIL_URL, {timeout: 100}), error => {
    assert.equal(error.reason, 'http_refusal');
    assert.equal(error.http_status, 429);
    const diagnostic = errorDiagnostic(error);
    assert.equal(diagnostic.response_path, '/api/public');
    assert.equal(diagnostic.resource_type, 'Fetch');
    assert.equal(diagnostic.retry_after_seconds, 120);
    assert.equal(JSON.stringify(diagnostic).includes('hidden'), false);
    return true;
  });
});

test('an already cancelled detail never navigates to the publisher', async () => {
  const controller = new AbortController(); controller.abort();
  const page = new Page([{body: html(partner)}]), original = page.call.bind(page), calls = [];
  page.call = async (method, params) => { calls.push(method); return original(method, params); };
  await assert.rejects(readDetail(page, DETAIL_URL, {signal: controller.signal}), {reason: 'capture_cancelled'});
  assert.equal(calls.includes('Page.navigate'), false);
});

const SECOND_DETAIL = HOST + '/partners/257';
function htmlBrowser() {
  const second = structuredClone(partner);
  second.partnerData.id = 257; second.partnerData.name = 'Второй';
  const plans = new Map([[DETAIL_URL, {raw: html(partner)}], [SECOND_DETAIL, {raw: html(second)}]]);
  const child = new EventEmitter();
  child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
  const browser = new Browser(child); browser.session = 'page';
  const f = {browser, plans, calls: [], navigations: [], fetches: [], bodyReads: [], timers: [], aborts: 0};
  let current = 'about:blank', serial = 0;
  const bodies = new Map();
  const emit = f.emit = (method, params) => child.stdio[4].write(JSON.stringify({sessionId: 'page', method, params}) + '\0');
  f.refuse = () => emit('Network.responseReceived', {requestId: 'background', type: 'Fetch',
    response: {url: HOST + '/api/partners/256/coupons', status: 429}});
  f.context = createContext({URL, AbortController, Uint8Array,
    location: {origin: HOST, href: DETAIL_URL},
    setTimeout(callback, delay) { f.timers.push(delay); return setTimeout(callback, delay); }, clearTimeout,
    async fetch(url, options) {
      f.fetches.push({url, options});
      assert.equal(options.mode, 'same-origin');
      assert.equal(options.credentials, 'same-origin');
      assert.equal(options.redirect, 'error');
      assert.equal(options.cache, 'no-store');
      assert.equal(options.headers, undefined);
      const plan = plans.get(url); assert.ok(plan, 'unreviewed HTML URL');
      const requestId = 'fetch-' + (++serial), status = plan.status || 200;
      bodies.set(requestId, plan.raw);
      emit('Network.requestWillBeSent', {requestId, frameId: 'main', type: 'Fetch', request: {url, method: 'GET'}});
      emit('Network.responseReceived', {requestId, frameId: 'main', type: 'Fetch', response: {url, status}});
      options.signal.addEventListener('abort', () => {
        f.aborts++;
        emit('Network.loadingFailed', {requestId, canceled: true, errorText: 'net::ERR_ABORTED'});
      }, {once: true});
      await f.onFetch?.(requestId);
      if (plan.reject) throw new TypeError('Failed to fetch');
      let step = 0;
      return {url, status, redirected: false, headers: {get: () => null}, body: {getReader: () => ({
        async read() {
          if (options.signal.aborted) throw new DOMException('Aborted', 'AbortError');
          if (plan.stall) return new Promise((resolve, reject) => {
            options.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});
          });
          if (!step++) return {done: false, value: new Uint8Array(Buffer.from(plan.raw))};
          emit('Network.loadingFinished', {requestId, encodedDataLength: Buffer.byteLength(plan.raw)});
          return {done: true};
        },
        async cancel() {},
      })}};
    },
  });
  child.stdio[3].on('data', data => {
    for (const raw of data.toString().split('\0').filter(Boolean)) {
      const request = JSON.parse(raw); f.calls.push({method: request.method, params: request.params});
      queueMicrotask(async () => {
        try {
          await f.beforeCommand?.(request);
          let result = {};
          if (request.method === 'Page.getFrameTree') result = {frameTree: {frame: {id: 'main', url: current}}};
          else if (request.method === 'Page.navigate') {
            current = request.params.url; f.navigations.push(current);
            f.context.location.href = current; f.context.location.origin = new URL(current).origin;
            const plan = plans.get(current); assert.ok(plan, 'unreviewed navigation');
            const requestId = 'document-' + (++serial); bodies.set(requestId, plan.raw);
            emit('Network.requestWillBeSent', {requestId, frameId: 'main', type: 'Document', request: {url: current, method: 'GET'}});
            emit('Network.responseReceived', {requestId, frameId: 'main', type: 'Document', response: {url: current, status: 200}});
            emit('Network.loadingFinished', {requestId, encodedDataLength: Buffer.byteLength(plan.raw)});
          } else if (request.method === 'Network.getResponseBody') {
            f.bodyReads.push(request.params.requestId);
            result = {body: bodies.get(request.params.requestId), base64Encoded: false};
          } else if (request.method === 'Runtime.evaluate') {
            const value = await runInContext(request.params.expression, f.context);
            result = {result: {value: f.changeRuntimeValue ? f.changeRuntimeValue(value) : value}};
          } else assert.ok(['Network.enable', 'Page.stopLoading'].includes(request.method), request.method);
          child.stdio[4].write(JSON.stringify({id: request.id, result}) + '\0');
        } catch (error) {
          child.stdio[4].write(JSON.stringify({id: request.id, error: {code: -32000, message: error.message}}) + '\0');
        }
      });
    }
  });
  return f;
}

test('one ordinary navigation initializes the browser; later HTML reads do not execute another frontend', async () => {
  const f = htmlBrowser();
  await readDetail(f.browser, DETAIL_URL, {timeout: 100});
  const row = await readDetail(f.browser, SECOND_DETAIL, {timeout: 100});
  assert.deepEqual(f.navigations, [DETAIL_URL]);
  assert.equal(f.fetches.length, 1);
  assert.equal(f.fetches[0].url, SECOND_DETAIL);
  assert.equal(row.data.partnerData.id, 257);
  assert.equal(row.response_sha256, createHash('sha256').update(f.plans.get(SECOND_DETAIL).raw).digest('hex'));
});

test('the exact CDP HTML response supplies evidence even when runtime returns unrelated HTML', async () => {
  const f = htmlBrowser();
  await readDetail(f.browser, DETAIL_URL, {timeout: 100});
  f.changeRuntimeValue = value => ({...value, body: html(partner), response_sha256: 'not evidence'});
  f.onFetch = () => {
    f.emit('Network.responseReceived', {requestId: 'old-background', type: 'Fetch',
      response: {url: SECOND_DETAIL, status: 200}});
    f.emit('Network.loadingFinished', {requestId: 'old-background', encodedDataLength: 100});
    f.emit('Network.requestWillBeSent', {requestId: 'another-frame', frameId: 'other', type: 'Fetch',
      request: {url: SECOND_DETAIL, method: 'GET'}});
    f.emit('Network.responseReceived', {requestId: 'another-frame', type: 'Fetch', response: {url: SECOND_DETAIL, status: 200}});
    f.emit('Network.loadingFinished', {requestId: 'another-frame', encodedDataLength: 100});
  };
  const row = await readDetail(f.browser, SECOND_DETAIL, {timeout: 100});
  assert.deepEqual(f.navigations, [DETAIL_URL]);
  assert.equal(row.data.partnerData.id, 257);
  assert.ok(f.bodyReads.at(-1).startsWith('fetch-'));
  assert.equal(f.bodyReads.includes('old-background') || f.bodyReads.includes('another-frame'), false);
  assert.equal(row.response_sha256, createHash('sha256').update(f.plans.get(SECOND_DETAIL).raw).digest('hex'));
});

for (const stage of ['setup', 'body', 'cleanup']) {
  test('a background HTTP 429 during HTML fetch ' + stage + ' cannot yield a receipt', async () => {
    const f = htmlBrowser();
    await readDetail(f.browser, DETAIL_URL, {timeout: 100});
    const at = {setup: 'Network.enable', body: 'Network.getResponseBody', cleanup: 'Page.stopLoading'}[stage];
    f.beforeCommand = ({method}) => { if (method === at) f.refuse(); };
    await assert.rejects(readDetail(f.browser, SECOND_DETAIL, {timeout: 100}), {reason: 'http_refusal', http_status: 429});
    assert.deepEqual(f.navigations, [DETAIL_URL]);
    assert.equal(f.fetches.length, stage === 'setup' ? 0 : 1);
  });
}

test('cancellation after awaited HTML setup prevents dispatch of browser fetch', async () => {
  const f = htmlBrowser(), controller = new AbortController();
  await readDetail(f.browser, DETAIL_URL, {timeout: 100});
  f.beforeCommand = ({method}) => { if (method === 'Network.enable') controller.abort(); };
  await assert.rejects(readDetail(f.browser, SECOND_DETAIL, {timeout: 100, signal: controller.signal}), {reason: 'capture_cancelled'});
  assert.equal(f.fetches.length, 0);
  assert.deepEqual(f.navigations, [DETAIL_URL]);
});

test('an origin change after frame setup cannot send HTML fetch from another site', async () => {
  const f = htmlBrowser();
  await readDetail(f.browser, DETAIL_URL, {timeout: 100});
  f.beforeCommand = ({method}) => { if (method === 'Runtime.evaluate') f.context.location.origin = 'https://other.test'; };
  await assert.rejects(readDetail(f.browser, SECOND_DETAIL, {timeout: 100}), {reason: 'unexpected_navigation'});
  assert.equal(f.fetches.length, 0);
  assert.deepEqual(f.navigations, [DETAIL_URL]);
});

for (const condition of ['cancel', 'timeout']) {
  test('a stalled HTML stream is aborted on ' + condition + ' without another navigation or request', async () => {
    const f = htmlBrowser(), controller = new AbortController();
    await readDetail(f.browser, DETAIL_URL, {timeout: 100});
    f.plans.get(SECOND_DETAIL).stall = true;
    if (condition === 'cancel') f.onFetch = () => { queueMicrotask(() => controller.abort()); };
    await assert.rejects(readDetail(f.browser, SECOND_DETAIL, {timeout: 20, signal: controller.signal}),
      {reason: condition === 'cancel' ? 'capture_cancelled' : 'request_timeout'});
    assert.equal(f.fetches.length, 1);
    assert.equal(f.aborts, 1);
    assert.ok(f.timers.every(delay => delay > 0 && delay <= 9000));
    assert.deepEqual(f.navigations, [DETAIL_URL]);
  });
}

for (const condition of ['redirect', 'challenge', 'missing', 'oversize']) {
  test('HTML ' + condition + ' fails closed without fallback navigation', async () => {
    const f = htmlBrowser();
    await readDetail(f.browser, DETAIL_URL, {timeout: 100});
    const plan = f.plans.get(SECOND_DETAIL);
    if (condition === 'redirect') { plan.status = 302; plan.reject = true; }
    if (condition === 'challenge') plan.raw = '<h1>CAPTCHA</h1>';
    if (condition === 'missing') plan.raw = '<script>location.search="consent=1"</script>';
    if (condition === 'oversize') plan.raw = ' '.repeat(6_000_001);
    const reasons = {redirect: 'http_redirect', challenge: 'challenge', missing: 'missing_public_state', oversize: 'response_size_limit'};
    await assert.rejects(readDetail(f.browser, SECOND_DETAIL, {timeout: 100}), error => {
      assert.equal(error.reason, reasons[condition]);
      assert.equal(error.stopCapture, true);
      return true;
    });
    assert.equal(f.fetches.length, 1);
    assert.deepEqual(f.navigations, [DETAIL_URL]);
    if (condition === 'oversize') assert.equal(f.aborts, 1);
  });
}

test('missing HTML state stops the batch after its first failed fetch and retains prior evidence', async () => {
  const f = fixture(), page = htmlBrowser();
  page.plans.get(SECOND_DETAIL).raw = '<html>Unavailable public state</html>';
  f.transport.detail = url => readDetail(page.browser, url, {timeout: 100});
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.ok(result.errors.some(error => error.reason === 'missing_public_state'));
  assert.equal(result.responses.filter(row => row.kind === 'partner').length, 1);
  assert.equal(page.fetches.length, 1);
  assert.deepEqual(page.navigations, [DETAIL_URL]);
});

function fixture() {
  const entries = new Map([
    ['/api/system/regions?region_id=1', {elements: [{id: 1, name: 'Москва'}, {id: 2, name: 'Тула'}], private: 'secret'}],
    ['/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1',
      {elements: [{id: 256, name: 'Партнёр'}], hasMore: true, searchId: 'published-cursor'}],
    ['/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1&element_id=256&search_id=published-cursor',
      {elements: [{id: 257, name: 'Второй'}], hasMore: false}],
    ['/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=2',
      {elements: [{id: 256, name: 'Партнёр'}], hasMore: false}],
    ['/api/bonus_plus/coupons/partners?limit=10&region_id=1',
      {elements: [{id: 258, coupons: {elements: [{id: 102, name: 'Ещё купон'}], hasMore: true, total: 3}}], hasMore: true}],
    ['/api/bonus_plus/coupons/partners?limit=10&region_id=1&element_id=258', {elements: [], hasMore: false}],
    ['/api/bonus_plus/coupons/partners?limit=10&region_id=2', {elements: [], hasMore: false}],
  ]);
  for (const [id, name] of [[256, 'Партнёр'], [257, 'Второй'], [258, 'Купоны']]) {
    const data = structuredClone(partner);
    data.partnerData.id = id; data.partnerData.name = name;
    data.partnerCouponsData = id === 258 ? {elements: [{id: 102, name: 'Ещё купон'},
      {id: 103, name: 'Внутренний купон'}, {id: 104, name: 'Кредитная карта'}], hasMore: false, total: 3} :
      {elements: [], hasMore: false, total: 0};
    entries.set('/partners/' + id, data);
  }
  for (const id of [102, 103]) entries.set('/bonus-plus/coupons/' + id, {couponData: {
    id, name: 'Подробный купон ' + id, available: true, price: {new: 0, currencies: []},
    terms: 'Публичные условия', howToAsList: ['Предъявить купон'],
    partner: {id: 258, name: 'Купоны', available: true}, private: 'secret',
  }});
  const requests = [];
  let millis = Date.parse('2026-12-15T08:00:00Z');
  const now = () => new Date(millis += 1000).toISOString();
  const transport = {
    async json(url) {
      requests.push(url);
      const path = url.slice(HOST.length);
      assert.ok(entries.has(path), 'unexpected catalogue request ' + path);
      return jsonReceipt(url, JSON.stringify(entries.get(path)), now());
    },
    async detail(url) {
      requests.push(url);
      const path = url.slice(HOST.length);
      assert.ok(entries.has(path), 'unexpected detail request ' + path);
      return detailReceipt(url, html(entries.get(path), path.startsWith('/partners/') ? 'partnerViewStore' : 'couponViewStore'), now());
    },
  };
  return {entries, requests, transport, now};
}

test('all regional cursors and complete inner coupons form one independently replayable capture', async () => {
  const f = fixture(), checkpoints = [];
  const result = await collectSnapshot(f.transport, {now: f.now, onCheckpoint: async s => checkpoints.push(structuredClone(s))});
  assert.equal(result.status, 'complete');
  assert.deepEqual(result.errors, []);
  assert.equal(result.responses.length, 12);
  assert.deepEqual(result.responses.filter(r => r.kind === 'partner').map(r => r.data.partnerData.id), [256, 257, 258]);
  assert.deepEqual(result.responses.filter(r => r.kind === 'coupon').map(r => r.data.couponData.id), [102, 103]);
  assert.ok(result.responses.some(r => r.url.endsWith('region_id=1&element_id=256&search_id=published-cursor')));
  assert.equal(f.requests.some(u => u.endsWith('/104')), false, 'excluded coupon fetched despite source exclusion');
  assert.ok(result.responses.every(r => r.observed_at >= result.started_at && r.observed_at <= result.completed_at));
  assert.equal(JSON.stringify(result).includes('secret'), false);
  assert.ok(checkpoints.length >= result.responses.length);
  assert.equal(checkpoints.at(-1).status, 'complete');
});

test('repeated partner cursor fails closed with useful already-read observations', async () => {
  const f = fixture();
  f.entries.set('/api/bonus_plus/partners?limit=30&spend_bonuses=0&region_id=1&element_id=256&search_id=published-cursor',
    {elements: [{id: 256, name: 'Партнёр'}], hasMore: true});
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.equal(result.errors[0].reason, 'repeated_partner_page');
  assert.equal(result.errors[0].request_path, '/api/bonus_plus/partners');
  assert.ok(result.errors[0].observed_at <= result.completed_at && result.errors[0].observed_at >= result.started_at);
  assert.equal(f.requests.length, 3);
});

test('an endlessly advancing source cursor is bounded even when every page has a new ID', async () => {
  const f = fixture();
  f.entries.set('/api/system/regions?region_id=1', {elements: [{id: 1, name: 'Москва'}]});
  const realJson = f.transport.json;
  let pages = 0;
  f.transport.json = async url => {
    if (!url.includes('/api/bonus_plus/partners?')) return realJson(url);
    pages++;
    return jsonReceipt(url, JSON.stringify({elements: [{id: pages, name: 'Партнёр ' + pages}], hasMore: true}), f.now());
  };
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.equal(result.errors[0].reason, 'partner_page_bound');
  assert.equal(pages, 100);
});

test('unresolved inner pagination cannot become a complete capture', async () => {
  const f = fixture();
  f.entries.get('/partners/258').partnerCouponsData.hasMore = true;
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.ok(result.errors.some(e => e.reason === 'inner_coupon_pagination_unresolved' && e.request_path === '/partners/258'));
});

test('a group claiming completion with fewer coupons than its explicit total cannot publish complete', async () => {
  const f = fixture();
  const group = f.entries.get('/api/bonus_plus/coupons/partners?limit=10&region_id=1').elements[0];
  group.coupons.hasMore = false; group.coupons.total = 2;
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.ok(result.errors.some(e => e.reason === 'invalid_public_shape'));
  assert.equal(result.responses.some(r => r.kind === 'partner'), false, 'contradictory inventory proceeded to detail traversal');
});

for (const location of ['group', 'partner']) {
  test('duplicate IDs in one ' + location + ' coupon list cannot masquerade as its complete total', async () => {
    const f = fixture();
    const list = location === 'group' ?
      f.entries.get('/api/bonus_plus/coupons/partners?limit=10&region_id=1').elements[0].coupons :
      f.entries.get('/partners/258').partnerCouponsData;
    list.elements = [{id: 102, name: 'Ещё купон'}, {id: 102, name: 'Ещё купон'}];
    list.hasMore = false; list.total = 2;
    const result = await collectSnapshot(f.transport, {now: f.now});
    assert.equal(result.status, 'partial', location + ' duplicate became complete');
    assert.ok(result.errors.some(e => e.reason === 'invalid_public_shape'));
  });
}

test('detail refusal stops remaining reads and leaves a safe partial checkpoint', async () => {
  const f = fixture(), realDetail = f.transport.detail;
  f.transport.detail = async url => {
    if (url.endsWith('/257')) throw Object.assign(new Error('private request secret'), {reason: 'http_refusal', http_status: 429});
    return realDetail(url);
  };
  const result = await collectSnapshot(f.transport, {now: f.now});
  assert.equal(result.status, 'partial');
  assert.equal(f.requests.some(u => u.endsWith('/258')), false);
  assert.equal(result.errors.length, 1);
  assert.deepEqual({...result.errors[0], observed_at: 'time'}, {
    operation: 'partner', request_path: '/partners/257', reason: 'http_refusal', http_status: 429, observed_at: 'time',
  });
  assert.equal(JSON.stringify(result).includes('secret'), false);
});

for (const stage of ['last_receipt', 'complete_checkpoint']) {
  test('cancellation at ' + stage + ' cannot leave a publishable capture', async () => {
    const f = fixture(), controller = new AbortController();
    const result = await collectSnapshot(f.transport, {now: f.now, signal: controller.signal,
      onCheckpoint: async snapshot => {
        if ((stage === 'last_receipt' && snapshot.responses.at(-1)?.url.endsWith('/103')) ||
            (stage === 'complete_checkpoint' && snapshot.status === 'complete')) controller.abort();
      },
    });
    assert.equal(result.status, 'partial');
    assert.ok(result.errors.some(error => error.reason === 'capture_cancelled'));
  });
}

function httpsFixture({status = 200, raw = '{"elements":[{"id":1,"name":"Москва"}],"session":"secret"}', code, hang = false,
  headers = {location: 'https://other.test/?token=secret'}} = {}) {
  const visited = [];
  const request = (url, options, onResponse) => {
    visited.push(String(url));
    assert.notEqual(options.rejectUnauthorized, false, 'TLS validation disabled');
    assert.equal(options.headers?.Cookie, undefined);
    assert.equal(options.headers?.['User-Agent'], undefined);
    assert.equal(options.lookup, undefined);
    const req = new EventEmitter();
    req.end = () => queueMicrotask(() => {
      if (code) { req.emit('error', Object.assign(new Error('secret URL details'), {code})); return; }
      const response = new EventEmitter();
      response.statusCode = status;
      response.headers = headers;
      response.destroy = () => { response.destroyed = true; };
      onResponse(response);
      if (!response.destroyed && !hang) { response.emit('data', Buffer.from(raw)); response.emit('end'); }
    });
    req.destroy = error => { if (error) req.emit('error', error); };
    return req;
  };
  return {request, visited};
}

test('ordinary HTTPS catalogue read scopes source bytes with verified TLS and no extra identity', async () => {
  const f = httpsFixture();
  const row = await publicJSON(HOST + '/api/system/regions?region_id=1', {request: f.request});
  assert.deepEqual(row.data, {elements: [{id: 1, name: 'Москва'}]});
  assert.equal(row.kind, 'json');
  assert.equal(JSON.stringify(row).includes('secret'), false);
  assert.equal(f.visited.length, 1);
});

test('HTTPS refusal and redirect never follow another URL, retry, or expose response headers', async () => {
  for (const status of [301, 302, 401, 403, 429]) {
    const f = httpsFixture({status});
    await assert.rejects(publicJSON(HOST + '/api/system/regions?region_id=1', {request: f.request}), error => {
      assert.equal(error.reason, [401, 403, 429].includes(status) ? 'http_refusal' : 'http_redirect');
      assert.equal(error.http_status, status);
      assert.equal(JSON.stringify(error).includes('secret'), false);
      return true;
    });
    assert.equal(f.visited.length, 1);
  }
});

test('transport reset, challenge and timeout are finite safe failures without retries', async () => {
  for (const [source, reason] of [[{code: 'ECONNRESET'}, 'connection_reset'],
    [{raw: '<html>CAPTCHA</html>'}, 'challenge'], [{hang: true}, 'request_timeout']]) {
    const f = httpsFixture(source);
    await assert.rejects(publicJSON(HOST + '/api/system/regions?region_id=1', {request: f.request, timeout: 20}), {reason});
    assert.equal(f.visited.length, 1);
  }
});

test('Retry-After preserves a bounded delay or exact HTTP date privately and no other header', async () => {
  for (const [value, expected] of [['120', {retry_after_seconds: 120}],
    ['Tue, 15 Dec 2026 01:00:00 GMT', {retry_after_at: '2026-12-15T01:00:00.000Z'}],
    ['https://private.test/?token=secret', {retry_after_unreviewed: true}]]) {
    const f = httpsFixture({status: 429, headers: {'retry-after': value, 'set-cookie': 'private session secret'}});
    await assert.rejects(publicJSON(HOST + '/api/system/regions?region_id=1', {request: f.request}), error => {
      const diagnostic = errorDiagnostic(error);
      for (const [key, wanted] of Object.entries(expected)) assert.equal(diagnostic[key], wanted);
      assert.equal(JSON.stringify(diagnostic).includes('secret'), false);
      assert.equal(JSON.stringify(diagnostic).includes('cookie'), false);
      return true;
    });
    assert.equal(f.visited.length, 1);
  }
});

test('an oversized response is discarded before creating a receipt', async () => {
  const f = httpsFixture({raw: ' '.repeat(6_000_001)});
  await assert.rejects(publicJSON(HOST + '/api/system/regions?region_id=1', {request: f.request}), {reason: 'response_size_limit'});
});

test('a partial capture cannot replace a complete destination but is retained as diagnostic checkpoint', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gorod-test-')), output = join(dir, 'gorod.json');
  try {
    await writeFile(output, 'previous complete capture');
    const f = fixture(), snapshot = await collectSnapshot(f.transport, {now: f.now});
    snapshot.status = 'partial'; snapshot.errors.push({reason: 'request_timeout'});
    assert.equal(await saveCapture(output, snapshot), false);
    assert.equal(await readFile(output, 'utf8'), 'previous complete capture');
    assert.equal(JSON.parse(await readFile(output + '.partial', 'utf8')).status, 'partial');
    snapshot.status = 'complete'; snapshot.errors = [];
    assert.equal(await saveCapture(output, snapshot), true);
    assert.deepEqual(JSON.parse(await readFile(output, 'utf8')), snapshot);
  } finally { await rm(dir, {recursive: true, force: true}); }
});

test('a late cancellation before the final save preserves the existing destination', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'gorod-cancel-')), output = join(dir, 'gorod.json');
  try {
    await writeFile(output, 'previous complete capture');
    const f = fixture(), snapshot = await collectSnapshot(f.transport, {now: f.now});
    const controller = new AbortController(); controller.abort();
    assert.equal(await saveCapture(output, snapshot, {signal: controller.signal}), false);
    assert.equal(await readFile(output, 'utf8'), 'previous complete capture');
    const checkpoint = JSON.parse(await readFile(output + '.partial', 'utf8'));
    assert.equal(checkpoint.status, 'partial');
    assert.ok(checkpoint.errors.some(error => error.reason === 'capture_cancelled'));
  } finally { await rm(dir, {recursive: true, force: true}); }
});
