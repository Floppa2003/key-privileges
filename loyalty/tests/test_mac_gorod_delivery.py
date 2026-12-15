"""Gorod delivery must keep its own scope, real dates and scheduled activation."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import mac_ural_job as scheduler

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
ROOT = 'https://gorodtroika.ru/bonus-plus/coupons'


def capture_data():
    return {'schema_version': 1, 'source_url': ROOT,
            'started_at': (NOW - timedelta(minutes=2)).isoformat(),
            'completed_at': NOW.isoformat(), 'status': 'complete', 'errors': [],
            'responses': [{'kind': 'json',
                           'url': 'https://gorodtroika.ru/api/system/regions?region_id=1',
                           'observed_at': (NOW - timedelta(minutes=1)).isoformat(),
                           'http_status': 200, 'response_sha256': 'a' * 64,
                           'data': {'elements': [{'id': 1, 'name': 'Москва и Московская область'}]}}]}


class MacGorodDeliveryTests(unittest.TestCase):
    def client(self):
        try:
            return scheduler.Github('/unused', 'gorod')
        except KeyError:
            self.fail('Gorod cannot select its own delivery profile')

    def test_delivery_selects_only_gorod_and_binds_exact_snapshot(self):
        client = self.client()
        with patch.object(client, 'api') as api:
            client.dispatch('a' * 40)
            self.assertEqual(api.call_args.kwargs['body'], {
                'ref': 'main', 'inputs': {'sources': 'gorod_public', 'publish': 'true',
                    'mac_capture_source': 'gorod', 'mac_capture_sha': 'a' * 40}})
            client.file()
            self.assertEqual(api.call_args.args[0], 'contents/gorod.json?ref=loyalty-mac-data')

    def test_delivery_cannot_accept_mir_publication_as_gorod_success(self):
        client = self.client()
        run = {'id': 42, 'repository': {'full_name': 'Floppa2003/key-privileges'},
               'event': 'workflow_dispatch', 'head_branch': 'main',
               'path': '.github/workflows/loyalty.yml', 'display_title': 'Mir Mac ' + 'a' * 40}
        with patch.object(client, 'api', return_value=run):
            with self.assertRaisesRegex(ValueError, 'identity'):
                client.run(42, 'a' * 40)

    def test_delivery_preserves_each_source_observation_time(self):
        data = capture_data()
        try:
            times = scheduler.observations(json.dumps(data).encode(), 'gorod')
        except ValueError as exc:
            self.fail('Valid Gorod source observations were rejected: ' + str(exc))
        self.assertEqual(times, (NOW - timedelta(minutes=2), NOW, NOW - timedelta(minutes=1)))

    def test_incomplete_or_foreign_receipts_are_not_uploaded(self):
        for mutation in ('partial', 'error', 'foreign', 'future', 'duplicate', 'extra_field'):
            with self.subTest(mutation=mutation):
                data = capture_data()
                if mutation == 'partial': data['status'] = 'partial'
                if mutation == 'error': data['errors'] = [{'reason': 'detail_unavailable'}]
                if mutation == 'foreign': data['responses'][0]['url'] = 'https://example.com/api/system/regions?region_id=1'
                if mutation == 'future': data['responses'][0]['observed_at'] = (NOW + timedelta(seconds=1)).isoformat()
                if mutation == 'duplicate': data['responses'].append(dict(data['responses'][0]))
                if mutation == 'extra_field': data['responses'][0]['cookies'] = 'must not be delivered'
                with self.assertRaises(ValueError):
                    scheduler.observations(json.dumps(data).encode(), 'gorod')

    def test_newer_capture_interval_survives_inventory_size_change(self):
        client = self.client()
        raw = json.dumps(capture_data()).encode()
        prior = raw + b'\n'
        with patch.object(client, 'file', return_value={'sha': scheduler.blob_id(prior), 'size': len(prior)}), \
                patch('mac_ural_job.observations', side_effect=[
                    (NOW - timedelta(hours=2), NOW - timedelta(hours=1)),
                    (NOW - timedelta(minutes=45), NOW, NOW - timedelta(minutes=30))]), \
                patch.object(client, 'api', return_value=prior) as api:
            self.assertEqual(client.upload(raw, NOW), scheduler.blob_id(prior))
            self.assertEqual(api.call_count, 1)

    def test_scheduled_activation_prevents_capture_and_github_calls(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None): return NOW

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(state=Path(tmp), source_set='ural', gh=Path('/unused'),
                                   not_before=NOW + timedelta(hours=1))
            with patch('mac_ural_job.datetime', Clock), patch('mac_ural_job.Github') as github, \
                    patch('mac_ural_job.capture', side_effect=AssertionError('Capture started before activation')):
                scheduler.job(args)
                github.assert_not_called()
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_installation_preserves_activation_gate_in_launch_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = home / 'state'
            state.mkdir()
            args = SimpleNamespace(state=state, source_set='ural', node=Path('/node'),
                                   gh=Path('/gh'), not_before=NOW + timedelta(hours=1))
            with patch('mac_ural_job.Path.home', return_value=home), \
                    patch('mac_ural_job.subprocess.run', return_value=subprocess.CompletedProcess([], 0)):
                scheduler.install(args)
            task = plistlib.loads((home / 'Library/LaunchAgents/local.loyalty.ural-collector.plist').read_bytes())
            argv = task['ProgramArguments']
            self.assertIn('--not-before', argv)
            self.assertEqual(argv[argv.index('--not-before') + 1], '2026-12-15T13:00:00+00:00')


if __name__ == '__main__':
    unittest.main()
