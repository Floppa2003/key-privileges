"""Daily public loyalty capture on the Mac and verified delivery to the existing GitHub workflow."""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
from urllib.parse import parse_qsl, urlencode, urlsplit
from zoneinfo import ZoneInfo

REPO = 'Floppa2003/key-privileges'
BRANCH = 'loyalty-mac-data'
WORKFLOW = 'loyalty.yml'
STATE_ROOT = Path.home() / 'Library' / 'Application Support'
SOURCE_SETS = {
    'ural': {'label': 'local.loyalty.ural-collector', 'directory': 'loyalty-ural',
             'file': 'ural.json', 'collector': 'mac_ural_capture.mjs', 'timeout': 200,
             'sources': 'ural,ural_tiers', 'title': 'Ural Mac ', 'name': 'Ural'},
    'mir': {'label': 'local.loyalty.mir-collector', 'directory': 'loyalty-mir',
            'file': 'mir.json', 'collector': 'mac_mir_capture.mjs', 'timeout': 3600,
            'sources': 'mir', 'title': 'Mir Mac ', 'name': 'Mir'},
    'gorod': {'label': 'local.loyalty.gorod-collector', 'directory': 'loyalty-gorod',
              'file': 'gorod.json', 'collector': 'mac_gorod_capture.mjs', 'timeout': 3600,
              'sources': 'gorod_public', 'title': 'Gorod Mac ', 'name': 'Gorod'},
}
SOURCES = {'partners': 'https://www.uralairlines.ru/partners/',
           'rules': 'https://www.uralairlines.ru/wings_rules/'}
MOSCOW = ZoneInfo('Europe/Moscow')
UTC = timezone.utc
MAX_BYTES = 12_000_000


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        stage = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            stage.unlink(missing_ok=True)
            raise
    try:
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def save(path, obj):
    atomic_write(path, json.dumps(obj, sort_keys=True).encode())


