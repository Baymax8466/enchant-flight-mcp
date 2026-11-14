from datetime import datetime, timedelta, timezone

import pytest

from enchant_mcp.decision_scoring import rank_flights
from enchant_mcp.fare_history import get_fare_forecast, record_fares
from enchant_mcp import server


def test_decision_score_ranks_by_explicit_preference_and_explains():
    offers = [
        {"offer_id": "cheap", "price": 100, "currency": "USD", "duration_minutes": 200,
         "stops": 1, "baggage_count": 0, "flexibility": 0},
        {"offer_id": "fast", "price": 200, "currency": "USD", "duration_minutes": 100,
         "stops": 0, "baggage_count": 1, "flexibility": 1},
    ]
    cheap = rank_flights(offers, "cheapest")
    assert cheap["ranked_offers"][0]["offer_id"] == "cheap"
    fast = rank_flights(offers, "fastest")
    assert fast["ranked_offers"][0]["offer_id"] == "fast"
    assert fast["ranked_offers"][0]["score_is_probability"] is False
    assert fast["ranked_offers"][0]["reasons"]
    assert fast["limitations"]


def test_decision_score_ignores_missing_dimensions_and_currency_groups():
    result = rank_flights([
        {"offer_id": "usd", "price": 100, "currency": "USD", "duration_minutes": None},
        {"offer_id": "gbp", "price": 100, "currency": "GBP", "duration_minutes": 60},
    ], "best_value")
    rows = {row["offer_id"]: row for row in result["ranked_offers"]}
    assert rows["usd"]["factors"] == {"price": 100.0}
    assert rows["gbp"]["factors"]["price"] == 100.0
    assert "duration" not in rows["usd"]["factors"]


def test_decision_score_rejects_bad_weights():
    with pytest.raises(ValueError, match="weights"):
        rank_flights([], weights={"price": -1})


def test_fare_forecast_requires_real_fresh_observations_and_exact_search(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCHANT_FARE_DB", str(tmp_path / "fares.sqlite3"))
    now = datetime.now(timezone.utc)
    for days_ago, price in ((4, "100"), (3, "105"), (2, "110"), (1, "120")):
        record_fares("DEL", "LHR", "2099-01-10", "", [
            {"live_mode": True, "total_amount": price, "total_currency": "USD"},
        ], observed_at=now - timedelta(days=days_ago), adults=1, cabin_class="economy")
    forecast = get_fare_forecast("DEL", "LHR", "2099-01-10", "USD", 120, "")
    assert forecast["status"] == "trend_available"
    assert forecast["forecast_direction"] == "likely_to_rise"
    assert forecast["confidence"] == "low"
    assert forecast["current_fare"] == 120
    no_matching_cabin = get_fare_forecast("DEL", "LHR", "2099-01-10", "USD", 120, "",
                                          cabin_class="business")
    assert no_matching_cabin["status"] == "insufficient_data"


def test_fare_history_does_not_record_sandbox_or_demo_prices(monkeypatch, tmp_path):
    monkeypatch.setenv("ENCHANT_FARE_DB", str(tmp_path / "fares.sqlite3"))
    result = record_fares("DEL", "LHR", "2099-01-10", None, [
        {"live_mode": False, "total_amount": "1", "total_currency": "USD"},
        {"live_mode": True, "demo_data": True, "total_amount": "1", "total_currency": "USD"},
    ])
    assert result["status"] == "no_live_offers_recorded"
    forecast = get_fare_forecast("DEL", "LHR", "2099-01-10", "USD")
    assert forecast["status"] == "insufficient_data"
    assert forecast["observation_count"] == 0


@pytest.mark.asyncio
async def test_scenario_searches_provider_and_applies_currency_aware_budget(monkeypatch):
    async def fake_search(**query):
        assert query["departure_date"] == "2099-01-11"
        return {"status": "ok", "provider": "duffel", "live_mode": True, "offers": [
            {"id": "under", "total_amount": "100", "total_currency": "USD", "slices": [{"segments": [{}]}]},
            {"id": "over", "total_amount": "200", "total_currency": "USD", "slices": [{"segments": [{}]}]},
            {"id": "other-currency", "total_amount": "90", "total_currency": "GBP", "slices": [{"segments": [{}]}]},
        ]}
    monkeypatch.setattr(server, "search_flights", fake_search)
    result = await server._run_flight_scenarios(
        {"origin": "DEL", "destination": "LHR", "departure_date": "2099-01-10", "currency": "USD"},
        [{"departure_date": "2099-01-11", "budget_limit": 150}],
    )
    scenario = result["results"][0]
    assert [offer["id"] for offer in scenario["search"]["offers"]] == ["under"]
    assert scenario["search"]["budget_filter"]["matching_offer_count"] == 1
    assert scenario["based_on_provider_results"] is True


@pytest.mark.asyncio
async def test_disruption_search_never_claims_or_performs_rebooking(monkeypatch):
    monkeypatch.delenv("FLIGHTAWARE_API_KEY", raising=False)
    monkeypatch.setenv("FLIGHT_PROVIDER", "none")

    async def fake_search(*args, **kwargs):
        return {"status": "ok", "provider": "duffel", "live_mode": True, "offers": []}
    monkeypatch.setattr(server, "search_flights", fake_search)
    result = await server.find_disruption_alternatives(
        "AI101", "DEL", "LHR", "2099-01-10T10:00:00+05:30"
    )
    assert result["rebooking_performed"] is False
    assert result["operational_status"]["status"] == "not_configured"
    assert result["alternatives_search"]["offers"] == []
