"""Delivery/catch-up regressions, without inventing promotional content."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))

from mac_ural_job import Github, atomic_write, blob_id, capture, follow_run, is_recent, job, load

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
            client.api.assert_called_with('actions/runs/42/rerun', method='POST')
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

    def test_mir_dispatch_cannot_update_ural_scope(self):
        client = Github('/unused', 'mir')
        with patch.object(client, 'api') as api:
            client.dispatch(blob_id(PUBLIC))
            inputs = api.call_args.kwargs['body']['inputs']
            self.assertEqual(inputs, {'sources': 'mir', 'publish': 'true',
                                     'mac_capture_source': 'mir', 'mac_capture_sha': blob_id(PUBLIC)})
            client.file()
            self.assertIn('contents/mir.json?', api.call_args.args[0])

    def test_mir_cannot_reuse_an_ural_dispatch_receipt(self):
        client = Github('/unused', 'mir')
        run = {'id': 42, 'repository': {'full_name': 'Floppa2003/key-privileges'},
               'event': 'workflow_dispatch', 'head_branch': 'main',
               'path': '.github/workflows/loyalty.yml', 'display_title': 'Ural Mac ' + blob_id(PUBLIC)}
        with patch.object(client, 'api', return_value=run):
            with self.assertRaisesRegex(ValueError, 'identity'):
                client.run(42, blob_id(PUBLIC))

    def test_mir_catalogue_size_changes_compare_capture_intervals(self):
        client = Github('/unused', 'mir')
        prior = PUBLIC + b'\n'
        with patch.object(client, 'file', return_value={'sha': blob_id(prior), 'size': len(prior)}), \
                patch('mac_ural_job.observations', side_effect=[
                    (NOW - timedelta(hours=2), NOW - timedelta(hours=1)),
                    (NOW - timedelta(minutes=45), NOW, NOW - timedelta(minutes=30))]), \
                patch.object(client, 'api', return_value=prior) as api:
            self.assertEqual(client.upload(PUBLIC, NOW), blob_id(prior))
            self.assertEqual(api.call_count, 1)

    def test_interrupted_mir_capture_keeps_checkpoint_and_throttles_retry(self):
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW

        def interrupted(args, destination):
            self.assertEqual(destination, args.state / 'capture.json')
            Path(str(destination) + '.partial').write_text('{"status":"collecting"}')
            raise RuntimeError('interrupted')

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(state=Path(tmp), source_set='mir', gh=Path('/unused'))
            with patch('mac_ural_job.datetime', FixedClock), \
                    patch('mac_ural_job.capture', side_effect=interrupted) as capture, \
                    patch('mac_ural_job.Github') as client:
                with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                    job(args)
                self.assertEqual((args.state / 'capture.json.partial').read_text(), '{"status":"collecting"}')
                self.assertFalse((args.state / 'pending.json').exists())
                job(args)
                self.assertEqual(capture.call_count, 1)
                client.return_value.upload.assert_not_called()


class MacCaptureDiagnosticsTests(unittest.TestCase):
    def test_failed_attempt_retains_child_output_and_checkpoint_after_successful_retry(self):
        observed = (FIX / 'mir_mac_partial_20261203.json').read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            collector = state / 'mac_mir_capture.mjs'
            collector.write_text(
                'from pathlib import Path\nimport sys\n'
                f'Path(sys.argv[1] + ".partial").write_bytes({observed!r})\n'
                'print("Finished failed details=0 errors=1", flush=True)\n'
                'print("Chrome timeout: Target.createTarget", file=sys.stderr, flush=True)\n'
                'sys.exit(1)\n')
            args = SimpleNamespace(state=state, source_set='mir', node=Path(sys.executable))
            with patch('mac_ural_job.__file__', str(state / 'mac_ural_job.py')):
                with self.assertRaisesRegex(RuntimeError, 'exit 1'):
                    capture(args, state / 'capture.json')
                attempts = list((state / 'attempts').glob('*'))
                self.assertEqual(len(attempts), 1)
                failed = attempts[0]
                self.assertIn('Target.createTarget', (failed / 'collector.stderr.log').read_text())
                self.assertIn('details=0', (failed / 'collector.stdout.log').read_text())
                self.assertEqual((failed / 'capture.json.partial').read_bytes(), observed)
                result = load(failed / 'result.json')
                self.assertEqual((result['status'], result['exit_code']), ('failed', 1))
                self.assertEqual(result['error']['type'], 'RuntimeError')
                self.assertIn('Traceback', result['error']['traceback'])
                collector.write_text('from pathlib import Path\nimport sys\n'
                                     'Path(sys.argv[1] + ".partial").write_text("replacement")\n'
                                     'Path(sys.argv[1]).write_text("completed capture")\n'
                                     'print("Finished complete", flush=True)\n')
                # Date/parser behavior is covered by the snapshot tests; this
                # retry checks that the diagnostic files survive replacement.
                with patch('mac_ural_job.observations', return_value=(datetime.now(timezone.utc),)):
                    capture(args, state / 'capture.json')
            self.assertEqual(len(list((state / 'attempts').glob('*'))), 2)
            self.assertEqual((failed / 'capture.json.partial').read_bytes(), observed)
            self.assertEqual(load(failed / 'result.json'), result)
            succeeded = next(p for p in (state / 'attempts').iterdir() if p != failed)
            self.assertEqual(load(succeeded / 'result.json')['status'], 'success')

    def test_timeout_preserves_partial_child_output_and_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'mac_mir_capture.mjs').write_text(
                'import sys, time\n'
                'print("waiting for matching public detail", flush=True)\n'
                'time.sleep(60)\n')
            args = SimpleNamespace(state=state, source_set='mir', node=Path(sys.executable))
            with patch('mac_ural_job.__file__', str(state / 'mac_ural_job.py')), \
                    patch.dict('mac_ural_job.SOURCE_SETS', {'mir': {
                        'collector': 'mac_mir_capture.mjs', 'timeout': 0.25}}):
                with self.assertRaises(subprocess.TimeoutExpired):
                    capture(args, state / 'capture.json')
            self.assertTrue((state / 'attempts').is_dir())
            attempt = next((state / 'attempts').iterdir())
            result = json.loads((attempt / 'result.json').read_text())
            self.assertEqual(result['error']['type'], 'TimeoutExpired')
            self.assertEqual(result['status'], 'failed')
            self.assertIsNotNone(result['exit_code'])
            self.assertIn('matching public detail', (attempt / 'collector.stdout.log').read_text())

    def test_exit_zero_invalid_output_is_archived_as_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'mac_ural_capture.mjs').write_text(
                'from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text("{}")\n')
            args = SimpleNamespace(state=state, source_set='ural', node=Path(sys.executable))
            with patch('mac_ural_job.__file__', str(state / 'mac_ural_job.py')):
                with self.assertRaisesRegex(ValueError, 'Unsupported public capture'):
                    capture(args, state / 'ural.json')
            attempt = next((state / 'attempts').iterdir())
            result = load(attempt / 'result.json')
            self.assertEqual((result['status'], result['exit_code']), ('failed', 0))
            self.assertEqual(result['error']['type'], 'ValueError')
            self.assertEqual((attempt / 'ural.json').read_text(), '{}')

    def test_failed_checkpoint_copy_preserves_the_original_exception(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / 'mac_ural_capture.mjs').write_text(
                'from pathlib import Path\nimport sys\nPath(sys.argv[1]).write_text("{}")\nsys.exit(1)\n')
            args = SimpleNamespace(state=state, source_set='ural', node=Path(sys.executable))
            with patch('mac_ural_job.__file__', str(state / 'mac_ural_job.py')), \
                    patch('mac_ural_job.shutil.copyfile', side_effect=OSError('copy failed')):
                with self.assertRaisesRegex(RuntimeError, 'exit 1'):
                    capture(args, state / 'ural.json')
            result = load(next((state / 'attempts').iterdir()) / 'result.json')
            self.assertEqual(result['error']['type'], 'RuntimeError')
            self.assertEqual(result['diagnostic_error']['type'], 'OSError')


if __name__ == '__main__':
    unittest.main()