def load(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def stamp(value):
    observed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if observed.utcoffset() != timedelta(0):
        raise ValueError('Expected a UTC observation time')
    return observed


def mir_observations(data):
    fields = {'schema_version', 'started_at', 'completed_at', 'status', 'catalog_complete', 'scopes', 'details', 'errors'}
    if (set(data) != fields or type(data['schema_version']) is not int or data['schema_version'] != 1 or
            data['status'] != 'complete' or data['catalog_complete'] is not True or data['errors']):
        raise ValueError('Incomplete public Mir capture')
    scopes = data['scopes']
    expected = {(region, payment) for region in ('Москва и МО', 'Санкт-Петербург и ЛО') for payment in ('mir', 'sbp')}
    if len(scopes) != 4 or {(s['region'], s['payment']) for s in scopes} != expected:
        raise ValueError('Missing Mir catalogue scope')
    region_keys = {'Москва и МО': 'msk', 'Санкт-Петербург и ЛО': 'spb'}
    pairs = set()
    for scope in scopes:
        items = scope['items']
        if type(scope['total']) is not int or not 1 <= scope['total'] == len(items) <= 10000:
            raise ValueError('Incomplete Mir catalogue')
        links = {item['url'] for item in items}
        if len(links) != len(items) or any(not re.fullmatch(r'/promo/[a-z0-9_-]+/[a-z0-9_-]+/', url) for url in links):
            raise ValueError('Unexpected public Mir catalogue URL')
        pairs.update((region_keys[scope['region']], 'https://vamprivet.ru' + url) for url in links)
    details = data['details']
    if len(details) != len(pairs) or {(d['region_key'], d['source_url']) for d in details} != pairs:
        raise ValueError('Mir regional detail inventory differs from catalogues')
    if any(region_keys.get(d['ui_region']) != d['region_key'] for d in details):
        raise ValueError('Mir detail browser region differs from its capture scope')
    times = (data['started_at'], data['completed_at'], *(s['observed_at'] for s in scopes),
             *(d['observed_at'] for d in details))
    observed = tuple(stamp(value) for value in times)
    started, completed = observed[:2]
    if completed < started or any(t < started or t > completed for t in observed):
        raise ValueError('Mir observations outside their capture interval')
    return observed


def gorod_observations(data):
    fields = {'schema_version', 'source_url', 'started_at', 'completed_at', 'status', 'responses', 'errors'}
    if (set(data) != fields or type(data['schema_version']) is not int or data['schema_version'] != 1 or
            data['source_url'] != 'https://gorodtroika.ru/bonus-plus/coupons' or
            data['status'] != 'complete' or data['errors'] != [] or
            not isinstance(data['responses'], list) or not 1 <= len(data['responses']) <= 6501):
        raise ValueError('Incomplete public Gorod capture')
    response_fields = {'kind', 'url', 'observed_at', 'http_status', 'response_sha256', 'data'}
    observations = [stamp(data['started_at']), stamp(data['completed_at'])]
    seen = set()
    for response in data['responses']:
        if (set(response) != response_fields or response['http_status'] != 200 or
                not isinstance(response['data'], dict) or
                not re.fullmatch('[0-9a-f]{64}', response['response_sha256'])):
            raise ValueError('Invalid public Gorod response')
        url = urlsplit(response['url'])
        query = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        params = dict(query)
        if (url.scheme != 'https' or url.netloc != 'gorodtroika.ru' or url.fragment or
                len(params) != len(query)):
            raise ValueError('Unexpected public Gorod URL')
        kind = response['kind']
        if kind == 'json':
            allowed = {'region_id'}
            if url.path == '/api/system/regions':
                valid = params == {'region_id': '1'}
            elif url.path in ('/api/bonus_plus/partners', '/api/bonus_plus/coupons/partners'):
                partner = url.path == '/api/bonus_plus/partners'
                allowed |= {'limit', 'element_id'} | ({'spend_bonuses', 'search_id'} if partner else set())
                valid = (params.get('limit') == ('30' if partner else '10') and
                         (not partner or params.get('spend_bonuses') == '0') and
                         bool(re.fullmatch('[1-9][0-9]*', params.get('region_id', ''))) and
                         ('element_id' not in params or bool(re.fullmatch('[1-9][0-9]*', params['element_id']))))
            else:
                valid = False
            if not valid or not set(params) <= allowed or any(len(v) > 1000 for v in params.values()):
                raise ValueError('Unexpected public Gorod catalogue URL')
        elif kind in ('partner', 'coupon'):
            pattern = r'/partners/[1-9][0-9]*' if kind == 'partner' else r'/bonus-plus/coupons/[1-9][0-9]*'
            if query or not re.fullmatch(pattern, url.path):
                raise ValueError('Unexpected public Gorod detail URL')
        else:
            raise ValueError('Unexpected public Gorod response kind')
        key = (kind, url.path, tuple(sorted(query)))
        if key in seen:
            raise ValueError('Duplicate public Gorod response')
        seen.add(key)
        observations.append(stamp(response['observed_at']))
    started, completed = observations[:2]
    if completed < started or any(t < started or t > completed for t in observations):
        raise ValueError('Gorod observations outside their capture interval')
    return tuple(observations)


def observations(raw, source_set='ural'):
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('Unexpected capture size')
    data = json.loads(raw)
    if source_set == 'mir':
        return mir_observations(data)
    if source_set == 'gorod':
        return gorod_observations(data)
    if set(data) != {'schema_version', *SOURCES} or data['schema_version'] != 1:
        raise ValueError('Unsupported public capture')
    if set(data['partners']) != {'source_url', 'observed_at', 'cards', 'catalog'}:
        raise ValueError('Unexpected partner capture fields')
    if set(data['rules']) != {'source_url', 'observed_at', 'article_html'}:
        raise ValueError('Unexpected rules capture fields')
    if not data['partners']['cards'] or not data['partners']['catalog']['partners'] or not data['rules']['article_html']:
        raise ValueError('Incomplete public capture')
    if any(data[key]['source_url'] != url for key, url in SOURCES.items()):
        raise ValueError('Unexpected public source')
    return tuple(stamp(data[key]['observed_at']) for key in SOURCES)


def blob_id(raw):
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


class Github:
    def __init__(self, exe, source_set='ural'):
        self.exe = exe
        self.source_set = source_set
        self.profile = SOURCE_SETS[source_set]

    def api(self, path, method='GET', body=None, *, absent_ok=False, raw=False):
        args = [str(self.exe), 'api', '--hostname', 'github.com', '--method', method]
        if raw:
            args.extend(['-H', 'Accept: application/vnd.github.raw+json'])
        if body is not None:
            args.extend(['--input', '-'])
        proc = subprocess.run(args + ['repos/' + REPO + '/' + path],
                              input=json.dumps(body).encode() if body is not None else b'',
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90,
                              env={**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1'})
        if proc.returncode:
            error = re.search(rb'HTTP (\d{3})\b', proc.stderr)
            status = int(error[1]) if error else None
            if absent_ok and status == 404:
                return None
            raise RuntimeError('GitHub %s %s failed (%s)' %
                               (method, path.split('?', 1)[0], status or 'client/network error'))
        if raw:
            return proc.stdout
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def file(self):
        return self.api('contents/' + self.profile['file'] + '?' + urlencode({'ref': BRANCH}), absent_ok=True)

    def upload(self, raw, now):
        local_sha = blob_id(raw)
        times = observations(raw, self.source_set)
        if self.source_set in ('mir', 'gorod'):
            times = times[:2]  # Completed capture interval is stable when the catalogue changes size or order.
        remote = self.file()
        if remote:
            remote_sha = remote['sha']
            if remote_sha == local_sha:
                return local_sha
            if not re.fullmatch('[0-9a-f]{40}', remote_sha) or not 0 < remote['size'] <= MAX_BYTES:
                raise ValueError('Invalid stored snapshot metadata')
            previous = self.api('git/blobs/' + remote_sha, raw=True)
            if blob_id(previous) != remote_sha:
                raise ValueError('Stored snapshot readback mismatch')
            previous_times = observations(previous, self.source_set)
            if self.source_set in ('mir', 'gorod'):
                previous_times = previous_times[:2]
            if any(t > now + timedelta(minutes=5) for t in previous_times):
                raise ValueError('Stored observation is dated in the future')
            if all(p >= t for p, t in zip(previous_times, times)):
                return remote_sha
            if any(p > t for p, t in zip(previous_times, times)):
                raise ValueError('Refusing to replace a newer source observation')
        body = {'message': 'Update public ' + self.profile['name'] + ' offers ' + times[0].astimezone(MOSCOW).date().isoformat(),
                'branch': BRANCH, 'content': base64.b64encode(raw).decode('ascii')}
        if remote:
            body['sha'] = remote['sha']
        reply = self.api('contents/' + self.profile['file'], method='PUT', body=body)
        if reply['content']['sha'] != local_sha or (self.file() or {}).get('sha') != local_sha:
            raise RuntimeError('Uploaded GitHub blob was not verified')
        return local_sha

    def existing_run(self, sha, day):
        endpoint = 'actions/workflows/' + WORKFLOW + '/runs?'
        since = datetime.fromisoformat(day).replace(tzinfo=MOSCOW).astimezone(UTC)
        args = {'event': 'workflow_dispatch', 'branch': 'main', 'per_page': 100,
                'created': '>=' + since.isoformat(timespec='seconds').replace('+00:00', 'Z')}
        for page in range(1, 11):
            response = self.api(endpoint + urlencode(dict(args, page=page)))
            runs = response['workflow_runs']
            for run in runs:
                if run.get('display_title') == self.profile['title'] + sha:
                    return run['id']
            if len(runs) < 100:
                return None
        raise RuntimeError('Could not check all recent workflow dispatches')

    def dispatch(self, sha):
        inputs = {'sources': self.profile['sources'], 'publish': 'true', 'mac_capture_sha': sha}
        if self.source_set != 'ural':
            inputs['mac_capture_source'] = self.source_set
        self.api('actions/workflows/' + WORKFLOW + '/dispatches', method='POST', body={
            'ref': 'main', 'inputs': inputs})

    def run(self, run_id, sha):
        run = self.api('actions/runs/' + str(run_id))
        if (run.get('id') != run_id or run.get('repository', {}).get('full_name') != REPO or
                run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main' or
                run.get('path') != '.github/workflows/' + WORKFLOW or
                run.get('display_title') != self.profile['title'] + sha):
            raise ValueError('Workflow identity does not match the delivered capture')
        return run

    def published(self, run_id):
        reply = self.api('actions/runs/%s/jobs?filter=all&per_page=100' % run_id)
        jobs = reply['jobs']
        if reply.get('total_count') != len(jobs):
            raise ValueError('Incomplete publication job status')
        publish = [j for j in jobs if j.get('name') == 'publish']
        latest = max(publish, key=lambda job: (job['run_attempt'], job['id']), default={})
        return latest.get('conclusion') == 'success'


def is_recent(value, now, minutes):
    return value and -60 <= (now - stamp(value)).total_seconds() < minutes * 60


def follow_run(gh, receipt, path, now):
    """Poll the exact dispatched snapshot and regenerate attempt-scoped artifacts on retry."""
    run_id = receipt.get('run_id') or gh.existing_run(receipt['blob'], receipt['day'])
    if run_id is None:
        return False
    receipt['run_id'] = run_id
    run = gh.run(run_id, receipt['blob'])
    receipt['run_status'] = run['status']
    receipt['run_conclusion'] = run.get('conclusion')
    save(path, receipt)
    if run['status'] != 'completed':
        return True
    if run.get('conclusion') == 'success' and gh.published(run_id):
        receipt['completed'] = True
        receipt['verified_at'] = now.isoformat()
        save(path, receipt)
        print(receipt['day'], 'Sheets publication verified:', run_id, flush=True)
        return True
    retry = receipt.get('rerun_count', 0)
    if retry >= 2 or is_recent(receipt.get('rerun_attempt_at') or run['updated_at'], now, 30):
        return True
    receipt['rerun_count'] = retry + 1
    receipt['rerun_attempt_at'] = now.isoformat()
    save(path, receipt)
    gh.api('actions/runs/%s/rerun' % run_id, method='POST')
    print(receipt['day'], 'requested workflow retry:', run_id, retry + 1, flush=True)
    return True


def capture(args, destination):
    profile = SOURCE_SETS[args.source_set]
    argv = [str(args.node), str(Path(__file__).resolve().with_name(profile['collector'])), str(destination)]
    started = datetime.now(UTC)
    attempts = args.state / 'attempts'
    attempts.mkdir(mode=0o700, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix=started.strftime('%Y%m%dT%H%M%SZ-'), dir=attempts))
    result = {'source_set': args.source_set, 'started_at': started.isoformat(), 'status': 'failed'}
    child = None
    try:
        with (directory / 'collector.stdout.log').open('wb', buffering=0) as stdout, \
                (directory / 'collector.stderr.log').open('wb', buffering=0) as stderr:
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                     start_new_session=True)
            code = child.wait(timeout=profile['timeout'])
            if code:
                raise RuntimeError('Public Chrome collection failed (exit %s); diagnostics: %s' % (code, directory))
            if destination.stat().st_size > MAX_BYTES:
                raise ValueError('Oversized local capture')
            raw = destination.read_bytes()
            times = observations(raw, args.source_set)
            if any(t.astimezone(MOSCOW).date() != started.astimezone(MOSCOW).date() or
                   t > datetime.now(UTC) + timedelta(minutes=5) for t in times):
                raise ValueError('Local capture date differs from scheduled slot')
            result['status'] = 'success'
            return raw
    except Exception as exc:
        result['error'] = {'type': type(exc).__name__, 'message': str(exc), 'traceback': traceback.format_exc()}
        raise
    finally:
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
        result['exit_code'] = child.returncode if child is not None else None
        result['finished_at'] = datetime.now(UTC).isoformat()
        try:
            if result['status'] == 'failed':
                checkpoint = destination
                if args.source_set in ('mir', 'gorod') and result['exit_code'] != 0:
                    checkpoint = Path(str(destination) + '.partial')
                if checkpoint.exists():
                    size = checkpoint.stat().st_size
                    result['checkpoint'] = {'name': checkpoint.name, 'bytes': size}
                    if size <= MAX_BYTES:
                        shutil.copyfile(checkpoint, directory / checkpoint.name)
        except OSError as exc:
            result['diagnostic_error'] = {'type': type(exc).__name__, 'message': str(exc)}
            traceback.print_exc()
        try:
            save(directory / 'result.json', result)
        except OSError:
            if result['status'] == 'success':
                raise
            traceback.print_exc()
        print(started.isoformat(), 'Capture diagnostics:', directory, flush=True)


def job(args):
    now = datetime.now(UTC)
    if getattr(args, 'not_before', None) and now < args.not_before:
        return
    local = now.astimezone(MOSCOW)
    day = local.date().isoformat()
    if local.hour < 5:
        return
    state = args.state
    receipt_path = state / 'receipt.json'
    receipt = load(receipt_path)
    if receipt.get('day') == day and receipt.get('completed'):
        return
    gh = Github(args.gh, args.source_set)
    if receipt.get('day') == day and receipt.get('blob'):
        if follow_run(gh, receipt, receipt_path, now):
            return
    stage = state / 'pending.json'
    raw = stage.read_bytes() if stage.exists() else b''
    if not raw or any(t.astimezone(MOSCOW).date() != local.date() for t in observations(raw, args.source_set)):
        last = load(state / 'capture-attempt.json')
        if last.get('day') == day and is_recent(last.get('at'), now, 45):
            return
        save(state / 'capture-attempt.json', {'day': day, 'at': now.isoformat()})
        workspace = nullcontext(state) if args.source_set == 'mir' else tempfile.TemporaryDirectory(dir=state)
        with workspace as folder:
            name = 'capture.json' if args.source_set == 'mir' else SOURCE_SETS[args.source_set]['file']
            dest = Path(folder) / name
            raw = capture(args, dest)
            atomic_write(stage, raw)
    sha = gh.upload(raw, datetime.now(UTC))
    if receipt.get('day') != day or receipt.get('blob') != sha:
        receipt = {'day': day, 'blob': sha}
    run_id = gh.existing_run(sha, day)
    if run_id:
        receipt['run_id'] = run_id
    else:
        if is_recent(receipt.get('dispatch_attempt_at'), now, 30):
            return
        receipt['dispatch_attempt_at'] = datetime.now(UTC).isoformat()
        save(receipt_path, receipt)
        gh.dispatch(sha)
    receipt['dispatch_accepted'] = True
    save(receipt_path, receipt)
    print(day, 'verified upload and workflow dispatch:', sha, flush=True)


def install(args):
    label = SOURCE_SETS[args.source_set]['label']
    plist = Path.home() / 'Library' / 'LaunchAgents' / (label + '.plist')
    plist.parent.mkdir(parents=True, exist_ok=True)
    domain = 'gui/%s' % os.getuid()
    target = domain + '/' + label
    task = {'Label': label, 'ProgramArguments': ['/usr/bin/python3', str(Path(__file__).resolve()),
            '--source-set', args.source_set,
            '--state', str(args.state), '--node', str(args.node), '--gh', str(args.gh)],
            'RunAtLoad': True, 'StartCalendarInterval': [{'Minute': i} for i in (0, 15, 30, 45)],
            'ProcessType': 'Standard', 'LimitLoadToSessionType': 'Aqua',
            'StandardOutPath': str(args.state / 'job.log'), 'StandardErrorPath': str(args.state / 'errors.log'),
            'Umask': 0o077}
    if getattr(args, 'not_before', None):
        task['ProgramArguments'].extend(['--not-before', args.not_before.isoformat()])
    encoded = plistlib.dumps(task)
    loaded = subprocess.run(['/bin/launchctl', 'print', target], capture_output=True).returncode == 0
    if loaded and plist.exists() and plist.read_bytes() == encoded:
        return
    if loaded:
        subprocess.run(['/bin/launchctl', 'bootout', target], check=True)
    atomic_write(plist, encoded)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(plist)], check=True)
    subprocess.run(['/bin/launchctl', 'print', target], stdout=subprocess.DEVNULL, check=True)
    print('Registered', label, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true', help='Register the current installed script as a user LaunchAgent')
    parser.add_argument('--not-before', type=stamp,
                        help='Do not collect, upload or dispatch before this UTC timestamp')
    parser.add_argument('--source-set', choices=SOURCE_SETS, default='ural')
    parser.add_argument('--state', type=Path)
    parser.add_argument('--node', type=Path, default=Path('/opt/homebrew/bin/node'))
    parser.add_argument('--gh', type=Path, default=Path('/opt/homebrew/bin/gh'))
    args = parser.parse_args()
    os.umask(0o077)
    args.state = (args.state or STATE_ROOT / SOURCE_SETS[args.source_set]['directory']).expanduser().resolve()
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.install:
        install(args)
        return
    with (args.state / 'job.lock').open('a+') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        job(args)


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(datetime.now(UTC).isoformat(), type(exc).__name__, str(exc), file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)
