"""A bank-linked privilege must be read before classifying its offer as vague."""
import asyncio
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1]))
import solo_catalog
from expansion_common import ExcludedOffer
from normalized import validate_offer
from public_reward_projection import validate_record
from source_diagnostics import ParseError, ReadError
from test_solo_card_products import ProductReplayClient, PROFILE, ROOT, SOURCE, NOW
from test_solo_catalog import common
from catalogue_view import record_row

URL = 'https://www.visa.com.ge/en_GE/pay-with-visa/promotions/visa-luxury-hotel-collection.html'
FIXTURE = Path(__file__).with_name('fixtures_live') / 'solo_visa_hotels' / 'visa-luxury-hotels.html'


def collect(body=None, failures=None):
    client = ProductReplayClient()
    client.browser.hotel_html = FIXTURE.read_text() if body is None else body
    client.browser.failures.update(failures or {})
    report = dict(source_id=SOURCE, errors=[])
    rows = asyncio.run(solo_catalog.collect(client,
        {'id': SOURCE, 'url': ROOT, 'catalogue_profiles': [PROFILE]}, report, NOW, 500))
    return rows, report


class VisaHotelTests(unittest.TestCase):
    def hotel(self, rows):
        matched = [row for row in rows if row['native_id'] == 'campaign:15392']
        self.assertEqual(len(matched), 1,
                         'The linked Visa page states actual perks; the bank headline is not an exclusion')
        return matched[0]

    def test_linked_privileges_recover_hotel_and_preserve_qualifications_in_reader(self):
        rows, report = collect()
        row = self.hotel(rows)
        self.assertEqual((len(rows), report['discovered'], report['errors']), (107, 110, []))
        self.assertTrue(report['native_inventory_v1']['complete'])
        self.assertNotIn('campaign:15392', report['native_inventory_v1']['excluded'])
        self.assertEqual(report['native_inventory_v1']['excluded']['campaign:18824'],
                         'no_concrete_partner_benefit')
        for phrase in ('Availability permitting', 'Complimentary breakfast for two',
                       '$25 food or beverage voucher', 'VIP guest status',
                       'Late check-out upon request (if available)'):
            self.assertIn(phrase, row['benefit_text'])
        for phrase in ('at least 72 hours', 'cannot be combined', 'Visa Platinum, Visa Signature',
                       'December 31, 2026', 'use this card for payment', URL):
            self.assertIn(phrase, row['conditions_text'])
        self.assertEqual(row['valid_until'], '2026-12-31')
        self.assertNotIn('linked_terms_not_fetched', row['warnings'])
        validate_offer(row)
        validate_record(row)
        rendered, reason = record_row(common(row), NOW[:10])
        self.assertIsNone(reason)
        self.assertIn('$25', rendered[2])
        self.assertIn('if available', rendered[2])
        self.assertIn('72 hours', '\n'.join(rendered[4:6]))

    def test_failed_linked_read_is_incomplete_error_and_not_an_exclusion(self):
        rows, report = collect(failures={URL: ReadError('http_403', status=403)})
        self.assertNotIn('campaign:15392', {row['native_id'] for row in rows})
        self.assertNotIn('campaign:15392', report['native_inventory_v1']['excluded'])
        self.assertFalse(report['native_inventory_v1']['complete'])
        error, = report['errors']
        self.assertEqual((error['native'], error['phase'], error['request_url'], error['reason']),
                         ('campaign:15392', 'linked_html', URL, 'http_403'))

    def test_missing_owned_privilege_list_is_reported_instead_of_defaulted(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(FIXTURE.read_text(), 'html.parser')
        soup.select_one('main .richtext.section .cmp-txt ul').decompose()
        rows, report = collect(body=str(soup))
        self.assertNotIn('campaign:15392', {row['native_id'] for row in rows})
        self.assertFalse(report['native_inventory_v1']['complete'])
        self.assertTrue(any(error['native'] == 'campaign:15392' for error in report['errors']))

    def test_saved_html_tampering_and_unbound_version_are_rejected(self):
        rows, _ = collect()
        row = self.hotel(rows)
        evidence = row['details']['public_reward_evidence']
        attachment = evidence['visa_hotels']
        changed = copy.deepcopy(evidence)
        changed['visa_hotels']['html'] = attachment['html'].replace('$25', '$250')
        with self.assertRaises(ParseError):
            solo_catalog.source_fields(changed)
        changed = copy.deepcopy(evidence)
        del changed['visa_hotels']
        with self.assertRaises(ParseError):
            solo_catalog.source_fields(changed)
        changed = copy.deepcopy(evidence)
        changed['projection_version'] = 3
        with self.assertRaises(ParseError):
            solo_catalog.source_fields(changed)
        del changed['visa_hotels']
        with self.assertRaises(ExcludedOffer):
            solo_catalog.source_fields(changed)

    def test_changed_source_values_are_parsed_without_old_numeric_defaults(self):
        raw = FIXTURE.read_text().replace('$25 food', '$30 food').replace('72 hours', '96 hours')
        rows, report = collect(body=raw)
        row = self.hotel(rows)
        self.assertEqual(report['errors'], [])
        self.assertIn('$30 food', row['benefit_text'])
        self.assertNotIn('$25', row['benefit_text'])
        self.assertIn('96 hours', row['conditions_text'])

    def test_shorter_external_expiry_is_not_extended_by_bank_catalogue_date(self):
        rows, report = collect(body=FIXTURE.read_text().replace('December 31, 2026', 'December 20, 2026'))
        row = self.hotel(rows)
        self.assertEqual(report['errors'], [])
        self.assertEqual(row['valid_until'], '2026-12-20')
        self.assertIn('source_date_conflict', row['warnings'])
        for date in ('2026-12-20', '2026-12-31'):
            self.assertIn(date, row['conditions_text'])
