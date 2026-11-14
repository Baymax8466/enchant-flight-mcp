"""Transparent historical punctuality baselines; never invent a delay estimate."""

from __future__ import annotations

import csv
import math
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

DELAY_THRESHOLD_MINUTES = 15
MINIMUM_SAMPLE = 30
SOURCE = "U.S. DOT BTS Reporting Carrier On-Time Performance"


@dataclass(frozen=True)
class HistoricalFlight:
    flight_date: date
    airline_code: str
    origin: str
    destination: str
    departure_delay: float
    arrival_delay: float
    scheduled_hour: int | None = None


def _minutes(value: object) -> float | None:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def parse_bts_rows(rows: Iterable[dict[str, Any]]) -> list[HistoricalFlight]:
    """Read the relevant columns from BTS CSV exports (other columns are ignored)."""
    records: list[HistoricalFlight] = []
    for row in rows:
        try:
            flight_date = date.fromisoformat(str(row.get("FlightDate", ""))[:10])
            airline = str(row.get("Reporting_Airline", "")).strip().upper()
            origin = str(row.get("Origin", "")).strip().upper()
            destination = str(row.get("Dest", "")).strip().upper()
            departure = _minutes(row.get("DepDelayMinutes"))
            arrival = _minutes(row.get("ArrDelayMinutes"))
            raw_hour = str(row.get("CRSDepTime", "")).strip()
            hour = int(raw_hour.zfill(4)[:2]) if raw_hour else None
            if hour is not None and not 0 <= hour <= 23:
                hour = None
        except (ValueError, TypeError):
            continue
        if not (airline and len(origin) == 3 and len(destination) == 3
                and departure is not None and arrival is not None):
            continue
        records.append(HistoricalFlight(flight_date, airline, origin, destination, departure, arrival, hour))
    return records


@lru_cache(maxsize=4)
def _load_csv(path: str, modified_ns: int, file_size: int) -> tuple[HistoricalFlight, ...]:
    del modified_ns, file_size  # included in cache key to invalidate on updates
    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        return tuple(parse_bts_rows(csv.DictReader(handle)))


def load_history(path: str | None = None) -> list[HistoricalFlight]:
    source_path = path or os.getenv("ON_TIME_PERFORMANCE_CSV", "").strip()
    if not source_path:
        return []
    file_path = Path(source_path).expanduser()
    try:
        stat = file_path.stat()
        return list(_load_csv(str(file_path.resolve()), stat.st_mtime_ns, stat.st_size))
    except (OSError, csv.Error):
        return []


def _keys(record: HistoricalFlight) -> tuple[str, str]:
    return record.origin, record.destination


def _metrics(records: list[HistoricalFlight]) -> dict[str, Any]:
    if not records:
        return {"sample_size": 0, "on_time_rate": None, "mean_departure_delay_minutes": None,
                "mean_arrival_delay_minutes": None, "delayed_flight_threshold_minutes": DELAY_THRESHOLD_MINUTES}
    delayed = sum(item.departure_delay >= DELAY_THRESHOLD_MINUTES for item in records)
    return {
        "sample_size": len(records),
        "on_time_rate": round(1 - delayed / len(records), 4),
        "mean_departure_delay_minutes": round(sum(item.departure_delay for item in records) / len(records), 1),
        "mean_arrival_delay_minutes": round(sum(item.arrival_delay for item in records) / len(records), 1),
        "delayed_flight_threshold_minutes": DELAY_THRESHOLD_MINUTES,
        "data_through": max(item.flight_date for item in records).isoformat(),
    }


def _freshness(records: list[HistoricalFlight]) -> tuple[str | None, int | None]:
    if not records:
        return None, None
    latest = max(item.flight_date for item in records)
    return latest.isoformat(), max(0, (date.today() - latest).days)


