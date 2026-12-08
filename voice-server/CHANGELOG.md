# voice-server changelog

Releases via `bin/release-voice-server.sh` — the script refuses to release a
version without a section here. Pushed digests live in `RELEASES.md`.

## [Unreleased]

## [0.3.13] — 2026-11-26

- **`/api/voice/stt` and `/api/voice/stt-opus` take `embed=false`.** With it the
  speaker model never runs: no voiceprint is computed, not merely left out of
  the reply. New response field `embedded` (true only when an embedding was
  computed and returned; also false when the embed failed). A client that must
  not create a voiceprint (a phone caller's voice on the answering machine)
  checks `embedded` and refuses the result otherwise, so an older server that
  ignores the form field is caught. Default unchanged (field absent = embed),
  so satellites and voice turns behave as before. Parsed STRICTLY: true/1/yes/on
  or false/0/no/off; anything else, an EMPTY value included, is a 422 — a plain
  `bool = Form(True)` would read `embed=` as missing and embed after all.
  Only the REST endpoints: `/ws/voice` and the meeting path still embed as
  before (they serve household voices). (renfield #1669)

## [0.3.12] — 2026-11-24

- **Prometheus metrics, dark by default.** `METRICS_ENABLED=true` serves them on
  their own port `METRICS_PORT` (default 9100), never on the API port 8080. The
  external Ingress routes all of 8080, so a `/metrics` route there would leave
  the cluster. The series:
  - STT duration by pass (`partial`/`final`), TTS duration per sentence by
    voice, and speaker-embedding duration, each by outcome (`ok`/`error`/`cancelled`).
  - Open `/ws/voice` sessions and capacity rejects.
  - A ready gauge per component (`stt`, `speaker`; `meeting` only with
    `MEETING_ENABLED`).

  Labels are content-free, and every bounded combination is primed at 0. A
  failure inside the metric code never reaches a voice turn. The
  `prometheus-client` dependency was already listed but unused until now.
  (renfield #1642)

## [0.3.11] — 2026-11-22

- **`final_transcript` says why the utterance ended.** New field `end_reason`:
  `server_vad` (the server-VAD backstop), `max_utterance` (the
  `MAX_UTTERANCE_SECONDS` cap) or `client_flush` (the client's `stt_flush`; the
  client knows whether that was its silence VAD or a manual stop). Content-free;
  a client that ignores the field is unaffected. (renfield #1613)

## [0.3.10] — 2026-11-22

- **`?code=` is redacted in log lines, as in the backend.** The voice-server's
  copy of the secret query names lacked the OAuth `code` the backend added in
  #1594, and `test_same_secret_names_as_backend` failed.
- **The `/ws/voice` utterance cap is a far, configurable bound.** It was a
  hardcoded 60 s (`MAX_UTTERANCE_S`) and cut long browser dictation
  mid-sentence. Now `MAX_UTTERANCE_SECONDS`, default 600 s: a guard against a
  forgotten open microphone, not a dictation limit. At the cap the server still
  finalizes, closes with reason `max_utterance_seconds (<N>s)`, and logs a
  content-free `reason=max_utterance` line. (renfield #1613)
- **Partials transcribe a trailing 30 s window** (`PARTIAL_WINDOW_S`), not the
  whole buffer: the work no longer grows with the utterance, and the server-VAD
  backstop keeps getting confident partials on long dictation. The text before
  the window stays as a fixed prefix, so the client's preview keeps growing;
  the final transcription still covers everything. Right after a commit the
  short new window cannot read as silence: the commit refreshes the speech
  evidence, and the server-VAD's silence verdict waits until the window holds
  `PARTIAL_MIN_WINDOW_S` (3 s). (renfield #1613)

## [0.3.9] — 2026-11-01

- **The image holds the cu128 torch.** In 0.3.8, installing `pyannote.audio`
  let pip replace torch 2.7.1+cu128 with a PyPI torch 2.15 (CUDA-13 libraries)
  for a transitive; torchaudio 2.11 lacks `AudioMetaData`, so pyannote failed
  at import and the server crash-looped at startup. A constraints file
  (`PIP_CONSTRAINT`) now pins torch/torchaudio for every later pip step, a
  failed pyannote bake fails the build, and the release smoke asserts the
  `+cu128` build and imports pyannote.
- Carries the 0.3.8 change below. **0.3.8 is broken and was never live** (rolled
  back to 0.3.7 within minutes); do not pin it.

## [0.3.8] — 2026-11-01 (broken, see 0.3.9)

- **No voice token in the log.** uvicorn logged `/ws/voice?token=<JWT>` in its
  access line and in its `WebSocket … [accepted]` line (`uvicorn.error`, on even
  with `--no-access-log`). `voice_server/log_safety.py` now redacts every
  credential query parameter on both loggers, installed at import of
  `voice_server.main` (image CMD and anonymous listener alike); names are
  percent-decoded first (`?%74oken=` authenticates too). It is a copy of the
  backend's `utils/log_safety` (the image has no backend package), pinned to it
  by `tests/test_log_url_redaction.py`. (renfield #1441 follow-up)

## [0.3.7] — 2026-07-22

- **Per-meeting ASR language.** `/transcribe-meeting` gains an optional `language`
  Form param, threaded `transcribe → _process_window → _transcribe_words_sync`.
  Pure `resolve_meeting_language()`: unset → `whisper_language_default` (backward-
  compat), `"auto"`/`"detect"` → whisper autodetect, else the forced code. The
  meeting path had hardcoded German, so English meetings were transcribed as
  hallucinated German — this fixes it for the mixed EN/DE customer base. No dep
  change (pure-Python layer). (renfield #1018)

## [0.3.6] — 2026-07-20

- **THE meeting-OOM root fix: cap the ECAPA embedding input.** Traced the 14 GB
  balloon by elimination — whisper peaks ~1 GB and frees on `del`; pyannote held
  only 86 MB (per the OOM's own "86 MiB by PyTorch, 15.27 GiB non-PyTorch"). The
  hog is **ECAPA on onnxruntime-CUDA**: a meeting concatenates a speaker's WHOLE
  audio and feeds it to ECAPA, whose TDNN activations grow with length — a 15-min
  clip needs **>3 GB in a single conv `Pad` node** (measured), retained by
  onnxruntime's arena. Speaker embeddings gain nothing past ~30 s, so
  `speaker_service` now caps the clip to a centered `speaker_embed_max_seconds`
  (30 s) window — defense-in-depth in the shared service (live STT already sends
  short clips). New pure `cap_clip` helper (fixture-tested). This, not v0.3.5's
  chunking, is what stops the OOM; chunking stays as multi-hour hygiene for
  pyannote/whisper.

## [0.3.5] — 2026-07-20

- **Chunked meeting transcription (bounded GPU peak, multi-hour).** A recording
  longer than `meeting_chunk_seconds` (default 480 s) is diarized + ASR'd in
  bounded time-windows, so peak VRAM is ∝ the window, not the whole recording —
  the real fix for the CUDA-OOM: an 8-min window peaks ~3–4 GB, so a multi-hour
  meeting fits a shared GPU AND CTranslate2 never retains a 14 GB workspace that
  starves the next meeting / live STT (v0.3.4's `empty_cache` only freed the torch
  side; the whisper peak still ballooned with recording length). Each window is
  diarized independently, so chunk-local speakers are stitched into GLOBAL
  speakers by ECAPA cosine ≥ `meeting_speaker_match_threshold` (0.55) via a
  running-centroid `SpeakerRegistry`. Short recordings stay a single pass
  (pyannote labels used directly — byte-identical to before). New pure,
  fixture-tested cores: `SpeakerRegistry`, `_chunk_bounds`,
  `_merge_adjacent_same_speaker`. New config: `meeting_chunk_seconds`,
  `meeting_speaker_match_threshold`.

## [0.3.4] — 2026-07-20

- **Meeting transcription: free the CUDA cache between diarization and ASR.**
  `MeetingDiarizationService.transcribe` ran pyannote (torch) then faster-whisper
  (CTranslate2, a SEPARATE CUDA pool). On a busy shared GPU, pyannote's torch
  caching-allocator memory left no room for whisper's `encode`, OOM-ing a ~32-min
  recording (`CUDA failed with error out of memory`) even though the diarization
  tensors were already dead. Added `torch.cuda.empty_cache()` after diarization
  (before whisper) and after each job, so the cache doesn't starve whisper or the
  other services sharing the GPU. Best-effort / CUDA-only. Pairs with
  `PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True` on the deployment.

## [0.3.3] — 2026-07-19

- **One-shot decode reads a seekable file, not a stdin pipe.** `/api/voice/stt`
  and `/transcribe-meeting` streamed the whole upload into RAM and fed it to
  `ffmpeg -i pipe:0`. A pipe is not seekable, so a normal phone/Mac **m4a**
  (AAC in MP4 with the `moov` index atom at the END of the file, past ffmpeg's
  ~5 MB probe window) decoded to zero PCM — `offset 0x2c: partial file /
  Invalid data` — and failed every meeting uploaded from an iPhone/Mac. The
  one-shot decoder now streams the upload to a seekable temp file in fixed-size
  chunks and runs `ffmpeg -i <file>`; MP4/m4a decode correctly and a multi-hour
  meeting no longer sits whole in RAM on the media layer. Every other container
  (wav/webm/opus/mp3/flac) is unaffected — they decode from a file just as well.
  New `decode_upload_to_pcm` (preferred, chunked-stream entry); `decode_audio_to_pcm`
  kept for byte-callers, now also file-backed. `VOICE_ONESHOT_SPOOL_DIR` steers
  the temp file onto a disk-backed volume (keep multi-hour spools off a tmpfs).
  Regression test synthesizes a >6 MB moov-at-end m4a. Streaming WS path
  (`audio_decoder.py`) is unchanged (live chunks are inherently non-seekable).

## [0.3.2] — 2026-07-19

- **`anon_default_client`** (household migration T31): on the anon listener
  only, a request with no `X-Voice-Client` defaults to the configured client
  id (must be an `anonymous: true` row). Lets a caller that predates the
  X-Voice-Client header (the renfield household backend) use the shared
  instance via the NetworkPolicy-fenced anon port without a rebuild. Empty =
  off; never applies on the primary port.

## [0.3.1] — 2026-07-18

- **X-Verify-Secret header** (extraction plan T11): registry rows gain an
  optional `verify_secret`, and `callback` mode an optional
  `AUTH_CALLBACK_SECRET`; when set, voice-server sends the secret as the
  `X-Verify-Secret` header on the verify POST. The client backend gates its
  (unauthenticated-by-design, now cross-cluster-reachable) verify endpoint on
  it — closes the token oracle without depending on source-IP allowlisting
  (prod Traefik is externalTrafficPolicy: Cluster, so an IP allowlist would
  match SNAT'd node IPs). Opt-in; unset = no header (backward compatible).

## [0.3.0] — 2026-07-18

- **AUTH_MODE=registry**: one shared instance authenticates N client products.
  `AUTH_CLIENTS` maps client-id → `{verify_url}` XOR `{anonymous: true}`;
  REST callers send `X-Voice-Client`, WS `?client=`. Verify contract pinned to
  `{user_id}`; payloads namespaced by `client_id`. Anonymous rows are honored
  only via the dedicated `ANON_PORT` listener (NetworkPolicy-fenced by the
  deployment). Fail-closed on empty registry. `local`/`callback` unchanged.
  (#987)
- **Fix**: latent NameError in `/ws/voice` — the M4 session-cap referenced
  `settings` without importing it, so every authenticated WebSocket connect
  crashed (live-confirmed HTTP 500 on the v0.2.0 handshake). (#987)
- **Fix**: the anon listener no longer captures process SIGTERM/SIGINT
  (uvicorn ≥0.30 registers handlers unconditionally in `serve()`; a second
  in-process Server stole the primary's handlers and broke graceful
  shutdown), and a bind failure on `ANON_PORT` now aborts startup loudly
  instead of dying as an unretrieved task exception. (#987 review)
- **Fix**: transport-failure auth errors no longer leak the internal verify
  URL to callers via 401 detail / WS close reason. (#987 review)

## [0.2.0] — 2026-05 (retroactive)

- Meeting diarization (`/transcribe-meeting`, pyannote 3.1 + word timestamps,
  `MEETING_ENABLED`), Opus satellite path (`/api/voice/stt-opus`), session cap
  (`MAX_CONCURRENT_SESSIONS`), opus decode-amplification guard, fail-closed
  placeholder-key check. Shipped with `__version__` still reading 0.1.0 —
  the drift this changelog + release script exist to prevent.

## [0.1.5] — 2026-05 (retroactive)

- Baseline STT/TTS/speaker image as deployed for Reva on gpu-server.local
  (`AUTH_MODE=callback`).
