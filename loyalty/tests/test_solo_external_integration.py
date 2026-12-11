"""External SOLO rules keep PDF identity, source health and reader scope intact."""
import copy
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))

import public_reward_projection as projection
import solo_rules
from normalized import content_hash, validate_offer
from catalogue_view import record_row
from public_transport import catalog_post_allowed
from document_catalogue import document_sources
from test_solo_rules import EXPECTED_IDS, NOW, PublicJSON, ROOT, common, payloads

DOCUMENT = {
    'document_sha256': 'a' * 64,
    'public_aliases': ['https://www.visa.com.ge/content/fixture-rules.pdf'],
    'discovery_label': 'Current rules',
    'extraction_method': 'solo_source_owned_pdf_v1',
}
TRAVEL_IDS = ('visa:dragonpass:signature', 'visa:dragonpass:platinum',
              'visa:fasttrack_international:signature', 'visa:fasttrack_international:platinum')
SERVICES_IDS = ('visa:fasttrack_tbilisi:signature', 'visa:fasttrack_tbilisi:platinum', 'visa:concierge')


def profile(name, native_ids, *, failed=False):
    module = types.ModuleType(name)
    module.NATIVE_IDS = native_ids
    async def collect(client, report, now):
        if failed:
            report['errors'].append({'phase': name, 'reason': 'http_503', 'category': 'upstream_unavailable'})
            return [], {'complete': False}
        return [{'native_id': native} for native in native_ids], {'complete': True}
    module.collect = AsyncMock(side_effect=collect)
    return module


class SoloDocumentBindingTests(unittest.TestCase):
    def setUp(self):
        self.evidence = solo_rules._entries('debit', payloads()['debit'])[0]
        self.actual_fields = projection.fields

    def owned_fields(self, source, evidence):
        result = self.actual_fields(source, evidence)
        result['document_details'] = copy.deepcopy(DOCUMENT)
        return result

    def test_pdf_metadata_reaches_record_and_cannot_be_substituted_after_rehash(self):
        with patch.object(projection, 'fields', side_effect=self.owned_fields):
            row = projection.make_record('solo_public_rules', self.evidence, NOW)
            for key, value in DOCUMENT.items():
                self.assertEqual(row['details'].get(key), value)
            validate_offer(row)
            for key, replacement in (
                ('document_sha256', 'b' * 64),
                ('public_aliases', ['https://www.visa.com.ge/content/unrelated.pdf']),
                ('discovery_label', 'Unrelated terms'),
                ('extraction_method', 'unverified'),
            ):
                with self.subTest(key=key):
                    changed = copy.deepcopy(row)
                    changed['details'][key] = replacement
                    changed['content_sha256'] = content_hash(changed)
                    with self.assertRaisesRegex(ValueError, 'public_rewards_document_evidence_mismatch'):
                        validate_offer(changed)

    def test_common_projection_rechecks_document_binding(self):
        with patch.object(projection, 'fields', side_effect=self.owned_fields):
            row = projection.make_record('solo_public_rules', self.evidence, NOW)
            normalized = common(row)
            raw = copy.deepcopy(normalized['raw'])
            raw['details']['document_sha256'] = 'b' * 64
            with self.assertRaisesRegex(ValueError, 'public_rewards_document_evidence_mismatch'):
                projection.project_common(raw, normalized, None, None, None)

    def test_html_only_contract_rejects_an_injected_document(self):
        def html_only(source, evidence):
            result = self.actual_fields(source, evidence)
            result['document_details'] = {}
            return result
        with patch.object(projection, 'fields', side_effect=html_only):
            row = projection.make_record('solo_public_rules', self.evidence, NOW)
            row['details'].update(DOCUMENT)
            row['content_sha256'] = content_hash(row)
            with self.assertRaisesRegex(ValueError, 'public_rewards_document_evidence_mismatch'):
                validate_offer(row)

    def test_document_metadata_cannot_override_parser_identity(self):
        def malicious_fields(source, evidence):
            result = self.owned_fields(source, evidence)
            result['document_details']['public_reward_source'] = 'different'
            return result
        with patch.object(projection, 'fields', side_effect=malicious_fields):
            with self.assertRaisesRegex(ValueError, 'public_rewards_document_metadata_shape'):
                projection.make_record('solo_public_rules', self.evidence, NOW)

    def test_second_required_pdf_is_retained_and_bound_to_the_same_offer(self):
        extra = {**DOCUMENT, 'document_sha256': 'c' * 64,
                 'public_aliases': ['https://ramad.bog.ge/s3/cms/static/files/fixture.pdf'],
                 'discovery_label': 'Issuer FAQ'}
        def two_documents(source, evidence):
            result = self.owned_fields(source, evidence)
            result['document_details']['additional_documents'] = [extra]
            return result
        with patch.object(projection, 'fields', side_effect=two_documents):
            row = projection.make_record('solo_public_rules', self.evidence, NOW)
            raw = common(row)['raw']
            docs = document_sources([raw])
            self.assertEqual({doc['sha256'] for doc in docs}, {'a' * 64, 'c' * 64})
            self.assertEqual({doc['id'] for doc in docs}, {row['id']})
            for doc in docs:
                self.assertIn('Issuer FAQ' if doc['sha256'] == 'c' * 64 else 'Current rules', doc['labels'])
            row['details']['additional_documents'][0]['document_sha256'] = 'b' * 64
            row['content_sha256'] = content_hash(row)
            with self.assertRaisesRegex(ValueError, 'public_rewards_document_evidence_mismatch'):
                validate_offer(row)


