"""MCP entry point. Flight data is never fabricated when no provider is configured."""

from __future__ import annotations

import os
import hashlib
import json
import re
import secrets
import ipaddress
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from .providers.base import FlightSearch
from .providers.duffel import DuffelProvider, ProviderError
from .providers.mock import DEMO_WARNING, MockFlightProvider
from .airport_reference import get_reference_airport, search_reference_airports
from .services import compare_offers
from .delay_prediction import (
    MINIMUM_SAMPLE, HistoricalFlight, airline_performance, evaluate_chronologically,
    load_history, predict_delay, route_punctuality,
)
from .operational_data import FlightAwareAeroAPI, OpenMeteoCustomerAPI, OperationalDataError
from .transactions import BookingRegistry
from .decision_scoring import rank_flights as score_flights
from .fare_history import get_fare_forecast as summarize_fare_history, record_fares

load_dotenv()
WEB_ROOT = Path(__file__).resolve().parent / "web"
booking_registry = BookingRegistry()


@dataclass
class PreparedHold:
    fingerprint: str
    offer_id: str
    passengers: list[dict[str, str]]
    total_amount: str
    total_currency: str
    live_mode: bool
    expires_at: datetime


prepared_holds: dict[str, PreparedHold] = {}
_flight_status_cache: dict[tuple[str, str, str, str, str], tuple[float, dict[str, Any]]] = {}

mcp = FastMCP(
    "ENCHANT",
    instructions=(
        "ENCHANT provides flight discovery tools. Search results must come from a configured "
        "flight provider. The optional mock provider returns synthetic demo data only; never call it live. "
        "Delay estimates require configured historical observations; they are not machine-learning predictions "
        "and must never be invented when data is insufficient. Never claim a booking or live price unless the provider confirms it."
    ),
    host=os.getenv("MCP_HOST", "127.0.0.1"),
    port=int(os.getenv("MCP_PORT", "8000")),
)


@mcp.custom_route("/", methods=["GET"])
async def website(_: Request) -> Response:
    """Serve the ENCHANT flight search website on the HTTP transport."""
    return FileResponse(WEB_ROOT / "index.html")


@mcp.custom_route("/api/status", methods=["GET"])
async def website_status(_: Request) -> JSONResponse:
    provider = os.getenv("FLIGHT_PROVIDER", "none").lower()
    if provider == "mock":
        return JSONResponse({"provider_configured": True, "provider": "mock", "live_search_enabled": False,
                             "demo_search_enabled": True, "booking_enabled": False,
                             "historical_delay_data_configured": bool(os.getenv("ON_TIME_PERFORMANCE_CSV", "").strip()),
                             "flight_status_configured": bool(os.getenv("FLIGHTAWARE_API_KEY", "").strip()),
                             "weather_configured": bool(os.getenv("OPEN_METEO_API_KEY", "").strip())})
    configured = provider == "duffel" and bool(os.getenv("DUFFEL_ACCESS_TOKEN", "").strip())
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip() if configured else ""
    return JSONResponse({
        "provider_configured": configured,
        "provider": provider if configured else None,
        "provider_mode": ("test" if token.startswith("duffel_test_") else "live") if configured else None,
        "live_search_enabled": configured,
        "demo_search_enabled": False,
        "booking_enabled": False,
        "historical_delay_data_configured": bool(os.getenv("ON_TIME_PERFORMANCE_CSV", "").strip()),
        "flight_status_configured": bool(os.getenv("FLIGHTAWARE_API_KEY", "").strip()),
        "weather_configured": bool(os.getenv("OPEN_METEO_API_KEY", "").strip()),
    })


