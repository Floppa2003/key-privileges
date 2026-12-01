"""Replay the anonymous X5 route and owned detail sections observed on December 1."""
import unittest
from pathlib import Path

import x5_partners as x5


FIXTURES = Path(__file__).parent / 'fixtures_live'
CATALOGUE = (FIXTURES / 'x5-catalogue-20261201.txt').read_text()
DETAIL = (FIXTURES / 'x5-detail-20261201.html').read_text()
DATE = '2026-12-01T12:00:00+00:00'


class DeferredCatalogue(unittest.TestCase):
    def test_real_inventory_and_owned_offer_fields(self):
        cards = x5.current_cards(x5.decode_loader(CATALOGUE), 100)
        self.assertEqual(len(cards), 36)
        card = cards['01a0cce3-6e2e-7398-b2f2-06f4c43738ac']
        row = x5.current_detail(DETAIL, card, DATE)
        self.assertEqual(row['partner_name'], 'Аэрофлот Бонус')
        self.assertEqual(row['valid_until'], '2027-01-31')
        self.assertIsNone(row['valid_from'])
        self.assertIn('мил', row['benefit_text'])
        self.assertNotIn('Условия предложения', row['redemption_text'])
        self.assertNotIn('Может понравиться', row['conditions_text'])
        fields = x5.source_fields(row['details']['public_reward_evidence'])
        self.assertTrue(any(t['kind']=='earn_miles' for t in fields['terms']))

    def test_unresolved_promise_and_misbound_detail_fail_closed(self):
        with self.assertRaisesRegex(ValueError, 'promise'):
            x5.decode_loader(CATALOGUE.replace('P6:', 'P7:'))
        cards = x5.current_cards(x5.decode_loader(CATALOGUE), 100)
        with self.assertRaisesRegex(ValueError, 'heading|partner'):
            x5.current_detail(DETAIL, list(cards.values())[1], DATE)

    def test_promoted_partner_missing_from_catalogue_is_detected(self):
        data = x5.decode_loader(CATALOGUE)
        data['offers'] = [c for c in data['offers'] if c['id']!=data['carousel'][1]['id']]
        with self.assertRaisesRegex(ValueError, 'promoted'):
            x5.current_cards(data, 100)

    def test_verified_numeric_alias_and_new_ids_on_partial_run(self):
        import json
        from test_catalogue_expansion import bundle
        from sheets_normalized import prepare, SCHEMAS
        from source_lifecycle import reconcile_rows
        old = next(item['evidence'] for item in json.loads(
            (FIXTURES/'observed-x5-magnit-rewards-20261114.json').read_text())['records']
            if item['source']==x5.SOURCE and item['evidence']['native']=='202')
        cards = x5.current_cards(x5.decode_loader(CATALOGUE), 100)
        old_card = cards['01a0cce3-6e2e-7398-b2f2-06f4c43738ac']
        mapped = x5.current_detail(DETAIL, old_card, DATE)
        self.assertEqual(mapped['native_id'], old['native'])
        fresh_card = next(c for c in cards.values() if c['partnerName']=='Бомъ')
        new = x5.current_detail((FIXTURES/'x5-new-detail-20261201.html').read_text(),fresh_card,DATE)
        new_e = [r['details']['public_reward_evidence'] for r in (mapped,new)]
        previous = [SCHEMAS['parser_offers'], *prepare(bundle(x5.SOURCE,[old],now=DATE))['parser_offers']]
        partial = bundle(x5.SOURCE,new_e,now=DATE,errors=[{'reason':'access_challenge'}])
        incoming = prepare(partial)['parser_offers']
        self.assertEqual([r[0] for r in reconcile_rows(partial,previous,incoming)], [mapped['id'],new['id']])
        # Unmapped live numeric rows may have changed both their URL and headline.
        unresolved = next(item['evidence'] for item in json.loads(
            (FIXTURES/'observed-x5-magnit-rewards-20261114.json').read_text())['records']
            if item['source']==x5.SOURCE and '50 ОК' in item['evidence']['heading'])
        previous += prepare(bundle(x5.SOURCE,[unresolved],now=DATE))['parser_offers']
        self.assertEqual([r[0] for r in reconcile_rows(partial,previous,incoming)],[mapped['id']])
        complete = bundle(x5.SOURCE,new_e,now=DATE)
        result = reconcile_rows(complete,previous,prepare(complete)['parser_offers'])
        self.assertEqual({r[0] for r in result}, {mapped['id'],new['id'],previous[-1][0]})

    def test_detail_route_id_must_belong_to_the_offered_card(self):
        cards = x5.current_cards(x5.decode_loader(CATALOGUE),100)
        uuid = '01a0cce3-6e2e-7398-b2f2-06f4c43738ac'
        with self.assertRaisesRegex(ValueError,'identity'):
            x5.current_detail(DETAIL.replace(uuid,'01a0ce2b-0c96-7556-8dba-22421abf12e2'), cards[uuid], DATE)
