"""Verified SOLO service access must survive the final reader, not only ingestion."""
import asyncio
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))
from catalogue_view import record_row
from solo_catalog import collect, FILTERED_ROOT, SOURCE
from test_solo_catalog import ReplayClient, common, fixture, NOW


class SoloReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = fixture()
        cls.report = {'source_id': SOURCE, 'errors': []}
        rows = asyncio.run(collect(ReplayClient(data['pages'], data['fallback_detail_ka']),
                                   {'id': SOURCE, 'url': FILTERED_ROOT}, cls.report, NOW, 500))
        cls.rows = {row['native_id']: row for row in rows}
        cls.normalized = {native: common(row) for native, row in cls.rows.items()}

    def test_concrete_card_services_and_nonnumeric_perks_reach_reader(self):
        expected = {
            'campaign:15369': 'Fast Track',
            'campaign:15370': 'travel insurance',
            'campaign:15372': 'Concierge',
            'campaign:15388': 'Fast Track',
            'campaign:15392': '$25 food or beverage voucher',
            'campaign:16445': 'discount',
            'campaign:16999': '3 nights instead of 4',
            'campaign:17006': '3 nights instead of 4',
            'campaign:17817': 'Business Lounge',
            'campaign:19635': 'special rate',
        }
        for native, literal in expected.items():
            with self.subTest(native=native):
                row, reason = record_row(self.normalized[native], NOW[:10])
                self.assertIsNone(reason)
                self.assertIn(literal, row[2])

    def test_complete_source_inventory_accounts_for_future_and_generic_ads(self):
        self.assertEqual(len(self.rows), 106)
        self.assertEqual(self.report['errors'], [])
        inventory = self.report['native_inventory_v1']
        self.assertTrue(inventory['complete'])
        self.assertEqual(inventory['excluded'], {
            'campaign:20436': 'not_started_offer',
            'campaign:20456': 'not_started_offer',
            'campaign:18824': 'no_concrete_partner_benefit',
        })
        for native, item in self.normalized.items():
            with self.subTest(native=native):
                row, reason = record_row(item, NOW[:10])
                self.assertIsNone(reason)
                self.assertEqual(row[13], item['id'])

    def test_reader_cannot_replace_the_source_owned_headline_after_validation(self):
        item = copy.deepcopy(self.normalized['campaign:15370'])
        item['raw']['benefit'] = 'Free unlimited insurance for everyone'
        with self.assertRaisesRegex(ValueError, 'solo_reader_evidence_mismatch'):
            record_row(item, NOW[:10])

    def test_club_lounge_headline_is_the_perk_instead_of_check_instructions(self):
        row, reason = record_row(self.normalized['campaign:14810'], NOW[:10])
        self.assertIsNone(reason)
        self.assertIn('SOLO Club', row[2])
        self.assertIn('unlimited free access', row[2])
        self.assertNotEqual(row[2], 'Check information about free visits')
        for literal in ('max. 5 guests per visit', 'total 10 guests per year'):
            self.assertIn(literal, '\n'.join(row[2:6]))

    def test_rate_disagreement_is_not_mislabeled_as_a_date_problem(self):
        row, reason = record_row(self.normalized['campaign:19669'], NOW[:10])
        self.assertIsNone(reason)
        self.assertEqual(row[12], 'Условия требуют уточнения')
        date_row, _ = record_row(self.normalized['campaign:19741'], NOW[:10])
        self.assertEqual(date_row[12], 'Проверь срок')


if __name__ == '__main__':
    unittest.main()
