"""The X5 offer owner, earlier manual entry and Aeroflot's own published base rate."""
import copy
import unittest
from pathlib import Path

from catalogue_view import build_catalogue
from known_rules import parse_known_rule
from test_catalogue_view import record
from test_source_availability_dates import stored_input
from unified_normalization import make_input, normalize_record

NOW = "2026-12-01T15:18:35.965156+00:00"
URL = "https://x5club.ru/partners/202?redirectedFrom=landing"
AIR_URL = "https://www.aeroflot.ru/partners/ws/v.0.0.3/json/partner/get?id=525552&lang=ru"
MANUAL = "aaa22a224511206aeefa4fdf949b4e7fc867431a0ac56d54fa0e1561d1655296"
AIRLINE = "f13f7e3fbfaf80f36a56f80314d1ff79da3fa9cc861ef16bd39d508a5ca665e7"
OWNER = "3060e68d4e94c9cb0c4aeea0f83ddd6923bad6e2b9fb3ee324e3454ffad443e3"
CAPTURE = Path(__file__).with_name("fixtures_live") / "x5-aeroflot-20261201.html"


def sources(html=None, as_of="2026-12-01"):
    rows = parse_known_rule("af_x5_rules", html or CAPTURE.read_text(), URL, NOW)
    report = dict(source_id="af_x5_rules", name="X5", root=URL, observed_at=NOW,
                  status="ok", normalized=1, discovered=1, failed=0, errors=[], region=None, coverage="known_rules")
    sheet = stored_input(dict(schema_version=2, run_id="123:1", observed_at=NOW, records=rows, sources=[report]))
    owner = normalize_record(make_input(sheet), as_of=as_of)
    manual = record("500 баллов X5 Клуб = 20 миль «Аэрофлот Бонус»", id=MANUAL,
                    program="Аэрофлот Бонус + X5 Клуб", partner="X5 Клуб", title="X5 Клуб",
                    source_url=URL, observed_at="2026-09-11", origin="loyalty_partner_benefits",
                    kind="legacy_offer", conditions="", activation="")
    air = record("20 миль за каждые 500 баллов", id=AIRLINE, program="Аэрофлот Бонус",
                 partner="«Х5 Клуб»", title="«Х5 Клуб»", source_url=AIR_URL, observed_at="2026-11-26",
                 conditions="", activation="", source_status="public_api_google_import")
    return [manual, air, owner]


class X5ExchangePromotion(unittest.TestCase):
    def test_current_offer_reconciles_the_three_rows_without_mutating_sources(self):
        records = sources()
        original = copy.deepcopy(records)
        result = build_catalogue(records, as_of="2026-12-01")
        rows = {r[13]: r for r in result["rows"]}
        self.assertEqual(set(rows), {AIRLINE, OWNER})
        self.assertEqual(rows[OWNER][2], "50 миль за каждые 500 баллов")
        self.assertIn("Справка", rows[AIRLINE][11])
        self.assertIn("50 миль за каждые 500 баллов", rows[AIRLINE][10])
        self.assertIn("20 миль за каждые 500 баллов", rows[AIRLINE][10])
        self.assertIn("2027-01-31", rows[AIRLINE][6])
        self.assertIn(URL, rows[AIRLINE][10])
        self.assertEqual(rows[AIRLINE][9], AIR_URL)
        self.assertEqual(result["removed"][0]["same_as"], OWNER)
        self.assertEqual(records, original)

    def test_expiry_missing_owner_or_missing_replacement_never_changes_other_sources(self):
        for scenario in ("expired", "before_observation", "no_owner", "no_replacement"):
            with self.subTest(scenario=scenario):
                day = {"expired": "2027-02-01", "before_observation": "2026-11-30"}.get(scenario, "2026-12-01")
                # The current terms still contain the exact formal rate without an explicit base.
                html = CAPTURE.read_text().replace("вместо 20", "") if scenario == "no_replacement" else None
                data = sources(html, as_of=day)
                if scenario == "no_owner":
                    data.pop()
                rows = {r[13]: r for r in build_catalogue(data, as_of=day)["rows"]}
                self.assertEqual(rows[AIRLINE][2], "20 миль за каждые 500 баллов")
                self.assertIn(MANUAL, rows)

    def test_corroborating_x5_partner_card_is_the_only_practical_offer(self):
        from test_x5_reader_rate import normal
        current = normal()
        result = build_catalogue([current, *sources()], as_of="2026-12-01")
        rows = {r[13]: r for r in result["rows"]}
        self.assertEqual(set(rows), {current["id"], AIRLINE})
        self.assertEqual(rows[current["id"]][2], "50 миль за каждые 500 баллов")
        self.assertIn(URL, rows[current["id"]][10])
        self.assertEqual({o["id"]: o["same_as"] for o in result["removed"]},
                         {MANUAL: current["id"], OWNER: current["id"]})

    def test_conflicting_current_x5_rates_do_not_override_independent_records(self):
        from test_x5_reader_rate import normal
        current = normal("60 миль за каждые 800 баллов.")
        rows = {r[13]: r for r in build_catalogue([current, *sources()], as_of="2026-12-01")["rows"]}
        self.assertIn(MANUAL, rows)
        self.assertEqual(rows[AIRLINE][2], "20 миль за каждые 500 баллов")
