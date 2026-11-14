from datetime import date, timedelta

from enchant_mcp.delay_prediction import (
    HistoricalFlight,
    evaluate_chronologically,
    predict_delay,
    parse_bts_rows,
)


def history(count=100, start=date(2026, 1, 1)):
    return [
        HistoricalFlight(
            flight_date=start + timedelta(days=index),
            airline_code="AI",
            origin="DEL",
            destination="BOM",
            departure_delay=20 if index % 4 == 0 else 0,
            arrival_delay=12 if index % 4 == 0 else 0,
            scheduled_hour=9,
        )
        for index in range(count)
    ]


def test_bts_csv_parser_reads_supported_bts_fields_and_skips_incomplete_rows():
    rows = [
        {"FlightDate": "2025-01-01", "Reporting_Airline": "AI", "Origin": "DEL", "Dest": "BOM",
         "DepDelayMinutes": "18", "ArrDelayMinutes": "12", "CRSDepTime": "915"},
        {"FlightDate": "bad", "Reporting_Airline": "AI", "Origin": "DEL", "Dest": "BOM",
         "DepDelayMinutes": "18", "ArrDelayMinutes": "12", "CRSDepTime": "915"},
    ]
    result = parse_bts_rows(rows)
    assert len(result) == 1
    assert (result[0].airline_code, result[0].origin, result[0].scheduled_hour) == ("AI", "DEL", 9)


def test_prediction_uses_history_and_exposes_sample_confidence_and_limits():
    result = predict_delay(
        flight_number="AI 101", airline_code="AI", origin="DEL", destination="BOM",
        scheduled_departure="2027-05-10T09:00:00+05:30", records=history(),
    )
    assert result["status"] == "ok"
    assert result["sample_size"] == 100
    assert result["delay_probability"] == 0.25
    assert result["predicted_departure_delay_minutes"] == 5
    assert result["confidence"] == "medium"
    assert result["data_sources"]
    assert result["limitations"]
    assert result["prediction_timestamp"].endswith("+00:00")


def test_prediction_does_not_use_future_rows_that_already_exist_in_a_file():
    known = history(50, date.today() - timedelta(days=100))
    future = history(50, date.today() + timedelta(days=30))
    result = predict_delay(
        flight_number="AI 101", airline_code="AI", origin="DEL", destination="BOM",
        scheduled_departure="2028-05-10T09:00:00Z", records=known + future,
    )
    assert result["status"] == "ok"
    assert result["sample_size"] == 50


def test_prediction_is_unavailable_for_insufficient_history_without_any_estimate():
    result = predict_delay(
        flight_number="AI 101", airline_code="AI", origin="DEL", destination="BOM",
        scheduled_departure="2027-05-10T09:00:00Z", records=history(12),
    )
    assert result["status"] == "insufficient_data"
    assert result["predicted_departure_delay_minutes"] is None
    assert result["delay_probability"] is None


def test_chronological_evaluation_reports_error_calibration_and_group_metrics():
    result = evaluate_chronologically(history(160))
    assert result["status"] == "ok"
    assert result["train_size"] + result["test_size"] == 160
    assert result["test_size"] == 32
    assert result["departure_delay_mae_minutes"] is not None
    assert result["delay_probability_brier_score"] is not None
    assert result["delay_probability_expected_calibration_error_10_bins"] is not None
    assert result["performance_by_airline"]
    assert result["performance_by_route"]
    assert result["performance_by_departure_time_6h_bucket"]


def test_chronological_evaluation_needs_enough_observations():
    assert evaluate_chronologically(history(20))["status"] == "insufficient_data"
