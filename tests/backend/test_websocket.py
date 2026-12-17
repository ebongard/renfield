"""
Tests for the WebSocket endpoints and protocol

Covers:
- WebSocket Message Parsing
- Device registration protocol
- Audio streaming protocol
- Session Management
- Error handling
"""

import base64
import json
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest

from models.websocket_messages import (
    WSAudioEndMessage,
    WSAudioMessage,
    WSBaseMessage,
    WSErrorCode,
    WSErrorResponse,
    WSHeartbeatMessage,
    WSRegisterMessage,
    WSTextMessage,
    WSWakewordDetectedMessage,
    create_error_response,
    parse_ws_message,
)

# ============================================================================
# Test helpers
# ============================================================================


def _fake_session_local():
    """Return a `sessionmaker`-shaped mock suitable for `async with ... as db:`.

    `authenticate_websocket` does:
        async with AsyncSessionLocal() as db:
            user = await get_user_by_id(db, user_id_int)

    So we need:
        - callable `AsyncSessionLocal` → returns an async context manager
        - the context manager's `__aenter__` yields a mock db
        - `get_user_by_id` itself is patched separately so the db mock
          doesn't actually need to do anything
    """
    fake_db = MagicMock()

    @asynccontextmanager
    async def _cm():
        yield fake_db

    return MagicMock(side_effect=lambda: _cm())


# ============================================================================
# WebSocket Message Parsing Tests
# ============================================================================

class TestWebSocketMessageParsing:
    """Tests for WebSocket message parsing"""

    @pytest.mark.unit
    def test_parse_register_message(self):
        """Test: Parse a register message"""
        data = {
            "type": "register",
            "device_id": "web-test-123",
            "device_type": "web_panel",
            "room": "Wohnzimmer",
            "device_name": "Test iPad",
            "is_stationary": True,
            "capabilities": {
                "has_microphone": True,
                "has_speaker": True
            }
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSRegisterMessage)
        assert msg.device_id == "web-test-123"
        assert msg.device_type == "web_panel"
        assert msg.room == "Wohnzimmer"
        # WSCapabilities is a Pydantic model, access via attributes
        assert msg.capabilities.has_microphone is True

    @pytest.mark.unit
    def test_parse_text_message(self):
        """Test: Parse a text message"""
        data = {
            "type": "text",
            "content": "Schalte das Licht ein",
            "session_id": "session-123"
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSTextMessage)
        assert msg.content == "Schalte das Licht ein"
        assert msg.session_id == "session-123"

    @pytest.mark.unit
    def test_parse_audio_message(self):
        """Test: Parse an audio message"""
        audio_data = base64.b64encode(b"fake_audio_data").decode()
        data = {
            "type": "audio",
            "chunk": audio_data,
            "sequence": 1,
            "session_id": "audio-session-123"
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSAudioMessage)
        assert msg.chunk == audio_data
        assert msg.sequence == 1

    @pytest.mark.unit
    def test_parse_audio_end_message(self):
        """Test: Parse an audio-end message"""
        data = {
            "type": "audio_end",
            "session_id": "audio-session-123",
            "reason": "silence"
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSAudioEndMessage)
        assert msg.reason == "silence"

    @pytest.mark.unit
    def test_parse_wakeword_detected_message(self):
        """Test: Parse a wakeword-detected message"""
        data = {
            "type": "wakeword_detected",
            "keyword": "alexa",
            "confidence": 0.85,
            "session_id": "wake-session-123"
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSWakewordDetectedMessage)
        assert msg.keyword == "alexa"
        assert msg.confidence == 0.85

    @pytest.mark.unit
    def test_parse_heartbeat_message(self):
        """Test: Parse a heartbeat message"""
        data = {
            "type": "heartbeat",
            "status": "idle"
        }

        msg = parse_ws_message(data)

        assert isinstance(msg, WSHeartbeatMessage)
        assert msg.status == "idle"

    @pytest.mark.unit
    def test_parse_unknown_message_type(self):
        """Test: An unknown message type returns base message"""
        data = {
            "type": "unknown_type",
            "data": "something"
        }

        msg = parse_ws_message(data)

        # Unknown types return WSBaseMessage
        assert isinstance(msg, WSBaseMessage)
        assert msg.type == "unknown_type"

    @pytest.mark.unit
    def test_parse_invalid_json(self):
        """Test: a non-dict is not processed in silence.

        🛑 The test was called "invalid JSON" and checked something else:
        `parse_ws_message` takes a `dict` (the caller does `receive_json`), it
        never parses JSON. Here a string arrives and `data.get("type")` fails
        -- that is an `AttributeError`, and exactly that has to be stated. A
        bare `raises(Exception)` would have passed on a name error in the test
        too.
        """
        data = "not valid json"

        with pytest.raises(AttributeError):
            parse_ws_message(data)


