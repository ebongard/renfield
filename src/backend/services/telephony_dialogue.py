"""Taking a message on the phone (#1696, step 4): the ``message`` dialogue.

The caller is an unknown third party. Trust boundary, in code and not only in the
prompt:
- the model is called with this call's turns only: no user id, no tools, no memory,
  no household data, no chat history; nothing from here is written to memory/KG/RAG;
- the answer must be one JSON object; every field is validated and bounded, and the
  note is cleaned again when stored (``telephony_calls_store.clean_note``);
- a timeout, an error or a broken answer switches the REST of the call to a scripted
  mode (fixed questions: name, reason, number) that needs no model at all.

Streaming (``TELEPHONY_AGENT_STREAM_REPLY``): the "say" field is read out of the model's
stream as it is written and handed to the call sentence by sentence; a sentence is cleaned
like the whole answer would be. If the JSON then turns out broken, the scripted question
is spoken after what was already said, and the transcript holds exactly what was spoken.

Logs carry only the call tag, never the caller's words or numbers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable

from loguru import logger

from services.telephony_call import Dialogue, Reply, Speak, call_tag
from utils.config import settings

MODEL_TIMEOUT_S = 4.0
MAX_SAY_CHARS = 300
MAX_HISTORY_TURNS = 16
NOTE_FIELDS = ("name", "reason", "callback")

GREETING = (
    "Guten Tag, hier ist Renfield, ein KI-Assistent. Ich nehme gern eine Nachricht auf; "
    "das Gespräch wird dafür mitgeschrieben. Wie ist Ihr Name, und worum geht es?"
)
_AI_NOTICE = re.compile(r"\bKI\b|künstliche intelligenz|\bAI\b|artificial intelligence", re.I)
_DEFAULT_ANSWERS_FOR = {"de": "einen Haushalt", "en": "a household"}


def greeting_text() -> str:
    """TELEPHONY_AGENT_GREETING if it names the AI (EU AI Act Art. 50), else the built-in greeting."""
    custom = (settings.telephony_agent_greeting or "").strip()
    if not custom:
        return GREETING
    if not _AI_NOTICE.search(custom):
        logger.warning("TELEPHONY_AGENT_GREETING does not name the AI; using the built-in greeting")
        return GREETING
    return custom


GOODBYE = "Danke, ich gebe Ihre Nachricht weiter. Auf Wiederhören."
NOT_UNDERSTOOD = "Entschuldigung, das habe ich nicht verstanden. Können Sie das bitte wiederholen?"
ASK = {
    "name": "Wie ist bitte Ihr Name?",
    "reason": "Worum geht es?",
    "callback": "Unter welcher Nummer können wir Sie zurückrufen?",
}
ASK_SAME_NUMBER = "Sollen wir Sie unter der Nummer zurückrufen, von der Sie anrufen?"

_YES = re.compile(r"\b(ja|jawohl|genau|gerne?|richtig|korrekt|passt|okay|ok|yes)\b", re.I)
_NO = re.compile(r"\b(nein|nö|nee|lieber nicht|andere|no)\b", re.I)
_DIGIT_WORDS = {
    "null": "0", "eins": "1", "ein": "1", "zwei": "2", "zwo": "2", "drei": "3", "vier": "4",
    "fünf": "5", "fuenf": "5", "sechs": "6", "sieben": "7", "acht": "8", "neun": "9", "plus": "+",
}

ChatFn = Callable[[list[dict]], Awaitable[str]]
ChatStreamFn = Callable[[list[dict]], AsyncIterator[str]]
MIN_PIECE_CHARS = 12  # no "Ja." on its own: a piece that short is spoken with the next one


def spoken_digits(text: str) -> str:
    """'null eins sieben 0 ...' -> '017 0...': digits and spoken German digits, '+' only at the start."""
    out = []
    for token in re.findall(r"[0-9]|[a-zäöü]+|\+", (text or "").lower()):
        if token.isdigit():
            out.append(token)
        elif token in _DIGIT_WORDS:
            out.append(_DIGIT_WORDS[token])
    digits = "".join(out)
    return ("+" if digits.startswith("+") else "") + digits.replace("+", "")


def _speakable(number: str) -> str:
    from services.telephony_client import format_number

    return " ".join(format_number(number))


def _clean_say(text: object) -> str:
    """One or two plain sentences for Piper: no markup, no control characters, bounded."""
    from services.caller_lookup import _clean

    say = _clean(re.sub(r"[*_#`<>\[\]{}|~]", "", str(text or "")), MAX_SAY_CHARS)
    return _digits_one_by_one(say).strip()


def _digits_one_by_one(text: str) -> str:
    """Phone numbers digit by digit for Piper ("0170 1234567" would be read as a large number).
    Only runs of 5+ digits (spaces, '/', '-' inside allowed): a year or a time stays as it is."""

    def spell(m: re.Match) -> str:
        run = m.group(0)
        digits = re.sub(r"[^0-9+]", "", run)
        if len(digits.lstrip("+")) < 5:
            return run
        return " ".join("plus" if ch == "+" else ch for ch in digits)

    return re.sub(r"\+?\d[\d /-]*\d", spell, text)


async def default_chat(messages: list[dict]) -> str:
    """The configured chat model, thinking off, low temperature. No tools are ever passed."""
    from utils.llm_client import extract_response_content, get_classification_chat_kwargs, get_default_client

    model = settings.telephony_agent_model or settings.ollama_chat_model
    if not model:
        raise RuntimeError("no chat model configured")
    response = await get_default_client().chat(
        model=model,
        messages=messages,
        format="json",
        options={"temperature": 0.2, "num_predict": 300},
        **get_classification_chat_kwargs(model),
    )
    return extract_response_content(response) or ""


async def default_chat_stream(messages: list[dict]) -> AsyncIterator[str]:
    """Same model and settings as ``default_chat``, as a stream of content pieces."""
    from utils.llm_client import get_classification_chat_kwargs, get_default_client

    model = settings.telephony_agent_model or settings.ollama_chat_model
    if not model:
        raise RuntimeError("no chat model configured")
    stream = await get_default_client().chat(
        model=model,
        messages=messages,
        stream=True,
        format="json",
        options={"temperature": 0.2, "num_predict": 300},
        **get_classification_chat_kwargs(model),
    )
    async for chunk in stream:
        content = getattr(getattr(chunk, "message", None), "content", None)
        if content:
            yield content


class SayExtractor:
    """Reads the JSON string value of "say" out of a growing model answer and returns finished
    sentences as soon as they are complete (the rest when the string closes). Never guesses: text
    after an unfinished escape waits for the next piece."""

    _KEY = re.compile(r'"say"\s*:\s*"')
    _END = re.compile(r"[.!?](?=\s)")
    _ESCAPES = {"n": " ", "t": " ", "r": " ", "b": "", "f": "", "/": "/"}

    def __init__(self):
        self.buf = ""
        self.pos: int | None = None
        self.text = ""
        self.handed = 0
        self.closed = False

    def feed(self, piece: str) -> list[str]:
        self.buf += piece
        if self.closed:
            return []
        if self.pos is None:
            m = self._KEY.search(self.buf)
            if not m:
                return []
            self.pos = m.end()
        while self.pos < len(self.buf):
            ch = self.buf[self.pos]
            if ch == "\\":
                if self.pos + 1 >= len(self.buf):
                    break
                esc = self.buf[self.pos + 1]
                if esc == "u":
                    if self.pos + 6 > len(self.buf):
                        break
                    with contextlib.suppress(ValueError):
                        self.text += chr(int(self.buf[self.pos + 2 : self.pos + 6], 16))
                    self.pos += 6
                    continue
                self.text += self._ESCAPES.get(esc, esc)
                self.pos += 2
                continue
            if ch == '"':
                self.closed = True
                self.pos += 1
                break
            self.text += ch
            self.pos += 1
        return self._pieces()

    def _pieces(self) -> list[str]:
        pending = self.text[self.handed :]
        if self.closed:
            self.handed = len(self.text)
            return [pending] if pending.strip() else []
        cut = 0
        for m in self._END.finditer(pending):
            if m.end() >= MIN_PIECE_CHARS:
                cut = m.end()
        if not cut:
            return []
        self.handed += cut
        return [pending[:cut]]


def parse_answer(raw: str) -> dict | None:
    """The model's JSON answer, validated; None = unusable (the caller gets the scripted mode)."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    say = _clean_say(data.get("say"))
    if not say:
        return None
    note = data.get("note") if isinstance(data.get("note"), dict) else {}
    return {
        "say": say,
        "done": data.get("done") is True,
        "expect": "number" if data.get("expect") == "number" else "text",
        "note": {k: str(note.get(k) or "")[:400] for k in NOTE_FIELDS},
    }


