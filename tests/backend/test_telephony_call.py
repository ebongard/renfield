"""Renfield answers the phone (#1696): call session, offers, audio helpers.

The gateway's audio connection is faked in-process (``FakeLine``): it sends
``ready``, records what Renfield plays, answers every mark with
``mark_played`` and then "speaks" the next scripted caller turn. The VAD is
replaced by an amplitude rule, STT and TTS by stubs -- no model, no network.
"""

import asyncio
import contextlib
import io
import json
import struct
import wave
from unittest.mock import patch

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from services import telephony_audio as ta
from services import telephony_call as tcall
from services import telephony_client as tc
from utils.config import settings

pytestmark = pytest.mark.unit

RATE = 16000
FRAME = 640  # 20 ms slin16


def frames(seconds: float, loud: bool) -> list[bytes]:
    sample = struct.pack("<h", 6000 if loud else 0)
    return [sample * (FRAME // 2) for _ in range(int(seconds / 0.02))]


def wav(seconds=0.2, rate=22050, channels=1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 1000) * int(seconds * rate) * channels)
    return out.getvalue()


class AmplitudeVad:
    """Speech = loud. Same contract as StreamingVad.feed: one probability per 512 samples."""

    def __init__(self):
        self.pending = b""

    def feed(self, pcm: bytes) -> list[float]:
        self.pending += pcm
        probs = []
        while len(self.pending) >= 1024:
            chunk, self.pending = self.pending[:1024], self.pending[1024:]
            loud = abs(struct.unpack("<h", chunk[:2])[0]) > 1000
            probs.append(0.9 if loud else 0.0)
        return probs


class Listening:
    """Set while a call session is inside ``_listen`` (the ``fast`` fixture wires it up).

    A fake line that plays a caller turn "after the prompt" waits for this instead of a fixed
    delay: frames that arrive before the session listens are carried over, not heard, so a
    stalled event loop used to change what a test measured."""

    def __init__(self):
        self.event = asyncio.Event()

    async def wait(self, limit: float = 1.0) -> None:
        """Returns once the session listens -- or after ``limit``, for a prompt no turn follows."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.event.wait(), limit)


LISTENING = Listening()


class FakeLine:
    """The gateway end of one call's audio connection."""

    def __init__(self, script, *, ready=None, hang_up_after=None, keepalive=True, greeting_plays_s=0.0):
        self.keepalive = keepalive  # False: no frames while the caller is silent (as the live line does)
        # How long the FIRST prompt takes to play. Instant by default; a test about the age of
        # earlier audio sets it, because "old" is measured against CARRY_S in real time.
        self.greeting_plays_s = greeting_plays_s
        self.script = list(script)  # caller turns, each a list of frames (None = say nothing)
        self.ready = ready or {"type": "ready", "rate": 16000, "frame_bytes": 640}
        self.hang_up_after = hang_up_after  # close after this many marks
        self.played = bytearray()
        self.marks: list[str] = []
        self.close_code = None
        self.paths: list[str] = []
        self.headers: list[str] = []

    def check(self, connection, request):
        self.paths.append(request.path)
        self.headers.append(request.headers.get("Authorization", ""))
        return None

    async def handler(self, ws):
        await ws.send(json.dumps(self.ready))
        # Audio from before the call starts. It reaches a turn only while it is younger than CARRY_S
        # when Renfield first listens (the session knows the age of audio, not what it belongs to).
        for f in frames(0.2, loud=True):
            await ws.send(f)
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    self.played += msg
                    continue
                ev = json.loads(msg)
                if ev.get("type") != "mark":
                    continue
                self.marks.append(ev["id"])
                if len(self.marks) == 1:
                    await asyncio.sleep(self.greeting_plays_s)
                await ws.send(json.dumps({"type": "mark_played", "id": ev["id"]}))
                if self.hang_up_after is not None and len(self.marks) >= self.hang_up_after:
                    await ws.close()
                    return
                if self.script:
                    turn = self.script.pop(0)
                    await asyncio.sleep(0.05)
                    await LISTENING.wait()
                    for f in turn or []:
                        await ws.send(f)
                    # keep the line alive with silence (keepalive) or send nothing, like the live line
                    for f in frames(1.0, loud=False) if self.keepalive else []:
                        await ws.send(f)
        finally:
            self.close_code = ws.close_code


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    LISTENING.event = asyncio.Event()
    real_listen = tcall.CallSession._listen

    async def listen(self, *args, **kwargs):
        LISTENING.event.set()  # no await before _listen sets _listening: nothing is read in between
        try:
            return await real_listen(self, *args, **kwargs)
        finally:
            LISTENING.event.clear()

    monkeypatch.setattr(tcall.CallSession, "_listen", listen)
    monkeypatch.setattr(tcall, "NO_INPUT_S", 0.4)
    monkeypatch.setattr(tcall, "END_SILENCE_S", 0.1)
    monkeypatch.setattr(tcall, "END_SILENCE_NUMBER_S", 0.2)
    monkeypatch.setattr(tcall, "ECHO_TAIL_S", 0.0)
    monkeypatch.setattr(tcall, "READY_TIMEOUT_S", 1.0)


async def run_call(line, *, dialogue=None, transcribe=None, recorder=None, **kw):
    async with serve(line.handler, "127.0.0.1", 0, process_request=line.check) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        factory = tcall.make_ws_factory(url, "tok", None)
        heard = []

        async def stt(audio):
            heard.append(audio)
            return "hallo welt"

        async def tts(text):
            return wav(0.1)

        session = tcall.CallSession(
            offer={"call_id": "1764.5", "did": "+49301", "caller": "+49170"},
            ws_factory=factory,
            dialogue=dialogue or tcall.EchoDialogue(),
            synthesize=tts,
            transcribe=transcribe or stt,
            recorder=recorder or tcall.CallRecorder(),
            vad=AmplitudeVad(),
            **kw,
        )
        reason = await asyncio.wait_for(session.run(), 10)
        await asyncio.sleep(0.05)
        return reason, session, heard


class ListRecorder(tcall.CallRecorder):
    def __init__(self):
        self.events = []

    async def start(self, offer):
        self.events.append(("start", offer["call_id"]))

    async def turn(self, speaker, text):
        self.events.append((speaker, text))

    async def finish(self, reason, dialogue):
        self.events.append(("finish", reason))


# --------------------------------------------------------------------------- session


async def test_echo_call_turn_taking_and_hangup():
    # The line sends 0.2 s of audio on connect. The greeting plays longer than CARRY_S, so by the
    # time Renfield listens that audio is stale. (With an instant greeting it was ~0.5 s old --
    # inside CARRY_S, and rightly carried: the assertion below then held only on a slow machine.)
    line = FakeLine([frames(0.4, loud=True)], greeting_plays_s=tcall.CARRY_S + 0.2)
    rec = ListRecorder()
    reason, session, heard = await run_call(line, recorder=rec, max_turns=1)
    assert reason == "max_turns"
    assert line.close_code == 1000  # Renfield hung up regularly
    assert line.paths == ["/v1/calls/1764.5/audio"] and line.headers == ["Bearer tok"]
    assert line.marks == ["m1", "m2", "m3"]  # greeting, echo, goodbye
    assert len(line.played) > 0 and len(line.played) % 2 == 0
    # one turn, as a 16 kHz WAV, without the audio sent before Renfield listened
    assert len(heard) == 1
    with wave.open(io.BytesIO(heard[0])) as w:
        assert w.getframerate() == RATE and w.getnchannels() == 1
        assert 0.3 <= w.getnframes() / RATE <= 0.9
    assert rec.events[0] == ("start", "1764.5")
    assert ("caller", "hallo welt") in rec.events
    assert ("renfield", "Sie sagten: hallo welt") in rec.events
    assert rec.events[-1] == ("finish", "max_turns")
    assert len(session.timings) == 1 and session.timings[0].first_audio >= 0
    assert session.timings[0].carried_s == 0.0  # the audio from before the greeting is long stale
    assert session.timings[0].after_speech >= session.timings[0].first_audio


async def test_no_input_twice_says_goodbye():
    line = FakeLine([None, None, None])
    rec = ListRecorder()
    reason, _, heard = await run_call(line, recorder=rec)
    assert reason == "no_input" and heard == []
    assert line.marks == ["m1", "m2", "m3"]  # greeting, "noch da?", goodbye
    assert line.close_code == 1000
    # every prompt Renfield spoke is in the transcript, not only the answers to a turn
    spoken = [text for who, text in rec.events if who == "renfield"]
    assert len(spoken) == 3


class OverlapLine(FakeLine):
    """The caller starts speaking while Renfield's prompt is still playing (before mark_played)."""

    def __init__(self, before: float, after: float, pause: float = 0.0):
        super().__init__([], keepalive=False)
        self.before, self.after, self.pause = before, after, pause

    async def handler(self, ws):
        await ws.send(json.dumps(self.ready))
        sent = False
        async for msg in ws:
            if isinstance(msg, bytes):
                continue
            ev = json.loads(msg)
            if ev.get("type") != "mark":
                continue
            if not sent:
                sent = True
                for f in frames(self.before, loud=True):  # still during our prompt: Renfield is not listening
                    await ws.send(f)
                await asyncio.sleep(0.05)
                await ws.send(json.dumps({"type": "mark_played", "id": ev["id"]}))
                await LISTENING.wait()
                await asyncio.sleep(self.pause)
                for f in frames(self.after, loud=True):  # in real time, like the line
                    await ws.send(f)
                    await asyncio.sleep(len(f) / 2 / RATE)
            else:
                await ws.send(json.dumps({"type": "mark_played", "id": ev["id"]}))


async def test_speech_that_started_during_our_prompt_is_kept():
    line = OverlapLine(before=0.3, after=0.4)
    reason, session, heard = await run_call(line, max_turns=1)
    assert reason == "max_turns" and len(heard) == 1
    t = session.timings[0]
    assert 0.25 <= t.carried_s <= 0.35
    with wave.open(io.BytesIO(heard[0])) as w:
        assert w.getnframes() / RATE >= 0.65  # the first word is in the turn


async def test_audio_younger_than_the_carry_window_is_carried(monkeypatch):
    """The counterpart of the stale case in test_echo_call_turn_taking_and_hangup: the same audio,
    but still inside CARRY_S when Renfield listens and the caller speaks -- it joins the turn."""
    monkeypatch.setattr(tcall, "CARRY_S", 5.0)  # far above what connecting + an instant greeting take
    line = FakeLine([frames(0.4, loud=True)])
    _reason, session, _heard = await run_call(line, max_turns=1)
    assert session.timings[0].carried_s == pytest.approx(0.2)


async def test_speech_long_after_listening_does_not_get_the_old_audio(monkeypatch):
    monkeypatch.setattr(tcall, "NO_INPUT_S", 2.0)
    line = OverlapLine(before=0.3, after=0.4, pause=0.9)  # > CARRY_S after listening started
    reason, session, heard = await run_call(line, max_turns=1)
    assert reason == "max_turns" and len(heard) == 1
    assert session.timings[0].carried_s == 0.0
    with wave.open(io.BytesIO(heard[0])) as w:
        assert w.getnframes() / RATE <= 0.55


async def test_caller_hangup_during_call():
    line = FakeLine([], hang_up_after=1)
    rec = ListRecorder()
    reason, _, _ = await run_call(line, recorder=rec)
    assert reason == "caller_hangup"
    assert rec.events[-1] == ("finish", "caller_hangup")


async def test_a_failing_step_hands_the_caller_to_the_answering_machine():
    async def broken(_audio):
        raise RuntimeError("voice-server down")

    line = FakeLine([frames(0.4, loud=True)])
    reason, _, _ = await run_call(line, transcribe=broken)
    assert reason == "error"
    assert line.close_code == tcall.CLOSE_FALLBACK


async def test_wrong_ready_falls_back():
    line = FakeLine([], ready={"type": "ready", "rate": 8000})
    reason, _, _ = await run_call(line)
    assert reason == "error" and line.close_code == tcall.CLOSE_FALLBACK


async def test_connect_failure_is_reported_not_raised():
    def factory(_cid):
        return connect("ws://127.0.0.1:1/v1/calls/x/audio", open_timeout=1)

    rec = ListRecorder()
    session = tcall.CallSession(
        offer={"call_id": "x"}, ws_factory=factory, dialogue=tcall.EchoDialogue(),
        synthesize=None, transcribe=None, recorder=rec, vad=AmplitudeVad(),
    )
    assert await session.run() == "connect_failed"
    assert rec.events == [("start", "x"), ("finish", "connect_failed")]


async def test_max_seconds_ends_politely():
    line = FakeLine([frames(0.4, loud=True)] * 3)
    reason, _, _ = await run_call(line, max_seconds=0.0)
    assert reason == "max_seconds" and line.close_code == 1000


async def test_number_question_waits_longer_and_dialogue_can_finish():
    class Ask(tcall.Dialogue):
        def greeting(self):
            return tcall.Reply("Ihre Nummer?", expect="number")

        async def respond(self, text):
            return tcall.Reply("Danke.", done=True)

    line = FakeLine([frames(0.3, loud=True) + frames(0.15, loud=False) + frames(0.3, loud=True)])
    reason, _, heard = await run_call(line, dialogue=Ask())
    assert reason == "done"
    # the 150 ms pause did not end the turn (number mode waits 200 ms here)
    with wave.open(io.BytesIO(heard[0])) as w:
        assert w.getnframes() / RATE >= 0.7


async def test_shutdown_cancel_closes_with_fallback():
    line = FakeLine([None] * 10)

    async def slow_tts(_text):
        await asyncio.sleep(5)
        return wav()

    async with serve(line.handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        rec = ListRecorder()
        session = tcall.CallSession(
            offer={"call_id": "c"}, ws_factory=tcall.make_ws_factory(url, "t", None),
            dialogue=tcall.EchoDialogue(), synthesize=slow_tts, transcribe=None, recorder=rec, vad=AmplitudeVad(),
        )
        task = asyncio.create_task(session.run())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
    assert line.close_code == tcall.CLOSE_FALLBACK
    assert rec.events[-1] == ("finish", "shutdown")


async def test_recorder_failure_never_breaks_the_call():
    class Broken(tcall.CallRecorder):
        async def start(self, offer):
            raise RuntimeError("db down")

        async def finish(self, reason, dialogue):
            raise RuntimeError("db down")

    line = FakeLine([None, None])
    reason, _, _ = await run_call(line, recorder=Broken())
    assert reason == "no_input"


def test_dialogue_defaults():
    d = tcall.EchoDialogue()
    assert "KI-Assistent" in d.greeting().say  # AI notice first (EU AI Act Art. 50)
    assert d.no_input(1).done is False and d.no_input(2).done is True
    assert d.last_turn().done is True
    assert asyncio.run(d.respond("")).say == "Das habe ich nicht verstanden."


def test_call_tag_is_stable_and_not_the_id():
    assert tcall.call_tag("1764.5") == tcall.call_tag("1764.5")
    assert "1764" not in tcall.call_tag("1764.5") and len(tcall.call_tag("x")) == 8


# --------------------------------------------------------------------------- VAD


def test_streaming_vad_chunks_and_keeps_state():
    class Session:
        def __init__(self):
            self.inputs = []

        def run(self, _out, feeds):
            self.inputs.append(feeds["input"].shape)
            import numpy as np

            return np.array([[0.7]], dtype="float32"), feeds["h"] + 1, feeds["c"]

    s = Session()
    vad = tcall.StreamingVad(session=s)
    assert vad.feed(b"\x00\x00" * 300) == []  # less than one chunk
    probs = vad.feed(b"\x00\x00" * 800)  # 1100 samples -> 2 chunks
    assert probs == [pytest.approx(0.7)] * 2
    assert s.inputs == [(1, 576), (1, 576)]
    assert float(vad._h[0, 0, 0]) == 2.0  # recurrent state carried across chunks


# --------------------------------------------------------------------------- offers


@pytest.fixture
def agent_on():
    with patch.object(settings, "telephony_inbound_agent_enabled", True), patch.object(
        settings, "telephony_agent_max_calls", 2
    ):
        yield


def _calls():
    started = []

    class Dummy(tcall.CallRecorder):
        pass

    calls = tcall.AgentCalls(lambda cid: None)

    async def fake_run(self):
        started.append(self.call_id)
        await asyncio.sleep(10)

    return calls, started, fake_run


async def test_offer_starts_sessions_up_to_the_limit(agent_on):
    calls, started, fake_run = _calls()
    with patch.object(tcall.CallSession, "run", fake_run):
        assert calls.on_offer({"call_id": "a", "ts": 999.0})
        assert not calls.on_offer({"call_id": "a", "ts": 999.0})  # same call twice
        assert calls.on_offer({"call_id": "b", "ts": 999.5})
        assert not calls.on_offer({"call_id": "c", "ts": 999.5})  # limit 2: the gateway falls back
        await asyncio.sleep(0.01)
        assert started == ["a", "b"]
        await calls.shutdown()
    assert calls.sessions == {}


async def test_empty_offers_are_left_alone_and_no_clock_comparison(agent_on):
    calls, started, fake_run = _calls()
    with patch.object(tcall.CallSession, "run", fake_run):
        assert not calls.on_offer({"ts": 1000.0})
        assert not calls.on_offer({"call_id": ""})
        # the gateway's clock is another host's: a "stale" ts is not ours to judge
        assert calls.on_offer({"call_id": "a", "ts": 1.0})
        await asyncio.sleep(0.01)
        assert started == ["a"]
        await calls.shutdown()


def test_offer_ignored_when_off():
    calls, _, _ = _calls()
    with patch.object(settings, "telephony_inbound_agent_enabled", False):
        assert not calls.on_offer({"call_id": "a", "ts": 1000.0})


def test_default_dialogue_and_recorder_echo_mode():
    with patch.object(settings, "telephony_agent_mode", "echo"):
        assert isinstance(tcall.default_dialogue({}), tcall.EchoDialogue)
        assert type(tcall.default_recorder({})) is tcall.CallRecorder


def test_audio_url():
    assert tcall.audio_url("wss://10.0.0.1:8090/v1/events", "1764.5") == "wss://10.0.0.1:8090/v1/calls/1764.5/audio"
    assert tcall.audio_url("ws://h:1/v1/events", "a/b") == "ws://h:1/v1/calls/a%2Fb/audio"


def test_ws_factory_passes_token_and_ssl():
    seen = {}

    def fake_connect(url, **kw):
        seen.update(url=url, **kw)
        return "cm"

    f = tcall.make_ws_factory("wss://h:1/v1/events", "secret", "CTX", connect=fake_connect)
    assert f("c1") == "cm"
    assert seen["url"] == "wss://h:1/v1/calls/c1/audio"
    assert seen["additional_headers"] == {"Authorization": "Bearer secret"} and seen["ssl"] == "CTX"


# --------------------------------------------------------------------------- STT / TTS


async def test_transcribe_requires_confirmed_no_voiceprint():
    async def ok(*a, **kw):
        assert kw["embed"] is False
        return {"text": "  Hallo​ Welt ", "embedded": False}

    async def old_server(*a, **kw):
        return {"text": "Hallo", "speaker_embedding": [0.1]}

    with patch("services.voice_server_client.stt", ok):
        assert await tcall.transcribe_wav(b"x") == "Hallo Welt"
    with patch("services.voice_server_client.stt", old_server), pytest.raises(RuntimeError):
        await tcall.transcribe_wav(b"x")


async def test_synthesize_empty_raises():
    class Piper:
        async def synthesize_to_bytes(self, text, lang):
            return b""

    with patch("services.piper_service.get_piper_service", lambda: Piper()), pytest.raises(RuntimeError):
        await tcall.synthesize_wav("x")


def test_service_token_only_with_auth():
    with patch.object(settings, "voice_server_auth_enabled", False):
        assert tcall._service_token() == ""


# --------------------------------------------------------------------------- audio helpers


def test_wav_to_rate_resamples_and_downmixes():
    pcm = ta.wav_to_rate(wav(0.5, rate=22050, channels=2), 16000)
    assert abs(len(pcm) / 2 - 8000) <= 2
    assert ta.wav_to_rate(wav(0.1, rate=16000), 16000) == struct.pack("<h", 1000) * 1600


def test_bad_wav_is_rejected():
    with pytest.raises(ta.AudioFormatError):
        ta.wav_to_mono_pcm(b"nope")
    with pytest.raises(ta.AudioFormatError):
        ta.wav_to_mono_pcm(ta.pcm_to_wav(b"", 16000))


def test_pcm_to_wav_roundtrip():
    pcm = struct.pack("<h", 5) * 160
    assert ta.wav_to_mono_pcm(ta.pcm_to_wav(pcm, 16000)) == (pcm, 16000)
    assert ta.resample_pcm(b"", 8000, 16000) == b""


# --------------------------------------------------------------------------- events connection


def test_is_offer():
    assert tc._is_offer(json.dumps({"type": "agent_offer", "call_id": "a"}))
    assert not tc._is_offer(json.dumps({"type": "agent_offer", "seq": 3}))  # buffered = not a live offer
    assert not tc._is_offer(json.dumps({"type": "incoming_call", "seq": 1}))
    assert not tc._is_offer("agent_offer but not json")
    assert not tc._is_offer(b"\x00")


async def test_offer_is_not_delayed_by_a_slow_delivery():
    """An incoming_call whose notifications take long must not hold up the agent offer behind it."""
    release = asyncio.Event()
    offers, delivered = [], []

    async def handler(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "welcome", "instance": "haushalt", "epoch": "E", "last_seq": 0}))
        await ws.send(json.dumps({"type": "incoming_call", "seq": 1, "call_id": "c1", "did": "d", "caller": "x"}))
        await ws.send(json.dumps({"type": "agent_offer", "call_id": "c1", "did": "d", "caller": "x", "ts": 1.0}))
        await ws.wait_closed()

    class Store:
        seq = 0

        async def load(self):
            return "E", 0

        async def save(self, epoch, seq):
            Store.seq = seq

        async def is_done(self, key):
            return False

        async def mark_done(self, key):
            return None

    async def deliver(event):
        await release.wait()
        delivered.append(event["call_id"])

    def bad_offer_handler(event):
        offers.append(event["call_id"])
        raise RuntimeError("boom")  # never breaks the connection

    async with serve(handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        client = tc.TelephonyClient(url, "t", Store(), deliver, on_offer=bad_offer_handler)
        task = asyncio.create_task(client.run())
        try:
            for _ in range(100):
                if offers:
                    break
                await asyncio.sleep(0.02)
            assert offers == ["c1"] and delivered == []  # offer handled while delivery still waits
            release.set()
            for _ in range(100):
                if Store.seq == 1:
                    break
                await asyncio.sleep(0.02)
            assert delivered == ["c1"] and Store.seq == 1
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


# --------------------------------------------------------------------------- review fixes


async def test_a_click_is_not_a_turn():
    """A short noise passes the 3-chunk speech start but is under MIN_TURN_S of voiced time."""
    click = frames(0.12, loud=True) + frames(0.6, loud=False)
    line = FakeLine([click, click, click])
    reason, _, heard = await run_call(line)
    assert heard == []  # never sent to STT
    assert reason == "no_input"


async def test_listen_is_bounded_by_the_remaining_call_time(monkeypatch):
    seen = []
    original = tcall.CallSession._listen

    async def spy(self, end_silence_s, max_s=tcall.MAX_TURN_S):
        seen.append(max_s)
        return await original(self, end_silence_s, max_s)

    monkeypatch.setattr(tcall.CallSession, "_listen", spy)
    line = FakeLine([None, None, None])
    await run_call(line, max_seconds=10.0)
    assert seen and all(tcall.MIN_TURN_LISTEN_S <= m <= 10.0 for m in seen)


class _DroppingWs:
    """A line that answers 'ready' and then fails every send, like a caller hanging up mid-sentence."""

    def __init__(self):
        self.closed_with = None
        self._gone = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        return json.dumps({"type": "ready", "rate": 16000})

    async def send(self, _data):
        from websockets.exceptions import ConnectionClosedOK
        from websockets.frames import Close

        raise ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True)

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._gone.wait()
        raise StopAsyncIteration

    async def close(self, code=1000):
        self.closed_with = code
        self._gone.set()


