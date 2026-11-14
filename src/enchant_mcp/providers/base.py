"""Provider interface and shared search types."""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class FlightSearch:
    origin: str
    destination: str
    departure_date: str
    return_date: str | None
    adults: int
    children_ages: tuple[int, ...]
    cabin_class: str
    currency: str
    max_stops: int | None
    infant_ages: tuple[int, ...] = ()


class FlightProvider(Protocol):
    async def search(self, query: FlightSearch) -> dict[str, Any]: ...

    async def confirm_price(self, offer_id: str) -> dict[str, Any]: ...
