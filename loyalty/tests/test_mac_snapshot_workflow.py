"""Run the actual snapshot-loader shell against a local data branch, without Actions."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/loyalty.yml'


class MacSnapshotWorkflowTests(unittest.TestCase):
    def run_loader(self, source='gorod', scope='gorod_public', exact=True, mismatch=False):
        step = WORKFLOW.read_text().split('      - name: Read public Mac snapshots as data from the owner branch\n', 1)[1]
        script = textwrap.dedent(step.split('        run: |\n', 1)[1].split('\n      - ', 1)[0])
        raw = {name: ('{"source":"' + name + '"}\n').encode() for name in ('ural', 'mir', 'gorod')}
        blob = hashlib.sha1(b'blob ' + str(len(raw['gorod'])).encode() + b'\0' + raw['gorod']).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, work, output = (root / p for p in ('origin', 'work', 'output'))
            for path in (origin, work, output): path.mkdir()
            def git(*args, cwd=origin):
                return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)
            git('init', '-b', 'loyalty-mac-data')
            for name, data in raw.items(): (origin / (name + '.json')).write_bytes(data)
            git('add', '.')
            git('-c', 'user.name=Snapshot Test', '-c', 'user.email=snapshot@example.invalid', 'commit', '-m', 'public data')
            git('init', '-b', 'test', cwd=work)
            git('remote', 'add', 'origin', str(origin), cwd=work)
            env = dict(os.environ, EXPECTED_BLOB=('f' * 40 if mismatch else blob) if exact else '',
                       CAPTURE_SOURCE=source, SOURCE_IDS=scope, RUNNER_TEMP=str(output))
            result = subprocess.run(['bash', '-c', script], cwd=work, env=env, capture_output=True, text=True)
            files = {path.name: path.read_bytes() for path in output.iterdir()}
            return result, files, raw

    def test_exact_gorod_delivery_reads_requested_blob(self):
        result, files, raw = self.run_loader()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files.get('mac-gorod.json'), raw['gorod'])

    def test_scheduled_collection_also_loads_optional_gorod(self):
        result, files, raw = self.run_loader(exact=False, scope='')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(files, {'mac-' + name + '.json': data for name, data in raw.items()})

    def test_wrong_blob_is_never_delivered(self):
        result, files, _ = self.run_loader(mismatch=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('mac-gorod.json', files)

    def test_requested_gorod_cannot_publish_mir_scope(self):
        result, files, _ = self.run_loader(scope='mir')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(files, {})


if __name__ == '__main__':
    unittest.main()
