"""Replay the actual Mac collector with public fixtures and a virtual Chrome.

The two observed Moscow payloads are used only as transport test data. Synthetic
DOM region switches below are not evidence of Saint Petersburg offer terms.
"""
from pathlib import Path
import subprocess
import unittest


LIB = Path(__file__).resolve().parents[1]
SCRIPT = LIB / 'mac_mir_capture.mjs'
FIXTURE = Path(__file__).parent / 'fixtures/reconciled/mir_mac_partial_20261203.json'

HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const [script, fixturePath, mode, failure] = process.argv.slice(1);
const source = fs.readFileSync(script, 'utf8');
// Execute production helpers and collect unchanged; omit imports and the CLI.
const start = source.indexOf('const ORIGIN =');
const end = source.indexOf('\nasync function main(output)');
assert.ok(start > 0 && end > start, 'collector replay boundary changed');
const fixture = JSON.parse(fs.readFileSync(fixturePath, 'utf8'));
const clone = value => JSON.parse(JSON.stringify(value));
const origin = 'https://vamprivet.ru';
const saved = clone(fixture.details[0]);
const badURL = fixture.details[1].source_url;
const payloads = new Map(fixture.details.map(d => [d.source_url, {data: d.data}]));
const selected = new Set([...payloads.keys()].map(url => new URL(url).pathname));
const snapshot = {
  ...clone(fixture), status: 'collecting', completed_at: null,
  // Bounded replay: keep actual catalogue IDs and original membership only.
  scopes: fixture.scopes.map(scope => {
    const items = scope.items.filter(item => selected.has(item.url));
    assert.equal(items.length, 2);
    return {...clone(scope), items: clone(items), total: items.length, pages: 1};
  }),
  details: [clone(saved)], errors: [], catalog_complete: true,
};
const originalScopes = clone(snapshot.scopes);
let clock = Date.parse('2026-12-03T13:00:00Z'), timerID = 0;
const timers = new Map(), signals = new EventEmitter(), checkpoints = [];
class Clock extends Date {
  constructor(...args) { super(...(args.length ? args : [clock])); }
  static now() { return clock; }
}
const context = {
  URL, Buffer, Date: Clock, process: signals, console: {log() {}},
  sleep: async ms => { clock += ms; },
  setTimeout: (callback, ms) => {
    const id = ++timerID; timers.set(id, {callback, at: clock + ms}); return id;
  },
  clearTimeout: id => timers.delete(id),
};
const collect = vm.runInNewContext(source.slice(start, end) + '\ncollect;', context);

class FakeBrowser {
  constructor() {
    this.region = 'Москва и МО';
    this.pageURL = origin + '/promo/';
    this.bodies = new Map();
    this.sequence = 0;
    this.visits = [];
  }
  emit(method, params) {
    this.onEvent({sessionId: this.session, method, params});
  }
  response(path, payload, status = 200, request = null) {
    const requestId = 'public-' + ++this.sequence;
    const url = origin + path;
    if (request) this.emit('Network.requestWillBeSent', {
      requestId, request: {url, postData: JSON.stringify(request)},
    });
    this.bodies.set(requestId, JSON.stringify(payload));
    this.emit('Network.responseReceived', {requestId, response: {url, status}});
    this.emit('Network.loadingFinished', {requestId});
  }
  catalogue() {
    const scope = snapshot.scopes.find(s => s.region === this.region && s.payment === 'sbp');
    this.profile = scope;
    this.response(scope.source_path, {
      success: true, data: {counter: {qt: scope.total}, pageTitle: scope.title, items: scope.items},
    }, 200, {paymentType: scope.payment, page: 1});
  }
  isBadPair() { return this.region === 'Москва и МО' && this.pageURL === badURL; }
  async call(method, params = {}) {
    if (method === 'Target.createTarget') return {targetId: 'target'};
    if (method === 'Target.attachToTarget') return {sessionId: 'public-session'};
    if (method === 'Network.enable') return {};
    if (method === 'Network.getResponseBody') {
      assert.ok(this.bodies.has(params.requestId), 'unknown response body');
      return {body: this.bodies.get(params.requestId), base64Encoded: false};
    }
    assert.equal(method, 'Page.navigate', 'unexpected browser command');
    this.pageURL = params.url;
    if (params.url === origin + '/promo/') { this.catalogue(); return {}; }
    assert.ok(payloads.has(params.url), 'unexpected detail URL');
    this.visits.push({region: this.region, url: params.url});
    if (this.isBadPair()) {
      if (mode === 'transport') throw Error(failure);
      if (mode === 'denial') {
        this.response('/api/configs/client', {}, Number(failure)); return {};
      }
      if (mode === 'source_timeout') {
        this.response('/api/configs/client', {}, 503); return {};
      }
    }
    this.response('/api/configs/client', payloads.get(params.url));
    return {};
  }
  async evaluate(fn, value) {
    if (fn.name === 'domState') return {
      region: this.region, cards: clone(this.profile.items), pages: [{label: '1', selected: true}],
    };
    if (fn.name === 'click') {
      if (value.kind === 'region') { this.region = value.value; this.catalogue(); }
      else assert.ok(['confirm', 'regionButton'].includes(value.kind), 'unexpected UI action');
      return true;
    }
    assert.ok(payloads.has(this.pageURL), 'unexpected detail DOM query');
    if (this.isBadPair()) {
      if (mode === 'transport_dom') throw Error(failure);
      if (mode === 'source_dom') throw Error('public page DOM evaluation failed');
    }
    return {region: this.region, url: this.pageURL};
  }
}

