// Collect the public Mir/SBP catalogue in isolated, hidden Chrome targets.
// Every regional detail comes from its own navigation and visible region label.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { StringDecoder } from 'node:string_decoder';
import { setTimeout as sleep } from 'node:timers/promises';

const ORIGIN = 'https://vamprivet.ru';
const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const MAX_BYTES = 12_000_000;
const REGIONS = {
  msk: {label: 'Москва и МО', path: '/api/moskva-i-mo/promo/filter-json'},
  spb: {label: 'Санкт-Петербург и ЛО', path: '/api/sankt-peterburg-i-lo/promo/filter-json'},
};
const DETAIL_FIELDS = ['xml_id', 'url', 'name', 'owner', 'templates', 'desc', 'short_desc',
  'startDate', 'endDate', 'promoBadges', 'freeFormBlock', 'promoIsCancelled', 'promoIsFinished',
  'promoIsStarted', 'status', 'perPromoActionLimit', 'clientTimeLimit', 'prizeIsSuspended'];

function reportError(error, context = {}) {
  console.error(JSON.stringify({event: 'capture_error', observed_at: new Date().toISOString(),
    ...context, error: error.message, method: error.method,
    source_url: error.source_url || context.source_url,
    cdp_code: error.cdp_code, cdp_message: error.cdp_message,
    page_error: error.page_error, stack: error.stack}));
}

function moscowDay(date) {
  return new Intl.DateTimeFormat('en-CA', {timeZone: 'Europe/Moscow'}).format(date);
}

function cardURL(path) {
  const url = new URL(path, ORIGIN);
  if (url.origin !== ORIGIN || !url.pathname.startsWith('/promo/') || url.search || url.hash) {
    throw Error('unexpected public card URL');
  }
  return url.href;
}

function regionalInventory(scopes, regionKey) {
  const label = REGIONS[regionKey].label;
  const inventory = new Map();
  for (const scope of scopes.filter(s => s.region === label)) {
    for (const item of scope.items) {
      cardURL(item.url);
      if (!item.xml_id || (inventory.has(item.url) && inventory.get(item.url) !== item.xml_id)) {
        throw Error('conflicting regional native ID');
      }
      inventory.set(item.url, item.xml_id);
    }
  }
  return inventory;
}

async function writeJSON(path, value) {
  const data = JSON.stringify(value);
  if (Buffer.byteLength(data) > MAX_BYTES) throw Error('snapshot exceeds size limit');
  const dir = await mkdtemp(join(dirname(resolve(path)), '.mir-output-'));
  try {
    await writeFile(join(dir, 'snapshot.json'), data, {mode: 0o600});
    await rename(join(dir, 'snapshot.json'), path);
  } finally {
    await rm(dir, {recursive: true, force: true});
  }
}

