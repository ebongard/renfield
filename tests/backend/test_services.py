"""
Tests for the backend services

Covers:
- OllamaService (LLM Chat, Intent Extraction)
- RAGService (Document Processing, Search)
- SpeakerService (Voice Embeddings, Identification)
- ActionExecutor (Intent Execution)
- AudioPreprocessor (Audio Processing)
"""

from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

# ============================================================================
# OllamaService Tests
# ============================================================================

class TestOllamaService:
    """Tests for OllamaService"""

    @pytest.fixture
    def mock_ollama_client(self):
        """Mock Ollama Client.

        ollama_service no longer imports the ``ollama`` package directly —
        it builds clients via ``utils.llm_client``. The tests below assign
        this mock straight onto ``service.client``, so we just hand back a
        configured MagicMock instead of patching a now-absent symbol.
        """
        mock_client = MagicMock()

        # Mock for list models
        mock_model = MagicMock()
        mock_model.model = "llama3.2:3b"
        mock_list = MagicMock()
        mock_list.models = [mock_model]
        mock_client.list = AsyncMock(return_value=mock_list)

        # Mock for chat
        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = "Test response"
        mock_client.chat = AsyncMock(return_value=mock_response)

        return mock_client

    @pytest.mark.unit
    async def test_chat_simple(self, mock_ollama_client):
        """Tests a simple chat"""
        from services.ollama_service import OllamaService

        with patch('services.ollama_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"

            service = OllamaService()
            service.client = mock_ollama_client

            response = await service.chat("Hallo, wie geht es dir?")

        assert response == "Test response"

    @pytest.mark.unit
    async def test_chat_with_history(self, mock_ollama_client):
        """Tests chat with history"""
        from services.ollama_service import OllamaService

        with patch('services.ollama_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"

            service = OllamaService()
            service.client = mock_ollama_client

            history = [
                {"role": "user", "content": "Schalte das Licht ein"},
                {"role": "assistant", "content": "Ich habe das Licht eingeschaltet."}
            ]

            response = await service.chat("Und jetzt aus", history=history)

        assert response == "Test response"

    @pytest.mark.unit
    async def test_ensure_model_loaded(self, mock_ollama_client):
        """Tests model loading"""
        from services.ollama_service import OllamaService

        with patch('services.ollama_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"

            service = OllamaService()
            service.client = mock_ollama_client

            await service.ensure_model_loaded()

        mock_ollama_client.list.assert_called_once()


# ============================================================================
# OllamaService Ranked Intents Tests
# ============================================================================

class TestOllamaServiceRankedIntents:
    """Tests for extract_ranked_intents()"""

    @pytest.fixture
    def mock_ollama_client(self):
        """Mock Ollama Client.

        See TestOllamaService.mock_ollama_client — ollama_service builds
        its client via utils.llm_client; the test assigns this mock onto
        ``service.client`` directly.
        """
        return MagicMock()

    def _make_service(self, mock_ollama_client):
        """Create OllamaService with mocked settings."""
        with patch('services.ollama_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"
            mock_settings.default_language = "de"

            from services.ollama_service import OllamaService
            service = OllamaService()
            service.client = mock_ollama_client
            return service

    @pytest.mark.unit
    async def test_ranked_intents_new_format(self, mock_ollama_client):
        """Test: the new format with an intents array parses correctly"""
        import json
        response_json = json.dumps({
            "intents": [
                {"intent": "general.conversation", "confidence": 0.7, "parameters": {}},
                {"intent": "knowledge.ask", "confidence": 0.2, "parameters": {"question": "Test"}}
            ]
        })

        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = response_json
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        service = self._make_service(mock_ollama_client)

        with patch.object(service, '_build_entity_context', return_value=""), \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_pm.get.return_value = "test prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "top_p": 0.1, "num_predict": 500}

            result = await service.extract_ranked_intents("Was passierte 1989?")

        assert isinstance(result, list)
        assert len(result) == 2
        assert result[0]["intent"] == "general.conversation"
        assert result[0]["confidence"] == 0.7
        assert result[1]["intent"] == "knowledge.ask"

    @pytest.mark.unit
    async def test_ranked_intents_old_format_backward_compatible(self, mock_ollama_client):
        """Test: the old format (a single intent) comes back as a one-element list"""
        import json
        response_json = json.dumps({
            "intent": "general.conversation",
            "parameters": {},
            "confidence": 0.9
        })

        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = response_json
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        service = self._make_service(mock_ollama_client)

        with patch.object(service, '_build_entity_context', return_value=""), \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_pm.get.return_value = "test prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "top_p": 0.1, "num_predict": 500}

            result = await service.extract_ranked_intents("Wie geht es dir?")

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["intent"] == "general.conversation"

    @pytest.mark.unit
    async def test_ranked_intents_sorted_by_confidence(self, mock_ollama_client):
        """Test: intents are sorted by confidence, descending"""
        import json
        response_json = json.dumps({
            "intents": [
                {"intent": "knowledge.ask", "confidence": 0.3, "parameters": {"question": "Test"}},
                {"intent": "general.conversation", "confidence": 0.8, "parameters": {}},
                {"intent": "mcp.search.web", "confidence": 0.5, "parameters": {"query": "Test"}}
            ]
        })

        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = response_json
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        service = self._make_service(mock_ollama_client)

        with patch.object(service, '_build_entity_context', return_value=""), \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_pm.get.return_value = "test prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "top_p": 0.1, "num_predict": 500}

            result = await service.extract_ranked_intents("Test query")

        assert result[0]["confidence"] == 0.8
        assert result[1]["confidence"] == 0.5
        assert result[2]["confidence"] == 0.3

    @pytest.mark.unit
    async def test_extract_intent_returns_top_from_ranked(self, mock_ollama_client):
        """Test: extract_intent() returns the top intent when the LLM answers ranked"""
        import json
        response_json = json.dumps({
            "intents": [
                {"intent": "knowledge.ask", "confidence": 0.3, "parameters": {"question": "Test"}},
                {"intent": "general.conversation", "confidence": 0.8, "parameters": {}}
            ]
        })

        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = response_json
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        service = self._make_service(mock_ollama_client)

        with patch.object(service, '_build_entity_context', return_value=""), \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_pm.get.return_value = "test prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "top_p": 0.1, "num_predict": 500}

            result = await service.extract_intent("Test query")

        # extract_intent returns the top intent (highest confidence)
        assert result["intent"] == "general.conversation"
        assert result["confidence"] == 0.8

    @pytest.mark.unit
    async def test_extract_intent_history_shows_the_tool_data_from_the_metadata(self, mock_ollama_client):
        """The ids that resolve "öffne das zweite" live in the metadata since D1;
        the intent prompt still shows them (and a user turn stays plain)."""
        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = '{"intent": "general.conversation", "confidence": 0.9, "parameters": {}}'
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)
        service = self._make_service(mock_ollama_client)
        seen = {}

        def fake_get(_cat, key, lang=None, **kwargs):
            seen[key] = kwargs
            return "prompt"

        history = [
            {"role": "user", "content": "Welche Schreiben habe ich?"},
            {"role": "assistant", "content": "Zwei Schreiben gefunden.",
             "metadata": {"action_summary": "1. Beitrag (id=17)\n2. Mahnung (id=42)"}},
        ]
        with patch.object(service, '_build_entity_context', return_value=""), \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_pm.get.side_effect = fake_get
            mock_pm.get_config.return_value = {"temperature": 0.0, "num_predict": 500}
            await service.extract_intent("Öffne das zweite", conversation_history=history)

        lines = seen["history_context_template"]["history_lines"]
        assert "id=42" in lines
        assert "Zwei Schreiben gefunden." in lines
        assert "Nutzer: Welche Schreiben habe ich?" in lines

    @pytest.mark.unit
    async def test_extract_intent_empty_response_returns_unresolved(self, mock_ollama_client):
        """Test: an empty LLM answer returns general.unresolved, not general.conversation"""
        from services.ollama_service import OllamaService

        # Both attempts return empty
        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = ""
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        with patch('services.ollama_service.settings') as mock_settings, \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"
            mock_settings.ollama_num_ctx = 32768
            mock_settings.default_lang = "de"

            mock_pm.get.return_value = "mocked prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "num_predict": 500}

            service = OllamaService()
            service.client = mock_ollama_client
            service.default_lang = "de"

            result = await service.extract_intent("Schick mir die letzte per mail")

        assert result["intent"] == "general.unresolved"
        assert result["confidence"] == 0.0

    @pytest.mark.unit
    async def test_extract_intent_parse_error_returns_unresolved(self, mock_ollama_client):
        """Test: a JSON parse error returns general.unresolved"""
        from services.ollama_service import OllamaService

        # Return non-JSON garbage
        mock_response = MagicMock()
        mock_response.message = MagicMock()
        mock_response.message.content = "I don't understand what you want"
        mock_ollama_client.chat = AsyncMock(return_value=mock_response)

        with patch('services.ollama_service.settings') as mock_settings, \
             patch('services.ollama_service.prompt_manager') as mock_pm:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_model = "llama3.2:3b"
            mock_settings.ollama_chat_model = "llama3.2:3b"
            mock_settings.ollama_rag_model = "llama3.2:3b"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            mock_settings.ollama_intent_model = "llama3.2:3b"
            mock_settings.ollama_num_ctx = 32768
            mock_settings.default_lang = "de"

            mock_pm.get.return_value = "mocked prompt"
            mock_pm.get_config.return_value = {"temperature": 0.0, "num_predict": 500}

            service = OllamaService()
            service.client = mock_ollama_client
            service.default_lang = "de"

            result = await service.extract_intent("Schick mir die letzte per mail")

        assert result["intent"] == "general.unresolved"
        assert result["confidence"] == 0.0


# ============================================================================
# RAGService Tests
# ============================================================================

class TestRAGService:
    """Tests for RAGService"""

    @pytest.mark.unit
    async def test_get_embedding(self, db_session):
        """Tests embedding generation"""
        from services.rag_service import RAGService

        # Create mock client
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.embedding = [0.1] * 768  # 768 dimensions
        mock_client.embeddings = AsyncMock(return_value=mock_response)

        with patch('services.rag_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_embed_model = "nomic-embed-text"
            # get_embedding wraps the call in asyncio.wait_for — the timeout
            # must be a real number, not a bare MagicMock.
            mock_settings.rag_embedding_timeout = 30.0

            service = RAGService(db_session)
            # Set the mock client directly
            service._ollama_client = mock_client

            embedding = await service.get_embedding("Test text for embedding")

        assert len(embedding) == 768
        assert all(isinstance(x, float) for x in embedding)

    @pytest.mark.database
    async def test_ingest_document_missing_file(self, db_session):
        """Tests document ingestion with a missing file"""
        from services.rag_service import RAGService

        with patch('services.rag_service.settings') as mock_settings:
            mock_settings.ollama_url = "http://localhost:11434"
            mock_settings.ollama_embed_model = "nomic-embed-text"

            service = RAGService(db_session)

            with patch.object(service.processor, 'process_document') as mock_process:
                mock_process.return_value = {
                    "status": "failed",
                    "error": "File not found"
                }

                doc = await service.ingest_document("/nonexistent/file.pdf")

        assert doc.status == "failed"
        assert "not found" in doc.error_message.lower()


# ============================================================================
# SpeakerService Tests
# ============================================================================

class TestSpeakerService:
    """Tests for SpeakerService"""

    @pytest.mark.unit
    def test_speaker_service_availability_check(self):
        """Tests the availability check"""
        with patch('services.speaker_service.SPEECHBRAIN_AVAILABLE', True):
            from services.speaker_service import SpeakerService

            with patch('services.speaker_service.settings') as mock_settings:
                mock_settings.speaker_recognition_device = 'cpu'
                mock_settings.speaker_recognition_threshold = 0.25

                service = SpeakerService()

        # Service should be initialized
        assert service.similarity_threshold == 0.25

    @pytest.mark.unit
    def test_speaker_service_not_available(self):
        """Tests the case where SpeechBrain is unavailable"""
        # Import and test directly
        from services.speaker_service import SPEECHBRAIN_AVAILABLE, SpeakerService

        with patch('services.speaker_service.settings') as mock_settings:
            mock_settings.speaker_recognition_device = 'cpu'
            mock_settings.speaker_recognition_threshold = 0.25

            service = SpeakerService()

        # is_available() returns SPEECHBRAIN_AVAILABLE status
        assert service.is_available() == SPEECHBRAIN_AVAILABLE

    @pytest.mark.unit
    def test_embedding_to_base64(self):
        """Tests embedding-to-Base64 conversion"""
        from services.speaker_service import SpeakerService

        with patch('services.speaker_service.settings') as mock_settings:
            mock_settings.speaker_recognition_device = 'cpu'
            mock_settings.speaker_recognition_threshold = 0.25

            service = SpeakerService()

            # Create test embedding
            embedding = np.array([0.1, 0.2, 0.3, 0.4])
            base64_str = service.embedding_to_base64(embedding)

        assert isinstance(base64_str, str)
        assert len(base64_str) > 0

    @pytest.mark.unit
    def test_embedding_from_base64(self):
        """Tests Base64-to-embedding conversion"""
        from services.speaker_service import SpeakerService

        with patch('services.speaker_service.settings') as mock_settings:
            mock_settings.speaker_recognition_device = 'cpu'
            mock_settings.speaker_recognition_threshold = 0.25

            service = SpeakerService()

            # Create test embedding and convert
            original = np.array([0.1, 0.2, 0.3, 0.4])
            base64_str = service.embedding_to_base64(original)
            recovered = service.embedding_from_base64(base64_str)

        np.testing.assert_array_almost_equal(original, recovered)

    @pytest.mark.unit
    def test_compute_similarity(self):
        """Tests the cosine similarity computation"""
        from services.speaker_service import SpeakerService

        with patch('services.speaker_service.settings') as mock_settings:
            mock_settings.speaker_recognition_device = 'cpu'
            mock_settings.speaker_recognition_threshold = 0.25

            service = SpeakerService()

            # Same vectors should have similarity of 1
            v1 = np.array([1.0, 0.0, 0.0])
            v2 = np.array([1.0, 0.0, 0.0])
            similarity = service.compute_similarity(v1, v2)

        assert abs(similarity - 1.0) < 0.001

    @pytest.mark.unit
    def test_compute_similarity_orthogonal(self):
        """Tests cosine similarity for orthogonal vectors"""
        from services.speaker_service import SpeakerService

        with patch('services.speaker_service.settings') as mock_settings:
            mock_settings.speaker_recognition_device = 'cpu'
            mock_settings.speaker_recognition_threshold = 0.25

            service = SpeakerService()

            # Orthogonal vectors should have similarity of 0
            v1 = np.array([1.0, 0.0, 0.0])
            v2 = np.array([0.0, 1.0, 0.0])
            similarity = service.compute_similarity(v1, v2)

        assert abs(similarity) < 0.001


# ============================================================================
# ActionExecutor Tests
# ============================================================================

class TestActionExecutor:
    """Tests for ActionExecutor -- all external integrations via MCP"""

    @pytest.mark.unit
    async def test_execute_conversation_intent(self):
        """Tests that a conversation intent executes no action"""
        from services.action_executor import ActionExecutor

        executor = ActionExecutor()

        result = await executor.execute({
            "intent": "general.conversation",
            "parameters": {},
            "confidence": 0.5
        })

        assert result["success"] is True
        assert result.get("action_taken") is False

    @pytest.mark.unit
    async def test_execute_mcp_intent(self):
        """Tests MCP intent routing"""
        from services.action_executor import ActionExecutor

        mock_mcp = AsyncMock()
        mock_mcp.execute_tool = AsyncMock(return_value={
            "success": True,
            "message": "Light turned on",
            "action_taken": True,
        })

        executor = ActionExecutor(mcp_manager=mock_mcp)

        result = await executor.execute({
            "intent": "mcp.homeassistant.turn_on",
            "parameters": {"entity_id": "light.test"},
            "confidence": 0.9
        })

        assert result["success"] is True
        # ActionExecutor now forwards user_permissions / user_id /
        # progress_sink as dedicated kwargs to execute_tool.
        mock_mcp.execute_tool.assert_called_once_with(
            "mcp.homeassistant.turn_on",
            {"entity_id": "light.test"},
            user_permissions=None,
            user_id=None,
            progress_sink=None,
        )

    @pytest.mark.unit
    async def test_execute_unknown_intent(self):
        """Tests that an unknown intent returns an error"""
        from services.action_executor import ActionExecutor

        executor = ActionExecutor()

        result = await executor.execute({
            "intent": "unknown.action",
            "parameters": {},
            "confidence": 0.5
        })

        assert result["success"] is False


# ============================================================================
# Audio Preprocessor Tests
# ============================================================================

class TestAudioPreprocessor:
    """Tests for AudioPreprocessor"""

    @pytest.mark.unit
    def test_audio_preprocessor_init(self):
        """Tests initialization"""
        from services.audio_preprocessor import AudioPreprocessor

        preprocessor = AudioPreprocessor()

        assert preprocessor is not None
        assert preprocessor.sample_rate == 16000

    @pytest.mark.unit
    def test_normalize_audio(self):
        """Tests audio normalization"""
        from services.audio_preprocessor import AudioPreprocessor

        preprocessor = AudioPreprocessor()

        # Create test audio (quiet signal)
        audio = np.array([0.01, 0.02, -0.01, -0.02] * 1000, dtype=np.float32)

        normalized = preprocessor.normalize(audio)

        # Normalized audio should have higher amplitude
        assert np.max(np.abs(normalized)) > np.max(np.abs(audio))


# ============================================================================
# DeviceManager Tests
# ============================================================================

class TestDeviceManager:
    """Tests for DeviceManager"""

    @pytest.mark.unit
    def test_device_manager_init(self):
        """Tests initialization"""
        from ha_glue.services.device_manager import DeviceManager

        manager = DeviceManager()

        assert manager is not None
        assert manager.devices == {}

    @pytest.mark.unit
    async def test_register_device(self):
        """Tests device registration"""
        from ha_glue.services.device_manager import DeviceManager

        manager = DeviceManager()
        device_id = "test-device-123"

        # Create a mock WebSocket
        mock_ws = AsyncMock()
        mock_ws.send_json = AsyncMock()

        result = await manager.register(
            device_id=device_id,
            device_type="web_browser",
            room=None,
            websocket=mock_ws,
            capabilities={"has_microphone": True}
        )

        # Register returns the ConnectedDevice
        assert result is not None
        assert device_id in manager.devices

    @pytest.mark.unit
    async def test_unregister_device(self):
        """Tests device deregistration"""
        from ha_glue.services.device_manager import DeviceManager

        manager = DeviceManager()
        device_id = "test-device-456"

        # Create a mock WebSocket
        mock_ws = AsyncMock()
        mock_ws.send_json = AsyncMock()

        await manager.register(
            device_id=device_id,
            device_type="web_browser",
            room=None,
            websocket=mock_ws,
            capabilities={}
        )

        await manager.unregister(device_id)

        assert device_id not in manager.devices

    @pytest.mark.unit
    async def test_get_devices_by_room(self):
        """Tests filtering devices by room"""
        from ha_glue.services.device_manager import DeviceManager

        manager = DeviceManager()

        # Create mock WebSockets
        mock_ws1 = AsyncMock()
        mock_ws2 = AsyncMock()
        mock_ws3 = AsyncMock()
        mock_ws1.send_json = AsyncMock()
        mock_ws2.send_json = AsyncMock()
        mock_ws3.send_json = AsyncMock()

        # Register devices in different rooms
        await manager.register("dev1", "web_browser", "Living Room", mock_ws1, {})
        await manager.register("dev2", "web_panel", "Living Room", mock_ws2, {})
        await manager.register("dev3", "web_browser", "Kitchen", mock_ws3, {})

        living_room_devices = manager.get_devices_in_room("Living Room")

        assert len(living_room_devices) == 2


# ============================================================================
# RoomService Tests
# ============================================================================

class TestRoomServiceUnit:
    """Unit tests for RoomService"""

    @pytest.mark.database
    async def test_create_room(self, db_session):
        """Tests room creation"""
        from ha_glue.services.room_service import RoomService

        # Create a fresh session to avoid transaction issues
        service = RoomService(db_session)

        room = await service.create_room(
            name="Test Room Unit Create",
            source="renfield"
        )

        # Flush and refresh to ensure the room is persisted
        await db_session.flush()

        assert room.id is not None
        assert room.name == "Test Room Unit Create"
        # Alias is auto-generated from name
        assert room.alias == "testroomunitcreate"

    @pytest.mark.database
    async def test_get_room_by_alias(self, db_session, test_room):
        """Tests looking up a room by alias"""
        from ha_glue.services.room_service import RoomService

        # Flush to ensure test_room is in the database
        await db_session.flush()

        service = RoomService(db_session)

        room = await service.get_room_by_alias(test_room.alias)

        assert room is not None
        assert room.id == test_room.id

    @pytest.mark.database
    async def test_get_all_rooms(self, db_session, test_room):
        """Tests the room list"""
        from ha_glue.services.room_service import RoomService

        # Flush to ensure test_room is in the database
        await db_session.flush()

        service = RoomService(db_session)

        rooms = await service.get_all_rooms()

        assert len(rooms) >= 1
        assert any(r.id == test_room.id for r in rooms)