async def _json_body(request: Request) -> dict[str, object]:
    if request.headers.get("content-length", "0").isdigit() and int(request.headers["content-length"]) > 32_768:
        raise ValueError("request body is too large")
    try:
        body = await request.json()
    except Exception as exc:
        raise ValueError("request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    return body


@mcp.custom_route("/api/flights/search", methods=["POST"])
async def website_flight_search(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        result = await search_flights(**data)  # type: ignore[arg-type]
        return JSONResponse(result)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/airports/search", methods=["POST"])
async def website_airport_search(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        query = data.get("query")
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        return JSONResponse(await search_airports(query))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/flights/compare", methods=["POST"])
async def website_flight_compare(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        offer_request_id = data.get("offer_request_id")
        if not isinstance(offer_request_id, str):
            raise ValueError("offer_request_id must be a string")
        return JSONResponse(await compare_flights(offer_request_id))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/flights/rank", methods=["POST"])
async def website_rank_flights(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        offers = data.get("offers")
        if not isinstance(offers, list) or len(offers) > 200 or any(not isinstance(item, dict) for item in offers):
            raise ValueError("offers must be a list of at most 200 offer summaries")
        weights = data.get("weights")
        if weights is not None and (not isinstance(weights, dict) or any(not isinstance(value, (int, float)) for value in weights.values())):
            raise ValueError("weights must be an object of numeric dimension weights")
        ranked = await _rank_offer_payloads(offers, str(data.get("preference", "best_value")), weights)
        return JSONResponse(ranked)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/fare-forecast", methods=["POST"])
async def website_fare_forecast(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        adults_value = data.get("adults", 1)
        children_value = data.get("children_ages") or []
        infants_value = data.get("infant_ages") or []
        if not isinstance(adults_value, int) or not isinstance(children_value, list) or not isinstance(infants_value, list):
            raise ValueError("adults and passenger age lists have invalid types")
        forecast = summarize_fare_history(
            str(data.get("origin", "")), str(data.get("destination", "")),
            str(data.get("departure_date", "")), str(data.get("currency", "")),
            float(str(data["current_fare"])) if data.get("current_fare") is not None else None,
            str(data["return_date"]) if data.get("return_date") else None,
            adults=adults_value, children_ages=children_value,
            infant_ages=infants_value, cabin_class=str(data.get("cabin_class", "economy")),
        )
        return JSONResponse(forecast)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/flights/scenarios", methods=["POST"])
async def website_flight_scenarios(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        return JSONResponse(await _run_flight_scenarios(data.get("base_search"), data.get("scenarios")))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/disruptions/alternatives", methods=["POST"])
async def website_disruption_alternatives(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        return JSONResponse(await find_disruption_alternatives(**data))  # type: ignore[arg-type]
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/flights/delay-prediction", methods=["POST"])
async def website_delay_prediction(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        result = await predict_flight_delay(**data)  # type: ignore[arg-type]
        return JSONResponse(result)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/api/weather/impact", methods=["POST"])
async def website_weather_impact(request: Request) -> JSONResponse:
    try:
        data = await _json_body(request)
        result = await get_weather_impact(**data)  # type: ignore[arg-type]
        return JSONResponse(result)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"status": "invalid_request", "message": str(exc)}, status_code=400)


@mcp.custom_route("/assets/{asset_path:path}", methods=["GET"])
async def website_assets(request: Request) -> Response:
    asset = (WEB_ROOT / "assets" / request.path_params["asset_path"]).resolve()
    asset_root = (WEB_ROOT / "assets").resolve()
    if not asset.is_relative_to(asset_root) or not asset.is_file():
        return Response(status_code=404)
    return FileResponse(asset)


@mcp.tool()
async def search_flights(
    origin: str,
    destination: str,
    departure_date: str,
    return_date: str | None = None,
    adults: int = 1,
    children_ages: list[int] | None = None,
    cabin_class: str = "economy",
    currency: str = "USD",
    max_stops: int | None = None,
    infant_ages: list[int] | None = None,
) -> dict[str, object]:
    """Search live inventory or, only when explicitly configured, clearly labelled demo data."""
    origin = origin.strip().upper()
    destination = destination.strip().upper()
    if len(origin) != 3 or not origin.isascii() or not origin.isalpha():
        raise ValueError("origin must be a three-letter IATA airport code")
    if len(destination) != 3 or not destination.isascii() or not destination.isalpha():
        raise ValueError("destination must be a three-letter IATA airport code")
    if origin == destination:
        raise ValueError("origin and destination must be different airports")
    try:
        outbound = date.fromisoformat(departure_date)
        inbound = date.fromisoformat(return_date) if return_date else None
    except ValueError as exc:
        raise ValueError("travel dates must use YYYY-MM-DD format") from exc
    if outbound < date.today():
        raise ValueError("departure_date cannot be in the past")
    if inbound and inbound < outbound:
        raise ValueError("return_date cannot be earlier than departure_date")
    children_ages = children_ages or []
    infant_ages = infant_ages or []
    if not 1 <= adults <= 9 or adults + len(children_ages) + len(infant_ages) > 9:
        raise ValueError("total passengers must be between 1 and 9, with at least one adult")
    if any(not 2 <= age <= 17 for age in children_ages):
        raise ValueError("children_ages must contain ages from 2 through 17")
    if any(not isinstance(age, int) or not 0 <= age < 2 for age in infant_ages):
        raise ValueError("infant_ages must contain ages from 0 through 1")
    if len(infant_ages) > adults:
        raise ValueError("infant_ages cannot contain more infants than adults")
    if cabin_class not in {"economy", "premium_economy", "business", "first"}:
        raise ValueError("unsupported cabin_class")
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        raise ValueError("currency must be a three-letter ISO currency code")
    if max_stops is not None and not 0 <= max_stops <= 5:
        raise ValueError("max_stops must be between 0 and 5")

    provider_name = os.getenv("FLIGHT_PROVIDER", "none").lower()
    if provider_name == "mock":
        query = FlightSearch(
            origin=origin, destination=destination, departure_date=outbound.isoformat(),
            return_date=inbound.isoformat() if inbound else None, adults=adults,
            children_ages=tuple(children_ages), cabin_class=cabin_class,
            currency=currency.upper(), max_stops=max_stops, infant_ages=tuple(infant_ages),
        )
        return await MockFlightProvider().search(query)
    if provider_name != "duffel":
        return {
            "status": "provider_not_configured",
            "live_inventory": False,
            "offers": [],
            "message": "No live flight provider is configured. ENCHANT will not return fabricated fares.",
        }
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {
            "status": "provider_misconfigured",
            "live_inventory": False,
            "offers": [],
            "message": "FLIGHT_PROVIDER is duffel, but DUFFEL_ACCESS_TOKEN is not configured.",
        }
    query = FlightSearch(
        origin=origin,
        destination=destination,
        departure_date=outbound.isoformat(),
        return_date=inbound.isoformat() if inbound else None,
        adults=adults,
        children_ages=tuple(children_ages),
        cabin_class=cabin_class,
        currency=currency.upper(),
        max_stops=max_stops,
        infant_ages=tuple(infant_ages),
    )
    try:
        result = await DuffelProvider(token).search(query)
        result["requested_currency"] = query.currency
        result["currency_preference_applied"] = False
        result["currency_note"] = (
            f"Requested {query.currency}, but Duffel uses your organization's configured billing currency. "
            "Review each offer's total_currency; ENCHANT has not converted prices."
        )
        if result.get("live_mode") is True and isinstance(result.get("offers"), list):
            result["fare_observation"] = record_fares(
                query.origin, query.destination, query.departure_date, query.return_date,
                [offer for offer in result["offers"] if isinstance(offer, dict)],
                adults=query.adults, children_ages=list(query.children_ages),
                infant_ages=list(query.infant_ages), cabin_class=query.cabin_class,
            )
        return result
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "live_inventory": False, "offers": [], "message": str(exc)}


@mcp.tool()
async def confirm_flight_price(
    offer_id: str, previously_shown_total: str, previously_shown_currency: str
) -> dict[str, object]:
    """Refresh an offer and compare it with the shown total; this never books or accepts changes."""
    if os.getenv("FLIGHT_PROVIDER", "none").lower() == "mock":
        offer = await MockFlightProvider().get_offer(offer_id)
        return {"status": "demo_data", "offer": offer, "price_changed": None,
                "message": DEMO_WARNING + " Demo records cannot be revalidated against an airline."}
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel":
        return {"status": "provider_not_configured", "message": "No live provider is configured."}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "provider_misconfigured", "message": "DUFFEL_ACCESS_TOKEN is not configured."}
    if len(previously_shown_currency) != 3 or not previously_shown_currency.isascii() or not previously_shown_currency.isalpha():
        raise ValueError("previously_shown_currency must be a three-letter ISO currency code")
    try:
        shown_total = Decimal(previously_shown_total)
        if not shown_total.is_finite() or shown_total < 0:
            raise InvalidOperation
    except InvalidOperation as exc:
        raise ValueError("previously_shown_total must be a non-negative decimal amount") from exc
    try:
        result = await DuffelProvider(token).confirm_price(offer_id.strip())
        offer = result.get("offer", {})
        current_amount = offer.get("total_amount") if isinstance(offer, dict) else None
        current_currency = offer.get("total_currency") if isinstance(offer, dict) else None
        try:
            parsed_amount = Decimal(str(current_amount))
            comparable = parsed_amount.is_finite() and isinstance(current_currency, str)
        except InvalidOperation:
            parsed_amount = Decimal("NaN")
            comparable = False
        changed = None if not comparable else (
            parsed_amount != shown_total or str(current_currency).upper() != previously_shown_currency.upper()
        )
        return {
            **result,
            "price_changed": changed,
            "previously_shown_total": previously_shown_total,
            "previously_shown_currency": previously_shown_currency.upper(),
            "message": (
                "The price changed; show the updated total and obtain renewed user confirmation before booking."
                if changed is True
                else "Current provider price retrieved."
                if changed is False
                else "Current offer retrieved, but its price could not be compared; do not treat it as verified."
            ),
            "live_mode": offer.get("live_mode") if isinstance(offer, dict) else None,
        }
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}


@mcp.tool()
async def compare_flights(offer_request_id: str) -> dict[str, object]:
    """Compare current offers from a provider search request by price, duration, and stops."""
    provider_name = os.getenv("FLIGHT_PROVIDER", "none").lower()
    if provider_name == "mock":
        try:
            request_data = await MockFlightProvider().get_offer_request(offer_request_id.strip())
            result = compare_offers(request_data["offers"])
            if not result["offer_count"]:
                return {
                    "status": "no_offers", "provider": "mock", "live_mode": False,
                    "demo_data": True, "demo_warning": DEMO_WARNING, **result,
                    "message": "This search request no longer has offers to compare. Run a new search and compare its results.",
                }
            return {"status": "ok", "provider": "mock", "live_mode": False,
                    "demo_data": True, "demo_warning": DEMO_WARNING, **result}
        except ValueError as exc:
            return {"status": "provider_error", "offers": [], "message": str(exc)}
    if provider_name != "duffel":
        return {"status": "provider_not_configured", "offers": []}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "provider_misconfigured", "offers": []}
    try:
        request_data = await DuffelProvider(token).get_offer_request(offer_request_id.strip())
        offers = request_data.get("offers", [])
        result = compare_offers(offers if isinstance(offers, list) else [])
        if not result["offer_count"]:
            return {
                "status": "no_offers", "provider": "duffel",
                "live_mode": request_data.get("live_mode"), **result,
                "message": "Duffel returned no offers for this search request. Run a fresh search before comparing; earlier offers may have expired.",
            }
        return {
            "status": "ok",
            "provider": "duffel",
            "live_mode": request_data.get("live_mode"),
            **result,
        }
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "offers": [], "message": str(exc)}


def _nonnegative_amount(value: Any) -> float | None:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return float(amount) if amount.is_finite() and amount >= 0 else None


async def _rank_offer_payloads(offers: list[dict[str, Any]], preference: str = "best_value",
                              weights: dict[str, float] | None = None) -> dict[str, Any]:
    enriched: list[dict[str, Any]] = []
    reliability_count = 0
    for original in offers:
        offer = dict(original)
        probability = _nonnegative_amount(offer.get("delay_probability"))
        if probability is not None and probability <= 1:
            reliability_count += 1
            enriched.append(offer)
            continue
        if offer.get("demo_data") is True or offer.get("live_mode") is not True:
            enriched.append(offer)
            continue
        airline_code = offer.get("airline_code")
        origin = offer.get("origin")
        destination = offer.get("destination")
        flight_number = offer.get("flight_number")
        scheduled = offer.get("scheduled_departure")
        slices = offer.get("slices")
        segments = slices[0].get("segments", []) if isinstance(slices, list) and slices and isinstance(slices[0], dict) else []
        if segments and isinstance(segments[0], dict):
            first = segments[0]
            airline = first.get("marketing_carrier") or first.get("operating_carrier") or {}
            airline_code = airline_code or (airline.get("iata_code") if isinstance(airline, dict) else None)
            number = first.get("marketing_carrier_flight_number")
            flight_number = flight_number or (f"{airline_code}{number}" if airline_code and number else None)
            origin = origin or (first.get("origin", {}).get("iata_code") if isinstance(first.get("origin"), dict) else None)
            last = segments[-1] if isinstance(segments[-1], dict) else {}
            destination = destination or (last.get("destination", {}).get("iata_code") if isinstance(last.get("destination"), dict) else None)
            scheduled = scheduled or first.get("departing_at")
        if (isinstance(airline_code, str) and airline_code and isinstance(origin, str) and origin
                and isinstance(destination, str) and destination and isinstance(flight_number, str) and flight_number
                and isinstance(scheduled, str) and scheduled):
            prediction = predict_delay(flight_number=flight_number, airline_code=airline_code, origin=origin,
                                      destination=destination, scheduled_departure=scheduled)
            if prediction.get("status") == "ok" and isinstance(prediction.get("delay_probability"), (int, float)):
                offer["delay_probability"] = prediction["delay_probability"]
                reliability_count += 1
        enriched.append(offer)
    result = score_flights(enriched, preference, weights)
    result["delay_reliability_observations_used"] = reliability_count
    if preference == "most_reliable" and reliability_count == 0:
        result["limitations"] = result["limitations"] + [
            "No historical delay estimates were available for these offers; this ranking can use only non-delay factors such as duration and stop count."
        ]
    return result


async def _run_flight_scenarios(base_search: Any, scenarios: Any) -> dict[str, Any]:
    """Run each user-requested what-if as a real provider search."""
    if not isinstance(base_search, dict):
        raise ValueError("base_search must be an object containing normal search parameters")
    if not isinstance(scenarios, list) or not 1 <= len(scenarios) <= 3:
        raise ValueError("scenarios must contain between one and three scenario objects")
    allowed = {"origin", "destination", "departure_date", "return_date", "adults", "children_ages",
               "infant_ages", "cabin_class", "currency", "max_stops"}
    if set(base_search) - allowed:
        raise ValueError("base_search contains unsupported flight search fields")
    results = []
    for index, scenario in enumerate(scenarios, 1):
        if not isinstance(scenario, dict) or set(scenario) - allowed - {"budget_limit", "budget_currency"}:
            raise ValueError("each scenario must contain only supported flight search fields")
        budget_limit = scenario.get("budget_limit")
        budget_currency = str(scenario.get("budget_currency") or base_search.get("currency", "")).upper()
        if "budget_currency" in scenario and (len(budget_currency) != 3 or not budget_currency.isascii() or not budget_currency.isalpha()):
            raise ValueError("budget_currency must be a three-letter currency code")
        if budget_limit is not None and (isinstance(budget_limit, bool) or not isinstance(budget_limit, (int, float)) or budget_limit < 0):
            raise ValueError("budget_limit must be a non-negative number")
        changes = {key: value for key, value in scenario.items() if key not in {"budget_limit", "budget_currency"}}
        query = {**base_search, **changes}
        result = await search_flights(**query)
        offers = result.get("offers", []) if isinstance(result, dict) else []
        if budget_limit is not None and isinstance(offers, list):
            before_count = len(offers)
            matching_offers = []
            for offer in offers:
                if not isinstance(offer, dict) or str(offer.get("total_currency", "")).upper() != budget_currency:
                    continue
                amount = _nonnegative_amount(offer.get("total_amount"))
                if amount is not None and amount <= float(budget_limit):
                    matching_offers.append(offer)
            offers = matching_offers
            result["offers"] = offers
            result["offer_count"] = len(offers)
            result["budget_filter"] = {"limit": budget_limit, "currency": budget_currency,
                                       "provider_offer_count": before_count, "matching_offer_count": len(offers)}
        ranking = await _rank_offer_payloads([offer for offer in offers if isinstance(offer, dict)]) if isinstance(offers, list) and offers else None
        results.append({"scenario": index, "changes": scenario, "search": result,
                        "decision_ranking": ranking, "based_on_provider_results": result.get("status") == "ok"})
    return {"status": "ok", "scenario_count": len(results), "results": results,
            "note": "Each scenario is a separate provider search. Prices, route availability and schedules are not inferred from the original results."}


@mcp.tool()
async def rank_flights(
    offers: list[dict[str, Any]], preference: str = "best_value", weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Rank provider offer objects with an explainable relative decision score."""
    if len(offers) > 200:
        raise ValueError("offers may contain at most 200 provider offers")
    return await _rank_offer_payloads(offers, preference, weights)


@mcp.tool()
async def get_fare_forecast(
    origin: str, destination: str, departure_date: str, currency: str, current_fare: float | None = None,
    return_date: str | None = None, adults: int = 1, children_ages: list[int] | None = None,
    infant_ages: list[int] | None = None, cabin_class: str = "economy",
) -> dict[str, Any]:
    """Summarize logged provider fare observations; return unavailable until history is sufficient."""
    return summarize_fare_history(origin, destination, departure_date, currency, current_fare, return_date,
                                  adults=adults, children_ages=children_ages, infant_ages=infant_ages,
                                  cabin_class=cabin_class)


@mcp.tool()
async def monitor_fare(
    origin: str, destination: str, departure_date: str, return_date: str | None = None,
    adults: int = 1, children_ages: list[int] | None = None, infant_ages: list[int] | None = None,
    cabin_class: str = "economy", currency: str = "USD", max_stops: int | None = None,
) -> dict[str, Any]:
    """Run one live provider search (account usage/costs may apply) and record fares for manual trend checks."""
    result = await search_flights(origin, destination, departure_date, return_date, adults, children_ages,
                                  cabin_class, currency, max_stops, infant_ages)
    offers = result.get("offers", []) if isinstance(result, dict) else []
    current = None
    if result.get("live_mode") is True and isinstance(offers, list):
        prices = []
        for offer in offers:
            if isinstance(offer, dict) and offer.get("total_currency") == currency.upper():
                try:
                    prices.append(float(str(offer.get("total_amount"))))
                except (TypeError, ValueError):
                    continue
        current = min(prices) if prices else None
    forecast = summarize_fare_history(origin, destination, departure_date, currency, current, return_date,
                                      adults=adults, children_ages=children_ages, infant_ages=infant_ages,
                                      cabin_class=cabin_class)
    return {"status": result.get("status"), "provider_search": result,
            "fare_observation": result.get("fare_observation"), "forecast": forecast,
            "monitoring": "manual_observations_only; no scheduler or notifications are configured"}


@mcp.tool()
async def simulate_flight_scenarios(
    base_search: dict[str, Any], scenarios: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run up to three fresh provider searches; account usage/costs may apply to each search."""
    return await _run_flight_scenarios(base_search, scenarios)


@mcp.tool()
async def find_disruption_alternatives(
    flight_number: str, origin: str, destination: str, scheduled_departure: str,
    adults: int = 1, cabin_class: str = "economy", currency: str = "USD",
    max_stops: int | None = None,
) -> dict[str, Any]:
    """Check optional flight status, then search and rank real alternatives; never rebook."""
    if not isinstance(flight_number, str) or not re.fullmatch(r"[A-Z0-9 -]{2,16}", flight_number.strip().upper()):
        raise ValueError("flight_number must contain 2 to 16 letters, digits, spaces, or hyphens")
    if not isinstance(scheduled_departure, str):
        raise ValueError("scheduled_departure must be an ISO-8601 timestamp")
    try:
        scheduled = datetime.fromisoformat(scheduled_departure.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("scheduled_departure must be an ISO-8601 timestamp") from exc
    if scheduled.date() < date.today():
        return {"status": "alternatives_unavailable", "affected_flight": {"flight_number": flight_number.upper()},
                "operational_status": {"status": "not_checked", "message": "The scheduled departure date is in the past."},
                "alternatives_search": {"status": "not_searched", "offers": []},
                "rebooking_performed": False,
                "limitations": ["Search a current or future travel date for alternative inventory."]}
    status: dict[str, Any] = {"status": "not_configured", "message": "FlightAware status lookup is not configured."}
    if os.getenv("FLIGHTAWARE_API_KEY", "").strip():
        status = await get_flight_status(flight_number.replace(" ", ""), scheduled_departure, origin, destination)
    search = await search_flights(origin, destination, scheduled.date().isoformat(), adults=adults,
                                  cabin_class=cabin_class, currency=currency, max_stops=max_stops)
    offers = search.get("offers", []) if isinstance(search, dict) else []
    ranking = await _rank_offer_payloads([offer for offer in offers if isinstance(offer, dict)]) if isinstance(offers, list) and offers else None
    return {"status": "ok" if search.get("status") in {"ok", "demo"} else search.get("status"),
            "affected_flight": {"flight_number": flight_number.upper(), "origin": origin.upper(),
                                "destination": destination.upper(), "scheduled_departure": scheduled_departure},
            "operational_status": status, "alternatives_search": search, "decision_ranking": ranking,
            "rebooking_performed": False,
            "limitations": ["Alternatives are a fresh search and are not guaranteed seats or same-ticket protection.",
                            "No automatic rebooking occurs; contact the airline or complete provider-supported rebooking separately."]}


def _passenger_payloads(
    passengers: list[dict[str, str]], offer_passengers: list[Any]
) -> list[dict[str, str]]:
    if not 1 <= len(passengers) <= 9:
        raise ValueError("passengers must contain between 1 and 9 people")
    references = {
        item.get("id") for item in offer_passengers
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    if not references or len(references) != len(offer_passengers):
        raise ValueError("the selected offer does not contain valid passenger references")
    normalized = []
    seen_ids: set[str] = set()
    allowed_titles = {"mr", "mrs", "miss", "ms", "mx", "dr"}
    for passenger in passengers:
        if not isinstance(passenger, dict):
            raise ValueError("each passenger must be an object")
        required = ("id", "given_name", "family_name", "born_on", "title", "gender", "email", "phone_number")
        if not set(required) <= passenger.keys():
            raise ValueError("passengers require id, given_name, family_name, born_on, title, gender, email, and phone_number")
        data = {key: str(passenger[key]).strip() for key in required}
        if data["id"] not in references or data["id"] in seen_ids:
            raise ValueError("passenger ids must match unique passengers in the selected provider offer")
        seen_ids.add(data["id"])
        for name in ("given_name", "family_name"):
            if not 1 <= len(data[name]) <= 100 or any(ord(char) < 32 for char in data[name]):
                raise ValueError(f"{name} must contain 1 to 100 printable characters")
        try:
            birth_date = date.fromisoformat(data["born_on"])
        except ValueError as exc:
            raise ValueError("born_on must use YYYY-MM-DD format") from exc
        if birth_date > date.today() or birth_date < date.today().replace(year=date.today().year - 120):
            raise ValueError("born_on must be a valid date within the last 120 years")
        if data["title"].lower() not in allowed_titles:
            raise ValueError("title must be one of mr, mrs, miss, ms, mx, or dr")
        if data["gender"].lower() not in {"m", "f"}:
            raise ValueError("gender must be m or f as required by Duffel")
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", data["email"]):
            raise ValueError("email address is invalid")
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", data["phone_number"]):
            raise ValueError("phone_number must use international E.164 format")
        data["title"] = data["title"].lower()
        data["gender"] = data["gender"].lower()
        normalized.append(data)
    if seen_ids != references:
        raise ValueError("provide details for every passenger in the selected offer")
    return normalized


def _booking_fingerprint(offer_id: str, passengers: list[dict[str, str]]) -> str:
    canonical = json.dumps({"offer_id": offer_id, "passengers": passengers}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@mcp.tool()
async def prepare_booking(
    offer_id: str,
    passengers: list[dict[str, str]],
    previously_shown_total: str,
    previously_shown_currency: str,
) -> dict[str, object]:
    """Prepare a refundable-free hold order, revalidate fare, and return a confirmation summary; creates no order."""
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel":
        return {"status": "provider_not_configured", "message": "No live provider is configured."}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "provider_misconfigured", "message": "DUFFEL_ACCESS_TOKEN is not configured."}
    if len(previously_shown_currency) != 3 or not previously_shown_currency.isascii() or not previously_shown_currency.isalpha():
        raise ValueError("previously_shown_currency must be a three-letter ISO code")
    try:
        shown_amount = Decimal(previously_shown_total)
        if not shown_amount.is_finite() or shown_amount < 0:
            raise InvalidOperation
    except InvalidOperation as exc:
        raise ValueError("previously_shown_total must be a non-negative decimal") from exc
    if not offer_id.startswith("off_"):
        raise ValueError("offer_id must be a Duffel offer identifier")
    try:
        provider = DuffelProvider(token)
        refreshed = await provider.confirm_price(offer_id)
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}
    offer = refreshed.get("offer", {})
    if not isinstance(offer, dict):
        return {"status": "provider_error", "message": "Duffel did not return a valid offer."}
    amount = offer.get("total_amount")
    currency = offer.get("total_currency")
    try:
        current_amount = Decimal(str(amount))
        if not current_amount.is_finite() or not isinstance(currency, str):
            raise InvalidOperation
    except InvalidOperation:
        return {"status": "provider_error", "message": "The provider did not return a comparable current total."}
    if current_amount != shown_amount or currency.upper() != previously_shown_currency.upper():
        return {
            "status": "price_changed",
            "current_total": str(amount),
            "current_currency": currency,
            "message": "The fare changed. Show the new total and prepare again before asking the traveller to confirm.",
        }
    requirements = offer.get("payment_requirements")
    if not isinstance(requirements, dict) or requirements.get("requires_instant_payment") is not False:
        return {
            "status": "instant_payment_required",
            "message": "This offer cannot be held without payment. ENCHANT has no secure payment flow, so it will not create an instant order.",
        }
    offer_passengers = offer.get("passengers")
    if not isinstance(offer_passengers, list):
        return {"status": "provider_error", "message": "The selected offer has no passenger references."}
    normalized = _passenger_payloads(passengers, offer_passengers)
    fingerprint = _booking_fingerprint(offer_id, normalized)
    for key, value in list(prepared_holds.items()):
        if datetime.now(timezone.utc) >= value.expires_at:
            prepared_holds.pop(key, None)
    existing = booking_registry.get(fingerprint)
    if existing:
        return {
            "status": "already_processed",
            "order_id": existing.get("order_id"),
            "booking_reference": existing.get("booking_reference"),
            "message": f"This passenger and offer combination already has a transaction record ({existing['status']}); ENCHANT will not create a duplicate order.",
        }
    prepared_id = secrets.token_urlsafe(24)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    prepared_holds[prepared_id] = PreparedHold(
        fingerprint=fingerprint,
        offer_id=offer_id,
        passengers=normalized,
        total_amount=str(amount),
        total_currency=currency.upper(),
        live_mode=offer.get("live_mode") is True,
        expires_at=expires_at,
    )
    return {
        "status": "confirmation_required",
        "prepared_id": prepared_id,
        "expires_at": expires_at.isoformat(),
        "offer": offer,
        "passengers": [{"given_name": p["given_name"], "family_name": p["family_name"]} for p in normalized],
        "total_amount": str(amount),
        "total_currency": currency.upper(),
        "order_type": "hold",
        "immediate_payment": False,
        "live_mode": offer.get("live_mode"),
        "message": "No order has been created. Review the complete itinerary, passenger list, and total with the traveller. Only call confirm_booking after the traveller explicitly confirms.",
    }


@mcp.tool()
async def confirm_booking(
    prepared_id: str,
    explicit_user_confirmation: bool,
    confirmed_total: str,
    confirmed_currency: str,
) -> dict[str, object]:
    """Create an unpaid hold order only after explicit traveller confirmation of its exact total."""
    pending = prepared_holds.get(prepared_id)
    if pending is None:
        return {"status": "preparation_expired", "message": "Prepare the booking again; no order was created by this call."}
    existing = booking_registry.get(pending.fingerprint)
    if existing:
        if existing["status"] == "complete":
            return {
                "status": "held_awaiting_payment",
                "order_id": existing.get("order_id"),
                "booking_reference": existing.get("booking_reference"),
                "total_amount": existing.get("total_amount"),
                "total_currency": existing.get("total_currency"),
                "live_mode": bool(existing.get("live_mode")),
                "ticket_issued": False,
                "message": "This hold order was already created and verified; no duplicate was created.",
            }
        return {"status": "booking_outcome_unknown", "order_id": existing.get("order_id"), "message": "A booking request for this offer and passenger set is already in progress or needs reconciliation. It was not retried to avoid a duplicate order."}
    if datetime.now(timezone.utc) >= pending.expires_at:
        prepared_holds.pop(prepared_id, None)
        return {"status": "preparation_expired", "message": "The confirmation window expired; revalidate and prepare the offer again."}
    if not explicit_user_confirmation:
        return {"status": "confirmation_required", "message": "No order created. Obtain explicit confirmation after displaying the itinerary, passenger names, and total."}
    try:
        confirmed_amount = Decimal(confirmed_total)
        prepared_amount = Decimal(pending.total_amount)
    except InvalidOperation as exc:
        raise ValueError("confirmed_total must be a decimal amount") from exc
    if not confirmed_amount.is_finite() or confirmed_amount != prepared_amount or confirmed_currency.upper() != pending.total_currency:
        return {"status": "confirmation_mismatch", "message": "The confirmed amount and currency must exactly match the prepared total. No order was created."}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel" or not token:
        return {"status": "provider_not_configured", "message": "No order was created."}
    provider = DuffelProvider(token)
    try:
        refreshed = await provider.confirm_price(pending.offer_id)
        offer = refreshed.get("offer", {})
        current = Decimal(str(offer.get("total_amount"))) if isinstance(offer, dict) else Decimal("NaN")
        currency = offer.get("total_currency") if isinstance(offer, dict) else None
    except (ProviderError, ValueError, InvalidOperation) as exc:
        return {"status": "provider_error", "message": f"Offer revalidation failed; no order was created: {exc}"}
    if not current.is_finite() or not isinstance(currency, str):
        return {"status": "provider_error", "message": "Current price could not be verified. No order was created."}
    if current != prepared_amount or currency.upper() != pending.total_currency:
        prepared_holds.pop(prepared_id, None)
        return {"status": "price_changed", "current_total": str(current), "current_currency": currency, "message": "The offer changed after preparation. No order was created; show the new total and prepare again."}
    requirements = offer.get("payment_requirements") if isinstance(offer, dict) else None
    if not isinstance(requirements, dict) or requirements.get("requires_instant_payment") is not False:
        prepared_holds.pop(prepared_id, None)
        return {"status": "instant_payment_required", "message": "The offer no longer supports a hold. No order was created."}
    attempt = booking_registry.reserve(pending.fingerprint)
    if not attempt.get("_new"):
        return {"status": "booking_outcome_unknown", "order_id": attempt.get("order_id"), "message": "A prior attempt exists; no duplicate order was sent."}
    try:
        order = await provider.create_hold_order(pending.offer_id, pending.passengers)
        order_id = order.get("id")
        if not isinstance(order_id, str) or not order_id.startswith("ord_"):
            booking_registry.update(pending.fingerprint, "uncertain", total_amount=pending.total_amount, total_currency=pending.total_currency, live_mode=pending.live_mode)
            return {"status": "booking_outcome_unknown", "message": "Duffel returned no verifiable order id. Do not retry automatically; reconcile with the provider."}
        try:
            verified = await provider.get_order(order_id)
        except (ProviderError, ValueError):
            booking_registry.update(pending.fingerprint, "created_unverified", order_id=order_id, total_amount=pending.total_amount, total_currency=pending.total_currency, live_mode=pending.live_mode)
            return {"status": "verification_pending", "order_id": order_id, "message": "Duffel accepted the hold order, but follow-up verification failed. Do not retry; retrieve this order id to verify its status."}
        reference = verified.get("booking_reference")
        reference = reference if isinstance(reference, str) else None
        booking_registry.update(pending.fingerprint, "complete", order_id=order_id, booking_reference=reference, total_amount=str(verified.get("total_amount", pending.total_amount)), total_currency=str(verified.get("total_currency", pending.total_currency)), live_mode=verified.get("live_mode") is True)
        pending.passengers.clear()
        return {
            "status": "held_awaiting_payment",
            "order_id": order_id,
            "booking_reference": reference,
            "total_amount": verified.get("total_amount", pending.total_amount),
            "total_currency": verified.get("total_currency", pending.total_currency),
            "payment_required_by": (verified.get("payment_status") or {}).get("payment_required_by") if isinstance(verified.get("payment_status"), dict) else None,
            "live_mode": verified.get("live_mode"),
            "ticket_issued": False,
            "message": "Duffel verified a hold order. It is not paid and no ticket has been issued. Complete payment before payment_required_by using a secure payment flow.",
        }
    except (ProviderError, ValueError) as exc:
        booking_registry.update(pending.fingerprint, "uncertain", total_amount=pending.total_amount, total_currency=pending.total_currency, live_mode=pending.live_mode)
        return {"status": "booking_outcome_unknown", "message": f"Duffel did not provide a definitive order result. Do not retry automatically; reconcile before trying again. ({exc})"}


@mcp.tool()
async def get_booking_details(order_id: str) -> dict[str, object]:
    """Retrieve the actual current provider order; never synthesize booking references."""
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel" or not token:
        return {"status": "provider_not_configured", "message": "No booking lookup provider is configured."}
    try:
        order = await DuffelProvider(token).get_order(order_id.strip())
        return {"status": "ok", "provider": "duffel", "order": order}
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}


@mcp.tool()
async def get_cancellation_quote(order_id: str) -> dict[str, object]:
    """Request cancellation terms without confirming or cancelling the booking."""
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel" or not token:
        return {"status": "provider_not_configured", "message": "No cancellation provider is configured."}
    try:
        provider = DuffelProvider(token)
        order = await provider.get_order(order_id.strip())
        if "cancel" not in order.get("available_actions", []):
            return {"status": "cancellation_unavailable", "message": "The provider does not list cancellation as an available action for this order."}
        quote = await provider.create_cancellation_quote(order_id.strip())
        return {
            "status": "confirmation_required",
            "provider": "duffel",
            "cancellation": quote,
            "message": "This is a cancellation quote only; the booking has not been cancelled. Show refund amount, currency, and destination, then obtain explicit confirmation before calling cancel_booking.",
        }
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}


@mcp.tool()
async def cancel_booking(
    cancellation_id: str,
    explicit_user_confirmation: bool,
    confirmed_refund_amount: str,
    confirmed_refund_currency: str,
) -> dict[str, object]:
    """Confirm a live cancellation quote only after the user confirms its exact refund details."""
    if not explicit_user_confirmation:
        return {"status": "confirmation_required", "message": "No cancellation occurred. Obtain explicit confirmation after presenting the provider refund quote."}
    if len(confirmed_refund_currency) != 3 or not confirmed_refund_currency.isascii() or not confirmed_refund_currency.isalpha():
        raise ValueError("confirmed_refund_currency must be a three-letter ISO code")
    try:
        confirmed_amount = Decimal(confirmed_refund_amount)
        if not confirmed_amount.is_finite() or confirmed_amount < 0:
            raise InvalidOperation
    except InvalidOperation as exc:
        raise ValueError("confirmed_refund_amount must be a non-negative decimal") from exc
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel" or not token:
        return {"status": "provider_not_configured", "message": "No cancellation occurred."}
    try:
        provider = DuffelProvider(token)
        quote = await provider.get_cancellation_quote(cancellation_id.strip())
        refund = quote.get("refund_amount")
        currency = quote.get("refund_currency")
        if not isinstance(refund, str) or not isinstance(currency, str):
            return {"status": "refund_unknown", "message": "The provider could not determine the refund. Cancellation was not confirmed."}
        try:
            current_refund = Decimal(refund)
        except InvalidOperation:
            return {"status": "refund_unknown", "message": "The provider returned an invalid refund. Cancellation was not confirmed."}
        if current_refund != confirmed_amount or currency.upper() != confirmed_refund_currency.upper():
            return {"status": "refund_changed", "refund_amount": refund, "refund_currency": currency, "message": "The refund quote differs from the user's confirmation. Cancellation was not confirmed."}
        if quote.get("confirmed_at"):
            return {"status": "already_cancelled", "cancellation": quote}
        expires_at = quote.get("expires_at")
        if isinstance(expires_at, str):
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if datetime.now(timezone.utc) >= expiry:
                    return {"status": "quote_expired", "message": "The cancellation quote expired; request a new quote. No cancellation occurred."}
            except ValueError:
                pass
        stored = booking_registry.get_cancellation(cancellation_id.strip())
        if stored:
            if stored.get("status") == "complete":
                return {
                    "status": "cancelled",
                    "provider": "duffel",
                    "order_id": stored.get("order_id"),
                    "refund_amount": stored.get("refund_amount"),
                    "refund_currency": stored.get("refund_currency"),
                    "confirmed_at": stored.get("confirmed_at"),
                    "message": "This cancellation was already confirmed; no duplicate confirmation was sent.",
                }
            return {"status": "cancellation_outcome_unknown", "message": "A prior cancellation attempt needs reconciliation. It was not retried."}
        attempt = booking_registry.reserve_cancellation(
            cancellation_id.strip(), str(quote.get("order_id") or "")
        )
        if not attempt.get("_new"):
            return {"status": "cancellation_outcome_unknown", "message": "A prior cancellation attempt exists. It was not retried."}
        try:
            result = await provider.confirm_cancellation(cancellation_id.strip())
        except (ProviderError, ValueError) as exc:
            booking_registry.update_cancellation(cancellation_id.strip(), "uncertain", order_id=str(quote.get("order_id") or ""), refund_amount=refund, refund_currency=currency)
            return {"status": "cancellation_outcome_unknown", "message": f"Cancellation result was not confirmed. Do not retry automatically; retrieve the order first. ({exc})"}
        if not result.get("confirmed_at"):
            booking_registry.update_cancellation(cancellation_id.strip(), "uncertain", order_id=str(quote.get("order_id") or ""), refund_amount=refund, refund_currency=currency)
            return {"status": "cancellation_unverified", "cancellation": result, "message": "The provider did not return confirmation. Retrieve the order before any retry."}
        booking_registry.update_cancellation(
            cancellation_id.strip(), "complete", order_id=str(result.get("order_id") or quote.get("order_id") or ""),
            refund_amount=str(result.get("refund_amount", refund)),
            refund_currency=str(result.get("refund_currency", currency)),
            confirmed_at=str(result["confirmed_at"]),
        )
        return {"status": "cancelled", "provider": "duffel", "cancellation": result}
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}


@mcp.tool()
async def get_flight_details(offer_id: str) -> dict[str, object]:
    """Retrieve the provider's current detailed itinerary for an offer."""
    try:
        offer = await _get_live_offer(offer_id)
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}
    if offer is None:
        return {"status": "provider_not_configured", "message": "No live provider is configured."}
    return {"status": "ok", "provider": os.getenv("FLIGHT_PROVIDER", "duffel").lower(),
            "demo_data": bool(offer.get("demo_data")), "offer": offer}