async function previousSnapshot(path) {
  let bytes;
  try { bytes = await readFile(path); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
  if (bytes.length > MAX_BYTES) throw Error('checkpoint exceeds size limit');
  const data = JSON.parse(bytes.toString('utf8'));
  const now = new Date();
  const fresh = time => typeof time === 'string' && Number.isFinite(Date.parse(time)) &&
    Date.parse(time) <= now.getTime() && moscowDay(new Date(time)) === moscowDay(now);
  if (data.schema_version !== 1 || !Array.isArray(data.scopes) || !Array.isArray(data.details) ||
      !Array.isArray(data.errors) || !fresh(data.started_at)) return null;
  data.scopes = data.scopes.filter(scope => {
    const region = Object.values(REGIONS).find(r => r.label === scope.region);
    return region && scope.source_path === region.path && ['mir', 'sbp'].includes(scope.payment) &&
      Number.isInteger(scope.total) && scope.total > 0 && scope.total <= 10000 &&
      Array.isArray(scope.items) && scope.items.length === scope.total &&
      new Set(scope.items.map(x => x.url)).size === scope.total && fresh(scope.observed_at);
  });
  if (new Set(data.scopes.map(s => s.region + '|' + s.payment)).size !== data.scopes.length) {
    throw Error('duplicate checkpoint scope');
  }
  const inventories = Object.fromEntries(Object.keys(REGIONS).map(key => [key, regionalInventory(data.scopes, key)]));
  data.details = data.details.filter(detail => {
    const region = REGIONS[detail.region_key];
    if (!region || detail.ui_region !== region.label || !fresh(detail.observed_at)) return false;
    const path = new URL(detail.source_url).pathname;
    const action = detail.data?.content?.promoDetail?.promo?.promoAction;
    if (detail.source_url !== cardURL(path) || !action || action.xml_id !== inventories[detail.region_key].get(path)) return false;
    const canonicalURL = cardURL(action.url);
    if (canonicalURL === detail.source_url && detail.canonical_url === undefined && detail.browser_url === undefined) return true;
    return detail.canonical_url === canonicalURL && [detail.source_url, canonicalURL].includes(detail.browser_url);
  });
  if (new Set(data.details.map(d => d.region_key + '|' + d.source_url)).size !== data.details.length) {
    throw Error('duplicate checkpoint detail');
  }
  data.status = 'collecting';
  data.completed_at = null;
  data.catalog_complete = data.scopes.length === 4;
  // The old file remains on disk until the next atomic checkpoint. This run
  // reports failures for the pairs still missing after its own attempts.
  if (data.errors.length) console.log('Resuming previous errors:', data.errors.length);
  data.errors = [];
  return data;
}

class Browser {
  constructor(child) {
    this.child = child;
    this.sequence = 0;
    this.pending = new Map();
    this.onEvent = () => {};
    const decoder = new StringDecoder('utf8');
    let buffer = '';
    child.stdio[4].on('data', data => {
      buffer += decoder.write(data);
      let end;
      while ((end = buffer.indexOf('\0')) >= 0) {
        const message = JSON.parse(buffer.slice(0, end));
        buffer = buffer.slice(end + 1);
        if (message.id !== undefined) {
          this.pending.get(message.id)?.(message);
          this.pending.delete(message.id);
        } else this.onEvent(message);
      }
    });
    child.stdio[3].on('error', error => this.disconnect(error));
    child.once('error', error => this.disconnect(error));
    child.once('exit', () => this.disconnect());
  }
  disconnect(error = {message: 'Chrome disconnected'}) {
    for (const callback of this.pending.values()) callback({error});
    this.pending.clear();
  }
  call(method, params = {}, sessionId = this.session) {
    if (method === 'Page.navigate') this.pageURL = params.url;
    const sourceURL = params.url || this.pageURL;
    const failure = (message, detail) => Object.assign(Error(message), {
      method, source_url: sourceURL, cdp_code: detail?.code, cdp_message: detail?.message,
    });
    if (this.child.stdio[3].destroyed) return Promise.reject(failure('Chrome disconnected'));
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(failure('Chrome timeout: ' + method));
      }, 12000);
      this.pending.set(id, message => {
        clearTimeout(timer);
        if (message.error) reject(failure('Chrome command failed: ' + method, message.error));
        else resolve(message.result);
      });
      this.child.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + '\0');
    });
  }
  async evaluate(fn, value) {
    const expression = '(' + fn.toString() + ')(' + JSON.stringify(value) + ')';
    const result = await this.call('Runtime.evaluate', {expression, returnByValue: true});
    if (result.exceptionDetails) throw Object.assign(Error('public page DOM evaluation failed'), {
      method: 'Runtime.evaluate', source_url: this.pageURL,
      page_error: {text: result.exceptionDetails.text?.slice(0, 500),
        description: result.exceptionDetails.exception?.description?.slice(0, 2000),
        line: result.exceptionDetails.lineNumber, column: result.exceptionDetails.columnNumber},
    });
    return result.result.value;
  }
}

