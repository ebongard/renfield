"""`DocumentDateWindow`: parsing LLM-built params and the SQL it renders."""
from __future__ import annotations

from datetime import date

import pytest

from services.document_date_window import DocumentDateWindow

pytestmark = pytest.mark.unit


def test_empty_params_give_an_empty_window_that_renders_nothing():
    window, error = DocumentDateWindow.from_params({"query": "x", "top_k": 5})
    assert error is None
    assert not window
    assert window.sql(tz_name="Europe/Berlin") == ("", {})


def test_valid_bounds_are_parsed_and_echoed():
    window, error = DocumentDateWindow.from_params(
        {"date_from": "2025-01-01", "date_to": "2025-12-31", "added_after": "", "added_before": None}
    )
    assert error is None
    assert window == DocumentDateWindow(date_from=date(2025, 1, 1), date_to=date(2025, 12, 31))
    assert window.filters_document_date and not window.filters_upload
    assert window.as_params() == {"date_from": "2025-01-01", "date_to": "2025-12-31"}


@pytest.mark.parametrize("params", [
    {"date_from": "2025"},
    {"date_to": "31.12.2025"},
    {"added_after": "2025-13-01"},
    {"added_before": "2025-02-30"},
    {"date_from": 2025},
])
def test_an_invalid_day_is_an_error(params):
    window, error = DocumentDateWindow.from_params(params)
    assert not window
    assert "must be a date YYYY-MM-DD" in error


@pytest.mark.parametrize("params", [
    {"date_from": "2025-12-31", "date_to": "2025-01-01"},
    {"added_after": "2026-12-22", "added_before": "2026-12-01"},
])
def test_a_reversed_window_is_an_error(params):
    window, error = DocumentDateWindow.from_params(params)
    assert not window
    assert "is after" in error


def test_document_date_bounds_keep_undated_documents():
    sql, params = DocumentDateWindow(date_from=date(2025, 1, 1)).sql(tz_name="UTC")
    assert "d.document_date IS NULL OR d.document_date >= :dw_date_from" in sql
    assert params == {"dw_date_from": date(2025, 1, 1)}
    assert "created_at" not in sql


def test_upload_bounds_compare_the_local_day():
    sql, params = DocumentDateWindow(added_before=date(2026, 12, 21)).sql(tz_name="Europe/Berlin", alias="x")
    assert "CAST((x.created_at AT TIME ZONE 'UTC') AT TIME ZONE :dw_tz AS DATE) <= :dw_added_before" in sql
    assert params == {"dw_tz": "Europe/Berlin", "dw_added_before": date(2026, 12, 21)}
    assert "document_date" not in sql


def test_paperless_older_names_mean_the_document_date():
    window, error = DocumentDateWindow.from_params({"created_after": "2025-01-01", "created_before": "2025-12-31"})
    assert error is None
    assert window.as_params() == {"date_from": "2025-01-01", "date_to": "2025-12-31"}


def test_an_older_name_that_agrees_with_the_new_one_is_fine():
    window, error = DocumentDateWindow.from_params({"created_after": "2025-01-01", "date_from": "2025-01-01"})
    assert error is None and window.as_params() == {"date_from": "2025-01-01"}


def test_an_older_name_that_contradicts_the_new_one_is_an_error():
    window, error = DocumentDateWindow.from_params({"created_after": "2024-01-01", "date_from": "2025-01-01"})
    assert not window and "contradicts 'date_from'" in error


def test_the_callers_params_are_not_changed_by_an_alias():
    params = {"created_after": "2025-01-01"}
    DocumentDateWindow.from_params(params)
    assert params == {"created_after": "2025-01-01"}


def test_a_rows_own_date_inside_the_window_matches_it_too():
    window = DocumentDateWindow(date_from=date(2027, 1, 1), date_to=date(2027, 12, 31))
    sql, params = window.sql(tz_name="UTC", own_date="df.obligation_date")
    assert sql.count(" OR (df.obligation_date IS NOT NULL AND df.obligation_date >= :dw_date_from "
                     "AND df.obligation_date <= :dw_date_to)") == 1
    assert params == {"dw_date_from": date(2027, 1, 1), "dw_date_to": date(2027, 12, 31)}


def test_without_an_own_date_the_sql_is_what_it_was():
    window = DocumentDateWindow(date_from=date(2027, 1, 1), date_to=date(2027, 12, 31))
    assert window.sql(tz_name="UTC") == window.sql(tz_name="UTC", own_date=None)
    assert "obligation_date" not in window.sql(tz_name="UTC")[0]


def test_an_upload_window_is_not_widened_by_a_rows_own_date():
    sql, _ = DocumentDateWindow(added_after=date(2026, 12, 1)).sql(tz_name="UTC", own_date="df.obligation_date")
    assert "obligation_date" not in sql