@mcp.tool()
async def get_flight_status(
    flight_number: str, scheduled_departure: str, origin: str = "", destination: str = ""
) -> dict[str, object]:
    """Get current or historical operational status from configured FlightAware AeroAPI."""
    api_key = os.getenv("FLIGHTAWARE_API_KEY", "").strip()
    if not api_key:
        return {"status": "not_configured", "provider": "flightaware",
                "message": "Set FLIGHTAWARE_API_KEY to enable flight status lookup. AeroAPI queries may be billable."}
    try:
        scheduled = datetime.fromisoformat(scheduled_departure.replace("Z", "+00:00"))
        cache_key = (hashlib.sha256(api_key.encode()).hexdigest()[:12], flight_number.upper(), scheduled.isoformat(), origin.upper(), destination.upper())
        cached = _flight_status_cache.get(cache_key)
        now = datetime.now(timezone.utc).timestamp()
        if cached and now - cached[0] < 60:
            return {**cached[1], "cache_hit": True}
        result = await FlightAwareAeroAPI(api_key).get_status(
            flight_number, scheduled.date(), origin, destination, scheduled_departure
        )
        if result.get("status") in {"ok", "not_found"}:
            _flight_status_cache[cache_key] = (now, result)
            if len(_flight_status_cache) > 500:
                oldest = min(_flight_status_cache, key=lambda key: _flight_status_cache[key][0])
                _flight_status_cache.pop(oldest, None)
        return result
    except (ValueError, OperationalDataError) as exc:
        return {"status": "provider_error", "provider": "flightaware", "message": str(exc)}


