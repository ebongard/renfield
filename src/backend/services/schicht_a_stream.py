"""Watching a streamed extraction answer for a loop — a stall stop, not a cap.

The extraction answer has no length limit (``schicht_a_extraction_num_predict``
is 0 = off): a rich document legitimately yields hundreds of facts, and every
cap tried so far cut real ones. But a small model can fall into a loop and
repeat the same facts until the server's context is full — measured: one
window answer with ~1,100 entries of which 63 were distinct, one call that ran
31 minutes and blocked one of the shared server's slots.

:class:`AnswerWatch` reads the answer as it streams and recognises the facts
(the objects inside the top-level arrays) one by one. It reports a stall only
when the model demonstrably stopped producing new information: the last
entries are ALL repeats of entries this answer already emitted (same label,
same value), and that run of repeats is at least twice as long as the number
of distinct entries it cycles through — the whole cycle repeated twice — and
at least :data:`MIN_RUN` long. A long answer of distinct facts is never cut;
neither is an answer that revisits an earlier fact now and then (one new
entry resets the run). On a stall the caller keeps everything up to the last
NEW entry.

A second stop catches an answer that keeps streaming but completes no entry
at all (one runaway value, endless blanks): once the characters since the end
of the last completed entry exceed :data:`NO_ENTRY_RATIO` times the longest
entry this answer has completed so far, the answer stops and keeps everything
up to that last completed entry (``stop_reason == "no_entry"``). Relative to
the answer's own entries, never a fixed length: it needs one completed entry
before it can fire (unless the caller sets ``first_entry_chars``), and every completed entry -- new or repeated -- resets it,
so it never fires while entries keep arriving.

Pure: no model, no settings. The caller feeds the text pieces as they arrive.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable

# A run of repeats shorter than this is never a stall, whatever its cycle:
# a model restating a handful of facts at the end of a long answer is not a loop.
MIN_RUN = 20
# Characters without a completed entry, as a multiple of the longest entry so
# far, that count as "streaming but saying nothing". An entry is a few hundred
# characters, a long excerpt a few thousand: 20 times the longest is far
# beyond any entry this answer has shown it writes.
NO_ENTRY_RATIO = 20

STOP_LOOP = "loop"
STOP_NO_ENTRY = "no_entry"


def _squish(text: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").casefold())


def entry_signature(entry: object) -> tuple[str, str] | None:
    """Label + value of one answer entry, squished; None when it has no label
    (such an entry never counts as a repeat — the watch errs on not cutting)."""
    if not isinstance(entry, dict):
        return None
    kind = _squish(entry.get("kind"))
    if not kind:
        return None
    value = entry.get("value")
    if value in (None, ""):
        value = entry.get("excerpt")
    return kind, _squish(json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list))
                         else value)


def graph_entry_signature(entry: object) -> tuple[str, str] | None:
    """The same for the knowledge graph's answer: a name, or a relation's three
    parts. Description and confidence may vary within a loop and do not count.

    Names keep their script: ``_squish`` would empty every non-Latin one and make
    different people look like repeats. An entry without these fields counts
    with its whole content, so that a loop of malformed entries stops too."""
    if not isinstance(entry, dict):
        return None

    def norm(key: str) -> str:
        return " ".join(str(entry.get(key) or "").casefold().split())

    if name := norm("name"):
        return "entity", name
    parts = [norm(key) for key in ("subject", "predicate", "object")]
    if all(parts):
        return "relation", "|".join(parts)
    return "other", json.dumps(entry, ensure_ascii=False, sort_keys=True)


class AnswerWatch:
    """Incremental reader of ONE streamed answer. :meth:`feed` returns True
    once the answer is looping; :meth:`kept_text` is then the answer up to the
    end of the last entry that was new."""

    def __init__(
        self, min_run: int = MIN_RUN, no_entry_ratio: int = NO_ENTRY_RATIO,
        signature: Callable[[object], tuple[str, str] | None] = entry_signature,
        first_entry_chars: int | None = None,
    ) -> None:
        # Characters allowed before the first entry is complete; None = no stop
        # (the caller has its own watch, see schicht_a_progress).
        self.first_entry_chars = first_entry_chars
        self.min_run = min_run
        self._signature = signature
        self.no_entry_ratio = no_entry_ratio
        self._parts: list[str] = []
        self._length = 0               # characters fed so far
        self._stack: list[str] = []
        self._in_str = False
        self._esc = False
        self._started = False          # the first "{" was seen
        self._entry: list[str] | None = None   # the characters of the entry being read
        self._seen: set[tuple[str, str]] = set()
        self._run: list[tuple[str, str]] = []
        self._last_new_end = 0
        self._last_entry_end = 0       # end of the last completed entry, new or repeated
        self._longest_entry = 0
        self.entries = 0
        self.stalled = False
        self.stop_reason: str | None = None

    def text(self) -> str:
        return "".join(self._parts)

    def kept_text(self) -> str:
        if self.stop_reason == STOP_NO_ENTRY:
            return self.text()[:self._last_entry_end]
        return self.text()[:self._last_new_end] if self.stalled else self.text()

    def feed(self, piece: str) -> bool:
        """Scan only the new piece (the answer can be long: no re-scan, no
        re-join per piece)."""
        if self.stalled or not piece:
            return self.stalled
        self._parts.append(piece)
        offset = self._length
        self._length += len(piece)
        for i, ch in enumerate(piece):
            entry = self._entry
            if entry is not None:
                entry.append(ch)
            if self._in_str:
                if self._esc:
                    self._esc = False
                elif ch == "\\":
                    self._esc = True
                elif ch == '"':
                    self._in_str = False
                continue
            if not self._started:
                if ch == "{":
                    self._started = True
                    self._stack.append("{")
                continue
            if ch == '"':
                self._in_str = True
            elif ch in "{[":
                if ch == "{" and self._stack == ["{", "["]:
                    self._entry = ["{"]
                self._stack.append(ch)
            elif ch in "}]":
                if self._stack:
                    self._stack.pop()
                if ch == "}" and self._stack == ["{", "["] and entry is not None:
                    self._entry = None
                    if self._close_entry("".join(entry), offset + i + 1):
                        return True
        silent = self._length - self._last_entry_end
        limit = self.no_entry_ratio * self._longest_entry or self.first_entry_chars
        if limit and silent > limit:
            self.stalled = True
            self.stop_reason = STOP_NO_ENTRY
        return self.stalled

    def _close_entry(self, raw: str, end: int) -> bool:
        self.entries += 1
        self._longest_entry = max(self._longest_entry, len(raw))
        self._last_entry_end = end
        try:
            signature = self._signature(json.loads(raw))
        except ValueError:
            signature = None
        if signature is None or signature not in self._seen:
            if signature is not None:
                self._seen.add(signature)
            self._run = []
            self._last_new_end = end
            return False
        self._run.append(signature)
        if len(self._run) >= max(self.min_run, 2 * len(set(self._run))):
            self.stalled = True
            self.stop_reason = STOP_LOOP
        return self.stalled
