(() => {
  const form = document.querySelector("#flight-search");
  const results = document.querySelector("#results-area");
  const departure = document.querySelector("#departure-date");
  const returning = document.querySelector("#return-date");
  const searchButton = form.querySelector(".search-button");
  const standalonePreview = window.location.protocol === "file:";
  let backendAvailable = false;
  let tripType = "round-trip";
  let currentOffers = [];
  let offerRequestId = null;
  let providerCurrencyNote = "";
  let lastSearchPayload = null;
  let decisionScores = new Map();
  let decisionPreference = "best_value";
  let fareForecastCache = new Map();
  const airportState = new Map();
  const airportRequests = new Map();
  const airportCache = new Map();
  const offerFilters = { sort: "price", stops: "any", minPrice: "", maxPrice: "", airline: "all", currency: "all" };

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const localDate = new Date();
  const today = new Date(localDate.getTime() - localDate.getTimezoneOffset() * 60000)
    .toISOString().slice(0, 10);
  departure.min = today;
  returning.min = today;

  if (standalonePreview) {
    const badge = document.querySelector(".live-badge");
    const dot = el("i");
    dot.style.background = "#d5a270";
    badge.replaceChildren(dot, document.createTextNode("STATIC PREVIEW"));
    document.querySelector("#server-notice").textContent = "You opened the HTML file directly. Run the ENCHANT server and open http://127.0.0.1:8000/ to use airport search and flight search.";
    document.querySelector("#server-notice").hidden = false;
  } else {
    fetch("/api/status")
      .then((response) => {
        if (!response.ok) throw new Error("backend unavailable");
        return response.json();
      })
      .then((status) => {
        backendAvailable = true;
        const badge = document.querySelector(".live-badge");
        const dot = el("i");
        if (status.demo_search_enabled) {
          dot.style.background = "#d5a270";
          badge.replaceChildren(dot, document.createTextNode("DEMO DATA"));
        } else if (status.live_search_enabled) {
          const mode = status.provider_mode === "test" ? "TEST INVENTORY" : "LIVE INVENTORY";
          badge.replaceChildren(dot, document.createTextNode(`${String(status.provider).toUpperCase()} · ${mode}`));
        } else {
          dot.style.background = "#d5a270";
          badge.replaceChildren(dot, document.createTextNode("PROVIDER SETUP REQUIRED"));
        }
      })
      .catch(() => {
        const notice = document.querySelector("#server-notice");
        notice.textContent = "ENCHANT’s search server is not reachable. Start the Streamable HTTP server and open its local address to search flights.";
        notice.hidden = false;
        const badge = document.querySelector(".live-badge");
        const dot = el("i");
        dot.style.background = "#d5a270";
        badge.replaceChildren(dot, document.createTextNode("WEBSITE PREVIEW"));
      });
  }


  function showState(title, message, error = false) {
    results.replaceChildren();
    const card = el("div", `state-card${error ? " error" : ""}`);
    card.append(el("h3", "", title), el("p", "", message));
    results.append(card);
    results.hidden = false;
  }

  function segmentList(offer) {
    return (offer?.slices || []).flatMap((slice) => slice?.segments || []);
  }

  function dateTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime())
      ? "—"
      : new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(date);
  }

  function priceLabel(offer) {
    const amount = Number(offer?.total_amount);
    const currency = offer?.total_currency;
    if (!Number.isFinite(amount) || !currency) return "Price unavailable";
    try {
      return new Intl.NumberFormat(undefined, { style: "currency", currency }).format(amount);
    } catch {
      return `${currency} ${offer.total_amount}`;
    }
  }

  function journey(offer) {
    const slice = offer?.slices?.[0];
    const segments = slice?.segments || [];
    const first = segments[0];
    const last = segments.at(-1);
    const stopCount = Math.max(0, segments.length - 1);
    const durationMinutes = first?.departing_at && last?.arriving_at
      ? Math.max(0, Math.round((new Date(last.arriving_at) - new Date(first.departing_at)) / 60000)) : null;
    const layovers = segments.slice(0, -1).map((segment) => segment.destination?.iata_code).filter(Boolean);
    const carriers = [...new Set(segments.map((segment) => segment.operating_carrier?.name || segment.marketing_carrier?.name).filter(Boolean))];
    return {
      segments,
      first,
      last,
      stops: stopCount,
      durationMinutes,
      layovers,
      departure: dateTime(first?.departing_at),
      arrival: dateTime(last?.arriving_at),
      airline: carriers.join(" · ") || "Airline details unavailable",
      flightNumber: first?.marketing_carrier?.iata_code && first?.marketing_carrier_flight_number
        ? `${first.marketing_carrier.iata_code} ${first.marketing_carrier_flight_number}`
        : "",
      logo: first?.operating_carrier?.logo_symbol_url || first?.marketing_carrier?.logo_symbol_url || "",
      airlineCode: first?.marketing_carrier?.iata_code || first?.operating_carrier?.iata_code || "",
    };
  }

  function renderOffers() {
    results.replaceChildren();
    const heading = el("div", "results-title");
    const copy = el("div");
    copy.append(el("h3", "", `${currentOffers.length} flight option${currentOffers.length === 1 ? "" : "s"}`));
    copy.append(el("p", "", currentOffers.some((offer) => offer.demo_data) ? "Synthetic demo data · not live or bookable." : "Provider inventory · Confirm price before making a decision."));
    heading.append(copy);
    const controls = el("div", "results-tools");
    const sort = el("select");
    sort.setAttribute("aria-label", "Sort flights");
    [["recommended", "Decision score"], ["price", "Lowest price"], ["duration", "Fastest"], ["earliest", "Earliest departure"], ["latest", "Latest departure"], ["stops", "Fewest stops"]].forEach(([value, label]) => {
      const option = el("option", "", label);
      option.value = value;
      sort.append(option);
    });
    sort.value = offerFilters.sort;
    sort.addEventListener("change", () => { offerFilters.sort = sort.value; renderOffers(); });
    controls.append(sort);
    const preference = el("select"); preference.setAttribute("aria-label", "What matters most");
    [["best_value", "Best overall value"], ["cheapest", "Cheapest"], ["fastest", "Fastest"], ["most_reliable", "Most reliable · when delay data exists"], ["best_baggage", "Best baggage value"], ["safest_connection", "Fewest connections · proxy only"]].forEach(([value, label]) => {
      const option = el("option", "", label); option.value = value; preference.append(option);
    });
    preference.value = decisionPreference;
    preference.addEventListener("change", async () => {
      decisionPreference = preference.value;
      const ranked = await requestDecisionRanking(currentOffers);
      decisionScores = new Map((ranked?.ranked_offers || []).map((row) => [row.offer_id, row]));
      offerFilters.sort = "recommended";
      renderOffers();
    });
    controls.append(preference);
    const stops = el("select"); stops.setAttribute("aria-label", "Filter by number of stops");
    [["any", "Any stops"], ["0", "Nonstop"], ["1", "One stop"]].forEach(([value, label]) => {
      const option = el("option", "", label); option.value = value; stops.append(option);
    });
    stops.value = offerFilters.stops;
    stops.addEventListener("change", () => { offerFilters.stops = stops.value; renderOffers(); });
    controls.append(stops);
    const airlines = [...new Set(currentOffers.flatMap((offer) => journey(offer).segments.map((segment) => segment.operating_carrier?.name || segment.marketing_carrier?.name).filter(Boolean)))].sort();
    if (airlines.length > 1) {
      const airline = el("select"); airline.setAttribute("aria-label", "Filter by airline");
      [["all", "All airlines"], ...airlines.map((name) => [name, name])].forEach(([value, label]) => { const option = el("option", "", label); option.value = value; airline.append(option); });
      airline.value = offerFilters.airline;
      airline.addEventListener("change", () => { offerFilters.airline = airline.value; renderOffers(); });
      controls.append(airline);
    }
    const minPrice = el("input", "price-filter");
    minPrice.type = "number"; minPrice.min = "0"; minPrice.step = "any"; minPrice.placeholder = "Min price";
    minPrice.setAttribute("aria-label", "Minimum ticket price"); minPrice.value = offerFilters.minPrice;
    minPrice.addEventListener("change", () => { offerFilters.minPrice = minPrice.value; renderOffers(); });
    controls.append(minPrice);
    const maxPrice = el("input", "price-filter");
    maxPrice.type = "number"; maxPrice.min = "0"; maxPrice.step = "any";
    const currencies = [...new Set(currentOffers.map((offer) => offer.total_currency).filter(Boolean))];
    if (currencies.length > 1) {
      const currency = el("select"); currency.setAttribute("aria-label", "Currency for price filters");
      [["all", "All currencies"], ...currencies.map((code) => [code, code])].forEach(([value, label]) => { const option = el("option", "", label); option.value = value; currency.append(option); });
      currency.value = offerFilters.currency;
      currency.addEventListener("change", () => { offerFilters.currency = currency.value; renderOffers(); });
      controls.append(currency);
    } else if (currencies.length === 1) offerFilters.currency = currencies[0];
    const filterCurrency = currencies.length === 1 ? currencies[0] : offerFilters.currency === "all" ? "" : offerFilters.currency;
    const priceFilterEnabled = currencies.length <= 1 || offerFilters.currency !== "all";
    minPrice.disabled = !priceFilterEnabled;
    maxPrice.disabled = !priceFilterEnabled;
    maxPrice.placeholder = !priceFilterEnabled ? "Choose currency first" : filterCurrency ? `Max ${filterCurrency}` : "Max price";
    maxPrice.setAttribute("aria-label", `Maximum ticket price${filterCurrency ? ` in ${filterCurrency}` : ""}`);
    minPrice.placeholder = !priceFilterEnabled ? "Choose currency first" : filterCurrency ? `Min ${filterCurrency}` : "Min price";
    minPrice.setAttribute("aria-label", `Minimum ticket price${filterCurrency ? ` in ${filterCurrency}` : ""}`);
    maxPrice.value = offerFilters.maxPrice;
    maxPrice.addEventListener("change", () => { offerFilters.maxPrice = maxPrice.value; renderOffers(); });
    controls.append(maxPrice);
    if (offerRequestId) {
      const compare = el("button", "", "Compare options");
      compare.type = "button";
      compare.addEventListener("click", compareCurrentOffers);
      controls.append(compare);
    }
    heading.append(controls);
    results.append(heading);
    const list = el("div", "flight-list");
    let offers = [...currentOffers].filter((offer) => {
      const path = journey(offer);
      const airline = path.segments[0]?.operating_carrier?.name || path.segments[0]?.marketing_carrier?.name;
      return (offerFilters.stops === "any" || path.stops === Number(offerFilters.stops))
        && (offerFilters.airline === "all" || airline === offerFilters.airline)
        && (offerFilters.currency === "all" || offer.total_currency === offerFilters.currency)
        && (!offerFilters.minPrice || Number(offer.total_amount) >= Number(offerFilters.minPrice))
        && (!offerFilters.maxPrice || Number(offer.total_amount) <= Number(offerFilters.maxPrice));
    });
    if (sort.value === "recommended") {
      offers.sort((a, b) => (decisionScores.get(a.id)?.rank ?? Infinity) - (decisionScores.get(b.id)?.rank ?? Infinity));
    } else if (sort.value === "price") {
      offers.sort((a, b) => {
        if (a.total_currency !== b.total_currency) return String(a.total_currency).localeCompare(String(b.total_currency));
        return Number(a.total_amount) - Number(b.total_amount);
      });
    } else if (sort.value === "stops") {
      offers.sort((a, b) => journey(a).stops - journey(b).stops);
    } else if (sort.value === "duration") {
      offers.sort((a, b) => (journey(a).durationMinutes ?? Infinity) - (journey(b).durationMinutes ?? Infinity));
    } else if (sort.value === "earliest") {
      offers.sort((a, b) => (Date.parse(journey(a).first?.departing_at || "") || Infinity) - (Date.parse(journey(b).first?.departing_at || "") || Infinity));
    } else if (sort.value === "latest") {
      offers.sort((a, b) => new Date(journey(b).first?.departing_at || 0) - new Date(journey(a).first?.departing_at || 0));
    }
    copy.firstElementChild.textContent = `${offers.length} flight option${offers.length === 1 ? "" : "s"}`;
    for (const offer of offers) {
      const path = journey(offer);
      const card = el("article", "flight-card");
      const carrier = el("div");
      if (path.logo) {
        try {
          const logoUrl = new URL(path.logo);
          if (logoUrl.protocol === "https:") {
            const logo = el("img", "airline-logo"); logo.src = logoUrl.href; logo.alt = ""; logo.loading = "lazy";
            carrier.append(logo);
          }
        } catch { /* ignore provider logo URLs that are not valid absolute URLs */ }
      }
      carrier.append(el("div", "airline", path.airline));
      if (path.airlineCode) carrier.append(el("div", "airline-code", path.airlineCode));
      carrier.append(el("div", "flight-number", path.flightNumber || (offer.live_mode === false ? "Sandbox offer" : "Provider offer")));
      const decision = decisionScores.get(offer.id);
      if (decision?.score !== null && decision?.score !== undefined) {
        const badge = el("div", "decision-score", `${decision.score}/100 · ${decisionPreference.replaceAll("_", " ")}`);
        badge.title = "Relative recommendation score for the selected preference; not a probability or safety guarantee.";
        carrier.append(badge);
      }
      const times = el("div", "flight-time");
      times.append(el("b", "", path.departure));
      const line = el("span", "flight-line");
      line.append(el("small", "", path.stops === 0 ? "Nonstop" : `${path.stops} stop${path.stops === 1 ? "" : "s"}`));
      times.append(line, el("b", "", path.arrival));
      const fare = el("div", "fare");
      fare.append(el("b", "", priceLabel(offer)), el("small", "", offer.demo_data ? "DEMO DATA · NOT LIVE" : offer.live_mode === false ? "TEST INVENTORY" : "PROVIDER TOTAL"));
      const select = el("button", "choose-flight", "Select option");
      select.type = "button";
      select.addEventListener("click", () => showState(
        offer.demo_data ? "Demo option only" : "Booking checkout is MCP-only",
        offer.demo_data ? "This synthetic example cannot be booked or price-verified." : "Eligible deferred-payment fares can be prepared and explicitly confirmed through MCP tools. This website does not collect passenger details or payment information."
      ));
      const recover = el("button", "choose-flight", "Check disruption alternatives");
      recover.type = "button";
      recover.disabled = offer.live_mode !== true || !path.flightNumber || !path.first?.departing_at;
      recover.title = recover.disabled ? "Live status recovery requires a production flight offer with a flight number and schedule." : "FlightAware lookups may be usage-metered. No booking or rebooking occurs.";
      const recoveryOutput = el("div", "recovery-output");
      recover.addEventListener("click", async () => {
        recover.disabled = true;
        recoveryOutput.replaceChildren(el("p", "", "Checking status and searching new provider offers. No booking will be changed."));
        try {
          const response = await fetch("/api/disruptions/alternatives", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              flight_number: path.flightNumber, origin: path.first.origin?.iata_code,
              destination: path.last.destination?.iata_code, scheduled_departure: path.first.departing_at,
              adults: lastSearchPayload?.adults || 1, cabin_class: lastSearchPayload?.cabin_class || "economy",
              currency: lastSearchPayload?.currency || "USD", max_stops: null,
            }), signal: AbortSignal.timeout(160000),
          });
          const data = await response.json();
          recoveryOutput.replaceChildren();
          if (!response.ok || data.status === "invalid_request") {
            recoveryOutput.append(el("p", "scenario-error", data.message || "Recovery search unavailable."));
            return;
          }
          const operation = data.operational_status || {};
          recoveryOutput.append(el("p", "", `Status: ${operation.status === "ok" ? (operation.flight?.operational_status || "returned by FlightAware") : (operation.message || "live status unavailable")}. Alternatives are new offers only; rebooking performed: no.`));
          const alternatives = data.alternatives_search?.offers || [];
          if (!alternatives.length) {
            recoveryOutput.append(el("p", "", data.alternatives_search?.message || "No alternative provider offers were returned for this route and date."));
          }
          for (const alternative of alternatives.slice(0, 3)) {
            const route = journey(alternative);
            recoveryOutput.append(el("p", "", `${route.airline} · ${route.flightNumber || "flight number unavailable"} · ${priceLabel(alternative)} · ${route.durationMinutes === null ? "duration unavailable" : `${Math.floor(route.durationMinutes / 60)}h ${route.durationMinutes % 60}m`} · ${route.stops} stop${route.stops === 1 ? "" : "s"}`));
          }
          recoveryOutput.append(el("small", "", "Flight status calls may be billed by the configured operational provider. No booking was changed."));
        } catch (error) {
          recoveryOutput.replaceChildren(el("p", "scenario-error", error.message || "Disruption lookup timed out."));
        } finally { recover.disabled = false; }
      });
      card.append(carrier, times, fare, select, recover, recoveryOutput);
      const details = [];
      const originCode = path.first?.origin?.iata_code;
      const destinationCode = path.last?.destination?.iata_code;
      if (originCode && destinationCode) details.push(`${originCode} → ${destinationCode}`);
      if (path.durationMinutes !== null) details.push(`${Math.floor(path.durationMinutes / 60)}h ${path.durationMinutes % 60}m total`);
      if (path.layovers.length) details.push(`Via ${path.layovers.join(", ")}`);
      if ((offer.slices || []).length > 1) {
        const returningPath = journey({ slices: [offer.slices[1]] });
        details.push(`Return ${returningPath.departure}–${returningPath.arrival}${returningPath.stops ? ` · ${returningPath.stops} stop${returningPath.stops === 1 ? "" : "s"}` : " · nonstop"}`);
      }
      const passenger = offer.passengers?.[0];
      const checked = passenger?.baggages?.find((bag) => bag.type === "checked");
      if (checked) details.push(`${checked.quantity ?? 0} checked bag${checked.quantity === 1 ? "" : "s"}`);
      const cabin = passenger?.cabin_class || passenger?.cabin_class_marketing_name;
      if (cabin) details.push(cabin.replaceAll("_", " "));
      const changes = offer.conditions?.change_before_departure;
      const refunds = offer.conditions?.refund_before_departure;
      if (changes && typeof changes.allowed === "boolean") details.push(changes.allowed ? "Changes allowed" : "Changes not allowed");
      if (refunds && typeof refunds.allowed === "boolean") details.push(refunds.allowed ? "Refund allowed" : "Non-refundable");
      if (offer.expires_at) {
        const expiry = new Date(offer.expires_at);
        if (!Number.isNaN(expiry.getTime())) details.push(`Offer expires ${new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }).format(expiry)}`);
      }
      if (details.length) card.append(el("div", "flight-meta", details.join(" · ")));
      const extraSegments = path.segments.length > 1
        ? path.segments.map((segment) => `${segment.operating_carrier?.name || segment.marketing_carrier?.name || "Carrier"} ${segment.marketing_carrier_flight_number || ""}`).join(" · ")
        : "";
      if (extraSegments) card.append(el("div", "flight-meta", extraSegments));
      if (decision) {
        const explanation = document.createElement("details");
        const summary = document.createElement("summary"); summary.textContent = "Why this score?";
        explanation.append(summary);
        for (const reason of decision.reasons || []) explanation.append(el("p", "score-reason", reason));
        for (const disadvantage of decision.disadvantages || []) explanation.append(el("p", "score-limitation", disadvantage));
        explanation.append(el("p", "score-limitation", "Scores are relative to this search and are not probabilities. Missing data is ignored. Fewer stops is not a certified connection-safety assessment."));
        card.append(explanation);
      }
      list.append(card);
      showDelayPrediction(card, offer, path);
    }
    results.append(list);
    appendFareForecast(results, offers);
    appendWhatIfPanel(results);
    if (providerCurrencyNote) results.append(el("p", "results-disclaimer", providerCurrencyNote));
    results.hidden = false;
  }

  function compactOffer(offer) {
    const path = journey(offer);
    const passenger = offer.passengers?.[0];
    const bags = passenger?.baggages?.filter((item) => item.type === "checked") || [];
    const changes = offer.conditions?.change_before_departure?.allowed;
    const refunds = offer.conditions?.refund_before_departure?.allowed;
    return {
      offer_id: offer.id, price: Number(offer.total_amount), currency: offer.total_currency,
      duration_minutes: path.durationMinutes, stops: path.stops,
      live_mode: offer.live_mode, demo_data: Boolean(offer.demo_data),
      airline_code: path.airlineCode, flight_number: path.flightNumber,
      origin: path.first?.origin?.iata_code, destination: path.first?.destination?.iata_code,
      scheduled_departure: path.first?.departing_at,
      baggage_count: bags.length ? bags.reduce((sum, item) => sum + Number(item.quantity || 0), 0) : null,
      flexibility: typeof changes === "boolean" || typeof refunds === "boolean"
        ? [changes, refunds].filter((value) => typeof value === "boolean").filter(Boolean).length
          / [changes, refunds].filter((value) => typeof value === "boolean").length : null,
    };
  }

  async function requestDecisionRanking(offers) {
    try {
      const response = await fetch("/api/flights/rank", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ offers: offers.map(compactOffer), preference: decisionPreference }),
        signal: AbortSignal.timeout(8000),
      });
      const data = await response.json();
      return response.ok && data.status === "ok" ? data : null;
    } catch { return null; }
  }

  async function appendFareForecast(container, offers) {
    if (!lastSearchPayload || !offers.length) return;
    const currencies = [...new Set(offers.map((offer) => offer.total_currency).filter(Boolean))];
    for (const currency of currencies) {
      const currentFare = Math.min(...offers.filter((offer) => offer.total_currency === currency).map((offer) => Number(offer.total_amount)).filter(Number.isFinite));
      if (!Number.isFinite(currentFare)) continue;
      const panel = el("section", "fare-forecast");
      panel.append(el("h4", "", `Fare observations · ${currency}`));
      panel.append(el("p", "", `Current lowest provider offer: ${priceLabel({total_amount: currentFare, total_currency: currency})}`));
      panel.append(el("p", "fare-forecast-status", "Checking timestamped observations…"));
      container.append(panel);
      const cacheKey = `${lastSearchPayload.origin}:${lastSearchPayload.destination}:${lastSearchPayload.departure_date}:${lastSearchPayload.return_date || ""}:${currency}:${currentFare}`;
      let forecast = fareForecastCache.get(cacheKey);
      if (!forecast) {
        try {
          const response = await fetch("/api/fare-forecast", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({...lastSearchPayload, currency, current_fare: currentFare}), signal: AbortSignal.timeout(8000),
          });
          forecast = await response.json();
          if (!response.ok) throw new Error(forecast.message || "Fare history is unavailable.");
          fareForecastCache.set(cacheKey, forecast);
        } catch { forecast = {status: "unavailable", message: "Fare history could not be loaded."}; }
      }
      const status = panel.querySelector(".fare-forecast-status");
      status.textContent = forecast.status === "trend_available"
        ? `${forecast.forecast_direction.replaceAll("_", " ")} · ${forecast.confidence} confidence from ${forecast.observation_count} observations over ${forecast.historical_period_days} days. ${forecast.recommended_action}`
        : "A reliable fare trend is not available yet. ENCHANT records only live provider fares observed over time; no historical price is invented.";
      const points = forecast.observed_prices || [];
      if (points.length) {
        const chart = el("div", "fare-chart");
        const low = Math.min(...points.map((point) => Number(point.lowest_price)));
        const high = Math.max(...points.map((point) => Number(point.lowest_price)));
        for (const point of points) {
          const value = Number(point.lowest_price);
          const column = el("div", "fare-chart-column");
          const bar = el("span", "fare-chart-bar");
          bar.style.height = `${high === low ? 100 : 24 + ((value - low) / (high - low)) * 76}%`;
          bar.title = `${priceLabel({total_amount:value,total_currency:currency})} · ${new Date(point.observed_at).toLocaleString()}`;
          column.append(bar, el("small", "", new Date(point.observed_at).toLocaleDateString()));
          chart.append(column);
        }
        panel.append(chart, el("small", "", "Bars are observed live offer lows; each query is a timestamped sample, not a guaranteed market index."));
      }
      for (const limitation of forecast.limitations || []) panel.append(el("small", "", limitation));
    }
  }

  function appendWhatIfPanel(container) {
    if (!lastSearchPayload) return;
    const panel = el("section", "what-if-panel");
    panel.append(el("h4", "", "What if? · search real alternatives"));
    panel.append(el("p", "", "Compare up to three fresh provider searches. Provider search limits or fees may apply. Prices are never estimated and no booking is changed."));
    const rows = el("div", "scenario-rows");
    const knownCurrencies = [...new Set(currentOffers.map(item => item.total_currency).filter(Boolean))];
    const currencyOptions = knownCurrencies.length ? knownCurrencies : [lastSearchPayload.currency];
    const scenarioRows = [];
    function addScenario() {
      const index = scenarioRows.length + 1;
      const controls = el("div", "what-if-controls");
      const dateShift = el("select"); dateShift.setAttribute("aria-label", `Scenario ${index} date change`);
      [["0", "Same day"], ["-1", "One day earlier"], ["1", "One day later"], ["7", "One week later"]].forEach(([value, label]) => { const option = el("option", "", label); option.value = value; dateShift.append(option); });
      const stops = el("select"); stops.setAttribute("aria-label", `Scenario ${index} maximum stops`);
      [["any", "Any stops"], ["0", "Direct only"], ["1", "At most one stop"]].forEach(([value, label]) => { const option = el("option", "", label); option.value = value; stops.append(option); });
      const cabin = el("select"); cabin.setAttribute("aria-label", `Scenario ${index} cabin`);
      [["economy", "Economy"], ["premium_economy", "Premium economy"], ["business", "Business"], ["first", "First"]].forEach(([value, label]) => { const option = el("option", "", label); option.value = value; cabin.append(option); });
      cabin.value = lastSearchPayload.cabin_class;
      const budget = el("input", "price-filter"); budget.type = "number"; budget.min = "0"; budget.step = "any"; budget.placeholder = "Budget cap (optional)"; budget.setAttribute("aria-label", `Scenario ${index} budget cap`);
      const budgetCurrency = el("select"); budgetCurrency.setAttribute("aria-label", `Scenario ${index} budget currency`);
      for (const code of currencyOptions) { const option = el("option", "", code); option.value = code; budgetCurrency.append(option); }
      const origin = el("input", "price-filter"); origin.value = lastSearchPayload.origin; origin.maxLength = 3; origin.setAttribute("aria-label", `Scenario ${index} origin IATA code`);
      const destination = el("input", "price-filter"); destination.value = lastSearchPayload.destination; destination.maxLength = 3; destination.setAttribute("aria-label", `Scenario ${index} destination IATA code`);
      controls.append(el("strong", "", `Scenario ${index}`), dateShift, origin, destination, stops, cabin, budget, budgetCurrency);
      rows.append(controls);
      scenarioRows.push({dateShift, origin, destination, stops, cabin, budget, budgetCurrency});
    }
    addScenario();
    const add = el("button", "choose-flight", "Add scenario"); add.type = "button";
    add.addEventListener("click", () => { if (scenarioRows.length < 3) addScenario(); add.disabled = scenarioRows.length >= 3; });
    const run = el("button", "choose-flight", "Compare scenarios"); run.type = "button";
    const output = el("div", "scenario-output");
    run.addEventListener("click", async () => {
      run.disabled = true; add.disabled = true; output.replaceChildren(el("p", "", "Searching the configured flight provider…"));
      const scenarios = scenarioRows.map(({dateShift, origin, destination, stops, cabin, budget, budgetCurrency}) => {
        const shift = Number(dateShift.value); const date = new Date(`${lastSearchPayload.departure_date}T12:00:00Z`); date.setUTCDate(date.getUTCDate() + shift);
        const shiftedReturn = lastSearchPayload.return_date ? new Date(`${lastSearchPayload.return_date}T12:00:00Z`) : null;
        if (shiftedReturn) shiftedReturn.setUTCDate(shiftedReturn.getUTCDate() + shift);
        const scenario = {origin: origin.value.trim().toUpperCase(), destination: destination.value.trim().toUpperCase(), departure_date: date.toISOString().slice(0, 10), return_date: shiftedReturn ? shiftedReturn.toISOString().slice(0, 10) : null, max_stops: stops.value === "any" ? null : Number(stops.value), cabin_class: cabin.value};
        if (budget.value) { scenario.budget_limit = Number(budget.value); scenario.budget_currency = budgetCurrency.value; }
        return scenario;
      });
      try {
        const response = await fetch("/api/flights/scenarios", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({base_search: lastSearchPayload, scenarios}), signal: AbortSignal.timeout(160000)});
        const data = await response.json(); output.replaceChildren();
        if (!response.ok || !Array.isArray(data.results)) { output.append(el("p", "scenario-error", data.message || "Scenario search is unavailable.")); return; }
        for (const row of data.results) {
          const search = row.search; const scenario = row.changes; const card = el("article", "scenario-card");
          card.append(el("h5", "", `Scenario ${row.scenario}`));
          if (!search || !["ok", "demo"].includes(search.status)) { card.append(el("p", "scenario-error", search?.message || "Scenario search is unavailable.")); output.append(card); continue; }
          let alternatives = search.offers || [];
          if (scenario.budget_limit !== undefined) alternatives = alternatives.filter(item => item.total_currency === scenario.budget_currency && Number(item.total_amount) <= scenario.budget_limit);
          if (!alternatives.length) { card.append(el("p", "", "No provider offers matched this scenario and budget.")); output.append(card); continue; }
          const ranked = await requestDecisionRanking(alternatives); const best = ranked?.ranked_offers?.[0];
          const bestOffer = alternatives.find(item => item.id === best?.offer_id) || alternatives[0]; const bestPath = journey(bestOffer);
          const baselinePrices = currentOffers.filter(item => item.total_currency === bestOffer.total_currency).map(item => Number(item.total_amount)).filter(Number.isFinite);
          const alternativePrice = Number(bestOffer.total_amount); const baselinePrice = baselinePrices.length ? Math.min(...baselinePrices) : null;
          const priceChange = baselinePrice === null ? "" : ` · ${(alternativePrice - baselinePrice) < 0 ? "saves " : "costs "}${new Intl.NumberFormat(undefined, {style: "currency", currency: bestOffer.total_currency}).format(Math.abs(alternativePrice - baselinePrice))} vs current cheapest`;
          const baselineDurations = currentOffers.map(item => journey(item).durationMinutes).filter(Number.isFinite);
          const baselineDuration = baselineDurations.length ? Math.min(...baselineDurations) : null;
          const durationDelta = baselineDuration === null || bestPath.durationMinutes === null ? null : bestPath.durationMinutes - baselineDuration;
          const durationChange = durationDelta === null ? "" : ` · ${durationDelta < 0 ? "saves " : durationDelta > 0 ? "adds " : "same duration: "}${Math.abs(durationDelta)} min vs current fastest`;
          card.append(el("p", "", `${search.demo_data ? "DEMO · " : "PROVIDER · "}${alternatives.length} matching offer${alternatives.length === 1 ? "" : "s"}. Best: ${priceLabel(bestOffer)}, ${bestPath.durationMinutes === null ? "duration unavailable" : `${Math.floor(bestPath.durationMinutes / 60)}h ${bestPath.durationMinutes % 60}m`}, ${bestPath.stops} stop${bestPath.stops === 1 ? "" : "s"}${best?.score === undefined ? "" : `, decision score ${best.score}/100`}${priceChange}${durationChange}.`));
          const apply = el("button", "choose-flight", "Apply scenario to search"); apply.type = "button";
          apply.addEventListener("click", () => { document.querySelector("#origin").value = scenario.origin; document.querySelector("#destination").value = scenario.destination; document.querySelector("#departure-date").value = scenario.departure_date; document.querySelector("#return-date").value = scenario.return_date || ""; airportState.set("origin", {code: scenario.origin}); airportState.set("destination", {code: scenario.destination}); document.querySelector("#cabin-class").value = scenario.cabin_class; document.querySelector("#max-stops").value = scenario.max_stops === null ? "" : String(scenario.max_stops); document.querySelector("#currency").value = scenario.budget_currency || lastSearchPayload.currency; form.requestSubmit(); });
          card.append(apply); output.append(card);
        }
      } catch (error) { output.replaceChildren(el("p", "scenario-error", error.message || "Scenario request timed out.")); }
      finally { run.disabled = false; add.disabled = scenarioRows.length >= 3; }
    });
    panel.append(rows, add, run, output); container.append(panel);
  }

  function showDelayPrediction(card, offer, path) {
    const panel = el("section", "delay-panel");
    panel.append(el("h4", "", "Delay intelligence"));
    const disclaimer = "Delay predictions are estimates, not guarantees. Actual flight operations may change.";
    if (offer.demo_data || offer.live_mode === false) {
      panel.append(el("p", "delay-unavailable", "Unavailable for synthetic demo or sandbox offers."), el("small", "", disclaimer));
      card.append(panel);
      return;
    }
    const status = el("p", "delay-loading", "Checking the historical punctuality dataset…");
    panel.append(status, el("small", "", disclaimer));
    card.append(panel);
    const first = path.first;
    const request = {
      flight_number: path.flightNumber || "",
      airline_code: path.airlineCode,
      origin: first?.origin?.iata_code || "",
      destination: first?.destination?.iata_code || "",
      scheduled_departure: first?.departing_at || "",
      scheduled_arrival: first?.arriving_at || null,
    };
    if (!request.flight_number || !request.airline_code || !request.origin || !request.destination || !request.scheduled_departure) {
      status.textContent = "Delay estimate unavailable: the provider did not return enough scheduled flight details.";
      status.className = "delay-unavailable";
      return;
    }
    fetch("/api/flights/delay-prediction", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
    }).then(async (response) => {
      const data = await response.json();
      if (!response.ok) throw new Error(data.message || "Prediction service unavailable.");
      status.remove();
      if (data.status !== "ok") {
        panel.append(el("p", "delay-unavailable", data.message || "Not enough historical data to estimate delay."));
      } else {
        panel.classList.add(`risk-${data.risk_level}`);
        const values = el("div", "delay-values");
        values.append(
          el("span", "", `Departure delay: ${data.predicted_departure_delay_minutes} min`),
          el("span", "", `Arrival delay: ${data.predicted_arrival_delay_minutes} min`),
          el("span", "", `Delay probability: ${Math.round(data.delay_probability * 100)}%`),
          el("span", "", `Risk: ${data.risk_level}`),
        );
        const confidence = el("span", "confidence-badge", `Confidence: ${data.confidence}`);
        confidence.title = "Confidence reflects historical sample size only; it is not a validated calibration score.";
        values.append(confidence);
        panel.append(values);
        panel.append(el("small", "", `Historical group average · n=${data.sample_size} · ${data.data_freshness?.latest_record_date ? `data through ${data.data_freshness.latest_record_date}` : ""}`));
      }
      const why = document.createElement("details");
      const summary = document.createElement("summary"); summary.textContent = "Why is this flight predicted to be delayed?";
      why.append(summary);
      for (const factor of data.contributing_factors || []) {
        const description = factor.factor === "historical punctuality"
          ? `Historical ${factor.scope} performance: ${Math.round((1 - factor.delay_probability) * 100)}% departed within ${factor.delay_probability_threshold_minutes} minutes (${factor.sample_size} flights).`
          : String(factor.factor);
        why.append(el("p", "", description));
      }
      for (const limitation of data.limitations || []) why.append(el("p", "delay-limitation", limitation));
      if (data.prediction_timestamp) why.append(el("p", "delay-meta", `Updated ${new Date(data.prediction_timestamp).toLocaleString()} · ${data.model || "historical baseline"}`));
      panel.append(why);
    }).catch((error) => {
      status.textContent = error.message || "Delay prediction is currently unavailable.";
      status.className = "delay-unavailable";
    });
  }

  async function compareCurrentOffers() {
    if (!offerRequestId) return;
    showState("Comparing provider offers…", "Fetching the offer request from the configured flight provider.");
    try {
      const response = await fetch("/api/flights/compare", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ offer_request_id: offerRequestId }),
      });
      const data = await response.json();
      if (!response.ok || data.status !== "ok") throw new Error(data.message || "Comparison is unavailable.");
      const cheapest = Object.entries(data.lowest_price_by_currency || {})
        .map(([currency, offer]) => `Lowest ${currency} fare: ${offer.price} (${offer.offer_id}).`)
        .join(" ");
      const fastest = data.fastest_offer_id ? ` Fastest itinerary: ${data.fastest_offer_id}.` : " Duration data is unavailable.";
      const fewest = data.fewest_stops_offer_id ? ` Fewest stops: ${data.fewest_stops_offer_id}.` : " Stop data is unavailable.";
      showState(data.demo_data ? "Demo comparison · not live" : "Comparison ready", `${data.demo_warning || ""} ${cheapest || "No comparable prices were returned."}${fastest}${fewest}`);
      const back = el("button", "choose-flight", "Back to flight options");
      back.type = "button";
      back.addEventListener("click", renderOffers);
      results.firstElementChild.append(back);
    } catch (error) {
      showState("Couldn’t compare these flights", error.message || "Try again in a moment.", true);
    }
  }

  document.querySelectorAll(".trip").forEach((button) => {
    button.addEventListener("click", () => {
      tripType = button.dataset.trip;
      document.querySelectorAll(".trip").forEach((item) => item.classList.toggle("active", item === button));
      returning.disabled = tripType === "one-way";
      returning.required = tripType === "round-trip";
      document.querySelector(".return-field").style.opacity = tripType === "one-way" ? ".45" : "1";
      if (tripType === "one-way") returning.value = "";
    });
  });

  document.querySelector("#swap").addEventListener("click", () => {
    const origin = document.querySelector("#origin");
    const destination = document.querySelector("#destination");
    [origin.value, destination.value] = [destination.value, origin.value];
    const originState = airportState.get(origin.id);
    const destinationState = airportState.get(destination.id);
    airportState.set(origin.id, destinationState);
    airportState.set(destination.id, originState);
  });

  const countryNames = new Intl.DisplayNames([navigator.language || "en"], { type: "region" });
  function countryName(code) {
    if (!code) return "Country unavailable";
    try { return countryNames.of(code) || code; } catch { return code; }
  }

  function closePanel(input, panel) {
    panel.classList.remove("open");
    input.setAttribute("aria-expanded", "false");
  }

  function parsePassengerAges(id, minimum, maximum) {
    const input = document.querySelector(`#${id}`);
    const raw = input.value.trim();
    input.setCustomValidity("");
    if (!raw) return [];
    const values = raw.split(",").map((part) => Number(part.trim()));
    if (values.some((value) => !Number.isInteger(value) || value < minimum || value > maximum)) {
      input.setCustomValidity(`Enter comma-separated ages from ${minimum} through ${maximum}.`);
      input.reportValidity();
      throw new Error(`Check ${id.replaceAll("-", " ")} and enter valid ages.`);
    }
    return values;
  }

  async function searchPlaces(input, panel) {
    const query = input.value.trim();
    panel.replaceChildren();
    closePanel(input, panel);
    if (!backendAvailable || !query) return;
    const requestVersion = (airportRequests.get(input.id) || 0) + 1;
    airportRequests.set(input.id, requestVersion);
    const cached = airportCache.get(query.toLocaleLowerCase());
    if (cached?.length) {
      paintAirports(input, panel, cached);
      return;
    }
    panel.append(el("div", "airport-message", "Searching airports…"));
    panel.classList.add("open");
    input.setAttribute("aria-expanded", "true");
    try {
      const response = await fetch("/api/airports/search", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query }),
      });
      const data = await response.json();
      if (airportRequests.get(input.id) !== requestVersion || input.value.trim() !== query) return;
      if (!response.ok || data.status !== "ok") throw new Error(data.message || "Airport suggestions are temporarily unavailable.");
      const places = (data.airports || []).filter((place) => place.iata_code && place.type === "airport").slice(0, 10);
      if (places.length) airportCache.set(query.toLocaleLowerCase(), places);
      paintAirports(input, panel, places);
    } catch (error) {
      if (airportRequests.get(input.id) !== requestVersion || input.value.trim() !== query) return;
      panel.replaceChildren(el("div", "airport-message", error.message || "Airport suggestions could not be loaded. Try again."));
    }
  }

  function paintAirports(input, panel, places) {
    panel.replaceChildren();
    if (!places.length) {
      panel.append(el("div", "airport-message", "No matching airports found. Try a city, airport name, country, or IATA code."));
      panel.classList.add("open");
      input.setAttribute("aria-expanded", "true");
      return;
    }
    places.forEach((place, index) => {
        const option = el("button", "airport-option");
        option.type = "button";
        option.id = `${input.id}-airport-${index}`;
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", "false");
        const city = place.city || place.name || "Airport";
        const title = el("span", "airport-option-title", city);
        const detail = el("span", "airport-option-detail", place.name || "Airport");
        const code = el("span", "airport-option-code", place.iata_code);
        const country = el("span", "airport-option-country", `${place.iata_code} · ${place.country_name || countryName(place.country_code)}`);
        option.append(title, detail, code, country);
        option.addEventListener("click", () => {
          selectAirport(input, panel, place);
        });
        panel.append(option);
    });
    panel.classList.add("open");
    input.setAttribute("aria-expanded", "true");
  }

  function selectAirport(input, panel, place) {
    input.value = place.iata_code;
    airportState.set(input.id, { code: place.iata_code, place });
    input.setAttribute("aria-activedescendant", "");
    closePanel(input, panel);
  }

  for (const [inputId, panelId] of [["origin", "origin-suggestions"], ["destination", "destination-suggestions"]]) {
    const input = document.getElementById(inputId);
    const panel = document.getElementById(panelId);
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", panelId);
    input.setAttribute("aria-expanded", "false");
    panel.setAttribute("role", "listbox");
    // The form's initial route is a known example route; every edit clears the selected code.
    if (/^[A-Z]{3}$/.test(input.value)) airportState.set(inputId, { code: input.value });
    if (standalonePreview) continue;
    let debounce;
    let highlighted = -1;
    input.addEventListener("input", () => {
      airportState.delete(inputId);
      input.removeAttribute("aria-activedescendant");
      clearTimeout(debounce);
      debounce = setTimeout(() => searchPlaces(input, panel), 250);
    });
    input.addEventListener("keydown", (event) => {
      const options = [...panel.querySelectorAll("button[role=option]")];
      if (event.key === "ArrowDown" && options.length) {
        event.preventDefault(); highlighted = Math.min(highlighted + 1, options.length - 1);
      } else if (event.key === "ArrowUp" && options.length) {
        event.preventDefault(); highlighted = Math.max(highlighted - 1, 0);
      } else if (event.key === "Enter" && panel.classList.contains("open")) {
        if (highlighted >= 0 && options[highlighted]) { event.preventDefault(); options[highlighted].click(); }
      } else if (event.key === "Escape") {
        closePanel(input, panel); input.removeAttribute("aria-activedescendant"); highlighted = -1;
      }
      options.forEach((option, index) => {
        option.setAttribute("aria-selected", String(index === highlighted));
        if (index === highlighted) { input.setAttribute("aria-activedescendant", option.id); option.scrollIntoView({ block: "nearest" }); }
      });
    });
    input.addEventListener("blur", () => setTimeout(() => closePanel(input, panel), 140));
    document.addEventListener("pointerdown", (event) => {
      if (event.target !== input && !panel.contains(event.target)) closePanel(input, panel);
    });
  }

  departure.addEventListener("change", () => {
    returning.min = departure.value || today;
    if (returning.value && returning.value < departure.value) returning.value = "";
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (standalonePreview || !backendAvailable) {
      showState("Preview website only", "Flight search needs the ENCHANT server and provider configuration. The shared website preview does not contain live flight data.");
      return;
    }
    if (!form.reportValidity()) return;
    const originInput = document.querySelector("#origin");
    const destinationInput = document.querySelector("#destination");
    const origin = airportState.get("origin")?.code || "";
    const destination = airportState.get("destination")?.code || "";
    if (!/^[A-Z]{3}$/.test(origin) || !/^[A-Z]{3}$/.test(destination)) {
      showState("Choose an airport first", "Select a matching airport or city suggestion so ENCHANT can search with its IATA code.", true);
      return;
    }
    if (origin === destination) {
      showState("Choose two different airports", "Origin and destination must be different airports.", true);
      return;
    }
    if (tripType === "round-trip" && returning.value < departure.value) {
      returning.setCustomValidity("Return date must be on or after the departure date.");
      returning.reportValidity();
      return;
    }
    returning.setCustomValidity("");
    let childrenAges, infantAges;
    try {
      childrenAges = parsePassengerAges("children-ages", 2, 17);
      infantAges = parsePassengerAges("infant-ages", 0, 1);
    } catch (error) { showState("Check passenger ages", error.message, true); return; }
    const payload = {
      origin, destination, departure_date: departure.value,
      return_date: tripType === "round-trip" ? returning.value || null : null,
      adults: Number(document.querySelector("#adults").value), children_ages: childrenAges, infant_ages: infantAges,
      cabin_class: document.querySelector("#cabin-class").value, currency: document.querySelector("#currency").value,
      max_stops: document.querySelector("#max-stops").value === "" ? null : Number(document.querySelector("#max-stops").value),
    };
    searchButton.disabled = true;
    showState("Looking for your flight…", "Checking the configured provider for current availability and fares.");
    try {
      const response = await fetch("/api/flights/search", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(150000),
      });
      const data = await response.json();
      if (!response.ok || data.status === "provider_error" || data.status === "provider_misconfigured") {
        throw new Error(data.message || "The provider could not complete this search.");
      }
      if (data.status !== "ok" && data.status !== "demo") {
        const title = data.status === "provider_not_configured" ? "Live flights aren’t connected yet" : "Flight search unavailable";
        const message = data.message || "Configure FLIGHT_PROVIDER=duffel and DUFFEL_ACCESS_TOKEN on the server to search real inventory.";
        showState(title, message);
        const retry = el("button", "choose-flight", "Try search again");
        retry.type = "button";
        retry.addEventListener("click", () => form.requestSubmit());
        results.firstElementChild.append(retry);
        return;
      }
      offerRequestId = data.offer_request_id;
      currentOffers = data.offers || [];
      lastSearchPayload = payload;
      decisionPreference = "best_value";
      decisionScores = new Map();
      const ranking = await requestDecisionRanking(currentOffers);
      decisionScores = new Map((ranking?.ranked_offers || []).map((row) => [row.offer_id, row]));
      providerCurrencyNote = data.currency_note || "";
      offerFilters.sort = "recommended"; offerFilters.stops = "any"; offerFilters.minPrice = ""; offerFilters.maxPrice = ""; offerFilters.airline = "all"; offerFilters.currency = "all";
      if (currentOffers.length === 0) {
        showState("No offers came back", "The provider returned no available offers for this search. Try different dates or nearby airports.");
        return;
      }
      renderOffers();
      if (data.demo_data || data.live_mode === false) {
        const note = el("p", "results-disclaimer", data.demo_warning || "Provider test inventory · not purchasable tickets");
        results.append(note);
      }
    } catch (error) {
      showState("Search couldn’t be completed", error.message || "Check the provider connection and try again.", true);
    } finally {
      searchButton.disabled = false;
    }
  });
})();