async def test_hangup_while_sending_is_a_hangup_not_an_error():
    ws = _DroppingWs()

    async def tts(_text):
        return wav(0.1)

    rec = ListRecorder()
    session = tcall.CallSession(
        offer={"call_id": "s1"}, ws_factory=lambda _cid: ws, dialogue=tcall.EchoDialogue(),
        synthesize=tts, transcribe=None, recorder=rec, vad=AmplitudeVad(),
    )
    assert await session.run() == "caller_hangup"
    assert rec.events[-1] == ("finish", "caller_hangup")


async def test_cancel_during_recorder_start_still_finishes():
    gate = asyncio.Event()

    class Slow(ListRecorder):
        async def start(self, offer):
            await super().start(offer)
            await gate.wait()

    rec = Slow()
    session = tcall.CallSession(
        offer={"call_id": "s2"}, ws_factory=lambda _cid: None, dialogue=tcall.EchoDialogue(),
        synthesize=None, transcribe=None, recorder=rec, vad=AmplitudeVad(),
    )
    task = asyncio.create_task(session.run())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rec.events[-1][0] == "finish"


async def test_warm_up_checks_the_vad(monkeypatch):
    calls = tcall.AgentCalls(lambda cid: None)

    class Session:
        def run(self, _out, inputs):
            import numpy as np

            return np.array([[0.1]], dtype="float32"), inputs["h"], inputs["c"]

    monkeypatch.setattr(tcall._SharedVad, "_session", Session())
    assert await calls.warm_up() is True

    class Broken:
        def run(self, _out, _inputs):
            raise RuntimeError("wrong model interface")

    monkeypatch.setattr(tcall._SharedVad, "_session", Broken())
    assert await calls.warm_up() is False


