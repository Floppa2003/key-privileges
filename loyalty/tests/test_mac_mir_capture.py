"""Replay the actual Mac collector with public fixtures and a virtual Chrome.

The two observed Moscow payloads are used only as transport test data. Synthetic
DOM region switches below are not evidence of Saint Petersburg offer terms.
"""
from pathlib import Path
import subprocess
import unittest


LIB = Path(__file__).resolve().parents[1]
SCRIPT = LIB / 'mac_mir_capture.mjs'
URAL_SCRIPT = LIB / 'mac_ural_capture.mjs'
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
  URL, Buffer, Date: Clock, process: signals, console: {log() {}, error() {}},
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
    if (method === 'Target.createTarget') {
      assert.equal(params.background, true, 'collector requested an active browser tab');
      return {targetId: 'target'};
    }
    if (method === 'Target.attachToTarget') return {sessionId: 'public-session'};
    if (method === 'Target.closeTarget') return {success: true};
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


PROCESS_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const vm = require('node:vm');
const {EventEmitter, once} = require('node:events');
const {PassThrough} = require('node:stream');
const {StringDecoder} = require('node:string_decoder');
const {tmpdir} = require('node:os');
const {dirname, join, resolve} = require('node:path');
const {setTimeout: sleep} = require('node:timers/promises');
const [script, mode] = process.argv.slice(1);