# ============================================================================
# WebSocket Error Response Tests
# ============================================================================

class TestWebSocketErrorResponses:
    """Tests for the WebSocket error responses"""

    @pytest.mark.unit
    def test_create_error_response_invalid_message(self):
        """Test: create an invalid-message error"""
        response = create_error_response(
            WSErrorCode.INVALID_MESSAGE,
            "Invalid message format"
        )

        assert response["type"] == "error"
        assert response["code"] == WSErrorCode.INVALID_MESSAGE.value
        assert "invalid" in response["message"].lower()

    @pytest.mark.unit
    def test_create_error_response_unauthorized(self):
        """Test: create an unauthorized error"""
        response = create_error_response(
            WSErrorCode.UNAUTHORIZED,
            "Not authorized"
        )

        assert response["code"] == WSErrorCode.UNAUTHORIZED.value

    @pytest.mark.unit
    def test_create_error_response_rate_limited(self):
        """Test: create a rate-limited error"""
        response = create_error_response(
            WSErrorCode.RATE_LIMITED,
            "Too many requests"
        )

        assert response["code"] == WSErrorCode.RATE_LIMITED.value


# ============================================================================
# WebSocket Device Registration Tests
# ============================================================================

class TestWebSocketDeviceRegistration:
    """Tests for device registration over the WebSocket"""

    @pytest.mark.unit
    @pytest.mark.database
    async def test_device_registration_flow(self, mock_websocket, db_session):
        """Test: the complete registration flow"""
        from ha_glue.services.room_service import RoomService

        room_service = RoomService(db_session)

        # Simulate registration
        device = await room_service.register_device(
            device_id="ws-test-device",
            room_name="Test Room",
            device_type="web_panel",
            is_stationary=True,
            ip_address="192.168.1.100"
        )

        assert device is not None
        assert device.is_online is True

    @pytest.mark.unit
    @pytest.mark.database
    async def test_device_registration_creates_room(self, db_session):
        """Test: Registration creates the room when needed"""
        from ha_glue.services.room_service import RoomService

        room_service = RoomService(db_session)

        device = await room_service.register_device(
            device_id="auto-room-device",
            room_name="Auto Created Room",
            device_type="satellite",
            auto_create_room=True
        )

        room = await room_service.get_room_by_name("Auto Created Room")

        assert room is not None
        assert room.source == "satellite"
        assert device.room_id == room.id


# ============================================================================
# WebSocket Audio Streaming Tests
# ============================================================================

class TestWebSocketAudioStreaming:
    """Tests for audio streaming over the WebSocket"""

    @pytest.mark.unit
    def test_audio_chunk_encoding(self):
        """Test: an audio chunk is encoded correctly"""
        raw_audio = bytes([0] * 1600)  # 100ms of 16kHz 16bit mono
        encoded = base64.b64encode(raw_audio).decode()

        # Verify it can be decoded
        decoded = base64.b64decode(encoded)
        assert decoded == raw_audio

    @pytest.mark.unit
    def test_audio_message_sequence(self):
        """Test: Audio messages carry the correct sequence"""
        messages = []
        for i in range(5):
            msg = WSAudioMessage(
                chunk=base64.b64encode(b"audio" + bytes([i])).decode(),
                sequence=i,
                session_id="test-session"
            )
            messages.append(msg)

        sequences = [m.sequence for m in messages]
        assert sequences == [0, 1, 2, 3, 4]

    @pytest.mark.unit
    def test_audio_end_reasons(self):
        """Test: Audio End Reasons"""
        valid_reasons = ["silence", "timeout", "manual", "error"]

        for reason in valid_reasons:
            msg = WSAudioEndMessage(
                session_id="test",
                reason=reason
            )
            assert msg.reason == reason


