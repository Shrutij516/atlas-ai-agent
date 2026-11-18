from __future__ import annotations

from datetime import date, datetime

from db import list_itinerary_items

MAX_TRIP_NIGHTS = 21


def _parse_iso_date(value: str) -> date:
    return datetime.strptime(value, "%Y-%m-%d").date()


def _normalize_city(city: str) -> str:
    """Comparison key for city names: casefolded, whitespace-collapsed, and with
    any country/state qualifier after the first comma dropped, so
    "Lisbon, Portugal" and "lisbon" compare equal.

    Trade-off: distinct same-name cities ("Paris, FR" vs "Paris, TX") also
    compare equal; for an overlap *warning* a false positive is the safer error.
    """
    head = city.split(",", 1)[0]
    return " ".join(head.split()).casefold()


def assess_itinerary_risk(city: str, start_date: str, end_date: str, *, user_id: int) -> dict:
    """Deterministic, rule-based risk assessment for a proposed itinerary item.

    No LLM call — dates must already be normalized to ISO YYYY-MM-DD (see
    tools._normalize_date) before reaching this function. The overlap rule
    only looks at `user_id`'s own trips, so its reasons never reveal another
    user's itinerary.
    """
    try:
        start = _parse_iso_date(start_date)
    except ValueError:
        return {
            "level": "high",
            "reasons": [f'start_date "{start_date}" is not a valid ISO date.'],
        }
    try:
        end = _parse_iso_date(end_date)
    except ValueError:
        return {
            "level": "high",
            "reasons": [f'end_date "{end_date}" is not a valid ISO date.'],
        }

    reasons: list[str] = []
    severities: list[str] = []
    today = date.today()

    if start < today:
        reasons.append(f"Start date {start_date} is in the past.")
        severities.append("high")

    if end < start:
        reasons.append(f"End date {end_date} is before start date {start_date}.")
        severities.append("high")

    nights = (end - start).days
    if nights > MAX_TRIP_NIGHTS:
        reasons.append(
            f"Trip is {nights} nights, longer than the {MAX_TRIP_NIGHTS}-night threshold."
        )
        severities.append("medium")

    city_key = _normalize_city(city)
    for item in list_itinerary_items(user_id=user_id):
        if _normalize_city(item["city"]) != city_key:
            continue
        try:
            existing_start = _parse_iso_date(item["start_date"])
            existing_end = _parse_iso_date(item["end_date"])
        except ValueError:
            continue
        # Strict inequality: end_date is a checkout day, so a trip starting
        # the day another ends is a normal back-to-back stay, not a clash.
        if start < existing_end and existing_start < end:
            reasons.append(
                f"Overlaps an existing {item['city']} trip from "
                f"{item['start_date']} to {item['end_date']} (id {item['id']})."
            )
            severities.append("medium")

    if "high" in severities:
        level = "high"
    elif "medium" in severities:
        level = "medium"
    else:
        level = "low"

    return {"level": level, "reasons": reasons}
