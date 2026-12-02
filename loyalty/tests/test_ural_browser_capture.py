"""Regression on two expanded airline partner cards and an original rules article."""
import json
from pathlib import Path
import sys
import unittest

from bs4 import BeautifulSoup

LIB = Path(__file__).parents[1]
sys.path.insert(0, str(LIB))

from ural_browser_capture import prepare_observation, URAL_URL
from ural_partner_terms import coupon_list_terms

FIX = Path(__file__).parent / 'fixtures' / 'reconciled'


class UralBrowserCaptureTests(unittest.TestCase):
    def setUp(self):
        self.capture = json.loads((FIX / 'ural_expanded_coupons_20261203.json').read_text())

    def test_real_cards_retain_tier_codes_and_own_expiry(self):
        rows = {row[19]: row for row in prepare_observation(self.capture)}
        hotel = rows['#partner_3172']
        self.assertEqual(json.loads(hotel[10]), ['крылья7', 'крылья10', 'крылья13'])
        self.assertIn('крылья13 для золотой карты', hotel[9])
        self.assertIn('через агентство бонусы/скидки не предоставляются', hotel[8])
        travel = rows['#partner_616166']
        self.assertEqual(json.loads(travel[10]), ['URAL3', 'URAL5'])
        self.assertEqual(travel[13:15], ['2026-04-30', 'expired_by_published_end'])
        self.assertEqual(json.loads(travel[20])['browser_observation']['mode'], 'manual_public_browser')

    def test_offer_does_not_inherit_expiry_for_a_different_partner_or_second_offer(self):
        card = next(c for c in self.capture['cards'] if c['id'] == 'partner_616166')
        soup = BeautifulSoup(card['html'], 'html.parser')
        section = soup.select_one('.uan-styled-text')
        self.assertIsNone(coupon_list_terms(section, 'partner_3172')[1])
        other = BeautifulSoup(self.capture['cards'][0]['html'], 'html.parser').select_one('.uan-styled-text')
        section.append(other)
        self.assertIsNone(coupon_list_terms(section, card['id'])[1])

    def test_mismatched_card_identity_and_category_receipts_rejected(self):
        original_id = self.capture['cards'][0]['id']
        self.capture['cards'][0]['id'] = self.capture['cards'][1]['id']
        with self.assertRaisesRegex(ValueError, 'identity_mismatch'):
            prepare_observation(self.capture)
        self.capture['cards'][0]['id'] = original_id
        self.capture['cards'][0]['category_text'] = ''
        with self.assertRaisesRegex(ValueError, 'category_evidence_mismatch'):
            prepare_observation(self.capture)

    def test_complete_article_uses_existing_tier_ids(self):
        file = FIX / 'ural_wings_rules_20261114.html'
        rows = prepare_observation({'source_url': URAL_URL, 'article_html': file.read_text(),
                                    'observed_at': '2026-11-14T00:00:00Z', 'time_precision': 'minute'})
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row[8].count('в размере 1000 бонусных рублей') == 2 for row in rows))
        self.assertEqual(json.loads(rows[0][20])['browser_observation']['sha256'],
                         json.loads(file.with_suffix('.json').read_text())['sha256'])


if __name__ == '__main__':
    unittest.main()
