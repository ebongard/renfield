# Renfield answers the phone: taking a message by voice (telephony Phase 5)

**Status (2026-12-08): Renfield side BUILT** (§9 steps 2–4: `services/telephony_call.py`, `telephony_dialogue.py`,
`telephony_calls_store.py`, migration `pc20261203_telephony_calls`; plus early STT, streamed reply and barge-in from #1696,
which §10 had still excluded). Flag `TELEPHONY_INBOUND_AGENT_ENABLED` (default `false`) is on in the household
(`k8s/configmap.yaml`, mode `message`). The gateway side (step 1) lives in the private repo and is not verified here.

Status (original): DRAFT 2026-12-03, reviewed once (findings worked in), not built. Issue #1696. Follows the telephony gateway (#1650),
the voicemail transcript (`voicemail-transcript.md`, #1669), Renfield calls out (#1683) and the caller lookup
(`caller-lookup.md`, #1240). The gateway side lives in the private `telefonie` repo (`docs/plan.md` Phase 5).
This design replaces two earlier points of that plan: audio does NOT ride on the events connection, and there is
NO `telephony_guest` role in `agent_roles.yaml` (see invariants 2 and 8).

## 1. Today

- One line per instance answers with an echo test ("Renfield-Direkt"); the main lines ring 25 s and then go to
  the answering machine in Asterisk (Phase 2b); one line receives faxes. Several calls on several lines can run
  at the same time; Asterisk and the gateway already handle that.
- Renfield dials OUT to the gateway (`/v1/events`, one WebSocket per instance, Bearer token, pinned CA). It carries
  JSON only. Events are numbered, buffered for 15 minutes and replayed after a reconnect. Renfield handles them one
  at a time (`telephony_client._consume` → `_handle` → `_deliver`). The gateway is a plain `websockets` server with a
  path dispatch (`_authenticate`, `_handle`), not FastAPI. Commands today: `place_call` only.
- Renfield can transcribe a WAV (`voice_server_client`, `/api/voice/stt` with `embed=false`; voicemail checks the
  reply really has no embedding) and synthesize speech (Piper via voice-server). `telephony_outbound.phone_wav`
  is NOT reusable as is: it outputs 8 kHz only, adds a 1 s lead-in and repeats clips under 25 s.
- Asterisk 22.12 has `chan_websocket` (WebSocket media channel) and AudioSocket loaded.

## 2. Decisions taken (user, 2026-12-03)

| Question | Decision |
|---|---|
| What may Renfield do for a caller? | **Take a message only.** AI notice, ask for name, reason and callback number, ask follow-ups, then a call note. No calendar, no documents, no house, no availability. |
| Which lines? | **Several lines, calls in parallel.** The design handles any number of agent lines and simultaneous calls on both instances. The first rollout switches on Renfield-Direkt only; every further line is a dialplan and configuration change, not new code. |
| Transcript | **Kept 30 days** with the note, then deleted, like voicemail recordings. No audio, no voiceprint. |
| Barge-in | **Later.** First version speaks short sentences, then listens. Built 2026-12-04 (`TELEPHONY_AGENT_BARGE_IN`, section 8). |

## 3. Invariants

1. **The DMZ never connects into the LAN.** Renfield opens one audio connection per call to the gateway. No new
   port in the LAN, no firewall change. Asterisk's media WebSocket stays on 127.0.0.1 in the LXC.
2. **A caller never gets household rights.** Caller ID can be faked. A call has no `user_id`, no permissions, no
   tools. The dialogue model sees only this call; it is not the agent, not the router, not a role in
   `agent_roles.yaml` (a role there could be reached from the chat).
3. **What the caller says is untrusted third-party text.** It goes into ONE model call per turn with a fixed system
   prompt and no tools. It never reaches memory extraction, the knowledge graph, RAG, the chat history or the
   embedding model (see §5 notification). The dialogue prompt contains no household facts and no caller-lookup
   names, because a caller could talk them back out.
   The chat agent can read the call list (`internal.list_calls`), but only its metadata: numbers, times,
   durations, outcome. Note, transcript and the name a caller gave stay on the calls page and in the
   notification; they are never part of a tool result.
4. **No voiceprint, not even computed.** STT runs with `embed=false`, and the session rejects a reply that carries
   an embedding, like the voicemail transcript.
5. **The caller is told first.** The greeting names Renfield as an AI assistant and says that the call is put into
   text for the recipients (EU AI Act Art. 50; third-party personal data). A line of a company sets its own
   greeting (`TELEPHONY_AGENT_GREETING`) and whom Renfield answers for (`TELEPHONY_AGENT_ANSWERS_FOR`, in the
   prompt); a custom greeting without "KI"/"künstliche Intelligenz" is ignored and the built-in one is used.
6. **The answering machine is the fallback, never silence.** Flag off, Renfield not connected, capacity full,
   Renfield declines, the audio drops mid-call, the backend restarts, or the gateway crashes: the caller ends on
   the recording path or, at worst, a hang-up after a fixed maximum.
7. **Dark by default.** `TELEPHONY_INBOUND_AGENT_ENABLED=false` (Renfield), an empty `agent_lines` list (gateway)
   and a dialplan global that keeps today's path leave behaviour unchanged.
8. **Media never rides on the events connection.** Events are buffered and replayed; audio must not be. Each call
   has its own connection, and agent offers are never buffered.

## 4. Parallel calls

- Every call is its own unit end to end: its own Asterisk channels, its own gateway relay task, its own audio
  WebSocket, its own Renfield session task with its own VAD state and dialogue state.
- Limits, all configurable: `max_agent_calls` in the gateway (whole LXC) and
  `TELEPHONY_AGENT_MAX_CALLS` per Renfield instance (default 4). Over either limit, the call goes to the fallback.
- Shared parts that calls compete for: STT and Piper on voice-server (GPU), the chat model, the VAD model in
  the backend. The Silero ONNX session (the one faster-whisper ships) is loaded once and shared; each call keeps its
  own recurrent state. Measured in the backend pod: 0.13 ms per 32 ms chunk, about 0.4 % of one core per call, so it
  runs inline (a thread hop per frame would cost more than the inference).
- The default of 4 is a guess until measured. Step 2 measures latency with 1, 2, 4 and 8 simulated calls at once and
  sets the default from that (§9).
- Per-caller limit: at most 3 agent calls per caller ID per hour (anonymous callers counted together), then the
  fallback. The gateway enforces it, because it sees all calls.

## 5. Flow

```
Caller → agent line (DID in agent_lines)
  Asterisk:  Gosub(agent-answer, s, 1(<ring>, <nr>, <instance>))
             ring <ring> s (0 for Renfield-Direkt), Set(TIMEOUT(absolute)=<max>), Stasis(<app>, agent)
  Gateway:   capacity + per-caller limit + instance connected?  no → continue to fallback
             yes → event agent_offer {call_id, did, caller, ts} to the owning instance (NOT buffered, NOT replayed)
  Renfield:  flag on, offer younger than 2 s, below its own limit?
             yes → opens wss://gateway/v1/calls/<call_id>/audio      (opening = accepting)
             no  → does nothing; the gateway falls back after 3 s
  Gateway:   socket from the owning instance for a call still waiting → Answer, ExternalMedia
             (transport websocket, slin16, Asterisk side on 127.0.0.1), bridge, relay frames both ways
             no socket within 3 s, or any error before audio is up → continue to fallback
  Renfield:  greeting → listen (Silero VAD) → STT (embed=false) → dialogue step → Piper → 16 kHz frames + mark
             → wait for "mark played" → listen again …
             end: model says done, caller hangs up, no input twice, 8 turns or 3 min
             → goodbye → close code 1000 (gateway hangs up)
             on error or shutdown → close code 4001 (gateway continues to fallback)
  Renfield:  call row written at start, each turn appended; at the end → note → notification
```

**Dialplan (gateway repo).** A new subroutine `[agent-answer]` serves every agent line. When the gateway sends the
channel back (`continue`), or when `Stasis()` returns at once because the app is not connected, the subroutine falls
through to `[vm-record]`: the greeting and recording half of today's `[vm-answer]`, without the 25 s ring. `[vm-answer]`
becomes "ring, then `[vm-record]`", so both paths share one recording, file name and `voicemail` event. Before
the recording, `TIMEOUT(absolute)` is reset, so a long message is not cut. A dialplan global per line
(`AGENT_<nr>=0/1`) chooses between the agent path and today's path; Renfield-Direkt keeps the echo test while it is 0.
Each fallback line needs a greeting file; Renfield-Direkt gets its own.

**Media (gateway repo).** ExternalMedia with `transport=websocket` (chan_websocket) instead of RTP: Asterisk sends
and takes 20 ms slin16 frames on a local WebSocket, paces what it plays itself (media buffering), and reports
marks (`MARK_MEDIA` → `MEDIA_MARK_PROCESSED`). The gateway only relays: binary frames 1:1, and a small JSON control
set (`mark`, `mark_played`, `flush`) as text frames. No jitter buffer or clock in the gateway or the backend.
Checked against the 22.12 source and live on 2026-12-03 (gateway self-test: setup 34 ms, mark after 1016 ms for 1 s
of audio, fallback into the recording after an unanswered offer). If something is missing
there, AudioSocket over TCP is the fallback choice, with the pacing then done in the gateway relay.
The trunk may deliver G.711 (8 kHz) audio inside slin16; Whisper handles that.

**Why not voice-server `/ws/voice`.** It returns a speaker embedding and expects one `session_start` per utterance
from a client that does VAD on the device. The phone path needs server-side VAD and must not compute embeddings.

## 6. Components

**Gateway (`telefonie`)**
- `[agent-answer]`, `[vm-record]`, `[vm-answer]` refactor, per-line globals, greetings.
- Config `agent_lines` (DIDs offered to the instance that owns them), `max_agent_calls`, per-caller limit,
  offer timeout 3 s.
- Event `agent_offer`, sent only live (outside the replay buffer). Event `call_ended` as today.
- Route `/v1/calls/<call_id>/audio` in the path dispatch: token of the instance that owns the DID, only for a call
  in state "offered", only once (a second socket or a late one is refused). Close codes: 1000 = hang up,
  4001 = fallback. A socket that drops after answer = fallback with a short fixed apology.
- On gateway restart, calls in Stasis are left to `TIMEOUT(absolute)`.

**Renfield (`renfield`)**
- `telephony_client.py`: `agent_offer` is handled before any notification and starts the session as its own task
  (`asyncio.create_task`, tracked, cancelled on shutdown), so a call never holds up the event stream. Agent offers
  do not create the normal "incoming call" notification; the call note replaces it.
- `services/telephony_call.py`: one session per call. Audio socket client; Silero VAD; turn buffer → WAV → STT
  (`embed=false`, reply checked); dialogue step; Piper → resample to 16 kHz (the `_resample` helper moves out of
  `telephony_outbound` into a shared function that takes the target rate) → 20 ms frames + mark.
  Turn taking: the caller's audio is ignored until the mark is played plus 200 ms (line echo). Turn end after
  700 ms silence; 1500 ms while the last question asked for a number; a turn is cut at 30 s. No input for 6 s:
  ask again once, then goodbye.
- On SIGTERM (deploy, the backend uses `Recreate`), every session closes with 4001, so callers land on the
  recording instead of a dead line.
- Dialogue step: one call to the configured chat model with `prompts/telephony.yaml` (de/en), thinking off, a short
  prompt, a timeout per step (STT 3 s, model 4 s, Piper 2 s). The answer is JSON
  `{"say": "...", "done": false, "expect": "text|number", "note": {"name", "callback", "reason"}}`. The model
  returns the whole note each turn; the session keeps the last non-empty value per field. A timeout or broken
  answer switches the rest of the call to a scripted mode (fixed questions: name, reason, number), which is also
  the latency fallback. The greeting offers the caller ID as callback number ("unter dieser Nummer?"). The prompt
  knows that people who call this line back after a "Renfield ruft an" call reach the agent.
- Cleaning the note: name and reason capped (80/300 characters), control and format characters removed (as
  `caller_lookup._clean`), no URLs or markup; callback digits and `+` only. The real caller ID is always shown next
  to the callback number.
- Table `telephony_calls` (migration): id, instance line label, caller number, start, end, end reason, note
  (JSON), transcript (JSON turns), `expires_at` = +30 days. The row is written at the start and each turn is
  appended, so a crash still leaves a note marked "abgebrochen". Cleanup in the scheduled-task engine.
- Notification, like voicemail: created with a fixed title and the number only (`privacy="confidential"`),
  name and reason written into the row afterwards, as `voicemail_transcript.apply_transcript` does, so no caller
  text reaches the embedding model or the dedup. Recipients: every active user of the instance.
  The caller lookup (#1240) adds a name hint, outside the dialogue prompt.
- Notifications expire after 24 h, so the transcript gets its own page: `GET /api/telephony/calls/<id>` and
  a list, for active users of the instance, with delete. A fallback recording follows the existing voicemail
  rules.

## 7. Observability (no content, no numbers, no names in logs)

Per call, with a hashed call id: offered / accepted / fallback and why, time to answer, per turn the time for
VAD end, STT, model, Piper and first frame played, JSON failures, scripted-mode switch, end reason. Gauges:
calls running per instance and in the gateway. Gateway: frames relayed, socket drops.

## 8. Latency (target: under 1.5 s from the end of speech to Renfield's first sound, with 1 call)

Turn end 0.7 s + STT 0.3-0.5 s + model 0.4-0.8 s (thinking off, short prompt) + Piper 0.2 s. The chat model is
shared with the chat and Reva; with several calls and chat load at once, latency rises. Step 2 measures it per
step with 1, 2, 4 and 8 parallel calls. If it misses the target: a short sound ("Mhm") right after the turn ends,
streaming the first sentence, or the scripted mode for the questions that need no model.

**Measured 2026-12-04.** STT is the bottleneck, not the model: the chat model's server batches (1 call 0.24 s,
4 at once 0.55 s each), while the voice-server transcribes strictly one at a time (global lock; ~0.21 s GPU per
turn, because Whisper always encodes a 30 s window). Ruled out by measurement: `num_workers` (GPU saturated,
4 at once still ~0.85 s), large-v3-turbo (not faster), connection reuse (−10 ms). Batching 4 clips in one
encoder/generate pass: 0.60 s instead of 0.83 s — a voice-server rework, kept in reserve. Built instead:
"Okay." right after the turn (#1705) and **early STT** (`TELEPHONY_AGENT_EARLY_STT`): the turn goes to STT
`EARLY_STT_LEAD_S` (0.45 s) before the end-of-turn silence, at most one in flight per call; if the caller speaks
again the text is dropped. Next candidate: a streaming recogniser (Voxtral Mini 4B Realtime, German, Apache 2.0)
— trial pending on a free GPU.

**Frame gaps (2026-12-04).** The line sends no frames while the caller is silent; the first live run showed
every turn ending by the frame timeout (end-of-turn silence + 1 s), so each turn lost ~1 s and early STT never
fired (it counted silence only from frames). Since then wall-clock time without frames counts as silence
(`GAP_POLL_S`); the turn log names the end (`silence` | `gap` | `max`) and the early starts.

**What the caller waits for (2026-12-04).** `first audio` counts from the declared end of the turn, i.e. after
the end-of-turn silence. The turn log now also names `answer … ms after speech` (last voiced chunk -> first
answer frame), which is what the caller experiences; the "Okay." comes at the end of the turn, before it.

**Streamed answer (2026-12-04, `TELEPHONY_AGENT_STREAM_REPLY`).** The model writes `{"say": …, "done", "expect",
"note"}` with "say" first; the call used to wait for the whole object (the note fields cost ~0.3–0.6 s of tokens)
and then synthesize the whole answer. Now `SayExtractor` reads the "say" string out of the stream and hands out
each finished sentence (at least 12 characters, so "Ja." does not go alone); each is cleaned like the whole
answer (`_clean_say`: markup, digits one by one) and capped at `MAX_SAY_CHARS` in total. The call synthesizes
and sends piece by piece and sets ONE playback mark at the end. `MODEL_TIMEOUT_S` covers the whole stream. If the
JSON breaks or times out after a sentence was spoken, the scripted question is spoken after it and the
transcript and history hold exactly what was said; if nothing was spoken yet, the scripted reply goes back
unspoken as before. Scripted mode never streams. Household on, xidra off.

**Voice-server down (2026-12-04).** A hung voice-server made every call a mute line, and nobody noticed for
hours. Now `AgentCalls` probes `VOICE_SERVER_URL/health` every 10 s (`stt_ready` must not be false); after two
failures in a row it declines offers, so the gateway sends the caller to the answering machine, until one probe
succeeds. Transitions are logged once each. The alert to the admin comes from the existing HTTP watchdog
(`WATCHDOG_TARGETS` has the voice-server) and its failure-streak alerting; the voice-server's own liveness
probe restarts a hung pod after ~30 s (manifest in the private cluster repo).

**Speaking over a prompt (2026-12-04).** Caller audio is only queued while Renfield listens. A test caller that
started during a no-input prompt lost its first word. The last `CARRY_S` (0.6 s) of audio received while Renfield
speaks is kept, time-stamped (the line sends nothing in pauses, so a frame count is no age limit), and put in front
of the turn when the caller is speaking within `CARRY_S` of listening again; otherwise it is dropped. No-input
and closing prompts are now in the transcript and the log (they were missing).

**Barge-in (2026-12-04, `TELEPHONY_AGENT_BARGE_IN`).** While an answer or a no-input prompt plays, the reader feeds
the caller's frames to a second VAD (own state, same model). `BARGE_CHUNKS` (10, ~320 ms) chunks in a row at
`BARGE_PROB` 0.7 or more count: stricter than a turn start, so line echo of Renfield's own voice does not cut it
off. Then the session sends `{"type": "flush"}` (the gateway drops the unplayed audio and confirms the held mark),
drops the pieces a streamed answer still produces (the model still finishes: its note counts), and the frames from
then on, starting with the last `CARRY_S`, are the next turn. Armed only once the first audio of the answer was
sent and disarmed by its `mark_played` (the gateway sends that and the caller's next words back to back: without
this a fully played answer counted as cut). Never during the greeting (AI notice, Art. 50) or a last-turn goodbye.
A model answer with `done` that the caller cut short does not hang up: the caller is heard once more. The
transcript marks a cut answer with " …"; the turn log says "cut by the caller", the summary counts barge-ins.

**Streaming STT trial, Voxtral Mini 4B Realtime (2026-12-04, measurement only, not built).** vLLM 0.34 on an
RTX 4060 Ti 16 GB (bf16; the V100 has no bf16). Test-caller sentences streamed in real time in 20 ms frames,
plus 0.7 s of silence frames as the end of turn, once at 16 kHz and once in the phone band (3.4 kHz low-pass,
8 kHz):
- **Accuracy:** name and reason were correct. The phone number in the phone band was wrong ("nun einSiebenund…"
  at 480 ms delay, gibberish at 960 ms). Whisper medium got the same clip right 3/3. Calls arrive in the phone band.
- **Latency:** the delta stream is incomplete at the end of the turn (44–90 % of the final text). The final text
  arrives ~0.7 s after the commit at 480 ms (~0.93 s at 960 ms); 4 streams 1.25 s (1.7 s), 8 streams 1.33 s.
  Whisper with early STT: 0–0.57 s with 4 calls.
- **Memory:** 8.4 GB of weights. A 16 GB card holds one 4096-token stream (~5 min of audio); the voice-server
  GPU could not host it next to Whisper/Piper.
- **Integration:** the line sends no frames in pauses, so Renfield would have to fill them with silence frames
  (the model only advances with audio).

Verdict: not better than Whisper + early STT for German phone audio; not pursued. Worth a retest only with a
model trained on narrowband German, or if Whisper's queue becomes the limit at more than 4 calls.

## 9. Build order (each step its own PR, dark)

1. **Gateway media spike + audio bridge (telefonie).** Check chan_websocket on 22.12 (frames, buffering, marks).
   `agent-answer`/`vm-record` dialplan behind the global, `agent_offer`, audio route, ownership, limits, fallback.
   A test client that accepts and echoes audio replaces today's echo test when the global is on. Tests without
   Asterisk: wrong token, late or second socket, capacity, per-caller limit, drop → fallback, parallel calls.
2. **Renfield session, echo dialogue:** offer handling in its own task, VAD → STT → "Sie sagten: …" → Piper, marks,
   SIGTERM fallback. A load harness plays recorded turns into N parallel fake calls against the gateway test
   client and measures every step. Sets `TELEPHONY_AGENT_MAX_CALLS`.
3. **Call storage and notification:** migration, `telephony_calls`, cleanup, notification without embedding,
   transcript page with delete. Tests: flag off is unchanged, no caller text reaches `_get_embedding`,
   cleanup deletes after 30 days, a crash leaves an "abgebrochen" note.
4. **Message dialogue:** prompt, JSON, note merging and cleaning, scripted mode, AI notice, no-input and number
   handling. Tests: no user id, no tools, transcript never reaches memory/KG/chat, injection attempts end up as
   plain text in the note.
5. **Live on Renfield-Direkt**, measured with real calls, also two at once. Then decide per further line (main
   lines with "ring, then agent", the second instance) and about barge-in.

## 10. Not in this phase

Barge-in, transferring a call to a person, availability or FAQ answers, DTMF menus, recording audio.

## 11. Done when

A call to Renfield-Direkt is answered with the AI notice, the caller can leave name, reason and number in a short
conversation, and within a few seconds after hanging up every member gets the note with a link to the transcript.
Two calls at the same time both work. With the flag off, Renfield unreachable, capacity full, or a deploy during
the call, the caller lands on the answering machine.
