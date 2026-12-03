// Read the two public Wings pages in a disposable ordinary Chrome profile on macOS.
// Only publisher offer fields and inert, scoped article/card markup leave the process.
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rename, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { StringDecoder } from 'node:string_decoder';
import { setTimeout as sleep } from 'node:timers/promises';

const PARTNERS = 'https://www.uralairlines.ru/partners/';
const RULES = 'https://www.uralairlines.ru/wings_rules/';
const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
const LIMIT = 6_000_000;

// Browser-side only. No URL attributes, scripts, images, or interactive fields
// are serialized. The downstream extractors consume text, lists, and tables.
function scopedMarkup(root) {
  const allowed = new Set(('a address article aside blockquote div dl dt dd fieldset figcaption figure footer h1 h2 h3 h4 h5 h6 ' +
    'header hr li main nav ol p pre section table caption thead tbody tfoot tr td th ul br span ' +
    'strong b em i u s sup sub nobr small').split(' '));
  const discard = new Set('script style noscript form button input textarea select iframe object embed img svg link template'.split(' '));
  const classes = new Set(['uk-accordion-title', 'uk-accordion-content', 'margin-top--20px', 'uan-styled-text']);
  function copy(node) {
    if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.data);
    if (node.nodeType !== Node.ELEMENT_NODE || discard.has(node.localName)) return document.createDocumentFragment();
    const tag = node.localName;
    const elem = allowed.has(tag) ? document.createElement(tag) : document.createDocumentFragment();
    if (elem.nodeType === Node.ELEMENT_NODE) {
      const keep = [...node.classList].filter(c => classes.has(c));
      if (keep.length) elem.className = keep.join(' ');
      if (tag === 'li' && /^partner_\d+$/.test(node.id)) elem.id = node.id;
      if (tag === 'td' || tag === 'th') {
        for (const key of ['rowspan', 'colspan']) {
          const n = node.getAttribute(key);
          if (n && /^\d{1,3}$/.test(n)) elem.setAttribute(key, n);
        }
      }
    }
    for (const child of node.childNodes) elem.append(copy(child));
    return elem;
  }
  if (root.nodeType === Node.DOCUMENT_FRAGMENT_NODE) {
    const holder = document.createElement('div');
    for (const child of root.childNodes) holder.append(copy(child));
    return holder.innerHTML;
  }
  return copy(root).outerHTML;
}

function readCards() {
  const cards = [...document.querySelectorAll('li[id^="partner_"]')];
  if (!cards.length) return null;
  if (cards.length > 1000 || new Set(cards.map(x => x.id)).size !== cards.length) throw Error('invalid rendered partner inventory');
  return cards.map(card => ({ id: card.id, html: scopedMarkup(card) }));
}

function readArticle() {
  const articles = [...document.querySelectorAll('.uan-styled-text')].filter(
    el => [...el.querySelectorAll('h2')].some(h => /\sуровень\s*$/i.test(h.textContent)));
  if (!articles.length) return null;
  if (articles.length !== 1) throw Error('ambiguous tier rules article');
  return scopedMarkup(articles[0]);
}

function filterCatalog(payload) {
  // The publisher response contains other site fields. Pick only the data
  // consumed by the public offer parser, preserving the publisher's ID types.
  function html(value) {
    if (value == null || value === false) return '';
    if (typeof value !== 'string') throw Error('invalid catalogue HTML');
    const t = document.createElement('template');
    t.innerHTML = value;
    return scopedMarkup(t.content);
  }
  if (!Array.isArray(payload.partners) || !payload.partners.length || payload.partners.length > 1000 ||
      !Array.isArray(payload.category) || !payload.category.length || payload.category.length > 1000) {
    throw Error('invalid publisher inventory');
  }
  return {
    partners: payload.partners.map(p => ({
      id: p.id, name: p.name, category: p.category, city: p.city || [],
      text: {detail: html(p.text?.detail), preview: html(p.text?.preview)},
    })),
    category: payload.category.map(c => ({ id: c.id, name: c.name, text: html(c.text) })),
  };
}

class BrowserPipe {
  constructor(child) {
    this.input = child.stdio[3];
    this.pending = new Map();
    this.sequence = 0;
    this.onEvent = () => {};
    let buffer = '';
    const decoder = new StringDecoder('utf8');
    child.stdio[4].on('data', chunk => {
      buffer += decoder.write(chunk);
      let boundary;
      while ((boundary = buffer.indexOf('\0')) >= 0) {
        const msg = JSON.parse(buffer.slice(0, boundary));
        buffer = buffer.slice(boundary + 1);
        if (msg.id !== undefined) {
          this.pending.get(msg.id)?.(msg);
          this.pending.delete(msg.id);
        } else {
          this.onEvent(msg);
        }
      }
    });
    this.input.on('error', () => this.closed());
    child.once('error', () => this.closed());
    child.once('exit', () => this.closed());
  }
  closed() {
    for (const callback of this.pending.values()) callback({error: {message: 'Chrome disconnected'}});
    this.pending.clear();
  }
  call(method, params = {}, sessionId) {
    if (this.input.destroyed) return Promise.reject(Error('Chrome unavailable'));
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(Error('Chrome timeout: ' + method));
      }, 15000);
      this.pending.set(id, msg => {
        clearTimeout(timer);
        if (msg.error) reject(Error('Chrome command failed: ' + method));
        else resolve(msg.result);
      });
      this.input.write(JSON.stringify({id, method, params, sessionId}) + '\0');
    });
  }
  async tab() {
    const {targetId} = await this.call('Target.createTarget', {url: 'about:blank', background: true});
    const {sessionId} = await this.call('Target.attachToTarget', {targetId, flatten: true});
    return sessionId;
  }
  async evaluate(tab, expectedURL, fn, argument) {
    const source = '(() => { if (location.href !== ' + JSON.stringify(expectedURL) +
      ') return null; const scopedMarkup = ' + scopedMarkup.toString() +
      '; return (' + fn.toString() + ')(' + (argument === undefined ? '' : JSON.stringify(argument)) + '); })()';
    const result = await this.call('Runtime.evaluate', {expression: source, returnByValue: true}, tab);
    if (result.exceptionDetails) throw Error('source page failed offer extraction');
    return result.result.value;
  }
}

