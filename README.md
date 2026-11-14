# ENCHANT

ENCHANT is an early-stage flight discovery platform exposed through the official Model Context Protocol Python SDK.

## Current state

The repository was empty when development began. The implementation exposes an MCP server over stdio or Streamable HTTP, with flight search, airport suggestions and details, comparison, offer details, baggage and fare rules, price refresh, booking retrieval, and cancellation tools. Duffel live inventory and transactional calls require server-side credentials. Eligible deferred-payment offers can be held through a two-step explicit-confirmation MCP flow; cancellation also uses a quote then explicit confirmation. Instant payment and ticket issuance are not implemented. A responsive website with a live search form is served over Streamable HTTP; it does not collect passenger or payment details. With no provider configured, search returns unavailable rather than fabricated fares.

The optional `mock` provider supplies synthetic, clearly marked demonstration results for development. These values do not represent real itineraries or fares, cannot be price-verified, and cannot be booked. Duffel test mode is separate: it reports `live_mode: false`, is shown as test inventory, and must not be represented as production airline inventory.

## What ENCHANT can do

- Search flights by route, dates, passengers, cabin, and maximum stops using Duffel when configured; otherwise return no invented live results.
- Resolve airports and cities, compare offers by price/duration/stops, inspect itineraries, baggage and fare rules, and refresh an offer before a decision.
- Through MCP, prepare an eligible unpaid hold only after fare and passenger validation, then create it after explicit confirmation. Retrieve orders and request/confirm provider cancellation quotes.
- Serve a responsive flight discovery website and expose MCP tools, prompts, and resources over stdio or Streamable HTTP.
- Show delay estimates only when a historical sample is available; otherwise explain why the estimate is unavailable.
- Rank returned offers with an explainable relative decision score and user-selected preference.
- Record observed production fares locally and summarize a recent direction only after sufficient observations.
- Search scenario alternatives and, with FlightAware configured, inspect disruption status and search fresh replacement offers without rebooking.

The main difference is the safety and provenance boundary: provider data stays identified as provider data, changed prices require renewed confirmation, and uncertain booking outcomes are not retried as if nothing happened. Mock data is visibly synthetic and blocked from booking. ENCHANT currently creates eligible hold orders; it does not process payment or issue tickets.

## Requirements

- Python 3.11 or newer
- `uv` (recommended) or pip

The system `python3` is 3.9, but `uv` found Python 3.14 for project use and validation. The project requires Python 3.11 or newer.

## Install and run

```sh
uv sync
uv run enchant-mcp
```

To enable Duffel for local development, copy `.env.example` to `.env`, then set `FLIGHT_PROVIDER=duffel` and add your server-side `DUFFEL_ACCESS_TOKEN`. For a local UI walkthrough without credentials, set `FLIGHT_PROVIDER=mock`; every synthetic result is marked as demo data and booking is disabled.

The default transport is stdio for MCP clients. For local Streamable HTTP:

```sh
MCP_TRANSPORT=streamable-http uv run enchant-mcp
```

The server listens on `127.0.0.1:8000` by default. Set `MCP_PORT` to change the port. For safety, unauthenticated Streamable HTTP refuses non-loopback hosts. The website is available at `/` and its search APIs under `/api`.

Open the interactive website at `http://127.0.0.1:8000/` after starting the Streamable HTTP server. Opening `src/enchant_mcp/web/index.html` directly (`file://`) is only a visual preview and cannot call the backend. Airport suggestions come from Duffel Places when configured. Without Duffel, ENCHANT uses a small bundled airport reference directory for city/code lookup; it does not represent provider inventory or flight availability. The `mock` mode also supports a demo-only fixture for UI testing.

## Share the website on Vercel

This repository includes a static Vercel output configuration for `src/enchant_mcp/web`. Connect the GitHub repository in Vercel and deploy with the project root set to the repository root. The shareable Vercel site is a website preview: it does not deploy the Python MCP/search backend, so flight search and airport suggestions show a clear server-required message. To share an interactive provider-backed search, deploy the authenticated backend separately and configure the frontend API origin; public backend hosting is not enabled in this repository yet.

## MCP client configuration example

```json
{
  "mcpServers": {
    "enchant": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/enchant-flight", "run", "enchant-mcp"]
    }
  }
}
```

## Provider configuration

Copy `.env.example` to `.env` for local configuration. Never place provider secrets in frontend code or commit `.env`.

Set `FLIGHT_PROVIDER=duffel` and provide `DUFFEL_ACCESS_TOKEN` to enable real search, airport suggestions, and offer refresh. Duffel determines the currency from account/market settings; ENCHANT reports amounts and currencies returned by the provider and does not claim it can force a requested currency. Set `FLIGHT_PROVIDER=mock` to enable clearly labelled synthetic development data, or `FLIGHT_PROVIDER=none` to disable provider requests and demo results.

Duffel issues distinct test and live tokens. Test tokens begin with `duffel_test_`; test mode is isolated from live resources and may return Duffel Airways sandbox inventory with unrealistic schedules/prices. Configure the test token on the server to exercise the real API integration in test mode, then use a live token only when your Duffel account and provider access are approved. ENCHANT labels results based on the provider's `live_mode` response. Production inventory was not verified in this workspace because no provider token is configured. See [Duffel test mode](https://duffel.com/docs/api/overview/test-mode), [offer requests](https://duffel.com/docs/api/offer-requests), and [pricing](https://duffel.com/pricing).