def airline_performance(airline_code: str, records: list[HistoricalFlight] | None = None) -> dict[str, Any]:
    data = records if records is not None else load_history()
    code = airline_code.strip().upper()
    matching = [item for item in data if item.airline_code == code]
    latest, age_days = _freshness(matching)
    if len(matching) < MINIMUM_SAMPLE:
        return {"status": "insufficient_data", "airline_iata_code": code, "sample_size": len(matching),
                "minimum_sample_size": MINIMUM_SAMPLE, "data_source": SOURCE, "data_through": latest,
                "data_age_days": age_days, "message": "Not enough historical flights to report a punctuality rate."}
    return {"status": "ok", "airline_iata_code": code, **_metrics(matching), "data_source": SOURCE,
            "data_age_days": age_days}


def route_punctuality(origin: str, destination: str, records: list[HistoricalFlight] | None = None) -> dict[str, Any]:
    data = records if records is not None else load_history()
    route = (origin.strip().upper(), destination.strip().upper())
    matching = [item for item in data if _keys(item) == route]
    latest, age_days = _freshness(matching)
    if len(matching) < MINIMUM_SAMPLE:
        return {"status": "insufficient_data", "origin": route[0], "destination": route[1],
                "sample_size": len(matching), "minimum_sample_size": MINIMUM_SAMPLE, "data_source": SOURCE,
                "data_through": latest, "data_age_days": age_days,
                "message": "Not enough historical flights on this route to report punctuality."}
    return {"status": "ok", "origin": route[0], "destination": route[1], **_metrics(matching),
            "data_source": SOURCE, "data_age_days": age_days}


