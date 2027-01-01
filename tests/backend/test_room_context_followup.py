"""A continued turn keeps the room of the turn it continues.

The occasion (2026-12-28, voice bench, both models): from the living room,
"switch the kitchen light on", then "and off again". The room context said
every action without a room belongs to the device's room, so the second turn
switched the living room (qwen3.6) or claimed the kitchen without a call
(Qwen 4). Whether the wording works is measured on the bench
(`voice-light-on-then-off`); this file holds that both languages carry the
rule and that the fallback did not become the rule.
"""
from __future__ import annotations

import pytest

from services.prompt_manager import prompt_manager

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("lang", "follow_up", "fallback"), [
    ("de", "FOLGEZUG:", "nur der Fallback, wenn weder die Nachricht noch ein fortgesetzter vorheriger Zug"),
    ("en", "FOLLOW-UP:", "only the fallback when neither the message nor a continued previous turn"),
])
def test_the_room_context_yields_to_a_continued_turn(lang, follow_up, fallback):
    text = prompt_manager.get("agent", "room_context_template", lang=lang, room_name="Wohnzimmer")

    assert '"Wohnzimmer"' in text
    assert follow_up in text and fallback in text
    # the named room still wins over both
    assert text.index("IMPORTANT:" if lang == "en" else "WICHTIG:") < text.index(follow_up)


@pytest.mark.parametrize("lang", ["de", "en"])
def test_the_old_unconditional_sentence_is_gone(lang):
    text = prompt_manager.get("agent", "room_context_template", lang=lang, room_name="x")

    assert "Alle Aktionen ohne explizite Raumangabe" not in text
    assert "All actions without an explicit room reference" not in text