## Delay intelligence and optional operational sources

The delay estimator is a transparent historical baseline, not a trained ML model. To enable it, export the U.S. DOT BTS Reporting Carrier On-Time Performance data as CSV and set `ON_TIME_PERFORMANCE_CSV` to that file. The exporter must include `FlightDate`, `Reporting_Airline`, `Origin`, `Dest`, `DepDelayMinutes`, `ArrDelayMinutes`, and `CRSDepTime`. ENCHANT uses records strictly earlier than the scheduled departure, requires 30 relevant flights, defines a departure delay as at least 15 minutes, and reports sample-size confidence with limits. BTS reporting coverage is U.S.-focused; international routes and carriers may therefore have no estimates. `evaluate_delay_baseline` runs a chronological rolling backtest and reports MAE, precision, recall, Brier score, calibration error, and grouped results. Metrics remain unavailable until a dataset is configured.

Optional current flight status uses `FLIGHTAWARE_API_KEY` and AeroAPI. Calls are opt-in and usage-metered; consult FlightAware's account pricing and license before enabling it. Weather context uses `OPEN_METEO_API_KEY` for Open-Meteo's customer API. Commercial use requires the corresponding customer license, and displayed weather data must retain Open-Meteo attribution. Weather context is returned separately; it is not passed into or claimed to improve the historical delay baseline. No subscription or API key is bundled.

MCP intelligence tools include `get_flight_status`, `predict_flight_delay`, `get_airline_performance`, `get_route_punctuality`, `get_weather_impact`, `compare_flight_reliability`, and `evaluate_delay_baseline`. The website shows an expandable prediction section on results. Synthetic mock and provider test-mode itineraries never receive delay estimates.

## Flight intelligence workflows

- **Decision score:** the website and `rank_flights` MCP tool use the same relative min-max scoring service. Preference presets include best value, cheapest, fastest, most reliable, best baggage, and fewest stops. Custom weights are accepted by the MCP tool. Missing dimensions are omitted and weights renormalized. Scores compare only returned offers, are grouped by currency, and are not probabilities. Stops are only a rough connection-count proxy; ENCHANT does not claim airport-specific connection safety.
- **Fare trend:** each eligible production search records its lowest returned fare per currency in the ignored local SQLite database at `.enchant/fares.sqlite3` (`ENCHANT_FARE_DB` changes the path). Fare observations are separated by route, dates, passenger/cabin signature, and currency. A direction is summarized only after at least four distinct observation days spanning three days, with a recent observation; sandbox and mock prices are never stored. This is a short-window trend baseline, not a trained price model. `monitor_fare` performs one manual provider search and stores the observation; there is no scheduler, watchlist notification, or alert delivery.
- **Disruption recovery:** `find_disruption_alternatives` and the website's recovery action can request FlightAware status and search a fresh same-route/date Duffel offer set. FlightAware must be configured; its usage may be billable. Alternatives are suggestions only. ENCHANT does not alter bookings or claim rebooking. Use `simulate_flight_scenarios` to try other airports/dates/stops with genuine provider searches.
- **What-if simulator:** the website and `simulate_flight_scenarios` MCP tool issue up to three fresh searches with changed dates, airports, cabin, stops, and optional budget cap. Provider search limits or fees may apply. Savings are computed only between returned prices in the same currency. No availability or price is inferred from the original offer set.

With no historical BTS data, delay estimates remain unavailable. With no live fares observed on multiple days, fare direction remains unavailable. With no Duffel token, actual searches and what-if/recovery alternatives remain unavailable. These are explicit data requirements, not synthetic outputs.

Duffel's API documents offer requests for search and offer retrieval for price/availability refresh. Search offers are not a booking guarantee. Eligible deferred-payment offers may be created as hold orders after explicit confirmation. Confirm provider account access, commercial terms, market coverage, and production access before launch.

Booking is limited to hold orders for offers where Duffel explicitly reports that instant payment is not required. ENCHANT revalidates the fare and requires explicit confirmation of the exact passenger list and total before creating a hold. Holds remain unpaid; no card data is collected, no instant-payment order is sent, and no ticket is claimed as issued. Passenger details are held in process memory for at most ten minutes and are not written to the local SQLite idempotency ledger. The ledger stores only hashes and provider order metadata to prevent duplicate retries.

For cancellations, `get_cancellation_quote` retrieves the provider's refund quote. `cancel_booking` confirms only after a separate explicit user confirmation that matches the quoted refund. Ambiguous create/confirm outcomes are not automatically retried.

## Development status

- Run checks with `uv sync --extra dev && uv run pytest` under Python 3.11+.
- The current test suite covers provider payload handling, comparison, website/API routes, and MCP stdio/Streamable HTTP protocol calls.
- Instant payment/ticket issuance, user accounts, HTTP authentication for public hosting, rate limiting, and deployment are not implemented. Public HTTP binding is blocked until authentication exists.

## References

- [Official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)
- [MCP SDK running servers](https://github.com/modelcontextprotocol/python-sdk/blob/main/docs/run/index.md)
- [Duffel offer requests](https://duffel.com/docs/api/offer-requests)
- [Duffel offers and offer refresh](https://duffel.com/docs/api/offers)
- [Duffel Places suggestions](https://duffel.com/docs/api/places/schema)
