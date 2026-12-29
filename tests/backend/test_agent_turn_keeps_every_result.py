"""A follow-up sees EVERY search result of the previous agent turn (D15).

Conversation bench, 2026-12-23: "Welche Schreiben habe ich von der Nordstern
Versicherung?" made the documents agent search Paperless AND the knowledge
base in one step. The follow-up data kept only the last search, the empty
knowledge-base one (`{"results_count":0}`), so "Öffne das zweite." no longer
saw the IDs 518/522/530 and opened document_id=2 -- 10 of 10 on both sides.
"""
import json

import pytest

from api.websocket.chat_handler import (
    _build_action_summary,
    _build_agent_action_result,
    _build_agent_results_summary,
)

pytestmark = pytest.mark.unit

PAPERLESS = [{"type": "text", "text": json.dumps({"summary": "3 Dokumente", "results": [
    {"id": 518, "title": "Beitragsrechnung Wohngebäudeversicherung 2025", "created": "2025-01-08"},
    {"id": 522, "title": "Beitragsanpassung Hausratversicherung", "created": "2025-10-15"},
    {"id": 530, "title": "Schadenmeldung Sturmschaden Carport", "created": "2025-11-02"},
]})}]
KB_EMPTY = {"results_count": 0}


def _summary(tool_results):
    result = _build_agent_action_result(tool_results)
    return _build_agent_results_summary(result["_agent_results"])


def test_an_empty_search_after_the_hits_does_not_hide_them():
    text = _summary([("mcp.paperless.search_documents", PAPERLESS), ("internal.knowledge_search", KB_EMPTY)])
    assert "id=522" in text and "id=518" in text and "id=530" in text
    assert "internal.knowledge_search" in text
    assert text.index("mcp.paperless.search_documents") < text.index("internal.knowledge_search")


def test_a_single_result_reads_exactly_as_before():
    """A turn with one search was always fine; its data block stays byte-identical."""
    result = _build_agent_action_result([("mcp.paperless.search_documents", PAPERLESS)])
    old = _build_action_summary({"intent": result["_agent_intent"]}, result)
    assert _build_agent_results_summary(result["_agent_results"]) == old


def test_search_results_still_win_over_a_download():
    result = _build_agent_action_result([
        ("mcp.paperless.search_documents", PAPERLESS), ("mcp.paperless.download_document", {"path": "/tmp/x.pdf"}),
    ])
    assert [name for name, _ in result["_agent_results"]] == ["mcp.paperless.search_documents"]
    assert result["_agent_intent"] == "mcp.paperless.search_documents"


def test_without_a_search_the_last_result_with_data_is_kept():
    result = _build_agent_action_result([("internal.play_in_room", {"ok": True}), ("internal.media_control", {"volume": 30})])
    assert result["_agent_results"] == [("internal.media_control", {"volume": 30})]


def test_the_shared_budget_holds():
    big = [{"id": i, "title": "T" * 150} for i in range(10)]
    text = _build_agent_results_summary([("a.search", big), ("b.search", big), ("c.search", big)], max_chars=2000)
    assert len(text) <= 2000
    assert "a.search" in text and "b.search" in text and "c.search" in text


def test_a_failed_turn_without_data_still_reports_the_failure():
    result = _build_agent_action_result([], ["mcp.scanner.scan_document"])
    assert result["success"] is False and result["data"] is None and result["_agent_results"] == []
