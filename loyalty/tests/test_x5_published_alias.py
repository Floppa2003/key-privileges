"""Exercise the already-published UUID row and its official /partners/124 alias."""
import json
import unittest
from copy import deepcopy
from pathlib import Path

import x5_partners as x5
from sheets_normalized import prepare,SCHEMAS
from source_lifecycle import reconcile_rows
from test_catalogue_expansion import bundle

FIXTURES=Path(__file__).parent/'fixtures_live'
ORIGINAL=json.loads((FIXTURES/'x5-published-ok50-20261201.json').read_text())
OLD=next(r['evidence'] for r in json.loads(
    (FIXTURES/'observed-x5-magnit-rewards-20261114.json').read_text())['records']
    if r['source']==x5.SOURCE and r['evidence']['native']=='124')
FIRST='2026-12-01T15:18:35.965156+00:00'
FOLLOW='2026-12-01T16:00:00+00:00'


def update(state,b):
    incoming=prepare(b)['parser_offers']
    changes=reconcile_rows(b,state,incoming)
    by_id={r[0]:r for r in state[1:]}
    by_id.update((r[0],r) for r in changes)
    return [state[0],*by_id.values()]


def visible(state):
    return [json.loads(r[20])['public_reward_evidence']['native'] for r in state[1:]
            if not json.loads(r[20]).get('_lifecycle')]


class PublishedAlias(unittest.TestCase):
    def test_previous_upload_partial_then_complete_and_historical_replay(self):
        uuid=ORIGINAL['native']
        self.assertEqual(x5.stable_native(uuid),'124')
        old=bundle(x5.SOURCE,[OLD],now='2026-11-14T12:19:32.114244+00:00')
        published=bundle(x5.SOURCE,[ORIGINAL],now=FIRST)
        state=update(update([SCHEMAS['parser_offers']],old),published)
        self.assertEqual(visible(state),[uuid])
        canonical=dict(ORIGINAL,native='124')
        partial=bundle(x5.SOURCE,[canonical],now=FOLLOW,errors=[{'reason':'http_503'}])
        self.assertEqual(update(state,partial),state)
        current=bundle(x5.SOURCE,[canonical],now=FOLLOW)
        state=update(state,current)
        self.assertEqual(visible(state),['124'])
        self.assertEqual(len(state),3)
        self.assertEqual(update(state,published),state)
        self.assertEqual(update(state,bundle(x5.SOURCE,[ORIGINAL],now=FOLLOW)),state)

    def test_unpublished_uuid_evidence_cannot_use_compatibility_exception(self):
        wrong=deepcopy(ORIGINAL);wrong['page_sha256']='f'*64
        with self.assertRaisesRegex(ValueError,'x5_offer_url'):
            x5.source_fields(wrong)
