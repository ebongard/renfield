"""Renfield answers the phone (#1696): one session per call, many calls in parallel.

The gateway offers a call live (``agent_offer``, no seq, never replayed) on the
events connection. Accepting = opening ``wss://<gateway>/v1/calls/<call_id>/audio``
with the instance token; the gateway then answers and relays 16 kHz slin frames.
Design: ``docs/design/telephony-inbound-agent.md``.

Invariants:
- A caller has no user, no permissions, no tools. The session never calls the
  agent, the router, memory, the knowledge graph or RAG; the dialogue sees only
  this call (``telephony_dialogue``).
- No voiceprint: STT runs with ``embed=false`` and a reply that does not confirm
  ``embedded: false`` is dropped.
- Every failure ends on the answering machine: close code 4001 hands the caller
  back to the gateway, which continues to the recording. Shutdown (deploy) does
  the same for every running call.
- Logs carry a hashed call id and timings, never numbers, names or words.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from loguru import logger
from websockets.exceptions import ConnectionClosed

from utils.config import settings

RATE = 16000
FRAME_SECONDS = 0.02
READY_TIMEOUT_S = 6.0
VAD_CHUNK = 512  # samples per Silero step (32 ms at 16 kHz)
VAD_CONTEXT = 64
SPEECH_PROB = 0.5
SILENCE_PROB = 0.35
SPEECH_START_CHUNKS = 3  # ~100 ms of speech before a turn counts as started
PRE_ROLL_S = 0.3
END_SILENCE_S = 0.7
END_SILENCE_NUMBER_S = 1.5  # while the caller dictates a number
MAX_TURN_S = 30.0
NO_INPUT_S = 6.0
ECHO_TAIL_S = 0.2  # after our audio was played, line echo may still come back
SEND_CHUNK_S = 1.0
STT_TIMEOUT_S = 3.0
TTS_TIMEOUT_S = 2.0
MIN_TURN_LISTEN_S = 3.0  # the shortest turn still offered when the budget runs out
MIN_TURN_S = 0.25
# Early STT (TELEPHONY_AGENT_EARLY_STT): the turn goes to speech recognition this long BEFORE the
# end-of-turn silence is reached; if the caller speaks again the result is dropped. Measured
# 2026-12-04: one transcription costs the GPU ~0.2 s and the whole round trip ~0.5 s, so starting
# 0.45 s early hides it behind the wait for the end of the turn. Never earlier than EARLY_STT_MIN_S.
EARLY_STT_LEAD_S = 0.45
EARLY_STT_MIN_S = 0.25
# The line sends NO frames while the caller is silent (seen live 2026-12-04: every turn ended by the
# frame timeout, ~1 s late). Time without frames therefore counts as silence, checked this often.
GAP_POLL_S = 0.1
# Caller audio while Renfield speaks is not lost: the last CARRY_S of it is kept and put in front of
# the turn if the caller is (still) speaking within CARRY_S of listening again. Seen 2026-12-04: a
# caller who starts during our prompt lost the first word ("Bitte ..."). Echo of our own voice in that
# window is harmless: it only joins a turn the caller really started.
CARRY_S = 0.6
# Played the moment a turn ends, while STT + model + TTS run (~1.4 s), so the line is not dead.
# Not "Mhm": Piper garbles it (Whisper hears "Enaden"); "Okay." is clean (0.7 s) and neutral --
# "Ja." would sound like a yes to the caller's question. Never part of the transcript.
# Barge-in (#1696): the caller speaking over an answer stops it. Stricter than the start of a turn, because
# line echo of our own voice must not cut us off: BARGE_CHUNKS chunks in a row at BARGE_PROB or more.
BARGE_PROB = 0.7
BARGE_CHUNKS = 10  # ~320 ms
ACK_TEXT = "Okay."
CLOSE_HANGUP = 1000
CLOSE_FALLBACK = 4001
# Voice-server watch: a call without STT/TTS is a mute line, the answering machine is better.
VOICE_PROBE_S = 10.0
VOICE_PROBE_TIMEOUT_S = 3.0
VOICE_DOWN_AFTER = 2


def call_tag(call_id: str) -> str:
    """Log handle for a call: stable, carries no phone number (the Asterisk id is a timestamp)."""
    return hashlib.sha256(call_id.encode()).hexdigest()[:8]


class CallEnded(Exception):
    """The caller hung up or the audio connection is gone."""


# --------------------------------------------------------------------------- VAD


class _SharedVad:
    """The Silero model that faster-whisper ships, loaded once; each call keeps its own state."""

    _session = None

    @classmethod
    def session(cls):
        if cls._session is None:
            from faster_whisper.vad import get_vad_model

            cls._session = get_vad_model().session
        return cls._session


class StreamingVad:
    """Speech probability per 32 ms chunk, with recurrent state per call."""

    def __init__(self, session=None):
        import numpy as np

        self._np = np
        self._session = session
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._context = np.zeros((VAD_CONTEXT,), dtype="float32")
        self._pending = np.zeros((0,), dtype="float32")

    def _run(self, chunk):
        np = self._np
        x = np.concatenate([self._context, chunk]).reshape(1, -1)
        out, self._h, self._c = self._session.run(None, {"input": x, "h": self._h, "c": self._c})
        self._context = chunk[-VAD_CONTEXT:]
        return float(np.asarray(out).reshape(-1)[0])

    def feed(self, pcm: bytes) -> list[float]:
        """Probabilities for every complete chunk in the audio seen so far (~0.13 ms per chunk on CPU)."""
        np = self._np
        if self._session is None:
            self._session = _SharedVad.session()
        samples = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768.0
        self._pending = np.concatenate([self._pending, samples])
        probs = []
        while len(self._pending) >= VAD_CHUNK:
            chunk, self._pending = self._pending[:VAD_CHUNK], self._pending[VAD_CHUNK:]
            probs.append(self._run(chunk))
        return probs


# --------------------------------------------------------------------------- dialogue


@dataclass
class Reply:
    say: str
    done: bool = False
    expect: str = "text"  # "number" = longer pause before the turn ends
    spoken: bool = False  # the dialogue already handed ``say`` out piece by piece through ``speak``


Speak = Callable[[str], Awaitable[None]]


@dataclass
class TurnTiming:
    """Milliseconds per step of one turn; ``first_audio`` = end of speech → first frame of the
    answer sent, ``ack`` = end of speech → acknowledgement sent (-1: none was ready)."""

    ack: int = -1
    early: bool = False  # the text came from the early transcription
    early_started: int = 0  # early transcriptions started during this turn (each costs GPU)
    early_blocked: int = 0  # pauses where one would have started but another was still running
    carried_s: float = 0.0  # caller audio from while Renfield was speaking, put in front of the turn
    after_speech: int = -1  # end of the caller's speech -> first frame of the answer (what the caller waits)
    end: str = ""  # how the turn ended: silence | max | gap (no audio frames any more)
    audio_s: float = 0.0  # length of the clip that went to STT
    lead_s: float = 0.0  # audio received before the VAD called speech (part of it is the pre-roll)
    cut: bool = False  # the caller spoke over the answer (barge-in) and the rest was dropped

    stt: int = 0
    model: int = 0
    tts: int = 0
    first_audio: int = 0


class Dialogue:
    """What Renfield says. Subclasses: ``EchoDialogue`` here, ``MessageDialogue`` in telephony_dialogue.
    ``note`` = what the caller left ({name, reason, callback}); the recorder stores it at the end."""

    note: dict = {}

    def greeting(self) -> Reply:  # pragma: no cover - interface
        raise NotImplementedError

    async def respond(self, text: str, speak: Speak | None = None) -> Reply:  # pragma: no cover - interface
        """``speak``: hand out finished sentences while the answer is still being made; then return a
        Reply with ``spoken=True`` whose ``say`` is exactly what was handed out. Optional."""
        raise NotImplementedError

    def no_input(self, count: int) -> Reply:
        if count >= 2:
            return Reply("Ich höre leider nichts. Auf Wiederhören.", done=True)
        return Reply("Sind Sie noch da?")

    def last_turn(self) -> Reply:
        return Reply("Vielen Dank für Ihren Anruf. Auf Wiederhören.", done=True)


class EchoDialogue(Dialogue):
    """Diagnostic mode: repeats what it understood. Proves turn taking, STT, TTS and latency."""

    def greeting(self) -> Reply:
        return Reply(
            "Hallo, hier ist Renfield, ein KI-Assistent. Dies ist ein Test: "
            "Sagen Sie etwas, und ich wiederhole, was ich verstanden habe."
        )

    async def respond(self, text: str, speak: Speak | None = None) -> Reply:
        if not text:
            return Reply("Das habe ich nicht verstanden.")
        return Reply(f"Sie sagten: {text}")


# --------------------------------------------------------------------------- recorder


class CallRecorder:
    """Persistence hooks (#1696 step 3); the base class keeps nothing."""

    async def start(self, offer: dict) -> None:
        return None

    async def turn(self, speaker: str, text: str) -> None:
        return None

    async def finish(self, reason: str, dialogue: Dialogue) -> None:
        return None


# --------------------------------------------------------------------------- session


Speech = Callable[[str], Awaitable[bytes]]  # text -> WAV
Transcriber = Callable[[bytes], Awaitable[str]]  # WAV -> text


@dataclass
class CallSession:
    offer: dict
    ws_factory: Callable[[str], object]  # call_id -> async context manager of the audio connection
    dialogue: Dialogue
    synthesize: Speech
    transcribe: Transcriber
    recorder: CallRecorder = field(default_factory=CallRecorder)
    vad: StreamingVad | None = None
    max_turns: int = 8
    max_seconds: float = 180.0
    early_stt: bool = False
    stream_reply: bool = False  # speak the answer sentence by sentence while the model still writes
    barge_in: bool = False  # the caller may speak over an answer; the rest of it is dropped
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self):
        self.call_id = str(self.offer.get("call_id", ""))
        self.tag = call_tag(self.call_id)
        self._ws = None
        self._frames: asyncio.Queue = asyncio.Queue()
        self._carry: deque[tuple[float, bytes]] = deque(maxlen=max(1, int(CARRY_S / FRAME_SECONDS)))
        self._carried_s = 0.0
        self._speech_end_at = 0.0
        self._first_audio_at = 0.0
        self._marks: dict[str, asyncio.Event] = {}
        self._listening = False
        self._closed = asyncio.Event()
        self._mark_seq = 0
        self._started = 0.0
        self.timings: list[TurnTiming] = []
        self._ack_pcm: bytes | None = None
        self._ack_task: asyncio.Task | None = None
        self._early: asyncio.Task | None = None  # early transcription of the current turn
        self._early_valid = False  # False once the caller spoke again after it started
        self._early_tasks: set[asyncio.Task] = set()
        self._early_started = 0
        self._early_blocked = 0
        self._turn_end = ""
        self._lead_s = 0.0
        self._blocked_this_pause = False
        self.end_reason = "unknown"
        self._barge_armed = False  # an interruptible answer is playing
        self._barging = False  # the caller spoke over it: frames go to the next turn
        self._barged = asyncio.Event()
        self._barge_run = 0
        self._barge_vad = None
        self.barge_ins = 0
        if self.vad is None:
            self.vad = StreamingVad()

    # ------------------------------------------------------------------ run

    async def run(self) -> str:
        """Talk until done; returns the end reason. Never raises."""
        try:
            await self._safe(self.recorder.start(self.offer))
            async with self.ws_factory(self.call_id) as ws:
                self._ws = ws
                reader = asyncio.create_task(self._read())
                try:
                    await self._await_ready()
                    self._started = self.clock()
                    self.end_reason = await self._converse()
                    await self._close(CLOSE_HANGUP)
                except (CallEnded, ConnectionClosed):
                    self.end_reason = "caller_hangup"
                except asyncio.CancelledError:
                    self.end_reason = "shutdown"
                    await self._close(CLOSE_FALLBACK)
                    raise
                except Exception as e:  # every failure goes to the answering machine
                    logger.warning("Agent call {} failed ({}): to the answering machine", self.tag, type(e).__name__)
                    self.end_reason = "error"
                    await self._close(CLOSE_FALLBACK)
                finally:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await reader
        except asyncio.CancelledError:
            raise
        except Exception as e:  # connect refused, TLS, 404 (offer gone)
            logger.warning("Agent call {}: audio connection failed ({})", self.tag, type(e).__name__)
            self.end_reason = "connect_failed"
        finally:
            for t in list(self._early_tasks):
                t.cancel()
            await self._safe(self.recorder.finish(self.end_reason, self.dialogue))
            self._log_summary()
        return self.end_reason

    async def _safe(self, coro) -> None:
        try:
            await coro
        except Exception as e:  # the recorder must never break the call
            logger.warning("Agent call {}: recorder failed ({})", self.tag, type(e).__name__)

    def _log_summary(self) -> None:
        if not self.timings:
            logger.info("Agent call {} ended: {}, no turns", self.tag, self.end_reason)
            return
        first = sorted(t.first_audio for t in self.timings)
        heard = sorted(t.after_speech for t in self.timings)
        logger.info(
            "Agent call {} ended: {}, {} turns, answer after speech median {} ms / max {} ms,"
            " first audio median {} ms / max {} ms{}",
            self.tag, self.end_reason, len(self.timings), heard[len(heard) // 2], heard[-1],
            first[len(first) // 2], first[-1], f", {self.barge_ins} barge-ins" if self.barge_in else "",
        )

    async def _await_ready(self) -> None:
        raw = await asyncio.wait_for(self._ws.recv(), READY_TIMEOUT_S)
        msg = json.loads(raw) if isinstance(raw, str) else {}
        if msg.get("type") != "ready" or int(msg.get("rate", 0)) != RATE:
            raise RuntimeError("gateway not ready")
        # The reader starts only after this: it owns recv() from now on.
        self._reader_go.set()

    async def _converse(self) -> str:
        reply = self.dialogue.greeting()
        self._ack_task = asyncio.create_task(self._prepare_ack())  # ready long before the first turn ends
        try:
            return await self._converse_turns(reply)
        finally:
            if not self._ack_task.done():
                self._ack_task.cancel()

    async def _converse_turns(self, reply: Reply) -> str:
        await self._say(reply.say)
        await self.recorder.turn("renfield", reply.say)
        turns, silent = 0, 0
        while not reply.done:
            if self.clock() - self._started > self.max_seconds:
                reply = self.dialogue.last_turn()
                await self._say(reply.say)
                await self.recorder.turn("renfield", reply.say)
                return "max_seconds"
            if turns >= self.max_turns:
                reply = self.dialogue.last_turn()
                await self._say(reply.say)
                await self.recorder.turn("renfield", reply.say)
                return "max_turns"
            # A turn never outlasts the call budget: Asterisk cuts the line hard at AGENT_MAX_SECONDS.
            remaining = self.max_seconds - (self.clock() - self._started)
            audio = await self._listen(
                END_SILENCE_NUMBER_S if reply.expect == "number" else END_SILENCE_S,
                max(MIN_TURN_LISTEN_S, min(MAX_TURN_S, remaining)),
            )
            if audio is None:
                silent += 1
                logger.info("Agent call {}: no input ({})", self.tag, silent)
                reply = self.dialogue.no_input(silent)
                cut = await self._say(reply.say, interruptible=not reply.done)
                await self.recorder.turn("renfield", reply.say + (" …" if cut else ""))
                if reply.done:
                    return "no_input"
                continue
            silent = 0
            turns += 1
            timing = TurnTiming()
            ended = self.clock()
            await self._acknowledge(timing, since=ended)
            t0 = self.clock()
            timing.early_started, timing.early_blocked = self._early_started, self._early_blocked
            timing.end = self._turn_end
            timing.audio_s = max(0.0, (len(audio) - 44) / 2 / RATE)
            timing.lead_s = self._lead_s
            timing.carried_s = self._carried_s
            text, timing.early = await self._transcribe_turn(audio)
            timing.stt = int((self.clock() - t0) * 1000)
            await self.recorder.turn("caller", text)
            t0 = self.clock()
            if self.stream_reply:
                reply, cut = await self._respond_streaming(text, timing, since=ended, t0=t0)
            else:
                reply = await self.dialogue.respond(text)
                timing.model = int((self.clock() - t0) * 1000)
                cut = await self._say(reply.say, timing=timing, since=ended, interruptible=True)
            if self._speech_end_at:
                timing.after_speech = int((self._first_audio_at - self._speech_end_at) * 1000)
            await self.recorder.turn("renfield", reply.say + (" …" if cut else ""))
            timing.cut = cut
            if cut and reply.done:  # the caller still had something to say: hear it before hanging up
                reply = Reply(reply.say, done=False, expect=reply.expect)
            self.timings.append(timing)
            logger.info(
                "Agent call {} turn {}: answer {} ms after speech | audio {:.2f} s (lead {:.2f} s, carried {:.2f} s),"
                " end {}, ack {} ms, stt {} ms{}, model {} ms, tts {} ms, first audio {} ms{}",
                self.tag, turns, timing.after_speech, timing.audio_s, timing.lead_s, timing.carried_s, timing.end,
                timing.ack, timing.stt,
                (f" (early {'used' if timing.early else 'not used'}, {timing.early_started} started,"
                 f" {timing.early_blocked} blocked)") if self.early_stt else "",
                timing.model, timing.tts, timing.first_audio, ", cut by the caller" if cut else "",
            )
        return "done"

    # ------------------------------------------------------------------ acknowledgement

    async def _prepare_ack(self) -> None:
        from services.telephony_audio import wav_to_rate

        try:
            wav = await asyncio.wait_for(self.synthesize(ACK_TEXT), TTS_TIMEOUT_S + 3)
            self._ack_pcm = wav_to_rate(wav, RATE)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the call works without it, the pause is just longer
            logger.info("Agent call {}: no acknowledgement ({})", self.tag, type(e).__name__)

    async def _acknowledge(self, timing: TurnTiming, *, since: float) -> None:
        """Send the acknowledgement without waiting for it to play: the answer queues behind it,
        and the answer's mark confirms both."""
        if not self._ack_pcm or self._closed.is_set():
            return
        await self._ws.send(self._ack_pcm)
        timing.ack = int((self.clock() - since) * 1000)

    # ------------------------------------------------------------------ audio in

    async def _read(self) -> None:
        await self._reader_go.wait()
        try:
            async for msg in self._ws:
                if isinstance(msg, bytes):
                    if self._listening or self._barging:
                        self._frames.put_nowait(msg)
                    else:  # stamped: the line sends nothing in pauses, so count alone is no age limit
                        self._carry.append((asyncio.get_running_loop().time(), msg))
                        if self._barge_armed:
                            self._check_barge(msg)
                    continue
                try:
                    ev = json.loads(msg)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("type") == "mark_played":
                    done = self._marks.get(str(ev.get("id", "")))
                    if done is not None:
                        done.set()
                        self._barge_armed = False  # all of it played: speech from now on is the next turn
        except Exception:  # closed connection = call over
            pass
        finally:
            self._closed.set()
            self._frames.put_nowait(None)
            for ev in self._marks.values():
                ev.set()

    def _arm_barge(self) -> None:
        if self._barge_vad is None:
            self._barge_vad = StreamingVad() if isinstance(self.vad, StreamingVad) else type(self.vad)()
        self._barge_run = 0
        self._barged.clear()
        self._barge_armed = True

    def _check_barge(self, frame: bytes) -> None:
        """Caller speech over an interruptible answer: from now on the frames belong to the next turn,
        starting with the recent ones (the start of what the caller said)."""
        for p in self._barge_vad.feed(frame):
            self._barge_run = self._barge_run + 1 if p >= BARGE_PROB else 0
        if self._barge_run < BARGE_CHUNKS:
            return
        self._barge_armed = False
        self._barging = True
        now = asyncio.get_running_loop().time()
        for t, f in self._carry:
            if t >= now - CARRY_S:
                self._frames.put_nowait(f)
        self._carry.clear()
        self.barge_ins += 1
        self._barged.set()

    @property
    def _reader_go(self) -> asyncio.Event:
        ev = getattr(self, "_reader_go_ev", None)
        if ev is None:
            ev = self._reader_go_ev = asyncio.Event()
        return ev

    async def _listen(self, end_silence_s: float, max_s: float = MAX_TURN_S) -> bytes | None:
        """One caller turn (at most ``max_s``) as a WAV, or None after NO_INPUT_S without speech."""
        from services.telephony_audio import pcm_to_wav

        barged = self._barging
        while not barged and not self._frames.empty():  # nothing from before we started listening
            self._frames.get_nowait()
        self._listening = True
        self._barging = False  # the frames queued since the caller spoke over us start this turn
        self._early, self._early_valid = None, False
        self._early_started = self._early_blocked = 0
        self._turn_end = ""
        self._carried_s = 0.0
        early_at = max(EARLY_STT_MIN_S, end_silence_s - EARLY_STT_LEAD_S)
        self._blocked_this_pause = False
        loop = asyncio.get_running_loop()
        last_frame_at = listen_at = loop.time()
        carry = [] if barged else [f for t, f in self._carry if t >= listen_at - CARRY_S]
        self._carry.clear()
        try:
            pre: deque[bytes] = deque(maxlen=max(1, int(PRE_ROLL_S / FRAME_SECONDS)))
            turn: list[bytes] = []
            speech_run = 0
            silence_s = 0.0
            started = False
            waited = 0.0
            spoken = 0.0
            voiced = 0.0  # time the VAD called speech: pre-roll and pauses do not count
            while True:
                if self._closed.is_set() and self._frames.empty():
                    raise CallEnded()
                timeout = NO_INPUT_S - waited if not started else GAP_POLL_S
                try:
                    frame = await asyncio.wait_for(self._frames.get(), max(0.05, timeout))
                except TimeoutError:
                    if not started:
                        return None
                    now = loop.time()  # real time: an injected test clock must not stall this
                    silence_s += now - last_frame_at
                    last_frame_at = now
                    if silence_s >= end_silence_s:
                        self._turn_end = "gap"
                        break
                    self._maybe_start_early(turn, silence_s, early_at, voiced)
                    continue
                if frame is None:
                    raise CallEnded()
                last_frame_at = loop.time()
                dur = len(frame) / 2 / RATE
                probs = self.vad.feed(frame)  # ~0.13 ms per 32 ms chunk: cheaper inline than a thread hop
                if not started:
                    waited += dur
                    pre.append(frame)
                    for p in probs:
                        speech_run = speech_run + 1 if p >= SPEECH_PROB else 0
                    if speech_run >= SPEECH_START_CHUNKS:
                        started = True
                        self._lead_s = waited
                        self._speech_end_at = self.clock()
                        voiced = speech_run * VAD_CHUNK / RATE
                        turn = list(pre)
                        if carry and loop.time() - listen_at <= CARRY_S:
                            turn = carry + turn
                            self._carried_s = sum(len(f) for f in carry) / 2 / RATE
                        spoken = len(turn) * FRAME_SECONDS
                    elif waited >= NO_INPUT_S:
                        return None
                    continue
                turn.append(frame)
                spoken += dur
                resumed = False
                for p in probs:
                    if p < SILENCE_PROB:
                        silence_s += VAD_CHUNK / RATE
                    elif p >= SPEECH_PROB:
                        silence_s = 0.0
                        voiced += VAD_CHUNK / RATE
                        resumed = True
                        self._speech_end_at = self.clock()
                        self._blocked_this_pause = False
                if resumed and self._early_valid:
                    self._early_valid = False  # the caller went on: that text is incomplete
                if silence_s >= end_silence_s or spoken >= max_s:
                    self._turn_end = "silence" if silence_s >= end_silence_s else "max"
                    break
                self._maybe_start_early(turn, silence_s, early_at, voiced)
            if voiced < MIN_TURN_S:  # a click, a cough, line noise: no turn
                self._early_valid = False
                return None
            return pcm_to_wav(b"".join(turn), RATE)
        finally:
            self._listening = False

    # ------------------------------------------------------------------ early transcription

    def _maybe_start_early(self, turn: list[bytes], silence_s: float, early_at: float, voiced: float) -> None:
        if not self.early_stt or self._early_valid or silence_s < early_at or voiced < MIN_TURN_S:
            return
        if not self._early_busy():
            from services.telephony_audio import pcm_to_wav

            self._start_early(pcm_to_wav(b"".join(turn), RATE))
            self._early_started += 1
        elif not self._blocked_this_pause:
            self._early_blocked += 1
            self._blocked_this_pause = True

    def _early_busy(self) -> bool:
        """At most one early transcription per call in flight: a dropped one still costs the GPU."""
        return self._early is not None and not self._early.done()

    def _start_early(self, wav: bytes) -> None:
        task = asyncio.create_task(self.transcribe(wav))
        self._early, self._early_valid = task, True
        self._early_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._early_tasks.discard(t)
            if not t.cancelled():
                t.exception()  # retrieved: a dropped early result never logs "never retrieved"

        task.add_done_callback(_done)

    async def _transcribe_turn(self, audio: bytes) -> tuple[str, bool]:
        """The early text when the caller did not speak again after it started, else a normal pass."""
        task, valid = self._early, self._early_valid
        self._early, self._early_valid = None, False
        if task is not None and valid:
            await asyncio.wait({task})
            if not task.cancelled() and task.exception() is None:
                return task.result(), True
            logger.info("Agent call {}: early transcription failed, normal pass", self.tag)
        return await self.transcribe(audio), False

    # ------------------------------------------------------------------ audio out

    async def _respond_streaming(
        self, text: str, timing: TurnTiming, *, since: float, t0: float
    ) -> tuple[Reply, bool]:
        """The answer goes out sentence by sentence while the model still writes; one mark at the end.
        Returns the reply and whether the caller cut it short (the model still finishes: the note counts)."""
        pieces: asyncio.Queue = asyncio.Queue()
        speaker = asyncio.create_task(self._say_pieces(pieces, timing=timing, since=since, interruptible=True))
        try:
            reply = await self.dialogue.respond(text, speak=pieces.put)
            timing.model = int((self.clock() - t0) * 1000)
            if not reply.spoken:
                await pieces.put(reply.say)
            await pieces.put(None)
            cut = await speaker
        finally:
            if not speaker.done():
                speaker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await speaker
        return reply, cut

    async def _say(
        self, text: str, *, timing: TurnTiming | None = None, since: float | None = None, interruptible: bool = False
    ) -> bool:
        pieces: asyncio.Queue = asyncio.Queue()
        pieces.put_nowait(text)
        pieces.put_nowait(None)
        return await self._say_pieces(pieces, timing=timing, since=since, interruptible=interruptible)

    async def _say_pieces(
        self,
        pieces: asyncio.Queue,
        *,
        timing: TurnTiming | None = None,
        since: float | None = None,
        interruptible: bool = False,
    ) -> bool:
        """Synthesize and send each piece as it comes (None = the end), then wait until all of it played.
        Interruptible (with barge-in on): caller speech stops it, the unplayed rest is flushed at the gateway
        and further pieces are dropped. Returns True when the caller cut it short."""
        interruptible = interruptible and self.barge_in
        try:
            return await self._play_pieces(pieces, timing, since, interruptible)
        finally:
            self._barge_armed = False

    async def _play_pieces(
        self, pieces: asyncio.Queue, timing: TurnTiming | None, since: float | None, interruptible: bool
    ) -> bool:
        from services.telephony_audio import wav_to_rate

        # Registered before any audio goes out: a line that drops from here on sets it (_read's finally).
        self._mark_seq += 1
        mark = f"m{self._mark_seq}"
        played = self._marks[mark] = asyncio.Event()
        step = int(SEND_CHUNK_S * RATE) * 2
        sent = 0
        self._barged.clear()
        try:
            while (text := await pieces.get()) is not None:
                if self._barged.is_set():
                    continue  # cut short: the rest of the answer is not spoken (the queue still drains)
                t0 = self.clock()
                wav = await asyncio.wait_for(self.synthesize(text), TTS_TIMEOUT_S + 3)
                pcm = wav_to_rate(wav, RATE)
                if timing is not None and not sent:
                    timing.tts = int((self.clock() - t0) * 1000)
                if self._closed.is_set():
                    raise CallEnded()
                for i in range(0, len(pcm), step):
                    if self._barged.is_set():
                        break
                    await self._ws.send(pcm[i : i + step])
                    if interruptible and not sent and i == 0:
                        self._arm_barge()  # only once something plays: a cut answer always said something
                    if not sent and i == 0:
                        self._first_audio_at = self.clock()
                        if timing is not None and since is not None:
                            timing.first_audio = int((self._first_audio_at - since) * 1000)
                sent += len(pcm)
            if not sent:
                return False
            if not self._barged.is_set():
                await self._ws.send(json.dumps({"type": "mark", "id": mark}))
                if self._closed.is_set():
                    raise CallEnded()
                waits = {asyncio.ensure_future(played.wait()), asyncio.ensure_future(self._barged.wait())}
                try:
                    await asyncio.wait(waits, timeout=sent / 2 / RATE + 5.0, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waits:
                        w.cancel()
                if not played.is_set() and not self._barged.is_set():
                    logger.warning("Agent call {}: playback mark not confirmed", self.tag)
            if self._barged.is_set() and not played.is_set():
                await self._ws.send(json.dumps({"type": "flush"}))  # the unplayed rest is dropped
                logger.info("Agent call {}: the caller spoke over the answer, playback stopped", self.tag)
                return True
        finally:
            self._marks.pop(mark, None)
        if self._closed.is_set():
            raise CallEnded()
        await asyncio.sleep(ECHO_TAIL_S)
        return False

    async def _close(self, code: int) -> None:
        with contextlib.suppress(Exception):
            await self._ws.close(code)


# --------------------------------------------------------------------------- manager


async def synthesize_wav(text: str) -> bytes:
    from services.piper_service import get_piper_service

    wav = await asyncio.wait_for(get_piper_service().synthesize_to_bytes(text, "de"), TTS_TIMEOUT_S + 3)
    if not wav:
        raise RuntimeError("tts failed")
    return wav


def _service_token() -> str:
    if not settings.voice_server_auth_enabled:
        return ""
    from services.auth_service import create_access_token

    return create_access_token({"sub": "service:telephony", "scope": "voice"})


async def transcribe_wav(audio: bytes) -> str:
    """Text of one caller turn; no voiceprint, verified. "" when nothing was understood."""
    from services.caller_lookup import _clean
    from services.voice_server_client import stt

    reply = await asyncio.wait_for(
        stt(
            audio, filename="turn.wav", content_type="audio/wav", language="de",
            auth_token=_service_token(), timeout_s=STT_TIMEOUT_S, embed=False,
        ),
        STT_TIMEOUT_S + 1,
    )
    if not isinstance(reply, dict) or reply.get("embedded") is not False or reply.get("speaker_embedding") is not None:
        raise RuntimeError("voice-server did not confirm embedded:false")
    return _clean(reply.get("text") or "", 500)


class AgentCalls:
    """All running agent calls of this instance. ``on_offer`` never blocks the events connection."""

    def __init__(
        self,
        ws_factory: Callable[[str], object],
        *,
        dialogue_factory: Callable[[dict], Dialogue] | None = None,
        recorder_factory: Callable[[dict], CallRecorder] | None = None,
        synthesize: Speech = synthesize_wav,
        transcribe: Transcriber = transcribe_wav,
        voice_probe: Callable[[], Awaitable[bool]] | None = None,
    ):
        self.ws_factory = ws_factory
        self.voice_probe = voice_probe or probe_voice_server
        self.voice_down = False  # known down: offers go to the answering machine instead of a mute call
        self._voice_failures = 0
        self._voice_watch: asyncio.Task | None = None
        self.dialogue_factory = dialogue_factory or default_dialogue
        self.recorder_factory = recorder_factory or default_recorder
        self.synthesize = synthesize
        self.transcribe = transcribe
        self.sessions: dict[str, asyncio.Task] = {}

    def on_offer(self, event: dict) -> bool:
        """Start a session for an offer, or let the gateway fall back (return False) by doing nothing."""
        call_id = str(event.get("call_id") or "")[:64]
        tag = call_tag(call_id)
        if not settings.telephony_inbound_agent_enabled:
            return False
        if not call_id or call_id in self.sessions:
            return False
        # No age check against our own clock: the gateway's clock is another host's. A stale
        # offer fails at the claim (404 after the gateway's offer timeout) = connect_failed.
        if len(self.sessions) >= settings.telephony_agent_max_calls:
            logger.info("Agent offer {}: {} calls running, left to the answering machine", tag, len(self.sessions))
            return False
        if self.voice_down:
            logger.info("Agent offer {}: voice-server unreachable, left to the answering machine", tag)
            return False
        session = CallSession(
            offer=event,
            ws_factory=self.ws_factory,
            dialogue=self.dialogue_factory(event),
            synthesize=self.synthesize,
            transcribe=self.transcribe,
            recorder=self.recorder_factory(event),
            max_turns=settings.telephony_agent_max_turns,
            max_seconds=float(settings.telephony_agent_max_seconds),
            early_stt=settings.telephony_agent_early_stt,
            stream_reply=settings.telephony_agent_stream_reply,
            barge_in=settings.telephony_agent_barge_in,
        )
        task = asyncio.create_task(session.run(), name=f"agent-call-{tag}")
        self.sessions[call_id] = task
        task.add_done_callback(lambda _t, cid=call_id: self.sessions.pop(cid, None))
        logger.info("Agent offer {} accepted ({} running)", tag, len(self.sessions))
        return True

    async def warm_up(self) -> bool:
        """Load the VAD model and scipy off the event loop and check the model's interface once.

        Without this the first call would block the events connection and every other
        call's audio for a few hundred ms. Returns False (and logs) when the VAD does not
        work: every call would then fail after the greeting."""

        def _load():
            from services.telephony_audio import resample_pcm

            resample_pcm(b"\x00\x00" * 441, 22050, RATE)
            probs = StreamingVad().feed(b"\x00\x00" * VAD_CHUNK)
            if len(probs) != 1 or not 0.0 <= probs[0] <= 1.0:
                raise RuntimeError("unexpected VAD output")

        try:
            await asyncio.to_thread(_load)
            return True
        except Exception as e:
            logger.error("Agent calls: speech detection unusable ({}), calls will fail", type(e).__name__)
            return False

    def start_voice_watch(self) -> None:
        if self._voice_watch is None or self._voice_watch.done():
            self._voice_watch = asyncio.create_task(self._watch_voice(), name="agent-voice-watch")

    async def check_voice(self) -> None:
        """One probe. Down after ``VOICE_DOWN_AFTER`` failures in a row, up again after one success."""
        try:
            ok = await asyncio.wait_for(self.voice_probe(), VOICE_PROBE_TIMEOUT_S + 1)
        except Exception:
            ok = False
        if ok:
            if self.voice_down:
                logger.info("Agent calls: voice-server reachable again, offers are taken")
            self.voice_down, self._voice_failures = False, 0
            return
        self._voice_failures += 1
        if not self.voice_down and self._voice_failures >= VOICE_DOWN_AFTER:
            self.voice_down = True
            logger.warning("Agent calls: voice-server unreachable, offers go to the answering machine")

    async def _watch_voice(self) -> None:
        while True:
            await self.check_voice()
            await asyncio.sleep(VOICE_PROBE_S)

    async def shutdown(self) -> None:
        """Deploy/stop: every running call goes back to the answering machine (close 4001)."""
        if self._voice_watch is not None:
            self._voice_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._voice_watch
        tasks = list(self.sessions.values())
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def probe_voice_server() -> bool:
    """The voice-server answers /health and its speech recognition is loaded."""
    import httpx

    if not settings.voice_server_url:
        return True  # nothing to watch: STT/TTS run elsewhere
    async with httpx.AsyncClient(timeout=VOICE_PROBE_TIMEOUT_S) as client:
        r = await client.get(settings.voice_server_url.rstrip("/") + "/health")
    if r.status_code != 200:
        return False
    body = r.json()
    return body.get("status") == "ok" and body.get("stt_ready", True) is not False


def default_dialogue(event: dict) -> Dialogue:
    if settings.telephony_agent_mode == "message":
        from services.telephony_dialogue import MessageDialogue

        return MessageDialogue(event)
    return EchoDialogue()


def default_recorder(event: dict) -> CallRecorder:
    if settings.telephony_agent_mode == "message":
        from services.telephony_calls_store import DbCallRecorder

        return DbCallRecorder(event)
    return CallRecorder()


def audio_url(events_url: str, call_id: str) -> str:
    """``wss://host:port/v1/events`` -> ``wss://host:port/v1/calls/<call_id>/audio``."""
    from urllib.parse import quote, urlsplit, urlunsplit

    parts = urlsplit(events_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/v1/calls/{quote(call_id, safe='')}/audio", "", ""))


def make_ws_factory(events_url: str, token: str, ssl_ctx, connect=None):
    if connect is None:
        from websockets.asyncio.client import connect as ws_connect

        connect = ws_connect

    def factory(call_id: str):
        kwargs = {"additional_headers": {"Authorization": f"Bearer {token}"}, "ping_interval": 20,
                  "max_size": 2**20, "open_timeout": 3}
        if ssl_ctx is not None:
            kwargs["ssl"] = ssl_ctx
        return connect(audio_url(events_url, call_id), **kwargs)

    return factory
