"""Verify the data path from retained first-party HTML through the buyer's headline."""
import unittest
from pathlib import Path

from sheets_normalized import SCHEMAS,prepare
from test_catalogue_expansion import bundle
from unified_normalization import make_input,normalize_record
import x5_partners as x5
from x5_reader_rate import partner_exchange_headline

FIXTURES=Path(__file__).parent/'fixtures_live'
NOW='2026-12-01T12:00:00Z'


def normal(rate=None):
    cards=x5.current_cards(x5.decode_loader((FIXTURES/'x5-catalogue-20261201.txt').read_text()),100)
    card=next(c for c in cards.values() if c['partnerName']=='Аэрофлот Бонус')
    e=x5.current_detail((FIXTURES/'x5-detail-20261201.html').read_text(),card,NOW)['details']['public_reward_evidence']
    if rate is not None:
        e['exchange_terms']=rate
        e['activation']=rate
    row=prepare(bundle(x5.SOURCE,[e],now=NOW))['parser_offers'][0]
    raw=make_input(dict(id=row[0],origin='parser_offers',row=3059,
                        fields={h:{'value':v} for h,v in zip(SCHEMAS['parser_offers'],row)}))
    return normalize_record(raw,as_of=NOW[:10])


class BuyerRate(unittest.TestCase):
    def test_exact_current_pair_and_publisher_rate_change(self):
        self.assertEqual(partner_exchange_headline(normal()),'50 миль за каждые 500 баллов')
        self.assertEqual(partner_exchange_headline(normal('60 миль за каждые 800 баллов.')),
                         '60 миль за каждые 800 баллов')

    def test_previous_rate_cannot_be_promoted_as_current(self):
        for source in ('50 миль вместо 20 миль за каждые 500 баллов.',
                       'Ранее: 20 миль за каждые 500 баллов.',
                       '50 миль вместо\n20 миль за каждые 500 баллов.',
                       'Ранее:\n20 миль за каждые 500 баллов.',
                       '50 миль за каждые 500 баллов. 20 миль за каждые 500 баллов.'):
            with self.subTest(source=source):
                self.assertIsNone(partner_exchange_headline(normal(source)))

    def test_another_record_cannot_borrow_programme_rate(self):
        row=normal();row['id']='f'*64
        self.assertIsNone(partner_exchange_headline(row))
