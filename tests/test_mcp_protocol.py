import os
import socket
import sys
import asyncio

import pytest
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
import enchant_mcp.server as server
from enchant_mcp.server import main, mcp


@pytest.mark.asyncio
async def test_stdio_protocol_discovery_and_no_provider_search():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "enchant_mcp.server"],
        env={**os.environ, "FLIGHT_PROVIDER": "none", "DUFFEL_ACCESS_TOKEN": "", "ENCHANT_FARE_DB": ":memory:"},
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} >= {
                "search_flights", "search_airports", "get_airport_details", "confirm_flight_price", "compare_flights",
                "get_flight_details", "get_baggage_information", "get_fare_rules",
                "prepare_booking", "confirm_booking", "get_booking_details",
                "get_cancellation_quote", "cancel_booking",
                "get_flight_status", "predict_flight_delay", "get_airline_performance",
                "get_route_punctuality", "get_weather_impact", "compare_flight_reliability",
                "evaluate_delay_baseline", "rank_flights", "get_fare_forecast", "monitor_fare",
                "find_disruption_alternatives", "simulate_flight_scenarios",
            }
            resources = await session.list_resources()
            assert {"enchant://documentation", "enchant://flight-search-guide", "enchant://delay-prediction-guide", "enchant://booking-workflow", "enchant://provider-capabilities",
                    "enchant://cabin-classes", "enchant://supported-airports"} <= {
                str(resource.uri) for resource in resources.resources
            }
            prompts = await session.list_prompts()
            assert {"find_cheapest_flight", "find_fastest_flight", "compare_airlines", "plan_round_trip",
                    "find_checked_baggage_flight", "find_refundable_flight", "plan_family_trip",
                    "minimize_layovers"} <= {prompt.name for prompt in prompts.prompts}
            result = await session.call_tool(
                "search_flights",
                {"origin": "DEL", "destination": "LHR", "departure_date": "2027-01-10"},
            )
            assert not result.isError
            assert result.structuredContent["status"] == "provider_not_configured"
            prediction = await session.call_tool("predict_flight_delay", {
                "flight_number": "AI101", "airline_code": "AI", "origin": "DEL", "destination": "LHR",
                "scheduled_departure": "2027-05-10T10:00:00+05:30",
            })
            assert prediction.structuredContent["status"] == "unavailable"
            assert prediction.structuredContent["delay_probability"] is None
            status = await session.call_tool("get_flight_status", {
                "flight_number": "AI101", "scheduled_departure": "2027-05-10T10:00:00+05:30"
            })
            assert status.structuredContent["status"] == "not_configured"
            ranking = await session.call_tool("rank_flights", {"offers": [
                {"offer_id": "A", "price": 100, "currency": "USD", "duration_minutes": 120, "stops": 0},
                {"offer_id": "B", "price": 200, "currency": "USD", "duration_minutes": 180, "stops": 1},
            ], "preference": "cheapest"})
            assert ranking.structuredContent["ranked_offers"][0]["offer_id"] == "A"
            forecast = await session.call_tool("get_fare_forecast", {
                "origin": "DEL", "destination": "LHR", "departure_date": "2099-01-10", "currency": "USD"
            })
            assert forecast.structuredContent["status"] == "insufficient_data"


@pytest.mark.asyncio
async def test_streamable_http_protocol_initialization_and_tool_call():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "FLIGHT_PROVIDER": "none",
        "DUFFEL_ACCESS_TOKEN": "",
        "MCP_TRANSPORT": "streamable-http",
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(port),
        "ENCHANT_FARE_DB": ":memory:",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "enchant_mcp.server",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
    )
    try:
        last_error = None
        for _ in range(40):
            if process.returncode is not None:
                raise AssertionError("MCP HTTP server exited before becoming ready")
            try:
                async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert "search_flights" in {tool.name for tool in tools.tools}
                        result = await session.call_tool(
                            "search_flights",
                            {"origin": "DEL", "destination": "LHR", "departure_date": "2027-01-10"},
                        )
                        assert result.structuredContent["status"] == "provider_not_configured"
                        return
            except Exception as exc:
                last_error = exc
                await asyncio.sleep(0.1)
        raise AssertionError(f"MCP Streamable HTTP protocol check failed: {last_error}")
    finally:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


