"""Delivery/catch-up regressions, without inventing promotional content."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))

from mac_ural_job import Github, atomic_write, blob_id, follow_run, is_recent, load

FIX = Path(__file__).parent / 'fixtures' / 'reconciled'
PUBLIC = (FIX / 'ural_wings_rules_20261114.html').read_bytes()
NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


class MacUralDeliveryTests(unittest.TestCase):
    def test_exact_existing_blob_has_no_write(self):
        client = Github('/unused')
        with patch.object(client, 'file', return_value={'sha': blob_id(PUBLIC)}), \
                patch('mac_ural_job.observations', return_value=(NOW, NOW)), \
                patch.object(client, 'api') as api:
            self.assertEqual(client.upload(PUBLIC, NOW), blob_id(PUBLIC))
            api.assert_not_called()

    def test_newer_stored_observation_is_preserved(self):
        client = Github('/unused')
        prior = PUBLIC + b'\n'
        remote = {'sha': blob_id(prior), 'size': len(prior)}
        with patch.object(client, 'file', return_value=remote), \
                patch('mac_ural_job.observations', side_effect=[
                    (NOW - timedelta(hours=2), NOW - timedelta(hours=2)), (NOW, NOW)]), \
                patch.object(client, 'api', return_value=prior) as api:
            self.assertEqual(client.upload(PUBLIC, NOW), blob_id(prior))
            self.assertEqual(api.call_count, 1)
            self.assertEqual(api.call_args.kwargs, {'raw': True})

    def test_cannot_overwrite_only_one_newer_source(self):
        client = Github('/unused')
        prior = PUBLIC + b'\n'
        with patch.object(client, 'file', return_value={'sha': blob_id(prior), 'size': len(prior)}), \
                patch('mac_ural_job.observations', side_effect=[
                    (NOW - timedelta(hours=2), NOW), (NOW, NOW - timedelta(hours=2))]), \
                patch.object(client, 'api', return_value=prior):
            with self.assertRaisesRegex(ValueError, 'newer source'):
                client.upload(PUBLIC, NOW)

    def test_upload_must_read_back_exact_blob(self):
        client = Github('/unused')
        with patch.object(client, 'file', side_effect=[None, {'sha': '0' * 40}]), \
                patch('mac_ural_job.observations', return_value=(NOW, NOW)), \
                patch.object(client, 'api', return_value={'content': {'sha': blob_id(PUBLIC)}}):
            with self.assertRaisesRegex(RuntimeError, 'not verified'):
                client.upload(PUBLIC, NOW)

    def test_resume_finds_previous_dispatch_by_exact_sha(self):
        client = Github('/unused')
        sha = blob_id(PUBLIC)
        with patch.object(client, 'api', return_value={'workflow_runs': [
                {'display_title': 'Ural Mac ' + sha, 'id': 42}]}):
            self.assertEqual(client.existing_run(sha, '2026-12-03'), 42)

    def test_network_dispatch_retries_wait_thirty_minutes(self):
        self.assertTrue(is_recent((NOW - timedelta(minutes=29)).isoformat(), NOW, 30))
        self.assertFalse(is_recent((NOW - timedelta(minutes=30)).isoformat(), NOW, 30))

    def test_atomic_overwrite_matches_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'receipt.json'
            atomic_write(path, b'first')
            atomic_write(path, PUBLIC)
            self.assertEqual(path.read_bytes(), PUBLIC)
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_completion_requires_publish_job_success(self):
        client = Mock()
        client.run.return_value = {'status': 'completed', 'conclusion': 'success',
                                   'updated_at': NOW.isoformat()}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'receipt.json'
            receipt = {'day': '2026-12-03', 'blob': blob_id(PUBLIC), 'run_id': 42}
            client.published.return_value = False
            self.assertTrue(follow_run(client, receipt, path, NOW))
            self.assertNotIn('completed', load(path))
            client.published.return_value = True
            self.assertTrue(follow_run(client, receipt, path, NOW))
            self.assertTrue(load(path)['completed'])

    def test_workflow_failure_retries_are_bounded_and_delayed(self):
        client = Mock()
        client.run.return_value = {'status': 'completed', 'conclusion': 'failure',
                                   'updated_at': (NOW - timedelta(hours=1)).isoformat()}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'receipt.json'
            receipt = {'day': '2026-12-03', 'blob': blob_id(PUBLIC), 'run_id': 42}
            self.assertTrue(follow_run(client, receipt, path, NOW))
            self.assertEqual(client.api.call_count, 1)
            self.assertTrue(follow_run(client, receipt, path, NOW + timedelta(minutes=15)))
            self.assertEqual(client.api.call_count, 1)
            self.assertTrue(follow_run(client, receipt, path, NOW + timedelta(minutes=30)))
            self.assertEqual(client.api.call_count, 2)
            self.assertTrue(follow_run(client, receipt, path, NOW + timedelta(minutes=90)))
            self.assertEqual(client.api.call_count, 2)
            self.assertNotIn('completed', load(path))

    def test_foreign_workflow_identity_is_rejected(self):
        client = Github('/unused')
        with patch.object(client, 'api', return_value={'id': 42, 'head_branch': 'main'}):
            with self.assertRaisesRegex(ValueError, 'identity'):
                client.run(42, blob_id(PUBLIC))

    def test_completed_publish_survives_retry_of_other_jobs(self):
        client = Github('/unused')
        jobs = [
            {'id': 100, 'run_attempt': 1, 'name': 'publish', 'conclusion': 'success'},
            {'id': 200, 'run_attempt': 2, 'name': 'source-health', 'conclusion': 'success'},
        ]
        with patch.object(client, 'api', return_value={'total_count': 2, 'jobs': jobs}) as api:
            self.assertTrue(client.published(42))
            self.assertIn('filter=all', api.call_args.args[0])

    def test_newest_publish_attempt_takes_precedence(self):
        client = Github('/unused')
        jobs = [
            {'id': 200, 'run_attempt': 2, 'name': 'publish', 'conclusion': 'failure'},
            {'id': 100, 'run_attempt': 1, 'name': 'publish', 'conclusion': 'success'},
        ]
        with patch.object(client, 'api', return_value={'total_count': 2, 'jobs': jobs}):
            self.assertFalse(client.published(42))


if __name__ == '__main__':
    unittest.main()
