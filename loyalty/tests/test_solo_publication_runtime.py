"""Saved external SOLO evidence replays in the publisher without a browser SDK."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


class SoloPublicationRuntime(unittest.TestCase):
    def test_external_rules_validate_and_render_without_collector_dependencies(self):
        loyalty = Path(__file__).parents[1]
        fixture = Path(__file__).parent / 'fixtures' / 'solo_external_publication_20261211.json'
        script = '''
import collections, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
# A fresh process prevents an already imported collector from concealing the
# publisher's missing dependencies. These modules must never be reached here.
for optional in ('playwright', 'PIL', 'jsonschema', 'pandas'):
    sys.modules[optional] = None
from sheets_normalized import prepare, SCHEMAS
from unified_normalization import make_input, normalize_inputs
from catalogue_view import record_row
from document_catalogue import document_sources
fixture = json.loads(Path(sys.argv[2]).read_text())
records = fixture['records']
counts = collections.Counter(row['source_id'] for row in records)
reports = [dict(source_id=source, name='SOLO Club — Bank of Georgia', root='https://www.solo.ge',
                status='ok', discovered=count, normalized=count, failed=0,
                coverage='Saved external-rule fixture subset', errors=[], region=None,
                observed_at=fixture['observed_at']) for source, count in counts.items()]
bundle = dict(schema_version=2, run_id=fixture['source_artifact_run'],
              observed_at=fixture['observed_at'], records=records, sources=reports)
prepared = prepare(bundle)
inputs = [make_input(dict(id=row[0], origin='parser_offers', row=number,
                          fields={key: {'value': value} for key, value in zip(SCHEMAS['parser_offers'], row)}))
          for number, row in enumerate(prepared['parser_offers'], 2)]
result = normalize_inputs(inputs, as_of=fixture['observed_at'][:10])
visible = [record_row(row, fixture['observed_at'][:10]) for row in result['records']]
documents = document_sources([row['raw'] for row in result['records']])
print(json.dumps(dict(prepared=len(prepared['parser_offers']), normalized=len(result['records']),
                     visible=sum(row is not None and reason is None for row, reason in visible),
                     native_ids=sorted(row['native_id'] for row in records),
                     document_count=len({document['sha256'] for document in documents}))))
'''
        result = subprocess.run(
            [sys.executable, '-I', '-c', script, str(loyalty), str(fixture)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'prepared': 9, 'normalized': 9, 'visible': 9, 'document_count': 5,
            'native_ids': sorted([
                'campaign:14806', 'campaign:14810',
                'visa:dragonpass:signature', 'visa:dragonpass:platinum',
                'visa:fasttrack_international:signature', 'visa:fasttrack_international:platinum',
                'visa:fasttrack_tbilisi:signature', 'visa:fasttrack_tbilisi:platinum', 'visa:concierge',
            ]),
        })


if __name__ == '__main__':
    unittest.main()
