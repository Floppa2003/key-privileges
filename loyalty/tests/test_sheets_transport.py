"""Exercise the real paced Sheets HTTP boundary without exposing private data."""
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import unified_publish as publication
import sheets_sync


class Response:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self.body = {} if body is None else body

    def json(self):
        return self.body


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class SheetsTransportTests(unittest.TestCase):
    def client(self):
        client = publication.UnifiedSheets('PRIVATE_SHEET_ID', 'PRIVATE_TOKEN')
        client.publication_phase = 'final_readback'
        return client

    def test_transient_read_retries_same_request_and_paces_next_logical_read(self):
        client, clock, output = self.client(), Clock(), io.StringIO()
        replies = [requests.ReadTimeout('PRIVATE_URL PRIVATE_TOKEN'),
                   Response(body={'values': [['row-id']]}), Response(body={'sheets': []})]
        calls = []

        def send(*args, **kwargs):
            calls.append((clock.now, args, kwargs))
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with patch.object(client.session, 'request', send), patch.object(publication, 'time', clock), \
                contextlib.redirect_stdout(output):
            self.assertEqual(client.read_columns('PRIVATE_RANGE', 20, 2), [['row-id']])
            self.assertEqual(client.metadata(), {})
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][1:], calls[1][1:])
        self.assertGreaterEqual(calls[1][0] - calls[0][0], 1.1)
        self.assertGreaterEqual(calls[2][0] - calls[1][0], 1.1)
        retry = json.loads(output.getvalue())
        self.assertEqual(retry['mode'], 'sheets_read_retry')
        self.assertEqual(retry['sheets_exception_type'], 'ReadTimeout')
        self.assertEqual(retry['sheets_method'], 'GET')
        self.assertEqual(retry['sheets_endpoint'], 'values')
        self.assertEqual(retry['publication_phase'], 'final_readback')
        self.assertNotIn('PRIVATE', output.getvalue())

    def test_exhausted_read_retains_safe_cause_phase_and_attempt_count(self):
        client, output = self.client(), io.StringIO()
        with patch.object(client.session, 'request', side_effect=requests.ConnectionError(
                'https://PRIVATE_URL Bearer PRIVATE_TOKEN PRIVATE_CELL')) as send, \
                patch.object(publication, 'time', Clock()), contextlib.redirect_stdout(output):
            with self.assertRaises(RuntimeError) as failed:
                client.read_columns('PRIVATE_RANGE', 20, 2)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(str(failed.exception),
                         'Google Sheets network failure; commit state must be checked before retry')
        details = publication._failure_details(failed.exception)
        self.assertTrue(details['sheets_network_failure'])
        self.assertEqual(details['sheets_exception_type'], 'ConnectionError')
        self.assertEqual(details['sheets_method'], 'GET')
        self.assertEqual(details['sheets_endpoint'], 'values')
        self.assertEqual(details['sheets_attempts'], 2)
        self.assertEqual(details['publication_phase'], 'final_readback')
        self.assertNotIn('PRIVATE', json.dumps(details) + output.getvalue())

    def test_ambiguous_write_is_sent_once_even_after_server_applies_it(self):
        client, applied, output = self.client(), [], io.StringIO()
        client.publication_phase = 'write'
        body = {'requests': [{'PRIVATE_CELL': 'PRIVATE_VALUE'}]}

        def send(method, url, **kwargs):
            applied.append(kwargs['json'])
            raise requests.ConnectionError('Lost reply after PRIVATE_CELL was written')

        with patch.object(client.session, 'request', send), patch.object(publication, 'time', Clock()), \
                contextlib.redirect_stdout(output):
            with self.assertRaises(RuntimeError) as failed:
                client.request('POST', ':batchUpdate', json=body)
        self.assertEqual(applied, [body])
        details = publication._failure_details(failed.exception)
        self.assertEqual(details['sheets_method'], 'POST')
        self.assertEqual(details['sheets_endpoint'], 'batch_update')
        self.assertEqual(details['sheets_attempts'], 1)
        self.assertEqual(details['publication_phase'], 'write')
        self.assertNotIn('PRIVATE', json.dumps(details) + output.getvalue())
        self.assertEqual(output.getvalue(), '')

    def test_longer_timeout_is_scoped_to_unified_batch_updates(self):
        cases = ((self.client(), 'POST', ':batchUpdate', (45, 120)),
                 (self.client(), 'GET', '', 45),
                 (self.client(), 'GET', '/values/PRIVATE_RANGE', 45),
                 (self.client(), 'POST', '/other', 45),
                 (sheets_sync.Sheets('PRIVATE_SHEET_ID', 'PRIVATE_TOKEN'),
                  'POST', ':batchUpdate', 45))
        for client, method, suffix, expected_timeout in cases:
            with self.subTest(client=type(client).__name__, method=method, suffix=suffix):
                with patch.object(client.session, 'request', return_value=Response()) as send, \
                        patch.object(publication, 'time', Clock()):
                    client.request(method, suffix)
                self.assertEqual(send.call_count, 1)
                self.assertEqual(send.call_args.kwargs['timeout'], expected_timeout)

    def test_access_denials_are_not_retried_and_quota_policy_keeps_three_attempts(self):
        for status, expected in ((401, 1), (403, 1), (429, 3)):
            with self.subTest(status=status):
                client = self.client()
                with patch.object(client.session, 'request', return_value=Response(status)) as send, \
                        patch.object(publication, 'time', Clock()):
                    with self.assertRaisesRegex(RuntimeError, 'Google Sheets HTTP ' + str(status)):
                        client.request('GET')
                self.assertEqual(send.call_count, expected)

    def test_mixed_network_and_quota_failures_do_not_multiply_retry_budgets(self):
        client, output = self.client(), io.StringIO()
        with patch.object(client.session, 'request', side_effect=[requests.ReadTimeout(),
                Response(429), requests.ReadTimeout()]) as send, \
                patch.object(publication, 'time', Clock()), contextlib.redirect_stdout(output):
            with self.assertRaises(RuntimeError) as failed:
                client.request('GET')
        self.assertEqual(send.call_count, 3)
        self.assertEqual(publication._failure_details(failed.exception)['sheets_attempts'], 3)

    def test_tls_and_configuration_errors_are_not_transient_read_retries(self):
        for error in (requests.exceptions.SSLError('PRIVATE_CERT'),
                      requests.exceptions.InvalidURL('PRIVATE_URL')):
            with self.subTest(error_type=type(error).__name__):
                client = self.client()
                client.publication_phase = 'PRIVATE_PHASE'
                with patch.object(client.session, 'request', side_effect=error) as send, \
                        patch.object(publication, 'time', Clock()):
                    with self.assertRaises(RuntimeError) as failed:
                        client.request('GET')
                self.assertEqual(send.call_count, 1)
                details = publication._failure_details(failed.exception)
                self.assertEqual(details['sheets_exception_type'], type(error).__name__)
                self.assertNotIn('publication_phase', details)
                self.assertNotIn('PRIVATE', json.dumps(details))

    def test_real_publication_certifies_only_after_final_readback_recovers(self):
        from test_unified_live import FakeUnified
        from sheets_normalized import prepare

        bundle = json.loads((Path(__file__).parent / 'fixtures/reconciled/mir_mac_listing_20261211.json').read_text())
        for failures in (1, 2):
            with self.subTest(failures=failures):
                # The existing HTTP model supplies sheet behavior. Replace its
                # demo row with the saved, real Mir public source records.
                model = FakeUnified()
                model.tabs['yandex_discounts_complete_all']['values'].pop()
                source = model.tabs['parser_offers']
                source['values'].extend(prepare(bundle)['parser_offers'])
                source['properties']['gridProperties']['rowCount'] = len(source['values'])
                client, output, progress, rejected = self.client(), io.StringIO(), io.StringIO(), []

                def send(method, url, **kwargs):
                    if client.publication_phase == 'final_readback' and len(rejected) < failures:
                        self.assertEqual(method, 'GET')
                        rejected.append(1)
                        raise requests.ReadTimeout('PRIVATE_URL PRIVATE_TOKEN')
                    return Response(body=model.request(method, url[len(client.root):], **kwargs))

                with patch.object(client.session, 'request', send), patch.object(publication, 'time', Clock()), \
                        contextlib.redirect_stdout(output), contextlib.redirect_stderr(progress):
                    if failures == 1:
                        result = publication.publish_all(as_of='2026-12-11', client=client)
                        self.assertEqual(result['audit']['output_records'], 3)
                    else:
                        with self.assertRaises(RuntimeError) as failed:
                            publication.publish_all(as_of='2026-12-11', client=client)
                        details = publication._failure_details(failed.exception)
                        self.assertEqual(details['publication_phase'], 'final_readback')
                        self.assertEqual(details['sheets_exception_type'], 'ReadTimeout')
                        self.assertEqual(details['sheets_attempts'], 2)
                self.assertEqual(len(rejected), failures)
                self.assertEqual('unified_views_published_and_readback_verified' in output.getvalue(), failures == 1)
                self.assertNotIn('PRIVATE', output.getvalue() + progress.getvalue())

    def test_deliberate_upsert_after_partial_commit_rereads_and_preserves_manual_cells(self):
        from test_unified_live import FakeUnified
        from sheets_normalized import prepare

        bundle = json.loads((Path(__file__).parent / 'fixtures/reconciled/mir_mac_listing_20261211.json').read_text())
        model = FakeUnified()
        model.tabs['yandex_discounts_complete_all']['values'].pop()
        source = model.tabs['parser_offers']
        source['values'].extend(prepare(bundle)['parser_offers'])
        source['properties']['gridProperties']['rowCount'] = len(source['values'])
        client, output, progress, clock = self.client(), io.StringIO(), io.StringIO(), Clock()

        def healthy_send(method, url, **kwargs):
            return Response(body=model.request(method, url[len(client.root):], **kwargs))

        with patch.object(client.session, 'request', healthy_send), patch.object(publication, 'time', clock), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(progress):
            publication.publish_all(as_of='2026-12-11', client=client)
        title = 'normalized_conditions'
        table, width = model.tabs[title], len(client.schemas[title])
        incoming = [row[:width] for row in table['values'][1:]]
        # Change only test infrastructure metadata, keeping the real terms.
        for row in incoming:
            row[-1] = 'next-generation'
        table['values'][1].append('PRIVATE_MANUAL_NOTE')
        table['values'][-1].append('PRIVATE_OTHER_NOTE')
        first_written, later_written = [], []
        batches, resuming = 0, False

        def partial_send(method, url, **kwargs):
            nonlocal batches
            data = [op['updateCells'] for op in kwargs.get('json', {}).get('requests', [])
                    if 'updateCells' in op]
            response = healthy_send(method, url, **kwargs)
            if data:
                (later_written if resuming else first_written).extend(
                    item['range']['startRowIndex'] for item in data)
                if not resuming:
                    batches += 1
                    if batches == 2:
                        raise requests.ReadTimeout('PRIVATE_URL lost acknowledgement after commit')
            return response

        progress = io.StringIO()
        with patch.object(client.session, 'request', partial_send), patch.object(publication, 'time', clock), \
                patch.object(sheets_sync, 'MAX_BATCH_BYTES', 3000), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(progress):
            with self.assertRaises(RuntimeError) as failed:
                publication._upsert_with_progress(client, title, incoming, phase='write_conditions')
            self.assertEqual(batches, 2)
            self.assertLess(len(first_written), len(incoming))
            details = publication._failure_details(failed.exception)
            self.assertEqual(details['sheets_method'], 'POST')
            self.assertEqual(details['sheets_attempts'], 1)
            self.assertEqual(details['publication_phase'], 'write_conditions')
            self.assertEqual([json.loads(line)['state'] for line in progress.getvalue().splitlines()], ['started'])
            resuming = True
            changed = publication._upsert_with_progress(client, title, incoming, phase='write_conditions')
        self.assertEqual(changed, len(incoming) - len(first_written))
        self.assertFalse(set(first_written) & set(later_written))
        self.assertEqual(set(first_written + later_written), set(range(1, len(incoming) + 1)))
        self.assertEqual([row[:width] for row in table['values'][1:]], incoming)
        self.assertEqual(table['values'][1][width], 'PRIVATE_MANUAL_NOTE')
        self.assertEqual(table['values'][-1][width], 'PRIVATE_OTHER_NOTE')
        events = [json.loads(line) for line in progress.getvalue().splitlines()]
        self.assertEqual([event['state'] for event in events], ['started', 'started', 'completed'])
        self.assertTrue(all(event['publication_phase'] == 'write_conditions' for event in events))
        self.assertNotIn('PRIVATE', output.getvalue() + progress.getvalue() + json.dumps(details))


if __name__ == '__main__':
    unittest.main()