class MessageDialogue(Dialogue):
    """Name, reason, callback number: by the model while it answers well, else scripted."""

    def __init__(
        self, offer: dict, *, chat: ChatFn | None = None, chat_stream: ChatStreamFn | None = None, lang: str = "de"
    ):
        from services.telephony_client import _plain_number

        self.tag = call_tag(str(offer.get("call_id") or ""))
        self.caller = _plain_number(offer.get("caller"))  # None for "anonymous"
        self.chat = chat or default_chat
        self.chat_stream = chat_stream or default_chat_stream
        self.lang = lang
        self.note: dict = {}
        self.history: list[dict] = []
        self.scripted = False
        self._asking: str | None = None
        self._offered_same_number = False

    # ------------------------------------------------------------------ interface

    def greeting(self) -> Reply:
        text = greeting_text()
        self.history.append({"role": "assistant", "content": text})
        return Reply(text)

    async def respond(self, text: str, speak: Speak | None = None) -> Reply:
        text = (text or "").strip()
        said: list[str] = []
        if not self.scripted:
            reply = await self._model_turn(text, speak, said)
            if reply is not None:
                return reply
            self.scripted = True
            logger.info("Agent call {}: scripted mode", self.tag)
            # The greeting asked for name and reason at once: keep what was said as the reason.
            if text and not self.note.get("reason"):
                self.note["reason"] = text
            reply = self._next_question()
        else:
            reply = self._scripted_turn(text)
        if speak is None or not said:
            return reply
        # Part of a model answer was already spoken before it broke: the question follows it.
        await speak(reply.say)
        said.append(reply.say)
        return Reply(" ".join(said), done=reply.done, expect=reply.expect, spoken=True)

    def last_turn(self) -> Reply:
        return Reply(GOODBYE, done=True)

    # ------------------------------------------------------------------ model

    def _system_prompt(self) -> str:
        from services.prompt_manager import prompt_manager

        if self.caller:
            hint = prompt_manager.get("telephony", "caller_known", lang=self.lang, caller=_speakable(self.caller))
        else:
            hint = prompt_manager.get("telephony", "caller_unknown", lang=self.lang)
        return prompt_manager.get(
            "telephony", "system", default="Nimm eine Nachricht auf. Antworte als JSON.",
            lang=self.lang, caller_hint=hint.strip(),
            answers_for=(settings.telephony_agent_answers_for or "").strip()
            or _DEFAULT_ANSWERS_FOR.get(self.lang, _DEFAULT_ANSWERS_FOR["de"]),
        )

    async def _stream_answer(self, messages: list[dict], speak: Speak, said: list[str]) -> str:
        extractor = SayExtractor()
        raw: list[str] = []
        spoken_chars = 0
        async for piece in self.chat_stream(messages):
            raw.append(piece)
            for sentence in extractor.feed(piece):
                say = _clean_say(sentence)
                if not say or spoken_chars >= MAX_SAY_CHARS:
                    continue
                said.append(say)
                spoken_chars += len(say)
                await speak(say)
        return "".join(raw)

    async def _model_turn(self, text: str, speak: Speak | None = None, said: list[str] | None = None) -> Reply | None:
        if text:
            self.history.append({"role": "user", "content": text})
        messages = [{"role": "system", "content": self._system_prompt()}, *self.history[-MAX_HISTORY_TURNS:]]
        if not text:
            messages.append({"role": "user", "content": "(nicht verstanden)"})
        try:
            if speak is not None and said is not None:
                raw = await asyncio.wait_for(self._stream_answer(messages, speak, said), MODEL_TIMEOUT_S)
            else:
                raw = await asyncio.wait_for(self.chat(messages), MODEL_TIMEOUT_S)
        except TimeoutError:
            logger.info("Agent call {}: model timeout", self.tag)
            return None
        except Exception as e:  # model down, bad config: the call goes on scripted
            logger.info("Agent call {}: model failed ({})", self.tag, type(e).__name__)
            return None
        answer = parse_answer(raw)
        if answer is None:
            logger.info("Agent call {}: unusable model answer", self.tag)
            return None
        self._merge(answer["note"])
        if said:  # streamed: the transcript and the history hold what was actually spoken
            say = " ".join(said)
            self.history.append({"role": "assistant", "content": say})
            return Reply(say, done=answer["done"], expect=answer["expect"], spoken=True)
        self.history.append({"role": "assistant", "content": answer["say"]})
        return Reply(answer["say"], done=answer["done"], expect=answer["expect"])

    def _merge(self, note: dict) -> None:
        """Keep the last non-empty value per field (the model returns the whole note each turn)."""
        for key in NOTE_FIELDS:
            value = (note.get(key) or "").strip()
            if value:
                self.note[key] = value

    # ------------------------------------------------------------------ scripted

    def _scripted_turn(self, text: str) -> Reply:
        if not text:
            return Reply(NOT_UNDERSTOOD, expect="number" if self._asking == "callback" else "text")
        if self._asking == "callback_same":
            digits = spoken_digits(text)
            if len(digits.lstrip("+")) >= 5:  # "nein, unter 0 2 1 6 1 ..." -- a stated number wins
                self.note["callback"] = digits
            elif _YES.search(text) and not _NO.search(text):
                self.note["callback"] = self.caller or ""
        elif self._asking == "callback":
            digits = spoken_digits(text)
            if len(digits.lstrip("+")) < 5:
                return Reply("Bitte nennen Sie die Nummer Ziffer für Ziffer.", expect="number")
            self.note["callback"] = digits
        elif self._asking:
            self.note[self._asking] = text
        return self._next_question()

    def _next_question(self) -> Reply:
        for field in NOTE_FIELDS:
            if self.note.get(field):
                continue
            if field == "callback":
                if self.caller and not self._offered_same_number:
                    self._offered_same_number = True
                    self._asking = "callback_same"
                    return Reply(ASK_SAME_NUMBER)
                self._asking = "callback"
                return Reply(ASK["callback"], expect="number")
            self._asking = field
            return Reply(ASK[field])
        self._asking = None
        return Reply(GOODBYE, done=True)