# ============================================================================
# WebSocket Session Management Tests
# ============================================================================

class TestWebSocketSessionManagement:
    """Tests for session management"""

    @pytest.mark.unit
    def test_session_id_generation(self):
        """Test: Session IDs are unique"""
        import uuid

        session_ids = set()
        for _ in range(100):
            session_id = str(uuid.uuid4())
            assert session_id not in session_ids
            session_ids.add(session_id)

    @pytest.mark.unit
    @pytest.mark.database
    async def test_session_cleanup_on_disconnect(self, db_session):
        """Test: Session cleanup on disconnect"""
        from ha_glue.services.room_service import RoomService

        room_service = RoomService(db_session)

        # Register device
        device = await room_service.register_device(
            device_id="cleanup-test-device",
            room_name="Test Room",
            device_type="web_browser"
        )

        assert device.is_online is True

        # Simulate disconnect
        await room_service.set_device_online(device.device_id, False)

        updated = await room_service.get_device(device.device_id)
        assert updated.is_online is False

    @pytest.mark.unit
    async def test_notify_session_requires_registration(self):
        """Delivery contract behind the async-upload push: notify_session only
        reaches a session that has been registered via register_ws_connection.
        An unregistered session no-ops (returns False) — which is why the chat
        WS must register on connect (a `register` frame), not just on the first
        text message, or an upload-then-wait push is silently dropped."""
        from unittest.mock import AsyncMock

        from api.websocket.shared import (
            notify_session,
            register_ws_connection,
            unregister_ws_connection,
        )

        sid = "session-notify-contract-test"
        # Unregistered → no delivery.
        assert await notify_session(sid, {"type": "upload_processed"}) is False

        ws = MagicMock()
        ws.send_json = AsyncMock()
        register_ws_connection(sid, ws)
        try:
            assert await notify_session(sid, {"type": "upload_processed", "upload_id": 7}) is True
            ws.send_json.assert_awaited_once()
            assert ws.send_json.await_args.args[0]["upload_id"] == 7
        finally:
            unregister_ws_connection(sid)

        # After unregister → no delivery again.
        assert await notify_session(sid, {"type": "upload_processed"}) is False

    @pytest.mark.unit
    async def test_unregister_is_identity_aware(self):
        """Two tabs share a session_id (localStorage); the later tab's register
        overwrites the entry. A disconnecting first tab must NOT evict the live
        second tab — unregister(sid, ws) only pops when the stored socket IS ws."""
        from unittest.mock import AsyncMock

        from api.websocket.shared import (
            _ws_connections,
            notify_session,
            register_ws_connection,
            unregister_ws_connection,
        )

        sid = "session-identity-test"
        ws_a = MagicMock(); ws_a.send_json = AsyncMock()
        ws_b = MagicMock(); ws_b.send_json = AsyncMock()
        register_ws_connection(sid, ws_a)
        register_ws_connection(sid, ws_b)  # tab B wins the entry
        try:
            # Tab A disconnects — must not remove tab B's live entry.
            unregister_ws_connection(sid, ws_a)
            assert _ws_connections.get(sid) is ws_b
            assert await notify_session(sid, {"type": "upload_processed"}) is True
            ws_b.send_json.assert_awaited_once()
        finally:
            unregister_ws_connection(sid)  # unconditional cleanup


