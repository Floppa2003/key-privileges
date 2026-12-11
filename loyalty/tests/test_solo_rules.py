"""Public SOLO rule replay: owner boundaries, current values and all-or-nothing health."""
import copy
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    import solo_rules as solo
except ModuleNotFoundError as exc:
    if exc.name != 'solo_rules':
        raise
    solo = None

from normalized import content_hash, validate_offer
from public_reward_projection import fields
from source_diagnostics import ParseError
from catalogue_view import record_row
from sheets_normalized import prepare, SCHEMAS
from unified_normalization import make_input, normalize_record

FIX = Path(__file__).with_name('fixtures_live') / 'solo_rules'
NOW = '2026-12-11T16:32:02+00:00'
ROOT = 'https://www.solo.ge/en/solo/become-solo'
API_NAMES = {
    'https://www.solo.ge/api/new-become-solo/pages/637354f4c84fb1f774d16bae': 'packages',
    'https://www.solo.ge/api/debit-cards/pages/641db04d62f905f77cca2b97': 'debit',
    'https://www.solo.ge/api/pages/pages/641dcadbc84fb1f774d18501': 'credit',
    'https://www.solo.ge/api/pages/pages/65f0138ef050c50008543908': 'insurance',
    'https://www.solo.ge/api/pages/pages/6866321686a0570007b37142': 'travel',
}
EXPECTED_IDS = {
    'card:visa-signature', 'card:mastercard-world-elite', 'card:visa-platinum',
    'card:amex-platinum', 'concierge:personal', 'concierge:visa',
    'insurance:visa-signature', 'insurance:visa-platinum', 'insurance:amex-platinum',
    'points:plus', 'points:mr',
}


def payloads():
    return {name: json.loads((FIX / (name + '.json')).read_text())
            for name in API_NAMES.values()}


def package(data):
    return data['packages']['data']['packageStep']['packagesSection']


def common(row):
    report = dict(source_id=row['source_id'], name=row['program'], root=ROOT, status='ok',
                  normalized=1, discovered=1, failed=0, coverage='fixture', errors=[],
                  region=None, observed_at=NOW)
    values = prepare(dict(schema_version=2, run_id='solo-fixture', observed_at=NOW,
                          records=[row], sources=[report]))['parser_offers'][0]
    raw = make_input(dict(id=row['id'], origin='parser_offers', row=2,
                          fields={key: {'value': value} for key, value in zip(SCHEMAS['parser_offers'], values)}))
    return normalize_record(raw, as_of=NOW[:10])


class PublicJSON:
    """Only the observed anonymous GET interface; no browser, auth or page scraping."""
    def __init__(self, data, failure=None):
        self.data = data
        self.failure = failure

    async def json(self, url, *, language=None):
        if language != 'en' or url not in API_NAMES:
            raise AssertionError('unreviewed_public_request')
        name = API_NAMES[url]
        if name == self.failure:
            raise RuntimeError('http_403')
        return copy.deepcopy(self.data[name])