@mcp.tool()
async def predict_flight_delay(
    flight_number: str, airline_code: str, origin: str, destination: str,
    scheduled_departure: str, scheduled_arrival: str | None = None,
) -> dict[str, Any]:
    """Estimate delay only from configured historical observations; never guess without data."""
    if not re.fullmatch(r"[A-Z0-9 -]{2,16}", flight_number.strip().upper()):
        raise ValueError("flight_number must contain 2 to 16 letters, digits, spaces, or hyphens")
    if not re.fullmatch(r"[A-Z0-9]{2,3}", airline_code.strip().upper()):
        raise ValueError("airline_code must be a 2- or 3-character airline code")
    if not re.fullmatch(r"[A-Z]{3}", origin.strip().upper()) or not re.fullmatch(r"[A-Z]{3}", destination.strip().upper()):
        raise ValueError("origin and destination must be three-letter IATA airport codes")
    if origin.strip().upper() == destination.strip().upper():
        raise ValueError("origin and destination must be different airports")
    if os.getenv("FLIGHT_PROVIDER", "none").lower() == "mock":
        return {"status": "unavailable", "flight_number": flight_number.strip().upper(),
                "predicted_departure_delay_minutes": None, "predicted_arrival_delay_minutes": None,
                "delay_probability": None, "risk_level": None, "confidence": "unavailable",
                "prediction_timestamp": datetime.now(timezone.utc).isoformat(), "data_sources": [],
                "contributing_factors": [], "limitations": [DEMO_WARNING],
                "message": "Delay predictions are disabled for synthetic demo flights."}
    return predict_delay(
        flight_number=flight_number, airline_code=airline_code, origin=origin, destination=destination,
        scheduled_departure=scheduled_departure, scheduled_arrival=scheduled_arrival,
    )


