"""The real normalized publisher updates the four regional Mir/SBP columns."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import requests

sys.path.insert(0, str(Path(__file__).parents[1]))
import mir_listing_sheet as listing
import sheets_normalized as publication
from normalized import content_hash
from test_document_retention import WorkbookHTTP, HttpResponse

FIXTURE = Path(__file__).parent / 'fixtures/reconciled/mir_mac_listing_20261211.json'
TAB = 'Акции Мир и СБП'


class ListingHTTP(WorkbookHTTP):
    def __init__(self):
        super().__init__()
        self.add(TAB, 20, 8, [
            ['Акции «Мир» и СБП'], ['3 карточки'], ['Старый снимок'],
            ['03.12.2026 02:25:58 МСК'], [], listing.HEADERS,
            ['Устаревший партнёр'], [], [], ['Устаревший хвост'],
        ])
        self.tabs[TAB]['properties']['gridProperties']['rowCount'] = 10
        self.listing_writes = []
        self.corrupt = False
        self.leave_tail = False
        self.edit_empty_after_read = False
        self.lose_response = False

    def request(self, method, url, **kwargs):
        if method != 'POST':
            result = super().request(method, url, **kwargs)
            if self.edit_empty_after_read and f"'{TAB}'!" in unquote(url):
                self.tabs[TAB]['values'] = [['Concurrent input']]
                self.edit_empty_after_read = False
            return result
        operations = kwargs['json']['requests']
        sheet_id = self.tabs.get(TAB, {}).get('properties', {}).get('sheetId')
        if not any(op.get('addSheet', {}).get('properties', {}).get('title') == TAB or
                   ('updateCells' in op and sheet_id is not None and
                    op['updateCells'].get('range', {}).get('sheetId') == sheet_id)
                   for op in operations):
            return super().request(method, url, **kwargs)
        self.listing_writes.append(deepcopy(operations))
        for operation in operations:
            if 'addSheet' in operation:
                self.tabs[TAB] = {'properties': deepcopy(operation['addSheet']['properties']), 'values': []}
                continue
            if 'appendDimension' in operation:
                grow = operation['appendDimension']
                self.assert_listing(grow['sheetId'])
                self.tabs[TAB]['properties']['gridProperties']['rowCount'] += grow['length']
                continue
            data = operation['updateCells']
            area = data['range']
            self.assert_listing(area['sheetId'])
            if data['fields'] != 'userEnteredValue' or area['startColumnIndex'] != 0 or area['endColumnIndex'] != 8:
                raise AssertionError('Listing replacement escaped its literal cells')
            values = self.tabs[TAB]['values']
            for index in range(area['startRowIndex'], area['endRowIndex']):
                while len(values) <= index:
                    values.append([])
                if index < len(data['rows']):
                    values[index] = [cell['userEnteredValue']['stringValue']
                                     for cell in data['rows'][index]['values']]
                elif not self.leave_tail:
                    values[index] = []
        if self.corrupt:
            self.tabs[TAB]['values'][6][1] = 'Повреждённая выгода'
        if self.lose_response:
            raise requests.ConnectionError('Lost acknowledgement after atomic write')
        return HttpResponse({})

    def assert_listing(self, sheet_id):
        if sheet_id != self.tabs[TAB]['properties']['sheetId']:
            raise AssertionError('Listing mutation escaped its own sheet')


class MirListingPublishTests(unittest.TestCase):
    def setUp(self):
        self.bundle = json.loads(FIXTURE.read_text())
        self.memory = ListingHTTP()

    def publish(self, bundle=None):
        payload = self.bundle if bundle is None else bundle
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'normalized.json'
            path.write_text(json.dumps(payload, ensure_ascii=False))
            output = io.StringIO()
            def http(_session, method, url, **kwargs):
                return self.memory.request(method, url, **kwargs)
            with patch.object(requests.sessions.Session, 'request', http), \
                 patch.dict(os.environ, {'DISCOUNTS_SPREADSHEET_ID': 'fixture-sheet',
                                         'GOOGLE_ACCESS_TOKEN': 'fixture-token'}), \
                 patch.object(sys, 'argv', ['sheets_normalized.py', '--input', str(path), '--publish']), \
                 redirect_stdout(output):
                publication.main()
            return json.loads(output.getvalue())

    def test_normal_publish_replaces_listing_and_clears_its_old_tail(self):
        before = deepcopy(self.memory.tabs['_ui_catalog'])
        self.publish()
        values = self.memory.tabs[TAB]['values']
        offers = {row[0]: row for row in values[6:] if row}
        self.assertEqual(set(offers), {'Островок!', 'Яндекс Афиша', 'Level.Travel'})
        self.assertEqual(offers['Островок!'][3:7], ['', '', '✓', '✓'])
        self.assertEqual(offers['Яндекс Афиша'][3:7], ['✓', '', '', ''])
        self.assertEqual(offers['Level.Travel'][3:7], ['', '✓', '', ''])
        self.assertEqual(self.memory.tabs['_ui_catalog'], before)
        self.assertEqual(values[9], [])
        self.assertEqual(len(self.memory.listing_writes), 1)

    def test_queue_delay_keeps_each_source_time_and_does_not_reject_next_day(self):
        with patch.object(listing, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 12, 8, tzinfo=timezone.utc)
            self.publish()
        values = self.memory.tabs[TAB]['values']
        self.assertIn('«Мир» · Москва и МО — 1, 11.12.2026 06:01:27 МСК', values[3][0])
        self.assertIn('«Мир» · Санкт-Петербург и ЛО — 1, 11.12.2026 08:30:56 МСК', values[3][0])
        self.assertIn('СБП · Москва и МО — 1, 11.12.2026 06:00:38 МСК', values[3][0])
        self.assertIn('СБП · Санкт-Петербург и ЛО — 1, 11.12.2026 06:02:02 МСК', values[3][0])
        self.assertEqual(values[4][:2], ['Карточки проверены, UTC', '2026-12-11T06:06:19.723Z'])

    def test_partial_snapshot_preserves_previous_complete_listing_and_timestamp(self):
        self.publish()
        before = deepcopy(self.memory.tabs[TAB])
        partial = deepcopy(self.bundle)
        report = partial['sources'][0]
        report['mac_mir_snapshot']['complete'] = False
        report.update(status='partial', failed=1, errors=[{'phase': 'detail', 'reason': 'interrupted'}])
        self.publish(partial)
        self.assertEqual(self.memory.tabs[TAB], before)
        self.assertEqual(len(self.memory.listing_writes), 1)

    def test_complete_label_with_missing_scope_fails_before_any_publication(self):
        report = self.bundle['sources'][0]
        coverage = json.loads(report['coverage'])
        coverage['catalogs'].pop()
        report['coverage'] = json.dumps(coverage)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.memory.writes, [])
        self.assertEqual(self.memory.listing_writes, [])

    def test_complete_label_with_unaccounted_details_fails_before_publication(self):
        report = self.bundle['sources'][0]
        coverage = json.loads(report['coverage'])
        coverage['regional_details_expected'] += 1
        coverage['regional_details_validated'] += 1
        report['coverage'] = json.dumps(coverage)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.memory.writes, [])

    def test_profile_count_must_match_confirmed_original_urls(self):
        report = self.bundle['sources'][0]
        coverage = json.loads(report['coverage'])
        profile = next(p for p in coverage['catalogs']
                       if p['region_key'] == 'msk' and p['payment_type'] == 'mir')
        profile['expected'] = profile['observed'] = 9999
        report['coverage'] = json.dumps(coverage)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.memory.writes, [])

    def test_changed_legacy_payment_flags_cannot_contradict_profile_counts(self):
        record = next(r for r in self.bundle['records'] if r['partner_name'] == 'Островок!')
        membership = next(m for m in record['details']['catalog_listings'] if m['region_key'] == 'msk')
        membership['payment_types'] = ['mir']
        record['content_sha256'] = content_hash(record)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(self.memory.writes, [])

    def test_absent_source_leaves_listing_untouched(self):
        from test_normalized_sync import bundle
        before = deepcopy(self.memory.tabs[TAB])
        self.publish(bundle())
        self.assertEqual(self.memory.tabs[TAB], before)
        self.assertEqual(self.memory.listing_writes, [])

    def test_creation_and_grid_growth_are_in_the_same_replacement(self):
        for absent in (False, True):
            with self.subTest(absent=absent):
                self.memory = ListingHTTP()
                if absent:
                    del self.memory.tabs[TAB]
                else:
                    table = self.memory.tabs[TAB]
                    table['properties']['gridProperties']['rowCount'] = 6
                    table['values'] = table['values'][:6]
                self.publish()
                self.assertEqual(self.memory.tabs[TAB]['properties']['gridProperties']['rowCount'], 9)
                self.assertEqual(self.memory.tabs[TAB]['values'][8][0], 'Яндекс Афиша')
                self.assertEqual(len(self.memory.listing_writes), 1)

    def test_concurrent_edit_of_an_empty_listing_is_detected_before_write(self):
        self.memory.tabs[TAB]['values'] = []
        self.memory.edit_empty_after_read = True
        with self.assertRaisesRegex(ValueError, 'Concurrent'):
            self.publish()
        self.assertEqual(self.memory.tabs[TAB]['values'], [['Concurrent input']])
        self.assertEqual(self.memory.listing_writes, [])

    def test_retry_after_lost_acknowledgement_verifies_committed_state(self):
        self.memory.lose_response = True
        with self.assertRaisesRegex(RuntimeError, 'commit state'):
            self.publish()
        self.memory.lose_response = False
        result = self.publish()
        self.assertEqual(result['mir_listing']['status'], 'verified_unchanged')
        self.assertEqual(len(self.memory.listing_writes), 1)

    def test_newer_existing_snapshot_is_not_rolled_back(self):
        self.memory.tabs[TAB]['values'][4] = ['Карточки проверены, UTC', '2026-12-11T10:00:00Z']
        before = deepcopy(self.memory.tabs[TAB])
        self.publish()
        self.assertEqual(self.memory.tabs[TAB], before)
        self.assertEqual(self.memory.listing_writes, [])

    def test_same_complete_snapshot_is_idempotent(self):
        self.publish()
        before = deepcopy(self.memory.tabs[TAB])
        self.publish()
        self.assertEqual(self.memory.tabs[TAB], before)
        self.assertEqual(len(self.memory.listing_writes), 1)

    def test_literal_source_text_is_not_interpreted_as_a_formula(self):
        record = self.bundle['records'][0]
        record['partner_name'] = '=HYPERLINK("https://example.invalid/", "Текст")'
        record['content_sha256'] = content_hash(record)
        self.publish()
        self.assertIn(record['partner_name'], [r[0] for r in self.memory.tabs[TAB]['values'][6:] if r])

    def test_final_readback_detects_changed_values_and_uncleared_tail(self):
        for fault in ('corrupt', 'leave_tail'):
            with self.subTest(fault=fault):
                self.memory = ListingHTTP()
                setattr(self.memory, fault, True)
                with self.assertRaisesRegex(ValueError, 'readback'):
                    self.publish()


if __name__ == '__main__':
    unittest.main()
