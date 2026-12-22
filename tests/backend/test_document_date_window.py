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