def predict_delay(
    *, flight_number: str, airline_code: str, origin: str, destination: str,
    scheduled_departure: str, scheduled_arrival: str | None = None,
    records: list[HistoricalFlight] | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    result: dict[str, Any] = {
        "status": "unavailable", "flight_number": flight_number.strip().upper(),
        "airline_iata_code": airline_code.strip().upper(), "origin": origin.strip().upper(),
        "destination": destination.strip().upper(), "predicted_departure_delay_minutes": None,
        "predicted_arrival_delay_minutes": None, "delay_probability": None, "risk_level": None,
        "confidence": "unavailable", "prediction_timestamp": now.isoformat(),
        "risk_level_thresholds": {"low": "delay probability < 25%", "medium": "25% to <50%", "high": "50% or more"},
        "data_sources": [], "data_freshness": None, "sample_size": 0,
        "contributing_factors": [],
        "limitations": ["This is a historical baseline, not an airline or operational guarantee."],
        "model": "historical-group-mean-v1 (no machine-learning model)",
    }
    try:
        departure = datetime.fromisoformat(scheduled_departure.replace("Z", "+00:00"))
        target_date = departure.date()
    except (AttributeError, ValueError):
        result["message"] = "scheduled_departure must be an ISO-8601 timestamp."
        return result
    if departure.tzinfo is None:
        departure = departure.replace(tzinfo=timezone.utc)
    if departure.astimezone(timezone.utc) <= now:
        result["message"] = "Delay estimates are only generated for future scheduled flights."
        return result

    data = records if records is not None else load_history()
    if not data:
        result["message"] = "No historical on-time performance dataset is configured."
        result["limitations"].append("Set ON_TIME_PERFORMANCE_CSV to a BTS on-time CSV export to enable baseline predictions.")
        return result
    code = airline_code.strip().upper()
    route = (origin.strip().upper(), destination.strip().upper())
    # Only records already observed at prediction time are eligible. A future-dated
    # row in an imported file can never become a predictor feature for today's query.
    history_cutoff = min(target_date, now.date())
    past = [item for item in data if item.flight_date < history_cutoff]
    latest, age_days = _freshness(past)
    if not past or age_days is None:
        result["message"] = "Historical records are missing or too stale for a current estimate."
        result["data_sources"] = [SOURCE]
        return result

    candidates = [item for item in past if _keys(item) == route and item.airline_code == code]
    scope = "route_and_airline"
    if len(candidates) < MINIMUM_SAMPLE:
        candidates = [item for item in past if _keys(item) == route]
        scope = "route"
    if len(candidates) < MINIMUM_SAMPLE:
        candidates = [item for item in past if item.airline_code == code]
        scope = "airline"
    latest, age_days = _freshness(candidates)
    result["data_freshness"] = {"latest_record_date": latest, "age_days": age_days}
    if age_days is None or age_days > 550:
        result["message"] = "Relevant historical records are too stale for a current estimate."
        result["data_sources"] = [SOURCE]
        return result
    if len(candidates) < MINIMUM_SAMPLE:
        result["status"] = "insufficient_data"
        result["message"] = f"Only {len(candidates)} relevant historical records are available; at least {MINIMUM_SAMPLE} are required."
        result["sample_size"] = len(candidates)
        result["data_sources"] = [SOURCE]
        return result

    delays = [item.departure_delay for item in candidates]
    arrivals = [item.arrival_delay for item in candidates]
    probability = sum(value >= DELAY_THRESHOLD_MINUTES for value in delays) / len(delays)
    mean_departure = max(0, round(sum(delays) / len(delays)))
    mean_arrival = max(0, round(sum(arrivals) / len(arrivals)))
    result.update({
        "status": "ok", "predicted_departure_delay_minutes": mean_departure,
        "predicted_arrival_delay_minutes": mean_arrival,
        "delay_probability": round(probability, 4),
        "risk_level": "low" if probability < 0.25 else "medium" if probability < 0.5 else "high",
        "confidence": "high" if len(candidates) >= 300 else "medium" if len(candidates) >= 100 else "low",
        "sample_size": len(candidates), "historical_match_scope": scope, "data_sources": [SOURCE],
        "contributing_factors": [
            {"factor": "historical punctuality", "scope": scope, "sample_size": len(candidates),
             "mean_departure_delay_minutes": round(sum(delays) / len(delays), 1),
             "delay_probability_threshold_minutes": DELAY_THRESHOLD_MINUTES,
             "delay_probability": round(probability, 4)},
        ],
        "limitations": [
            "Historical U.S. BTS observations do not cover most international airlines or routes.",
            "No weather, live airport congestion, aircraft rotation, or disruption data is included in this baseline.",
            "Confidence describes sample size only; it is not a measured probability-calibration score.",
            "Arrival delay is historical block arrival delay; it does not predict missed connections.",
        ],
    })
    return result


def _prediction_for_record(record: HistoricalFlight, history: list[HistoricalFlight]) -> dict[str, Any] | None:
    departure = datetime.combine(record.flight_date, datetime.min.time()).replace(hour=record.scheduled_hour or 0, tzinfo=timezone.utc)
    target = departure.date()
    past = [item for item in history if item.flight_date < target]
    exact = [item for item in past if item.airline_code == record.airline_code and _keys(item) == _keys(record)]
    if len(exact) < MINIMUM_SAMPLE:
        exact = [item for item in past if _keys(item) == _keys(record)]
    if len(exact) < MINIMUM_SAMPLE:
        return None
    metrics = _metrics(exact)
    p = sum(item.departure_delay >= DELAY_THRESHOLD_MINUTES for item in exact) / len(exact)
    return {"departure": metrics["mean_departure_delay_minutes"], "arrival": metrics["mean_arrival_delay_minutes"], "probability": p}


def evaluate_chronologically(records: list[HistoricalFlight] | None = None) -> dict[str, Any]:
    """Backtest the baseline using only records strictly before each test flight."""
    data = sorted(records if records is not None else load_history(), key=lambda item: item.flight_date)
    if len(data) < MINIMUM_SAMPLE * 2:
        return {"status": "insufficient_data", "sample_size": len(data), "message": "At least 60 observations are required for a chronological backtest."}
    cutoff = max(1, int(len(data) * 0.8))
    train_cut_date = data[cutoff].flight_date
    train = [item for item in data if item.flight_date < train_cut_date]
    test = [item for item in data if item.flight_date >= train_cut_date]
    predictions: list[tuple[HistoricalFlight, dict[str, Any]]] = []
    history = list(train)
    for record in test:
        prediction = _prediction_for_record(record, history)
        if prediction is not None:
            predictions.append((record, prediction))
        history.append(record)
    if not predictions:
        return {"status": "insufficient_data", "sample_size": len(data), "train_size": len(train),
                "test_size": len(test), "message": "No test flight had enough earlier route history to score."}
    dep_mae = sum(abs(pred["departure"] - rec.departure_delay) for rec, pred in predictions) / len(predictions)
    arr_mae = sum(abs(pred["arrival"] - rec.arrival_delay) for rec, pred in predictions) / len(predictions)
    actual = [rec.departure_delay >= DELAY_THRESHOLD_MINUTES for rec, _ in predictions]
    predicted = [pred["probability"] >= 0.5 for _, pred in predictions]
    tp = sum(a and p for a, p in zip(actual, predicted))
    fp = sum((not a) and p for a, p in zip(actual, predicted))
    fn = sum(a and (not p) for a, p in zip(actual, predicted))
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    brier = sum((pred["probability"] - int(rec.departure_delay >= DELAY_THRESHOLD_MINUTES)) ** 2 for rec, pred in predictions) / len(predictions)
    bins: list[list[tuple[float, bool]]] = [[] for _ in range(10)]
    for rec, prediction in predictions:
        bin_index = min(9, int(prediction["probability"] * 10))
        bins[bin_index].append((prediction["probability"], rec.departure_delay >= DELAY_THRESHOLD_MINUTES))
    ece = sum(
        len(bucket) / len(predictions) * abs(
            sum(probability for probability, _ in bucket) / len(bucket)
            - sum(actual_delay for _, actual_delay in bucket) / len(bucket)
        )
        for bucket in bins if bucket
    )

    def group_score(grouped: dict[str, list[tuple[HistoricalFlight, dict[str, Any]]]]) -> list[dict[str, Any]]:
        reports = []
        for name, values in sorted(grouped.items(), key=lambda item: (-len(item[1]), item[0]))[:20]:
            reports.append({
                "group": name, "sample_size": len(values),
                "departure_delay_mae_minutes": round(sum(abs(pred["departure"] - rec.departure_delay) for rec, pred in values) / len(values), 2),
                "delay_probability_brier_score": round(sum((pred["probability"] - int(rec.departure_delay >= DELAY_THRESHOLD_MINUTES)) ** 2 for rec, pred in values) / len(values), 4),
            })
        return reports

    by_airline: dict[str, list[tuple[HistoricalFlight, dict[str, Any]]]] = {}
    by_route: dict[str, list[tuple[HistoricalFlight, dict[str, Any]]]] = {}
    by_hour: dict[str, list[tuple[HistoricalFlight, dict[str, Any]]]] = {}
    for rec, prediction in predictions:
        by_airline.setdefault(rec.airline_code, []).append((rec, prediction))
        by_route.setdefault(f"{rec.origin}-{rec.destination}", []).append((rec, prediction))
        by_hour.setdefault(f"{(rec.scheduled_hour or 0) // 6 * 6:02d}:00-{((rec.scheduled_hour or 0) // 6 * 6 + 6) % 24:02d}:00", []).append((rec, prediction))
    return {
        "status": "ok", "model": "historical-group-mean-v1", "delay_threshold_minutes": DELAY_THRESHOLD_MINUTES,
        "split": "chronological 80/20; features use only flights dated before each prediction date",
        "train_size": len(train), "test_size": len(test), "scored_test_size": len(predictions),
        "test_start_date": min(rec.flight_date for rec, _ in predictions).isoformat(),
        "test_end_date": max(rec.flight_date for rec, _ in predictions).isoformat(),
        "departure_delay_mae_minutes": round(dep_mae, 2), "arrival_delay_mae_minutes": round(arr_mae, 2),
        "delay_classifier_precision": round(precision, 4) if precision is not None else None,
        "delay_classifier_recall": round(recall, 4) if recall is not None else None,
        "delay_probability_brier_score": round(brier, 4),
        "delay_probability_expected_calibration_error_10_bins": round(ece, 4),
        "performance_by_airline": group_score(by_airline),
        "performance_by_route": group_score(by_route),
        "performance_by_departure_time_6h_bucket": group_score(by_hour),
        "data_source": SOURCE,
    }
