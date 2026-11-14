"""Local observation store and conservative trend summary for actual provider fares."""

from __future__ import annotations

import os
import hashlib
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


def _database_path() -> str:
    return os.getenv("ENCHANT_FARE_DB", ".enchant/fares.sqlite3")


def _connect() -> sqlite3.Connection:
    path = _database_path()
    if path != ":memory:":
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.execute("""CREATE TABLE IF NOT EXISTS fare_observations (
        origin TEXT NOT NULL, destination TEXT NOT NULL, departure_date TEXT NOT NULL,
        return_date TEXT NOT NULL, currency TEXT NOT NULL, observed_at TEXT NOT NULL,
        lowest_price REAL NOT NULL, offer_count INTEGER NOT NULL, search_key TEXT NOT NULL DEFAULT ''
    )""")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(fare_observations)")}
    if "search_key" not in columns:
        connection.execute("ALTER TABLE fare_observations ADD COLUMN search_key TEXT NOT NULL DEFAULT ''")
    connection.execute("CREATE INDEX IF NOT EXISTS fare_observations_route ON fare_observations(origin,destination,departure_date,return_date,currency,search_key,observed_at)")
    return connection


def record_fares(origin: str, destination: str, departure_date: str, return_date: str | None,
                 offers: list[dict[str, Any]], *, adults: int = 1, children_ages: list[int] | None = None,
                 infant_ages: list[int] | None = None, cabin_class: str = "economy",
                 observed_at: datetime | None = None) -> dict[str, Any]:
    """Persist one timestamped observation per currency from real live offers only."""
    if not offers:
        return {"status": "no_offers_recorded", "observed_currency_groups": 0}
    groups: dict[str, list[float]] = {}
    for offer in offers:
        if offer.get("live_mode") is not True or offer.get("demo_data") is True:
            continue
        currency = offer.get("total_currency")
        try:
            price = float(str(offer.get("total_amount")))
        except (TypeError, ValueError):
            continue
        if isinstance(currency, str) and len(currency) == 3 and 0 <= price < float("inf"):
            groups.setdefault(currency.upper(), []).append(price)
    stamp = (observed_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    dimensions = f"{adults}|{','.join(map(str, children_ages or []))}|{','.join(map(str, infant_ages or []))}|{cabin_class}"
    search_key = hashlib.sha256(dimensions.encode()).hexdigest()
    if not groups:
        return {"status": "no_live_offers_recorded", "observed_currency_groups": 0}
    try:
        with _connect() as connection:
            for currency, prices in groups.items():
                connection.execute(
                    "INSERT INTO fare_observations (origin,destination,departure_date,return_date,currency,observed_at,lowest_price,offer_count,search_key) VALUES (?,?,?,?,?,?,?,?,?)",
                    (origin.upper(), destination.upper(), departure_date, return_date or "", currency,
                     stamp, min(prices), len(prices), search_key),
                )
    except (sqlite3.Error, OSError):
        return {"status": "storage_unavailable", "observed_currency_groups": 0,
                "message": "Live fares were returned, but local fare history could not be saved."}
    return {"status": "recorded", "observed_at": stamp, "observed_currency_groups": len(groups),
            "source": "Duffel live offer response", "recorded_offer_counts": {key: len(value) for key, value in groups.items()}}


def get_fare_forecast(origin: str, destination: str, departure_date: str, currency: str,
                      current_fare: float | None = None, return_date: str | None = None, *, adults: int = 1,
                      children_ages: list[int] | None = None, infant_ages: list[int] | None = None,
                      cabin_class: str = "economy") -> dict[str, Any]:
    """Report a direction only after multiple real observations over several days."""
    origin, destination, currency = origin.strip().upper(), destination.strip().upper(), currency.strip().upper()
    if len(origin) != 3 or not origin.isascii() or not origin.isalpha() or len(destination) != 3 or not destination.isascii() or not destination.isalpha():
        raise ValueError("origin and destination must be three-letter IATA codes")
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        raise ValueError("currency must be a three-letter ISO code")
    if current_fare is not None and (not isinstance(current_fare, (int, float)) or isinstance(current_fare, bool)
                                     or not 0 <= current_fare < float("inf")):
        raise ValueError("current_fare must be a finite non-negative amount")
    try:
        travel_date = date.fromisoformat(departure_date)
    except ValueError:
        raise ValueError("departure_date must use YYYY-MM-DD format") from None
    dimensions = f"{adults}|{','.join(map(str, children_ages or []))}|{','.join(map(str, infant_ages or []))}|{cabin_class}"
    search_key = hashlib.sha256(dimensions.encode()).hexdigest()
    try:
        with _connect() as connection:
            raw = connection.execute(
                "SELECT observed_at, lowest_price, offer_count FROM fare_observations WHERE origin=? AND destination=? AND departure_date=? AND return_date=? AND currency=? AND search_key=? ORDER BY observed_at",
                (origin, destination, departure_date, return_date or "", currency, search_key),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return {"status": "unavailable", "origin": origin, "destination": destination,
                "departure_date": departure_date, "currency": currency, "current_fare": current_fare,
                "forecast_direction": None, "confidence": None,
                "message": "Local fare history storage is unavailable; no trend was generated.",
                "data_sources": [], "limitations": ["No historical fares are invented."]}
    observations = [(datetime.fromisoformat(stamp), float(price), int(count)) for stamp, price, count in raw]
    distinct_days = {stamp.date() for stamp, _, _ in observations}
    span_days = (max(distinct_days) - min(distinct_days)).days if len(distinct_days) >= 2 else 0
    age_hours = max(0, (datetime.now(timezone.utc) - observations[-1][0].astimezone(timezone.utc)).total_seconds() / 3600) if observations else None
    daily_prices: dict[date, list[float]] = {}
    for stamp, price, _ in observations:
        daily_prices.setdefault(stamp.date(), []).append(price)
    response: dict[str, Any] = {
        "status": "insufficient_data", "origin": origin, "destination": destination,
        "departure_date": departure_date, "currency": currency, "current_fare": current_fare,
        "return_date": return_date,
        "forecast_direction": None, "recommended_action": "No booking-timing recommendation; keep comparing provider offers.",
        "confidence": None, "observation_count": len(observations), "observation_days": len(distinct_days),
        "historical_period_days": span_days, "last_updated": observations[-1][0].isoformat() if observations else None,
        "last_observation_age_hours": round(age_hours, 1) if age_hours is not None else None,
        "observed_prices": [
            {"observed_at": day.isoformat(), "lowest_price": min(prices)}
            for day, prices in sorted(daily_prices.items())[-30:]
        ],
        "data_sources": ["ENCHANT timestamped live provider fare observations"] if observations else [],
        "limitations": ["No historical route fares are fabricated.", "No automatic fare alerts are sent; this server has no scheduler or notification channel."],
        "forecast_horizon_days": None,
    }
    if len(distinct_days) < 4 or span_days < 3 or len(observations) < 4 or (age_hours is not None and age_hours > 48):
        response["message"] = "At least four observations spanning three or more days are required before a trend is summarized."
        if age_hours is not None and age_hours > 48:
            response["message"] = "Fare observations are stale; collect a fresh provider observation before summarizing a trend."
        if not observations:
            response["limitations"].append("Search live fares and call monitor_fare over time to build a history.")
        return response

    if travel_date <= date.today():
        response["message"] = "Fare timing forecasts are only available for future departure dates."
        return response

    daily_observations = [(day, min(prices)) for day, prices in sorted(daily_prices.items())]
    points = [(datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc).timestamp() / 86400, price)
              for day, price in daily_observations]
    x_mean = sum(point[0] for point in points) / len(points)
    y_mean = sum(point[1] for point in points) / len(points)
    variance = sum((x - x_mean) ** 2 for x, _ in points)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in points) / variance if variance else 0
    change_pct = slope * 7 / y_mean * 100 if y_mean else 0
    direction = "likely_to_rise" if change_pct >= 5 else "likely_to_fall" if change_pct <= -5 else "relatively_stable"
    confidence = "medium" if len(distinct_days) >= 10 and span_days >= 9 else "low"
    if direction == "likely_to_rise":
        action = "Recent observed fares are rising; consider reviewing the current offer soon. This is not a guarantee."
    elif direction == "likely_to_fall":
        action = "Recent observed fares are falling; continue monitoring if your plans allow. This is not a guarantee."
    else:
        action = "Recent observed fares are relatively stable; compare the current offer and your schedule."
    response.update({
        "status": "trend_available", "forecast_direction": direction, "recommended_action": action,
        "confidence": confidence, "forecast_horizon_days": min(7, max(0, (travel_date - date.today()).days)),
        "observed_change_percent_per_week": round(change_pct, 2),
        "limitations": response["limitations"] + [
            "Direction extrapolates the recent linear trend of ENCHANT observations; it is not a trained price model and cannot capture market-wide demand or inventory changes.",
        ],
    })
    return response
