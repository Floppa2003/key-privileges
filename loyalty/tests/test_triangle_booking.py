"""Public Golden Triangle booking form observed on 3 December 2026 (Moscow)."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from known_rules import CONFIG, collect_known_rules
from normalized import content_hash, validate_offer
from source_diagnostics import ParseError, ReadError
from triangle_booking import ARTICLE, BOOKING, CODE, booking_offer, is_hotel_frame


SOURCE = "ural_triangle_rules"
NOW = "2026-12-02T23:08:00+00:00"
STAY = "Дата заезда 3 декабря 2026. Дата выезда 4 декабря 2026."
APPLIED = "15%\nОтменить\nпромокод"
CONFIG_ENTRY = {"id": SOURCE, "url": ARTICLE}
FRAME = ("https://ru-ibe.tlintegration.ru/booking2/hotel/index.gc.html?"
         "providerId=10811&origin=https%3A%2F%2Fgthotel.ru#/filter")
OLD_ID = "b3c9ad2e643f65823a96ec06ff5b10f6e54b2c07eb39fe77a6960119790c28af"


class TriangleBookingTests(unittest.IsolatedAsyncioTestCase):
    def test_observed_quote_is_public_stable_and_limited_to_the_searched_stay(self):
        row = booking_offer(CONFIG[SOURCE], NOW, APPLIED, STAY)
        validate_offer(row)
        self.assertEqual(row["id"], OLD_ID)
        self.assertEqual(row["source_url"], BOOKING)
        self.assertEqual(row["record_kind"], "program_rules")
        self.assertIn(CODE, row["promo_codes"])
        self.assertIn("15%", row["benefit_text"])
        self.assertIn(STAY, row["conditions_text"])
        self.assertIsNone(row["valid_until"])
        for missing in ("Ввести промокод", "Скидка 18%. Без учёта скидки 11500 рублей"):
            with self.assertRaises(ParseError):
                booking_offer(CONFIG[SOURCE], NOW, missing, STAY)
        with self.assertRaises(ParseError):
            booking_offer(CONFIG[SOURCE], NOW, APPLIED, "")

    def test_a_booking_link_or_mismatched_promo_does_not_certify_an_offer(self):
        original = booking_offer(CONFIG[SOURCE], NOW, APPLIED, STAY)
        for field, changed in (("applied_discount", "Ввести промокод"),
                               ("booking_provider_id", ""), ("validation_method", "")):
            forged = deepcopy(original)
            forged["details"][field] = changed
            forged["content_sha256"] = content_hash(forged)
            with self.assertRaisesRegex(ValueError, "Known rules"):
                validate_offer(forged)

    def test_only_the_hotel_booking_frame_is_eligible(self):
        self.assertTrue(is_hotel_frame(FRAME))
        for changed in (FRAME.replace("10811", "1"), FRAME.replace("gthotel.ru", "example.org"),
                        FRAME.replace("tlintegration.ru", "example.org"),
                        FRAME.replace("10811", "10811&path=%2Fs%2Fcart")):
            self.assertFalse(is_hotel_frame(changed))

    async def test_only_retired_article_uses_booking_form(self):
        client = AsyncMock()
        client.deadline = float("inf")
        report = {"errors": []}
        client.read.side_effect = ReadError("http_404", status=404)
        with patch("triangle_booking.inspect_booking", new=AsyncMock(return_value=(APPLIED, STAY))) as read:
            rows = await collect_known_rules(client, CONFIG_ENTRY, report, NOW, 1)
            read.assert_awaited_once()
        self.assertEqual(rows[0]["id"], OLD_ID)
        self.assertEqual(report["historical_article"]["http_status"], 404)
        self.assertEqual(report["discovered"], 1)
        with patch("triangle_booking.inspect_booking", new=AsyncMock()) as read:
            client.read.side_effect = ReadError("http_403", status=403)
            with self.assertRaises(ReadError):
                await collect_known_rules(client, CONFIG_ENTRY, report, NOW, 1)
            read.assert_not_awaited()

    async def test_failed_booking_quote_reports_the_actual_failing_url(self):
        client = AsyncMock()
        client.deadline = float("inf")
        client.read.side_effect = ReadError("http_404", status=404)
        report = {"errors": []}
        with patch("triangle_booking.inspect_booking", new=AsyncMock(side_effect=TimeoutError)):
            rows = await collect_known_rules(client, CONFIG_ENTRY, report, NOW, 1)
        self.assertEqual(rows, [])
        self.assertEqual(report["historical_article"]["http_status"], 404)
        self.assertEqual(report["errors"][0]["path"], "/booking/")
        self.assertEqual(report["errors"][0]["phase"], "booking_quote")
        self.assertEqual(report["errors"][0]["category"], "timeout")
        self.assertEqual(report["discovered"], 0)

    async def test_article_republished_by_hotel_is_accepted_on_its_own(self):
        client = AsyncMock()
        client.deadline = float("inf")
        client.read.return_value = (Path(__file__).parent / "fixtures/reconciled/ural_triangle_rules.html").read_text()
        with patch("triangle_booking.inspect_booking", new=AsyncMock()) as read:
            rows = await collect_known_rules(client, CONFIG_ENTRY, {"errors": []}, NOW, 1)
            read.assert_not_awaited()
        self.assertEqual(rows[0]["id"], OLD_ID)
        self.assertIn(CODE, rows[0]["promo_codes"])
