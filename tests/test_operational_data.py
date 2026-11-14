from datetime import datetime, timedelta, timezone

import httpx
import pytest

from enchant_mcp.operational_data import FlightAwareAeroAPI, OpenMeteoCustomerAPI, OperationalDataError


@pytest.mark.asyncio
async def test_flightaware_status_normalizes_schedule_actuals_and_route():
    scheduled = datetime.now(timezone.utc) + timedelta(days=15)
    planned_out = scheduled.replace(minute=0, second=0, microsecond=0)
    planned_in = planned_out + timedelta(hours=2)
    actual_out = planned_out + timedelta(minutes=24)
    body = {"flights": [{
        "ident": "AIC101", "ident_iata": "AI101", "fa_flight_id": "FA1", "status": "Scheduled",
        "origin": {"code_iata": "DEL"}, "destination": {"code_iata": "BOM"},
        "scheduled_out": planned_out.isoformat(), "estimated_out": actual_out.isoformat(), "actual_out": None,
        "scheduled_in": planned_in.isoformat(), "estimated_in": None, "actual_in": None,
    }]}

    def handler(request):
        assert request.url.path.endswith("/flights/AIC101")
        assert request.headers["x-apikey"] == "secret-test-key"
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient(base_url="https://aeroapi.flightaware.com/aeroapi", transport=httpx.MockTransport(handler))
    result = await FlightAwareAeroAPI("secret-test-key", client=client).get_status(
        "AIC101", planned_out.date(), "DEL", "BOM", planned_out.isoformat()
    )
    await client.aclose()
    assert result["status"] == "ok"
    assert result["flight"]["ident"] == "AI101"
    assert result["flight"]["departure_delay_minutes"] == 24
    assert result["flight"]["arrival_delay_minutes"] is None


@pytest.mark.asyncio
async def test_flightaware_auth_failure_is_sanitized():
    client = httpx.AsyncClient(base_url="https://aeroapi.flightaware.com/aeroapi", transport=httpx.MockTransport(
        lambda request: httpx.Response(401, text="secret should not appear")
    ))
    with pytest.raises(OperationalDataError, match="rejected") as error:
        await FlightAwareAeroAPI("secret-test-key", client=client).get_status(
            "AI101", datetime.now(timezone.utc).date()
        )
    await client.aclose()
    assert "secret" not in str(error.value)


@pytest.mark.asyncio
async def test_open_meteo_customer_forecast_returns_observed_fields_and_separate_weather_context():
    target = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(hours=3)
    timestamp = target.strftime("%Y-%m-%dT%H:00")

    def handler(request):
        assert request.url.path == "/v1/forecast"
        assert request.url.params["apikey"] == "test-customer-key"
        return httpx.Response(200, json={
            "timezone": "UTC",
            "hourly": {
                "time": [timestamp], "precipitation": [8.0], "precipitation_probability": [90],
                "wind_speed_10m": [55.0], "wind_gusts_10m": [70.0], "visibility": [500.0], "weather_code": [95],
            },
        })

    client = httpx.AsyncClient(base_url="https://customer-api.open-meteo.com", transport=httpx.MockTransport(handler))
    result = await OpenMeteoCustomerAPI("test-customer-key", client=client).get_impact(28.5562, 77.1, target.isoformat())
    await client.aclose()
    assert result["status"] == "ok"
    assert result["weather"]["precipitation"] == 8.0
    assert len(result["potential_operational_factors"]) == 4
    assert "Open-Meteo" in result["attribution"]
    assert any("not themselves a calibrated" in item for item in result["limitations"])


@pytest.mark.asyncio
async def test_open_meteo_does_not_make_request_for_time_outside_forecast_window():
    client = httpx.AsyncClient(base_url="https://customer-api.open-meteo.com", transport=httpx.MockTransport(
        lambda request: pytest.fail("no request should be made outside the forecast window")
    ))
    result = await OpenMeteoCustomerAPI("test-customer-key", client=client).get_impact(
        0, 0, (datetime.now(timezone.utc) + timedelta(days=17)).isoformat()
    )
    await client.aclose()
    assert result["status"] == "unavailable"
