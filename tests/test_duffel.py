import httpx
import pytest

from enchant_mcp.providers.base import FlightSearch
from enchant_mcp.providers.duffel import DuffelProvider, ProviderError
from enchant_mcp.services import compare_offers


def query(max_stops=None):
    return FlightSearch(
        origin="DEL",
        destination="LHR",
        departure_date="2027-01-10",
        return_date="2027-01-20",
        adults=1,
        children_ages=(8,),
        cabin_class="economy",
        currency="INR",
        max_stops=max_stops,
        infant_ages=(1,),
    )


@pytest.mark.asyncio
async def test_search_uses_documented_payload_and_filters_stops():
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "orq_test",
                    "live_mode": False,
                    "offers": [
                        {"id": "off_direct", "slices": [{"segments": [{}]}]},
                        {"id": "off_stop", "slices": [{"segments": [{}, {}]}]},
                    ],
                }
            },
        )

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    result = await DuffelProvider("test-secret", client=client).search(query(max_stops=0))
    await client.aclose()
    assert result["status"] == "ok"
    assert result["live_mode"] is False
    assert [offer["id"] for offer in result["offers"]] == ["off_direct"]
    assert seen["request"].headers["authorization"] == "Bearer test-secret"
    body = __import__("json").loads(seen["request"].content)
    assert body["data"]["slices"] == [
        {"origin": "DEL", "destination": "LHR", "departure_date": "2027-01-10"},
        {"origin": "LHR", "destination": "DEL", "departure_date": "2027-01-20"},
    ]
    assert body["data"]["passengers"] == [{"type": "adult"}, {"age": 8}, {"age": 1}]
    assert body["data"]["max_connections"] == 0


@pytest.mark.asyncio
async def test_price_refresh_uses_offer_endpoint():
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == "/air/offers/off_test"
        return httpx.Response(200, json={"data": {"id": "off_test", "total_amount": "12.00"}})

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    result = await DuffelProvider("test-secret", client=client).confirm_price("off_test")
    await client.aclose()
    assert result["offer"]["total_amount"] == "12.00"


@pytest.mark.asyncio
async def test_invalid_offer_id_never_calls_provider():
    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(
        lambda request: pytest.fail("request should not be made")
    ))
    with pytest.raises(ValueError, match="Duffel offer identifier"):
        await DuffelProvider("test-secret", client=client).confirm_price("not-an-offer")
    await client.aclose()


@pytest.mark.asyncio
async def test_airport_search_uses_live_places_suggestions():
    def handler(request):
        assert request.url.path == "/places/suggestions"
        assert request.url.params["query"] == "Heathrow"
        return httpx.Response(200, json={"data": [
            {"type": "airport", "name": "Heathrow", "city_name": "London", "iata_code": "LHR"},
            {"type": "country", "name": "United Kingdom"},
        ]})

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    result = await DuffelProvider("test-secret", client=client).search_airports("Heathrow")
    await client.aclose()
    assert result == [{
        "id": None, "type": "airport", "name": "Heathrow", "city": "London", "country_code": None,
        "iata_code": "LHR", "icao_code": None, "time_zone": None, "latitude": None,
        "longitude": None,
    }]


@pytest.mark.asyncio
async def test_city_place_is_expanded_to_selectable_airports():
    def handler(request):
        assert request.url.params["query"] == "London"
        return httpx.Response(200, json={"data": [{
            "type": "city", "name": "London", "city_name": "London", "iata_country_code": "GB",
            "airports": [
                {"id": "arp_lhr_gb", "name": "Heathrow", "iata_code": "LHR", "iata_country_code": "GB"},
                {"id": "arp_lgw_gb", "name": "Gatwick", "iata_code": "LGW", "iata_country_code": "GB"},
            ],
        }]})

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    result = await DuffelProvider("test-secret", client=client).search_airports("London")
    await client.aclose()
    assert [(item["iata_code"], item["name"], item["city"], item["country_code"]) for item in result] == [
        ("LHR", "Heathrow", "London", "GB"), ("LGW", "Gatwick", "London", "GB")
    ]


