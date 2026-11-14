"""Small factual airport directory for city lookup when no live provider is set."""

from __future__ import annotations

from typing import Any


_AIRPORTS = (
    ("DEL", "Delhi", "Indira Gandhi International Airport", "IN", "India", "Asia/Kolkata"),
    ("BOM", "Mumbai", "Chhatrapati Shivaji Maharaj International Airport", "IN", "India", "Asia/Kolkata"),
    ("BLR", "Bengaluru", "Kempegowda International Airport", "IN", "India", "Asia/Kolkata"),
    ("HYD", "Hyderabad", "Rajiv Gandhi International Airport", "IN", "India", "Asia/Kolkata"),
    ("MAA", "Chennai", "Chennai International Airport", "IN", "India", "Asia/Kolkata"),
    ("CCU", "Kolkata", "Netaji Subhas Chandra Bose International Airport", "IN", "India", "Asia/Kolkata"),
    ("AMD", "Ahmedabad", "Sardar Vallabhbhai Patel International Airport", "IN", "India", "Asia/Kolkata"),
    ("PNQ", "Pune", "Pune Airport", "IN", "India", "Asia/Kolkata"),
    ("GOI", "Goa", "Manohar International Airport", "IN", "India", "Asia/Kolkata"),
    ("COK", "Kochi", "Cochin International Airport", "IN", "India", "Asia/Kolkata"),
    ("JAI", "Jaipur", "Jaipur International Airport", "IN", "India", "Asia/Kolkata"),
    ("IXC", "Chandigarh", "Shaheed Bhagat Singh International Airport", "IN", "India", "Asia/Kolkata"),
    ("LHR", "London", "London Heathrow Airport", "GB", "United Kingdom", "Europe/London"),
    ("LGW", "London", "London Gatwick Airport", "GB", "United Kingdom", "Europe/London"),
    ("STN", "London", "London Stansted Airport", "GB", "United Kingdom", "Europe/London"),
    ("LTN", "London", "London Luton Airport", "GB", "United Kingdom", "Europe/London"),
    ("LCY", "London", "London City Airport", "GB", "United Kingdom", "Europe/London"),
    ("DXB", "Dubai", "Dubai International Airport", "AE", "United Arab Emirates", "Asia/Dubai"),
    ("AUH", "Abu Dhabi", "Zayed International Airport", "AE", "United Arab Emirates", "Asia/Dubai"),
    ("DOH", "Doha", "Hamad International Airport", "QA", "Qatar", "Asia/Qatar"),
    ("SIN", "Singapore", "Singapore Changi Airport", "SG", "Singapore", "Asia/Singapore"),
    ("JFK", "New York", "John F. Kennedy International Airport", "US", "United States", "America/New_York"),
    ("EWR", "New York", "Newark Liberty International Airport", "US", "United States", "America/New_York"),
    ("LAX", "Los Angeles", "Los Angeles International Airport", "US", "United States", "America/Los_Angeles"),
    ("ORD", "Chicago", "O'Hare International Airport", "US", "United States", "America/Chicago"),
    ("YYZ", "Toronto", "Toronto Pearson International Airport", "CA", "Canada", "America/Toronto"),
    ("CDG", "Paris", "Charles de Gaulle Airport", "FR", "France", "Europe/Paris"),
    ("AMS", "Amsterdam", "Amsterdam Airport Schiphol", "NL", "Netherlands", "Europe/Amsterdam"),
    ("FRA", "Frankfurt", "Frankfurt Airport", "DE", "Germany", "Europe/Berlin"),
    ("NRT", "Tokyo", "Narita International Airport", "JP", "Japan", "Asia/Tokyo"),
)


def reference_airports() -> list[dict[str, Any]]:
    """Return bundled airport facts; this list does not imply flight availability."""
    return [
        {
            "id": f"airport-reference-{code.lower()}",
            "type": "airport",
            "iata_code": code,
            "city": city,
            "name": name,
            "country_code": country_code,
            "country_name": country,
            "time_zone": time_zone,
        }
        for code, city, name, country_code, country, time_zone in _AIRPORTS
    ]


def search_reference_airports(query: str) -> list[dict[str, Any]]:
    normalized = query.strip().casefold()
    if not normalized:
        return []
    items = reference_airports()
    matches = [
        item for item in items
        if normalized in " ".join(str(item.get(field, "")) for field in (
            "iata_code", "city", "name", "country_name", "country_code"
        )).casefold()
    ]

    def rank(item: dict[str, Any]) -> tuple[int, str, str]:
        code = str(item["iata_code"]).casefold()
        city = str(item["city"]).casefold()
        name = str(item["name"]).casefold()
        score = 0 if code.startswith(normalized) or city.startswith(normalized) else 1
        if score and name.startswith(normalized):
            score = 1
        return score, city, code

    return sorted(matches, key=rank)[:10]


def get_reference_airport(airport_id: str) -> dict[str, Any] | None:
    normalized = airport_id.strip().upper()
    return next((item for item in reference_airports()
                 if normalized in {item["iata_code"], item["id"].upper()}), None)