async def test_offer_with_agent_off_is_skipped_quietly(caplog):
    """No on_offer here: an agent_offer must not count as a malformed frame."""
    import logging

    async def handler(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "welcome", "instance": "haushalt", "epoch": "E", "last_seq": 0}))
        await ws.send(json.dumps({"type": "agent_offer", "call_id": "c9", "ts": 1.0}))
        await ws.send(json.dumps({"type": "incoming_call", "seq": 1, "call_id": "c9", "did": "d", "caller": "x"}))
        await ws.wait_closed()

    delivered = []

    class Store:
        async def load(self):
            return "E", 0

        async def save(self, epoch, seq):
            return None

        async def is_done(self, key):
            return False

        async def mark_done(self, key):
            return None

    async def deliver(event):
        delivered.append(event["type"])

    async with serve(handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        client = tc.TelephonyClient(url, "t", Store(), deliver)
        with caplog.at_level(logging.WARNING):
            task = asyncio.create_task(client.run())
            try:
                for _ in range(100):
                    if delivered:
                        break
                    await asyncio.sleep(0.02)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
    assert delivered == ["incoming_call"]
    assert "malformed" not in caplog.text


async def test_call_logs_carry_timings_but_no_words_or_numbers():
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        line = FakeLine([frames(0.4, loud=True)])
        await run_call(line, max_turns=1)
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "turn 1: answer " in text and " ms after speech | audio " in text and "end silence, ack " in text and "stt " in text and "ended: max_turns" in text
    assert "hallo welt" not in text.lower() and "+49170" not in text and "1764.5" not in text


def _tone(amplitude: int, seconds: float = 0.1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack("<h", amplitude) * int(seconds * RATE))
    return out.getvalue()


async def _call_with_tts(tts):
    line = FakeLine([frames(0.4, loud=True)])
    async with serve(line.handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        rec = tcall.CallRecorder()
        said: list[str] = []

        async def turn(speaker, text):
            said.append(text)

        rec.turn = turn

        async def stt(_audio):
            return "hallo"

        session = tcall.CallSession(
            offer={"call_id": "ack-1"}, ws_factory=tcall.make_ws_factory(url, "tok", None),
            dialogue=tcall.EchoDialogue(), synthesize=tts, transcribe=stt, recorder=rec,
            vad=AmplitudeVad(), max_turns=1,
        )
        reason = await asyncio.wait_for(session.run(), 10)
    return reason, session, line, said


async def test_acknowledgement_plays_between_end_of_turn_and_answer():
    async def tts(text):
        return _tone(3000 if text == tcall.ACK_TEXT else 1000)

    reason, session, line, said = await _call_with_tts(tts)
    assert reason == "max_turns"
    samples = [abs(s) for (s,) in struct.iter_unpack("<h", bytes(line.played))]
    first_ack = next(i for i, s in enumerate(samples) if s > 2000)
    # greeting before it, the answer after it
    assert any(800 < s < 1200 for s in samples[:first_ack])
    last_ack = max(i for i, s in enumerate(samples) if s > 2000)
    assert any(800 < s < 1200 for s in samples[last_ack:])
    assert 0 <= session.timings[0].ack <= session.timings[0].first_audio
    assert tcall.ACK_TEXT not in said  # never part of the transcript


async def test_call_works_when_the_acknowledgement_cannot_be_synthesized():
    async def tts(text):
        if text == tcall.ACK_TEXT:
            raise RuntimeError("piper down")
        return _tone(1000)

    reason, session, line, _ = await _call_with_tts(tts)
    assert reason == "max_turns"
    assert session.timings[0].ack == -1
    assert all(abs(s) < 2000 for (s,) in struct.iter_unpack("<h", bytes(line.played)))


# --------------------------------------------------------------------------- early STT


@pytest.fixture
def early_timing(monkeypatch):
    # end of turn after 0.3 s of silence, early transcription after 0.1 s
    monkeypatch.setattr(tcall, "END_SILENCE_S", 0.3)
    monkeypatch.setattr(tcall, "EARLY_STT_LEAD_S", 0.2)
    monkeypatch.setattr(tcall, "EARLY_STT_MIN_S", 0.05)


async def _early_call(caller_turn, *, transcribe, early_stt=True, keepalive=True):
    line = FakeLine([caller_turn], keepalive=keepalive)
    said: list[str] = []
    rec = tcall.CallRecorder()

    async def turn(speaker, text):
        if speaker == "caller":
            said.append(text)

    rec.turn = turn
    async with serve(line.handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"

        async def tts(_text):
            return wav(0.05)

        session = tcall.CallSession(
            offer={"call_id": "early-1"}, ws_factory=tcall.make_ws_factory(url, "tok", None),
            dialogue=tcall.EchoDialogue(), synthesize=tts, transcribe=transcribe, recorder=rec,
            vad=AmplitudeVad(), max_turns=1, early_stt=early_stt,
        )
        reason = await asyncio.wait_for(session.run(), 10)
    return reason, session, said


def _pcm_seconds(audio: bytes) -> float:
    with wave.open(io.BytesIO(audio)) as w:
        return w.getnframes() / w.getframerate()


async def test_early_transcription_is_used_when_the_caller_stays_silent(early_timing):
    calls: list[float] = []

    async def stt(audio):
        calls.append(_pcm_seconds(audio))
        return "hallo"

    reason, session, said = await _early_call(frames(0.4, loud=True), transcribe=stt)
    assert reason == "max_turns"
    assert said == ["hallo"]
    assert len(calls) == 1  # the early pass only, no second transcription
    assert session.timings[0].early is True
    assert not session._early_tasks


async def test_early_text_is_dropped_when_the_caller_speaks_again(early_timing):
    calls: list[float] = []

    async def stt(audio):
        calls.append(_pcm_seconds(audio))
        return f"{len(calls)}"

    # speech, a pause longer than the early mark but shorter than the end of turn, more speech
    turn = frames(0.4, loud=True) + frames(0.16, loud=False) + frames(0.4, loud=True)
    reason, _session, said = await _early_call(turn, transcribe=stt)
    assert reason == "max_turns"
    assert len(calls) >= 2
    # the text that reached the dialogue was made from the WHOLE turn, not from the first half
    used = int(said[0])
    assert calls[used - 1] == max(calls)
    assert calls[0] < max(calls)


async def test_failed_early_transcription_falls_back_to_a_normal_pass(early_timing):
    calls: list[float] = []

    async def stt(audio):
        calls.append(_pcm_seconds(audio))
        if len(calls) == 1:
            raise RuntimeError("voice-server busy")
        return "zweiter versuch"

    reason, session, said = await _early_call(frames(0.4, loud=True), transcribe=stt)
    assert reason == "max_turns"
    assert said == ["zweiter versuch"]
    assert len(calls) == 2
    assert session.timings[0].early is False


async def test_without_the_flag_transcription_starts_only_at_the_end_of_the_turn(early_timing):
    calls: list[float] = []

    async def stt(audio):
        calls.append(_pcm_seconds(audio))
        return "hallo"

    _reason, session, said = await _early_call(frames(0.4, loud=True), transcribe=stt, early_stt=False)
    assert said == ["hallo"] and len(calls) == 1
    assert session.timings[0].early is False


async def test_agent_calls_pass_the_setting_on(monkeypatch):
    monkeypatch.setattr(settings, "telephony_inbound_agent_enabled", True)
    monkeypatch.setattr(settings, "telephony_agent_early_stt", True)
    seen = {}
    real = tcall.CallSession

    def capture(**kw):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(tcall, "CallSession", capture)
    calls = tcall.AgentCalls(lambda _cid: None)
    monkeypatch.setattr(real, "run", lambda self: asyncio.sleep(0))
    assert calls.on_offer({"call_id": "x1"}) is True
    await asyncio.sleep(0)
    assert seen["early_stt"] is True


async def test_turn_log_counts_early_starts_and_names_how_the_turn_ended(early_timing):
    from loguru import logger

    async def stt(_audio):
        return "hallo"

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        await _early_call(frames(0.4, loud=True), transcribe=stt)
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "end silence" in text
    assert "(early used, 1 started, 0 blocked)" in text


async def test_turn_that_ends_without_frames_is_logged_as_gap(monkeypatch):
    # The caller's side stops sending audio (no RTP during a pause): the turn ends by the frame timeout.
    monkeypatch.setattr(tcall, "END_SILENCE_S", 1.2)  # FakeLine sends only 1.0 s of silence after a turn
    calls = []

    async def stt(audio):
        calls.append(audio)
        return "hallo"

    _reason, session, said = await _early_call(frames(0.4, loud=True), transcribe=stt, early_stt=False)
    assert said == ["hallo"]
    assert session.timings[0].end == "gap"


async def test_a_line_without_frames_in_pauses_ends_the_turn_after_the_silence(early_timing):
    # Live 2026-12-04: the line sends nothing while the caller is quiet. That time is silence: the turn
    # ends after END_SILENCE_S (not after a frame timeout) and the early transcription starts on the way.
    calls = []

    async def stt(audio):
        calls.append(audio)
        return "hallo"

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    _reason, session, said = await _early_call(frames(0.4, loud=True), transcribe=stt, keepalive=False)
    assert said == ["hallo"]
    assert session.timings[0].end == "gap"
    assert session.timings[0].early is True and len(calls) == 1
    assert 0.35 <= session.timings[0].audio_s <= 0.4 + tcall.PRE_ROLL_S + 0.1
    assert session.timings[0].lead_s > 0
    assert loop.time() - t0 < 1.0 + tcall.END_SILENCE_S  # no extra second of waiting


async def test_a_gap_after_speech_drops_the_early_text_when_speech_resumes(early_timing):
    # speech, a pause with no frames at all (early starts), speech again: the whole turn is transcribed
    calls: list[float] = []

    async def stt(audio):
        calls.append(_pcm_seconds(audio))
        return f"{len(calls)}"

    class GapLine(FakeLine):
        async def handler(self, ws):
            await ws.send(json.dumps(self.ready))
            async for msg in ws:
                if isinstance(msg, bytes):
                    continue
                ev = json.loads(msg)
                if ev.get("type") != "mark":
                    continue
                await ws.send(json.dumps({"type": "mark_played", "id": ev["id"]}))
                if self.script:
                    self.script.pop(0)
                    await asyncio.sleep(0.05)
                    await LISTENING.wait()
                    for f in frames(0.4, loud=True):
                        await ws.send(f)
                    await asyncio.sleep(0.2)  # > early mark (0.1 s), < end of turn (0.3 s)
                    for f in frames(0.4, loud=True):
                        await ws.send(f)

    line = GapLine([None])
    said: list[str] = []
    rec = tcall.CallRecorder()

    async def turn(speaker, text):
        if speaker == "caller":
            said.append(text)

    rec.turn = turn
    async with serve(line.handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"

        async def tts(_text):
            return wav(0.05)

        session = tcall.CallSession(
            offer={"call_id": "gap-1"}, ws_factory=tcall.make_ws_factory(url, "tok", None),
            dialogue=tcall.EchoDialogue(), synthesize=tts, transcribe=stt, recorder=rec,
            vad=AmplitudeVad(), max_turns=1, early_stt=True,
        )
        await asyncio.wait_for(session.run(), 10)
    assert len(calls) >= 2
    assert calls[int(said[0]) - 1] == max(calls)  # the text came from the whole turn



# --------------------------------------------------------------------------- streamed answer


class StreamingDialogue(tcall.EchoDialogue):
    def __init__(self, *, pieces=("Erster Satz hier.", "Zweiter Satz da."), gap=0.3, spoken=True):
        self.pieces, self.gap, self.spoken, self.calls = pieces, gap, spoken, []

    async def respond(self, text, speak=None):
        self.calls.append(speak is not None)
        if speak is None or not self.spoken:
            return tcall.Reply(" ".join(self.pieces))
        for i, p in enumerate(self.pieces):
            if i:
                await asyncio.sleep(self.gap)
            await speak(p)
        return tcall.Reply(" ".join(self.pieces), spoken=True)


async def test_streamed_answer_starts_playing_before_the_dialogue_is_done():
    line = FakeLine([frames(0.4, loud=True)])
    rec = ListRecorder()
    synth: list[str] = []

    d = StreamingDialogue()
    async with serve(line.handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"

        async def tts(text):
            synth.append(text)
            return wav(0.05)

        async def stt(_audio):
            return "hallo"

        session = tcall.CallSession(
            offer={"call_id": "s-1"}, ws_factory=tcall.make_ws_factory(url, "tok", None), dialogue=d,
            synthesize=tts, transcribe=stt, recorder=rec, vad=AmplitudeVad(), max_turns=1, stream_reply=True,
        )
        reason = await asyncio.wait_for(session.run(), 10)
    assert reason == "max_turns" and d.calls == [True]
    t = session.timings[0]
    assert t.first_audio < t.model  # the first sentence was on the line while the dialogue still worked
    i = synth.index("Erster Satz hier.")
    assert synth[i + 1] == "Zweiter Satz da."  # each sentence synthesized on its own, in order
    assert ("renfield", "Erster Satz hier. Zweiter Satz da.") in rec.events
    assert line.marks == ["m1", "m2", "m3"]  # greeting, ONE mark for the streamed answer, goodbye


async def test_streaming_session_speaks_an_unspoken_reply_itself():
    line = FakeLine([frames(0.4, loud=True)])
    rec = ListRecorder()
    d = StreamingDialogue(spoken=False)
    reason, _session, _ = await run_call(line, dialogue=d, recorder=rec, max_turns=1, stream_reply=True)
    assert reason == "max_turns" and d.calls == [True]
    assert ("renfield", "Erster Satz hier. Zweiter Satz da.") in rec.events
    assert line.marks == ["m1", "m2", "m3"]


async def test_without_the_flag_the_dialogue_is_not_asked_to_stream():
    line = FakeLine([frames(0.4, loud=True)])
    d = StreamingDialogue()
    reason, _session, _ = await run_call(line, dialogue=d, max_turns=1)
    assert reason == "max_turns" and d.calls == [False]


async def test_streamed_answer_on_a_dropped_line_ends_the_call():
    line = FakeLine([frames(0.4, loud=True)], hang_up_after=1)
    d = StreamingDialogue()
    reason, _session, _ = await run_call(line, dialogue=d, max_turns=1, stream_reply=True)
    assert reason == "caller_hangup"


async def test_agent_calls_pass_the_stream_setting_on(monkeypatch):
    monkeypatch.setattr(settings, "telephony_inbound_agent_enabled", True)
    monkeypatch.setattr(settings, "telephony_agent_stream_reply", True)
    seen = {}
    real = tcall.CallSession

    def capture(**kw):
        seen.update(kw)
        return real(**kw)

    monkeypatch.setattr(tcall, "CallSession", capture)
    monkeypatch.setattr(real, "run", lambda self: asyncio.sleep(0))
    assert tcall.AgentCalls(lambda _cid: None).on_offer({"call_id": "x2"}) is True
    await asyncio.sleep(0)
    assert seen["stream_reply"] is True


# --------------------------------------------------------------------------- voice-server watch


def probes(*results):
    it = iter(results)

    async def probe():
        r = next(it)
        if isinstance(r, BaseException):
            raise r
        if r == "hang":
            await asyncio.sleep(10)
        return r

    return probe


async def test_offers_go_to_the_answering_machine_while_the_voice_server_is_down(monkeypatch):
    monkeypatch.setattr(settings, "telephony_inbound_agent_enabled", True)
    monkeypatch.setattr(tcall, "VOICE_PROBE_TIMEOUT_S", 0.0)  # "hang" times out after 1 s
    started = []
    monkeypatch.setattr(tcall.CallSession, "run", lambda self: asyncio.sleep(0, started.append(1)))
    calls = tcall.AgentCalls(lambda _cid: None, voice_probe=probes(False, OSError("refused"), "hang", True))
    await calls.check_voice()
    assert not calls.voice_down  # one failure is not an outage
    await calls.check_voice()
    assert calls.voice_down
    assert calls.on_offer({"call_id": "v1"}) is False and calls.sessions == {}
    await calls.check_voice()  # still down, a hanging probe counts as a failure
    assert calls.voice_down
    await calls.check_voice()
    assert not calls.voice_down
    assert calls.on_offer({"call_id": "v2"}) is True


async def test_voice_watch_runs_until_shutdown(monkeypatch):
    seen = []

    async def probe():
        seen.append(1)
        return True

    monkeypatch.setattr(tcall, "VOICE_PROBE_S", 0.01)
    calls = tcall.AgentCalls(lambda _cid: None, voice_probe=probe)
    calls.start_voice_watch()
    calls.start_voice_watch()  # idempotent
    await asyncio.sleep(0.05)
    await calls.shutdown()
    n = len(seen)
    assert n >= 2 and calls._voice_watch.done()
    await asyncio.sleep(0.03)
    assert len(seen) == n


@pytest.mark.parametrize(
    ("status", "body", "ok"),
    [
        (200, {"status": "ok", "stt_ready": True}, True),
        (200, {"status": "ok"}, True),
        (200, {"status": "ok", "stt_ready": False}, False),
        (200, {"status": "loading"}, False),
        (503, {"status": "ok"}, False),
    ],
)
async def test_probe_voice_server(status, body, ok, monkeypatch):
    import httpx

    seen = []

    class Client:
        def __init__(self, timeout):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            seen.append(url)
            return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(settings, "voice_server_url", "http://voice:8080/")
    assert await tcall.probe_voice_server() is ok
    assert seen == ["http://voice:8080/health"]


async def test_probe_without_a_voice_server_is_always_up(monkeypatch):
    monkeypatch.setattr(settings, "voice_server_url", None)
    assert await tcall.probe_voice_server() is True


# --------------------------------------------------------------------------- barge-in


class BargeLine:
    """A gateway end where the caller speaks over Renfield's first answer.

    Greeting mark -> turn 1. The second audio message after turn 1 (ack, then the answer) makes the caller
    talk over it; the answer's mark is held until a flush comes (as Asterisk would still be playing it).
    Without a flush the held mark is confirmed after ``release_s``. ``during_greeting`` speaks over the
    greeting instead. Hangs up after ``hang_up_after`` marks."""

    def __init__(self, *, during_greeting=False, release_s=0.4, hang_up_after=4):
        self.during_greeting = during_greeting
        self.release_s = release_s
        self.hang_up_after = hang_up_after
        self.marks: list[str] = []
        self.flushes = 0
        self.close_code = None

    def check(self, connection, request):
        return None

    async def _speak_over(self, ws):
        for f in frames(0.6, loud=True) + frames(0.5, loud=False):
            await ws.send(f)

    async def handler(self, ws):
        await ws.send(json.dumps({"type": "ready", "rate": 16000, "frame_bytes": 640}))
        held: list[str] = []
        audio_after_turn = 0
        turn_sent = False
        barged = False
        release = None

        async def confirm_later(mark):
            await asyncio.sleep(self.release_s)
            if mark in held:
                held.remove(mark)
                await ws.send(json.dumps({"type": "mark_played", "id": mark}))
                await after_mark()

        async def after_mark():
            if len(self.marks) >= self.hang_up_after:
                await ws.close()
            elif not turn_sent:
                await send_turn()
            else:
                for f in frames(0.4, loud=True) + frames(0.5, loud=False):
                    await ws.send(f)

        async def send_turn():
            nonlocal turn_sent
            turn_sent = True
            await asyncio.sleep(0.05)
            await LISTENING.wait()
            for f in frames(0.4, loud=True) + frames(0.3, loud=False):
                await ws.send(f)

        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    if self.during_greeting and not barged:
                        barged = True
                        await self._speak_over(ws)
                    elif turn_sent and not barged:
                        audio_after_turn += 1
                        if audio_after_turn == 2:
                            barged = True
                            await self._speak_over(ws)
                    continue
                ev = json.loads(msg)
                if ev.get("type") == "flush":
                    self.flushes += 1
                    for mark in held:
                        await ws.send(json.dumps({"type": "mark_played", "id": mark}))
                    held.clear()
                    continue
                if ev.get("type") != "mark":
                    continue
                self.marks.append(ev["id"])
                if barged and len(self.marks) == (1 if self.during_greeting else 2):
                    held.append(ev["id"])  # still "playing" while the caller talks
                    release = asyncio.create_task(confirm_later(ev["id"]))
                    continue
                await ws.send(json.dumps({"type": "mark_played", "id": ev["id"]}))
                await after_mark()
        finally:
            if release is not None:
                release.cancel()
            self.close_code = ws.close_code


async def run_barge(line, *, dialogue=None, tts_log=None, **kw):
    async with serve(line.handler, "127.0.0.1", 0, process_request=line.check) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/v1/events"
        heard = []

        async def stt(audio):
            heard.append(audio)
            return "hallo welt"

        async def tts(text):
            if tts_log is not None:
                tts_log.append(text)
            return wav(0.1)

        rec = ListRecorder()
        session = tcall.CallSession(
            offer={"call_id": "1764.7", "did": "+49301", "caller": "+49170"},
            ws_factory=tcall.make_ws_factory(url, "tok", None),
            dialogue=dialogue or tcall.EchoDialogue(),
            synthesize=tts,
            transcribe=stt,
            recorder=rec,
            vad=AmplitudeVad(),
            **kw,
        )
        reason = await asyncio.wait_for(session.run(), 10)
        await asyncio.sleep(0.05)
        return reason, session, heard, rec


def seconds(wav_bytes: bytes) -> float:
    with wave.open(io.BytesIO(wav_bytes)) as w:
        return w.getnframes() / w.getframerate()


async def test_caller_speaking_over_the_answer_stops_it_and_becomes_the_next_turn():
    line = BargeLine()
    reason, session, heard, rec = await run_barge(line, barge_in=True, max_turns=2)
    assert reason == "max_turns"
    assert session.barge_ins == 1 and line.flushes == 1  # the unplayed rest was dropped at the gateway
    assert [t.cut for t in session.timings] == [True, False]
    assert ("renfield", "Sie sagten: hallo welt …") in rec.events  # the transcript shows it was cut
    # what the caller said over the answer is the second turn, from its start (the speech before the
    # barge-in fired comes along)
    assert len(heard) == 2 and seconds(heard[1]) >= 0.5


async def test_without_barge_in_the_answer_plays_to_the_end():
    line = BargeLine()
    _, session, _, rec = await run_barge(line, barge_in=False, max_turns=2)
    assert session.barge_ins == 0 and line.flushes == 0
    assert not any(t.cut for t in session.timings)
    assert ("renfield", "Sie sagten: hallo welt") in rec.events


async def test_the_greeting_is_never_cut_short():
    """The AI notice (EU AI Act Art. 50) is heard in full, even when the caller talks over it."""
    line = BargeLine(during_greeting=True, hang_up_after=1)
    _, session, _, _ = await run_barge(line, barge_in=True)
    assert session.barge_ins == 0 and line.flushes == 0


class FinishingDialogue(tcall.Dialogue):
    def __init__(self):
        self.texts = []

    def greeting(self):
        return tcall.Reply("Hallo, hier ist Renfield, ein KI-Assistent.")

    async def respond(self, text, speak=None):
        self.texts.append(text)
        return tcall.Reply("Danke, auf Wiederhören.", done=True)


async def test_a_cut_goodbye_hears_the_caller_out_before_hanging_up():
    line = BargeLine()
    d = FinishingDialogue()
    reason, session, _, _ = await run_barge(line, dialogue=d, barge_in=True)
    assert reason == "done"
    assert session.barge_ins == 1
    assert d.texts == ["hallo welt", "hallo welt"]  # the words over the goodbye still got an answer


class TwoSentenceDialogue(tcall.Dialogue):
    def greeting(self):
        return tcall.Reply("Hallo, hier ist Renfield, ein KI-Assistent.")

    async def respond(self, text, speak=None):
        await speak("Erster Satz der Antwort.")
        await asyncio.sleep(0.3)
        await speak("Zweiter Satz der Antwort.")
        return tcall.Reply("Erster Satz der Antwort. Zweiter Satz der Antwort.", spoken=True)


async def test_a_streamed_answer_drops_the_sentences_after_the_barge_in():
    line = BargeLine()
    said: list[str] = []
    _, session, _, _ = await run_barge(
        line, dialogue=TwoSentenceDialogue(), tts_log=said, barge_in=True, stream_reply=True, max_turns=2
    )
    assert session.barge_ins == 1 and line.flushes == 1
    assert session.timings[0].cut
    assert said.count("Erster Satz der Antwort.") >= 1
    # the second sentence of the cut answer is never synthesized; later answers may say it again
    first_cut = said.index("Erster Satz der Antwort.")
    assert said[first_cut + 1] != "Zweiter Satz der Antwort."


async def test_barge_in_counts_in_the_summary_log(caplog):
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lines.append, format="{message}")
    try:
        await run_barge(BargeLine(), barge_in=True, max_turns=2)
    finally:
        logger.remove(sink)
    assert any("1 barge-ins" in m for m in lines)
    assert any("cut by the caller" in m for m in lines)
    assert any("spoke over the answer" in m for m in lines)
