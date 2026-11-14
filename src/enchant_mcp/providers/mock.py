"""Explicitly synthetic, in-memory flight data for development and UI demos."""

from __future__ import annotations

import secrets
from typing import Any

from .base import FlightSearch

DEMO_WARNING = "Synthetic demonstration data only. These fares and itineraries are not real or bookable."
_requests: dict[str, list[dict[str, Any]]] = {}
def _demo_airport(code: str, city: str, name: str, country_code: str, time_zone: str) -> dict[str, Any]:
    country = {"IN": "India", "GB": "United Kingdom", "AE": "United Arab Emirates", "BD": "Bangladesh",
               "DK": "Denmark", "SG": "Singapore", "US": "United States"}.get(country_code, country_code)
    return {"id": f"arp_demo_{code.lower()}", "type": "airport", "name": name, "city": city,
            "iata_code": code, "country_code": country_code, "country_name": country, "time_zone": time_zone}


# A small, explicitly demo-only fixture. Live airport search always uses Duffel Places.
_airports = {
    airport["iata_code"]: airport for airport in [
        _demo_airport("DEL", "Delhi", "Indira Gandhi International Airport", "IN", "Asia/Kolkata"),
        _demo_airport("BOM", "Mumbai", "Chhatrapati Shivaji Maharaj International Airport", "IN", "Asia/Kolkata"),
        _demo_airport("IXC", "Chandigarh", "Shaheed Bhagat Singh International Airport", "IN", "Asia/Kolkata"),
        _demo_airport("LHR", "London", "London Heathrow Airport", "GB", "Europe/London"),
        _demo_airport("LGW", "London", "London Gatwick Airport", "GB", "Europe/London"),
        _demo_airport("STN", "London", "London Stansted Airport", "GB", "Europe/London"),
        _demo_airport("LTN", "London", "London Luton Airport", "GB", "Europe/London"),
        _demo_airport("LCY", "London", "London City Airport", "GB", "Europe/London"),
        _demo_airport("DXB", "Dubai", "Dubai International Airport", "AE", "Asia/Dubai"),
        _demo_airport("DAC", "Dhaka", "Hazrat Shahjalal International Airport", "BD", "Asia/Dhaka"),
        _demo_airport("CPH", "Copenhagen", "Copenhagen Airport", "DK", "Europe/Copenhagen"),
        _demo_airport("SIN", "Singapore", "Singapore Changi Airport", "SG", "Asia/Singapore"),
        _demo_airport("JFK", "New York", "John F. Kennedy International Airport", "US", "America/New_York"),
    ]
}


class MockFlightProvider:
    """Return obvious demo records. No method in this provider can create a booking."""

    async def search(self, query: FlightSearch) -> dict[str, Any]:
        request_id = f"orq_demo_{secrets.token_hex(5)}"
        carriers = [("Demo Air One", 0, "08:15", "14:10", "320.00"), ("Demo Air Two", 1, "11:40", "19:20", "245.00"), ("Demo Air Three", 0, "17:05", "23:00", "410.00")]
        offers: list[dict[str, Any]] = []
        for index, (carrier, stops, departs, arrives, amount) in enumerate(carriers, start=1):
            segments = [{
                "id": f"seg_demo_{index}_1", "departing_at": f"{query.departure_date}T{departs}:00+00:00",
                "arriving_at": f"{query.departure_date}T{arrives}:00+00:00",
                "origin": {"iata_code": query.origin}, "destination": {"iata_code": query.destination},
                "operating_carrier": {"name": carrier}, "marketing_carrier": {"name": carrier},
                "marketing_carrier_flight_number": f"D{index}01",
                "passengers": [{"passenger_id": f"pas_demo_{n}", "baggages": [{"type": "checked", "quantity": 1}]} for n in range(1, query.adults + len(query.children_ages) + len(query.infant_ages) + 1)],
            }]
            if stops:
                segments[0]["arriving_at"] = f"{query.departure_date}T14:30:00+00:00"
                segments.append({
                    "id": f"seg_demo_{index}_2", "departing_at": f"{query.departure_date}T16:00:00+00:00",
                    "arriving_at": f"{query.departure_date}T{arrives}:00+00:00",
                    "origin": {"iata_code": "HUB"}, "destination": {"iata_code": query.destination},
                    "operating_carrier": {"name": carrier}, "marketing_carrier": {"name": carrier},
                    "marketing_carrier_flight_number": f"D{index}02",
                })
            slices = [{"segments": segments}]
            if query.return_date:
                slices.append({"segments": [{
                    "id": f"seg_demo_{index}_return", "departing_at": f"{query.return_date}T10:00:00+00:00",
                    "arriving_at": f"{query.return_date}T16:00:00+00:00",
                    "origin": {"iata_code": query.destination}, "destination": {"iata_code": query.origin},
                    "operating_carrier": {"name": carrier}, "marketing_carrier": {"name": carrier},
                    "marketing_carrier_flight_number": f"D{index}03",
                }]})
            offers.append({
                "id": f"off_demo_{request_id.rsplit('_', 1)[-1]}_{index}",
                "total_amount": amount, "total_currency": query.currency, "live_mode": False,
                "demo_data": True, "slices": slices,
                "passengers": [{"id": f"pas_demo_{n}"} for n in range(1, query.adults + len(query.children_ages) + len(query.infant_ages) + 1)],
                "conditions": {"change_before_departure": {"allowed": True}, "refund_before_departure": {"allowed": False}},
                "available_services": [], "demo_warning": DEMO_WARNING,
            })
        if query.max_stops is not None:
            offers = [offer for offer in offers if max(len(item["segments"]) - 1 for item in offer["slices"]) <= query.max_stops]
        _requests[request_id] = offers
        if len(_requests) > 100:
            _requests.pop(next(iter(_requests)))
        return {"status": "demo", "provider": "mock", "demo_data": True, "demo_warning": DEMO_WARNING,
                "live_mode": False, "offer_request_id": request_id, "offers": offers, "offer_count": len(offers)}

    async def get_offer_request(self, request_id: str) -> dict[str, Any]:
        if request_id not in _requests:
            raise ValueError("demo offer request was not found in this server process")
        return {"id": request_id, "live_mode": False, "demo_data": True, "offers": _requests[request_id]}

    async def get_offer(self, offer_id: str) -> dict[str, Any] | None:
        return next((offer for offers in _requests.values() for offer in offers if offer["id"] == offer_id), None)

    async def search_airports(self, query: str) -> list[dict[str, Any]]:
        query = query.casefold()
        fields = ("name", "city", "country_name", "country_code", "iata_code", "icao_code")
        matches = [airport for airport in _airports.values()
                   if query in " ".join(str(airport.get(field, "")) for field in fields).casefold()]
        def rank(airport: dict[str, Any]) -> tuple[int, str]:
            primary = [str(airport.get(field, "")).casefold() for field in ("iata_code", "city", "name")]
            country = str(airport.get("country_name", "")).casefold()
            score = 0 if any(value.startswith(query) for value in primary) or country.startswith(query) else 1
            if score and any(query in value for value in primary):
                score = 1
            elif score:
                score = 2
            return score, str(airport.get("city", ""))
        return sorted(matches, key=rank)[:10]

    async def get_airport_details(self, airport_id: str) -> dict[str, Any]:
        airport = next((item for item in _airports.values() if item["id"] == airport_id), None)
        if airport is None:
            raise ValueError("demo airport was not found")
        return airport
