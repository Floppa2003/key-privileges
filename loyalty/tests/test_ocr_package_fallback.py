"""Exercise the collection workflow's actual shell setup without network or sudo."""
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/loyalty.yml'
SHIMS = {
    'sudo': 'exec "$@"',
    'apt-get': 'case "$*" in *poppler-utils*) exit "$BASE_STATUS";; *--download-only*) exit "$DOWNLOAD_STATUS";; *"$RUNNER_TEMP"*) exit 13;; esac',
    'dpkg': '[ "$1" = --install ] && [ -r "$2" ] && [ "$(stat -c %a "$RUNNER_TEMP")" = 700 ]',
    'apt-cache': 'echo "  Candidate: $CANDIDATE"',
    'curl': 'while [ "$1" != "--output" ]; do shift; done; echo damaged > "$2"',
    'tesseract': 'echo "$LANGUAGE_OUTPUT"',
}


class OcrPackageFallback(unittest.TestCase):
    def setup_job(self, failed=False, version='1:4.1.0-2', language='rus', verified=False, prerequisites=True):
        body = WORKFLOW.read_text().split('      - name: Install generic image-PDF OCR fallback\n', 1)[1]
        prefix = '        run: |\n'
        self.assertTrue(body.startswith(prefix))
        script = textwrap.dedent(body[len(prefix):].split('\n      - ', 1)[0])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root/'commands'
            shims = dict(SHIMS)
            if verified:
                # The real hash rejection is exercised separately; model an authenticated download.
                shims['sha256sum'] = 'cat >/dev/null'
            for command, response in shims.items():
                shim = root/command
                shim.write_text(f'#!/bin/sh\nprintf "%s %s\\n" "{command}" "$*" >> "$LOG"\n' + response + '\n')
                shim.chmod(0o755)
            env = dict(os.environ, PATH=tmp+':'+os.environ['PATH'], LOG=str(log), RUNNER_TEMP=tmp,
                       DOWNLOAD_STATUS=str(int(failed)), CANDIDATE=version, LANGUAGE_OUTPUT=language,
                       BASE_STATUS=str(int(not prerequisites)))
            result = subprocess.run(['bash','-e','-o','pipefail','-c',script], env=env, capture_output=True)
            return result.returncode, log.read_text()

    def test_apt_success_checks_language_without_mirror(self):
        status, log = self.setup_job()
        self.assertEqual(status, 0)
        self.assertIn('apt-get install -y poppler-utils tesseract-ocr', log)
        self.assertIn('--no-download', log)
        self.assertIn('tesseract --list-langs', log)
        self.assertNotIn('curl ', log)
        self.assertNotEqual(self.setup_job(language='eng')[0], 0)

    def test_damaged_mirror_bytes_are_never_installed(self):
        status, log = self.setup_job(failed=True)
        self.assertNotEqual(status, 0)
        self.assertIn('https://mirrors.edge.kernel.org/ubuntu/', log)
        self.assertNotIn('sudo apt-get install -y /', log)
        self.assertNotIn('sudo dpkg ', log)

    def test_verified_package_installs_from_owner_only_directory(self):
        status, log = self.setup_job(failed=True, verified=True)
        self.assertEqual(status, 0)
        self.assertIn('sudo dpkg --install ', log)
        self.assertIn('tesseract --list-langs', log)

    def test_missing_ocr_prerequisites_stop_before_mirror_install(self):
        status, log = self.setup_job(failed=True, verified=True, prerequisites=False)
        self.assertNotEqual(status, 0)
        self.assertNotIn('curl ', log)
        self.assertNotIn('sudo dpkg ', log)

    def test_changed_candidate_never_uses_pinned_old_package(self):
        status, log = self.setup_job(failed=True, version='newer')
        self.assertNotEqual(status, 0)
        self.assertNotIn('curl ', log)
