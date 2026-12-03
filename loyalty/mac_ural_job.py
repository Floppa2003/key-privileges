"""Daily public Ural capture on the Mac and verified delivery to the existing GitHub workflow."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

LABEL = 'local.loyalty.ural-collector'
REPO = 'Floppa2003/key-privileges'
BRANCH = 'loyalty-mac-data'
FILE = 'ural.json'
WORKFLOW = 'loyalty.yml'
STATE = Path.home() / 'Library' / 'Application Support' / 'loyalty-ural'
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


def observations(raw):
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('Unexpected capture size')
    data = json.loads(raw)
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
    def __init__(self, exe):
        self.exe = exe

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
        return self.api('contents/' + FILE + '?' + urlencode({'ref': BRANCH}), absent_ok=True)

    def upload(self, raw, now):
        local_sha = blob_id(raw)
        times = observations(raw)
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
            previous_times = observations(previous)
            if any(t > now + timedelta(minutes=5) for t in previous_times):
                raise ValueError('Stored observation is dated in the future')
            if all(p >= t for p, t in zip(previous_times, times)):
                return remote_sha
            if any(p > t for p, t in zip(previous_times, times)):
                raise ValueError('Refusing to replace a newer source observation')
        body = {'message': 'Update public Ural offers ' + times[0].astimezone(MOSCOW).date().isoformat(),
                'branch': BRANCH, 'content': base64.b64encode(raw).decode('ascii')}
        if remote:
            body['sha'] = remote['sha']
        reply = self.api('contents/' + FILE, method='PUT', body=body)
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
                if run.get('display_title') == 'Ural Mac ' + sha:
                    return run['id']
            if len(runs) < 100:
                return None
        raise RuntimeError('Could not check all recent workflow dispatches')

    def dispatch(self, sha):
        self.api('actions/workflows/' + WORKFLOW + '/dispatches', method='POST', body={
            'ref': 'main', 'inputs': {'sources': 'ural,ural_tiers', 'publish': 'true', 'mac_capture_sha': sha}})

    def run(self, run_id, sha):
        run = self.api('actions/runs/' + str(run_id))
        if (run.get('id') != run_id or run.get('repository', {}).get('full_name') != REPO or
                run.get('event') != 'workflow_dispatch' or run.get('head_branch') != 'main' or
                run.get('path') != '.github/workflows/' + WORKFLOW or
                run.get('display_title') != 'Ural Mac ' + sha):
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
    """Poll only the exact dispatched snapshot and bound retries of failed jobs."""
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
    gh.api('actions/runs/%s/rerun-failed-jobs' % run_id, method='POST')
    print(receipt['day'], 'requested failed-job retry:', run_id, retry + 1, flush=True)
    return True


def capture(args, destination):
    argv = [str(args.node), str(Path(__file__).resolve().with_name('mac_ural_capture.mjs')), str(destination)]
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        code = child.wait(timeout=200)
        if code:
            raise RuntimeError('Public Chrome collection failed (exit %s)' % code)
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()


def job(args):
    now = datetime.now(UTC)
    local = now.astimezone(MOSCOW)
    day = local.date().isoformat()
    if local.hour < 5:
        return
    state = args.state
    receipt_path = state / 'receipt.json'
    receipt = load(receipt_path)
    if receipt.get('day') == day and receipt.get('completed'):
        return
    gh = Github(args.gh)
    if receipt.get('day') == day and receipt.get('blob'):
        if follow_run(gh, receipt, receipt_path, now):
            return
    stage = state / 'pending.json'
    raw = stage.read_bytes() if stage.exists() else b''
    if not raw or any(t.astimezone(MOSCOW).date() != local.date() for t in observations(raw)):
        last = load(state / 'capture-attempt.json')
        if last.get('day') == day and is_recent(last.get('at'), now, 45):
            return
        save(state / 'capture-attempt.json', {'day': day, 'at': now.isoformat()})
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            dest = Path(tmp) / 'ural.json'
            capture(args, dest)
            if dest.stat().st_size > MAX_BYTES:
                raise ValueError('Oversized local capture')
            raw = dest.read_bytes()
            times = observations(raw)
            if any(t.astimezone(MOSCOW).date() != local.date() or
                   t > datetime.now(UTC) + timedelta(minutes=5) for t in times):
                raise ValueError('Local capture date differs from scheduled slot')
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
    plist = Path.home() / 'Library' / 'LaunchAgents' / (LABEL + '.plist')
    plist.parent.mkdir(parents=True, exist_ok=True)
    domain = 'gui/%s' % os.getuid()
    target = domain + '/' + LABEL
    task = {'Label': LABEL, 'ProgramArguments': ['/usr/bin/python3', str(Path(__file__).resolve()),
            '--state', str(args.state), '--node', str(args.node), '--gh', str(args.gh)],
            'RunAtLoad': True, 'StartCalendarInterval': [{'Minute': i} for i in (0, 15, 30, 45)],
            'ProcessType': 'Background', 'LimitLoadToSessionType': 'Aqua',
            'StandardOutPath': str(args.state / 'job.log'), 'StandardErrorPath': str(args.state / 'errors.log'),
            'Umask': 0o077}
    encoded = plistlib.dumps(task)
    loaded = subprocess.run(['/bin/launchctl', 'print', target], capture_output=True).returncode == 0
    if loaded and plist.exists() and plist.read_bytes() == encoded:
        return
    if loaded:
        subprocess.run(['/bin/launchctl', 'bootout', target], check=True)
    atomic_write(plist, encoded)
    subprocess.run(['/bin/launchctl', 'bootstrap', domain, str(plist)], check=True)
    subprocess.run(['/bin/launchctl', 'print', target], stdout=subprocess.DEVNULL, check=True)
    print('Registered', LABEL, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true', help='Register the current installed script as a user LaunchAgent')
    parser.add_argument('--state', type=Path, default=STATE)
    parser.add_argument('--node', type=Path, default=Path('/opt/homebrew/bin/node'))
    parser.add_argument('--gh', type=Path, default=Path('/opt/homebrew/bin/gh'))
    args = parser.parse_args()
    os.umask(0o077)
    args.state = args.state.expanduser().resolve()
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
        sys.exit(1)