@mcp.tool()
async def get_airline_performance(airline_code: str) -> dict[str, Any]:
    """Summarize observed BTS on-time performance for an airline IATA code."""
    if not re.fullmatch(r"[A-Z0-9]{2,3}", airline_code.strip().upper()):
        raise ValueError("airline_code must be a 2- or 3-character airline code")
    return airline_performance(airline_code)


@mcp.tool()
async def get_route_punctuality(origin: str, destination: str) -> dict[str, Any]:
    """Summarize observed BTS punctuality for an airport pair."""
    for name, code in (("origin", origin), ("destination", destination)):
        if not re.fullmatch(r"[A-Z]{3}", code.strip().upper()):
            raise ValueError(f"{name} must be a three-letter IATA airport code")
    return route_punctuality(origin, destination)


@mcp.tool()
async def get_weather_impact(latitude: float, longitude: float, scheduled_at: str) -> dict[str, Any]:
    """Retrieve forecast weather context; it is not itself a delay probability."""
    api_key = os.getenv("OPEN_METEO_API_KEY", "").strip()
    if not api_key:
        return {"status": "not_configured", "provider": "open-meteo",
                "message": "Set an Open-Meteo customer API key for this commercial product. Weather calls are not made without it."}
    try:
        return await OpenMeteoCustomerAPI(api_key).get_impact(latitude, longitude, scheduled_at)
    except (ValueError, OperationalDataError) as exc:
        return {"status": "provider_error", "provider": "open-meteo", "message": str(exc)}


