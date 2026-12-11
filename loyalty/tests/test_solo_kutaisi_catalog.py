"""The selected catalogue must retain Kutaisi's linked PDF in the reader."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import solo_catalog
from catalogue_view import record_row
from normalized import validate_offer
from public_reward_projection import validate_record
from source_diagnostics import ParseError, ReadError
from test_solo_card_products import ProductReplayClient, PROFILE, ROOT, SOURCE, NOW
from test_solo_catalog import common

PDF_URL = 'https://www.visa.com.ge/content/dam/VCOM/regional/cemea/georgia/pay-with-visa/promotions/lunge-operational-checklist.pdf'
PDF_SHA = '95e349a31875ecfc979b2390bfdd7ec91cc2ba6ff1951c967f65c879912d9e61'


def collect(failures=None):
    client = ProductReplayClient()
    client.browser.failures.update(failures or {})
    report = dict(source_id=SOURCE, errors=[])
    rows = asyncio.run(solo_catalog.collect(client,
        {'id': SOURCE, 'url': ROOT, 'catalogue_profiles': [PROFILE]}, report, NOW, 500))
    return rows, report


class KutaisiCatalogueTests(unittest.TestCase):
    def kutaisi(self, rows):
        return next(row for row in rows if row['native_id'] == 'campaign:17817')

    def test_selected_catalogue_publishes_operating_terms_and_exact_pdf_with_both_dates(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'PDF_CAPTURE_DIR': directory}):
            rows, report = collect()
            row = self.kutaisi(rows)
            self.assertEqual(row['details']['public_reward_evidence']['projection_version'], 4)
            self.assertEqual((len(rows), report['discovered'], report['errors']), (107, 110, []))
            self.assertTrue(report['native_inventory_v1']['complete'])
            self.assertEqual(row['details']['document_sha256'], PDF_SHA)
            expected = Path(__file__).with_name('fixtures_live') / 'solo_visa_kutaisi' / 'lounge-operational-checklist.pdf'
            self.assertEqual((Path(directory) / (PDF_SHA + '.pdf')).read_bytes(), expected.read_bytes())
            self.assertEqual(row['valid_until'], '2026-12-31')
            self.assertIn('source_date_conflict', row['warnings'])
            self.assertNotIn('linked_terms_not_fetched', row['warnings'])
            for phrase in ('24/7', '3 часа', '35 USD', 'младше 6', '2027-05-28', '31.12.2026'):
                self.assertIn(phrase, row['conditions_text'])
            validate_offer(row)
            validate_record(row)
            rendered, reason = record_row(common(row), NOW[:10])
            self.assertIsNone(reason)
            visible = '\n'.join(str(value) for value in rendered)
            for phrase in ('3 часа', '2027-05-28', 'Проверь срок'):
                self.assertIn(phrase, visible)
            reads = json.loads(report['coverage'])['linked_pdf_reads']
            bound, = [read for read in reads if read['native'] == 'campaign:17817']
            self.assertEqual((bound['url'], bound['document_sha256'], bound['pages']), (PDF_URL, PDF_SHA, 5))

    def test_failed_operational_read_preserves_partial_coverage_instead_of_api_only_terms(self):
        rows, report = collect({PDF_URL: ReadError('http_403', status=403)})
        self.assertNotIn('campaign:17817', {row['native_id'] for row in rows})
        self.assertNotIn('campaign:17817', report['native_inventory_v1']['excluded'])
        self.assertFalse(report['native_inventory_v1']['complete'])
        error, = report['errors']
        self.assertEqual((error['native'], error['phase'], error['request_url'], error['reason']),
                         ('campaign:17817', 'linked_pdf', PDF_URL, 'http_403'))

    def test_new_attachment_requires_its_version_and_old_evidence_still_replays(self):
        rows, _ = collect()
        row = self.kutaisi(rows)
        evidence = row['details']['public_reward_evidence']
        self.assertIn('visa_kutaisi', evidence)
        for mutation in ('missing', 'previous', 'wrong_attachment'):
            changed = copy.deepcopy(evidence)
            if mutation == 'missing':
                del changed['visa_kutaisi']
            elif mutation == 'previous':
                changed['projection_version'] = 3
            else:
                changed['visa_hotels'] = next(value for value in rows if value['native_id'] == 'campaign:15392')['details']['public_reward_evidence']['visa_hotels']
            with self.subTest(mutation=mutation), self.assertRaises(ParseError):
                solo_catalog.source_fields(changed)
        historical = copy.deepcopy(evidence)
        historical['projection_version'] = 3
        del historical['visa_kutaisi']
        fields = solo_catalog.source_fields(historical)
        self.assertEqual(fields['native'], row['native_id'])
        self.assertEqual(fields['document_details'], {})
        self.assertNotIn('24/7', fields['conditions'])
