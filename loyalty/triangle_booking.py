"""Verify the public Wings code in the Golden Triangle hotel's own booking form."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, urlsplit

from normalized import make_offer
from read_budget import within_source_budget
from source_diagnostics import ParseError, ReadError, error_record

BOOKING = "https://gthotel.ru/booking/"
ARTICLE = "https://gthotel.ru/offers/uralskie-avialinii/"
CODE = "URALAIRLINES"  # Published by the hotel in the original Wings offer.
# The hotel embeds TravelLine provider 10811 on its own /booking/ page.
WIDGET_HOSTS = {"ru-ibe.tlintegration.ru", "ibe.tlintegration.ru", "ibe.tlintegration.com"}
APPLIED = re.compile(r"^\s*(\d{1,2}(?:[.,]\d+)?)\s*%\s*Отменить\s+промокод\s*$", re.I)
STAY = re.compile(r"Дата заезда\s+\d{1,2}\s+[а-яё]+\s+\d{4}\.\s*Дата выезда\s+\d{1,2}\s+[а-яё]+\s+\d{4}\.", re.I)


def is_hotel_frame(url):
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    return (parts.scheme == "https" and parts.hostname in WIDGET_HOSTS
            and parts.path == "/booking2/hotel/index.gc.html"
            and query.get("providerId") == ["10811"] and query.get("origin") == ["https://gthotel.ru"]
            and not query.get("path") and parts.fragment.split("?", 1)[0] in ("", "/filter", "/search"))


async def hotel_frame(page):
    async with asyncio.timeout(55):
        while True:
            matches = [frame for frame in page.frames if is_hotel_frame(frame.url)
                       and frame.parent_frame == page.main_frame]
            if matches:
                if len(matches) != 1:
                    raise ParseError("triangle_booking_ambiguous_frame")
                return matches[0]
            await asyncio.sleep(0.3)


async def inspect_booking(client):
    await client.read(BOOKING, render=True)
    page = client.page
    if page.url != BOOKING:
        raise ParseError("triangle_booking_page_changed")
    cookie = page.get_by_role("button", name=re.compile(r"^Принять все$", re.I))
    if await cookie.is_visible():
        await cookie.click(timeout=4000)
    frame = await hotel_frame(page)
    # The label is visible; the underlying checkbox is deliberately transparent.
    await frame.get_by_text("У меня есть промокод", exact=True).click(timeout=45000)
    field = frame.get_by_role("textbox")
    await field.fill(CODE, timeout=7000)
    if await field.input_value() != CODE:
        raise ParseError("triangle_booking_code_mismatch")
    await frame.get_by_role("button", name=re.compile(r"^Найти$", re.I)).click(timeout=16000)
    applied = frame.get_by_role("button", name=APPLIED)
    await applied.wait_for(state="visible", timeout=40000)
    dates = frame.get_by_role("button", name=STAY)
    room = frame.get_by_role("button", name=re.compile(r"^Выбрать$", re.I)).first
    await room.wait_for(state="visible", timeout=15000)
    if page.url != BOOKING or not is_hotel_frame(frame.url) or urlsplit(frame.url).fragment.split("?", 1)[0] != "/search":
        raise ParseError("triangle_booking_page_changed")
    # Never select a room, create a reservation, or open a customer account.
    return await applied.inner_text(), await dates.get_attribute("aria-label") or await dates.inner_text()


def booking_offer(cfg, now, applied, dates):
    match = APPLIED.fullmatch(" ".join(applied.split()))
    stay = " ".join(dates.split())
    if not match or float(match[1].replace(",", ".")) <= 0 or not STAY.fullmatch(stay):
        raise ParseError("triangle_booking_missing_current_rate")
    rate = match[1]
    return make_offer(
        "ural_triangle_rules", "rules:page", cfg["program"], cfg["partner"],
        f"Скидка {rate}% по промокоду {CODE} при прямом бронировании в отеле.",
        BOOKING, now, record_kind="program_rules", title="Золотой Треугольник — тариф по промокоду «Крыльев»",
        redemption=f"На странице бронирования отеля выбрать даты и ввести промокод {CODE}.",
        conditions=f"Форма отеля подтвердила тариф по промокоду для запроса на выбранные даты. {stay} "
                   "Срок действия промокода и применение к другим датам требуют проверки при бронировании.",
        locator="Форма бронирования отеля → Поиск → применённый промокод и доступные номера",
        details={"evidence_role": "supplementary_rules_not_incremental_discount",
                 "validation_method": "live_merchant_booking_quote", "supplements_source_ids": ["ural"],
                 "published_code_source": ARTICLE,
                 "applied_discount": " ".join(applied.split()), "stay": stay, "booking_provider_id": "10811"},
    )


def verified_booking_rule(row):
    details = row["details"]
    applied = str(details.get("applied_discount", ""))
    match = APPLIED.fullmatch(applied)
    return (row["native_id"] == "rules:page" and row["source_url"] == BOOKING
            and row["record_kind"] == "program_rules" and details.get("booking_provider_id") == "10811"
            and details.get("validation_method") == "live_merchant_booking_quote"
            and details.get("published_code_source") == ARTICLE and details.get("supplements_source_ids") == ["ural"]
            and match is not None and STAY.fullmatch(str(details.get("stay", ""))) is not None
            and row["promo_codes"] == [CODE]
            and row["benefit_text"] == f"Скидка {match[1]}% по промокоду {CODE} при прямом бронировании в отеле.")


async def collect_triangle(client, cfg, settings, report, now, parse_article):
    if cfg["url"] != ARTICLE or settings["url"] != ARTICLE:
        raise ParseError("triangle_article_identity")
    try:
        article = await within_source_budget(client, lambda: client.read(ARTICLE))
    except ReadError as exc:
        if exc.diagnostic.get("http_status") not in (404, 410):
            raise
        report["historical_article"] = error_record(exc, "previous_terms", ARTICLE)
    else:
        row, = parse_article(cfg["id"], article, ARTICLE, now)
        report["coverage"] = "reviewed_hotel_wings_rules"
        return row

    try:
        applied, dates = await within_source_budget(client, lambda: inspect_booking(client))
        result = booking_offer(settings, now, applied, dates)
    except Exception as exc:
        report["coverage"] = "hotel_booking_promo_unverified"
        report["errors"].append(error_record(exc, "booking_quote", BOOKING))
        return None
    report["coverage"] = "live_public_hotel_booking_promo_for_observed_stay"
    return result