class SoloExternalReaderTests(unittest.TestCase):
    def test_scoped_airport_access_reaches_reader_without_inventing_a_free_price(self):
        evidence = solo_rules._entries('debit', payloads()['debit'])[0]
        original_fields = projection.fields
        def source_fields(source, current):
            result = original_fields(source, current)
            result.update(benefit='Fast Track — доступ по Visa Signature; лимит требует сверки',
                          title='Fast Track — Visa Signature',
                          terms=[{'kind': 'partner_privilege',
                                  'fragment': 'Fast Track — доступ по Visa Signature; лимит требует сверки'}],
                          warnings=['source_conditions_conflict'])
            return result
        with patch.object(projection, 'fields', side_effect=source_fields):
            item = common(projection.make_record('solo_public_rules', evidence, NOW))
            row, reason = record_row(item, NOW[:10])
            self.assertIsNone(reason)
            self.assertEqual(row[2], source_fields('solo_public_rules', evidence)['benefit'])
            self.assertEqual(row[12], 'Условия требуют уточнения')
            self.assertNotRegex(row[2].lower(), r'бесплат|free')
            item['raw']['benefit'] = 'Free unlimited Fast Track'
            with self.assertRaisesRegex(ValueError, 'solo_reader_evidence_mismatch'):
                record_row(item, NOW[:10])


class SoloNavigationTransportTests(unittest.TestCase):
    def test_only_exact_public_navigation_tree_post_is_allowed(self):
        url = 'https://www.solo.ge/api/tree/getTree'
        self.assertTrue(catalog_post_allowed(url, {'checksum': None}))
        for bad_url, body in (
            (url, {}), (url, {'checksum': 'arbitrary'}),
            (url, {'checksum': None, 'write': True}),
            (url + '?mode=write', {'checksum': None}),
            (url + '#fragment', {'checksum': None}),
            (url.replace('www.solo.ge', 'evil.example'), {'checksum': None}),
            (url.replace('https:', 'http:'), {'checksum': None}),
            (url.replace('getTree', 'saveTree'), {'checksum': None}),
            (url.replace('www.solo.ge', 'user@www.solo.ge'), {'checksum': None}),
        ):
            with self.subTest(url=bad_url, body=body):
                self.assertFalse(catalog_post_allowed(bad_url, body))


class SoloRuleGroupsTests(unittest.IsolatedAsyncioTestCase):
    async def run_groups(self, *, base_failure=None, travel_failure=False, services_failure=False, limit=500):
        travel = profile('solo_visa_travel', TRAVEL_IDS, failed=travel_failure)
        services = profile('solo_visa_services', SERVICES_IDS, failed=services_failure)
        report = {'source_id': 'solo_public_rules', 'errors': []}
        with patch.dict(sys.modules, {'solo_visa_travel': travel, 'solo_visa_services': services}):
            rows = await solo_rules.collect(PublicJSON(payloads(), base_failure),
                {'id': 'solo_public_rules', 'url': ROOT}, report, NOW, limit)
        return rows, report

    async def test_complete_run_unions_eighteen_natives_once(self):
        rows, report = await self.run_groups()
        expected = EXPECTED_IDS | set(TRAVEL_IDS) | set(SERVICES_IDS)
        self.assertEqual({row['native_id'] for row in rows}, expected)
        self.assertEqual(report['errors'], [])
        self.assertEqual(set(report['native_inventory_v1']['ids']), expected)
        self.assertTrue(report['native_inventory_v1']['complete'])
        self.assertEqual(json.loads(report['coverage'])['accepted'], 18)

    async def test_external_failure_keeps_base_and_other_external_group(self):
        rows, report = await self.run_groups(travel_failure=True)
        self.assertEqual({row['native_id'] for row in rows}, EXPECTED_IDS | set(SERVICES_IDS))
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(len(report['native_inventory_v1']['ids']), 18)
        self.assertTrue(report['errors'])

    async def test_base_failure_still_returns_seven_verified_external_rules(self):
        rows, report = await self.run_groups(base_failure='insurance')
        self.assertEqual({row['native_id'] for row in rows}, set(TRAVEL_IDS) | set(SERVICES_IDS))
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertEqual(len(report['native_inventory_v1']['ids']), 18)
        self.assertEqual(report['errors'][0]['reason'], 'http_403')

    async def test_small_limit_cannot_create_a_complete_retirement_inventory(self):
        rows, report = await self.run_groups(limit=1)
        self.assertLessEqual(len(rows), 1)
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertIn('solo_rules_record_limit', [error['reason'] for error in report['errors']])

    async def test_silent_missing_group_is_an_error_not_an_ok_partial_inventory(self):
        travel = profile('solo_visa_travel', TRAVEL_IDS)
        travel.collect = AsyncMock(return_value=([], {}))
        services = profile('solo_visa_services', SERVICES_IDS)
        report = {'source_id': 'solo_public_rules', 'errors': []}
        with patch.dict(sys.modules, {'solo_visa_travel': travel, 'solo_visa_services': services}):
            rows = await solo_rules.collect(PublicJSON(payloads()),
                {'id': 'solo_public_rules', 'url': ROOT}, report, NOW, 500)
        self.assertEqual(len(rows), 14)
        self.assertIn('solo_rules_external_inventory_incomplete', [error['reason'] for error in report['errors']])
        self.assertFalse(report['native_inventory_v1']['complete'])


if __name__ == '__main__':
    unittest.main()