@pytest.mark.asyncio
async def test_airport_details_use_documented_airport_endpoint():
    def handler(request):
        assert request.url.path == "/air/airports/arp_lhr_gb"
        return httpx.Response(200, json={"data": {"id": "arp_lhr_gb", "iata_code": "LHR", "time_zone": "Europe/London"}})

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    result = await DuffelProvider("test-secret", client=client).get_airport_details("arp_lhr_gb")
    await client.aclose()
    assert result["iata_code"] == "LHR"


@pytest.mark.asyncio
async def test_hold_order_and_cancellation_requests_use_documented_endpoints():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/air/orders":
            return httpx.Response(201, json={"data": {"id": "ord_test"}})
        if request.url.path == "/air/orders/ord_test":
            return httpx.Response(200, json={"data": {"id": "ord_test", "available_actions": ["cancel"]}})
        if request.url.path == "/air/order_cancellations":
            return httpx.Response(201, json={"data": {"id": "ore_test", "refund_amount": "12.00"}})
        if request.url.path == "/air/order_cancellations/ore_test":
            return httpx.Response(200, json={"data": {"id": "ore_test", "refund_amount": "12.00"}})
        if request.url.path.endswith("/actions/confirm"):
            return httpx.Response(200, json={"data": {"id": "ore_test", "confirmed_at": "2027-01-01T00:00:00Z"}})
        raise AssertionError(f"unexpected path {request.url.path}")

    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(handler))
    provider = DuffelProvider("test-secret", client=client)
    await provider.create_hold_order("off_test", [{"id": "pas_test", "given_name": "A"}])
    await provider.get_order("ord_test")
    await provider.create_cancellation_quote("ord_test")
    await provider.get_cancellation_quote("ore_test")
    await provider.confirm_cancellation("ore_test")
    await client.aclose()
    create_body = __import__("json").loads(requests[0].content)
    assert create_body["data"]["type"] == "hold"
    assert "payments" not in create_body["data"]
    assert requests[2].url.path == "/air/order_cancellations"
    assert requests[-1].url.path == "/air/order_cancellations/ore_test/actions/confirm"


@pytest.mark.asyncio
async def test_provider_failure_does_not_become_success():
    client = httpx.AsyncClient(base_url="https://api.duffel.com", transport=httpx.MockTransport(
        lambda request: httpx.Response(503)
    ))
    with pytest.raises(ProviderError, match="HTTP 503"):
        await DuffelProvider("test-secret", client=client).search(query())
    await client.aclose()


def test_comparison_reports_currency_safe_price_duration_and_stops():
    offers = [
        {
            "id": "off_direct",
            "total_amount": "120.00",
            "total_currency": "GBP",
            "slices": [{
                "segments": [{
                    "departing_at": "2027-01-10T08:00:00+00:00",
                    "arriving_at": "2027-01-10T12:00:00+00:00",
                    "operating_carrier": {"name": "Air Example"},
                }]
            }],
        },
        {
            "id": "off_stop",
            "total_amount": "100.00",
            "total_currency": "GBP",
            "slices": [{
                "segments": [
                    {"departing_at": "2027-01-10T08:00:00+00:00", "arriving_at": "2027-01-10T09:30:00+00:00"},
                    {"departing_at": "2027-01-10T11:00:00+00:00", "arriving_at": "2027-01-10T14:00:00+00:00"},
                ]
            }],
        },
        {"id": "off_usd", "total_amount": "90", "total_currency": "USD", "slices": []},
    ]
    result = compare_offers(offers)
    assert result["lowest_price_by_currency"]["GBP"]["offer_id"] == "off_stop"
    assert result["lowest_price_by_currency"]["USD"]["offer_id"] == "off_usd"
    assert result["fastest_offer_id"] == "off_direct"
    assert result["fewest_stops_offer_id"] == "off_direct"
    assert result["offers"][1]["duration_minutes"] == 360
