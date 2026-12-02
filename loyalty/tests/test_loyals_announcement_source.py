"""Public Loyals excerpts from posts 2336 and 2341 in November 2026."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from announcements import parse_feed
from normalized import content_hash, validate_offer
from test_more_announcements import post


class LoyalsAnnouncementTests(unittest.TestCase):
    def test_source_keeps_attributed_offer_and_ignores_arts_news(self):
        sources = json.loads((ROOT / 'sources_normalized.json').read_text())
        cfg = next(s for s in sources if s['id'] == 'loyals_announcements')
        observed = '2026-12-03T00:00:00+00:00'
        offer = 'По карте Loyals или при предъявлении поста — скидка 15% до 15 декабря.'
        news = '26 ноября 2026 года ПЕРФОРМА(Р) при информационной поддержке гида GreatList представит премьеру «16 фортепианных пьес» Ильи Демуцкого'
        html = post('loyalsrussia', 2336, offer, '2026-11-19T17:27:00+00:00')
        html += post('loyalsrussia', 2341, news, '2026-11-23T13:10:00+00:00')
        result = parse_feed(html, cfg, observed)
        self.assertEqual(result['errors'], [])
        self.assertEqual([row['native_id'] for row in result['records']], ['loyalsrussia/2336'])
        row = result['records'][0]
        self.assertEqual(row['source_url'], 'https://t.me/loyalsrussia/2336')
        self.assertEqual(row['benefit_text'], offer)
        self.assertEqual(row['source_status'], 'announced_unverified')
        validate_offer(row)
        row.update(record_kind='partner_offer', link_kind='detail_page', source_status='published')
        row['content_sha256'] = content_hash(row)
        with self.assertRaises(ValueError):
            validate_offer(row)


class LoyalsRedemptionProjectionTests(unittest.TestCase):
    def test_reviewed_checkout_post_requires_exact_content_and_unexpired_date(self):
        from unittest.mock import patch
        from catalogue_view import build_catalogue
        import loyals_redemption as redemption
        from test_source_availability_dates import stored_input
        from unified_normalization import make_input, normalize_record

        # Exercise the complete storage path with the short redeemable clause,
        # without redistributing the restaurant's full promotional copy.
        caption = 'По карте Loyals или при предъявлении поста — скидка 15% до 15 декабря.'
        sources = json.loads((ROOT / 'sources_normalized.json').read_text())
        cfg = next(s for s in sources if s['id'] == 'loyals_announcements')
        stamp = '2026-12-03T00:00:00+00:00'
        html = post('loyalsrussia', 2336, caption, '2026-11-19T17:27:00+00:00')
        source_rows = parse_feed(html, cfg, stamp)['records']
        report = dict(source_id=cfg['id'], name=cfg['name'], root=cfg['url'], status='ok',
                      observed_at=stamp, normalized=1, discovered=1, failed=0, errors=[], region=None,
                      coverage='public_announcement_window_not_catalog')
        bundle = dict(schema_version=2, run_id='123:1', observed_at=stamp,
                      records=source_rows, sources=[report])
        snapshot = make_input(stored_input(bundle))

        def rows(on):
            normalized = normalize_record(snapshot, as_of=on)
            return build_catalogue([normalized], as_of=on)['rows']

        self.assertEqual(rows('2026-12-03'), [])  # partial caption isn't the reviewed post
        with patch.object(redemption, 'CAPTION_SHA256', redemption.caption_fingerprint(caption)):
            visible, = rows('2026-12-15')
            self.assertEqual(visible[:5], ['Ботаника', 'Loyals', 'Скидка 15%', '',
                                           'Предъявить карту Loyals или показать пост.'])
            self.assertEqual(visible[6], 'до 2026-12-15')
            self.assertEqual(visible[9], 'https://t.me/loyalsrussia/2336')
            self.assertEqual(rows('2026-12-16'), [])
            self.assertEqual(rows('2026-11-18'), [])
            snapshot['details']['message_parts'][0]['text'] = caption.replace('15%', '5%')
            self.assertEqual(rows('2026-12-03'), [])

    def test_historical_website_record_only_held_for_unchanged_2023_post(self):
        from loyals_redemption import historical_spring_card

        row = dict(source_id='loyals', source_status='public_http_unverified',
                   benefit='С 24 апреля по 24 июня обладателям карты Loyals полагается скидка 15%',
                   details={'public_post': {'id': 5763, 'link': 'https://loyals.ru/botanika-2/',
                                            'modified_gmt': '2023-04-24T13:03:33'}})
        self.assertTrue(historical_spring_card(row, '2026-12-03'))
        row['details']['public_post']['modified_gmt'] = '2026-12-02T00:00:00'
        self.assertFalse(historical_spring_card(row, '2026-12-03'))