function isCatalogResponse(value) {
  const url = new URL(value);
  return url.origin + url.pathname === PARTNERS &&
    url.searchParams.get('ajax') === 'partners' && [null, 'default'].includes(url.searchParams.get('action'));
}

async function capture(browser) {
  const partnerTab = await browser.tab();
  const rulesTab = await browser.tab();
  const requests = new Set();
  const received = new Set();
  let readyRequest;
  browser.onEvent = ({sessionId, method, params}) => {
    if (sessionId !== partnerTab) return;
    const id = params.requestId;
    if (method === 'Network.requestWillBeSent' && params.request.method === 'GET' && isCatalogResponse(params.request.url)) requests.add(id);
    if (method === 'Network.responseReceived' && requests.has(id) && params.response.status === 200 &&
        isCatalogResponse(params.response.url)) received.add(id);
    if (method === 'Network.loadingFinished' && received.has(id) && params.encodedDataLength <= LIMIT) readyRequest = id;
  };
  await browser.call('Network.enable', {maxResourceBufferSize: LIMIT, maxTotalBufferSize: LIMIT * 2}, partnerTab);
  await Promise.all([
    browser.call('Page.navigate', {url: PARTNERS}, partnerTab),
    browser.call('Page.navigate', {url: RULES}, rulesTab),
  ]);
  const deadline = Date.now() + 40000;
  let article, cards;
  while (Date.now() < deadline && (!readyRequest || !article || !cards)) {
    await sleep(600);
    if (!article) article = await browser.evaluate(rulesTab, RULES, readArticle);
    if (!cards) cards = await browser.evaluate(partnerTab, PARTNERS, readCards);
  }
  if (!article) throw Error('tier article unavailable');
  if (!cards) throw Error('rendered partner cards unavailable');
  if (!readyRequest) throw Error('independent publisher inventory unavailable');
  const raw = await browser.call('Network.getResponseBody', {requestId: readyRequest}, partnerTab);
  const body = raw.base64Encoded ? Buffer.from(raw.body, 'base64').toString('utf8') : raw.body;
  if (Buffer.byteLength(body) > LIMIT) throw Error('oversized publisher catalogue');
  const catalog = await browser.evaluate(partnerTab, PARTNERS, filterCatalog, JSON.parse(body));
  if (!catalog) throw Error('partner page navigated away');
  const expected = new Set(catalog.partners.map(p => 'partner_' + p.id));
  cards = await browser.evaluate(partnerTab, PARTNERS, readCards);
  if (!cards || expected.size !== catalog.partners.length || expected.size !== cards.length ||
      cards.some(card => !expected.has(card.id))) throw Error('publisher and rendered inventory differ');
  const observed_at = new Date().toISOString();
  return {
    schema_version: 1,
    partners: {source_url: PARTNERS, observed_at, catalog, cards},
    rules: {source_url: RULES, observed_at, article_html: article},
  };
}

async function main(file) {
  const profile = await mkdtemp(join(tmpdir(), 'loyalty-wings-'));
  const chrome = spawn(CHROME, ['--user-data-dir=' + profile, '--remote-debugging-pipe', '--no-first-run',
    '--no-default-browser-check', 'about:blank'], {stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe']});
  const exit = once(chrome, 'close').catch(() => {});
  const browser = new BrowserPipe(chrome);
  let stop;
  const cancelled = new Promise((_, reject) => {
    stop = () => reject(Error('capture stopped before completion'));
  });
  const deadline = setTimeout(stop, 150000);
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  try {
    const snapshot = await Promise.race([capture(browser), cancelled]);
    const json = JSON.stringify(snapshot);
    if (Buffer.byteLength(json) > 12_000_000) throw Error('snapshot exceeds size limit');
    const dir = await mkdtemp(join(dirname(resolve(file)), '.wings-output-'));
    try {
      await writeFile(join(dir, 'capture.json'), json, {mode: 0o600});
      await rename(join(dir, 'capture.json'), file);
    } finally { await rm(dir, {recursive: true, force: true}); }
    console.log('Captured public Wings partner cards:', snapshot.partners.cards.length);
  } finally {
    clearTimeout(deadline);
    process.removeListener('SIGTERM', stop);
    process.removeListener('SIGINT', stop);
    await browser.call('Browser.close').catch(() => {});
    if (chrome.exitCode === null) {
      const timer = setTimeout(() => chrome.kill(), 3000);
      const kill = setTimeout(() => chrome.kill('SIGKILL'), 6000);
      try { await exit; } finally { clearTimeout(timer); clearTimeout(kill); }
    }
    await rm(profile, {recursive: true, force: true, maxRetries: 3});
  }
}

if (process.argv.length !== 3) {
  console.error('Usage: node mac_ural_capture.mjs OUTPUT.json');
  process.exitCode = 2;
} else {
  main(process.argv[2]).catch(error => { console.error(error.message); process.exitCode = 1; });
}
