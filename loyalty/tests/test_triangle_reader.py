"""The airline's Golden Triangle card, current hotel booking receipt, and legacy row."""
import copy
from pathlib import Path
import unittest

from adapters import extract
from catalogue_view import build_catalogue
from known_rules import CONFIG
from test_catalogue_view import record
from test_source_availability_dates import stored_input
from triangle_booking import ARTICLE, booking_offer
from triangle_reader import AIRLINE, AIRLINE_URL, HOTEL, MANUAL, PROGRAM
from unified_normalization import make_input, normalize_record

NOW = "2026-12-02T23:18:11.967766+00:00"
STAY = "Дата заезда 3 декабря 2026. Дата выезда 4 декабря 2026."
EKP = "f229eb5366a2d15b755117959b200d758b65b8d45ba60ac1dad43cc3c37d0b84"
FIXTURE = Path(__file__).parent / "fixtures_live" / "triangle-wings-20261203.html"


def source_input(offer):
    source = dict(source_id=offer["source_id"], name=offer["program"], root=offer["source_url"],
                  observed_at=offer["observed_at"], status="ok", normalized=1, discovered=1, failed=0,
                  errors=[], region=None, coverage="source_offer")
    raw = stored_input(dict(schema_version=2, run_id="123:1", observed_at=offer["observed_at"],
                            sources=[source], records=[offer]))
    return normalize_record(make_input(raw), as_of="2026-12-03")


def current():
    air, = extract("ural", FIXTURE.read_text(), AIRLINE_URL.split("#")[0], NOW)
    hotel = booking_offer(CONFIG["ural_triangle_rules"], NOW, "15% Отменить промокод", STAY)
    manual = record("15% на проживание", id=MANUAL, origin="loyalty_partner_benefits",
                    partner="Бутик-отель «Золотой Треугольник»", program=PROGRAM,
                    source_url=ARTICLE, observed_at="2026-09-11", activation="",
                    conditions="Прямое бронирование с промокодом URALAIRLINES.",
                    original={"fields": {"Комментарий": {"value": "Одинаковая скидка для участника программы"},
                                         "Ручной комментарий": {"value": "Пометка"}}})
    ekp = record("Скидка 15% на проживание", id=EKP, program="Единая карта петербуржца",
                 partner="Золотой Треугольник", origin="parser_offers",
                 conditions="Для держателей Единой карты петербуржца", activation="")
    return [source_input(air), source_input(hotel), manual, ekp]


class TriangleReaderTests(unittest.TestCase):
    def test_two_published_sources_produce_one_practical_offer_and_keep_user_comments_and_ekp(self):
        data = current()
        original = copy.deepcopy(data)
        result = build_catalogue(data, as_of="2026-12-03")
        rows = {r[13]: r for r in result["rows"]}
        self.assertEqual(set(rows), {AIRLINE, EKP})
        r = rows[AIRLINE]
        self.assertEqual(r[3], "Код: URALAIRLINES")
        for term in ("15%", "синего", "серебряного", "золотого"):
            self.assertIn(term, r[2])
        self.assertIn("При заезде", r[4])
        self.assertIn("Невозвратный тариф исключён", r[5])
        for term in ("https://gthotel.ru/booking/", "03.12.2026", STAY, "Пометка", "Одинаковая скидка"):
            self.assertIn(term, r[10])
        self.assertNotIn("404", r[10])
        self.assertIn("03.12.2026", r[12])
        self.assertEqual({r["id"]: r["same_as"] for r in result["removed"]}, {HOTEL:AIRLINE, MANUAL:AIRLINE})
        self.assertEqual(data, original)

    def test_a_later_reader_date_keeps_both_actual_dates_and_does_not_refresh_either(self):
        for hotel_renewed in (False, True):
            with self.subTest(hotel_renewed=hotel_renewed):
                data = current()
                if hotel_renewed:
                    data[1]["raw"]["observed_at"] = "2027-01-12T08:00:00+00:00"
                    data[1]["raw"]["details"]["stay"] = "Дата заезда 12 января 2027. Дата выезда 13 января 2027."
                for day in ("2027-01-13", "2027-02-15"):
                    rows = {r[13]: r for r in build_catalogue(data, as_of=day)["rows"]}
                    self.assertEqual(set(rows), {AIRLINE, EKP})
                    self.assertIn("Условия авиакомпании проверены 03.12.2026", rows[AIRLINE][10])
                    hotel_day = "12.01.2027" if hotel_renewed else "03.12.2026"
                    self.assertEqual(rows[AIRLINE][12], "Последняя успешная проверка промокода " + hotel_day)
                    self.assertIn("Промокод принят формой отеля " + hotel_day, rows[AIRLINE][10])
                    self.assertIn(data[1]["raw"]["details"]["stay"], rows[AIRLINE][10])

    def test_conditions_that_have_ended_or_changed_do_not_suppress_independent_sources(self):
        for scenario in ("ended", "future_start", "extra_rate", "withdrawn", "future_utc"):
            with self.subTest(scenario=scenario):
                data = current()
                if scenario == "ended": data[1]["validity"]["until"] = "2026-12-31"
                if scenario == "future_start": data[1]["validity"]["from"] = "2027-02-01"
                if scenario == "extra_rate": data[0]["raw"]["conditions"] += " Теперь скидка 10%."
                if scenario == "withdrawn": data[0]["raw"]["conditions"] += " Акция завершена."
                if scenario == "future_utc": data[0]["raw"]["observed_at"] = "2027-01-12T23:40:00-04:00"
                rows = {r[13]: r for r in build_catalogue(data, as_of="2027-01-12")["rows"]}
                self.assertIn(MANUAL, rows)
                self.assertIn(EKP, rows)
                if AIRLINE in rows:
                    self.assertNotIn("Последняя успешная проверка промокода", rows[AIRLINE][12])

    def test_missing_future_or_conflicting_evidence_does_not_replace_independent_sources(self):
        for scenario in ("missing", "future", "other_code", "other_rate", "changed_restriction"):
            with self.subTest(scenario=scenario):
                data = current()
                if scenario == "missing": data.pop(1)
                if scenario == "other_code": data[0]["codes"][0]["value"] = "OTHER"
                if scenario == "other_rate": data[1]["raw"]["details"]["applied_discount"] = "10% Отменить промокод"
                if scenario == "changed_restriction":
                    data[0]["raw"]["conditions"] = data[0]["raw"]["conditions"].replace("невозвратным", "")
                day = {"future":"2026-11-30"}.get(scenario, "2026-12-03")
                rows = {r[13]: r for r in build_catalogue(data, as_of=day)["rows"]}
                self.assertIn(MANUAL, rows)
                self.assertNotIn("Промокод принят формой отеля", rows[AIRLINE][10])
                self.assertIn(EKP, rows)
