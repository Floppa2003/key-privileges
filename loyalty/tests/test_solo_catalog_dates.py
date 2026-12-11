"""Offer-owned expiry dates; historical projections keep their exact wording."""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
import solo_catalog as solo
from normalized import validate_offer
from public_reward_projection import make_record, plain


FIXTURE = Path(__file__).parent / 'fixtures_live' / 'solo' / 'catalog-pages.json'
PERIOD = 'Promotion period: 01.01.2026-31.12.2026'
NOW = '2026-12-11T19:53:52+00:00'


def agoda_evidence():
    raw = json.loads(FIXTURE.read_text())
    for number, response in enumerate(raw['pages']):
        result = response['result']
        items = [solo.owned_item(item) for item in result['offers']]
        for data in items:
            if data['campaignId'] != 15390:
                continue
            page = {'url': solo.page_url(number), 'page_number': number,
                    'page_size': 20, 'total_items': result['totalItemCount'],
                    'total_pages': result['totalPageCount'], 'item_count': len(items),
                    'offers': [{'campaign_id': item['campaignId'], 'sha256': solo.digest(item)}
                               for item in items]}
            return {'projection_version': 1, 'source_language': 'en',
                    'native': 'campaign:15390',
                    'url': 'https://bankofgeorgia.ge/en/offers-hub/details/15390',
                    'data': data, 'offer_sha256': solo.digest(data), 'page': page,
                    'page_sha256': solo.digest(page)}
    raise AssertionError('The real Agoda campaign is missing from the fixture')


class SoloOfferDateTests(unittest.TestCase):
    def test_agoda_owned_expiry_inside_later_paragraph_conflicts_with_catalogue(self):
        body = plain(agoda_evidence()['data']['longDesc'])
        self.assertEqual(solo.until_date_conflict(body, '2026-12-31', PERIOD,
                                                 include_embedded=True),
                         ['The offer is valid until October 31, 2026', PERIOD])

    def test_affirmative_offer_or_promotion_end_is_owned_even_after_another_sentence(self):
        for claim in ('The offer is valid until 31 October 2026',
                      'This offer ends on October 31st, 2026',
                      'Promotion ends 31st October 2026'):
            with self.subTest(claim=claim):
                self.assertEqual(solo.until_date_conflict('Book your hotel. ' + claim + '.',
                                                         '2026-12-31', PERIOD,
                                                         include_embedded=True),
                                 [claim, PERIOD])

    def test_booking_travel_and_url_dates_do_not_become_offer_expiry(self):
        for text in ('Travel until October 31, 2026.',
                     'Book until October 31, 2026.',
                     'The booking period ends on October 31, 2026.',
                     'The travel offer ends on October 31, 2026.',
                     'The offer is not valid until October 31, 2026.',
                     'Details: https://example.com/offer/ends/October/31/2026'):
            with self.subTest(text=text):
                self.assertEqual(solo.until_date_conflict(text, '2026-12-31', PERIOD,
                                                         include_embedded=True), [])

    def test_matching_explicit_expiry_is_not_marked_as_conflict(self):
        self.assertEqual(solo.until_date_conflict('The offer is valid until December 31, 2026.',
                                                 '2026-12-31', PERIOD,
                                                 include_embedded=True), [])

    def test_explicit_different_year_conflicts_without_donating_catalogue_year(self):
        claim = 'The offer ends on December 31, 2025'
        self.assertEqual(solo.until_date_conflict(claim + '.', '2026-12-31', PERIOD,
                                                 include_embedded=True), [claim, PERIOD])
        self.assertEqual(solo.until_date_conflict('The offer ends on December 31.',
                                                 '2026-12-31', PERIOD,
                                                 include_embedded=True), [])

    def test_later_owned_conflict_is_not_hidden_by_matching_leading_until(self):
        body = 'Until December 31, 2026, get a discount.\nThe offer ends on October 31, 2026.'
        self.assertEqual(solo.until_date_conflict(body, '2026-12-31', PERIOD,
                                                 include_embedded=True),
                         ['The offer ends on October 31, 2026', PERIOD])

    def test_invalid_embedded_calendar_date_is_not_treated_as_an_expiry(self):
        for claim in ('The offer ends on February 31, 2026',
                      'The offer ends on February 29, 2025'):
            with self.subTest(claim=claim):
                self.assertEqual(solo.until_date_conflict(claim, '2026-12-31', PERIOD,
                                                         include_embedded=True), [])

    def test_historical_leading_until_behavior_is_preserved(self):
        self.assertEqual(solo.until_date_conflict('Until 31 October, use your SOLO card.',
                                                 '2026-12-31', PERIOD),
                         ['Until 31 October', PERIOD])
        self.assertEqual(solo.until_date_conflict('Until December 31, 2026, enjoy discounts.',
                                                 '2026-12-31', PERIOD), [])
        self.assertEqual(solo.until_date_conflict('The offer is valid until October 31, 2026.',
                                                 '2026-12-31', PERIOD), [])

    def test_legacy_agoda_evidence_still_replays_without_rewriting_stored_conditions(self):
        evidence = agoda_evidence()
        before = copy.deepcopy(evidence)
        row = make_record('solo_public_offers', evidence, NOW)
        validate_offer(row)
        self.assertEqual(evidence, before)
        self.assertEqual(row['valid_until'], '2026-12-31')
        self.assertIn('The offer is valid until October 31, 2026', row['conditions_text'])
        self.assertNotIn('source_date_conflict', row['warnings'])
        self.assertNotIn('Срок требует уточнения', row['conditions_text'])

    def test_published_version_two_mastercard_rows_replay_exactly(self):
        published = json.loads((Path(__file__).parent / 'fixtures' /
                                'solo_external_publication_20261211.json').read_text())
        rows = [row for row in published['records'] if row['source_id'] == 'solo_public_offers']
        self.assertEqual({row['native_id'] for row in rows}, {'campaign:14806', 'campaign:14810'})
        for row in rows:
            with self.subTest(native=row['native_id']):
                evidence = row['details']['public_reward_evidence']
                self.assertEqual(evidence['projection_version'], 2)
                rebuilt = make_record('solo_public_offers', copy.deepcopy(evidence), row['observed_at'])
                self.assertEqual(rebuilt, row)
                validate_offer(row)


