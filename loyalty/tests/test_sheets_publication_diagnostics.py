"""Publisher failures must be actionable without exposing payloads or credentials."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import sheets_normalized


class PublicationDiagnosticsTests(unittest.TestCase):
    def test_missing_dependency_names_module_and_frames_without_private_values(self):
        secret = 'private-token-and-sheet-payload'
        code = compile("raise ModuleNotFoundError(secret, name='playwright.async_api')",
                       '/private/account/work/validator.py', 'exec')
        try:
            exec(code, {'secret': secret})
        except ModuleNotFoundError as exc:
            report = sheets_normalized.publication_failure(exc)
        encoded = json.dumps(report)
        self.assertEqual(report['mode'], 'normalized_publication_failed')
        self.assertIs(report['verified'], False)
        self.assertEqual(report['errors'][0]['type'], 'ModuleNotFoundError')
        self.assertEqual(report['errors'][0]['missing_module'], 'playwright.async_api')
        self.assertEqual(report['errors'][0]['frames'][-1],
                         {'file': 'validator.py', 'line': 1, 'function': '<module>'})
        self.assertNotIn(secret, encoded)
        self.assertNotIn('/private/account', encoded)
        self.assertNotIn('raise ModuleNotFoundError', encoded)

    def test_wrapped_missing_module_retains_cause_and_rejects_non_module_name(self):
        try:
            try:
                raise ModuleNotFoundError('private inner message', name='token@example.invalid/secret')
            except ModuleNotFoundError as cause:
                raise RuntimeError('private wrapper message') from cause
        except RuntimeError as exc:
            report = sheets_normalized.publication_failure(exc)
        self.assertEqual([x['type'] for x in report['errors']],
                         ['RuntimeError', 'ModuleNotFoundError'])
        self.assertNotIn('missing_module', report['errors'][1])
        self.assertNotIn('private', json.dumps(report))
        self.assertNotIn('token@example', json.dumps(report))

    def test_exception_cycles_and_long_tracebacks_are_bounded(self):
        first = RuntimeError('secret')
        second = ValueError('secret')
        first.__cause__ = second
        second.__cause__ = first
        report = sheets_normalized.publication_failure(first)
        self.assertEqual(len(report['errors']), 2)
        def descend(depth):
            if depth:
                return descend(depth - 1)
            raise ValueError('private message')
        try:
            descend(30)
        except ValueError as exc:
            report = sheets_normalized.publication_failure(exc)
        self.assertEqual(len(report['errors'][0]['frames']), 20)
        self.assertEqual(report['errors'][0]['frames'][-1]['function'], 'descend')

    def test_cli_failure_emits_structured_diagnostic_and_fails_before_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'invalid.json'
            path.write_text('{private invalid payload', encoding='utf-8')
            result = subprocess.run([sys.executable, str(LIB / 'sheets_normalized.py'),
                                     '--input', str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertIs(report['verified'], False)
        self.assertEqual(report['errors'][0]['type'], 'JSONDecodeError')
        self.assertTrue(any(f['file'] == 'sheets_normalized.py'
                            for f in report['errors'][0]['frames']))
        self.assertNotIn('private invalid payload', result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
