#!/usr/bin/env python3
"""Measures the VISION tier against a real model: page transcription and image chat.

Runs the real ``OllamaService.extract_text_from_image`` (the VLM re-OCR fallback)
and ``chat_stream_with_image`` over pages and pictures RENDERED here with Pillow --
synthetic content, no scan of a real document. Scoring is plain: which of the
expected strings come back.

What it does NOT measure: real scans (noise, skew, handwriting), photos, and the
people count of the announce gate (it needs photographs of people).

    docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend \\
        renfield-backend python /<copy>/bin/measure-vision.py \\
        --url http://<host>:<port>/v1 --model <model> --reps 2

`--url` has no default. A failed call is ERROR, never a miss; exit code 1 on any.
Both functions under test swallow a failed call -- the transcription returns
None, the image chat yields a "something went wrong" sentence -- so the bench
watches the client itself (`_Watch`) instead of guessing from the text.

The transcription runs at temperature 0: its repetitions are the same sample
asked again, not independent trials.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import re
import sys
import time

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

PAGES = [
    {"id": "invoice-clean", "size": 22, "rotate": 0, "lines": [
        "Ferrowerk GmbH · Hafenweg 12 · 00000 Mühlenfurt",
        "Rechnung Nr. RE-2026-004417", "Rechnungsdatum: 14.03.2026", "Kundennummer: 88-20417",
        "Pos. 1  Wartung Heizungsanlage      1 Stk.   189,50 EUR",
        "Pos. 2  Anfahrtspauschale           1 Stk.    35,00 EUR",
        "Zwischensumme netto                          224,50 EUR",
        "Umsatzsteuer 19 %                             42,66 EUR",
        "Gesamtbetrag                                 267,16 EUR",
        "Zahlbar bis 28.03.2026 ohne Abzug."],
     "expect": ["RE-2026-004417", "14.03.2026", "88-20417", "189,50", "267,16", "28.03.2026", "Mühlenfurt"]},
    {"id": "letter-small-rotated", "size": 15, "rotate": 90, "lines": [
        "Kranich Versicherung AG", "Versicherungsschein-Nr. KV-7731-5520-09",
        "Sehr geehrte Frau Brandis,",
        "wir bestätigen den Eingang Ihrer Schadenmeldung vom 02.05.2026.",
        "Die Schadennummer lautet SN-2026-118834.",
        "Bitte reichen Sie den Kostenvoranschlag bis zum 30.05.2026 ein.",
        "Der Selbstbehalt beträgt 150,00 EUR."],
     "expect": ["KV-7731-5520-09", "Brandis", "02.05.2026", "SN-2026-118834", "30.05.2026", "150,00"]},
    {"id": "table-upside-down", "size": 18, "rotate": 180, "lines": [
        "Zählerstände Abrechnung 2025", "Zähler        Alt        Neu      Verbrauch",
        "Strom HT     41.208     44.931     3.723 kWh", "Strom NT     12.004     13.377     1.373 kWh",
        "Wasser          612        689        77 m³", "Abschlag ab 01.02.2026: 96,00 EUR monatlich"],
     "expect": ["44.931", "3.723", "1.373", "689", "96,00", "01.02.2026"]},
]

SHAPES = [
    {"id": "count-red-circles", "question": "Wie viele rote Kreise sind auf dem Bild? Antworte mit einer Zahl.",
     "shapes": [("circle", "red")] * 3 + [("circle", "blue")] * 2 + [("square", "red")], "expect": r"\b(3|drei)\b"},
    {"id": "colour-of-square", "question": "Welche Farbe hat das Quadrat? Antworte mit einem Wort.",
     "shapes": [("circle", "red"), ("square", "green"), ("circle", "blue")], "expect": r"gr[uü]n"},
    {"id": "read-sign", "question": "Was steht auf dem Schild?", "text": "Bitte nicht stören", "expect": r"nicht st(ö|oe)ren"},
]


def _png(img) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def render_page(page) -> str:
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(FONT, page["size"])
    img = Image.new("RGB", (1000, 80 + int(len(page["lines"]) * page["size"] * 1.9)), "white")
    draw = ImageDraw.Draw(img)
    for i, line in enumerate(page["lines"]):
        draw.text((50, 40 + int(i * page["size"] * 1.9)), line, fill="black", font=font)
    if page["rotate"]:
        img = img.rotate(page["rotate"], expand=True)
    return _png(img)


def render_shapes(case) -> str:
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (900, 420), "white")
    draw = ImageDraw.Draw(img)
    if "text" in case:
        draw.rectangle((150, 120, 750, 300), outline="black", width=6)
        draw.text((220, 180), case["text"], fill="black", font=ImageFont.truetype(FONT, 48))
    for i, (kind, colour) in enumerate(case.get("shapes", [])):
        x, y = 60 + (i % 6) * 140, 120 + (i // 6) * 150
        (draw.ellipse if kind == "circle" else draw.rectangle)((x, y, x + 100, y + 100), fill=colour)
    return _png(img)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


class _Watch:
    """Stands in front of the vision client and knows whether a call was made
    and whether it came back -- for a plain call and for a stream."""

    def __init__(self, client):
        self.client = client
        self.reset()

    def reset(self) -> None:
        self.calls = 0
        self.error: str | None = None

    @property
    def failed(self) -> str | None:
        """Why this job is no measurement, or None when its call came back."""
        if self.error:
            return self.error
        return None if self.calls else "no call was made (circuit breaker open?)"

    async def chat(self, *args, **kwargs):
        self.calls += 1
        try:
            result = await self.client.chat(*args, **kwargs)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            raise
        return self._follow(result) if kwargs.get("stream") else result

    async def _follow(self, stream):
        try:
            async for chunk in stream:
                yield chunk
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            raise

    def __getattr__(self, name):
        return getattr(self.client, name)


async def run_job(watch: _Watch, jobs: list[dict], case_id: str, rep: int, call) -> str | None:
    """One call; the text, or None after recording the job as ERROR.

    The functions under test swallow a failed call, so the verdict comes from
    the watch: a job whose client call failed is ERROR whatever text came
    back, and so is one for which no call was made."""
    watch.reset()
    started = time.time()
    try:
        text = await call()
    except Exception as exc:
        watch.error = watch.error or f"{type(exc).__name__}: {exc}"
        text = None
    if watch.failed or text is None:
        jobs.append({"case": case_id, "rep": rep, "outcome": "ERROR",
                     "error": watch.failed or "the function returned nothing"})
        return None
    jobs.append({"case": case_id, "rep": rep, "outcome": "ok", "raw": text,
                 "latency_s": round(time.time() - started, 1)})
    return text


def score_page(page: dict, text: str) -> dict:
    found = [e for e in page["expect"] if _norm(e) in _norm(text)]
    return {"checks": {"strings": [e in found for e in page["expect"]]},
            "missing": [e for e in page["expect"] if e not in found]}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--json-out")
    args = ap.parse_args()

    from services.ollama_service import OllamaService
    from utils import llm_client
    from utils.circuit_breaker import llm_circuit_breaker
    from utils.config import settings
    settings.ollama_vision_url = args.url
    settings.ollama_vision_model = args.model
    settings.llm_openai_base_url = args.url
    settings.llm_openai_model = args.model
    # One endpoint, no way around it.
    settings.llm_openai_fallback_enabled = False
    settings.ollama_fallback_url = ""
    llm_client.clear_client_cache()
    resolved = llm_client.get_vision_client()
    if not resolved:
        sys.exit("no vision client for --url/--model")
    watch = _Watch(resolved[0])
    # Both functions resolve the client through this name at call time.
    llm_client.get_vision_client = lambda: (watch, resolved[1])
    svc = OllamaService()
    jobs: list[dict] = []
    # Rendered up front: a fault in the drawing is a fault of the bench and
    # ends the run, it is not "a call that did not come back".
    page_images = {page["id"]: render_page(page) for page in PAGES}
    shape_images = {case["id"]: render_shapes(case) for case in SHAPES}

    def _write(complete: bool) -> None:
        if not args.json_out or not jobs:  # never replace an earlier file by an empty one
            return
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"meta": {"url": args.url, "model": args.model, "reps": args.reps,
                                "errors": sum(1 for j in jobs if j["outcome"] == "ERROR"),
                                "complete": complete}, "jobs": jobs},
                      fh, ensure_ascii=False, indent=1, default=str)

    async def _job(case_id: str, rep: int, call) -> str | None:
        # A dead endpoint must show as ERROR on every job, not open the breaker
        # and turn the rest into calls that were never made.
        await llm_circuit_breaker.record_success()
        return await run_job(watch, jobs, case_id, rep, call)

    async def _chat(case: dict) -> str:
        return "".join([c async for c in svc.chat_stream_with_image(
            case["question"], shape_images[case["id"]], lang="de")])

    try:
        for rep in range(args.reps):
            for page in PAGES:
                text = await _job(page["id"], rep, lambda page=page: svc.extract_text_from_image(page_images[page["id"]]))
                if text is not None:
                    jobs[-1].update(score_page(page, text))
            for case in SHAPES:
                text = await _job(case["id"], rep, lambda case=case: _chat(case))
                if text is not None:
                    jobs[-1]["checks"] = {"answer_ok": bool(re.search(case["expect"], text, re.I))}
    except BaseException:
        _write(complete=False)  # a run that dies still writes what it collected
        raise
    _write(complete=True)  # before the report: a fault in the printing must not cost the run
    errors = sum(1 for j in jobs if j["outcome"] == "ERROR")
    for case in [p["id"] for p in PAGES] + [c["id"] for c in SHAPES]:
        mine = [j for j in jobs if j["case"] == case]
        ok = [j for j in mine if j["outcome"] == "ok"]
        if case in {p["id"] for p in PAGES}:
            got = sum(sum(j["checks"]["strings"]) for j in ok)
            n = sum(len(j["checks"]["strings"]) for j in ok)
            miss = sorted({m for j in ok for m in j["missing"]})
            print(f"{case:24} strings {got}/{n}  errors {len(mine) - len(ok)}  missing {miss}")
        else:
            print(f"{case:24} answer  {sum(j['checks']['answer_ok'] for j in ok)}/{len(ok)}  errors {len(mine) - len(ok)}  "
                  f"{[j['raw'][:40] for j in ok]}")
    if args.reps > 1:
        print(f"the transcription runs at temperature 0: its {args.reps} repetitions are the same "
              "sample asked again (they show stability), not independent trials")
    if errors:
        print(f"\n🛑 {errors} call(s) did not come back -- those jobs are not a measurement")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
