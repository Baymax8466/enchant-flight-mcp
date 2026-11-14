"""Deterministic comparison helpers for provider-returned flight offers."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def summarize_offer(offer: dict[str, Any]) -> dict[str, Any]:
    slices = offer.get("slices") or []
    if not isinstance(slices, list):
        slices = []
    carriers: set[str] = set()
    stops = 0
    stops_known = bool(slices)
    journey_seconds = 0
    total_duration_known = bool(slices)
    segments_count = 0
    for item in slices:
        if not isinstance(item, dict):
            total_duration_known = False
            continue
        segments = item.get("segments") or []
        if not isinstance(segments, list) or not segments:
            total_duration_known = False
            stops_known = False
            continue
        segments_count += len(segments)
        stops += max(0, len(segments) - 1)
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            carrier = segment.get("operating_carrier")
            if isinstance(carrier, dict) and isinstance(carrier.get("name"), str):
                carriers.add(carrier["name"])
        first = segments[0] if isinstance(segments[0], dict) else {}
        last = segments[-1] if isinstance(segments[-1], dict) else {}
        departure = _parse_timestamp(first.get("departing_at"))
        arrival = _parse_timestamp(last.get("arriving_at"))
        if departure is None or arrival is None:
            total_duration_known = False
        else:
            journey_seconds += max(0, int((arrival - departure).total_seconds()))

    amount = offer.get("total_amount")
    currency = offer.get("total_currency")
    try:
        parsed_amount = Decimal(str(amount))
        amount_is_valid = parsed_amount.is_finite() and parsed_amount >= 0
    except InvalidOperation:
        amount_is_valid = False
    return {
        "offer_id": offer.get("id"),
        "price": amount if amount_is_valid else None,
        "currency": currency if isinstance(currency, str) else None,
        "airlines": sorted(carriers),
        "stops": stops if stops_known else None,
        "duration_minutes": journey_seconds // 60 if total_duration_known else None,
        "segments": segments_count,
        "live_mode": offer.get("live_mode"),
    }


def compare_offers(offers: list[Any]) -> dict[str, Any]:
    summaries = [summarize_offer(offer) for offer in offers if isinstance(offer, dict)]
    lowest_by_currency: dict[str, dict[str, Any]] = {}
    for summary in summaries:
        currency = summary["currency"]
        if not currency or summary["price"] is None:
            continue
        try:
            price = Decimal(str(summary["price"]))
        except InvalidOperation:
            continue
        current = lowest_by_currency.get(currency)
        if current is None or price < Decimal(str(current["price"])):
            lowest_by_currency[currency] = summary
    timed = [summary for summary in summaries if summary["duration_minutes"] is not None]
    with_stops = [summary for summary in summaries if summary["offer_id"] and summary["stops"] is not None]
    return {
        "offers": summaries,
        "offer_count": len(summaries),
        "lowest_price_by_currency": lowest_by_currency,
        "fastest_offer_id": min(timed, key=lambda item: item["duration_minutes"])["offer_id"] if timed else None,
        "fewest_stops_offer_id": min(with_stops, key=lambda item: item["stops"])["offer_id"] if with_stops else None,
        "duration_note": "Durations are computed from provider segment timestamps and include layovers between the first departure and final arrival of each slice.",
    }
