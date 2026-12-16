"""The obligations of one document belong together (#1742) -- the pure pieces:
grouping by document and the bundled reminder text."""
from __future__ import annotations

import datetime as dt

import pytest

from services.obligation_bundles import group_by_document

pytestmark = [pytest.mark.unit]


def test_rows_group_by_document_in_first_seen_order_each_by_input_order():
    rows = [("a", 1), ("b", 2), ("c", 1), ("d", None), ("e", 2), ("f", None)]
    groups = group_by_document(rows, lambda r: r[1])
    assert [[r[0] for r in g] for g in groups] == [["a", "c"], ["b", "e"], ["d"], ["f"]]


def test_a_row_without_a_document_is_never_merged():
    """Negative control: plugin obligations (no document) stay one entry each."""
    rows = [("x", None), ("y", None)]
    assert len(group_by_document(rows, lambda r: r[1])) == 2


def test_the_bundled_reminder_lists_every_deadline_and_flags_legal():
    from services.obligation_deadline_notifier import _build_bundle_message

    today = dt.date(2026, 6, 6)

    def item(kind, days, legal=False, amount=None):
        return {"kind": kind, "days_until": days, "ob_date": today + dt.timedelta(days=days),
                "legal_gate": legal, "amount_value": amount, "amount_currency": "EUR" if amount else None}

    title, body, urgency = _build_bundle_message(
        [item("rate_1", -2), item("rate_2", 0), item("widerspruch", 6, legal=True), item("rate_3", 9, amount=50)])
    assert title == "Fristen: 4 aus einem Dokument"
    lines = body.split("\n")
    assert lines[1:5] == [
        "• „rate_1“ überfällig seit 04.06.2026",
        "• „rate_2“ heute fällig (06.06.2026)",
        "• „widerspruch“ in 6 Tagen fällig (12.06.2026) ⚑",
        "• „rate_3“ in 9 Tagen fällig (15.06.2026), Betrag: 50 EUR",
    ]
    assert "/brain/review" in lines[-1] and urgency == "critical"


def test_a_bundle_far_out_and_without_legal_is_info():
    from services.obligation_deadline_notifier import _build_bundle_message

    today = dt.date(2026, 6, 6)
    items = [{"kind": k, "days_until": d, "ob_date": today + dt.timedelta(days=d), "legal_gate": False,
              "amount_value": None, "amount_currency": None} for k, d in (("a", 7), ("b", 13))]
    assert _build_bundle_message(items)[2] == "info"
