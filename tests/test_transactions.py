from datetime import datetime, timedelta, timezone

import pytest

from enchant_mcp import server
from enchant_mcp.transactions import BookingRegistry
from enchant_mcp.providers.mock import MockFlightProvider


PASSENGERS = [{
    "id": "pas_test",
    "given_name": "Avery",
    "family_name": "Traveler",
    "born_on": "1990-01-01",
    "title": "mx",
    "gender": "f",
    "email": "avery@example.com",
    "phone_number": "+14155550123",
}]


@pytest.mark.asyncio
async def test_demo_airport_suggestions_match_city_country_and_iata_and_expand_london():
    provider = MockFlightProvider()
    broad = {airport["iata_code"] for airport in await provider.search_airports("D")}
    assert {"DEL", "DXB", "DAC", "CPH"} <= broad
    assert [airport["iata_code"] for airport in await provider.search_airports("DEL")] == ["DEL"]
    assert [airport["iata_code"] for airport in await provider.search_airports("United Kingdom")] == [
        "LHR", "LGW", "STN", "LTN", "LCY"
    ]
    assert [airport["iata_code"] for airport in await provider.search_airports("lHr")] == ["LHR"]
    assert len(await provider.search_airports("London")) == 5


@pytest.mark.asyncio
async def test_flight_search_rejects_identical_airports():
    with pytest.raises(ValueError, match="different airports"):
        await server.search_flights("DEL", "DEL", "2027-01-10")


class FakeDuffel:
    created_orders = 0
    confirmed_cancellations = 0

    def __init__(self, token):
        self.token = token

    async def confirm_price(self, offer_id):
        return {"offer": {
            "id": offer_id,
            "total_amount": "125.00",
            "total_currency": "GBP",
            "live_mode": False,
            "payment_requirements": {"requires_instant_payment": False},
            "passengers": [{"id": "pas_test"}],
            "slices": [{"segments": [{"operating_carrier": {"name": "Example Air"}}]}],
        }}

    async def create_hold_order(self, offer_id, passengers):
        type(self).created_orders += 1
        assert passengers[0]["email"] == "avery@example.com"
        return {"id": "ord_test"}

    async def get_order(self, order_id):
        return {
            "id": order_id,
            "booking_reference": "AB12CD",
            "total_amount": "125.00",
            "total_currency": "GBP",
            "live_mode": False,
            "payment_status": {"awaiting_payment": True, "payment_required_by": "2027-01-10T00:00:00Z"},
        }

    async def get_cancellation_quote(self, cancellation_id):
        return {
            "id": cancellation_id,
            "order_id": "ord_test",
            "refund_amount": "100.00",
            "refund_currency": "GBP",
            "confirmed_at": None,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
        }

    async def confirm_cancellation(self, cancellation_id):
        type(self).confirmed_cancellations += 1
        return {
            "id": cancellation_id,
            "order_id": "ord_test",
            "refund_amount": "100.00",
            "refund_currency": "GBP",
            "confirmed_at": datetime.now(timezone.utc).isoformat(),
        }


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    original_registry = server.booking_registry
    original_pending = dict(server.prepared_holds)
    server.booking_registry = BookingRegistry(str(tmp_path / "bookings.sqlite3"))
    server.prepared_holds.clear()
    FakeDuffel.created_orders = 0
    FakeDuffel.confirmed_cancellations = 0
    monkeypatch.setenv("FLIGHT_PROVIDER", "duffel")
    monkeypatch.setenv("DUFFEL_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(server, "DuffelProvider", FakeDuffel)
    yield
    server.booking_registry = original_registry
    server.prepared_holds.clear()
    server.prepared_holds.update(original_pending)


@pytest.mark.asyncio
async def test_booking_requires_fare_match_and_explicit_confirmation_and_deduplicates():
    prepared = await server.prepare_booking("off_test", PASSENGERS, "125.00", "GBP")
    assert prepared["status"] == "confirmation_required"
    assert FakeDuffel.created_orders == 0

    prepared_id = prepared["prepared_id"]
    declined = await server.confirm_booking(prepared_id, False, "125.00", "GBP")
    assert declined["status"] == "confirmation_required"
    assert FakeDuffel.created_orders == 0

    mismatch = await server.confirm_booking(prepared_id, True, "126.00", "GBP")
    assert mismatch["status"] == "confirmation_mismatch"
    assert FakeDuffel.created_orders == 0

    result = await server.confirm_booking(prepared_id, True, "125.00", "GBP")
    assert result["status"] == "held_awaiting_payment"
    assert result["booking_reference"] == "AB12CD"
    assert result["ticket_issued"] is False
    assert FakeDuffel.created_orders == 1

    retry = await server.confirm_booking(prepared_id, True, "125.00", "GBP")
    assert retry["status"] == "held_awaiting_payment"
    assert FakeDuffel.created_orders == 1

    stored = server.booking_registry.get(server._booking_fingerprint("off_test", server._passenger_payloads(PASSENGERS, [{"id": "pas_test"}])))
    assert stored["status"] == "complete"
    assert "avery@example.com" not in str(stored)


@pytest.mark.asyncio
async def test_cancellation_requires_exact_refund_confirmation_and_is_idempotent():
    declined = await server.cancel_booking("ore_test", False, "100.00", "GBP")
    assert declined["status"] == "confirmation_required"
    assert FakeDuffel.confirmed_cancellations == 0

    changed = await server.cancel_booking("ore_test", True, "90.00", "GBP")
    assert changed["status"] == "refund_changed"
    assert FakeDuffel.confirmed_cancellations == 0

    cancelled = await server.cancel_booking("ore_test", True, "100.00", "GBP")
    assert cancelled["status"] == "cancelled"
    assert FakeDuffel.confirmed_cancellations == 1

    retry = await server.cancel_booking("ore_test", True, "100.00", "GBP")
    assert retry["status"] == "cancelled"
    assert FakeDuffel.confirmed_cancellations == 1


@pytest.mark.asyncio
async def test_mock_mode_labels_results_and_cannot_prepare_a_booking(monkeypatch):
    from datetime import date, timedelta

    monkeypatch.setenv("FLIGHT_PROVIDER", "mock")
    result = await server.search_flights(
        "DEL", "LHR", (date.today() + timedelta(days=20)).isoformat(),
        currency="INR", max_stops=0,
    )
    assert result["status"] == "demo"
    assert result["demo_data"] is True
    assert result["live_mode"] is False
    assert "not real or bookable" in result["demo_warning"]
    assert all(offer["demo_data"] and offer["total_currency"] == "INR" for offer in result["offers"])
    compared = await server.compare_flights(result["offer_request_id"])
    assert compared["status"] == "ok" and compared["demo_data"] is True
    booking = await server.prepare_booking("off_demo_unavailable", PASSENGERS, "1", "INR")
    assert booking["status"] == "provider_not_configured"