@mcp.tool()
async def compare_flight_reliability(
    origin: str, destination: str, airline_codes: list[str] | None = None
) -> dict[str, Any]:
    """Compare historically observed punctuality on one route, using configured BTS records."""
    route = (origin.strip().upper(), destination.strip().upper())
    if not re.fullmatch(r"[A-Z]{3}", route[0]) or not re.fullmatch(r"[A-Z]{3}", route[1]):
        raise ValueError("origin and destination must be three-letter IATA airport codes")
    records = load_history()
    codes = airline_codes or sorted({item.airline_code for item in records if (item.origin, item.destination) == route})
    if len(codes) > 20:
        raise ValueError("airline_codes cannot contain more than 20 codes")
    reports = []
    for code in dict.fromkeys(str(value).strip().upper() for value in codes):
        matching = [item for item in records if item.airline_code == code and (item.origin, item.destination) == route]
        reports.append({"airline_iata_code": code, **_route_metrics(matching)})
    available = [item for item in reports if item["status"] == "ok"]
    available.sort(key=lambda item: (-(item["on_time_rate"] or 0), item["airline_iata_code"]))
    return {"status": "ok" if available else "insufficient_data", "origin": route[0], "destination": route[1],
            "data_source": "U.S. DOT BTS Reporting Carrier On-Time Performance", "airlines": available,
            "insufficient_sample": [item for item in reports if item["status"] != "ok"],
            "message": "Comparisons include only carriers with at least 30 observations in the configured historical dataset."}


