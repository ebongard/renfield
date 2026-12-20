"""The REST chat route and the admin intent probe hand the asker to the
correction lookup (#1824): executed, not only read from the source."""

from unittest.mock import AsyncMock

import pytest


def _ollama():
    ollama = AsyncMock()
    ollama.extract_ranked_intents = AsyncMock(
        return_value=[{"intent": "general.conversation", "parameters": {}}]
    )
    ollama.extract_intent = AsyncMock(
        return_value={"intent": "general.conversation", "parameters": {}}
    )
    ollama.chat = AsyncMock(return_value="Hallo.")
    return ollama


@pytest.mark.integration
async def test_rest_send_passes_asker_to_ranked_intents(async_client, monkeypatch):
    from main import app
    from utils.config import settings

    monkeypatch.setattr(settings, "agent_enabled", False)
    ollama = _ollama()
    monkeypatch.setattr(app.state, "ollama", ollama, raising=False)

    r = await async_client.post(
        "/api/chat/send", json={"message": "Hallo", "session_id": "asker-rest"},
    )

    assert r.status_code == 200, r.text
    assert "user_id" in ollama.extract_ranked_intents.await_args.kwargs


@pytest.mark.integration
async def test_rest_send_passes_asker_to_complexity_switch(async_client, monkeypatch):
    from main import app
    from services.complexity_detector import ComplexityDetector
    from utils.config import settings

    monkeypatch.setattr(settings, "agent_enabled", True)
    switch = AsyncMock(return_value=False)  # stay on the ranked-intent path
    monkeypatch.setattr(ComplexityDetector, "needs_agent_with_feedback", switch)
    monkeypatch.setattr(app.state, "ollama", _ollama(), raising=False)

    r = await async_client.post(
        "/api/chat/send", json={"message": "Hallo", "session_id": "asker-cplx"},
    )

    assert r.status_code == 200, r.text
    assert "user_id" in switch.await_args.kwargs


@pytest.mark.integration
async def test_debug_intent_passes_the_admin_as_asker(async_client, monkeypatch):
    from main import app

    ollama = _ollama()
    monkeypatch.setattr(app.state, "ollama", ollama, raising=False)

    r = await async_client.post("/debug/intent", params={"message": "Hallo"})

    assert r.status_code == 200, r.text
    assert ollama.extract_intent.await_args.kwargs["user_id"] is None  # auth off: no user