(async () => {
  const source = await fs.readFile(script, 'utf8');
  const start = source.indexOf('const ');
  const end = source.indexOf('\nif (process.argv.length');
  const directory = await fs.mkdtemp(join(tmpdir(), 'collector-regression-'));
  const output = join(directory, 'capture.json');
  const stderr = [], launches = [], commands = [];
  let clock = Date.now();
  class Clock extends Date {
    constructor(...args) { super(...(args.length ? args : [clock])); }
    static now() { return clock; }
  }
  const signals = new EventEmitter();
  const spawn = (executable, args, options) => {
    launches.push({executable, args, options});
    const child = new EventEmitter();
    child.exitCode = null;
    child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
    child.kill = () => { child.exitCode = 1; child.emit('exit', 1); child.emit('close', 1); };
    child.stdio[3].on('data', data => {
      for (const raw of data.toString('utf8').split('\0').filter(Boolean)) {
        const request = JSON.parse(raw);
        commands.push(request);
        let result = {};
        if (request.method === 'Target.createTarget') result = {targetId: 'target-' + request.id};
        if (request.method === 'Target.attachToTarget') result = {sessionId: request.params.targetId};
        let response = {id: request.id, result};
        if (mode === 'unsupported' && request.method === 'Target.createTarget' && request.params.hidden) {
          response = {id: request.id, error: {code: -32602, message: 'Hidden targets unsupported'}};
        } else if (request.method === 'Page.navigate' && mode !== 'http_denial') {
          response = {id: request.id, error: {code: -32000, message: 'Navigation cancelled by browser'}};
        }
        queueMicrotask(() => {
          if (request.method === 'Page.navigate' && mode === 'http_denial') {
            const params = {requestId: 'document-' + request.id, type: 'Document'};
            child.stdio[4].write(JSON.stringify({sessionId: request.sessionId,
              method: 'Network.requestWillBeSent', params: {...params, request: {url: request.params.url, method: 'GET'}}}) + '\0');
            child.stdio[4].write(JSON.stringify({sessionId: request.sessionId,
              method: 'Network.responseReceived', params: {...params, response: {url: request.params.url, status: 403}}}) + '\0');
          }
          child.stdio[4].write(JSON.stringify(response) + '\0');
          if (request.method === 'Browser.close') {
            child.exitCode = 0;
            child.emit('exit', 0);
            child.emit('close', 0);
          }
        });
      }
    });
    return child;
  };
  const context = {
    URL, Buffer, Date: Clock, StringDecoder, process: signals, spawn, once,
    ...fs, tmpdir, dirname, join, resolve, sleep: async ms => { clock += ms; }, setTimeout, clearTimeout,
    console: {log() {}, error: (...args) => stderr.push(args.join(' '))},
  };
  try {
    const main = vm.runInNewContext(source.slice(start, end) + '\nmain;', context);
    await main(output);
    assert.equal(signals.exitCode, 1, 'failed capture reported a successful process exit');
    assert.equal(launches.length, 1);
    const {args, options} = launches[0];
    const profile = args.find(arg => arg.startsWith('--user-data-dir=')).split('=')[1];
    assert.equal(await fs.access(profile).then(() => true, () => false), false,
      'temporary collector profile survived failed capture');
    assert.equal(await fs.access(output).then(() => true, () => false), false,
      'failed capture published a completed snapshot');
    if (mode === 'focus') {
      assert.ok(args.includes('--no-startup-window'), 'Chrome startup opened a visible window');
      assert.ok(!args.some(arg => arg.startsWith('--headless')), 'collector changed the browser mode');
      assert.ok(!args.includes('about:blank'), 'startup URL opened a visible window');
      assert.ok(args.includes('--remote-debugging-pipe'));
      assert.ok(!args.some(arg => arg.startsWith('--remote-debugging-port')));
      assert.equal(options.stdio[2], 'inherit', 'Chrome diagnostics were discarded');
      const targets = commands.filter(c => c.method === 'Target.createTarget');
      assert.equal(targets[0].params.newWindow, true);
      assert.equal(targets[0].params.windowState, 'minimized');
      assert.equal(targets[0].params.focus, false);
      assert.ok(targets.every(c => c.params.background === true));
      assert.ok(targets.slice(1).length > 0);
      assert.ok(targets.slice(1).every(c => c.params.hidden === true && !c.params.newWindow));
      const close = commands.findIndex(c => c.method === 'Target.closeTarget' && c.params.targetId === 'target-' + targets[0].id);
      assert.ok(close > commands.indexOf(targets.at(-1)), 'bootstrap closed before hidden tabs existed');
      assert.ok(close < commands.findIndex(c => c.method === 'Page.navigate'), 'bootstrap survived source navigation');
    } else {
      const diagnostics = stderr.map(line => JSON.parse(line));
      const method = mode === 'unsupported' ? 'Target.createTarget' : 'Page.navigate';
      const failure = diagnostics.find(event => event.method === method);
      assert.ok(failure, 'Chrome failure omitted its failed protocol method');
      if (mode === 'unsupported') {
        assert.equal(failure.cdp_code, -32602);
        assert.equal(failure.cdp_message, 'Hidden targets unsupported');
        assert.equal(commands.filter(c => c.method === 'Target.createTarget').length, 2,
          'collector tried another visible target after hidden mode failed');
        assert.ok(!commands.some(c => c.method === 'Page.navigate'));
      } else if (mode === 'http_denial') {
        assert.match(failure.error, /HTTP 403/);
        assert.match(failure.source_url, /^https:\/\/www\.uralairlines\.ru\/(partners|wings_rules)\/$/);
        assert.ok(!commands.some(c => c.method === 'Runtime.evaluate'), 'collector continued after HTTP refusal');
      } else {
        assert.equal(failure.cdp_code, -32000);
        assert.equal(failure.cdp_message, 'Navigation cancelled by browser');
        assert.match(failure.source_url, /^https:\/\/(vamprivet\.ru\/promo\/|www\.uralairlines\.ru\/partners\/)$/);
        assert.match(failure.stack, /Error: Chrome command failed: Page.navigate/);
      }
      assert.equal(failure.phase, 'run');
    }
  } finally {
    await fs.rm(directory, {recursive: true, force: true});
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
'''


ERROR_HARNESS = r'''
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const {PassThrough} = require('node:stream');
const {StringDecoder} = require('node:string_decoder');
const [script, mode] = process.argv.slice(1);
const source = fs.readFileSync(script, 'utf8');
const stderr = [];
const api = vm.runInNewContext(source.slice(source.indexOf('const '), source.indexOf('\nif (process.argv.length')) +
  '\n({BrowserClass: typeof Browser === "function" ? Browser : BrowserPipe, reportError});', {
    URL, Buffer, StringDecoder, setTimeout, clearTimeout,
    console: {error: value => stderr.push(JSON.parse(value))},
  });
const child = new EventEmitter();
child.stdio = [null, null, null, new PassThrough(), new PassThrough()];
child.stdio[3].on('data', data => {
  const command = JSON.parse(data.toString('utf8').replace(/\0$/, ''));
  if (mode === 'pipe') {
    child.stdio[3].emit('error', Object.assign(Error('write EPIPE'), {code: 'EPIPE'}));
  } else {
    child.stdio[4].write(JSON.stringify({id: command.id, result: {
      result: {type: 'object', subtype: 'error', objectId: 'private-remote-object'},
      exceptionDetails: {text: 'Uncaught', lineNumber: 7, columnNumber: 3,
        exception: {description: 'TypeError: Cannot read properties of null\n' + 'bounded frame\n'.repeat(300),
          objectId: 'private-remote-object'}},
    }}) + '\0');
  }
});
(async () => {
  const browser = new api.BrowserClass(child);
  browser.pageURL = 'https://vamprivet.ru/promo/';
  try {
    if (script.endsWith('mac_mir_capture.mjs')) await browser.evaluate(() => null);
    else await browser.evaluate('public-session', 'https://www.uralairlines.ru/partners/', () => null);
    assert.fail('browser failure resolved successfully');
  } catch (error) { api.reportError(error, {phase: 'run'}); }
  assert.equal(stderr.length, 1);
  const error = stderr[0];
  assert.equal(error.method, 'Runtime.evaluate');
  assert.ok(error.stack.includes('Error:'), 'collector stack was discarded');
  if (mode === 'pipe') {
    assert.equal(error.cdp_code, 'EPIPE');
    assert.equal(error.cdp_message, 'write EPIPE');
  } else {
    assert.equal(error.page_error?.text, 'Uncaught');
    assert.ok(error.page_error?.description.startsWith('TypeError: Cannot read properties of null'));
    assert.ok(error.page_error.description.length <= 2000);
    assert.equal(error.page_error.line, 7);
    assert.equal(error.page_error.column, 3);
    assert.ok(!JSON.stringify(error).includes('private-remote-object'));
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

    def test_scheduled_collectors_keep_chrome_invisible_and_isolated(self):
        for script in (SCRIPT, URAL_SCRIPT):
            with self.subTest(script=script.name):
                self.run_process(script, 'focus')

    def test_browser_failure_keeps_protocol_detail_url_and_stack(self):
        for script in (SCRIPT, URAL_SCRIPT):
            with self.subTest(script=script.name):
                self.run_process(script, 'diagnostics')

    def test_unsupported_hidden_target_stops_without_a_visible_fallback(self):
        for script in (SCRIPT, URAL_SCRIPT):
            with self.subTest(script=script.name):
                self.run_process(script, 'unsupported')

    def test_wings_document_refusal_keeps_url_and_stops_before_extraction(self):
        self.run_process(URAL_SCRIPT, 'http_denial')

    def test_dom_exception_and_broken_pipe_keep_their_original_cause(self):
        for script in (SCRIPT, URAL_SCRIPT):
            for mode in ('dom', 'pipe'):
                with self.subTest(script=script.name, failure=mode):
                    result = subprocess.run(
                        ['node', '-e', ERROR_HARNESS, str(script), mode],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_process(self, script, mode):
        result = subprocess.run(
            ['node', '-e', PROCESS_HARNESS, str(script), mode],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
