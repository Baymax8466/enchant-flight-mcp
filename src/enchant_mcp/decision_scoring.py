"""Explainable, relative flight ranking over provider-returned offer summaries."""

from __future__ import annotations

import math
from typing import Any


PREFERENCES: dict[str, dict[str, float]] = {
    "best_value": {"price": .40, "duration": .30, "stops": .15, "baggage": .10, "flexibility": .05},
    "cheapest": {"price": .85, "duration": .10, "stops": .05},
    "fastest": {"duration": .80, "stops": .15, "price": .05},
    "most_reliable": {"delay_risk": .60, "stops": .25, "duration": .15},
    "best_baggage": {"baggage": .60, "price": .25, "duration": .10, "flexibility": .05},
    "safest_connection": {"stops": .70, "duration": .20, "price": .10},
}

_LIMITATIONS = [
    "Scores rank only the offers in this search and are not probabilities or guarantees.",
    "Price comparisons are normalized separately by currency; no currency conversion is performed.",
    "Missing offer data is omitted and the remaining configured weights are renormalized.",
    "Fewer stops is only a connection-count proxy; minimum connection times and airport-specific risk are not assessed.",
]


def _summary(offer: dict[str, Any]) -> dict[str, Any]:
    if "duration_minutes" in offer or "stops" in offer:
        return offer
    slices = offer.get("slices")
    slices = slices if isinstance(slices, list) else []
    all_segments = [item.get("segments", []) for item in slices if isinstance(item, dict)]
    duration_total = 0.0
    duration_known = bool(slices) and len(all_segments) == len(slices)
    stops_total = 0
    stops_known = bool(slices) and len(all_segments) == len(slices)
    for segment_list in all_segments:
        if not isinstance(segment_list, list) or not segment_list:
            duration_known = False
            stops_known = False
            continue
        stops_total += max(0, len(segment_list) - 1)
        try:
            from datetime import datetime
            first, last = segment_list[0], segment_list[-1]
            start = datetime.fromisoformat(str(first["departing_at"]).replace("Z", "+00:00"))
            end = datetime.fromisoformat(str(last["arriving_at"]).replace("Z", "+00:00"))
            duration_total += max(0, (end - start).total_seconds() / 60)
        except (KeyError, TypeError, ValueError):
            duration_known = False
    duration: float | None = duration_total if duration_known else None
    passengers = offer.get("passengers") or []
    bags: list[dict[str, Any]] = []
    flexible_values: list[bool] = []
    for passenger in passengers:
        if not isinstance(passenger, dict):
            continue
        baggage = passenger.get("baggages") or []
        if isinstance(baggage, list):
            bags.extend(item for item in baggage if isinstance(item, dict) and item.get("type") == "checked")
    conditions = offer.get("conditions") or {}
    if isinstance(conditions, dict):
        for key in ("change_before_departure", "refund_before_departure"):
            item = conditions.get(key)
            if isinstance(item, dict) and isinstance(item.get("allowed"), bool):
                flexible_values.append(item["allowed"])
    price: float | None = None
    try:
        parsed = float(str(offer.get("total_amount")))
        price = parsed if parsed >= 0 and parsed < float("inf") else None
    except (TypeError, ValueError):
        pass
    baggage_count = sum(max(0, int(item.get("quantity", 0))) for item in bags if str(item.get("quantity", "0")).isdigit())
    return {
        "offer_id": offer.get("offer_id") or offer.get("id"), "price": price,
        "currency": offer.get("currency", offer.get("total_currency")),
        "duration_minutes": duration, "stops": stops_total if stops_known else None,
        "baggage_count": baggage_count if bags else None,
        "flexibility": sum(flexible_values) / len(flexible_values) if flexible_values else None,
        "delay_probability": offer.get("delay_probability"),
    }


def _valid_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if result == result and abs(result) != float("inf") else None