def _route_metrics(records: list[HistoricalFlight]) -> dict[str, Any]:
    if len(records) < MINIMUM_SAMPLE:
        return {"status": "insufficient_data", "sample_size": len(records), "on_time_rate": None,
                "mean_departure_delay_minutes": None}
    count = len(records)
    delayed = sum(item.departure_delay >= 15 for item in records)
    return {"status": "ok", "sample_size": count, "on_time_rate": round(1 - delayed / count, 4),
            "mean_departure_delay_minutes": round(sum(item.departure_delay for item in records) / count, 1),
            "data_through": max(item.flight_date for item in records).isoformat()}


@mcp.tool()
async def evaluate_delay_baseline() -> dict[str, Any]:
    """Evaluate the configured history baseline with chronological train/test separation."""
    return evaluate_chronologically()


async def _get_live_offer(offer_id: str) -> dict[str, object] | None:
    provider_name = os.getenv("FLIGHT_PROVIDER", "none").lower()
    if provider_name == "mock":
        return await MockFlightProvider().get_offer(offer_id)
    if provider_name != "duffel":
        return None
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError("DUFFEL_ACCESS_TOKEN is not configured")
    result = await DuffelProvider(token).confirm_price(offer_id.strip())
    offer = result.get("offer")
    return offer if isinstance(offer, dict) else None


@mcp.tool()
async def get_baggage_information(offer_id: str) -> dict[str, object]:
    """Return baggage allowances and paid baggage options reported by the provider."""
    try:
        offer = await _get_live_offer(offer_id)
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}
    if offer is None:
        return {"status": "provider_not_configured", "baggage": []}
    included: list[dict[str, object]] = []
    slices = offer.get("slices", [])
    for slice_data in slices if isinstance(slices, list) else []:
        if not isinstance(slice_data, dict):
            continue
        segments = slice_data.get("segments", [])
        for segment in segments if isinstance(segments, list) else []:
            if not isinstance(segment, dict):
                continue
            passenger_allowances = []
            segment_passengers = segment.get("passengers", [])
            for passenger in segment_passengers if isinstance(segment_passengers, list) else []:
                if isinstance(passenger, dict):
                    passenger_allowances.append({
                        "passenger_id": passenger.get("passenger_id"),
                        "baggages": passenger.get("baggages", []),
                    })
            included.append({
                "segment_id": segment.get("id"),
                "origin": segment.get("origin", {}).get("iata_code") if isinstance(segment.get("origin"), dict) else None,
                "destination": segment.get("destination", {}).get("iata_code") if isinstance(segment.get("destination"), dict) else None,
                "passengers": passenger_allowances,
            })
    available_services = offer.get("available_services", [])
    paid_options = [
        service for service in available_services
        if isinstance(service, dict) and service.get("type") == "baggage"
    ] if isinstance(available_services, list) else []
    return {
        "status": "ok",
        "provider": os.getenv("FLIGHT_PROVIDER", "duffel").lower(),
        "demo_data": bool(offer.get("demo_data")),
        **({"demo_warning": DEMO_WARNING} if offer.get("demo_data") else {}),
        "live_mode": offer.get("live_mode"),
        "included_by_segment": included,
        "additional_baggage_options": paid_options,
        "note": "Allowance data can vary by segment and passenger. Additional services are optional and may have separate prices.",
    }


@mcp.tool()
async def get_fare_rules(offer_id: str) -> dict[str, object]:
    """Report provider-supplied change and refund conditions without inferring unknown rules."""
    try:
        offer = await _get_live_offer(offer_id)
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}
    if offer is None:
        return {"status": "provider_not_configured", "conditions": None}
    conditions = offer.get("conditions")
    conditions = conditions if isinstance(conditions, dict) else None
    return {
        "status": "ok",
        "provider": os.getenv("FLIGHT_PROVIDER", "duffel").lower(),
        "demo_data": bool(offer.get("demo_data")),
        **({"demo_warning": DEMO_WARNING} if offer.get("demo_data") else {}),
        "live_mode": offer.get("live_mode"),
        "conditions": conditions,
        "note": "Conditions apply before departure and may be null when the airline/provider has no data. Null does not mean allowed or disallowed.",
    }


@mcp.tool()
async def search_airports(query: str) -> dict[str, object]:
    """Search airport and city names, using live Places or bundled reference data."""
    query = query.strip()
    if not query:
        raise ValueError("query cannot be empty")
    if len(query) > 120:
        raise ValueError("query must be 120 characters or fewer")
    if os.getenv("FLIGHT_PROVIDER", "none").lower() == "mock":
        return {"status": "ok", "provider": "mock", "demo_data": True,
                "demo_warning": DEMO_WARNING, "airports": await MockFlightProvider().search_airports(query)}
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel":
        return {"status": "ok", "provider": "bundled-reference", "reference_data": True,
                "airports": search_reference_airports(query),
                "message": "Airport directory only; live flight search still requires a configured provider."}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "ok", "provider": "bundled-reference", "reference_data": True,
                "airports": search_reference_airports(query),
                "message": "Duffel is not configured; showing airport reference data only."}
    try:
        airports = await DuffelProvider(token).search_airports(query)
        return {"status": "ok", "provider": "duffel", "airports": airports}
    except ProviderError as exc:
        return {"status": "provider_error", "airports": [], "message": str(exc)}