(async () => {
  const browser = new FakeBrowser();
  let rejected;
  try { await collect(browser, snapshot, async () => checkpoints.push(clone(snapshot))); }
  catch (error) { rejected = error; }
  // Neither a failure nor a later success may alter the resumed observation.
  assert.deepEqual(snapshot.details[0], saved);
  assert.deepEqual(snapshot.scopes, originalScopes);
  assert.ok(checkpoints.length >= 1, 'no resumable checkpoint');
  assert.ok(checkpoints.every(value => JSON.stringify(value.details[0]) === JSON.stringify(saved)));
  assert.equal(timers.size, 0, 'capture deadline was not cleared');
  assert.equal(signals.listenerCount('SIGTERM'), 0);
  assert.equal(signals.listenerCount('SIGINT'), 0);
  const fatal = mode.startsWith('transport') || mode === 'denial';
  if (fatal) {
    assert.ok(rejected, 'fatal browser failure was swallowed');
    const expected = mode === 'denial' ? 'HTTP ' + failure + ' /api/configs/client' : failure;
    assert.equal(rejected.message, expected);
    assert.deepEqual(browser.visits, [{region: 'Москва и МО', url: badURL}],
      'collector navigated another pair after a fatal failure');
    assert.deepEqual(snapshot.details, [saved]);
    assert.equal(snapshot.status, 'collecting', 'failed capture was marked complete');
    assert.equal(snapshot.completed_at, null, 'collector invented a completed observation');
    assert.equal(snapshot.errors.length, 1);
    assert.equal(snapshot.errors[0].error, expected);
    assert.equal(snapshot.errors[0].source_url, badURL);
    assert.equal(checkpoints.length, 1, 'collector continued writing failed card checkpoints');
  } else {
    assert.equal(rejected, undefined, 'ordinary card failure aborted the capture');
    assert.equal(snapshot.status, 'partial');
    assert.equal(snapshot.details.length, 3, 'later valid regional cards were not retained');
    const attempts = mode === 'source_timeout' ? 2 : 1;
    assert.equal(browser.visits.length, attempts + 2);
    assert.ok(browser.visits.slice(0, attempts).every(v => v.region === 'Москва и МО' && v.url === badURL));
    assert.deepEqual(browser.visits.slice(attempts), fixture.details.map(d => ({
      region: 'Санкт-Петербург и ЛО', url: d.source_url,
    })));
    assert.equal(snapshot.errors.filter(error => error.phase === 'detail').length, 1);
    assert.equal(snapshot.errors[0].source_url, badURL);
    assert.deepEqual(checkpoints.at(-1).details, clone(snapshot.details), 'last success was not checkpointed');
    for (const detail of snapshot.details.slice(1)) {
      assert.deepEqual(clone({data: detail.data}), payloads.get(detail.source_url));
      assert.equal(detail.region_key, 'spb');
      assert.equal(detail.ui_region, 'Санкт-Петербург и ЛО');
    }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


class MirMacCaptureTests(unittest.TestCase):
    def replay(self, mode, failure=''):
        result = subprocess.run(
            ['node', '-e', HARNESS, str(SCRIPT), str(FIXTURE), mode, failure],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_browser_transport_failure_stops_at_first_bad_pair(self):
        for failure in ('Chrome timeout: Page.navigate', 'Chrome command failed: Page.navigate',
                        'Chrome disconnected'):
            with self.subTest(failure=failure):
                self.replay('transport', failure)

    def test_browser_dom_command_failure_also_stops(self):
        self.replay('transport_dom', 'Chrome timeout: Runtime.evaluate')

    def test_source_dom_error_preserves_partial_and_continues(self):
        self.replay('source_dom')

    def test_source_timeout_gets_one_retry_then_continues(self):
        self.replay('source_timeout')

    def test_explicit_source_denial_remains_fatal(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.replay('denial', str(status))


if __name__ == '__main__':
    unittest.main()