class SoloOfferDateProjectionTests(unittest.TestCase):
    def agoda(self):
        evidence = agoda_evidence()
        evidence.update(projection_version=3, catalogue_profile='solo')
        evidence['page']['profile'] = 'solo'
        evidence['page_sha256'] = solo.digest(evidence['page'])
        return make_record('solo_public_offers', evidence, NOW)

    def test_version_three_agoda_retains_both_dates_and_marks_owned_conflict(self):
        row = self.agoda()
        validate_offer(row)
        self.assertEqual(row['valid_until'], '2026-12-31')
        self.assertIn('source_date_conflict', row['warnings'])
        self.assertIn('The offer is valid until October 31, 2026', row['conditions_text'])
        self.assertIn('Promotion period: 01.01.2026-31.12.2026', row['conditions_text'])
        self.assertIn('Срок требует уточнения:', row['conditions_text'])

    def test_actual_reader_does_not_present_conflicting_agoda_expiry_as_confirmed(self):
        from test_solo_catalog import common
        from catalogue_view import record_row
        row = self.agoda()
        normalized = common(row)
        self.assertEqual(normalized['validity']['status'], 'source_date_conflict')
        self.assertIn('source_dates_conflict_with_owned_conditions', normalized['quality']['issues'])
        visible, reason = record_row(normalized, NOW[:10])
        self.assertIsNone(reason)
        self.assertEqual(visible[12], 'Проверь срок')
        self.assertIn('October 31, 2026', visible[5])


if __name__ == '__main__':
    unittest.main()
