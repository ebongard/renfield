"""
WebSocket handler for all device types (/ws/device endpoint).

This module handles:
- Unified endpoint for satellites and web clients
- Device registration and capability management
- Wake word detection and audio streaming
- Text input processing
- Session management
"""

import functools

from fastapi import APIRouter, FastAPI, Query, WebSocket, WebSocketDisconnect
from loguru import logger
from pydantic import ValidationError

from api.websocket.shared import ClientFrameReader, get_whisper_service, send_ws_error
from ha_glue.services.device_manager import DeviceManager, DeviceState, get_device_manager
from ha_glue.services.voice_empty_turn import record_empty_turn, recorded_seconds
from models.database import DEFAULT_CAPABILITIES, DEVICE_TYPE_SATELLITE, DEVICE_TYPE_WEB_BROWSER, DEVICE_TYPES
from models.websocket_messages import WSAudioMessage, WSErrorCode, WSRegisterMessage
from services.database import AsyncSessionLocal
from services.intent_registry import intent_registry
from services.wakeword_config_manager import get_wakeword_config_manager
from services.websocket_auth import WSAuthError, authenticate_websocket
from services.websocket_rate_limiter import get_connection_limiter, get_rate_limiter
from utils.config import settings
from utils.log_safety import error_text_without_content, frames_without_content, logged_content

router = APIRouter()


async def _route_tts_output(
    device_manager: DeviceManager,
    device,
    session_id: str,
    tts_audio: bytes
):
    """
    Route TTS audio to the best available output device.

    Routing logic:
    1. If device has no room_id → output on input device
    2. Check configured output devices for room
    3. Use best available output device (by priority)
    4. Fallback to input device if no output devices available
    """
    # If device is not registered or has no room, fallback to input device
    if not device.room_id:
        logger.debug(f"Device {device.device_id} has no room_id, using input device for output")
        if device.capabilities.has_speaker:
            await device_manager.send_tts_audio(session_id, tts_audio, is_final=True)
        return

    try:
        from ha_glue.services.audio_output_service import get_audio_output_service
        from ha_glue.services.output_routing_service import OutputRoutingService

        async with AsyncSessionLocal() as db_session:
            routing_service = OutputRoutingService(db_session)
            audio_output_service = get_audio_output_service()

            # Get the best audio output device for this room
            decision = await routing_service.get_audio_output_for_room(
                room_id=device.room_id,
                input_device_id=device.device_id
            )

            logger.info(f"🔊 Output routing decision: {decision.reason} → {decision.target_type}:{decision.target_id}")

            if decision.output_device and not decision.fallback_to_input:
                # Use configured output device
                success = await audio_output_service.play_audio(
                    audio_bytes=tts_audio,
                    output_device=decision.output_device,
                    session_id=session_id
                )

                if not success:
                    # Fallback to input device if output failed
                    logger.warning("Output device playback failed, falling back to input device")
                    if device.capabilities.has_speaker:
                        await device_manager.send_tts_audio(session_id, tts_audio, is_final=True)
            else:
                # Fallback to input device
                if device.capabilities.has_speaker:
                    await device_manager.send_tts_audio(session_id, tts_audio, is_final=True)

    except Exception as e:
        logger.error(f"❌ Output routing failed: {type(e).__name__}: {error_text_without_content(e)}, falling back to input device")
        logger.error(f"at {frames_without_content(e)}")
        # Fallback to input device on error
        if device.capabilities.has_speaker:
            await device_manager.send_tts_audio(session_id, tts_audio, is_final=True)


# Spoken/shown when a turn is refused before any tool ran. The device path
# answers in German throughout (see the prompts below).
_REFUSED = {
    "identity": "dafür musst du angemeldet sein. Bitte melde dich neu an.",
    "intent": "das steht an diesem Gerät nicht zur Verfügung.",
}