function domState() {
  const cards = [...document.querySelectorAll('main [class*="__promos__"] a.promo-card-v2__link')];
  return {
    region: document.querySelector('.region-button__title')?.innerText.trim(),
    cards: cards.map(c => ({url: c.getAttribute('href'), name: c.querySelector('.promo-card-v2-owner__name')?.innerText.trim(), text: c.innerText})),
    pages: [...document.querySelectorAll('[class*="_pagination_"] button')].map(b => ({label: b.innerText.trim(), selected: b.className.includes('selected')})),
  };
}

function click(action) {
  let node;
  if (action.kind === 'payment') node = document.querySelector('.switch-bar-option-label_' + action.value);
  if (action.kind === 'page') node = [...document.querySelectorAll('[class*="_pagination_"] button')].find(b => b.innerText.trim() === String(action.value));
  if (action.kind === 'regionButton') node = document.querySelector('button.region-button');
  if (action.kind === 'region') node = [...document.querySelectorAll('.region-menu__link')].find(b => b.innerText.trim() === action.value);
  if (action.kind === 'confirm') node = [...document.querySelectorAll('.region-confirmation-modal__controls button')].find(b => b.innerText.trim() === 'Да');
  if (!node || !node.getClientRects().length) return false;
  node.click();
  return true;
}