@pytest.mark.asyncio
async def test_website_and_search_api_are_served_by_http_app(monkeypatch):
    monkeypatch.setenv("FLIGHT_PROVIDER", "none")
    monkeypatch.setenv("ON_TIME_PERFORMANCE_CSV", "")
    monkeypatch.setenv("FLIGHTAWARE_API_KEY", "")
    monkeypatch.setenv("OPEN_METEO_API_KEY", "")
    monkeypatch.setenv("ENCHANT_FARE_DB", ":memory:")
    app = mcp.streamable_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://enchant.test") as client:
        page = await client.get("/")
        assert page.status_code == 200
        assert "Your next journey" in page.text
        assert 'href="assets/site.css"' in page.text
        assert 'src="assets/site.js"' in page.text
        assets = await client.get("/assets/site.js")
        assert assets.status_code == 200
        assert (await client.get("/assets/favicon.svg")).status_code == 200
        status = await client.get("/api/status")
        assert status.json()["live_search_enabled"] is False
        assert status.json()["flight_status_configured"] is False
        rank = await client.post("/api/flights/rank", json={"preference": "cheapest", "offers": [
            {"offer_id": "one", "price": 10, "currency": "USD", "duration_minutes": 80, "stops": 0},
            {"offer_id": "two", "price": 20, "currency": "USD", "duration_minutes": 90, "stops": 1},
        ]})
        assert rank.json()["ranked_offers"][0]["offer_id"] == "one"
        forecast = await client.post("/api/fare-forecast", json={
            "origin": "DEL", "destination": "LHR", "departure_date": "2099-01-10", "currency": "USD",
        })
        assert forecast.json()["status"] == "insufficient_data"
        monkeypatch.setenv("FLIGHT_PROVIDER", "duffel")
        monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_test_test-fixture")
        sandbox_status = await client.get("/api/status")
        assert sandbox_status.json()["provider_mode"] == "test"
        assert "duffel_test_test-fixture" not in sandbox_status.text
        monkeypatch.setenv("FLIGHT_PROVIDER", "none")
        monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "")
        response = await client.post("/api/flights/search", json={
            "origin": "DEL", "destination": "LHR", "departure_date": "2027-01-10",
            "adults": 1, "infant_ages": [1],
        })
        assert response.status_code == 200
        assert response.json()["status"] == "provider_not_configured"
        invalid = await client.post("/api/flights/search", json={"origin": "Delhi"})
        assert invalid.status_code == 400
        same_airport = await client.post("/api/flights/search", json={
            "origin": "DEL", "destination": "DEL", "departure_date": "2027-01-10"
        })
        assert same_airport.status_code == 400
        reference_airports = await client.post("/api/airports/search", json={"query": "London"})
        assert reference_airports.json()["status"] == "ok"
        assert reference_airports.json()["reference_data"] is True
        assert {airport["iata_code"] for airport in reference_airports.json()["airports"]} == {
            "LHR", "LGW", "STN", "LTN", "LCY"
        }
        city_search = await client.post("/api/airports/search", json={"query": "Bengaluru"})
        assert [airport["iata_code"] for airport in city_search.json()["airports"]] == ["BLR"]
        no_prediction = await client.post("/api/flights/delay-prediction", json={
            "flight_number": "AI101", "airline_code": "AI", "origin": "DEL", "destination": "LHR",
            "scheduled_departure": "2027-05-10T10:00:00+05:30",
        })
        assert no_prediction.json()["status"] == "unavailable"
        assert no_prediction.json()["delay_probability"] is None
        monkeypatch.setenv("FLIGHT_PROVIDER", "mock")
        demo_airports = await client.post("/api/airports/search", json={"query": "London"})
        assert demo_airports.json()["demo_data"] is True
        assert {airport["iata_code"] for airport in demo_airports.json()["airports"]} == {
            "LHR", "LGW", "STN", "LTN", "LCY"
        }


@pytest.mark.asyncio
async def test_empty_provider_comparison_returns_actionable_no_offers_status(monkeypatch):
    monkeypatch.setenv("FLIGHT_PROVIDER", "duffel")
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "duffel_test_fixture")

    class EmptyDuffel:
        def __init__(self, token):
            assert token == "duffel_test_fixture"

        async def get_offer_request(self, offer_request_id):
            assert offer_request_id == "orq_test"
            return {"offers": [], "live_mode": False}

    monkeypatch.setattr(server, "DuffelProvider", EmptyDuffel)
    transport = httpx.ASGITransport(app=mcp.streamable_http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://enchant.test") as client:
        response = await client.post("/api/flights/compare", json={"offer_request_id": "orq_test"})
    assert response.status_code == 200
    assert response.json()["status"] == "no_offers"
    assert "fresh search" in response.json()["message"]


def test_http_transport_refuses_public_host_binding(monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    with pytest.raises(SystemExit, match="restricted to loopback"):
        main()