async def _load_user_permissions(user_id: int) -> list[str] | None:
    """The permissions of an ACTIVE user, or None when there is none."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from models.database import User

    async with AsyncSessionLocal() as db:
        # `role` eager: get_permissions() reads the relationship, and an async
        # session raises MissingGreenlet on a lazy load.
        user = (await db.execute(
            select(User).options(selectinload(User.role)).where(User.id == user_id)
        )).scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    return user.get_permissions()


async def _turn_identity(auth_result: dict | None) -> tuple[int | None, list[str] | None] | None:
    """Who a turn on this socket acts as and what it may do -- or None when
    the turn must not run a tool at all.

    * auth off -> ``(None, None)``: no permission model, as before.
    * auth on -> the user of the handshake token with their role's permissions.
    * auth on and no such user -- the token names none, the user is gone or
      disabled, the lookup failed -> ``None``: refuse.

    🛑 Why refuse instead of running with an empty permission list: the MCP
    gate denies ``[]``, but several internal tools never look at the list, and
    some read ``user_id=None`` as "the first user" (the owner fallback). A
    user disabled while their panel stays connected would have READ MORE than
    before. This handler used to pass ``None`` for both, which every gate
    reads as "no permission model in effect".

    Read per turn, not once per connection: a role changed or a user disabled
    takes effect with the next turn.
    """
    if not settings.auth_enabled:
        return None, None
    raw = auth_result.get("user_id") if isinstance(auth_result, dict) else None
    if isinstance(raw, bool):  # int(True) is 1, a real user id
        return None
    try:
        user_id = int(raw)
    except (TypeError, ValueError):
        return None
    try:
        permissions = await _load_user_permissions(user_id)
    except Exception as e:
        logger.warning(f"⚠️ Failed to load device user permissions: {error_text_without_content(e)}")
        return None
    if permissions is None:
        return None
    return user_id, permissions


def _is_offered_intent(intent_name: object) -> bool:
    """Whether the classifier was OFFERED this intent.

    Its reply is model output: the name comes back unchecked, and the
    executor runs any ``internal.*`` name it is handed -- tools meant for the
    agent's roles or for one server-side route, several of which carry no
    permission check of their own. So only what the intent prompt lists runs
    here. ``mcp.*`` passes without the registry: its list there is a snapshot
    from startup, and the MCP gate checks the permission per call.
    """
    if not isinstance(intent_name, str):
        return False
    return intent_name.startswith("mcp.") or intent_registry.is_intent_available(intent_name)


def _owns_session(device_manager: DeviceManager, session_id: object, device_id: str | None) -> bool:
    """Whether ``session_id`` -- taken from the client's frame -- is a session
    of THIS socket's device. Another device's session would run its buffered
    speech under this socket's identity and answer into that device's room."""
    if not isinstance(session_id, str) or not device_id:
        return False
    session = device_manager.get_session(session_id)
    return session is not None and session.device_id == device_id


async def _process_device_session(
    app: FastAPI,
    device_manager: DeviceManager,
    session_id: str,
    turn_end_reason: str | None = None,
    auth_result: dict | None = None,
):
    """Process audio from a device session (STT → Intent → Action → Response → TTS)"""

    # Update state to processing
    await device_manager.set_session_state(session_id, DeviceState.PROCESSING)

    # Get audio buffer
    audio_bytes = device_manager.get_audio_buffer(session_id)

    # An empty turn is classified, not just logged (#1386). A device has no
    # known VAD floor, so a silence end is not split by length.
    _session = device_manager.get_session(session_id)
    empty_turn = functools.partial(
        record_empty_turn,
        source="device",
        session_id=session_id,
        room=_session.room if _session else None,
        turn_end_reason=turn_end_reason,
        audio_seconds=recorded_seconds(pcm_bytes=len(audio_bytes or b"")),
    )

    if not audio_bytes:
        empty_turn()
        await device_manager.end_session(session_id, reason="no_audio")
        return

    logger.info(f"🎵 Processing {len(audio_bytes)} bytes of audio")

    # What STT produced: None until it returned. A failure while it is still
    # None is an stt_error; after "empty" the turn was already counted, after
    # "text" it is a processing error and no empty turn at all.
    stt_outcome: str | None = None

    # Transcribe with Whisper
    try:
        whisper = get_whisper_service()
        whisper.load_model()

        # Create WAV file with proper header
        import io
        import wave
        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, 'wb') as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)  # 16-bit
            wav_file.setframerate(16000)
            wav_file.writeframes(audio_bytes)

        wav_bytes = wav_buffer.getvalue()
        logger.info(f"📦 Created WAV: {len(wav_bytes)} bytes")

        # Transcribe with speaker recognition (if enabled)
        speaker_name = None
        speaker_alias = None
        speaker_confidence = 0.0

        # B-3: device handler has no user_id (devices are unauthenticated voice
        # endpoints). Pass user=None and language=default — the platform builder
        # composes a prompt from rooms + users tables alone, no per-speaker bias.
        from services.whisper_prompt_builder import get_whisper_prompt_builder

        prompt_builder = get_whisper_prompt_builder()

        if settings.speaker_recognition_enabled:
            async with AsyncSessionLocal() as db_session:
                initial_prompt = await prompt_builder.build(
                    user_id=None,
                    room_id=None,
                    language=settings.default_language,
                    db_session=db_session,
                )
                result = await whisper.transcribe_bytes_with_speaker(
                    wav_bytes,
                    filename="device_audio.wav",
                    db_session=db_session,
                    initial_prompt=initial_prompt,
                    raise_stt_errors=True,
                )
                text = result.get("text", "")
                speaker_name = result.get("speaker_name")
                speaker_alias = result.get("speaker_alias")
                speaker_confidence = result.get("speaker_confidence", 0.0)

                if speaker_name:
                    logger.info(f"🎤 Speaker identified: {logged_content(speaker_name)} (@{speaker_alias}) - {speaker_confidence:.2f}")
        else:
            async with AsyncSessionLocal() as db_session:
                initial_prompt = await prompt_builder.build(
                    user_id=None,
                    room_id=None,
                    language=settings.default_language,
                    db_session=db_session,
                )
            text = await whisper.transcribe_bytes(
                wav_bytes,
                "device_audio.wav",
                initial_prompt=initial_prompt,
                raise_stt_errors=True,
            )

        if not text or not text.strip():
            stt_outcome = "empty"
            empty_turn()
            await device_manager.end_session(session_id, reason="empty_transcription")
            return

        stt_outcome = "text"
        logger.info(f"📝 Transcription: {logged_content(text)}")
        await device_manager.send_transcription(session_id, text, speaker_name, speaker_alias)

        # Process the transcribed text
        await _process_text_input(
            app, device_manager, session_id, text, speaker_name, speaker_alias,
            auth_result=auth_result,
        )

    except Exception as e:
        logger.error(f"❌ Audio processing failed: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")
        if stt_outcome is None:
            empty_turn(stt_failed=True)
        await device_manager.end_session(session_id, reason="processing_error")


async def _process_text_input(
    app: FastAPI,
    device_manager: DeviceManager,
    session_id: str,
    text: str,
    speaker_name: str | None = None,
    speaker_alias: str | None = None,
    auth_result: dict | None = None,
):
    """Process text input (from transcription or direct text) through intent → action → response"""

    device = device_manager.get_device_by_session(session_id)
    session = device_manager.get_session(session_id)

    if not device or not session:
        return

    try:
        ollama = app.state.ollama

        # Build room context for intent processing
        room_context = None
        if device:
            room_context = {
                "room_name": device.room,
                "room_id": device.room_id,
                "device_type": device.device_type,
            }
            # Add speaker info if available
            if speaker_name:
                room_context["speaker_name"] = speaker_name
            if speaker_alias:
                room_context["speaker_alias"] = speaker_alias

            logger.info(f"🏠 Room context: {device.room} (ID: {device.room_id})")

        # Extract intent with room context
        intent = await ollama.extract_intent(text, room_context=room_context)
        logger.info(f"🎯 Intent: {intent.get('intent')}")

        # Execute action if needed
        action_result = None
        if intent.get("intent") != "general.conversation":
            from services.action_executor import ActionExecutor
            mcp_mgr = getattr(app.state, 'mcp_manager', None)
            executor = ActionExecutor(mcp_manager=mcp_mgr)
            # The turn acts as the user of the handshake token (see
            # _turn_identity); the identity is never taken from the model.
            identity = await _turn_identity(auth_result)
            if identity is None:
                logger.warning(f"🔒 Device turn refused: no active user behind the socket ({intent.get('intent')})")
                action_result = {"success": False, "permission_denied": True, "message": _REFUSED["identity"]}
            elif not _is_offered_intent(intent.get("intent")):
                logger.warning("🔒 Device turn refused: the classifier named an intent it was not offered")
                action_result = {"success": False, "message": _REFUSED["intent"]}
            else:
                action_result = await executor.execute(
                    intent, user_permissions=identity[1], user_id=identity[0],
                )
            logger.info(f"⚡ Action result: {action_result.get('success')}")
            await device_manager.send_action_result(session_id, intent, action_result.get("success", False))

        # Generate response
        response_text = ""
        if action_result and action_result.get("success"):
            result_info = action_result.get("message", "")
            enhanced_prompt = f"""Der Nutzer hat gefragt: "{text}"
