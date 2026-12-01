"""Public X5, GallaDance and Ramada HTML captured on 1 December 2026.

The snapshots keep the published article DOM and omit decorative media and controls.
X5 includes the following recommendations section to guard the extraction boundary.
"""
import json
import sys
import unittest
from pathlib import Path

from bs4 import BeautifulSoup

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from known_rules import CONFIG as RULES, parse_known_rule
from normalized import validate_offer
from partner_pages import extract_partner_page

FIXTURES = BASE / "tests" / "fixtures_live"
NOW = "2026-12-01T15:00:00+00:00"
X5 = "https://x5club.ru/partners/202?redirectedFrom=landing"
RAMADA = "https://ramadayekaterinburg.com/special/wings/"
GALLA = "https://www.galladance.com/offers/shares/aeroflot-bonus/"


def capture(name):
    return (FIXTURES / (name + "-20261201.html")).read_text()


class DecemberPartnerRoutes(unittest.TestCase):
    def test_registered_collectors_read_the_published_static_articles(self):
        registry = {cfg["id"]: cfg for cfg in json.loads((BASE / "sources_normalized.json").read_text())}
        self.assertIs(registry["af_galladance"]["render"], False)
        for source, url in (("af_x5_rules", X5), ("ural_ramada_rules", RAMADA)):
            with self.subTest(source=source):
                self.assertEqual(registry[source]["url"], url)
                self.assertEqual(RULES[source]["url"], url)
                self.assertIs(RULES[source]["render"], False)

    def test_x5_rules_own_the_exchange_and_its_deadline(self):
        source = capture("x5-aeroflot")
        self.assertIn("ВКонтакте", source)
        row, = parse_known_rule("af_x5_rules", source, X5, NOW)
        validate_offer(row)
        self.assertEqual(row["id"], "3060e68d4e94c9cb0c4aeea0f83ddd6923bad6e2b9fb3ee324e3454ffad443e3")
        exchange = row["details"]["exchange_rule"]
        self.assertEqual((exchange["miles"], exchange["basis_amount"]), ("50", "500"))
        self.assertEqual(row["valid_until"], "2027-01-31")
        self.assertNotIn("ВКонтакте", row["conditions_text"])

    def test_x5_repeated_offer_sections_are_rejected(self):
        tree = BeautifulSoup(capture("x5-aeroflot"), "html.parser")
        article = tree.select_one("main section")
        article.insert_after(BeautifulSoup(str(article), "html.parser"))
        with self.assertRaises(ValueError):
            parse_known_rule("af_x5_rules", str(tree), X5, NOW)

    def test_ramada_canonical_article_retains_the_rate(self):
        row, = parse_known_rule("ural_ramada_rules", capture("ramada-wings"), RAMADA, NOW)
        validate_offer(row)
        self.assertEqual(row["id"], "53c6f8f0949b7bda38e547efe20f1df61f5179c4a46fd329a2973d805fbf8655")
        self.assertIn("10%", row["conditions_text"].replace(" ", ""))
        self.assertIn("Крылья", row["conditions_text"])

    def test_galladance_normal_html_contains_card_rates(self):
        tree = BeautifulSoup(capture("galladance-aeroflot"), "html.parser")
        row, = extract_partner_page("af_galladance", tree, GALLA, NOW)
        validate_offer(row)
        clean = " ".join(row["conditions_text"].split())
        self.assertIn("1 миля начисляется за каждые потраченные 50 рублей", clean)
        self.assertIn("3 000 миль", clean)
        self.assertIn("5 000 миль", clean)


class ClosedPowerbankCampaign(unittest.TestCase):
    def test_closed_report_matches_retained_campaign_and_display(self):
        from t2_source import URLS, closed_powerbank_report, is_closed_powerbank_report, page_records
        from catalogue_view import record_row
        from unified_normalization import make_input, normalize_record
        from test_source_availability_dates import stored_input

        url = URLS["t2_powerbank"]
        report = dict(source_id="t2_powerbank", root=url, observed_at=NOW,
                      normalized=0, discovered=0, failed=0, errors=[])
        self.assertIsNone(closed_powerbank_report(report, NOW))
        self.assertEqual(report["status"], "retired")
        self.assertEqual(report["route_kind"], "ended_campaign")
        self.assertTrue(is_closed_powerbank_report(report))
        retirement = report["retirement"]
        for change in ({"normalized": 1}, {"discovered": True}, {"errors": ["http_503"]},
                       {"root": URLS["t2_mixx"]}, {"retirement": dict(retirement, closure_notice_url="")}):
            self.assertFalse(is_closed_powerbank_report(dict(report, **change)))
        previous = retirement["last_verified_live_observation"]
        row, = page_records("t2_powerbank", (FIXTURES / "t2-powerbank.html").read_text(), previous)
        self.assertEqual((retirement["offer_id"], retirement["native_id"]), (row["id"], row["native_id"]))
        self.assertEqual(retirement["valid_until"], row["valid_until"])
        self.assertEqual(retirement["campaign_url"], row["source_url"])
        self.assertEqual(row["validity_status"], "expired_by_published_end")

        historical_report = dict(source_id="t2_powerbank", name="T2", root=url, observed_at=previous,
                                 status="ok", normalized=1, discovered=1, failed=0, errors=[], region=None,
                                 coverage="reviewed_public_program_page_not_all_personal_privileges")
        stored = stored_input(dict(schema_version=2, run_id="123:1", observed_at=previous,
                                   records=[row], sources=[historical_report]))
        current = normalize_record(make_input(stored), as_of=NOW[:10])
        self.assertEqual(record_row(current, NOW[:10]), (None, "истёкший срок"))

    def test_another_source_url_or_earlier_date_cannot_claim_retirement(self):
        from t2_source import URLS, closed_powerbank_report

        for source, url, as_of in [
            ("t2_mixx_s", URLS["t2_mixx_s"], NOW),
            ("t2_powerbank", URLS["t2_mixx_s"], NOW),
            ("t2_powerbank", URLS["t2_powerbank"], "2026-07-01T00:00:00Z"),
        ]:
            with self.subTest(source=source, url=url, as_of=as_of), self.assertRaises(ValueError):
                closed_powerbank_report(dict(source_id=source, root=url, observed_at=as_of,
                                             normalized=0, discovered=0, failed=0, errors=[]), as_of)