@mcp.tool()
async def get_airport_details(airport_id: str) -> dict[str, object]:
    """Retrieve airport details from the configured provider or reference directory."""
    if os.getenv("FLIGHT_PROVIDER", "none").lower() == "mock":
        try:
            return {"status": "ok", "provider": "mock", "demo_data": True, "demo_warning": DEMO_WARNING,
                    "airport": await MockFlightProvider().get_airport_details(airport_id.strip())}
        except ValueError as exc:
            return {"status": "provider_error", "message": str(exc)}
    if os.getenv("FLIGHT_PROVIDER", "none").lower() != "duffel":
        airport = get_reference_airport(airport_id)
        if airport is None:
            return {"status": "not_found", "provider": "bundled-reference", "message": "Airport is not in the bundled reference directory."}
        return {"status": "ok", "provider": "bundled-reference", "reference_data": True, "airport": airport}
    token = os.getenv("DUFFEL_ACCESS_TOKEN", "").strip()
    if not token:
        airport = get_reference_airport(airport_id)
        if airport is None:
            return {"status": "not_found", "provider": "bundled-reference", "message": "Airport is not in the bundled reference directory."}
        return {"status": "ok", "provider": "bundled-reference", "reference_data": True, "airport": airport}
    try:
        airport = await DuffelProvider(token).get_airport_details(airport_id.strip())
        return {"status": "ok", "provider": "duffel", "airport": airport}
    except (ProviderError, ValueError) as exc:
        return {"status": "provider_error", "message": str(exc)}


@mcp.resource("enchant://documentation")
def documentation() -> str:
    """Describe the current server capabilities and data limitations."""
    return (
        "ENCHANT is an early-stage flight discovery MCP server. Duffel flight search, offer "
        "comparison and price refresh are available when configured with credentials. Eligible "
        "offers may be held after explicit confirmation; hold orders are unpaid and do not issue tickets. "
        "Cancellation requires a separate provider quote and confirmation. Historical delay baselines need a "
        "BTS on-time CSV; live status and weather are optional separately configured services."
    )


@mcp.resource("enchant://flight-search-guide")
def flight_search_guide() -> str:
    """Explain search inputs, provider currency behavior, and result provenance."""
    return (
        "Use search_airports to resolve a city or airport to a provider-backed IATA code, then call "
        "search_flights with ISO dates, adult count, optional child ages, cabin class, and stop limit. "
        "Duffel offer totals use the account's configured currency; inspect each total_currency. "
        "Never infer missing baggage or fare conditions. Use compare_flights with the returned "
        "offer_request_id and confirm_flight_price before the traveller decides."
    )


@mcp.resource("enchant://delay-prediction-guide")
def delay_prediction_guide() -> str:
    """Document delay data sources, the baseline and its limits."""
    return (
        "Delay estimates use the BTS Reporting Carrier On-Time Performance CSV configured with "
        "ON_TIME_PERFORMANCE_CSV. The baseline uses only observations dated before the scheduled flight, "
        "requires at least 30 relevant flights, and reports the sample mean plus the fraction with departure "
        "delay >=15 minutes. Confidence reflects sample count only. It is not a trained machine-learning model. "
        "BTS coverage is limited to reporting U.S. carriers/routes. Weather context requires an Open-Meteo "
        "customer key; current flight status requires FlightAware AeroAPI credentials and may incur usage fees. "
        "Missing data returns unavailable rather than a fabricated estimate."
    )


@mcp.resource("enchant://booking-workflow")
def booking_workflow() -> str:
    """Document the mandatory safe hold booking sequence."""
    return (
        "Required sequence: search; compare; select; revalidate; prepare the eligible hold with "
        "validated passenger details; show the complete itinerary, total, currency, passenger names, "
        "and deadline; receive explicit confirmation; create the hold once; verify with the provider. "
        "A hold is unpaid and does not issue a ticket. Instant payment is not available. Cancellation "
        "requires a provider quote followed by separate explicit confirmation. Never claim success "
        "without provider verification."
    )


@mcp.resource("enchant://provider-capabilities")
def provider_capabilities() -> str:
    """Summarize configured provider operations and their current limitations."""
    if os.getenv("FLIGHT_PROVIDER", "none").lower() == "duffel" and os.getenv("DUFFEL_ACCESS_TOKEN", "").strip():
        return "Duffel is configured for live flight search, airport/city suggestions, comparison, offer details, baggage and fare condition lookup, and price refresh. Eligible deferred-payment offers can be held after explicit confirmation. Cancellation quotes and separately confirmed cancellations are available. Delay history, flight status, and weather each require their separately documented data sources. Instant payment and ticket issuance are not implemented."
    return "No live flight inventory provider is configured. Search returns no live offers. Booking and cancellation require provider credentials. Delay predictions are returned only when a qualifying historical dataset is configured."


@mcp.resource("enchant://cabin-classes")
def cabin_classes() -> str:
    """List supported Duffel cabin class identifiers."""
    return "Supported cabin classes: economy, premium_economy, business, first. Provider availability varies by itinerary."


@mcp.resource("enchant://supported-airports")
def supported_airports() -> str:
    """Explain the dynamic nature of provider airport availability."""
    return "Airport and city suggestions use live provider Places data when configured. Without provider credentials, search_airports uses a small bundled reference directory for known airport names and IATA codes. Reference entries are not flight inventory and do not imply route availability."


@mcp.prompt()
def find_cheapest_flight(origin: str, destination: str, departure_date: str) -> str:
    """Prepare a request for the cheapest available flight."""
    return (
        f"Search for flights from {origin} to {destination} departing {departure_date}. "
        "Use only live provider offers, compare total prices and journey times, and state clearly "
        "if live inventory is unavailable. Do not book anything."
    )


@mcp.prompt()
def find_fastest_flight(origin: str, destination: str, departure_date: str) -> str:
    """Search for the fastest provider-backed flight options."""
    return f"Search {origin} to {destination} on {departure_date}; compare total journey duration and stops using provider data. Do not book."


@mcp.prompt()
def compare_airlines(origin: str, destination: str, departure_date: str, airlines: str) -> str:
    """Compare named airlines using available offers."""
    return f"Search {origin} to {destination} on {departure_date} and compare available offers for {airlines}. Use operating carrier names and actual totals; say when an airline has no returned offer."


@mcp.prompt()
def plan_round_trip(origin: str, destination: str, departure_date: str, return_date: str) -> str:
    """Prepare a round trip search and comparison."""
    return f"Search a round trip from {origin} to {destination}, departing {departure_date} and returning {return_date}. Compare actual provider totals and itinerary details. Do not book."


@mcp.prompt()
def find_checked_baggage_flight(origin: str, destination: str, departure_date: str) -> str:
    """Find options with provider-reported checked baggage."""
    return f"Search {origin} to {destination} on {departure_date}. Inspect provider baggage allowances for each offer and distinguish included baggage from paid add-ons. Do not assume unknown allowances are included."


@mcp.prompt()
def find_refundable_flight(origin: str, destination: str, departure_date: str) -> str:
    """Find offers with explicit provider refund conditions."""
    return f"Search {origin} to {destination} on {departure_date}. Use get_fare_rules and only call an offer refundable if the provider explicitly reports refund_before_departure.allowed=true. Explain penalties and unknown rules."


@mcp.prompt()
def plan_family_trip(origin: str, destination: str, departure_date: str, adults: int, children_ages: str) -> str:
    """Search a family itinerary with child ages supplied."""
    return f"Find flights from {origin} to {destination} on {departure_date} for {adults} adults and children aged {children_ages}. Use provider fares only; compare baggage and duration where data exists. Do not book."


@mcp.prompt()
def minimize_layovers(origin: str, destination: str, departure_date: str) -> str:
    """Prioritize itineraries with the fewest stops."""
    return f"Search {origin} to {destination} on {departure_date}, prioritizing nonstop routes and then the fewest stops. Use actual provider itineraries and do not book."


def main() -> None:
    transport = os.getenv("MCP_TRANSPORT", "stdio").lower()
    if transport not in {"stdio", "streamable-http"}:
        raise SystemExit("MCP_TRANSPORT must be 'stdio' or 'streamable-http'")
    if transport == "streamable-http":
        configured_host = os.getenv("MCP_HOST", "127.0.0.1").strip("[]").lower()
        try:
            is_loopback = ipaddress.ip_address(configured_host).is_loopback
        except ValueError:
            is_loopback = configured_host == "localhost"
        if not is_loopback:
            raise SystemExit("Unauthenticated Streamable HTTP is restricted to loopback. Public binding is disabled until HTTP authentication is configured.")
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
