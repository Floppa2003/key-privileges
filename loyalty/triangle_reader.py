"""Present agreeing Wings observations with their actual verification dates."""
from datetime import date, datetime, timedelta, timezone
import re

from triangle_booking import APPLIED, ARTICLE, BOOKING, CODE, STAY

AIRLINE = "6bff31dd537ca7cb43646355209ee70864357e906bfe8ab9e23dbb596df3b2ac"
HOTEL = "b3c9ad2e643f65823a96ec06ff5b10f6e54b2c07eb39fe77a6960119790c28af"
MANUAL = "91b5ffa1eedda8953ca2c3d6d7ac77d8cd8ba1de256e379e39d0a7cb8188a460"
AIRLINE_URL = "https://www.uralairlines.ru/partners/#partner_3154"
PROGRAM = "Уральские авиалинии — «Крылья»"
MOSCOW = timezone(timedelta(hours=3))


def verification_date(record, as_of):
    raw = record["raw"]
    period = record.get("validity", {})
    from_date = period.get("from") or raw.get("valid_from")
    until = period.get("until") or raw.get("valid_until")
    if (period.get("status") in ("expired", "not_started", "source_date_conflict")
            or (from_date and from_date > as_of.isoformat()) or (until and until < as_of.isoformat())):
        return None
    try:
        observation = datetime.fromisoformat(raw["observed_at"])
    except (KeyError, TypeError, ValueError):
        return None
    # Normalization's as-of day is UTC. Both public verification dates are
    # displayed in Moscow time, including when a later refresh is unavailable.
    if not observation.tzinfo or observation.astimezone(timezone.utc).date() > as_of:
        return None
    return observation.astimezone(MOSCOW).strftime("%d.%m.%Y")


def reconcile_triangle(rows, records, removed, as_of):
    relevant = {AIRLINE, HOTEL, MANUAL}
    visible = {row[13]: row for row in rows if row[13] in relevant}
    if not {AIRLINE, HOTEL}.issubset(visible):
        return rows
    observations = {n["id"]: n for n in records if n["id"] in relevant}
    air, hotel = observations[AIRLINE]["raw"], observations[HOTEL]["raw"]
    if (air["origin"] != "parser_offers" or hotel["origin"] != "parser_offers"
            or air["source_url"] != AIRLINE_URL or hotel["source_url"] != BOOKING
            or air["program"] != PROGRAM or hotel["program"] != PROGRAM):
        return rows
    day = date.fromisoformat(as_of)
    air_date, hotel_date = verification_date(observations[AIRLINE], day), verification_date(observations[HOTEL], day)
    details = hotel.get("details", {})
    applied = APPLIED.fullmatch(details.get("applied_discount", ""))
    stay = details.get("stay", "")
    if (not air_date or not hotel_date or not applied or not STAY.fullmatch(stay)
            or details.get("validation_method") != "live_merchant_booking_quote"
            or details.get("booking_provider_id") != "10811"
            or details.get("published_code_source") != ARTICLE
            or not all(visible[id_][3] == "Код: " + CODE for id_ in (AIRLINE, HOTEL))):
        return rows
    rate = applied[1]
    terms = " ".join(air["conditions"].lower().split())
    # A changed rate, code, condition or recorded end may no longer support the old common offer.
    if (set(re.findall(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*%", terms)) != {rate}
            or re.search(r"(?:акция|предложение)\s+(?:заверш[её]н[ао]?|закрыт[ао]?|(?:больше|уже)\s+не действует)\b", terms)):
        return rows
    # Each displayed restriction must still be present on the airline's published card.
    clauses = (
        f"единую скидку {rate}% для всех держателей карт (синего, серебряного и золотого уровня)",
        "от стандартного тарифа и сезонной акции с соответствующей политикой аннуляции",
        "бронирование номера по телефону или через сайт отеля с промокодом " + CODE.lower(),
        "предъявить карту/виртуальную карту из мобильного приложения на стойке ресепшн при заезде",
        "не суммируется с невозвратным тарифом и другими скидками",
    )
    if (any(clause not in terms for clause in clauses)
            or not all(f"«{tier}» {rate}%" in terms for tier in ("синяя", "серебряная", "золотая"))):
        return rows

    canonical = visible[AIRLINE]
    canonical[2] = f"Скидка {rate}% на проживание для синего, серебряного и золотого уровней «Крыльев»."
    canonical[4] = (f"Бронировать напрямую у отеля на сайте или по телефону с промокодом {CODE}. "
                    "При заезде предъявить карту участника или виртуальную карту в приложении.")
    canonical[5] = ("По условиям авиакомпании скидка распространяется на стандартный тариф и сезонную акцию с их условиями отмены. "
                    "Невозвратный тариф исключён. С другими скидками не суммируется.")
    notes = [canonical[10], visible[HOTEL][10],
             f"Условия авиакомпании проверены {air_date}. Промокод принят формой отеля {hotel_date}. "
             f"{stay} Для других дат ставку можно проверить при выборе номера. {BOOKING}"]
    canonical[12] = f"Последняя успешная проверка промокода {hotel_date}"
    suppressed = {HOTEL}
    manual = observations.get(MANUAL, {}).get("raw")
    if (MANUAL in visible and manual["origin"] == "loyalty_partner_benefits"
            and manual["source_url"] == ARTICLE and manual["program"] == PROGRAM
            and visible[MANUAL][3] in ("", "Код: " + CODE)
            and manual.get("observed_at") and manual["observed_at"][:10] < min(air["observed_at"], hotel["observed_at"])[:10]
            and re.fullmatch(rf"(?:Скидка )?{re.escape(rate)}% на проживание", manual["benefit"], re.I)):
        # Preserve the user's original comments, excluding our generated 1 December 404 notice.
        fields = manual.get("original", {}).get("fields", {})
        for key in ("Комментарий", "Ручной комментарий"):
            comment = fields.get(key, {}).get("value")
            if comment:
                notes.append(f"Ручная запись от {manual['observed_at'][:10]}. {comment}")
        suppressed.add(MANUAL)
    canonical[10] = "\n".join(dict.fromkeys(note for note in notes if note))
    for sid in sorted(suppressed):
        removed.append(dict(id=sid, reason="та же скидка отеля по промокоду «Крыльев»", same_as=AIRLINE))
    return [row for row in rows if row[13] not in suppressed]