async function collect(browser, snapshot, checkpoint) {
  const catalogs = [], details = [], responses = new Map(), requests = new Map(), tasks = new Set();
  const responseErrors = [];
  let denied, captureError, stopped = false;
  const endTime = Date.now() + 3300_000;
  const check = () => {
    if (denied) throw Error(denied);
    if (captureError) throw Error(captureError);
    if (stopped || Date.now() >= endTime) throw Error('capture stopped before completion');
  };
  async function until(fn, label, timeout = 30000) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      check();
      const result = await fn();
      if (result) return result;
      await sleep(350);
    }
    throw Error('timeout: ' + label);
  }
  async function observe(id, response) {
    try {
      if ([401, 403, 429].includes(response.status)) denied = 'HTTP ' + response.status + ' ' + response.path;
      if (response.status !== 200) throw Error('HTTP ' + response.status);
      const body = await browser.call('Network.getResponseBody', {requestId: id});
      const raw = body.base64Encoded ? Buffer.from(body.body, 'base64').toString('utf8') : body.body;
      if (Buffer.byteLength(raw) > 6_000_000) throw Error('oversized response');
      const object = JSON.parse(raw);
      if (response.path.endsWith('/promo/filter-json')) {
        const request = requests.get(id);
        const total = object.data?.counter?.qt, items = object.data?.items;
        if (!object.success || !request || !Number.isInteger(total) || total < 0 || total > 10000 ||
            !Array.isArray(items) || items.length > 1000) throw Error('invalid public catalogue');
        catalogs.push({path: response.path, payment: request.paymentType, page: request.page, total,
          title: object.data.pageTitle, items: items.map(x => ({xml_id: x.xml_id, url: x.url, name: x.name}))});
      } else {
        const action = object.data?.content?.promoDetail?.promo?.promoAction;
        if (action?.xml_id && action?.url) details.push({observed_at: new Date().toISOString(), data: {content: {promoDetail: {promo: {
          promoAction: Object.fromEntries(DETAIL_FIELDS.filter(key => key in action).map(key => [key, action[key]])),
        }}}}});
      }
    } catch (error) {
      const reason = error instanceof SyntaxError ? Error('invalid response JSON') : error;
      responseErrors.push({phase: 'public_response', path: response.path, status: response.status,
        error: reason.message});
      reportError(reason, {phase: 'public_response', path: response.path, status: response.status,
        source_url: browser.pageURL});
    }
  }
  browser.onEvent = ({sessionId, method, params}) => {
    if (sessionId !== browser.session) return;
    if (method === 'Network.requestWillBeSent') {
      const url = new URL(params.request.url);
      if (url.origin === ORIGIN && url.pathname.endsWith('/promo/filter-json')) {
        try {
          const data = JSON.parse(params.request.postData || '{}');
          if (!['mir', 'sbp'].includes(data.paymentType) || !Number.isInteger(data.page) || data.page < 1) {
            throw Error('unexpected catalogue request');
          }
          requests.set(params.requestId, {paymentType: data.paymentType, page: data.page});
        } catch {
          captureError = 'invalid public catalogue request';
        }
      }
    }
    if (method === 'Network.responseReceived') {
      const url = new URL(params.response.url);
      if (url.origin === ORIGIN && [401, 403, 429].includes(params.response.status)) {
        denied = 'HTTP ' + params.response.status + ' ' + url.pathname;
      }
      if (url.origin === ORIGIN && (url.pathname.endsWith('/promo/filter-json') || url.pathname.replace(/\/$/, '') === '/api/configs/client')) {
        responses.set(params.requestId, {path: url.pathname, status: params.response.status});
      }
    }
    if (method === 'Network.loadingFinished' && responses.has(params.requestId)) {
      const response = responses.get(params.requestId);
      responses.delete(params.requestId);
      const task = observe(params.requestId, response);
      tasks.add(task);
      task.finally(() => tasks.delete(task));
    }
  };
  const stop = () => { stopped = true; browser.call('Browser.close').catch(() => {}); };
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  const deadline = setTimeout(stop, 3300_000);

  async function firstPage(profile, region) {
    return until(async () => {
      const dom = await browser.evaluate(domState);
      return dom.region === region.label && JSON.stringify(dom.cards.map(x => x.url).sort()) ===
        JSON.stringify(profile.items.map(x => x.url).sort()) ? dom : false;
    }, 'matching rendered first page');
  }
  async function selectRegion(region) {
    const offset = catalogs.length;
    await browser.call('Page.navigate', {url: ORIGIN + '/promo/'});
    await until(() => catalogs.slice(offset).find(x => x.page === 1), 'initial catalogue', 45000);
    let dom = await browser.evaluate(domState);
    if (dom.region !== region.label) {
      await browser.evaluate(click, {kind: 'confirm'});
      await until(() => browser.evaluate(click, {kind: 'regionButton'}), 'region selector');
      await until(() => browser.evaluate(click, {kind: 'region', value: region.label}), 'region option');
    }
    const first = await until(() => catalogs.slice(offset).findLast(x => x.path === region.path && x.page === 1), 'selected region');
    dom = await firstPage(first, region);
    return first;
  }
  async function walk(first, region) {
    let dom = await firstPage(first, region);
    const pageSize = dom.cards.length, items = new Map();
    if (!pageSize || pageSize > 50) throw Error('unexpected visible page size');
    const scope = {region: region.label, payment: first.payment, total: first.total, title: first.title,
      source_path: first.path, observed_at: new Date().toISOString(), pages: 0, items: []};
    snapshot.scopes.push(scope);
    for (let page = 1; page <= 60; page++) {
      const native = await until(() => catalogs.findLast(x => x.path === first.path && x.payment === first.payment && x.page === page), 'native catalogue page');
      if (native.total !== first.total || JSON.stringify(native.items.map(x => x.url).sort()) !==
          JSON.stringify(dom.cards.map(x => x.url).sort())) throw Error('native and rendered inventory differ');
      const byURL = new Map(native.items.map(x => [x.url, x.xml_id]));
      for (const card of dom.cards) {
        if (!byURL.get(card.url) || items.has(card.url)) throw Error('missing or duplicate catalogue identity');
        cardURL(card.url);
        items.set(card.url, {xml_id: byURL.get(card.url), ...card});
      }
      scope.pages = page;
      scope.items = [...items.values()];
      scope.observed_at = new Date().toISOString();
      await checkpoint();
      if (items.size === first.total) {
        console.log('Catalogue', JSON.stringify({region: region.label, payment: first.payment, total: items.size, pages: page, observed_at: scope.observed_at}));
        return;
      }
      if (items.size > first.total) throw Error('too many catalogue records');
      const before = dom.cards.map(x => x.url).join('|');
      await sleep(3000);
      check();
      if (!await browser.evaluate(click, {kind: 'page', value: page + 1})) throw Error('pagination control unavailable');
      dom = await until(async () => {
        const current = await browser.evaluate(domState);
        return current.region === region.label && current.pages.some(p => p.selected && p.label === String(page + 1)) &&
          current.cards.length === Math.min(pageSize, first.total - page * pageSize) &&
          current.cards.map(x => x.url).join('|') !== before ? current : false;
      }, 'rendered next page');
    }
    throw Error('catalogue page bound reached');
  }
  async function readDetail(sourceURL, nativeID, regionKey, region) {
    const recoveryOffset = responseErrors.length;
    for (let attempt = 1; attempt <= 2; attempt++) {
      check();
      const offset = details.length, errorOffset = responseErrors.length;
      try {
        await browser.call('Page.navigate', {url: sourceURL});
        const observed = await until(() => details.slice(offset).find(d =>
          d.data.content.promoDetail.promo.promoAction.xml_id === nativeID), 'matching public detail');
        const canonicalURL = cardURL(observed.data.content.promoDetail.promo.promoAction.url);
        const page = await until(() => browser.evaluate(() => {
          const region = document.querySelector('.region-button__title')?.innerText.trim();
          return region ? {region, url: location.href} : null;
        }), 'detail region label');
        if (page.region !== region.label) throw Error('detail region differs from selected region');
        const browserURL = cardURL(page.url);
        if (![sourceURL, canonicalURL].includes(browserURL)) throw Error('unexpected detail navigation');
        const receipt = {region_key: regionKey, ui_region: page.region, source_url: sourceURL,
          browser_url: browserURL, canonical_url: canonicalURL, ...observed};
        const recovered = responseErrors.splice(recoveryOffset);
        if (recovered.length) receipt.recovered_errors = recovered;
        return receipt;
      } catch (error) {
        const failures = responseErrors.slice(errorOffset);
        const retryable = error.message === 'timeout: matching public detail' &&
          failures.every(failure => [502, 503, 504].includes(failure.status));
        if (attempt === 2 || !retryable || denied || captureError || stopped || Date.now() >= endTime) throw error;
        console.log('Retrying missing public detail once:', sourceURL);
        await sleep(1000);
      }
    }
  }
  try {
    // Chrome requires an initial frame before it can create hidden targets.
    const bootstrap = await browser.call('Target.createTarget', {url: 'about:blank',
      newWindow: true, windowState: 'minimized', background: true, focus: false});
    const {targetId} = await browser.call('Target.createTarget', {url: 'about:blank', hidden: true, background: true});
    const {sessionId} = await browser.call('Target.attachToTarget', {targetId, flatten: true});
    browser.session = sessionId;
    await browser.call('Target.closeTarget', {targetId: bootstrap.targetId});
    await browser.call('Network.enable', {maxResourceBufferSize: 6_000_000, maxTotalBufferSize: 12_000_000});
    for (const region of Object.values(REGIONS)) {
      const complete = snapshot.scopes.filter(s => s.region === region.label).map(s => s.payment);
      if (complete.length === 2) continue;
      let first = await selectRegion(region);
      for (const payment of ['sbp', 'mir'].filter(p => !complete.includes(p))) {
        if (first.payment !== payment) {
          const offset = catalogs.length;
          await until(() => browser.evaluate(click, {kind: 'payment', value: payment}), 'payment selector');
          first = await until(() => catalogs.slice(offset).find(x => x.path === region.path && x.payment === payment && x.page === 1), 'selected payment');
        }
        await walk(first, region);
      }
    }
    snapshot.catalog_complete = snapshot.scopes.length === 4;
    if (!snapshot.catalog_complete) throw Error('incomplete regional catalogue');
    await checkpoint();
    const total = Object.keys(REGIONS).reduce((sum, key) => sum + regionalInventory(snapshot.scopes, key).size, 0);
    console.log('Regional catalogue pairs:', total, 'resumed details:', snapshot.details.length);
    const completed = new Set(snapshot.details.map(d => d.region_key + '|' + d.source_url));
    let attempted = 0;
    for (const [regionKey, region] of Object.entries(REGIONS)) {
      const inventory = regionalInventory(snapshot.scopes, regionKey);
      const remaining = [...inventory].filter(([path]) => !completed.has(regionKey + '|' + cardURL(path)));
      if (!remaining.length) continue;
      await selectRegion(region);
      for (const [path, nativeID] of remaining) {
        check();
        await sleep(1000);
        check();
        const sourceURL = cardURL(path);
        try {
          snapshot.details.push(await readDetail(sourceURL, nativeID, regionKey, region));
          completed.add(regionKey + '|' + sourceURL);
        } catch (error) {
          snapshot.errors.push({phase: 'detail', region_key: regionKey, source_url: sourceURL, observed_at: new Date().toISOString(), error: error.message});
          reportError(error, {phase: 'detail', region_key: regionKey, source_url: sourceURL});
          if (error.message.startsWith('Chrome ') || denied || captureError || stopped || Date.now() >= endTime) throw error;
        }
        await checkpoint();
        attempted++;
        if (attempted % 10 === 0) console.log('Progress', JSON.stringify({successes: snapshot.details.length, remaining: total - snapshot.details.length, failures: snapshot.errors.length, observed_at: new Date().toISOString()}));
      }
    }
    await Promise.allSettled([...tasks]);
    check();
    if (snapshot.details.length === total && snapshot.errors.length === 0) {
      if (responseErrors.length) console.log('Recovered public response observations:', JSON.stringify(responseErrors));
    } else snapshot.errors.push(...responseErrors);
    snapshot.status = snapshot.details.length === total && snapshot.errors.length === 0 ? 'complete' : 'partial';
  } finally {
    clearTimeout(deadline);
    process.removeListener('SIGTERM', stop);
    process.removeListener('SIGINT', stop);
  }
}