class SoloRules(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(solo, 'SOLO public rules adapter has not been implemented')

    async def collect(self, data=None, limit=500, failure=None):
        report = {'source_id': 'solo_public_rules', 'errors': []}
        # This suite owns the eleven CMS rules. External profiles have live
        # fixtures and failure tests in their own suites and combined tests.
        profiles = {}
        for name in ('solo_visa_travel', 'solo_visa_services'):
            module = types.ModuleType(name)
            module.NATIVE_IDS = ()
            module.collect = AsyncMock(return_value=([], {}))
            profiles[name] = module
        with patch.dict(sys.modules, profiles):
            rows = await solo.collect(PublicJSON(data or payloads(), failure),
                                      {'id': 'solo_public_rules', 'url': ROOT}, report, NOW, limit)
        return {r['native_id']: r for r in rows}, report

    async def test_real_public_owners_yield_exactly_eleven_rules(self):
        rows, report = await self.collect()
        self.assertEqual(set(rows), EXPECTED_IDS)
        self.assertEqual(report['errors'], [])
        self.assertTrue(report['native_inventory_v1']['complete'])
        self.assertEqual(set(report['native_inventory_v1']['ids']), EXPECTED_IDS)
        self.assertTrue(all(r['program'] == 'SOLO Club — Bank of Georgia' for r in rows.values()))

    async def test_real_reader_preserves_points_currency_and_personal_uncertainty(self):
        rows, _ = await self.collect()
        for row in rows.values():
            normalized = common(row)
            rendered, reason = record_row(normalized, NOW[:10])
            self.assertIsNotNone(rendered, (row['native_id'], reason))
            self.assertIsNone(normalized['eligibility_verified'])
        for native, amount, unit in [('points:plus', '2.5', 'PLUS'), ('points:mr', '3', 'MR')]:
            benefits = common(rows[native])['benefits']
            self.assertEqual([(b['kind'], b['value'], b['unit'], b['basis_value'], b['basis_unit'], b['reward_unit'])
                              for b in benefits], [('earn_points', amount, 'points', '1', 'GEL', unit)])

    async def test_reader_shows_personal_verification_limit_in_every_rule(self):
        rows, _ = await self.collect()
        for row in rows.values():
            rendered, reason = record_row(common(row), NOW[:10])
            self.assertIsNone(reason)
            self.assertIn('Публичные условия не подтверждают выпуск/активацию карты и личную доступность.', rendered[5])

    async def test_reader_shows_that_points_are_not_cashback(self):
        rows, _ = await self.collect()
        for native in ('points:plus', 'points:mr'):
            rendered, _ = record_row(common(rows[native]), NOW[:10])
            self.assertIn('не денежный кешбэк', rendered[5])
            self.assertIn('условия использования', rendered[5])

    async def test_reader_shows_personal_policy_bounds_before_travel(self):
        rows, _ = await self.collect()
        for native in ('insurance:visa-signature', 'insurance:visa-platinum', 'insurance:amex-platinum'):
            rendered, _ = record_row(common(rows[native]), NOW[:10])
            for marker in ('территорию', 'сроки', 'исключения', 'родственников', 'активации', 'полису до поездки'):
                self.assertIn(marker, rendered[5])

    async def test_reader_shows_card_issue_limits_without_asserting_a_fee_conflict(self):
        rows, _ = await self.collect()
        for native in ('card:visa-signature', 'card:mastercard-world-elite', 'card:visa-platinum'):
            rendered, _ = record_row(common(rows[native]), NOW[:10])
            self.assertIn('Бесплатных карт по этому условию: 1.', rendered[5])
            self.assertIn('дополнительных карт уточните у банка', rendered[5])
        rendered, _ = record_row(common(rows['card:amex-platinum']), NOW[:10])
        for marker in ('не подтверждает бесплатную выдачу', 'одобрение банка', '54.83', '550',
                       'Стоимость дополнительной карты уточните у банка'):
            self.assertIn(marker, rendered[5])
        self.assertNotRegex(rendered[5].lower(), r'арифметическ|противореч')

    async def test_card_quantity_clarification_follows_current_source(self):
        data = payloads()
        section = package(data)
        section['features'][0]['items'][3]['title'] = 'Visa Signature 2 physical or digital cards for free'
        for branch in ('packages', 'nonResidentPackages'):
            section[branch][2]['features'][0]['items'][3]['name'] = '2 Visa Signature cards for free'
        rows, _ = await self.collect(data)
        rendered, _ = record_row(common(rows['card:visa-signature']), NOW[:10])
        self.assertIn('Бесплатных карт по этому условию: 2.', rendered[5])
        self.assertNotIn('Бесплатных карт по этому условию: 1.', rendered[5])

    async def test_personal_concierge_reader_does_not_invent_free_assistance(self):
        rows, _ = await self.collect()
        rendered, _ = record_row(common(rows['concierge:personal']), NOW[:10])
        self.assertNotRegex(' '.join(rendered).lower(), r'бесплатн|\bfree\b')
        self.assertIn('Стоимость заказанных товаров и услуг согласуйте отдельно', rendered[5])

    async def test_new_current_point_rates_update_without_changing_identity(self):
        before, _ = await self.collect()
        data = payloads()
        debit = data['debit']['data']['packages']['tabs'][2]['items'][2]['content'][1]
        debit['title'] = debit['title'].replace('2.5', '4.75')
        credit = data['credit']['data']['creditCards']['items'][2]['content'][1]
        credit['title'] = credit['title'].replace('3 MR', '6 MR')
        after, report = await self.collect(data)
        self.assertEqual(report['errors'], [])
        for native, amount in [('points:plus', '4.75'), ('points:mr', '6')]:
            self.assertEqual(before[native]['id'], after[native]['id'])
            self.assertNotEqual(before[native]['content_sha256'], after[native]['content_sha256'])
            self.assertEqual(common(after[native])['benefits'][0]['value'], amount)

    async def test_legacy_package_modals_and_other_tiers_do_not_supply_rules(self):
        before, _ = await self.collect()
        data = payloads()
        data['packages']['data']['packageStep']['packages'] = [{'title': 'SOLO CLUB', 'modal': '99 free cards; 2023 conditions'}]
        data['packages']['data']['seoTextField'] = 'Hilton Gold and Radisson Premium; 99% cashback'
        data['debit']['data']['packages']['tabs'][0]['items'][0]['content'][0]['title'] = 'Earn 999 PLUS Points for every GEL 1 paid'
        after, report = await self.collect(data)
        self.assertEqual(report['errors'], [])
        self.assertEqual(set(after), EXPECTED_IDS)
        self.assertEqual(before['points:plus']['benefit_text'], after['points:plus']['benefit_text'])
        all_text = '\n'.join(r['benefit_text'] + r['conditions_text'] for r in after.values())
        for forbidden in ('999 PLUS', '2023 conditions', 'Hilton Gold', 'Radisson Premium', '99%'):
            self.assertNotIn(forbidden, all_text)

    async def test_table_column_reordering_keeps_club_ownership(self):
        data = payloads()
        for branch in ('packages', 'nonResidentPackages'):
            package(data)[branch].reverse()
        rows, report = await self.collect(data)
        self.assertEqual(set(rows), EXPECTED_IDS)
        self.assertEqual(report['errors'], [])

    async def test_positional_row_misalignment_fails_instead_of_borrowing_a_check(self):
        data = payloads()
        items = package(data)['packages'][2]['features'][0]['items']
        items[3], items[7] = items[7], items[3]
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rule_table_cell_identity')
        self.assertIn('selector', report['errors'][0])
        self.assertFalse(report['native_inventory_v1']['complete'])

    async def test_duplicate_club_column_is_not_accepted(self):
        data = payloads()
        package(data)['packages'].append(copy.deepcopy(package(data)['packages'][2]))
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rule_owner_not_unique')
        self.assertEqual(report['errors'][0]['matches'], 2)

    async def test_missing_owned_rate_cannot_fall_back_to_name_or_other_card(self):
        data = payloads()
        data['debit']['data']['packages']['tabs'][2]['items'][2]['content'][1]['title'] = ''
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertTrue(report['errors'])
        self.assertIn('selector', report['errors'][0])
        self.assertFalse(report['native_inventory_v1']['complete'])

    async def test_record_evidence_excludes_nonrendered_card_modals(self):
        data = payloads()
        data['debit']['data']['packages']['tabs'][2]['items'][2]['modalContent'] = 'Legacy airport quota 777; unrelated modal'
        rows, _ = await self.collect(data)
        evidence = rows['points:plus']['details']['public_reward_evidence']
        self.assertNotIn('Legacy airport quota', json.dumps(evidence))
        self.assertIn('Earn 2.5 PLUS Points', json.dumps(evidence))

    async def test_differing_residency_checkmarks_fail_closed(self):
        data = payloads()
        package(data)['nonResidentPackages'][2]['features'][0]['items'][3]['icon'] = ''
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rule_residency_conflict')

    async def test_amex_availability_does_not_claim_free_issuance(self):
        rows, _ = await self.collect()
        row = rows['card:amex-platinum']
        self.assertNotRegex(row['benefit_text'].lower(), r'free|бесплат')
        self.assertIn('54.83', row['conditions_text'])
        self.assertIn('550', row['conditions_text'])
        self.assertIn('source_additional_card_fee_wording_not_reconciled', row['warnings'])

    async def test_insurance_card_binding_and_paid_policy_boundary_are_preserved(self):
        data = payloads()
        data['insurance']['data']['cards'] = [{'title': 'Extra paid insurance', 'description': '50000 USD; 999 GEL'}]
        rows, report = await self.collect(data)
        self.assertEqual(report['errors'], [])
        for native, expected in [('insurance:visa-signature', 'SOLO CLUB Visa Signature'),
                                 ('insurance:visa-platinum', 'SOLO Premium Visa Platinum'),
                                 ('insurance:amex-platinum', 'AmEx Platinum')]:
            row = rows[native]
            self.assertIn(expected, row['benefit_text'])
            self.assertEqual(common(row)['benefits'][0]['scope']['eligible_card'], expected)
            self.assertNotIn('50000', row['conditions_text'])
            self.assertNotIn('999 GEL', row['conditions_text'])

    async def test_personal_concierge_includes_banker_contact_without_free_bookings(self):
        rows, _ = await self.collect()
        row = rows['concierge:personal']
        self.assertIn('contact your banker', row['redemption_text'])
        self.assertIn('SOLO Club and WM', row['conditions_text'])
        self.assertNotRegex(row['benefit_text'].lower(), r'free (?:hotel|flight|ticket)')

    async def test_new_rich_faq_text_cannot_fall_back_to_old_plain_contact(self):
        data = payloads()
        faq = data['travel']['data']['faq']['faq'][2]
        faq['htmlText'] = '<p>Contact channel has changed. See your bank representative.</p>'
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rule_concierge_contact')

    async def test_evidence_mutation_cannot_pass_even_after_record_rehash(self):
        rows, _ = await self.collect()
        row = copy.deepcopy(rows['points:plus'])
        row['benefit_text'] = row['benefit_text'].replace('2.5', '99')
        row['content_sha256'] = content_hash(row)
        with self.assertRaises(ValueError):
            validate_offer(row)
        evidence = copy.deepcopy(rows['card:visa-signature']['details']['public_reward_evidence'])
        evidence['native'] = 'card:mastercard-world-elite'
        with self.assertRaises(ParseError):
            fields('solo_public_rules', evidence)

    async def test_one_missing_page_cannot_complete_base_inventory(self):
        rows, report = await self.collect(failure='insurance')
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'http_403')
        self.assertEqual(report['errors'][0]['category'], 'access_denied')
        self.assertIn('65f0138ef050c50008543908', report['errors'][0]['path'])
        self.assertFalse(report['native_inventory_v1']['complete'])

    async def test_missing_source_shape_has_specific_selector_and_no_complete_manifest(self):
        data = payloads()
        del data['packages']['data']['packageStep']['packagesSection']
        rows, report = await self.collect(data)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rule_source_shape')
        self.assertIn('packagesSection', report['errors'][0]['selector'])
        self.assertFalse(report['native_inventory_v1']['complete'])

    async def test_small_limit_is_failure_not_eleven_row_retirement(self):
        rows, report = await self.collect(limit=1)
        self.assertEqual(rows, {})
        self.assertEqual(report['errors'][0]['reason'], 'solo_rules_record_limit')
        self.assertFalse(report['native_inventory_v1']['complete'])

    async def test_identical_repeat_has_stable_ids_and_source_fields(self):
        first, _ = await self.collect()
        second, _ = await self.collect()
        self.assertEqual(first, second)


if __name__ == '__main__':
    unittest.main()