# ============================================================================
# WebSocket Rate Limiting Tests
# ============================================================================

class TestWebSocketRateLimiting:
    """Tests for WebSocket rate limiting"""

    @pytest.mark.unit
    def test_rate_limiter_initialization(self):
        """Test: the rate limiter is initialized"""
        from services.websocket_rate_limiter import WSRateLimiter

        limiter = WSRateLimiter(
            per_second=50,
            per_minute=1000
        )

        assert limiter.per_second == 50
        assert limiter.per_minute == 1000

    @pytest.mark.unit
    def test_rate_limiter_allows_normal_traffic(self):
        """Test: The rate limiter allows normal traffic"""
        from services.websocket_rate_limiter import WSRateLimiter

        limiter = WSRateLimiter(
            per_second=50,
            per_minute=1000
        )

        # Send 10 messages (should be allowed)
        for _ in range(10):
            allowed, _reason = limiter.check("test-client")
            assert allowed is True

    @pytest.mark.unit
    def test_connection_limiter(self):
        """Test: Connection Limiter"""
        from services.websocket_rate_limiter import WSConnectionLimiter

        limiter = WSConnectionLimiter(max_per_ip=5)

        # First 5 connections should be allowed (need to add them)
        for i in range(5):
            device_id = f"device-{i}"
            allowed, _reason = limiter.can_connect("192.168.1.1", device_id)
            assert allowed is True
            limiter.add_connection("192.168.1.1", device_id)

        # 6th connection should be denied
        allowed, reason = limiter.can_connect("192.168.1.1", "device-5")
        assert allowed is False
        # The reason used to be thrown away. It goes to the client -- a
        # refusal without a reason cannot be diagnosed in operation.
        assert "max: 5" in reason

        # Different IP should be allowed
        allowed, _reason = limiter.can_connect("192.168.1.2", "device-other")
        assert allowed is True


# ============================================================================
# WebSocket Authentication Tests
# ============================================================================

