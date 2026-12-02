"""December 2026 public listing excerpts from vamprivet.ru, without detail claims."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mir_listing_sheet import build_sheet

MSK = 'Москва и МО'
SPB = 'Санкт-Петербург и ЛО'
GUIDE = {
    'url': 'https://vamprivet.ru/promo/puteshestviya-i-otdyh/avtorskie-ekskursii-ot-opytnykh-gidov-3/',
    'text': 'GuideGo\nСервис экскурсий по всему миру\nСкидка 10%\n\nпри заказе любой экскурсии на сайте по промокоду',
}
TICKETS = {
    'url': 'https://vamprivet.ru/promo/razvlecheniya/bilety-so-skidkoy-na-detskie-shou-i-yelki-s-lyubimymi-geroyami-v-moskve/',
    'text': 'билет.клаб\nОрганизация детских шоу\nСкидка 25%\n\nна покупку билетов на детские спектакли и новогодние шоу на сайте bilet.club по промокоду',
}
BEAUTY = {
    'url': 'https://vamprivet.ru/promo/krasota-i-zdorovye/kachestvenno-novyy-uroven-ukhoda-za-vashey-kozhey-1/',
    'text': 'Millennial Beauty\nВысокоэффективный уход за кожей\nКешбэк 10%\n\nза покупки на сайте Millennial Beauty\n\nАктивировать\n\nСБП',
}


def source(method, moscow, petersburg):
    return {'source_url': 'https://vamprivet.ru/promo/', 'selected_payment': method,
            'observed_at': '2026-12-02T23:19:42.753Z', 'regions': {MSK: moscow, SPB: petersburg}}


class MirListingSheetTests(unittest.TestCase):
    def setUp(self):
        self.card = source('Мир', [GUIDE, TICKETS], [GUIDE])
        self.sbp = source('СБП', [GUIDE, TICKETS, BEAUTY], [GUIDE, BEAUTY])

    def build(self):
        return build_sheet(self.card, self.sbp, (2, 1), (3, 2))

    def test_dedup_preserves_exact_url_per_filter_and_displayed_subtitle(self):
        rows = self.build()
        self.assertIn('03.12.2026 02:19:42 МСК', rows[3][0])
        offers = {row[-1]: row for row in rows[6:]}
        self.assertEqual(len(offers), 3)
        self.assertEqual(offers[GUIDE['url']][3:7], ['✓', '✓', '✓', '✓'])
        self.assertEqual(offers[TICKETS['url']][3:7], ['✓', '', '✓', ''])
        beauty = offers[BEAUTY['url']]
        self.assertEqual(beauty[1], 'Кешбэк 10%\nза покупки на сайте Millennial Beauty')
        self.assertEqual(beauty[2], 'Высокоэффективный уход за кожей\nАктивировать\nСБП')
        self.assertEqual(beauty[3:7], ['', '', '✓', '✓'])

    def test_duplicate_wrong_region_and_method_and_out_of_scope_url(self):
        incompatible = [
            dict(self.card, regions={MSK: [GUIDE, GUIDE], SPB: [GUIDE]}),
            dict(self.card, regions={MSK: [GUIDE, TICKETS]}),
            dict(self.card, selected_payment='СБП'),
            dict(self.card, regions={MSK: [GUIDE, dict(TICKETS, url='https://vamprivet.ru/')], SPB: [GUIDE]}),
        ]
        for value in incompatible:
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_sheet(value, self.sbp, (2, 1), (3, 2))
        with self.assertRaises(ValueError):
            build_sheet(self.card, self.sbp, (10001, 1), (3, 2))

    def test_incomplete_capture_cannot_replace_previous_output(self):
        self.sbp['regions'][SPB].pop()
        with tempfile.TemporaryDirectory() as tmp:
            a, b, out = (Path(tmp) / name for name in ('mir.json', 'sbp.json', 'sheet.json'))
            a.write_text(json.dumps(self.card)); b.write_text(json.dumps(self.sbp))
            out.write_text('previous')
            result = subprocess.run([sys.executable, str(ROOT / 'mir_listing_sheet.py'),
                                     '--mir', str(a), '--sbp', str(b), '--mir-totals', '2', '1',
                                     '--sbp-totals', '3', '2', '--output', str(out)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'count mismatch', result.stderr)
            self.assertEqual(out.read_text(), 'previous')
            self.assertEqual(set(Path(tmp).iterdir()), {a, b, out})