async function main(output) {
  const checkpointPath = output + '.partial';
  const snapshot = await previousSnapshot(checkpointPath) || {
    schema_version: 1, started_at: new Date().toISOString(), completed_at: null,
    status: 'collecting', catalog_complete: false, scopes: [], details: [], errors: [],
  };
  const checkpoint = () => writeJSON(checkpointPath, snapshot);
  await checkpoint();
  const profile = await mkdtemp(join(tmpdir(), 'loyalty-mir-'));
  const chrome = spawn(CHROME, ['--user-data-dir=' + profile, '--remote-debugging-pipe', '--no-first-run',
    '--no-default-browser-check', '--no-startup-window'], {stdio: ['ignore', 'ignore', 'inherit', 'pipe', 'pipe']});
  const exit = once(chrome, 'close').catch(() => {});
  const browser = new Browser(chrome);
  try {
    try { await collect(browser, snapshot, checkpoint); }
    catch (error) {
      snapshot.status = snapshot.details.length ? 'partial' : 'failed';
      snapshot.errors.push({phase: 'run', source_url: browser.pageURL, method: error.method, error: error.message});
      reportError(error, {phase: 'run', source_url: browser.pageURL});
    }
    snapshot.completed_at = new Date().toISOString();
    await checkpoint();
    if (snapshot.status === 'complete') await writeJSON(output, snapshot);
    else process.exitCode = 1;
    console.log('Finished', JSON.stringify({status: snapshot.status, details: snapshot.details.length, errors: snapshot.errors.length, completed_at: snapshot.completed_at}));
  } finally {
    await browser.call('Browser.close').catch(() => {});
    if (chrome.exitCode === null) {
      const term = setTimeout(() => chrome.kill(), 3000);
      const kill = setTimeout(() => chrome.kill('SIGKILL'), 6000);
      try { await exit; } finally { clearTimeout(term); clearTimeout(kill); }
    }
    await rm(profile, {recursive: true, force: true, maxRetries: 3});
  }
}

if (process.argv.length !== 3) {
  console.error('Usage: node mac_mir_capture.mjs OUTPUT.json');
  process.exitCode = 2;
} else {
  main(process.argv[2]).catch(error => { reportError(error, {phase: 'process'}); process.exitCode = 1; });
}