class TestWebSocketAuthentication:
    """Tests for WebSocket authentication"""

    @pytest.mark.unit
    def test_token_store_initialization(self):
        """Test: the token store is initialized"""
        from services.websocket_auth import WSTokenStore

        store = WSTokenStore()
        assert store is not None

    @pytest.mark.unit
    def test_token_store_create_and_validate(self):
        """Test: create and validate a token"""
        from services.websocket_auth import WSTokenStore

        store = WSTokenStore()
        token = store.create_token("test-device-123")

        assert token is not None
        assert len(token) > 0

        # Validate the token - returns dict with token data
        token_data = store.validate_token(token)
        assert token_data is not None
        assert token_data["device_id"] == "test-device-123"

    @pytest.mark.unit
    def test_invalid_token_rejected(self):
        """Test: an invalid token is rejected"""
        from services.websocket_auth import WSTokenStore

        store = WSTokenStore()
        device_id = store.validate_token("invalid-token-here")

        assert device_id is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_accepts_jwt(self):
        """JWT access tokens from /api/auth/login must be accepted by /ws.

        The React web chat reads `renfield_access_token` from localStorage
        and appends it directly to the WS URL as `?token=<JWT>`. Before
        this was supported, the backend only accepted device tokens and
        rejected every web chat connection with 403. The dual-strategy
        flow is: try JWT first, fall back to device token.

        Critically, we assert `user_id` is an **int** (from the DB column)
        and not the raw JWT `sub` string. Downstream code uses it in
        asyncpg queries that expect an integer column — a string would
        crash with `DataError: str object cannot be interpreted as an
        integer`.
        """
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        # Mint a real JWT with the production helper so the structure
        # and signing match exactly what /api/auth/login produces.
        jwt = create_access_token(data={"sub": "7", "username": "testuser"})

        # Stub the User lookup. `authenticate_websocket` now validates
        # that the User row exists and is active before accepting the
        # JWT; we don't want the test to require a real DB.
        fake_user = MagicMock()
        fake_user.id = 7  # int, as it would come from the DB column
        fake_user.is_active = True
        fake_user.must_change_password = False
        # token_epoch=0 like a real User row: the WS JWT path now enforces the
        # session-revocation epoch (audit H3/H4); a bare MagicMock would
        # auto-vivify it and MagicMock.__int__() returns 1, spuriously rejecting
        # the epoch-0 token.
        fake_user.token_epoch = 0

        ws = MagicMock()
        ws.headers = {}

        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch(
                "services.auth_service.get_user_by_id",
                new=AsyncMock(return_value=fake_user),
            ), patch(
                "services.database.AsyncSessionLocal",
                new=_fake_session_local(),
            ):
                result = await authenticate_websocket(ws, token=jwt)
        finally:
            settings.auth_enabled = original

        assert result is not None, "JWT must authenticate the WS connection"
        assert result.get("auth_method") == "jwt"
        assert result.get("user_id") == 7
        assert isinstance(result.get("user_id"), int), (
            "user_id must be INT from the DB column, not str from the JWT sub. "
            "asyncpg rejects str for integer columns."
        )
        assert result.get("authenticated") is True

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_accepts_ws_scoped_token(self):
        """M2: the short-lived scope='ws' token from /api/ws/token must be
        ACCEPTED on the WS handshake (that is its whole purpose)."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_ws_token_jwt
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_ws_token_jwt(7, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}
        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = original
        assert result is not None and result.get("user_id") == 7

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_unscoped_url_token_rejected_when_enforcement_on(self):
        """#1116 A: with enforcement on, a full access JWT in the URL is refused.

        The header/cookie paths are untouched — see the companion test — so the
        same credential still works, just not from a place that lands in proxy
        logs and browser history.
        """
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}; ws.cookies = {}
        orig_auth, orig_scope = settings.auth_enabled, settings.ws_require_scoped_query_token
        settings.auth_enabled = True
        settings.ws_require_scoped_query_token = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = orig_auth
            settings.ws_require_scoped_query_token = orig_scope
        assert result is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_unscoped_url_token_accepted_when_enforcement_off(self):
        """Flag off is byte-identical to before — soak logs, never rejects."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}; ws.cookies = {}
        orig_auth, orig_scope = settings.auth_enabled, settings.ws_require_scoped_query_token
        settings.auth_enabled = True
        settings.ws_require_scoped_query_token = False
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = orig_auth
            settings.ws_require_scoped_query_token = orig_scope
        assert result is not None and result.get("user_id") == 7

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_scoped_url_token_still_accepted_under_enforcement(self):
        """The scope:ws faucet token is exactly what enforcement wants in a URL."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_ws_token_jwt
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_ws_token_jwt(7, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}; ws.cookies = {}
        orig_auth, orig_scope = settings.auth_enabled, settings.ws_require_scoped_query_token
        settings.auth_enabled = True
        settings.ws_require_scoped_query_token = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = orig_auth
            settings.ws_require_scoped_query_token = orig_scope
        assert result is not None and result.get("user_id") == 7

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_header_bearer_token_bypasses_scope_enforcement(self):
        """A full JWT stays valid via Authorization: Bearer under enforcement.

        This is the property that makes the flag safe to flip: the credential
        is not devalued, only the transport that leaks it is closed.
        """
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {"authorization": f"Bearer {tok}"}; ws.cookies = {}
        orig_auth, orig_scope = settings.auth_enabled, settings.ws_require_scoped_query_token
        settings.auth_enabled = True
        settings.ws_require_scoped_query_token = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=None)
        finally:
            settings.auth_enabled = orig_auth
            settings.ws_require_scoped_query_token = orig_scope
        assert result is not None and result.get("user_id") == 7

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_rejects_stale_epoch(self):
        """H3/H4: a token minted before token_epoch was bumped can't (re)connect."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=2)  # < user's 3
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=3)
        ws = MagicMock(); ws.headers = {}
        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=False)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = original
        assert result is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_rejects_blacklisted(self):
        """A logged-out (blacklisted) token must not open a WS."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}
        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted", new=AsyncMock(return_value=True)):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = original
        assert result is None

    @pytest.mark.asyncio
    async def test_authenticate_websocket_rejects_when_revocation_store_unreachable(self):
        """#1797: an unverifiable token opens no WS (fail closed) and the check does
        not crash the handshake; the client reconnects once Redis is back."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.token_blacklist import RevocationCheckUnavailable
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        tok = create_access_token({"sub": "7"}, token_epoch=0)
        fake_user = MagicMock(id=7, is_active=True, must_change_password=False, token_epoch=0)
        ws = MagicMock(); ws.headers = {}
        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch("services.auth_service.get_user_by_id", new=AsyncMock(return_value=fake_user)), \
                 patch("services.database.AsyncSessionLocal", new=_fake_session_local()), \
                 patch("services.token_blacklist.token_blacklist.is_blacklisted",
                       new=AsyncMock(side_effect=RevocationCheckUnavailable("redis down"))):
                result = await authenticate_websocket(ws, token=tok)
        finally:
            settings.auth_enabled = original
        assert result is None

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_jwt_rejects_unknown_user(self):
        """A well-formed JWT for a deleted user must be rejected.

        An attacker with a former user's JWT must not:
        - be accepted as if the user still exists, OR
        - get a fall-through chance at the device-token path.
        """
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        jwt = create_access_token(data={"sub": "999", "username": "ghost"})

        ws = MagicMock()
        ws.headers = {}

        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch(
                "services.auth_service.get_user_by_id",
                new=AsyncMock(return_value=None),  # user not found
            ), patch(
                "services.database.AsyncSessionLocal",
                new=_fake_session_local(),
            ):
                result = await authenticate_websocket(ws, token=jwt)
        finally:
            settings.auth_enabled = original

        assert result is None, "deleted user's JWT must be rejected"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_jwt_rejects_disabled_user(self):
        """A well-formed JWT for a disabled user must be rejected."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from services.auth_service import create_access_token
        from services.websocket_auth import authenticate_websocket
        from utils.config import settings

        jwt = create_access_token(data={"sub": "7", "username": "testuser"})

        disabled = MagicMock()
        disabled.id = 7
        disabled.is_active = False

        ws = MagicMock()
        ws.headers = {}

        original = settings.auth_enabled
        settings.auth_enabled = True
        try:
            with patch(
                "services.auth_service.get_user_by_id",
                new=AsyncMock(return_value=disabled),
            ), patch(
                "services.database.AsyncSessionLocal",
                new=_fake_session_local(),
            ):
                result = await authenticate_websocket(ws, token=jwt)
        finally:
            settings.auth_enabled = original

        assert result is None, "disabled user's JWT must be rejected"

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_authenticate_websocket_jwt_falls_through_to_device_token(self):
        """A non-JWT string must fall through to the device-token path.

        Satellites use short-lived device tokens minted via POST
        /api/ws/token. The JWT-first strategy must not break that flow:
        if the token doesn't decode as a JWT, the device-token store
        gets a chance to validate it.
        """
        from unittest.mock import MagicMock

        # Replace the module singleton with a fresh one for isolation.
        import services.websocket_auth as ws_auth_mod
        from services.websocket_auth import (
            WSTokenStore,
            authenticate_websocket,
            get_token_store,
        )
        from utils.config import settings
        original_store = ws_auth_mod._token_store
        ws_auth_mod._token_store = WSTokenStore()
        try:
            device_token = get_token_store().create_token(device_id="sat-001")

            ws = MagicMock()
            ws.headers = {}

            original_enabled = settings.auth_enabled
            settings.auth_enabled = True
            try:
                result = await authenticate_websocket(ws, token=device_token)
            finally:
                settings.auth_enabled = original_enabled

            assert result is not None, "device token must still authenticate"
            assert result.get("device_id") == "sat-001"
        finally:
            ws_auth_mod._token_store = original_store


# ============================================================================
# WebSocket Protocol Edge Cases
# ============================================================================

class TestWebSocketProtocolEdgeCases:
    """Tests for edge cases in the WebSocket protocol"""

    @pytest.mark.unit
    def test_empty_message(self):
        """Test: An empty message returns error response"""
        result = parse_ws_message({})
        # Empty message returns WSErrorResponse
        assert isinstance(result, WSErrorResponse)
        assert result.code == WSErrorCode.INVALID_MESSAGE

    @pytest.mark.unit
    def test_message_without_type(self):
        """Test: A message without a type returns error response"""
        result = parse_ws_message({"content": "test"})
        # Missing type returns WSErrorResponse
        assert isinstance(result, WSErrorResponse)
        assert result.code == WSErrorCode.INVALID_MESSAGE

    @pytest.mark.unit
    def test_register_message_minimal(self):
        """Test: A register message with minimal data"""
        data = {
            "type": "register",
            "device_id": "minimal-device"
        }

        msg = parse_ws_message(data)

        # Should handle missing optional fields
        assert msg is not None

    @pytest.mark.unit
    def test_large_audio_chunk(self):
        """Test: a large audio chunk"""
        # 10 seconds of 16kHz 16bit mono = 320000 bytes
        large_audio = bytes([0] * 320000)
        encoded = base64.b64encode(large_audio).decode()

        msg = WSAudioMessage(
            chunk=encoded,
            sequence=0,
            session_id="large-chunk-session"
        )

        assert len(msg.chunk) > 400000  # Base64 is ~33% larger

    @pytest.mark.unit
    def test_special_characters_in_content(self):
        """Test: Special characters in text content"""
        special_content = "Schalte 'Licht' im \"Wohnzimmer\" ein! 🏠"

        data = {
            "type": "text",
            "content": special_content,
            "session_id": "special-session"
        }

        msg = parse_ws_message(data)

        if msg and isinstance(msg, WSTextMessage):
            assert msg.content == special_content

    @pytest.mark.unit
    def test_unicode_room_name(self):
        """Test: Unicode in the room name"""
        data = {
            "type": "register",
            "device_id": "unicode-device",
            "room": "Gästezimmer 客房",
            "device_type": "web_browser"
        }

        msg = parse_ws_message(data)

        if msg and isinstance(msg, WSRegisterMessage):
            assert "Gäste" in msg.room


# ============================================================================
# Action Summary Tests (for conversation history enrichment)
# ============================================================================

class TestBuildActionSummary:
    """Tests for _build_action_summary() in chat_handler."""

    @pytest.mark.unit
    def test_list_results_with_key_fields(self):
        """Test: List results extract key fields."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.paperless.search_documents"}
        action_result = {
            "success": True,
            "data": [
                {"id": 123, "title": "Rechnung Telekom 2024-01", "created": "2024-01-15"},
                {"id": 456, "title": "Rechnung Telekom 2023-12", "created": "2023-12-01"},
            ]
        }

        summary = _build_action_summary(intent, action_result)

        assert "mcp.paperless.search_documents" in summary
        assert "2 Ergebnisse" in summary
        assert "id=123" in summary
        assert "Rechnung Telekom 2024-01" in summary
        assert "id=456" in summary

    @pytest.mark.unit
    def test_nested_results_dict(self):
        """Test: Dict with 'results' key delegates to list handling."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.paperless.search_documents"}
        action_result = {
            "success": True,
            "data": {
                "count": 2,
                "results": [
                    {"id": 1, "title": "Doc A"},
                    {"id": 2, "title": "Doc B"},
                ]
            }
        }

        summary = _build_action_summary(intent, action_result)

        assert "2 Ergebnisse" in summary
        assert "id=1" in summary
        assert "Doc A" in summary

    @pytest.mark.unit
    def test_empty_data_returns_empty(self):
        """Test: No data returns empty string."""
        from api.websocket.chat_handler import _build_action_summary

        assert _build_action_summary({"intent": "test"}, {"success": True, "data": None}) == ""
        assert _build_action_summary({"intent": "test"}, {"success": True, "data": []}) == ""

    @pytest.mark.unit
    def test_max_10_items(self):
        """Test: Only first 10 items are included."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "test"}
        items = [{"id": i, "title": f"Item {i}"} for i in range(15)]
        action_result = {"success": True, "data": items}

        summary = _build_action_summary(intent, action_result)

        assert "15 Ergebnisse" in summary
        assert "id=9" in summary  # 10th item (0-indexed)
        assert "id=10" not in summary  # 11th item should be excluded
        assert "und 5 weitere" in summary

    @pytest.mark.unit
    def test_simple_dict_result(self):
        """Test: Simple dict result becomes compact JSON."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.mail.send_email"}
        action_result = {"success": True, "data": {"status": "sent", "message_id": "abc"}}

        summary = _build_action_summary(intent, action_result)

        assert "mcp.mail.send_email" in summary
        assert "sent" in summary

    @pytest.mark.unit
    def test_truncation(self):
        """Test: Summary is truncated to max_chars."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "test"}
        items = [{"id": i, "title": f"Very long title number {i} " * 10} for i in range(10)]
        action_result = {"success": True, "data": items}

        summary = _build_action_summary(intent, action_result, max_chars=200)

        assert len(summary) <= 200

    @pytest.mark.unit
    def test_mcp_raw_data_format_parsed(self):
        """Test: MCP raw_data [{"type":"text","text":"{JSON}"}] is parsed correctly."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.paperless.search_documents"}
        # Simulate MCP execute_tool() raw_data format
        inner_data = {
            "count": 2,
            "results": [
                {"id": 123, "title": "Rechnung Telekom 2024-01", "created": "2024-01-15"},
                {"id": 456, "title": "Rechnung Telekom 2023-12", "created": "2023-12-01"},
            ]
        }
        action_result = {
            "success": True,
            "data": [{"type": "text", "text": json.dumps(inner_data)}]
        }

        summary = _build_action_summary(intent, action_result)

        assert "mcp.paperless.search_documents" in summary
        assert "2 Ergebnisse" in summary
        assert "id=123" in summary
        assert "Rechnung Telekom 2024-01" in summary
        assert "id=456" in summary

    @pytest.mark.unit
    def test_mcp_raw_data_list_results(self):
        """Test: MCP raw_data with a plain list inside text is parsed."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.mail.list_emails"}
        inner_data = [
            {"id": 1, "subject": "Invoice A", "date": "2024-06-01"},
            {"id": 2, "subject": "Invoice B", "date": "2024-05-15"},
        ]
        action_result = {
            "success": True,
            "data": [{"type": "text", "text": json.dumps(inner_data)}]
        }

        summary = _build_action_summary(intent, action_result)

        assert "2 Ergebnisse" in summary
        assert "id=1" in summary
        assert "Invoice A" in summary

    @pytest.mark.unit
    def test_mcp_raw_data_not_json_returns_text_summary(self):
        """Test: MCP raw_data with non-JSON text returns text_summary."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "mcp.tool.action"}
        action_result = {
            "success": True,
            "data": [{"type": "text", "text": "Operation completed successfully. " * 3}]
        }

        summary = _build_action_summary(intent, action_result)

        # Should fall through to dict handling with text_summary key
        assert "mcp.tool.action" in summary
        assert "Operation completed" in summary

    @pytest.mark.unit
    def test_non_mcp_list_not_affected(self):
        """Test: Regular list data (non-MCP format) still works."""
        from api.websocket.chat_handler import _build_action_summary

        intent = {"intent": "test"}
        # Regular list without MCP "type"/"text" structure
        action_result = {
            "success": True,
            "data": [
                {"id": 1, "title": "Regular item"},
            ]
        }

        summary = _build_action_summary(intent, action_result)

        assert "1 Ergebnisse" in summary
        assert "id=1" in summary
        assert "Regular item" in summary
