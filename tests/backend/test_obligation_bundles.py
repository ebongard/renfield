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


def _item(kind, days, legal=False, amount=None):
    today = dt.date(2026, 6, 6)
    return {"kind": kind, "days_until": days, "ob_date": today + dt.timedelta(days=days),
            "legal_gate": legal, "amount_value": amount, "amount_currency": "EUR" if amount else None}


def test_a_bundle_names_the_next_three_and_counts_the_rest_with_the_document():
    from services.obligation_deadline_notifier import _build_bundle_message

    items = [_item("rate_1", -2), _item("rate_2", 0), _item("widerspruch", 6, legal=True),
             _item("rate_3", 9, amount=50), _item("rate_4", 12)]
    title, body, urgency, spoken = _build_bundle_message(items, "Rechnung\nMärz  2026")
    assert title == "Fristen: 5 aus einem Dokument"
    assert body.split("\n") == [
        "5 Fristen aus einem Dokument:",
        "• „rate_1“ überfällig seit 04.06.2026",
        "• „rate_2“ heute fällig (06.06.2026)",
        "• „widerspruch“ in 6 Tagen fällig (12.06.2026) ⚑",
        "und 2 weitere Fristen in „Rechnung März 2026“ — alle in der Fristen-Ansicht.",
        "⚑ Rechtliche Frist — bitte in /brain/review bestätigen.",
    ]
    assert urgency == "critical"
    # Spoken: the next deadline and the count, nothing else.
    assert spoken == "Nächste Frist: „rate_1“ überfällig seit 04.06.2026 … und 4 weitere Fristen."


def test_three_due_obligations_read_as_before_without_a_count():
    """Negative control: up to three, every one is named, no "weitere" line and
    no separate spoken form (the message is spoken as before)."""
    from services.obligation_deadline_notifier import _build_bundle_message

    _title, body, _urgency, spoken = _build_bundle_message(
        [_item("a", 2), _item("b", 3), _item("c", 9, amount=50)], "Rechnung")
    assert body.split("\n") == [
        "3 Fristen aus einem Dokument:",
        "• „a“ in 2 Tagen fällig (08.06.2026)",
        "• „b“ in 3 Tagen fällig (09.06.2026)",
        "• „c“ in 9 Tagen fällig (15.06.2026), Betrag: 50 EUR",
    ]
    assert "weitere" not in body and spoken is None


def test_one_more_is_singular():
    from services.obligation_deadline_notifier import _build_bundle_message

    _t, body, _u, spoken = _build_bundle_message([_item(k, 3) for k in "abcd"], "X")
    assert "und 1 weitere Frist in „X“" in body
    assert spoken.endswith("… und 3 weitere Fristen.")


def test_a_bundle_far_out_and_without_legal_is_info():
    from services.obligation_deadline_notifier import _build_bundle_message

    assert _build_bundle_message([_item("a", 7), _item("b", 13)])[2] == "info"


def test_display_name_is_one_line_and_never_empty():
    from services.obligation_bundles import display_name

    assert display_name("Rechnung\n  März") == "Rechnung März"
    assert display_name(None) == "Dokument"


@pytest.mark.parametrize("tts_message,expected", [
    ("Nächste Frist: „a“ morgen fällig … und 12 weitere Fristen.",
     "Nächste Frist: „a“ morgen fällig … und 12 weitere Fristen."),
    (None, "the written message"),       # negative control: no short form → the message
])
async def test_tts_speaks_the_short_form_when_one_is_given(monkeypatch, tts_message, expected):
    from types import SimpleNamespace

    import services.piper_service as piper_mod
    from ha_glue.services.device_handlers import _deliver_notification_tts

    said: list[str] = []

    class _Piper:
        async def synthesize_to_bytes(self, text):
            said.append(text)
            return b""                  # nothing synthesized: delivery stops here

    monkeypatch.setattr(piper_mod, "PiperService", _Piper)
    n = SimpleNamespace(id=1, message="the written message", tts_message=tts_message,
                        room_id=None, room_name=None)
    assert await _deliver_notification_tts(n) is False
    assert said == [expected]


def test_the_email_ledger_status_is_the_ingest_contract_value():
    """obligation_bundles keeps its own copy (no ingest-pipeline import); it must
    equal IngestStatus.INGESTED."""
    from services.folder_ingest import IngestStatus
    from services.obligation_bundles import AUTO_INGEST_PARAMS, EMAIL_LEDGER_INGESTED

    assert EMAIL_LEDGER_INGESTED == IngestStatus.INGESTED.value
    assert AUTO_INGEST_PARAMS["email_ingested"] == IngestStatus.INGESTED.value


# ---------------------------------------------------------------------------
# Digest overflow line: entries are documents OR plugin obligations (#1742 review)
# ---------------------------------------------------------------------------


def _digest_rest_line(rest_rows):
    """The digest of five named plugin obligations (early) + ``rest_rows``
    (late, so they are the unnamed rest); returns its overflow line."""
    import datetime as dt
    from types import SimpleNamespace

    from services.obligation_digest import _build_digest, _PluginEntry

    today = dt.date(2026, 12, 14)
    named = [_PluginEntry(kind=f"p{i}", obligation_date=today + dt.timedelta(days=i)) for i in range(5)]
    late = today + dt.timedelta(days=20)
    rows = named + [
        _PluginEntry(kind=k, obligation_date=late) if doc is None
        else SimpleNamespace(kind=k, obligation_date=late, legal_gate=False, document_id=doc, document_name="d.pdf")
        for k, doc in rest_rows
    ]
    _title, body = _build_digest(rows, today)
    return body.splitlines()[-1]


@pytest.mark.unit
def test_digest_rest_of_a_document_and_a_plugin_entry_counts_entries_not_documents():
    line = _digest_rest_line([("a", 7), ("b", 7), ("c", 7), ("x", None)])
    assert line == "… und 4 weitere aus 2 Einträgen."


@pytest.mark.unit
def test_digest_rest_of_one_document_says_one_document():
    assert _digest_rest_line([("a", 7), ("b", 7)]) == "… und 2 weitere aus einem Dokument."


@pytest.mark.unit
def test_digest_rest_of_documents_only_counts_documents():
    line = _digest_rest_line([("a", 7), ("b", 7), ("c", 8), ("d", 8)])
    assert line == "… und 4 weitere aus 2 Dokumenten."


@pytest.mark.unit
def test_digest_rest_of_single_obligations_is_a_plain_count():
    """Control: every unnamed entry is one obligation → no "aus …"."""
    assert _digest_rest_line([("a", 7), ("x", None)]) == "… und 2 weitere."
