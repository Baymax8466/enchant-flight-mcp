"""Duffel implementation, following its documented Air API v2 endpoints."""

from __future__ import annotations

from typing import Any

import httpx

from .base import FlightSearch


class ProviderError(RuntimeError):
    """A provider request failed; messages deliberately exclude credentials."""


class DuffelProvider:
    def __init__(self, access_token: str, *, client: httpx.AsyncClient | None = None) -> None:
        if not access_token.strip():
            raise ValueError("Duffel access token cannot be empty")
        self._token = access_token
        self._client = client

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Duffel-Version": "v2",
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        try:
            if self._client:
                response = await self._client.request(method, path, headers=headers, **kwargs)
            else:
                async with httpx.AsyncClient(
                    base_url="https://api.duffel.com",
                    timeout=httpx.Timeout(140.0 if path == "/air/orders" and method == "POST" else 60.0),
                ) as client:
                    response = await client.request(method, path, headers=headers, **kwargs)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), (dict, list)):
                raise ProviderError("Duffel returned an unexpected response format")
            return payload["data"]
        except httpx.TimeoutException as exc:
            raise ProviderError("Duffel request timed out; no result was confirmed") from exc
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                message = "Duffel rejected the configured credentials or access"
            elif status == 429:
                message = "Duffel rate limit reached; try again later"
            else:
                message = f"Duffel request failed with HTTP {status}"
            raise ProviderError(message) from exc
        except httpx.RequestError as exc:
            raise ProviderError("Could not connect to Duffel") from exc
        except ValueError as exc:
            raise ProviderError("Duffel returned invalid JSON") from exc

    async def search(self, query: FlightSearch) -> dict[str, Any]:
        slices: list[dict[str, str]] = [
            {
                "origin": query.origin,
                "destination": query.destination,
                "departure_date": query.departure_date,
            }
        ]
        if query.return_date:
            slices.append(
                {
                    "origin": query.destination,
                    "destination": query.origin,
                    "departure_date": query.return_date,
                }
            )
        passengers: list[dict[str, str | int]] = [{"type": "adult"} for _ in range(query.adults)]
        passengers.extend({"age": age} for age in query.children_ages)
        passengers.extend({"age": age} for age in query.infant_ages)
        request_body: dict[str, Any] = {
            "slices": slices,
            "passengers": passengers,
            "cabin_class": query.cabin_class,
        }
        if query.max_stops is not None:
            request_body["max_connections"] = query.max_stops
        # Duffel derives currency from account/market settings; don't claim a requested
        # currency when the provider response returns a different one.
        result = await self._request(
            "POST", "/air/offer_requests", json={"data": request_body}
        )
        offers = result.get("offers", [])
        if not isinstance(offers, list):
            offers = []
        if query.max_stops is not None:
            offers = [
                offer
                for offer in offers
                if isinstance(offer, dict)
                and max(
                    (max(0, len(s.get("segments", [])) - 1) for s in offer.get("slices", [])),
                    default=0,
                )
                <= query.max_stops
            ]
        return {
            "status": "ok",
            "provider": "duffel",
            "live_mode": result.get("live_mode"),
            "offer_request_id": result.get("id"),
            "offers": offers,
            "offer_count": len(offers),
            "currency_note": "Prices are returned in the currency reported by Duffel for each offer.",
        }

    async def confirm_price(self, offer_id: str) -> dict[str, Any]:
        if not offer_id.startswith("off_"):
            raise ValueError("offer_id must be a Duffel offer identifier")
        offer = await self._request("GET", f"/air/offers/{offer_id}")
        return {"status": "revalidated", "provider": "duffel", "offer": offer}

    async def get_offer_request(self, offer_request_id: str) -> dict[str, Any]:
        if not offer_request_id.startswith("orq_"):
            raise ValueError("offer_request_id must be a Duffel offer request identifier")
        result = await self._request("GET", f"/air/offer_requests/{offer_request_id}")
        if not isinstance(result, dict):
            raise ProviderError("Duffel returned an unexpected offer request response")
        return result

    async def search_airports(self, query: str) -> list[dict[str, Any]]:
        results = await self._request("GET", "/places/suggestions", params={"query": query})
        if not isinstance(results, list):
            raise ProviderError("Duffel returned an unexpected places response")
        airports: dict[str, dict[str, Any]] = {}
        for place in results:
            if not isinstance(place, dict) or place.get("type") not in {"airport", "city"}:
                continue
            candidates = [place] if place.get("type") == "airport" else place.get("airports", [])
            if not isinstance(candidates, list):
                continue
            for airport in candidates:
                if not isinstance(airport, dict) or not airport.get("iata_code"):
                    continue
                city_object = place.get("city")
                city = place.get("city_name") or (
                    city_object.get("name") if isinstance(city_object, dict) else None
                ) or place.get("name")
                airports[str(airport["iata_code"]).upper()] = {
                    "id": airport.get("id"),
                    "type": "airport",
                    "name": airport.get("name"),
                    "city": city,
                    "country_code": airport.get("iata_country_code") or place.get("iata_country_code"),
                    "iata_code": airport.get("iata_code"),
                    "icao_code": airport.get("icao_code"),
                    "time_zone": airport.get("time_zone"),
                    "latitude": airport.get("latitude"),
                    "longitude": airport.get("longitude"),
                }
        return list(airports.values())

    async def get_airport_details(self, airport_id: str) -> dict[str, Any]:
        if not airport_id.startswith("arp_"):
            raise ValueError("airport_id must be a Duffel airport identifier")
        airport = await self._request("GET", f"/air/airports/{airport_id}")
        if not isinstance(airport, dict):
            raise ProviderError("Duffel returned an unexpected airport response")
        return airport

    async def create_hold_order(
        self, offer_id: str, passengers: list[dict[str, Any]]
    ) -> dict[str, Any]:
        if not offer_id.startswith("off_"):
            raise ValueError("offer_id must be a Duffel offer identifier")
        return await self._request(
            "POST",
            "/air/orders",
            json={"data": {"selected_offers": [offer_id], "type": "hold", "passengers": passengers}},
        )

    async def get_order(self, order_id: str) -> dict[str, Any]:
        if not order_id.startswith("ord_"):
            raise ValueError("order_id must be a Duffel order identifier")
        order = await self._request("GET", f"/air/orders/{order_id}")
        if not isinstance(order, dict):
            raise ProviderError("Duffel returned an unexpected order response")
        return order

    async def create_cancellation_quote(self, order_id: str) -> dict[str, Any]:
        if not order_id.startswith("ord_"):
            raise ValueError("order_id must be a Duffel order identifier")
        quote = await self._request(
            "POST", "/air/order_cancellations", json={"data": {"order_id": order_id}}
        )
        if not isinstance(quote, dict):
            raise ProviderError("Duffel returned an unexpected cancellation response")
        return quote

    async def get_cancellation_quote(self, cancellation_id: str) -> dict[str, Any]:
        if not cancellation_id.startswith("ore_"):
            raise ValueError("cancellation_id must be a Duffel cancellation identifier")
        quote = await self._request("GET", f"/air/order_cancellations/{cancellation_id}")
        if not isinstance(quote, dict):
            raise ProviderError("Duffel returned an unexpected cancellation response")
        return quote

    async def confirm_cancellation(self, cancellation_id: str) -> dict[str, Any]:
        if not cancellation_id.startswith("ore_"):
            raise ValueError("cancellation_id must be a Duffel cancellation identifier")
        quote = await self._request(
            "POST", f"/air/order_cancellations/{cancellation_id}/actions/confirm"
        )
        if not isinstance(quote, dict):
            raise ProviderError("Duffel returned an unexpected cancellation response")
        return quote
