"""Exact public Golden Triangle offers observed before the hotel's terms URL returned 404."""
import copy
import unittest

from catalogue_view import record_row
from test_catalogue_view import record

HOTEL_URL = "https://gthotel.ru/offers/uralskie-avialinii/"
AIRLINE_URL = "https://www.uralairlines.ru/partners/#partner_3154"
WINGS = "Уральские авиалинии — «Крылья»"
OBSERVATIONS = (
    ("6bff31dd537ca7cb43646355209ee70864357e906bfe8ab9e23dbb596df3b2ac", "parser_offers", AIRLINE_URL,
     "2026-09-27T10:38:04.287610+00:00"),
    ("91b5ffa1eedda8953ca2c3d6d7ac77d8cd8ba1de256e379e39d0a7cb8188a460", "loyalty_partner_benefits", HOTEL_URL,
     "2026-09-11"),
    ("b3c9ad2e643f65823a96ec06ff5b10f6e54b2c07eb39fe77a6960119790c28af", "parser_offers", HOTEL_URL,
     "2026-11-01T11:55:12.297603+00:00"),
)
EKP_ID = "f229eb5366a2d15b755117959b200d758b65b8d45ba60ac1dad43cc3c37d0b84"


def hotel(sid, origin, url, observed, program=WINGS):
    return record("Скидка 15% на проживание", id=sid, origin=origin, program=program,
                  partner="Золотой Треугольник", title="Золотой Треугольник", source_url=url,
                  conditions="", activation="", observed_at=observed,
                  original={"fields": {"Ручной комментарий": {"value": "Пометка"}}})


class GoldenTriangleNotice(unittest.TestCase):
    def test_notice_is_dated_and_keeps_the_claim_source_and_manual_comment(self):
        for observation in OBSERVATIONS:
            with self.subTest(sid=observation[0]):
                n = hotel(*observation)
                original = copy.deepcopy(n)
                old, _ = record_row(n, "2026-11-30")
                updated, reason = record_row(n, "2026-12-01")
                self.assertIsNone(reason)
                self.assertEqual(updated[12], "Условия требуют подтверждения")
                self.assertIn("1 декабря 2026", updated[10])
                self.assertIn("404", updated[10])
                self.assertIn("Пометка", updated[10])
                self.assertEqual([i for i in range(len(old)) if old[i] != updated[i]], [10, 12])
                self.assertEqual(n, original)

    def test_fresh_observation_and_separate_ekp_offer_have_no_warning(self):
        sid, origin, url, _ = OBSERVATIONS[2]
        ekp = hotel(EKP_ID, "parser_offers", "https://ekp.spb.ru/api/portal/loyalty/partners",
                    "2026-11-30T20:16:25.042603+00:00", program="Единая карта петербуржца")
        verified = hotel(sid, origin, url, "2026-12-02T12:10:00+00:00")
        for n in (ekp, verified):
            with self.subTest(sid=n["id"]):
                row, reason = record_row(n, "2026-12-03")
                self.assertIsNone(reason)
                self.assertEqual(row[10], "Пометка")
                self.assertEqual(row[12], "Срок не указан")
