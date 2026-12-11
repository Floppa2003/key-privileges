"""SOLO wiring preserves source boundaries, failed snapshots and native UI edits."""
import copy
import hashlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
import collect_normalized as collector
import expansion_common
import normalized
import public_reward_projection as projection
import ui_freshness as ui
from sheets_normalized import SCHEMAS
from source_lifecycle import FRESHNESS_DAYS, reader_hold, reconcile_rows, validate_inventories
from source_selection import select_sources


ROOT = Path(__file__).parents[1]
NOW = '2026-12-11T16:30:00+00:00'
BEFORE = '2026-12-10T16:30:00+00:00'
PROGRAM = 'SOLO Club — Bank of Georgia'
SOURCES = {
    'solo_public_offers': ('solo_catalog', 'bankofgeorgia.ge',
                          'https://bankofgeorgia.ge/en/offers-hub/catalog?soloCampaign=true&productId=3%3B10%3B8%3B9'),
    'solo_public_rules': ('solo_rules', 'www.solo.ge',
                         'https://www.solo.ge/en/solo/become-solo'),
}
PRE_SOLO_PROGRAMMES = (
    'Backit — денежный кешбэк', 'Club Avolta', 'Мантера Моменты',
    'X5 Клуб — партнёры', 'Магнит Плюс — партнёры', 'Город / Тройка',
    'Цветной — программа лояльности', 'FlyStation — публичные акции',
)


def owned_fields(source, evidence):
    """Synthetic parser boundary; actual public payload parsing has its own tests."""
    return {'native': evidence['native'], 'url': evidence['url'], 'program': PROGRAM,
            'partner': 'Fixture merchant', 'title': 'Fixture Club benefit',
            'benefit': 'Discount 20%', 'conditions': 'Only for SOLO Club cardholders.',
            'activation': 'Pay with the eligible card.', 'category': 'shopping',
            'locator': 'synthetic_public_card', 'terms': [], 'scope': {}, 'warnings': []}


def old_row(source, *, native='kept', observed=BEFORE):
    row = [''] * 25
    url = 'https://' + SOURCES[source][1] + '/en/fixture/' + native
    row[0] = hashlib.sha256((source + '\n' + native).encode()).hexdigest()
    row[1] = PROGRAM
    row[2] = 'Fixture merchant'
    row[7] = 'Discount 20%'
    row[17] = url
    row[20] = json.dumps({'public_reward_source': source,
                          'public_reward_evidence': {'native': native, 'url': url}})
    row[22] = observed
    return row


def bundle(source, *, accepted=False, status='ok', complete=True):
    native = 'kept' if accepted else 'different'
    report = {'source_id': source, 'status': status, 'observed_at': NOW,
              'normalized': int(accepted),
              'errors': [{'reason': 'solo_http_503'}] if status in ('partial', 'failed') else [],
              'native_inventory_v1': {'source_id': source, 'ids': [native],
                                      'excluded': {} if accepted else {native: 'source_unavailable'},
                                      'complete': complete}}
    records = [{'source_id': source, 'native_id': native, 'observed_at': NOW}] if accepted else []
    return {'run_id': 'solo-integration:1', 'observed_at': NOW,
            'sources': [report], 'records': records}


class SoloRegistrationTests(unittest.TestCase):
    def test_daily_registry_selects_both_sources_inside_existing_capacity(self):
        configs = json.loads((ROOT / 'sources_normalized.json').read_text())
        registered = {cfg['id']: cfg for cfg in configs}
        self.assertEqual(len(configs), len(registered))
        self.assertLessEqual(len(configs), 128)
        selected = select_sources(configs, '')
        for source, (_, host, url) in SOURCES.items():
            with self.subTest(source=source):
                self.assertIn(source, registered)
                cfg = registered[source]
                self.assertEqual(cfg['mode'], source)
                self.assertEqual(cfg['url'], url)
                if source == 'solo_public_offers':
                    self.assertEqual(cfg['catalogue_profiles'], ['solo_cards_combined'])
                self.assertEqual(collector.source_budget(cfg), 420)
                self.assertIn(cfg, selected)
                self.assertEqual(normalized.HOSTS[source],
                                 [host, 'www.visa.com.ge'] if source == 'solo_public_rules' else [host])
                self.assertIn(source, expansion_common.SOURCES)
                self.assertIn(source, projection.SOURCES)
                self.assertEqual(expansion_common.PROGRAMS[source], PROGRAM)
                self.assertEqual(FRESHNESS_DAYS[source], 7)
        self.assertEqual({cfg['id'] for cfg in select_sources(configs, ','.join(SOURCES))}, set(SOURCES))

    def test_projection_dispatches_each_source_to_its_own_parser(self):
        for source, (module_name, _, _) in SOURCES.items():
            with self.subTest(source=source):
                module = types.ModuleType(module_name)
                module.source_fields = Mock(return_value={'marker': source})
                evidence = {'marker': 'public fixture'}
                with patch.dict(sys.modules, {module_name: module}):
                    result = projection.fields(source, evidence)
                self.assertEqual(result, {'marker': source})
                module.source_fields.assert_called_once_with(evidence)

    def test_rehashing_a_changed_title_cannot_bypass_owned_evidence_validation(self):
        with patch.object(projection, 'fields', side_effect=owned_fields):
            for source, (_, host, _) in SOURCES.items():
                with self.subTest(source=source):
                    evidence = {'native': 'kept', 'url': 'https://' + host + '/en/fixture/kept'}
                    row = projection.make_record(source, evidence, NOW)
                    normalized.validate_offer(row)
                    row['title'] = 'Unverified replacement'
                    row['content_sha256'] = normalized.content_hash(row)
                    with self.assertRaisesRegex(ValueError, 'public_rewards_record_evidence_mismatch'):
                        normalized.validate_offer(row)


class SoloDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_mode_reaches_http_collector_without_render_fallback(self):
        class Client:
            def __init__(self, browser, url):
                self.browser, self.url = browser, url
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def read(self, *args, **kwargs):
                raise AssertionError('SOLO dispatched to generic rendered page fallback')

        for source, (module_name, _, url) in SOURCES.items():
            with self.subTest(source=source):
                module = types.ModuleType(module_name)
                module.collect = AsyncMock(return_value=[])
                cfg = {'id': source, 'mode': source, 'name': PROGRAM, 'url': url}
                with patch.object(collector, 'PublicSource', Client), patch.dict(sys.modules, {module_name: module}):
                    report, rows = await collector.one(None, cfg, NOW, 500)
                module.collect.assert_awaited_once()
                client, actual_cfg, actual_report, observed, limit = module.collect.await_args.args
                self.assertEqual((actual_cfg, observed, limit), (cfg, NOW, 500))
                self.assertIs(actual_report, report)
                self.assertEqual(client.url, url)
                self.assertGreater(client.deadline, 0)
                self.assertEqual(report['errors'], [])
                self.assertEqual(report['route_kind'], 'collector')
                self.assertEqual(rows, [])


class SoloLifecycleTests(unittest.TestCase):
    def test_partial_failed_and_incomplete_inventories_never_retire_or_refresh(self):
        for source in SOURCES:
            for status, complete in (('partial', True), ('failed', True), ('ok', False)):
                with self.subTest(source=source, status=status, complete=complete):
                    old = old_row(source)
                    before = copy.deepcopy(old)
                    result = bundle(source, status=status, complete=complete)
                    self.assertEqual(validate_inventories(result), {})
                    self.assertEqual(reconcile_rows(result, [SCHEMAS['parser_offers'], old], []), [])
                    self.assertEqual(old, before)

    def test_complete_absence_holds_only_its_source_and_observation_returns_it(self):
        for source in SOURCES:
            with self.subTest(source=source), patch.object(projection, 'fields', side_effect=owned_fields):
                old = old_row(source)
                other = old_row(next(s for s in SOURCES if s != source))
                result = bundle(source)
                self.assertEqual(set(validate_inventories(result)), {source})
                changes = reconcile_rows(result, [SCHEMAS['parser_offers'], old, other], [])
                self.assertEqual(len(changes), 1)
                held = changes[0]
                self.assertEqual(held[:20], old[:20])
                self.assertEqual(held[21:], old[21:])
                self.assertEqual(json.loads(held[20])['_lifecycle']['reason'], 'not_in_complete_inventory')
                fresh = old_row(source, observed=NOW)
                restored = reconcile_rows(bundle(source, accepted=True), [SCHEMAS['parser_offers'], held], [fresh])
                self.assertEqual(restored, [fresh])
                self.assertNotIn('_lifecycle', json.loads(restored[0][20]))

    def test_old_bundle_cannot_replace_a_newer_solo_observation(self):
        for source in SOURCES:
            with self.subTest(source=source), patch.object(projection, 'fields', side_effect=owned_fields):
                newer = old_row(source, observed='2026-12-12T16:30:00+00:00')
                changes = reconcile_rows(bundle(source, accepted=True),
                                         [SCHEMAS['parser_offers'], newer], [old_row(source, observed=NOW)])
                self.assertEqual(changes, [])

    def test_seven_day_freshness_applies_to_both_sources_without_affecting_manual_rows(self):
        for source in SOURCES:
            with self.subTest(source=source):
                raw = {'details': {'public_reward_source': source}, 'observed_at': BEFORE}
                self.assertIsNone(reader_hold(raw, '2026-12-17'))
                self.assertEqual(reader_hold(raw, '2026-12-18'), 'наблюдение старше 7 дней')
                self.assertIsNone(reader_hold({**raw, 'details': {}}, '2026-12-18'))


class SoloNativeFreshnessTests(unittest.TestCase):
    live = (Path(__file__).parent / 'fixtures_live/catalogue-native-formula-2026-12-01.txt').read_text().strip()

    def test_deployed_formula_migrates_exactly_once_and_has_one_solo_programme(self):
        old_names = '{' + ';'.join('"' + p + '"' for p in PRE_SOLO_PROGRAMMES) + '}'
        new_names = '{' + ';'.join('"' + p + '"' for p in PRE_SOLO_PROGRAMMES + (PROGRAM,)) + '}'
        self.assertEqual(self.live.count(old_names), 1)
        upgraded = ui.upgrade_formula(self.live)
        self.assertEqual(upgraded, self.live.replace(old_names, new_names))
        self.assertEqual(ui.PROGRAMMES.count(PROGRAM), 1)
        self.assertEqual(upgraded.count(PROGRAM), 1)
        self.assertEqual(ui.upgrade_formula(upgraded), upgraded)
        self.assertIn('SOLO', ui.NOTE)
        self.assertIn('(INDEX(d;0;15)="parser_offers")', upgraded)

    def test_modified_old_policy_is_rejected_before_migration(self):
        for original, changed in (('TODAY()-7', 'TODAY()-8'),
                                  ('FlyStation — публичные акции', 'Owner edited programme'),
                                  ('bookStartOK*bookEndOK*stayEndOK*bookable', 'bookStartOK*bookEndOK')):
            with self.subTest(original=original):
                self.assertNotEqual(self.live.replace(original, changed), self.live)
                with self.assertRaises(ValueError):
                    ui.upgrade_formula(self.live.replace(original, changed))


if __name__ == '__main__':
    unittest.main()
