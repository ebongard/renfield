"""Is the model server still working on OUR extraction call? -- a progress
stop, not a time limit.

A window call has no wall-clock bound of its own: a long queue behind other
work and a long prompt processing are normal on a shared server and must never
count. What must stop is a call the server is no longer working on (measured:
one window failed after 1582 s and the same page answered in 19 s on the next
run). So while the call is open, the caller asks the server itself, every
:data:`POLL_INTERVAL_S`, for its progress on our request:

- ``/slots`` (llama-server): our slot is found by the request's ``seed`` -- a
  random number unique to the call, sent with it and echoed in the slot's
  ``params``. Exactly one match is required; none or several = not identified.
  - idle while our stream is still open → no progress;
  - processing → progress when ANY of its counters moved since the last poll:
    ``n_decoded`` (summed over the ``next_token`` entries -- a list on the real
    server, a dict accepted too), ``n_prompt_tokens`` (grows while decoding as
    well), ``n_prompt_tokens_processed`` (constant while decoding: a prompt-cache
    hit), or the chunks our stream received. Measured shape (llama-server,
    2026-12): keys ``id, id_task, is_processing, n_ctx, n_prompt_tokens,
    n_prompt_tokens_cache, n_prompt_tokens_processed, next_token, params,
    speculative``; ``next_token`` = ``[{has_next_token, has_new_line, n_remain,
    n_decoded}]``; no ``n_past``;
  - prompt processing (nothing decoded, no chunk) on a server that shows no
    prompt counter cannot be judged and NEVER counts as no progress.
  - not found while every slot is busy or requests are deferred, before our
    request ever showed (no slot match, no chunk) → queued: progress (a queue
    never counts).
  - identified earlier and now in no slot: no progress -- unless our stream
    received new chunks since the last poll (the answer is still arriving,
    whoever produces it); a vanished request on a busy server must not wait
    forever.
- Whenever our slot is NOT in view (never identified, ``/metrics`` alone, the
  Ollama fail-over streaming while the primary's ``/slots`` answers), chunks
  that grew since the last poll are progress -- a growing answer is never
  stopped.
- ``/metrics`` alone (no ``/slots``): no request processing and none deferred
  while ours is open, and no new chunk → no progress; any processing or queue →
  progress.
- Neither answers, or our slot cannot be identified (also: chunks arrived but
  stand still, slot never seen): UNKNOWN -- the caller keeps today's behaviour
  (the 600 s silence of the HTTP read timeout it replaces,
  :data:`LEGACY_SILENCE_S`) and counts it.

The verdict is NO PROGRESS only after :data:`NO_PROGRESS_POLLS` consecutive
polls without progress, so a single slow answer of the server never decides.
These two numbers set how a standstill is MEASURED (a minute of the server
itself reporting no progress), not how much content a call may have: a call
that progresses runs as long as it needs.

Pure: the caller hands in the fetched ``/slots`` list and ``/metrics`` text.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

POLL_INTERVAL_S = 10.0
NO_PROGRESS_POLLS = 6
# Today's bound when progress cannot be told: the openai SDK's read timeout
# (600 s without a byte), which this watch replaces for the extraction call.
LEGACY_SILENCE_S = 600.0

# Verdict states (also the content-free reasons in the run counters).
STATE_PROGRESS = "progress"
STATE_QUEUED = "queued"
STATE_STALE = "stale"
STATE_UNKNOWN = "unknown"

REASON_NO_PROGRESS_SERVER = "no_progress_server"
REASON_SILENCE_UNKNOWN = "silence_progress_unknown"

# The slot's own progress counters besides n_decoded (n_past: older builds).
_PROMPT_COUNTERS = ("n_prompt_tokens", "n_prompt_tokens_processed", "n_past")


def parse_metrics(text: Any) -> dict[str, float]:
    """``llamacpp:*`` samples of a Prometheus text exposition; {} on anything else."""
    out: dict[str, float] = {}
    if not isinstance(text, str):
        return out
    for line in text.splitlines():
        if not line.startswith("llamacpp:"):
            continue
        name, _, value = line.partition(" ")
        name = name.split("{", 1)[0]
        try:
            out[name] = float(value.split()[0])
        except (ValueError, IndexError):
            continue
    return out


def slot_seed(slot: Any) -> Any:
    if not isinstance(slot, dict):
        return None
    params = slot.get("params")
    if isinstance(params, dict) and "seed" in params:
        return params.get("seed")
    return slot.get("seed")


def _processing(slot: dict) -> bool:
    return slot.get("is_processing") is True or slot.get("state") in (1, "processing")


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _decoded(slot: dict) -> float:
    """``n_decoded`` summed over the ``next_token`` entries (a list on the real
    server, one entry per sequence; a single dict accepted too)."""
    nxt = slot.get("next_token")
    entries = nxt if isinstance(nxt, list) else [nxt]
    return sum(_number(e.get("n_decoded")) or 0.0 for e in entries if isinstance(e, dict))


def _prompt_counters(slot: dict) -> tuple[tuple[str, float], ...]:
    return tuple((key, value) for key in _PROMPT_COUNTERS if (value := _number(slot.get(key))) is not None)


@dataclass
class Verdict:
    abort: bool
    state: str
    reason: str | None = None


@dataclass
class ProgressWatch:
    """The progress of ONE call, poll by poll (:meth:`observe`)."""
    seed: int
    polls_needed: int = NO_PROGRESS_POLLS
    legacy_silence_s: float = LEGACY_SILENCE_S
    stale_polls: int = 0
    identified: bool = False
    unknown_polls: int = 0
    unavailable_polls: int = 0
    _last: dict[str, Any] = field(default_factory=dict)

    def observe(self, slots: Any, metrics_text: Any, *, chunks: int, silent_s: float) -> Verdict:
        """One poll: the fetched ``/slots`` (a list, else None) and ``/metrics``
        text (else None), the chunks our stream received so far and the seconds
        since its last chunk (or since the call began)."""
        metrics = parse_metrics(metrics_text)
        state, fingerprint = self._state(slots, metrics, chunks)
        previous = self._last.get("fingerprint")
        self._last["fingerprint"] = fingerprint
        if state == STATE_STALE or (fingerprint is not None and fingerprint == previous):
            self.stale_polls += 1           # consecutive: anything else resets it
            state = STATE_STALE
        else:
            self.stale_polls = 0
        if state == STATE_STALE and self.stale_polls >= self.polls_needed:
            return Verdict(True, state, REASON_NO_PROGRESS_SERVER)
        if state == STATE_UNKNOWN and silent_s >= self.legacy_silence_s:
            return Verdict(True, state, REASON_SILENCE_UNKNOWN)
        return Verdict(False, state)

    def _state(self, slots: Any, metrics: dict[str, float], chunks: int) -> tuple[str, Any]:
        deferred = metrics.get("llamacpp:requests_deferred", 0.0) > 0
        previous_chunks = self._last.get("chunks")
        self._last["chunks"] = chunks
        # New chunks since the last poll: the answer is arriving.
        grew = previous_chunks is not None and chunks > previous_chunks
        if isinstance(slots, list):
            ours = [s for s in slots if isinstance(s, dict) and slot_seed(s) == self.seed]
            if len(ours) == 1:
                self.identified = True
                slot = ours[0]
                if not _processing(slot):
                    return STATE_STALE, None
                decoded, prompt = _decoded(slot), _prompt_counters(slot)
                if decoded == 0 and chunks == 0 and not prompt:
                    # Prompt processing the server does not expose: cannot be
                    # judged, and a long prefill must never count.
                    return STATE_PROGRESS, None
                # ANY counter moving is progress; standstill = all stand still.
                return STATE_PROGRESS, (decoded, prompt, chunks)
            if not ours and (self.identified or chunks > 0):
                # Past the queue already. A growing answer is progress whoever
                # streams it; otherwise: seen and gone = not worked on, never
                # seen = cannot be told (the silence rule).
                if grew:
                    return STATE_PROGRESS, None
                if self.identified:
                    return STATE_STALE, None
                self.unknown_polls += 1
                return STATE_UNKNOWN, None
            busy = [s for s in slots if isinstance(s, dict)]
            if not ours and (deferred or (busy and all(_processing(s) for s in busy))):
                return STATE_QUEUED, None
            self.unknown_polls += 1
            return STATE_UNKNOWN, None
        if metrics:
            processing = metrics.get("llamacpp:requests_processing", 0.0) > 0
            if processing or deferred:
                return STATE_QUEUED, None
            if grew:
                return STATE_PROGRESS, None
            return STATE_STALE, None
        self.unavailable_polls += 1
        return STATE_UNKNOWN, None