Die Aktion wurde ausgeführt: {result_info}
Gib eine kurze, natürliche Antwort. KEIN JSON, nur Text."""

            async for chunk in ollama.chat_stream(enhanced_prompt):
                response_text += chunk
                # Send streaming chunks to display-capable devices
                if device.capabilities.has_display:
                    await device_manager.send_stream_chunk(session_id, chunk)

        elif action_result and not action_result.get("success"):
            response_text = f"Entschuldigung, das konnte ich nicht ausführen: {action_result.get('message')}"
            if device.capabilities.has_display:
                await device_manager.send_stream_chunk(session_id, response_text)
        else:
            # Normal conversation
            async for chunk in ollama.chat_stream(text):
                response_text += chunk
                if device.capabilities.has_display:
                    await device_manager.send_stream_chunk(session_id, chunk)

        logger.info(f"💬 Response: {logged_content(response_text)}")

        # Send final response text (for display devices)
        if device.capabilities.has_display:
            await device_manager.send_response_text(session_id, response_text, is_final=True)

        # Generate TTS audio if response text exists
        if response_text:
            from services.piper_service import get_piper_service
            piper = get_piper_service()
            tts_audio = await piper.synthesize_to_bytes(response_text)

            if tts_audio:
                # Route TTS to the best available output device
                await _route_tts_output(device_manager, device, session_id, tts_audio)
            else:
                logger.warning(f"⚠️ TTS synthesis failed for session {session_id}")

    except Exception as e:
        logger.error(f"❌ Text processing failed: {type(e).__name__}: {error_text_without_content(e)}")
        logger.error(f"at {frames_without_content(e)}")

    # End session
    await device_manager.end_session(session_id, reason="completed")


@router.websocket("/ws/device")
async def device_websocket(
    websocket: WebSocket,
    token: str = Query(None, description="Authentication token")
):
    """
    Unified WebSocket endpoint for all device types (satellites and web clients).

    Supports:
    - Physical satellites (Raspberry Pi with ReSpeaker)
    - Web panels (stationary iPad/tablet)
    - Web tablets (mobile tablet)
    - Web browsers (desktop browser)
    - Web kiosks (touch terminals)

    Protocol v1.0:
    Device → Server:
        - {"type": "register", "device_id": str, "device_type": str, "room": str,
           "capabilities": {...}, "device_name": str?, "is_stationary": bool?, "protocol_version": str?}
        - {"type": "wakeword_detected", "keyword": str, "confidence": float, "session_id": str?}
        - {"type": "audio", "chunk": str (base64), "sequence": int, "session_id": str}
        - {"type": "audio_end", "session_id": str, "reason": str}
        - {"type": "start_session"} - Manual session start (web clients without wakeword)
        - {"type": "text", "content": str, "session_id": str?} - Text input (web clients)
        - {"type": "heartbeat", "status": str}

    Server → Device:
        - {"type": "register_ack", "success": bool, "config": {...}, "room_id": int?, "protocol_version": str}
        - {"type": "state", "state": "idle|listening|processing|speaking"}
        - {"type": "transcription", "session_id": str, "text": str, "speaker_name": str?, ...}
        - {"type": "action", "session_id": str, "intent": {...}, "success": bool}
        - {"type": "tts_audio", "session_id": str, "audio": str (base64), "is_final": bool}
        - {"type": "response_text", "session_id": str, "text": str, "is_final": bool}
        - {"type": "stream", "session_id": str, "content": str}
        - {"type": "session_end", "session_id": str, "reason": str}
        - {"type": "error", "code": str, "message": str}
    """
    # Extract client info
    user_agent = websocket.headers.get("user-agent", "") if websocket.headers else ""
    ip_address = websocket.client.host if websocket.client else "unknown"

    # Check authentication if enabled
    auth_result = await authenticate_websocket(websocket, token)
    if not auth_result:
        await websocket.close(code=WSAuthError.UNAUTHORIZED, reason="Authentication required")
        return

    # Check connection limits
    connection_limiter = get_connection_limiter()
    can_connect, reason = connection_limiter.can_connect(ip_address, f"pending-{ip_address}")
    if not can_connect:
        await websocket.close(code=4003, reason=reason)
        return

    await websocket.accept()
    logger.info(f"📱 Device WebSocket connection established (IP: {ip_address})")

    # Access app state through websocket.app
    app = websocket.app

    device_manager = get_device_manager()
    rate_limiter = get_rate_limiter()
    device_id = None

    # Read the socket also while a turn runs inline below, or uvicorn stops
    # reading at the first frame (the 30 s heartbeat) sent during the turn and
    # closes with 1011 after its keepalive budget (#1570). Frames are still
    # processed one at a time, in arrival order.
    frames = ClientFrameReader(websocket, decode="json", label="device")

    try:
        while True:
            data = await frames.next()

            # Rate limiting (use device_id if registered, otherwise IP)
            rate_key = device_id if device_id else ip_address
            allowed, reason = rate_limiter.check(rate_key, at=frames.arrived_at)
            if not allowed:
                await send_ws_error(websocket, WSErrorCode.RATE_LIMITED, reason)
                continue

            msg_type = data.get("type", "")

            # === REGISTRATION ===
            if msg_type == "register":
                # Validate registration message
                try:
                    reg_msg = WSRegisterMessage(**data)
                    device_id = reg_msg.device_id
                    device_type = reg_msg.device_type
                    room = reg_msg.room
                    device_name = reg_msg.device_name
                    is_stationary = reg_msg.is_stationary
                except ValidationError as e:
                    await send_ws_error(websocket, WSErrorCode.INVALID_MESSAGE, f"Invalid registration: {e}")
                    continue

                # Validate device type
                if device_type not in DEVICE_TYPES:
                    logger.warning(f"⚠️ Unknown device type: {device_type}, defaulting to web_browser")
                    device_type = DEVICE_TYPE_WEB_BROWSER

                # Check connection limits with actual device_id
                can_connect, conn_reason = connection_limiter.can_connect(ip_address, device_id)
                if not can_connect:
                    await send_ws_error(websocket, WSErrorCode.DEVICE_ERROR, conn_reason)
                    continue

                # Track connection
                connection_limiter.add_connection(ip_address, device_id)

                # Merge default capabilities with provided ones
                default_caps = DEFAULT_CAPABILITIES.get(device_type, {}).copy()
                provided_caps = reg_msg.capabilities.model_dump() if reg_msg.capabilities else {}
                capabilities = {**default_caps, **provided_caps}

                # Register device
                success = await device_manager.register(
                    device_id=device_id,
                    device_type=device_type,
                    room=room,
                    websocket=websocket,
                    capabilities=capabilities,
                    device_name=device_name,
                    is_stationary=is_stationary,
                    user_agent=user_agent,
                    ip_address=ip_address
                )

                # Persist to database
                room_id = None
                if success:
                    try:
                        from ha_glue.services.room_service import RoomService

                        async with AsyncSessionLocal() as db_session:
                            room_service = RoomService(db_session)
                            db_device = await room_service.register_device(
                                device_id=device_id,
                                room_name=room,
                                device_type=device_type,
                                device_name=device_name,
                                capabilities=capabilities,
                                is_stationary=is_stationary,
                                user_agent=user_agent,
                                ip_address=ip_address
                            )
                            if db_device:
                                room_id = db_device.room_id
                                device_manager.set_room_id(device_id, room_id)
                                logger.info(f"📍 Device {device_id} linked to room '{room}' (id: {room_id})")
                    except Exception as e:
                        logger.warning(f"⚠️ Failed to persist device to database: {error_text_without_content(e)}")

                # Load wake word config from config manager
                wakeword_config_manager = get_wakeword_config_manager()
                async with AsyncSessionLocal() as db_session:
                    wakeword_config = await wakeword_config_manager.get_config(db_session)

                # Subscribe to config updates with device info for tracking
                wakeword_config_manager.subscribe(
                    websocket=websocket,
                    device_id=device_id,
                    device_type="web_device"
                )

                # Send registration acknowledgement with protocol version
                await websocket.send_json({
                    "type": "register_ack",
                    "success": success,
                    "device_id": device_id,
                    "config": wakeword_config.to_satellite_config(),
                    "room_id": room_id,
                    "capabilities": capabilities,
                    "protocol_version": settings.ws_protocol_version
                })

                type_emoji = "📡" if device_type == DEVICE_TYPE_SATELLITE else "📱"
                logger.info(f"{type_emoji} Device {device_id} ({device_type}) registered in '{room}'")

            # === CONFIG ACK (after config_update is applied) ===
            elif msg_type == "config_ack":
                ack_success = data.get("success", False)
                active_keywords = data.get("active_keywords", [])
                failed_keywords = data.get("failed_keywords", [])
                ack_error = data.get("error")

                wakeword_config_manager = get_wakeword_config_manager()
                wakeword_config_manager.handle_config_ack(
                    device_id=device_id,
                    success=ack_success,
                    active_keywords=active_keywords,
                    failed_keywords=failed_keywords,
                    error=ack_error,
                )

            # === WAKE WORD DETECTION (satellites and web clients with wakeword) ===
            elif msg_type == "wakeword_detected":
                keyword = data.get("keyword", "unknown")
                confidence = data.get("confidence", 0.0)
                client_session_id = data.get("session_id")
                if client_session_id and device_manager.get_session(client_session_id):
                    # A client may name its session, never one that exists.
                    client_session_id = None

                session_id = await device_manager.start_session(
                    device_id=device_id,
                    keyword=keyword,
                    confidence=confidence,
                    session_id=client_session_id
                )

                if session_id:
                    logger.info(f"🎙️ Wake word '{keyword}' detected by {device_id}, session: {session_id}")
                else:
                    logger.warning(f"⚠️ Could not start session for {device_id}")

            # === MANUAL SESSION START (web clients without wakeword) ===
            elif msg_type == "start_session":
                session_id = await device_manager.start_session(
                    device_id=device_id,
                    keyword=None,
                    confidence=0.0
                )

                if session_id:
                    await websocket.send_json({
                        "type": "session_started",
                        "session_id": session_id
                    })
                    logger.info(f"🎙️ Manual session started by {device_id}: {session_id}")
                else:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Could not start session"
                    })

            # === AUDIO STREAMING ===
            elif msg_type == "audio":
                # Validate audio message
                try:
                    audio_msg = WSAudioMessage(**data)
                    session_id = audio_msg.session_id
                    chunk_b64 = audio_msg.chunk
                    sequence = audio_msg.sequence
                except ValidationError as e:
                    await send_ws_error(websocket, WSErrorCode.INVALID_MESSAGE, f"Invalid audio message: {e}")
                    continue

                if session_id and not _owns_session(device_manager, session_id, device_id):
                    await send_ws_error(websocket, WSErrorCode.SESSION_ERROR, "Unknown session")
                    continue

                if session_id and chunk_b64:
                    success, error = device_manager.buffer_audio(session_id, chunk_b64, sequence)
                    if not success:
                        # End session on buffer full to prevent further errors
                        if "buffer full" in error.lower():
                            await device_manager.end_session(session_id, reason="buffer_full")
                        await send_ws_error(websocket, WSErrorCode.BUFFER_FULL, error)

            # === END OF AUDIO / PROCESS REQUEST ===
            elif msg_type == "audio_end":
                session_id = data.get("session_id")
                reason = data.get("reason", "unknown")

                if not session_id:
                    continue
                if not _owns_session(device_manager, session_id, device_id):
                    await send_ws_error(websocket, WSErrorCode.SESSION_ERROR, "Unknown session")
                    continue

                logger.info(f"🔚 Audio ended for session {session_id} (reason: {reason})")
                await _process_device_session(
                    app, device_manager, session_id, turn_end_reason=reason,
                    auth_result=auth_result,
                )

            # === TEXT INPUT (web clients) ===
            elif msg_type == "text":
                content = data.get("content", "").strip()
                session_id = data.get("session_id")

                if not content:
                    continue

                # Start session if not provided
                if not session_id:
                    session_id = await device_manager.start_session(device_id=device_id)

                if not session_id or not _owns_session(device_manager, session_id, device_id):
                    if session_id:
                        await send_ws_error(websocket, WSErrorCode.SESSION_ERROR, "Unknown session")
                    continue

                logger.info(f"📝 Text input from {device_id}: {logged_content(content)}")

                # Process text directly (no STT needed)
                await _process_text_input(
                    app, device_manager, session_id, content, auth_result=auth_result,
                )

            # === NOTIFICATION ACK ===
            elif msg_type == "notification_ack":
                notification_id = data.get("notification_id")
                action = data.get("action", "acknowledged")
                if notification_id:
                    try:
                        async with AsyncSessionLocal() as db_session:
                            from services.notification_service import NotificationService
                            service = NotificationService(db_session)
                            # Same visibility rule as the REST routes: the browser
                            # toast acks over THIS socket, so an unscoped ack here
                            # let any connected client dismiss anyone's notification.
                            restrict, viewer_id = await service.resolve_ws_viewer_scope(auth_result)
                            if action == "dismissed":
                                done = await service.dismiss(
                                    notification_id, viewer_id=viewer_id,
                                    restrict_to_viewer=restrict,
                                )
                            else:
                                done = await service.acknowledge(
                                    notification_id, acknowledged_by=device_id,
                                    viewer_id=viewer_id, restrict_to_viewer=restrict,
                                )
                        if done:
                            logger.info(f"✅ Notification #{notification_id} {action} by {device_id}")
                        else:
                            logger.info(
                                f"Notification #{notification_id} {action} ignored for {device_id}: "
                                "not found or not visible to this connection"
                            )
                    except Exception as e:
                        logger.warning(f"⚠️ Notification ack failed: {error_text_without_content(e)}")

            # === HEARTBEAT ===
            elif msg_type == "heartbeat":
                if device_id:
                    device_manager.update_heartbeat(device_id)
                    await websocket.send_json({"type": "heartbeat_ack"})

    except WebSocketDisconnect:
        logger.info(f"👋 Device WebSocket disconnected: {device_id}")
    except Exception as e:
        if frames.closed_for_flood:
            # The reader closed the socket (frame budget, logged there); this
            # is the running turn's next send hitting it.
            logger.info(f"👋 Device WebSocket closed for a frame flood ({type(e).__name__})")
        else:
            logger.error(f"❌ Device WebSocket error: {type(e).__name__}: {error_text_without_content(e)}")
            logger.error(f"at {frames_without_content(e)}")
    finally:
        frames.stop()
        # Clean up connection limiter
        if device_id and ip_address:
            connection_limiter.remove_connection(ip_address, device_id)

        if device_id:
            # Mark device offline in database
            try:
                from ha_glue.services.room_service import RoomService

                async with AsyncSessionLocal() as db_session:
                    room_service = RoomService(db_session)
                    await room_service.set_device_online(device_id, False)
            except Exception as e:
                logger.warning(f"⚠️ Failed to mark device offline: {error_text_without_content(e)}")

            # Unsubscribe from wake word config updates
            wakeword_config_manager = get_wakeword_config_manager()
            wakeword_config_manager.unsubscribe(websocket)

            await device_manager.unregister(device_id, websocket=websocket)

        await frames.aclose()
