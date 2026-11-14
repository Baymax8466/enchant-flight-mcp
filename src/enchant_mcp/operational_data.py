"""Opt-in live status and weather adapters; never create fallback operational facts."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx


class OperationalDataError(RuntimeError):
    """Sanitized failure from an optional flight-status or weather source."""


class FlightAwareAeroAPI:
    """FlightAware AeroAPI adapter. Requests are opt-in and may be billable."""

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        if not api_key.strip():
            raise ValueError("FlightAware API key cannot be empty")
        self._api_key = api_key
        self._client = client

    async def get_status(self, ident: str, flight_date: date, origin: str = "", destination: str = "",
                         scheduled_departure: str | None = None) -> dict[str, Any]:
        normalized_ident = ident.strip().upper()
        if not re.fullmatch(r"[A-Z0-9-]{2,12}", normalized_ident):
            raise ValueError("flight ident must contain 2 to 12 letters, digits, or hyphens")
        target_time = _parse_time(scheduled_departure) if scheduled_departure else None
        if scheduled_departure and target_time is None:
            raise ValueError("scheduled_departure must be an ISO-8601 timestamp")
        start = datetime.combine(flight_date - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        end = datetime.combine(flight_date + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc)
        headers = {"x-apikey": self._api_key, "Accept": "application/json"}
        params: dict[str, str | int] = {"start": start.isoformat(), "end": end.isoformat(), "max_pages": 1}
        try:
            if self._client:
                response = await self._client.get(f"/flights/{quote(normalized_ident, safe='')}", headers=headers, params=params)
            else:
                async with httpx.AsyncClient(base_url="https://aeroapi.flightaware.com/aeroapi", timeout=20.0) as client:
                    response = await client.get(f"/flights/{quote(normalized_ident, safe='')}", headers=headers, params=params)
            if response.status_code in (401, 403):
                raise OperationalDataError("FlightAware rejected the configured credentials or account access.")
            if response.status_code == 429:
                raise OperationalDataError("FlightAware rate limit or account quota was reached.")
            if response.status_code >= 500:
                raise OperationalDataError("FlightAware is temporarily unavailable.")
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise OperationalDataError("Flight status lookup timed out.") from exc
        except httpx.HTTPStatusError as exc:
            raise OperationalDataError(f"Flight status lookup failed with HTTP {exc.response.status_code}.") from exc
        except httpx.RequestError as exc:
            raise OperationalDataError("Could not connect to FlightAware.") from exc
        except ValueError as exc:
            if isinstance(exc, OperationalDataError):
                raise
            raise OperationalDataError("FlightAware returned invalid JSON.") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("flights"), list):
            raise OperationalDataError("FlightAware returned an unexpected response format.")
        candidates = []
        for item in payload["flights"]:
            if not isinstance(item, dict):
                continue
            scheduled = _parse_time(item.get("scheduled_out"))
            if scheduled is None:
                continue
            if target_time is not None:
                reference = target_time if target_time.tzinfo else target_time.replace(tzinfo=timezone.utc)
                if abs((scheduled - reference).total_seconds()) > 12 * 3600:
                    continue
            elif scheduled.date() != flight_date:
                continue
            item_origin = _airport_code(item.get("origin"))
            item_destination = _airport_code(item.get("destination"))
            if origin and item_origin and item_origin != origin.upper():
                continue
            if destination and item_destination and item_destination != destination.upper():
                continue
            candidates.append(item)
        if not candidates:
            return {"status": "not_found", "provider": "flightaware", "ident": normalized_ident,
                    "flight_date": flight_date.isoformat(), "message": "No matching flight status was returned."}
        if target_time is not None:
            reference = target_time if target_time.tzinfo else target_time.replace(tzinfo=timezone.utc)
            def time_difference(flight: dict[str, Any]) -> float:
                scheduled = _parse_time(flight.get("scheduled_out"))
                return abs((scheduled - reference).total_seconds()) if scheduled is not None else float("inf")

            candidates.sort(key=time_difference)
        item = candidates[0]
        scheduled_out = item.get("scheduled_out")
        estimated_out = item.get("estimated_out")
        actual_out = item.get("actual_out")
        scheduled_in = item.get("scheduled_in")
        estimated_in = item.get("estimated_in")
        actual_in = item.get("actual_in")
        return {
            "status": "ok", "provider": "flightaware", "data_timestamp": datetime.now(timezone.utc).isoformat(),
            "flight": {
                "ident": item.get("ident_iata") or item.get("ident") or normalized_ident,
                "flight_id": item.get("fa_flight_id"), "operational_status": item.get("status"),
                "cancelled": item.get("cancelled"), "origin": _airport_code(item.get("origin")),
                "destination": _airport_code(item.get("destination")), "aircraft_type": item.get("aircraft_type"),
                "scheduled_departure": scheduled_out, "estimated_departure": estimated_out,
                "actual_departure": actual_out, "departure_delay_minutes": _delay_minutes(actual_out or estimated_out, scheduled_out),
                "scheduled_arrival": scheduled_in, "estimated_arrival": estimated_in,
                "actual_arrival": actual_in, "arrival_delay_minutes": _delay_minutes(actual_in or estimated_in, scheduled_in),
            },
            "data_sources": ["FlightAware AeroAPI"],
            "limitations": ["Status availability and history depend on FlightAware coverage and account entitlement."],
        }


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _airport_code(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    for key in ("code_iata", "code", "iata"):
        code = value.get(key)
        if isinstance(code, str) and 3 <= len(code) <= 4:
            return code.upper()
    return None


def _delay_minutes(actual_or_estimated: object, scheduled: object) -> int | None:
    actual = _parse_time(actual_or_estimated)
    planned = _parse_time(scheduled)
    if actual is None or planned is None:
        return None
    return round((actual - planned).total_seconds() / 60)


class OpenMeteoCustomerAPI:
    """Commercial Open-Meteo customer API connector (requires customer license/key)."""

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        if not api_key.strip():
            raise ValueError("Open-Meteo API key cannot be empty")
        self._api_key = api_key
        self._client = client

    async def get_impact(self, latitude: float, longitude: float, scheduled_at: str) -> dict[str, Any]:
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ValueError("latitude and longitude are outside valid ranges")
        target = _parse_time(scheduled_at)
        if target is None:
            raise ValueError("scheduled_at must be an ISO-8601 timestamp")
        now = datetime.now(timezone.utc)
        if target < now or target > now + timedelta(days=16):
            return {"status": "unavailable", "provider": "open-meteo",
                    "message": "Weather forecasts are only available for current or future times up to 16 days ahead."}
        params: dict[str, str | int | float] = {
            "latitude": latitude, "longitude": longitude, "hourly": "precipitation,precipitation_probability,wind_speed_10m,wind_gusts_10m,visibility,weather_code",
            "forecast_days": min(16, max(1, (target.date() - now.date()).days + 1)),
            "timezone": "auto", "timeformat": "iso8601", "apikey": self._api_key,
        }
        try:
            if self._client:
                response = await self._client.get("/v1/forecast", params=params)
            else:
                async with httpx.AsyncClient(base_url="https://customer-api.open-meteo.com", timeout=15.0) as client:
                    response = await client.get("/v1/forecast", params=params)
            if response.status_code in (401, 403):
                raise OperationalDataError("Open-Meteo rejected the configured customer API key.")
            if response.status_code == 429:
                raise OperationalDataError("Open-Meteo customer API quota was reached.")
            if response.status_code >= 500:
                raise OperationalDataError("Open-Meteo is temporarily unavailable.")
            response.raise_for_status()
            payload = response.json()
        except httpx.TimeoutException as exc:
            raise OperationalDataError("Weather forecast lookup timed out.") from exc
        except httpx.HTTPStatusError as exc:
            raise OperationalDataError(f"Weather forecast lookup failed with HTTP {exc.response.status_code}.") from exc
        except httpx.RequestError as exc:
            raise OperationalDataError("Could not connect to Open-Meteo.") from exc
        except ValueError as exc:
            if isinstance(exc, OperationalDataError):
                raise
            raise OperationalDataError("Open-Meteo returned invalid JSON.") from exc
        hourly = payload.get("hourly") if isinstance(payload, dict) else None
        if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
            raise OperationalDataError("Open-Meteo returned an unexpected forecast format.")
        zone: tzinfo = timezone.utc
        try:
            zone = ZoneInfo(str(payload.get("timezone", "UTC")))
        except ZoneInfoNotFoundError:
            zone = timezone.utc
        local_target = target.astimezone(zone)
        target_hour = local_target.strftime("%Y-%m-%dT%H:00")
        times = hourly["time"]
        index = next((idx for idx, timestamp in enumerate(times) if str(timestamp).startswith(target_hour)), None)
        if index is None:
            return {"status": "unavailable", "provider": "open-meteo", "message": "No forecast hour was returned for the scheduled time."}
        values = {name: hourly.get(name, [None] * len(times))[index]
                  for name in ("precipitation", "precipitation_probability", "wind_speed_10m", "wind_gusts_10m", "visibility", "weather_code")}
        factors = []
        if isinstance(values["precipitation"], (int, float)) and values["precipitation"] >= 5:
            factors.append("Forecast heavy precipitation at the airport location")
        if isinstance(values["wind_speed_10m"], (int, float)) and values["wind_speed_10m"] >= 50:
            factors.append("Forecast strong winds at the airport location")
        if isinstance(values["visibility"], (int, float)) and values["visibility"] < 1000:
            factors.append("Forecast low visibility at the airport location")
        if values["weather_code"] in (95, 96, 99):
            factors.append("Forecast thunderstorm conditions at the airport location")
        return {
            "status": "ok", "provider": "open-meteo", "forecast_for": str(times[index]),
            "data_timestamp": datetime.now(timezone.utc).isoformat(), "weather": values,
            "potential_operational_factors": factors,
            "data_sources": ["Open-Meteo customer Forecast API"],
            "attribution": "Weather data by Open-Meteo.com (CC BY 4.0).",
            "limitations": ["Airport point coordinates are an approximation of local weather.",
                            "Weather observations are not themselves a calibrated flight-delay prediction."],
        }