def rank_flights(
    offers: list[dict[str, Any]], preference: str = "best_value",
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Score candidates relative to comparable offers, omitting missing dimensions."""
    if preference not in PREFERENCES:
        raise ValueError(f"preference must be one of: {', '.join(PREFERENCES)}")
    selected = dict(weights if weights is not None else PREFERENCES[preference])
    if not selected or any(key not in {"price", "duration", "stops", "baggage", "flexibility", "delay_risk"} for key in selected):
        raise ValueError("weights must use supported scoring dimensions")
    if any(not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 for value in selected.values()) or sum(selected.values()) <= 0:
        raise ValueError("weights must be non-negative numbers with a positive total")

    rows = [_summary(offer) for offer in offers]
    metric_map = {
        "price": "price", "duration": "duration_minutes", "stops": "stops",
        "baggage": "baggage_count", "flexibility": "flexibility", "delay_risk": "delay_probability",
    }
    values: dict[str, list[float | None]] = {name: [] for name in selected}
    for name, metric in metric_map.items():
        if name not in values:
            continue
        metric_values: list[float | None] = []
        for row in rows:
            value = _valid_number(row.get(metric))
            if name == "delay_risk" and value is not None and not 0 <= value <= 1:
                value = None
            metric_values.append(value)
        values[name] = metric_values

    group_keys = [str(row.get("currency") or "unknown") if "price" in selected else "all" for row in rows]
    factor_scores: dict[str, list[float | None]] = {name: [None] * len(rows) for name in selected}
    for factor, factor_values in values.items():
        groups: dict[str, list[int]] = {}
        for idx, key in enumerate(group_keys):
            if factor_values[idx] is not None:
                groups.setdefault(key if factor == "price" else "all", []).append(idx)
        for indexes in groups.values():
            observed: list[float] = []
            for idx in indexes:
                candidate = factor_values[idx]
                if isinstance(candidate, float):
                    observed.append(candidate)
            if not observed:
                continue
            low, high = min(observed), max(observed)
            for idx in indexes:
                candidate = factor_values[idx]
                if not isinstance(candidate, float):
                    continue
                if high == low:
                    normalized_score = 100.0
                else:
                    normalized_score = 100 * ((high - candidate) / (high - low))
                factor_scores[factor][idx] = max(0.0, min(100.0, normalized_score))

    ranked: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        available: dict[str, float] = {}
        for name, scores in factor_scores.items():
            candidate = scores[idx]
            if isinstance(candidate, float):
                available[name] = candidate
        effective_weight = sum(selected[name] for name in available)
        if effective_weight == 0:
            overall_score: float | None = None
            contributions: dict[str, float] = {}
        else:
            contributions = {name: round(value * selected[name] / effective_weight, 2) for name, value in available.items()}
            overall_score = round(sum(contributions.values()), 1)
        positive = sorted(available, key=lambda name: available[name] or 0, reverse=True)
        reasons = [f"{name.replace('_', ' ').title()} compares favorably with the other offers." for name in positive[:2] if (available[name] or 0) >= 60]
        disadvantages = [f"{name.replace('_', ' ').title()} is weaker than some alternatives in this result set." for name in positive[-2:] if (available[name] or 0) < 40]
        ranked.append({
            "offer_id": row.get("offer_id"), "score": overall_score, "score_is_probability": False,
            "currency": row.get("currency"), "factors": {name: round(value, 1) for name, value in available.items()},
            "weighted_contributions": contributions, "reasons": reasons, "disadvantages": disadvantages,
            "metrics": {key: row.get(key) for key in ("price", "duration_minutes", "stops", "baggage_count", "delay_probability")},
            "ranking_scope": group_keys[idx],
        })
    ranked.sort(key=lambda row: (row["ranking_scope"], -1 if row["score"] is not None else 1, -(row["score"] or 0)))
    group_ranks: dict[str, int] = {}
    for row in ranked:
        scope = row["ranking_scope"]
        group_ranks[scope] = group_ranks.get(scope, 0) + 1
        row["rank"] = group_ranks[scope]
    return {
        "status": "ok" if ranked and any(row["score"] is not None for row in ranked) else "unavailable",
        "preference": preference, "weights": selected, "ranking_method": "relative min-max normalization over available comparable offers",
        "score_interpretation": "Relative recommendation score from 0 to 100; not a probability, guarantee, or objective measure of safety.",
        "limitations": _LIMITATIONS, "ranked_offers": ranked,
    }
